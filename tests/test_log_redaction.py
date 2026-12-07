"""Regression tests for the LegiScan API-key log leak.

LegiScan passes the API key as a `?key=` query param, so it rides inside every
request URL. httpx embeds that URL in `HTTPStatusError` messages, and a
`logger.exception(...)` over such an error would write the key into the deploy
logs. Two layers close this: the `_legiscan_get` chokepoint re-raises a
URL-free error, and `RedactingFormatter` scrubs any keyed URL that still reaches
the log boundary (including exception tracebacks).
"""

from __future__ import annotations

import io
import logging

import httpx
import pytest

from legtrack_platform.log_redaction import RedactingFormatter
from legtrack_platform.workers.legiscan_versions_ingester import _legiscan_get


def _format(record_fn, *, literals=()) -> str:
    """Run a logging call through a RedactingFormatter and return the output."""
    logger = logging.getLogger("test_log_redaction")
    logger.handlers.clear()
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(RedactingFormatter("%(message)s", literals=literals))
    logger.addHandler(handler)
    try:
        record_fn(logger)
    finally:
        logger.removeHandler(handler)
    return stream.getvalue()


def test_formatter_scrubs_key_in_plain_message() -> None:
    out = _format(
        lambda log: log.warning(
            "fetch failed for https://api.legiscan.com/?key=SUPERSECRET&op=getBill"
        )
    )
    assert "SUPERSECRET" not in out
    assert "key=<redacted>" in out


def test_formatter_scrubs_access_key_too() -> None:
    out = _format(
        lambda log: log.warning("https://api.legiscan.com/?op=getDataset&access_key=DSKEY")
    )
    assert "DSKEY" not in out
    assert "access_key=<redacted>" in out


def test_formatter_scrubs_key_inside_exception_traceback() -> None:
    """The realistic leak: httpx.HTTPStatusError's message embeds the keyed URL,
    and logger.exception() renders it into the traceback the formatter sees."""

    def emit(log: logging.Logger) -> None:
        request = httpx.Request(
            "GET", "https://api.legiscan.com/?key=URLSECRET&op=getBill&id=42"
        )
        response = httpx.Response(403, request=request)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError:
            log.exception("legiscan call failed")

    out = _format(emit)
    assert "URLSECRET" not in out
    assert "<redacted>" in out


def test_formatter_scrubs_literal_secret_anywhere() -> None:
    out = _format(
        lambda log: log.error("bare token LITERALSECRET surfaced"),
        literals=["LITERALSECRET", ""],  # empty is ignored
    )
    assert "LITERALSECRET" not in out
    assert "<redacted>" in out


def test_formatter_leaves_benign_key_equals_alone() -> None:
    out = _format(lambda log: log.info("ordered by primary key=bill_id"))
    assert "primary key=bill_id" in out


def test_httpx_request_logging_silenced_at_import() -> None:
    """Importing the request module must silence httpx's INFO request logging so
    a direct poll_once() call (bypassing main()/configure_secure_logging) cannot
    leak the keyed URL httpx logs on every request."""
    import legtrack_platform.workers.legiscan_versions_ingester  # noqa: F401

    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


async def test_legiscan_get_raises_url_free_error_on_http_status(monkeypatch) -> None:
    """The chokepoint converts httpx.HTTPStatusError (which carries the keyed
    URL) into a RuntimeError with only op + status code, context suppressed."""
    import legtrack_platform.workers.legiscan_versions_ingester as vi

    # Neutralize the in-process usage counter so this test doesn't perturb the
    # global _pending_calls that test_legiscan_usage asserts on.
    monkeypatch.setattr(vi, "count_call", lambda *a, **k: None)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"status": "ERROR"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(RuntimeError) as excinfo:
            await _legiscan_get(client, "SUPERSECRETKEY", "getBill", id=42)

    err = excinfo.value
    assert "SUPERSECRETKEY" not in str(err)
    assert str(err) == "legiscan getBill: HTTP 403"
    # `raise ... from None` suppresses the chained HTTPStatusError so its
    # URL-bearing message never renders in a traceback.
    assert err.__cause__ is None
    assert err.__suppress_context__ is True
