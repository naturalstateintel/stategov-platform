"""Job heartbeats for The Square's docket jobs (read by ``GET /api/docket/health``).

One ``local_heartbeats`` row per job, upserted when the job finishes:

- ``docket-ingester``: one whole ingest run (``ingest.run_once``).
- ``ingest:<step>``: one collector step (``ingest.checked``), so the board can
  see which body's collector last worked.
- ``docket-alerts``: one alerts run (``alerts.run_once``).

``next_due_at`` is when the job's loop will start it again (finish time plus
its interval). The web service cannot see the ingester's interval, so the job
writes it; the health endpoint calls a job late once that time has passed by
more than ``ledger.HEARTBEAT_GRACE``.

A heartbeat is bookkeeping. Writing one never stops or fails the job it
describes: every write is best-effort, inside a savepoint, and a failure is
only logged (for example while the migration has not reached this database).
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base, sessionmaker
from ..models import _updated_at

log = logging.getLogger(__name__)

INGESTER = "docket-ingester"
ALERTS = "docket-alerts"
STEP_PREFIX = "ingest:"

# ok: the job finished with no failure; partial: it finished, some parts failed;
# failed: it stopped on an error.
SUCCESS = ("ok", "partial")


class LocalHeartbeat(Base):
    __tablename__ = "local_heartbeats"

    job: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_status: Mapped[str | None] = mapped_column(String(16))
    last_note: Mapped[str | None] = mapped_column(Text)
    # Small counts only (the run's stats dict); never addresses or device data.
    last_stats: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    next_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    runs_ok: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    runs_failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = _updated_at()


def _counts(stats: dict | None) -> dict:
    """Keep only flat numeric counters, so nothing else reaches a public page."""
    out = {}
    for k, v in (stats or {}).items():
        if isinstance(k, str) and isinstance(v, int | float) and not isinstance(v, bool):
            out[k[:64]] = v
    return out


async def beat(
    db: AsyncSession,
    job: str,
    *,
    started_at: datetime,
    finished_at: datetime,
    status: str,
    note: str | None = None,
    stats: dict | None = None,
    next_due_at: datetime | None = None,
) -> bool:
    """Upsert one job's heartbeat in ``db`` (the caller commits). True if written."""
    ok = status in SUCCESS
    t = LocalHeartbeat.__table__
    values = {
        "job": job[:64],
        "last_started_at": started_at,
        "last_finished_at": finished_at,
        "last_status": status,
        "last_note": note,
        "last_stats": _counts(stats),
        "next_due_at": next_due_at,
        "runs_ok": 1 if ok else 0,
        "runs_failed": 0 if ok else 1,
    }
    if ok:
        values["last_success_at"] = finished_at
    update = {
        "last_started_at": started_at,
        "last_finished_at": finished_at,
        "last_status": status,
        "last_note": note,
        "last_stats": values["last_stats"],
        "next_due_at": next_due_at,
        "updated_at": finished_at,
        "runs_ok": t.c.runs_ok + values["runs_ok"],
        "runs_failed": t.c.runs_failed + values["runs_failed"],
    }
    if ok:
        update["last_success_at"] = finished_at
    stmt = insert(t).values(**values).on_conflict_do_update(index_elements=["job"], set_=update)
    try:
        async with db.begin_nested():
            await db.execute(stmt)
    except Exception:
        log.warning("docket heartbeat for %s not written", job, exc_info=True)
        return False
    return True


async def record(job: str, **kwargs) -> bool:
    """``beat`` in its own session and transaction, for a job's outer loop."""
    try:
        async with sessionmaker()() as db:
            written = await beat(db, job, **kwargs)
            await db.commit()
            return written
    except Exception:
        log.warning("docket heartbeat for %s not written", job, exc_info=True)
        return False
