"""Read-through cache of the Arkansas Watch API, the one copy every app reads.

Arkansas Watch (repo `sos-ethics-disclosure-data`, NSI's ethics product) stays
the system of record for Arkansas campaign-finance disclosures. It is a
DuckDB warehouse rebuilt from periodic SoS snapshots, served GET-only and
without auth. The core keeps one cached copy in `money_watch_cache`, keyed by
the canonical upstream path, so The Floor, The Whip and the paid MCP all read
the same figures and nobody calls Arkansas Watch directly.

- A cached record is fresh for FRESH_FOR. Past that, a read refetches; if
  Arkansas Watch is down the stale copy is served and marked `stale`.
- `fetched_at` is the honest "last updated from Arkansas Watch" time.
- 404s are cached too, so a missing filer does not hammer upstream.
- Upstream paths are built here from validated inputs only. The Watch API
  interpolates query values into SQL, so nothing user-shaped passes through
  unchecked.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..models import MoneyWatchCache

logger = logging.getLogger(__name__)

SOURCE_NAME = "Arkansas Watch"
FRESH_FOR = timedelta(hours=24)
# Only re-stamp requested_at this often, so cache hits stay read-only.
_TOUCH_EVERY = timedelta(hours=1)

# One canonical fetch per record; callers slice what they need from it.
FILER_TXN_LIMIT = 500
GROUP_TXN_LIMIT = 100
FILER_SEARCH_LIMIT = 50
GROUP_SEARCH_LIMIT = 25
TOP_FILERS_LIMIT = 50

_GROUP_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# Letters, digits, spaces and the punctuation real names carry.
_SEARCH = re.compile(r"^[A-Za-z0-9 .,&'()/-]{2,80}$")
FILER_ID_MAX = 2_147_483_647


class WatchNotFoundError(Exception):
    pass


class WatchUnavailableError(Exception):
    pass


class BadInputError(ValueError):
    pass


def valid_filer_id(v: Any) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError) as e:
        raise BadInputError("filer id must be a positive integer") from e
    if not 0 < n <= FILER_ID_MAX:
        raise BadInputError("filer id must be a positive integer")
    return n


def valid_group_id(v: str) -> str:
    if not _GROUP_ID.match(v or ""):
        raise BadInputError("invalid donor id")
    return v


def valid_search(q: str | None) -> str | None:
    """Normalized search text, or None when too short to search."""
    s = re.sub(r"\s+", " ", (q or "").strip())
    if len(s) < 2:
        return None
    if not _SEARCH.match(s):
        raise BadInputError("search may contain letters, digits, spaces and . , & ' ( ) / -")
    return s.lower()


def filer_path(filer_id: int) -> str:
    return f"/api/filers/{filer_id}?limit={FILER_TXN_LIMIT}"


def filer_search_path(q: str) -> str:
    return f"/api/filers?search={quote(q)}&limit={FILER_SEARCH_LIMIT}"


def top_filers_path() -> str:
    return f"/api/filers?limit={TOP_FILERS_LIMIT}"


def group_path(group_id: str) -> str:
    return f"/api/entity-groups/{quote(group_id)}?limit={GROUP_TXN_LIMIT}"


def group_search_path(q: str) -> str:
    return f"/api/entity-groups?search={quote(q)}&limit={GROUP_SEARCH_LIMIT}"


def record_path(path: str) -> str:
    """The Watch record locator without our fetch-size query."""
    return path.split("?", 1)[0]


def watch_base() -> str:
    return get_settings().arkansas_watch_api_base.rstrip("/")


@dataclass(frozen=True)
class Cached:
    path: str
    payload: Any
    fetched_at: datetime
    stale: bool

    @property
    def source(self) -> dict[str, str]:
        rec = record_path(self.path)
        return {"name": SOURCE_NAME, "record": rec, "url": f"{watch_base()}{rec}"}

    def meta(self) -> dict[str, Any]:
        return {
            "fetchedAt": self.fetched_at.isoformat(),
            "stale": self.stale,
            "source": self.source,
        }


def is_collection_path(path: str) -> bool:
    """Collection/search endpoints return `200 []` on zero matches, never 404."""
    return path.startswith("/api/filers?") or path.startswith("/api/entity-groups?")


def _is_railway_fallback_404(r: httpx.Response) -> bool:
    if r.headers.get("x-railway-fallback", "").lower() == "true":
        return True
    try:
        body = r.json()
    except ValueError:
        return False
    return (
        isinstance(body, dict)
        and body.get("status") == "error"
        and body.get("code") == 404
        and "application not found" in str(body.get("message", "")).lower()
    )


async def fetch_upstream(path: str) -> tuple[int, Any]:
    url = f"{watch_base()}{path}"
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(
                url,
                headers={"accept": "application/json", "user-agent": "stategov-core-money"},
            )
    except httpx.HTTPError as e:
        raise WatchUnavailableError(f"{path}: {type(e).__name__}") from e
    if r.status_code == 404:
        if _is_railway_fallback_404(r):
            raise WatchUnavailableError(f"{path}: upstream fallback 404 (service not found)")
        if is_collection_path(path):
            raise WatchUnavailableError(f"{path}: upstream 404 on collection endpoint")
        return 404, {}
    if r.status_code != 200:
        raise WatchUnavailableError(f"{path}: HTTP {r.status_code}")
    try:
        return 200, r.json()
    except ValueError as e:
        raise WatchUnavailableError(f"{path}: invalid JSON") from e


async def _store(
    db: AsyncSession, path: str, status: int, payload: Any, now: datetime, touch: bool
) -> None:
    stmt = pg_insert(MoneyWatchCache).values(
        path=path, status=status, payload=payload, fetched_at=now, requested_at=now
    )
    updates: dict[str, Any] = {"status": status, "payload": payload, "fetched_at": now}
    if touch:
        updates["requested_at"] = now
    stmt = stmt.on_conflict_do_update(index_elements=[MoneyWatchCache.path], set_=updates)
    await db.execute(stmt)
    await db.commit()


async def read_through(
    db: AsyncSession, path: str, *, max_age: timedelta = FRESH_FOR, touch: bool = True
) -> Cached:
    """The cached record at `path`, refetched from Arkansas Watch when stale.

    Raises WatchNotFoundError for an upstream 404 and WatchUnavailableError when
    upstream fails and there is no copy to fall back on.
    """
    now = datetime.now(UTC)
    row = (
        await db.execute(select(MoneyWatchCache).where(MoneyWatchCache.path == path))
    ).scalar_one_or_none()

    if (
        row is not None
        and now - row.fetched_at < max_age
        and not (row.status == 404 and is_collection_path(path))
    ):
        if touch and now - row.requested_at > _TOUCH_EVERY:
            row.requested_at = now
            await db.commit()
        if row.status == 404:
            raise WatchNotFoundError(path)
        return Cached(path, row.payload, row.fetched_at, stale=False)

    try:
        status, payload = await fetch_upstream(path)
    except WatchUnavailableError:
        if row is None or row.status == 404:
            raise
        logger.warning("arkansas watch unavailable; serving stale %s", path)
        return Cached(path, row.payload, row.fetched_at, stale=True)

    await _store(db, path, status, payload, now, touch)
    if status == 404:
        raise WatchNotFoundError(path)
    return Cached(path, payload, now, stale=False)
