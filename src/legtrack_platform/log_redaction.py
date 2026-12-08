"""Secret redaction for worker log output.

LegiScan's Pull API takes the API key (and each dataset's ``access_key``) as a
``?key=`` / ``?access_key=`` query parameter, so the secret rides inside every
request URL. httpx embeds that URL in an ``HTTPStatusError`` message on a non-2xx
response, and a ``logger.exception(...)`` over such an error writes the secret
into stdout / the Railway deploy logs at ERROR level. Silencing httpx's INFO
request logger does NOT close that path: the traceback is rendered by the
``Formatter`` from ``exc_info``, not by the httpx logger.

``RedactingFormatter`` scrubs secrets from the FULLY-formatted record — message,
args, and any exception traceback. A ``logging.Filter`` cannot do this because it
only sees ``record.msg``/``record.args``, never the formatted traceback string.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable

# Redact the value of any secret-bearing query parameter wherever it appears in
# formatted log output. Anchored on ``?``/``&`` so we only ever touch URL query
# strings, never prose like "primary key=foo". The value run stops at the next
# ``&``, whitespace, quote, or angle bracket — the boundaries a URL takes inside
# log lines and traceback text.
_QUERY_SECRET_RE = re.compile(r"(?i)([?&](?:access_key|api_key|key|token)=)[^&\s'\"<>]+")
# The private calendar feed carries its token in the PATH
# (/api/calendar/<token>.ics), which a query-parameter rule never sees.
_CALENDAR_PATH_RE = re.compile(r"(/calendar/)[A-Za-z0-9_-]{20,}((?:\.ics)?)")
# The calendar OAuth callback carries a one-time authorization code and the
# signed state in its query string; drop the whole query.
_OAUTH_CALLBACK_RE = re.compile(r"(/calendar/oauth/[A-Za-z0-9_-]+/callback)\?[^\s'\"<>]*")
_REPORT_PUBLIC_RE = re.compile(r"(/reports/public/)[A-Za-z0-9_-]{20,}")
_REDACTED = "<redacted>"


def redact_paths(text: str) -> str:
    """Strip calendar tokens, OAuth callback queries, and public report tokens from paths."""
    text = _OAUTH_CALLBACK_RE.sub(lambda m: m.group(1) + "?" + _REDACTED, text)
    text = _REPORT_PUBLIC_RE.sub(lambda m: m.group(1) + _REDACTED, text)
    return _CALENDAR_PATH_RE.sub(lambda m: m.group(1) + _REDACTED + m.group(2), text)

_DEFAULT_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class RedactingFormatter(logging.Formatter):
    """A ``logging.Formatter`` that strips known secrets from every emitted record.

    Redaction runs over the final formatted string (message + args + exception
    traceback), so it closes the ``httpx.HTTPStatusError`` leak that a
    record-level ``logging.Filter`` would miss.
    """

    def __init__(
        self, *args: object, literals: Iterable[str] = (), **kwargs: object
    ) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        # Exact secret values to scrub regardless of surrounding format (e.g. a
        # key that surfaces under an unexpected param name). Longest-first so an
        # embedded shorter secret can't leave a tail behind. Empties dropped.
        self._literals = sorted({s for s in literals if s}, key=len, reverse=True)

    def _redact(self, text: str) -> str:
        text = _QUERY_SECRET_RE.sub(lambda m: m.group(1) + _REDACTED, text)
        text = redact_paths(text)
        for literal in self._literals:
            text = text.replace(literal, _REDACTED)
        return text

    def format(self, record: logging.LogRecord) -> str:
        return self._redact(super().format(record))


def configure_secure_logging(
    *,
    level: int = logging.INFO,
    fmt: str = _DEFAULT_FORMAT,
    literals: Iterable[str] = (),
) -> None:
    """Install root logging with secret redaction for a worker entrypoint.

    Drop-in replacement for the usual ``logging.basicConfig`` call: installs a
    single ``StreamHandler`` whose formatter is a :class:`RedactingFormatter`,
    and silences httpx / httpcore request logging (which would otherwise emit
    keyed request URLs at INFO). Call once at process start.

    ``literals`` are exact secret strings (e.g. the configured API key) scrubbed
    anywhere they appear, in addition to the query-parameter pattern.
    """
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter(fmt, literals=literals))
    root = logging.getLogger()
    for existing in root.handlers[:]:
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)
    # Belt-and-suspenders: the formatter already scrubs these, but silencing the
    # request logger also cuts noise.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


class AccessPathRedactionFilter(logging.Filter):
    """Redacts calendar feed tokens from a record's message and args.

    uvicorn's access logger formats `"%s %s HTTP/%s" %d` with the full request
    path as an arg, and the web process does not run through
    ``configure_secure_logging``, so the path is scrubbed on the record itself
    before any handler formats it.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_paths(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(
                redact_paths(a) if isinstance(a, str) else a for a in record.args
            )
        elif isinstance(record.args, dict):
            record.args = {
                k: redact_paths(v) if isinstance(v, str) else v
                for k, v in record.args.items()
            }
        return True


_ACCESS_LOGGERS = ("uvicorn.access", "uvicorn.error", "gunicorn.access")


def install_access_log_redaction() -> None:
    """Attach the path filter to the web server's loggers. Idempotent."""
    for name in _ACCESS_LOGGERS:
        logger = logging.getLogger(name)
        if not any(isinstance(f, AccessPathRedactionFilter) for f in logger.filters):
            logger.addFilter(AccessPathRedactionFilter())
