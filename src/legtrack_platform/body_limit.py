"""Request-body size cap for the public, token-authenticated email routes.

`/api/email/*` is reachable without an account (unsubscribe, preferences,
signup, confirm), so it is where an anonymous caller can make the form parser
work. This middleware refuses an oversize body before any handler or parser
runs: a declared Content-Length over the cap is answered 413 without reading,
and a chunked body is cut off the moment it crosses the cap.

The largest legitimate post here is the preferences form (six radio rows, two
term textareas, a committee checklist), a few KB. The cap leaves ample room.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Message, Receive, Scope, Send

EMAIL_BODY_LIMIT_BYTES = 64 * 1024
# Signed-in shared reports: a 4 MB Word template as base64 is about 5.4 MB.
ORG_REPORT_BODY_LIMIT_BYTES = 6 * 1024 * 1024
# A report sent now by email, with its bills (report_send.py).
REPORT_SEND_BODY_LIMIT_BYTES = 1024 * 1024
# Unauthenticated draft bill stakeholder matching. Independent byte ceiling (512 KiB)
# alongside DraftMatchIn.text's 200,000-char ceiling: covers standard 200k-char ASCII and
# 2-byte UTF-8 bill drafts plus citations/subjects, while rejecting >512 KiB bodies with 413.
STAKEHOLDER_MATCH_BODY_LIMIT_BYTES = 512 * 1024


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
