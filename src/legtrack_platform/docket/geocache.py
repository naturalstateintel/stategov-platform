"""Geocode cache for addresses posted on agendas and meeting notices.

The same meeting room is geocoded once, not on every run: a match is kept 180
days and a no-match 30 days. A geocoder outage is never cached. The row is
keyed by a hash of the normalized address, and the address is not stored.

Only collectors use this. The /locate endpoint (a reader's own address) never
reads or writes it.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .geocode import GeocodeMatch
from .models import LocalGeocodeCache

log = logging.getLogger("docket.geocache")

MATCH_TTL = timedelta(days=180)
MISS_TTL = timedelta(days=30)


@dataclass
class Cached:
    matched: bool
    lat: float | None
    lng: float | None
    zip: str | None


def key(address: str) -> str:
    return hashlib.sha256(" ".join(address.lower().split()).encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


async def lookup(db: AsyncSession, address: str) -> Cached | None:
    """The cached answer, or None when there is none (or it expired). A
    database error is logged and treated as a miss; it never aborts the
    collector's transaction (savepoint)."""
    try:
        async with db.begin_nested():
            row = (
                await db.execute(
                    select(LocalGeocodeCache).where(LocalGeocodeCache.key == key(address))
                )
            ).scalar_one_or_none()
    except Exception as exc:
        log.warning("geocode cache unreadable (%s)", type(exc).__name__)
        return None
    if row is None or row.expires_at <= _now():
        return None
    return Cached(row.matched, row.lat, row.lng, row.zip)


async def remember(db: AsyncSession, address: str, match: GeocodeMatch | None) -> None:
    now = _now()
    values = {
        "key": key(address),
        "matched": match is not None,
        "lat": match.lat if match else None,
        "lng": match.lng if match else None,
        "zip": match.zip if match else None,
        "fetched_at": now,
        "expires_at": now + (MATCH_TTL if match else MISS_TTL),
    }
    stmt = pg_insert(LocalGeocodeCache).values(**values)
    stmt = stmt.on_conflict_do_update(
        index_elements=["key"], set_={k: v for k, v in values.items() if k != "key"}
    )
    try:
        async with db.begin_nested():
            await db.execute(stmt)
    except Exception as exc:
        log.warning("geocode cache unwritable (%s)", type(exc).__name__)
