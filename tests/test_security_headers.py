"""Every API response carries the security headers (security_headers.py), and the
app's CSP violation reports are logged without the page's query string."""

from __future__ import annotations

import logging

from fastapi.testclient import TestClient

from legtrack_platform import security_headers
from legtrack_platform.main import app
from legtrack_platform.security_headers import CSP, CSP_REPORT_MAX_BYTES

client = TestClient(app)


def _secured(r, *, csp=True):
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["strict-transport-security"].startswith("max-age=63072000")
    assert r.headers.get("content-security-policy") == (CSP if csp else None)


def test_json_html_and_error_responses_carry_the_headers():
    _secured(client.get("/health"))
    _secured(client.get("/api/no-such-route"))
    page = client.get("/api/email/unsubscribe", params={"token": "not-a-token"})
    assert page.headers["content-type"].startswith("text/html")
    _secured(page)
    _secured(client.post("/api/email/unsubscribe", content=b"x" * (65 * 1024)))


def test_cors_preflight_carries_the_headers():
    r = client.options(
        "/api/bills",
        headers={"Origin": "https://app.stategov.io", "Access-Control-Request-Method": "GET"},
    )
    _secured(r)


def test_swagger_and_openapi_are_disabled_by_default():
    for path in ("/docs", "/redoc", "/openapi.json"):
        r = client.get(path)
        assert r.status_code == 404
        _secured(r, csp=not path.startswith(("/docs", "/redoc")))


def test_swagger_pages_skip_only_the_csp_when_enabled(monkeypatch):
    from legtrack_platform.config import get_settings
    from legtrack_platform.main import create_app

    monkeypatch.setattr(get_settings(), "enable_openapi_docs", True)
    docs_client = TestClient(create_app())
    r = docs_client.get("/docs")
    assert r.status_code == 200
    _secured(r, csp=False)


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def test_csp_reports_are_logged_without_query_strings():
    # Alembic's fileConfig in the migrations fixture disables loggers that already exist.
    log, seen, was = security_headers.log, _Lines(), security_headers.log.disabled
    log.disabled = False
    log.addHandler(seen)
    try:
        _reports(seen.lines)
    finally:
        log.removeHandler(seen)
        log.disabled = was


def _reports(lines: list[str]) -> None:
    r = client.post(
        "/api/security/csp-report",
        content=(
            b'{"csp-report": {"document-uri": "https://app.stategov.io/review.html?t=SECRET",'
            b' "effective-directive": "script-src-elem",'
            b' "blocked-uri": "https://evil.example/x.js?q=1"}}'
        ),
        headers={"content-type": "application/csp-report"},
    )
    assert r.status_code == 204
    line = lines[-1]
    assert "directive=script-src-elem" in line
    assert "blocked=https://evil.example/x.js" in line
    assert "page=https://app.stategov.io/review.html" in line
    assert "SECRET" not in line and "q=1" not in line

    reporting_api = [{"type": "csp-violation", "body": {"effectiveDirective": "img-src", "blockedURL": "inline"}}]
    assert client.post("/api/security/csp-report", json=reporting_api).status_code == 204
    assert "directive=img-src blocked=inline" in lines[-1]

    assert client.post("/api/security/csp-report", content=b"not json").status_code == 204
    big = b"x" * (CSP_REPORT_MAX_BYTES + 1)
    assert client.post("/api/security/csp-report", content=big).status_code == 413
