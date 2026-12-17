"""Wave 1 security regression tests (SEC-001, SEC-002, SEC-007)."""

from __future__ import annotations

from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request
import pytest

from legtrack_platform import org_audit, rate_limits
from legtrack_platform.api import docket as docket_api
from legtrack_platform.config import get_settings
from legtrack_platform.main import app


def _make_request(xff: str | None = None, peer: str = "10.0.0.5") -> Request:
    headers = []
    if xff is not None:
        headers.append((b"x-forwarded-for", xff.encode("latin-1")))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/search/semantic",
            "headers": headers,
            "client": (peer, 12345),
        }
    )


def test_client_ip_uses_rightmost_xff_across_rate_limits_docket_and_audit():
    req = _make_request("198.51.100.1, 203.0.113.9")
    assert rate_limits.client_ip(req) == "203.0.113.9"
    assert docket_api._client_ip(req) == "203.0.113.9"
    assert org_audit.client_ip({"x-forwarded-for": "198.51.100.1, 203.0.113.9"}, "10.0.0.5") == "203.0.113.9"

    req_direct = _make_request(None, peer="10.0.0.9")
    assert rate_limits.client_ip(req_direct) == "10.0.0.9"
    assert docket_api._client_ip(req_direct) == "10.0.0.9"
    assert org_audit.client_ip({}, "10.0.0.9") == "10.0.0.9"


def test_spoofed_leftmost_xff_cannot_bypass_rate_limit():
    rate_limits.reset()
    for i in range(3):
        req = _make_request(f"198.51.100.{i}, 203.0.113.42")
        rate_limits.hit(("test_bucket", rate_limits.client_ip(req)), 60.0, 3)
    req_4 = _make_request("198.51.100.99, 203.0.113.42")
    with pytest.raises(HTTPException) as exc:
        rate_limits.hit(("test_bucket", rate_limits.client_ip(req_4)), 60.0, 3)
    assert exc.value.status_code == 429


def test_twilio_webhook_returns_503_when_token_unset(monkeypatch):
    monkeypatch.setattr(get_settings(), "twilio_auth_token", "")
    c = TestClient(app)
    r = c.post("/api/webhooks/twilio/sms", data={"From": "+15015550199", "Body": "STOP"})
    assert r.status_code == 503


def test_semantic_search_rate_limit_blocks_burst(monkeypatch):
    from legtrack_platform.api import semantic_search

    rate_limits.reset()
    monkeypatch.setattr(semantic_search, "SEMANTIC_SEARCH_PER_IP", 2)

    async def _fail_embed(_q: str):
        raise semantic_search.EmbedUnavailableError("offline")

    monkeypatch.setattr(semantic_search, "embed_query", _fail_embed)
    c = TestClient(app)
    h1 = {"X-Forwarded-For": "1.1.1.1, 203.0.113.77"}
    h2 = {"X-Forwarded-For": "2.2.2.2, 203.0.113.77"}
    h3 = {"X-Forwarded-For": "3.3.3.3, 203.0.113.77"}
    assert c.get("/api/search/semantic?q=school", headers=h1).status_code == 503
    assert c.get("/api/search/semantic?q=school", headers=h2).status_code == 503
    r3 = c.get("/api/search/semantic?q=school", headers=h3)
    assert r3.status_code == 429
