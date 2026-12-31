"""Request-body size caps: one per public route group, and a default for the rest.

The first was for email. `/api/email/*` is reachable without an account (unsubscribe, preferences,
signup, confirm), so it is where an anonymous caller can make the form parser
work. This middleware refuses an oversize body before any handler or parser
runs: a declared Content-Length over the cap is answered 413 without reading,
and a chunked body is cut off the moment it crosses the cap.

The largest legitimate post here is the preferences form (six radio rows, two
term textareas, a committee checklist), a few KB. The cap leaves ample room.
"""

from __future__ import annotations

import asyncio
import hmac
from collections.abc import Awaitable, Callable

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .auth import verify_claims
from .config import get_settings

EMAIL_BODY_LIMIT_BYTES = 64 * 1024
# Signed-in shared reports: a 4 MB Word template as base64 is about 5.4 MB.
ORG_REPORT_BODY_LIMIT_BYTES = 6 * 1024 * 1024
# A report sent now by email, with its bills (report_send.py).
REPORT_SEND_BODY_LIMIT_BYTES = 1024 * 1024
# Unauthenticated draft bill stakeholder matching. Independent byte ceiling (512 KiB)
# alongside DraftMatchIn.text's 200,000-char ceiling: covers standard 200k-char ASCII and
# 2-byte UTF-8 bill drafts plus citations/subjects, while rejecting >512 KiB bodies with 413.
STAKEHOLDER_MATCH_BODY_LIMIT_BYTES = 512 * 1024
# Every other path (DefaultBodyLimitMiddleware), by who is calling.
DEFAULT_BODY_LIMIT_BYTES = 512 * 1024
SIGNED_IN_BODY_LIMIT_BYTES = 8 * 1024 * 1024
# A full embedding push is 512 vectors of 1,024 floats with their text.
SERVICE_BODY_LIMIT_BYTES = 32 * 1024 * 1024


class _BodyTooLargeError(Exception):
    pass


async def _send_413(send: Send) -> None:
    body = b"Request body too large"
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
                (b"connection", b"close"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class BodySizeLimitMiddleware:
    """Pure ASGI, so it sees the request before FastAPI reads the body."""

    def __init__(self, app: ASGIApp, *, path_prefix: str, max_bytes: int) -> None:
        self.app = app
        self.path_prefix = path_prefix
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(self.path_prefix):
            await self.app(scope, receive, send)
            return

        for name, value in scope["headers"]:
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = -1
                if declared < 0 or declared > self.max_bytes:
                    await _send_413(send)
                    return

        received = 0
        response_started = False

        async def capped_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise _BodyTooLargeError
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, capped_receive, tracking_send)
        except _BodyTooLargeError:
            if not response_started:
                await _send_413(send)


class DefaultBodyLimitMiddleware:
    """The cap on every path without a tighter one of its own.

    FastAPI reads and parses a body before it runs a route's sign-in or rate-limit
    checks, so without this anyone could make the parser work on any size. A caller
    whose credentials check out may declare more: `raised_limit` gets the headers
    and returns that caller's limit, or raises the HTTPException to answer with.
    A body with no declared length never gets more than `max_bytes`.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_bytes: int,
        raised_limit: Callable[[Headers], Awaitable[int]],
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.raised_limit = raised_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limit = self.max_bytes
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            try:
                declared = int(headers.get("content-length", "0"))
            except ValueError:
                declared = 0  # not a length; the plain cap below answers it
            if declared > limit:
                try:
                    limit = max(limit, await self.raised_limit(headers))
                except HTTPException as e:
                    refusal = JSONResponse({"detail": e.detail}, e.status_code, e.headers)
                    refusal.headers["connection"] = "close"
                    await refusal(scope, receive, send)
                    return
        capped = BodySizeLimitMiddleware(self.app, path_prefix="/", max_bytes=limit)
        await capped(scope, receive, send)


async def raised_body_limit(headers: Headers) -> int:
    """What this caller may send above the default: a service, a session, or nothing more."""
    s = get_settings()
    for name, expected in (
        ("x-stateleg-indexer-token", s.embed_indexer_token),
        ("x-stateleg-service-token", s.app_sync_token),
    ):
        if expected and hmac.compare_digest(headers.get(name, "").encode(), expected.encode()):
            return SERVICE_BODY_LIMIT_BYTES
    scheme, _, token = headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return DEFAULT_BODY_LIMIT_BYTES
    # Off the event loop: the first check of a signing key fetches it.
    await asyncio.to_thread(verify_claims, token.strip())
    return SIGNED_IN_BODY_LIMIT_BYTES
