"""Nightly Deep Audit regression tests (SEC-013):
- Per-IP rate limits on GET /api/search/global & GET /api/search/global/summary (rightmost XFF).
- Body size cap, Pydantic field bounds, and per-IP rate limit on POST /api/stakeholders/match.
- Per-IP rate limit and control-char log-injection sanitization on POST /api/security/csp-report.
- Per-user rate limit on POST /api/me/test-alert.
- Hard memory cap on rate_limits._hits under high-cardinality key floods.
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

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


def test_global_search_summary_rate_limit_blocks_before_generation(monkeypatch):
    rate_limits.reset()
    monkeypatch.setattr(ai_content, "SEARCH_SUMMARY_PER_IP", 2)
    calls = 0

    async def _fake_summary(_db, *, key, q, run_search):
        nonlocal calls
        calls += 1
        return None, "off"

    monkeypatch.setattr(ai_content, "summary_for_search", _fake_summary)
    c = _client_with_dummy_db()
    try:
        for i in range(2):
            r = c.get(
                "/api/search/global/summary",
                params={"q": f"tax policy {i}"},
                headers={"X-Forwarded-For": f"198.51.100.{i}, 203.0.113.88"},
            )
            assert r.status_code == 200
        blocked = c.get(
            "/api/search/global/summary",
            params={"q": "tax policy 99"},
            headers={"X-Forwarded-For": "198.51.100.200, 203.0.113.88"},
        )
        assert blocked.status_code == 429
        assert calls == 2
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
        # 1. Oversize raw body rejected by BodySizeLimitMiddleware (413)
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
                    "effective-directive": "script-src\r\nFORGED INFO fake=1",
                    "blocked-uri": "https://evil.example/a\nb?token=secret",
                    "document-uri": "https://[malformed-ipv6",
                }
            },
            headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.66"},
        )
        assert r1.status_code == 204
        assert len(seen.lines) == 1
        assert "\n" not in seen.lines[0] and "\r" not in seen.lines[0]
        assert "token=secret" not in seen.lines[0]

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
