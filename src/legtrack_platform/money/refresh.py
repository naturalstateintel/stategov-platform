"""Keeps the Arkansas Watch cache current (money/watch.py).

Runs inside the platform-api web process, once per
`money_refresh_interval_seconds`. Each tick:

1. Re-resolves every AR legislator to a Candidate filer when the last match is
   older than FRESH_FOR (money_legislator_filers).
2. Warms each matched legislator's filer record, so a profile never waits on
   Arkansas Watch.
3. Refetches any other cached record that went stale and was read in the last
   REFRESH_WINDOW. Records nobody reads simply age out of refresh.

One replica runs a tick at a time, guarded by a Postgres advisory lock.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..db import engine, sessionmaker
from ..models import Legislator, MoneyLegislatorFiler, MoneyWatchCache
from . import watch
from .match import pick_candidate_filer, strip_name_suffix

logger = logging.getLogger(__name__)

REFRESH_WINDOW = timedelta(days=14)
STALE_BATCH = 200
_LOCK_KEY = 0x6D6F6E6579  # 'money'


@dataclass
class TickStats:
    matched: int = 0
    unmatched: int = 0
    warmed: int = 0
    refreshed: int = 0
    errors: list[str] = field(default_factory=list)


async def match_legislator(db: AsyncSession, leg: Legislator) -> MoneyLegislatorFiler:
    """Resolve one legislator and upsert the result. Raises WatchUnavailableError."""
    now = datetime.now(UTC)
    filer_id = name = confidence = None
    alternates = 0
    try:
        q = watch.valid_search(strip_name_suffix(leg.last_name))
    except watch.BadInputError:
        q = None
    if q:
        cached = await watch.read_through(db, watch.filer_search_path(q), touch=False)
        m = pick_candidate_filer(list(cached.payload or []), leg.first_name, leg.last_name)
        if m:
            filer_id = int(m.filer["filer_id"])
            name = m.filer.get("committee_name")
            confidence = m.confidence
            alternates = m.alternates
    values = {
        "legislator_id": leg.id,
        "filer_id": filer_id,
        "filer_name": name,
        "confidence": confidence,
        "alternates": alternates,
        "matched_at": now,
    }
    stmt = pg_insert(MoneyLegislatorFiler).values(**values)
    stmt = stmt.on_conflict_do_update(
        index_elements=[MoneyLegislatorFiler.legislator_id],
        set_={k: v for k, v in values.items() if k != "legislator_id"},
    )
    await db.execute(stmt)
    await db.commit()
    return MoneyLegislatorFiler(**values)


async def legislator_match(
    db: AsyncSession, legislator_id: uuid.UUID
) -> MoneyLegislatorFiler | None:
    """The stored match, resolved on demand when missing or stale."""
    row = await db.get(MoneyLegislatorFiler, legislator_id)
    if row is not None and datetime.now(UTC) - row.matched_at < watch.FRESH_FOR:
        return row
    leg = await db.get(Legislator, legislator_id)
    if leg is None:
        return None
    try:
        return await match_legislator(db, leg)
    except watch.WatchUnavailableError:
        if row is not None:
            return row
        raise


async def refresh_matches(db: AsyncSession, stats: TickStats) -> None:
    oldest = await db.scalar(select(func.min(MoneyLegislatorFiler.matched_at)))
    legs = (
        (await db.execute(select(Legislator).where(Legislator.jurisdiction == "AR")))
        .scalars()
        .all()
    )
    have = await db.scalar(select(func.count()).select_from(MoneyLegislatorFiler))
    if oldest and have >= len(legs) and datetime.now(UTC) - oldest < watch.FRESH_FOR:
        return
    for leg in legs:
        try:
            m = await match_legislator(db, leg)
        except watch.WatchUnavailableError as e:
            stats.errors.append(str(e))
            continue
        if m.filer_id:
            stats.matched += 1
        else:
            stats.unmatched += 1


async def warm_matched_filers(db: AsyncSession, stats: TickStats) -> None:
    ids = (
        (
            await db.execute(
                select(MoneyLegislatorFiler.filer_id).where(
                    MoneyLegislatorFiler.filer_id.is_not(None)
                )
            )
        )
        .scalars()
        .all()
    )
    for filer_id in sorted(set(ids)):
        try:
            await watch.read_through(db, watch.filer_path(filer_id), touch=False)
            stats.warmed += 1
        except watch.WatchNotFoundError:
            continue
        except watch.WatchUnavailableError as e:
            stats.errors.append(str(e))


async def refresh_stale(db: AsyncSession, stats: TickStats) -> None:
    now = datetime.now(UTC)
    paths = (
        (
            await db.execute(
                select(MoneyWatchCache.path)
                .where(
                    MoneyWatchCache.fetched_at < now - watch.FRESH_FOR,
                    MoneyWatchCache.requested_at > now - REFRESH_WINDOW,
                )
                .order_by(MoneyWatchCache.fetched_at)
                .limit(STALE_BATCH)
            )
        )
        .scalars()
        .all()
    )
    for path in paths:
        try:
            await watch.read_through(db, path, touch=False)
            stats.refreshed += 1
        except watch.WatchNotFoundError:
            continue
        except watch.WatchUnavailableError as e:
            stats.errors.append(str(e))


async def tick() -> TickStats | None:
    """One refresh pass, or None when another replica holds the lock."""
    stats = TickStats()
    async with engine().connect() as lock_conn:
        got = await lock_conn.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": _LOCK_KEY})
        if not got:
            return None
        try:
            async with sessionmaker()() as db:
                await refresh_matches(db, stats)
                await warm_matched_filers(db, stats)
                await refresh_stale(db, stats)
        finally:
            await lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _LOCK_KEY})
    logger.info(
        "money refresh: matched=%d unmatched=%d warmed=%d refreshed=%d errors=%d",
        stats.matched,
        stats.unmatched,
        stats.warmed,
        stats.refreshed,
        len(stats.errors),
    )
    return stats


async def run_forever() -> None:
    interval = max(60, get_settings().money_refresh_interval_seconds)
    await asyncio.sleep(30)
    while True:
        try:
            await tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("money refresh tick failed")
        await asyncio.sleep(interval)
