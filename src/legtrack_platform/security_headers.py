"""Response security headers for the API, and the app's CSP report sink.

Every response carries nosniff, no framing, no referrer and HSTS. The API's
own pages (the email unsubscribe and preferences forms) are plain HTML with
inline style attributes and same-origin form posts, so the policy below allows
exactly that and nothing else. FastAPI's /docs and /redoc pages load Swagger
from a CDN, so they get every header except the CSP.

POST /api/security/csp-report takes the browser's violation reports for the
StateGov app's Content-Security-Policy-Report-Only header
(stategov-one scripts/deploy/vercel.json) and logs one line per report, so the
policy can be tightened and then enforced from what real pages load.
"""

from __future__ import annotations

import json
import logging
import re
from urllib.parse import urlsplit

from fastapi import APIRouter, Request, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import rate_limits

log = logging.getLogger(__name__)

CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
    "frame-ancestors 'none'; base-uri 'none'"
)
HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"strict-transport-security", b"max-age=63072000; includeSubDomains"),
]
_NO_CSP = ("/docs", "/redoc")
CSP_REPORT_PATH = "/api/security/csp-report"
CSP_REPORT_MAX_BYTES = 16 * 1024
CSP_REPORT_WINDOW_S = 60.0
CSP_REPORT_PER_IP = 60
_LOG_CTRL_RE = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]+")


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        extra = list(HEADERS)
        if scope["path"] in {"/api/org/settings", "/api/me"} or scope["path"].startswith(
            (
                "/admin/editorial-overlays",
                "/api/admin/editorial-overlays",
                "/api/operator/overlays",
                "/api/service/org-ai-policy/",
            )
        ):
            extra.append((b"cache-control", b"private, no-store"))
        if not scope["path"].startswith(_NO_CSP):
            extra.append((b"content-security-policy", CSP.encode()))

        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                have = {k.lower() for k, _ in message.get("headers", [])}
                message["headers"] = list(message.get("headers", [])) + [
                    (k, v) for k, v in extra if k not in have
                ]
            await send(message)

        await self.app(scope, receive, with_headers)


router = APIRouter()


def _clean_log(value: object, limit: int) -> str:
    """Strip control chars (CR/LF/NUL/TAB) so untrusted report fields cannot forge log lines."""
    if not isinstance(value, str):
        return ""
    return _LOG_CTRL_RE.sub(" ", value).strip()[:limit]


def _where(uri: object) -> str:
    """A report's URL without its query or fragment: review links carry their token there."""
    if not isinstance(uri, str):
        return ""
    if "://" not in uri:
        try:
            path = urlsplit(uri).path
        except ValueError:
            path = uri.split("?", 1)[0].split("#", 1)[0]
        return _clean_log(path, 40)
    try:
        p = urlsplit(uri)
    except ValueError:
        return ""
    return _clean_log(f"{p.scheme}://{p.netloc}{p.path}", 200)


@router.post("/security/csp-report", status_code=204)
async def csp_report(request: Request) -> Response:
    rate_limits.hit(
        ("csp_report", rate_limits.client_ip(request)),
        CSP_REPORT_WINDOW_S,
        CSP_REPORT_PER_IP,
        message="Too many CSP reports.",
    )
    try:
        body = json.loads(await request.body() or b"null")
    except (ValueError, UnicodeDecodeError):
        return Response(status_code=204)
    # report-uri sends {"csp-report": {...}}; the Reporting API sends a list of {"body": {...}}.
    reports = body if isinstance(body, list) else [body]
    for r in reports[:20]:
        if not isinstance(r, dict):
            continue
        r = r.get("csp-report") or r.get("body") or {}
        if not isinstance(r, dict):
            continue
        directive = r.get("effective-directive") or r.get("effectiveDirective") or r.get("violated-directive")
        blocked = r.get("blocked-uri") or r.get("blockedURL")
        page = r.get("document-uri") or r.get("documentURL")
        log.warning(
            "csp-report directive=%s blocked=%s page=%s",
            _clean_log(str(directive) if directive is not None else "", 60),
            _where(blocked),
            _where(page),
        )
    return Response(status_code=204)
