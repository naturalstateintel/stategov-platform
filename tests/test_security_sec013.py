"""Nightly Deep Audit regression tests (SEC-013):
- Per-IP rate limits on GET /api/search/global & GET /api/search/global/summary (rightmost XFF).
- Body size cap, Pydantic field bounds, and per-IP rate limit on POST /api/stakeholders/match.
- Per-IP rate limit and control-char log-injection sanitization on POST /api/security/csp-report.
- Per-user rate limit on POST /api/me/test-alert.
- Hard memory cap on rate_limits._hits under high-cardinality key floods.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from legtrack_platform import rate_limits, security_headers
from legtrack_platform.api import ai_content, bills, global_search, me
from legtrack_platform.body_limit import STAKEHOLDER_MATCH_BODY_LIMIT_BYTES
from legtrack_platform.db import get_session
from legtrack_platform.main import app


class _DummySession:
    """Minimal AsyncSession stub so rate-limit & validation tests need no DB."""

    bind = None


async def _dummy_session():
    yield _DummySession()


def _client_with_dummy_db():
    app.dependency_overrides[get_session] = _dummy_session
    return TestClient(app)


def test_global_search_rate_limit_uses_rightmost_xff(monkeypatch):
    rate_limits.reset()
    monkeypatch.setattr(global_search, "GLOBAL_SEARCH_PER_IP", 2)

    async def _stub_embed(_q: str, _budget: float):
        return None, "offline"

    monkeypatch.setattr(global_search, "_embed_or_reason", _stub_embed)
    c = _client_with_dummy_db()
    try:
        for i in range(2):
            r = c.get(
                "/api/search/global",
                params={"q": "education", "types": "bills", "jurisdiction": "LOCAL"},
                headers={"X-Forwarded-For": f"198.51.100.{i}, 203.0.113.55"},
            )
            assert r.status_code == 200
        blocked = c.get(
            "/api/search/global",
            params={"q": "education", "types": "bills", "jurisdiction": "LOCAL"},
            headers={"X-Forwarded-For": "198.51.100.99, 203.0.113.55"},
        )
        assert blocked.status_code == 429
        assert "Retry-After" in blocked.headers
    finally:
        app.dependency_overrides.clear()


def test_global_search_summary_rate_limit_charges_misses_and_bounds_cache_hits(monkeypatch):
    rate_limits.reset()
    monkeypatch.setattr(ai_content, "SEARCH_SUMMARY_PER_IP", 2)
    monkeypatch.setattr(ai_content, "SEARCH_SUMMARY_READ_PER_IP", 6)
    search_calls = 0

    async def _fake_global_search(*_args, **_kwargs):
        nonlocal search_calls
        search_calls += 1
        return SimpleNamespace(hits=[])

    async def _fake_summary(_db, *, key, q, run_search):
        if q.startswith("cached "):
            return {"label": "AI summary", "sentences": [], "citations": []}, "cached"
        await run_search()
        return None, "thin"

    monkeypatch.setattr(ai_content, "global_search", _fake_global_search)
    monkeypatch.setattr(ai_content, "summary_for_search", _fake_summary)
    c = _client_with_dummy_db()
    try:
        # Cached hits do not consume the tight generation quota.
        for _ in range(3):
            r_hit = c.get(
                "/api/search/global/summary",
                params={"q": "cached tax policy"},
                headers={"X-Real-IP": "203.0.113.88", "X-Forwarded-For": "198.51.100.1"},
            )
            assert r_hit.status_code == 200
            assert r_hit.json()["summary"] is not None
        assert search_calls == 0

        # Two uncached misses succeed; the third hits 429 before global_search runs.
        for i in range(2):
            r = c.get(
                "/api/search/global/summary",
                params={"q": f"fresh policy {i}"},
                headers={"X-Real-IP": "203.0.113.88", "X-Forwarded-For": f"198.51.100.{i}"},
            )
            assert r.status_code == 200
        blocked_miss = c.get(
            "/api/search/global/summary",
            params={"q": "fresh policy 99"},
            headers={"X-Real-IP": "203.0.113.88", "X-Forwarded-For": "198.51.100.200"},
        )
        assert blocked_miss.status_code == 429
        assert "search summaries" in blocked_miss.json()["detail"]["message"]
        assert search_calls == 2

        # Separate IP: read cap bounds pure cache-hit floods too.
        for _ in range(6):
            r_ok = c.get(
                "/api/search/global/summary",
                params={"q": "cached flood"},
                headers={"X-Real-IP": "203.0.113.89"},
            )
            assert r_ok.status_code == 200
        r_read_429 = c.get(
            "/api/search/global/summary",
            params={"q": "cached flood"},
            headers={"X-Real-IP": "203.0.113.89"},
        )
        assert r_read_429.status_code == 429
        assert "search summary requests" in r_read_429.json()["detail"]["message"]
    finally:
        app.dependency_overrides.clear()


def test_stakeholder_match_bounds_body_fields_and_rate(monkeypatch):
    rate_limits.reset()
    monkeypatch.setattr(bills, "STAKEHOLDER_MATCH_PER_IP", 2)

    async def _fake_match(_db, _locs, _subs, *, limit=25):
        return []

    monkeypatch.setattr(bills, "match_stakeholders", _fake_match)
    c = _client_with_dummy_db()
    try:
        # 1. Large 200k-char UTF-8 bill draft fits under 512 KiB body limit
        large_body = json.dumps(
            {"text": "é" * 199_999, "subjects": ["taxation"]}, ensure_ascii=False
        ).encode("utf-8")
        assert len(large_body) < STAKEHOLDER_MATCH_BODY_LIMIT_BYTES
        large_ok = c.post(
            "/api/stakeholders/match",
            content=large_body,
            headers={"content-type": "application/json", "X-Forwarded-For": "203.0.113.9"},
        )
        assert large_ok.status_code == 200

        # 2. Oversize raw body rejected by BodySizeLimitMiddleware (413)
        oversize = b'{"text":"' + (b"a" * (STAKEHOLDER_MATCH_BODY_LIMIT_BYTES + 128)) + b'"}'
        r_big = c.post(
            "/api/stakeholders/match",
            content=oversize,
            headers={"content-type": "application/json", "X-Forwarded-For": "203.0.113.10"},
        )
        assert r_big.status_code == 413

        # 2. Field list length bound rejected by Pydantic (422)
        r_many = c.post(
            "/api/stakeholders/match",
            json={"citations": ["1-1-1"] * 201},
            headers={"X-Forwarded-For": "203.0.113.11"},
        )
        assert r_many.status_code == 422

        # 3. Per-IP burst capped with rightmost XFF (429)
        for i in range(2):
            r = c.post(
                "/api/stakeholders/match",
                json={"subjects": ["taxation"]},
                headers={"X-Forwarded-For": f"198.51.100.{i}, 203.0.113.12"},
            )
            assert r.status_code == 200
        r_429 = c.post(
            "/api/stakeholders/match",
            json={"subjects": ["taxation"]},
            headers={"X-Forwarded-For": "198.51.100.99, 203.0.113.12"},
        )
        assert r_429.status_code == 429
    finally:
        app.dependency_overrides.clear()


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def test_csp_report_rate_limit_and_log_sanitization(monkeypatch):
    rate_limits.reset()
    monkeypatch.setattr(security_headers, "CSP_REPORT_PER_IP", 2)
    c = TestClient(app)

    log, seen, was = security_headers.log, _Lines(), security_headers.log.disabled
    log.disabled = False
    log.addHandler(seen)
    try:
        r1 = c.post(
            "/api/security/csp-report",
            json={
                "csp-report": {
                    "effective-directive": "script-src\r\n\u2028\u2029\x85FORGED INFO fake=1",
                    "blocked-uri": "https://evil.example/a\nb?token=secret",
                    "document-uri": "/review/abc?token=relsecret#frag",
                }
            },
            headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.66"},
        )
        assert r1.status_code == 204
        assert len(seen.lines) == 1
        assert not any(ch in seen.lines[0] for ch in ("\n", "\r", "\u2028", "\u2029", "\x85"))
        assert "token=secret" not in seen.lines[0]
        assert "relsecret" not in seen.lines[0]
        assert "frag" not in seen.lines[0]
        assert "/review/abc" in seen.lines[0]

        r2 = c.post(
            "/api/security/csp-report",
            json={"csp-report": {"effective-directive": "img-src", "blocked-uri": "data"}},
            headers={"X-Forwarded-For": "2.2.2.2, 203.0.113.66"},
        )
        assert r2.status_code == 204

        r3 = c.post(
            "/api/security/csp-report",
            json={"csp-report": {"effective-directive": "img-src", "blocked-uri": "data"}},
            headers={"X-Forwarded-For": "3.3.3.3, 203.0.113.66"},
        )
        assert r3.status_code == 429
    finally:
        log.removeHandler(seen)
        log.disabled = was


@pytest.mark.asyncio
async def test_me_test_alert_is_rate_limited_per_user(monkeypatch):
    rate_limits.reset()
    monkeypatch.setattr(me, "TEST_ALERT_PER_USER", 2)

    async def _allow_plan(_clerk_id, _claims):
        return None

    monkeypatch.setattr(me, "require_email_plan", _allow_plan)
    fake_user = SimpleNamespace(id=uuid.uuid4(), clerk_user_id="user_test123456", email=None)

    for _ in range(2):
        out = await me.send_test_alert(db=_DummySession(), user=fake_user, claims=None)
        assert out.sent is False

    with pytest.raises(me.HTTPException) as exc:
        await me.send_test_alert(db=_DummySession(), user=fake_user, claims=None)
    assert exc.value.status_code == 429


def test_rate_limits_evicts_active_flood_to_bounded_size():
    rate_limits.reset()
    for i in range(50_005):
        rate_limits.hit(("flood", f"ip-{i}"), 60.0, 5)
    assert len(rate_limits._hits) <= 50_000
    assert len(rate_limits._hits) <= 40_010
    rate_limits.reset()


def test_client_ip_prefers_valid_x_real_ip_and_ignores_garbage():
    def _req(headers: list[tuple[bytes, bytes]], peer: str = "10.0.0.5") -> Request:
        return Request(
            {"type": "http", "method": "GET", "path": "/", "headers": headers, "client": (peer, 1)}
        )

    assert (
        rate_limits.client_ip(
            _req([(b"x-real-ip", b"203.0.113.7"), (b"x-forwarded-for", b"1.1.1.1, 198.51.100.9")])
        )
        == "203.0.113.7"
    )
    assert (
        rate_limits.client_ip(
            _req([(b"x-real-ip", b"not-an-ip"), (b"x-forwarded-for", b"198.51.100.4, bogus")])
        )
        == "198.51.100.4"
    )
    assert rate_limits.client_ip(_req([(b"x-forwarded-for", b"bogus")], peer="10.0.0.8")) == "10.0.0.8"


def test_rate_limits_prune_respects_each_keys_own_window(monkeypatch):
    rate_limits.reset()
    now = 1_000.0
    monkeypatch.setattr(rate_limits.time, "monotonic", lambda: now)
    monkeypatch.setattr(rate_limits, "_MAX_KEYS", 5)
    monkeypatch.setattr(rate_limits, "_EVICT_TO", 3)

    # Long-window key (300s) gets 2 hits at t=1000.
    rate_limits.hit(("test_alert", "user-1"), 300.0, 2)
    rate_limits.hit(("test_alert", "user-1"), 300.0, 2)

    # Short-window keys (60s) created at t=1000.
    for i in range(4):
        rate_limits.hit(("search", f"ip-{i}"), 60.0, 10)

    # Advance 70s: short-window keys are expired, but the 300s key is still active.
    now = 1_070.0
    rate_limits.hit(("search", "ip-new"), 60.0, 10)
    assert ("test_alert", "user-1") in rate_limits._hits
    with pytest.raises(HTTPException) as exc:
        rate_limits.hit(("test_alert", "user-1"), 300.0, 2)
    assert exc.value.status_code == 429
    rate_limits.reset()


def test_rate_limits_is_thread_safe_under_concurrent_hits():
    rate_limits.reset()
    allowed = 0
    blocked = 0

    def _call(_i: int) -> bool:
        try:
            rate_limits.hit(("concurrent", "203.0.113.50"), 60.0, 15)
            return True
        except HTTPException as exc:
            assert exc.status_code == 429
            return False

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(_call, range(60)))
    allowed = sum(1 for r in results if r)
    blocked = sum(1 for r in results if not r)
    assert allowed == 15
    assert blocked == 45
    rate_limits.reset()
