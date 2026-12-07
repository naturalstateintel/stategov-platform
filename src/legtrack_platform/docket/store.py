"""Fetching sources and writing rows with an audit trail.

``upsert`` is the only way collectors write fact rows. On insert it just
writes. On update it compares each field and logs every change (old, new,
source) to ``local_change_log`` before overwriting, per the repo's
reconciliation policy: show the diff, never silently overwrite.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from datetime import UTC, date, datetime
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import polite
from .models import LocalChangeLog, LocalSourceDocument

log = logging.getLogger(__name__)

# The crawler's name, its page and a contact address (docket/polite.py).
USER_AGENT = polite.user_agent()


def http_client() -> httpx.AsyncClient:
    """A plain client for requests made on a reader's behalf (the /locate
    geocode). Collectors use ``crawler_client``."""
    return httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT},
        timeout=httpx.Timeout(60.0, connect=15.0),
        follow_redirects=True,
    )


def crawler_client(
    transport: httpx.AsyncBaseTransport | None = None, **polite_kwargs: Any
) -> httpx.AsyncClient:
    """The collectors' client: every request goes through the polite layer
    (one request per host bucket at a time, robots.txt, conditional GET, the
    breaker and the kill switches). ``transport`` replaces the network in tests.

    trust_env is off so a proxy variable cannot route requests around the layer.
    """
    if "hosts" not in polite_kwargs:
        from ..db import sessionmaker

        polite_kwargs["hosts"] = polite.DbHostStore(sessionmaker())
    if "cache" not in polite_kwargs:
        polite_kwargs["cache"] = polite.default_cache()
    return httpx.AsyncClient(
        transport=polite.PoliteTransport(transport or httpx.AsyncHTTPTransport(), **polite_kwargs),
        headers={"User-Agent": USER_AGENT},
        timeout=httpx.Timeout(60.0, connect=15.0),
        follow_redirects=True,
        trust_env=False,
    )


RETRIES = 3
RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_RETRY_AFTER = 60.0
_sleep = asyncio.sleep  # replaced in tests


def _retry_after(resp: httpx.Response, default: float) -> float:
    """Seconds the server asked us to wait (Retry-After in seconds), capped."""
    try:
        asked = float(resp.headers.get("retry-after", ""))
    except ValueError:
        return default
    return min(max(asked, default), MAX_RETRY_AFTER)


async def get_with_retry(client: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
    """GET with retry and backoff on network errors, 429 and 5xx.

    Waits 2s, then 4s (or the server's Retry-After, up to 60s). Returns the last
    response, whatever its status, so callers decide what a 404 means; raises
    the last network error when every attempt failed to connect.
    """
    delay = 2.0
    for attempt in range(1, RETRIES + 1):
        try:
            resp = await client.get(url, **kwargs)
        except polite.PoliteRefusal:
            raise  # paused, robots, breaker or cap: asking again changes nothing
        except httpx.TransportError as exc:
            if attempt == RETRIES:
                raise
            log.warning("GET %s failed (%s); retry %d", url, type(exc).__name__, attempt)
            await _sleep(delay)
        else:
            if resp.status_code not in RETRY_STATUS or attempt == RETRIES:
                return resp
            wait = _retry_after(resp, delay)
            log.warning(
                "GET %s answered %d; retry %d in %.0fs", url, resp.status_code, attempt, wait
            )
            await _sleep(wait)
        delay *= 2
    raise AssertionError("unreachable")


async def fetch_response(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str] | None = None,
    *,
    extensions: dict[str, Any] | None = None,
) -> httpx.Response:
    """GET with retry; raises on an error status. ``extensions`` tell the polite
    layer what the request is for (polite.extensions)."""
    if extensions:
        resp = await get_with_retry(client, url, headers=headers, extensions=extensions)
    else:
        resp = await get_with_retry(client, url, headers=headers)
    resp.raise_for_status()
    return resp


async def fetch(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str] | None = None,
    *,
    role: str | None = None,
) -> tuple[bytes, str]:
    ext = polite.extensions(role) if role else None
    resp = await fetch_response(client, url, headers, extensions=ext)
    return resp.content, resp.headers.get("content-type", "")


def served_from_cache(resp: httpx.Response) -> bool:
    """True when the polite layer answered from its copy without asking the
    site (a settled document between rechecks)."""
    return resp.extensions.get(polite.FROM) == "settled"


def sha256(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


_VOLATILE_HTML = re.compile(
    rb"<script\b.*?</script>|<style\b.*?</style>|<!--.*?-->"
    rb"|<input\b[^>]*type=[\"']?hidden[^>]*>"
    # BoardBook sometimes leaves an item's attachment list out of the page and
    # puts it back on the next request. We do not read attachments, so they
    # must not make the agenda look changed.
    rb"|<div class=\"[^\"]*\bAttachments\">.*?</ul>\s*</div>",
    re.I | re.S,
)

_SPACE = re.compile(rb"\s+")


def stable_html(content: bytes) -> bytes:
    """An HTML page without the parts that change on every request.

    BoardBook, for one, embeds a fresh anti-forgery token in each response,
    which made every fetch look like a new version of the agenda, and drops
    attachment lists at random.
    """
    return _SPACE.sub(b" ", _VOLATILE_HTML.sub(b"", content))


def _jsonable(v: Any) -> Any:
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, uuid.UUID):
        return str(v)
    return v


async def upsert_source(
    db: AsyncSession,
    *,
    url: str,
    kind: str,
    title: str | None = None,
    publisher: str | None = None,
    published_at: datetime | None = None,
    content: bytes | None = None,
    content_type: str | None = None,
    text: str | None = None,
    text_method: str | None = None,
    file_created_at: datetime | None = None,
    digest: str | None = None,
    retrieved: bool = True,
) -> LocalSourceDocument:
    """Insert or refresh a source document row, logging content changes.

    ``digest`` overrides the hash of ``content`` (get_doc passes the hash of
    the stable part of an HTML page). ``retrieved=False`` leaves retrieved_at
    alone: the bytes came from the polite layer's copy, not from the site.
    """
    now = datetime.now(UTC)
    if digest is None and content is not None:
        digest = sha256(content)
    row = (
        await db.execute(select(LocalSourceDocument).where(LocalSourceDocument.url == url))
    ).scalar_one_or_none()
    if row is None:
        row = LocalSourceDocument(
            url=url,
            kind=kind,
            title=title,
            publisher=publisher,
            published_at=published_at,
            retrieved_at=now,
            sha256=digest,
            content_type=content_type,
            text=text,
            text_method=text_method,
            changed_at=now,
            file_created_at=file_created_at,
        )
        db.add(row)
        await db.flush()
        return row
    if digest and row.sha256 and digest != row.sha256:
        db.add(
            LocalChangeLog(
                table_name="local_source_documents",
                row_id=str(row.id),
                field="sha256",
                old_value=row.sha256,
                new_value=digest,
                source_id=row.id,
            )
        )
        row.changed_at = now
    if row.changed_at is None:
        row.changed_at = row.created_at or now
    if retrieved:
        row.retrieved_at = now
    row.kind = kind
    if title is not None:
        row.title = title
    if publisher is not None:
        row.publisher = publisher
    if published_at is not None:
        row.published_at = published_at
    if digest is not None:
        row.sha256 = digest
    if content_type is not None:
        row.content_type = content_type
    if file_created_at is not None:
        row.file_created_at = file_created_at
    if text is not None:
        row.text = text
        row.text_method = text_method
    await db.flush()
    return row


async def upsert(
    db: AsyncSession,
    model: type,
    lookup: dict[str, Any],
    values: dict[str, Any],
    *,
    source_id: uuid.UUID | None = None,
    audit: bool = True,
) -> tuple[Any, bool]:
    """Select by ``lookup``; insert or update with ``values``.

    Returns (row, created). Changed fields are written to the change log when
    ``audit`` is set and the old value was not empty.
    """
    stmt = select(model)
    for k, v in lookup.items():
        stmt = stmt.where(getattr(model, k) == v)
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        row = model(**lookup, **values)
        db.add(row)
        await db.flush()
        return row, True
    pk = getattr(row, "id", None) or getattr(row, "item_id", None)
    for k, new in values.items():
        old = getattr(row, k)
        if old == new:
            continue
        if audit and old not in (None, "", [], {}):
            db.add(
                LocalChangeLog(
                    table_name=model.__tablename__,
                    row_id=str(pk),
                    field=k,
                    old_value=json.loads(json.dumps(old, default=_jsonable)),
                    new_value=json.loads(json.dumps(new, default=_jsonable)),
                    source_id=source_id,
                )
            )
        setattr(row, k, new)
    await db.flush()
    return row, False
