"""The Square's job queue (master plan 2.4, statewide WS4).

    python -m legtrack_platform.docket.jobs status   # what is queued, running and due

The ingester runs this in place of its 6-hour loop when DOCKET_JOB_QUEUE=1
(``ingest.main``). Off by default: with the flag off nothing reads or writes
these tables and the serial loop runs as before.

How it works:

- Every job is a ``local_jobs`` row with its due time. A scheduler tick
  (every minute) plans the next job for each ingest step from the last
  finished check and ``cadence.next_check``. Due times live in the database,
  so a restart or a deploy starts no crawl: it runs only what is due.
- Workers (16 by default) claim due jobs with SELECT ... FOR UPDATE SKIP
  LOCKED. A job names its politeness buckets (the polite layer's host
  buckets for its sources); a job waits while a running job holds any of its
  buckets, so no bucket has two jobs at once, across processes too. Inside one
  process all workers share one crawler client, whose buckets let one request
  per bucket go at a time (polite.py), so a host the sources do not name (a
  video page, the geocoder) still sees one request at a time.
- ``summarize_batch`` holds the bucket ``*``: it runs alone, and while it is
  due no new check starts. The serial loop never summarized during a crawl,
  and a summary written while a check rewrites the same item would be stale.
- A running job holds a lease (renewed every minute). A worker that dies
  leaves its lease to expire; the tick puts the job back in the queue.
  SIGTERM (a deploy) puts running jobs back at once.
- Each check writes one ``local_source_checks`` row: outcome, failure class,
  requests, bytes, 304s, cache hits, new documents.

Job kinds are the plan's eight. Today only ``check_source`` (one ingest step,
all its sources) and ``summarize_batch`` are planned; the others are reserved
for WS6, WS7 and WS9.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlalchemy import case, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ..config import get_settings
from ..db import sessionmaker
from . import cadence, geo_spine, heartbeat, ingest, key_balance, polite
from .models import LocalBodySource, LocalJob, LocalSourceCheck
from .parsing import CHICAGO
from .registry import LAYERS
from .store import crawler_client

log = logging.getLogger(__name__)

FLAG = "DOCKET_JOB_QUEUE"
KINDS = (
    "check_source",
    "fetch_doc",
    "ocr_doc",
    "extract_meeting",
    "summarize_batch",
    "geocode",
    "records_request_due",
    "records_followup_due",
)
WORKERS = int(os.environ.get("DOCKET_JOB_WORKERS", "16"))
# A running job's lease, and how often its worker renews it.
LEASE = timedelta(minutes=30)
RENEW_EVERY = 60.0
TICK_SECONDS = 60.0
# How long an idle worker waits before it asks for a job again.
IDLE_SECONDS = 5.0
# Waits before the 2nd, 3rd... attempt of a job that failed for a passing reason.
BACKOFF = (timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2))
MAX_ATTEMPTS = 3
# Failure classes worth another attempt soon. A refusal (paused, robots,
# breaker, daily cap) or a 4xx waits for the next scheduled check instead.
TRANSIENT = frozenset({"timeout", "unreachable", "http_5xx", "error"})
KEEP_JOBS = timedelta(days=30)
KEEP_CHECKS = timedelta(days=90)
PRUNE_EVERY = timedelta(hours=1)
# The ingester's heartbeat: the health board calls it late after
# ledger.HEARTBEAT_GRACE past next_due_at.
BEAT_EVERY = timedelta(minutes=10)
BALANCE_EVERY = timedelta(hours=3)
BALANCE_STALE_SECONDS = int(timedelta(hours=12).total_seconds())
EXCLUSIVE = "*"
SUMMARIES_KEY = "summarize_batch"
# One constant for pg_advisory_xact_lock: claims take turns, so two claimers
# never both see a bucket free.
CLAIM_LOCK = 0x5D0C_4E75
PRIORITY = {
    "upcoming_meeting": 20,
    "minutes_watch": 10,
    "discovery": 10,
    "settled": 5,
    "platform_folders": 5,
}
OPEN = ("queued", "running")


def utcnow() -> datetime:
    """The queue's clock (replaced in tests)."""
    return datetime.now(UTC)


def check_key(step: str) -> str:
    return f"check_source:{step}"


def bucket_of(url: str, config: polite.PoliteConfig) -> str | None:
    """The polite layer's bucket for a URL's host; None for an exempt host."""
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return None
    rule = config.rule(host)
    return None if rule.exempt else rule.bucket


def failure_class(exc: BaseException | None) -> str | None:
    if exc is None:
        return None
    if isinstance(exc, polite.PoliteRefusal):
        return exc.reason
    if isinstance(exc, httpx.HTTPStatusError):
        return "http_4xx" if exc.response.status_code < 500 else "http_5xx"
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.TransportError):
        return "unreachable"
    return "error"


@dataclass
class Spec:
    """One job the scheduler wants queued."""

    kind: str
    key: str
    due_at: datetime
    step: str | None = None
    body_id: Any = None
    buckets: list[str] = field(default_factory=list)
    cadence_class: str | None = None
    priority: int = 0


@dataclass
class Result:
    """What one job did, for its row and its check row."""

    outcome: str  # ok | partial | failed
    started_at: datetime
    finished_at: datetime
    step: str | None = None
    body_id: Any = None
    failure: BaseException | None = None
    note: str | None = None
    changed: bool = False
    new_docs: int = 0
    stats: dict[str, int] = field(default_factory=dict)
    tally: polite.Tally | None = None
    # False for a job that is not a check of sources (summaries).
    check: bool = True


@dataclass
class Job:
    id: int
    kind: str
    key: str
    step: str | None
    body_id: Any
    attempts: int
    max_attempts: int
    payload: dict


async def _wait(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), seconds)


async def body_facts(db: AsyncSession, today: date) -> dict[Any, cadence.BodyFacts]:
    """Each body's meeting facts for ``cadence.next_check``, in one query."""
    rows = await db.execute(
        text(
            """
            SELECT body_id,
                   min(meeting_date) FILTER (WHERE meeting_date >= :today) AS next_meeting,
                   max(meeting_date) FILTER (WHERE meeting_date < :today) AS last_meeting,
                   coalesce(bool_or(meeting_date BETWEEN :watch_from AND :watch_until
                                    AND minutes_source_id IS NULL), false) AS awaiting
            FROM local_meetings
            WHERE status IS DISTINCT FROM 'cancelled'
            GROUP BY body_id
            """
        ),
        {
            "today": today,
            "watch_from": today - cadence.MINUTES_WATCH_UNTIL,
            "watch_until": today - cadence.MINUTES_WATCH_FROM,
        },
    )
    return {r.body_id: cadence.BodyFacts(r.next_meeting, r.last_meeting, r.awaiting) for r in rows}


class Queue:
    """The job queue over one database. ``sessions`` and ``client`` are
    injected so tests can point the queue at the test database and a fake web."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        client: httpx.AsyncClient | None = None,
        *,
        use_ocr: bool = True,
        summaries: bool = True,
        name: str | None = None,
        config: polite.PoliteConfig | None = None,
    ) -> None:
        self.sessions = sessions
        self.client = client
        self.use_ocr = use_ocr
        self.summaries = summaries
        self.name = (name or f"{socket.gethostname()}:{os.getpid()}")[:80]
        self.config = config or polite.PoliteConfig.from_env()
        self.handlers: dict[str, Callable[[Job], Awaitable[Result]]] = {
            "check_source": self.run_check,
            "summarize_batch": self.run_summaries,
        }
        self.counts: dict[str, int] = {}
        self.started_at = utcnow()

    def bump(self, key: str, n: int = 1) -> None:
        self.counts[key] = self.counts.get(key, 0) + n

    # -- planning ----------------------------------------------------------

    async def specs(self, db: AsyncSession, now: datetime) -> list[Spec]:
        """The next job of every recurring key, from the last finished check."""
        bodies = await ingest.load_bodies(db)
        sources = (
            (
                await db.execute(
                    select(LocalBodySource).where(
                        LocalBodySource.collector.in_(list(ingest.STEP_BODY))
                    )
                )
            )
            .scalars()
            .all()
        )
        by_step: dict[str, list[LocalBodySource]] = {}
        for s in sources:
            by_step.setdefault(s.collector, []).append(s)
        facts = await body_facts(db, now.astimezone(CHICAGO).date())
        last = dict(
            (
                await db.execute(
                    select(LocalJob.key, func.max(LocalJob.finished_at))
                    .where(LocalJob.status.in_(("done", "failed")))
                    .group_by(LocalJob.key)
                )
            ).all()
        )
        ingester_last = await db.scalar(
            select(heartbeat.LocalHeartbeat.last_finished_at).where(
                heartbeat.LocalHeartbeat.job == heartbeat.INGESTER
            )
        )

        def latest(*times: datetime | None) -> datetime | None:
            seen = [t for t in times if t is not None]
            return max(seen) if seen else None

        out: list[Spec] = []
        for step, slug in ingest.STEP_BODY.items():
            body = bodies.get(slug)
            if body is None:
                continue
            key = check_key(step)
            step_sources = by_step.get(step, [])
            roles = {r for s in step_sources for r in (s.roles or [])} or {"agenda"}
            due, cls = cadence.next_check(
                latest(last.get(key), body.checked_at),
                now,
                facts.get(body.id, cadence.BodyFacts()),
                roles,
            )
            buckets = sorted({b for s in step_sources if (b := bucket_of(s.url, self.config))})
            out.append(
                Spec(
                    "check_source",
                    key,
                    due,
                    step=step,
                    body_id=body.id,
                    buckets=buckets or [f"step:{step}"],
                    cadence_class=cls,
                    priority=PRIORITY.get(cls, 0),
                )
            )
        # Jobs with no body. Before their first run here, the serial loop's last
        # run stands in (it ran all three); once queued, a job's due time only
        # ever moves earlier (``write_specs``), so the heartbeat this queue
        # writes every few minutes never pushes one back.
        layer_buckets = sorted({b for x in LAYERS if (b := bucket_of(x.url, self.config))})
        for step, every, buckets in (
            ("boundaries", cadence.BOUNDARIES_EVERY, layer_buckets or ["step:boundaries"]),
            ("photos", cadence.PHOTOS_EVERY, ["step:photos"]),
        ):
            key = check_key(step)
            out.append(
                Spec(
                    "check_source",
                    key,
                    cadence.every(latest(last.get(key)) or ingester_last, now, every),
                    step=step,
                    buckets=buckets,
                    priority=1,
                )
            )
        if self.summaries:
            out.append(
                Spec(
                    "summarize_batch",
                    SUMMARIES_KEY,
                    cadence.every(
                        last.get(SUMMARIES_KEY) or ingester_last, now, cadence.SUMMARIES_EVERY
                    ),
                    buckets=[EXCLUSIVE],
                )
            )
        return out

    async def write_specs(self, db: AsyncSession, specs: list[Spec], now: datetime) -> None:
        """Queue each spec, or move its queued job earlier. A running job and a
        later due time are left alone (the caller commits)."""
        t = LocalJob.__table__
        for s in specs:
            stmt = insert(t).values(
                kind=s.kind,
                key=s.key,
                step=s.step,
                body_id=s.body_id,
                buckets=s.buckets,
                cadence_class=s.cadence_class,
                priority=s.priority,
                due_at=s.due_at,
                max_attempts=MAX_ATTEMPTS,
                status="queued",
            )
            ex = stmt.excluded
            earlier = ex.due_at < t.c.due_at
            stmt = stmt.on_conflict_do_update(
                index_elements=["key"],
                # Literal, so Postgres matches it to the partial unique index.
                index_where=text("status IN ('queued', 'running')"),
                set_={
                    "due_at": func.least(t.c.due_at, ex.due_at),
                    "cadence_class": case((earlier, ex.cadence_class), else_=t.c.cadence_class),
                    "priority": func.greatest(t.c.priority, ex.priority),
                    "buckets": ex.buckets,
                    "updated_at": now,
                },
                where=(t.c.status == "queued")
                & (earlier | t.c.buckets.is_distinct_from(ex.buckets)),
            )
            await db.execute(stmt)

    async def plan(self, db: AsyncSession, now: datetime, keys: set[str] | None = None) -> int:
        specs = await self.specs(db, now)
        if keys is not None:
            specs = [s for s in specs if s.key in keys]
        await self.write_specs(db, specs, now)
        await self.mark_sources(db)
        return len(specs)

    async def mark_sources(self, db: AsyncSession) -> None:
        """Copy each step's next check onto the sources it reads (the registry
        columns WS2 left for the scheduler) with each source's bucket."""
        await db.execute(
            text(
                """
                UPDATE local_body_sources s
                SET next_check_due = j.due_at, cadence_class = j.cadence_class,
                    updated_at = now()
                FROM local_jobs j
                WHERE j.kind = 'check_source' AND j.status IN ('queued', 'running')
                  AND j.step = s.collector
                  AND (s.next_check_due IS DISTINCT FROM j.due_at
                       OR s.cadence_class IS DISTINCT FROM j.cadence_class)
                """
            )
        )
        rows = (
            await db.execute(
                select(LocalBodySource.id, LocalBodySource.url, LocalBodySource.politeness_bucket)
            )
        ).all()
        for sid, url, current in rows:
            want = bucket_of(url, self.config)
            if want != current:
                await db.execute(
                    update(LocalBodySource)
                    .where(LocalBodySource.id == sid)
                    .values(politeness_bucket=want)
                )

    # -- claiming ----------------------------------------------------------

    async def claim(self, worker: str, now: datetime | None = None) -> Job | None:
        """Take the most urgent due job whose buckets are free, or None."""
        now = now or utcnow()
        async with self.sessions() as db:
            await db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": CLAIM_LOCK})
            row = (
                await db.execute(
                    text(
                        """
                        SELECT j.id FROM local_jobs j
                        WHERE j.status = 'queued' AND j.due_at <= :now
                          AND CASE WHEN '*' = ANY(j.buckets) THEN NOT EXISTS (
                                  SELECT 1 FROM local_jobs r WHERE r.status = 'running')
                              ELSE NOT EXISTS (
                                  SELECT 1 FROM local_jobs r WHERE r.status = 'running'
                                    AND (r.buckets && j.buckets OR '*' = ANY(r.buckets)))
                                AND NOT EXISTS (
                                  SELECT 1 FROM local_jobs x WHERE x.status = 'queued'
                                    AND x.due_at <= :now AND '*' = ANY(x.buckets))
                              END
                        ORDER BY j.priority DESC, j.due_at, j.id
                        LIMIT 1
                        FOR UPDATE OF j SKIP LOCKED
                        """
                    ),
                    {"now": now},
                )
            ).first()
            if row is None:
                await db.rollback()
                return None
            got = (
                await db.execute(
                    text(
                        """
                        UPDATE local_jobs
                        SET status = 'running', attempts = attempts + 1, locked_by = :w,
                            locked_at = :now, lease_until = :lease, started_at = :now,
                            finished_at = NULL, updated_at = :now
                        WHERE id = :id
                        RETURNING id, kind, key, step, body_id, attempts, max_attempts, payload
                        """
                    ),
                    {"id": row.id, "w": worker, "now": now, "lease": now + LEASE},
                )
            ).one()
            await db.commit()
        return Job(**got._mapping)

    async def busy(self, now: datetime | None = None) -> bool:
        """A job is running, or one is due."""
        now = now or utcnow()
        async with self.sessions() as db:
            return bool(
                await db.scalar(
                    select(func.count())
                    .select_from(LocalJob)
                    .where(
                        (LocalJob.status == "running")
                        | ((LocalJob.status == "queued") & (LocalJob.due_at <= now))
                    )
                )
            )

    # -- finishing ---------------------------------------------------------

    async def finish(self, job: Job, worker: str, res: Result) -> str:
        """Record a job's result and plan its next run. Returns the new status."""
        now = utcnow()
        fclass = failure_class(res.failure)
        status = "done"
        due = None
        if res.outcome == "failed":
            status = "failed"
            if fclass in TRANSIENT and job.attempts < job.max_attempts:
                status = "queued"
                due = now + BACKOFF[min(job.attempts, len(BACKOFF)) - 1]
        async with self.sessions() as db:
            if res.check:
                tally = res.tally or polite.Tally()
                http_status = tally.max_status
                if isinstance(res.failure, httpx.HTTPStatusError):
                    http_status = res.failure.response.status_code
                db.add(
                    LocalSourceCheck(
                        job_id=job.id,
                        body_id=res.body_id,
                        step=res.step,
                        started_at=res.started_at,
                        finished_at=res.finished_at,
                        duration_ms=int((res.finished_at - res.started_at).total_seconds() * 1000),
                        outcome=res.outcome,
                        failure_class=fclass,
                        http_status=http_status,
                        requests=tally.requests,
                        bytes=tally.bytes,
                        not_modified=tally.not_modified,
                        from_cache=tally.from_cache,
                        status_counts=dict(tally.statuses),
                        new_docs=res.new_docs,
                        changed=res.changed,
                        note=res.note,
                    )
                )
            values: dict[str, Any] = {
                "status": status,
                "outcome": res.outcome,
                "result": heartbeat._counts(res.stats),
                "last_error": res.note if res.outcome == "failed" else None,
                "locked_by": None,
                "lease_until": None,
                "finished_at": None if status == "queued" else now,
                "updated_at": now,
            }
            if due is not None:
                values["due_at"] = due
            done = await db.execute(
                update(LocalJob)
                .where(
                    LocalJob.id == job.id,
                    LocalJob.status == "running",
                    LocalJob.locked_by == worker,
                )
                .values(**values)
            )
            if done.rowcount == 0:
                # The lease ran out and the job was handed back; whoever runs it
                # next records it. This run's check row still stands.
                log.warning("docket job %s (%s) finished after its lease", job.id, job.key)
                status = "lost"
            if status in ("done", "failed"):
                await self.plan(db, now, {job.key})
            if res.changed and self.summaries:
                await db.execute(
                    update(LocalJob)
                    .where(LocalJob.key == SUMMARIES_KEY, LocalJob.status == "queued")
                    .values(
                        due_at=func.least(LocalJob.due_at, now + cadence.SUMMARIES_AFTER_CHANGE)
                    )
                )
            await db.commit()
        self.bump(f"jobs_{status}")
        return status

    async def crashed(self, job: Job, worker: str, exc: BaseException) -> str:
        """A handler raised (not a failed check, which ``checked`` records):
        try again later, or give up after ``max_attempts``."""
        now = utcnow()
        again = job.attempts < job.max_attempts
        async with self.sessions() as db:
            await db.execute(
                update(LocalJob)
                .where(
                    LocalJob.id == job.id,
                    LocalJob.status == "running",
                    LocalJob.locked_by == worker,
                )
                .values(
                    status="queued" if again else "failed",
                    outcome="failed",
                    last_error=f"{type(exc).__name__}: {exc}"[:500],
                    due_at=now + BACKOFF[min(job.attempts, len(BACKOFF)) - 1]
                    if again
                    else LocalJob.due_at,
                    finished_at=None if again else now,
                    locked_by=None,
                    lease_until=None,
                    updated_at=now,
                )
            )
            if not again:
                await self.plan(db, now, {job.key})
            await db.commit()
        status = "queued" if again else "failed"
        self.bump(f"jobs_{status}")
        return status

    async def renew(self, job: Job, worker: str) -> None:
        while True:
            await asyncio.sleep(RENEW_EVERY)
            try:
                async with self.sessions() as db:
                    await db.execute(
                        update(LocalJob)
                        .where(
                            LocalJob.id == job.id,
                            LocalJob.status == "running",
                            LocalJob.locked_by == worker,
                        )
                        .values(lease_until=utcnow() + LEASE)
                    )
                    await db.commit()
            except Exception:
                log.warning("docket job %s lease not renewed", job.id, exc_info=True)

    async def reap(self, db: AsyncSession, now: datetime) -> int:
        """Hand back running jobs whose lease ran out (their worker died)."""
        got = await db.execute(
            text(
                """
                UPDATE local_jobs
                SET status = CASE WHEN attempts < max_attempts THEN 'queued' ELSE 'failed' END,
                    finished_at = CASE WHEN attempts < max_attempts THEN NULL ELSE :now END,
                    due_at = :now, locked_by = NULL, lease_until = NULL,
                    last_error = 'The worker stopped before the job finished (lease expired).',
                    updated_at = :now
                WHERE status = 'running' AND lease_until < :now
                """
            ),
            {"now": now},
        )
        return got.rowcount or 0

    async def release(self, now: datetime | None = None) -> int:
        """Put this process's running jobs back in the queue (a clean stop), as
        if they had not started."""
        now = now or utcnow()
        async with self.sessions() as db:
            got = await db.execute(
                text(
                    """
                    UPDATE local_jobs
                    SET status = 'queued', attempts = greatest(attempts - 1, 0),
                        due_at = :now, locked_by = NULL, lease_until = NULL, updated_at = :now
                    WHERE status = 'running' AND locked_by LIKE :mine
                    """
                ),
                {"now": now, "mine": self.name.replace("%", r"\%") + ":%"},
            )
            await db.commit()
        return got.rowcount or 0

    async def prune(self, db: AsyncSession, now: datetime) -> None:
        await db.execute(
            text(
                "DELETE FROM local_jobs WHERE status IN ('done', 'failed', 'cancelled')"
                " AND finished_at < :cut"
            ),
            {"cut": now - KEEP_JOBS},
        )
        await db.execute(
            text("DELETE FROM local_source_checks WHERE started_at < :cut"),
            {"cut": now - KEEP_CHECKS},
        )

    # -- handlers ----------------------------------------------------------

    async def run_check(self, job: Job) -> Result:
        """One ingest step through ``ingest.checked`` (or boundaries, photos),
        exactly as the serial loop runs it."""
        assert self.client is not None
        tally = polite.Tally()
        token = polite.TALLY.set(tally)
        started = utcnow()
        try:
            async with self.sessions() as db:
                ctx = ingest.Ctx(
                    db=db,
                    client=self.client,
                    use_ocr=self.use_ocr,
                    bodies=await ingest.load_bodies(db),
                )
                body_id = None
                if job.step in ingest.STEP_BODY:
                    body = ctx.bodies[ingest.STEP_BODY[job.step]]
                    body_id = body.id
                    await ingest.checked(ctx, job.step, ingest.step_runner(ctx, job.step))
                    outcome, note = body.check_status or "failed", body.check_note
                elif job.step == "boundaries":
                    await ingest.run_boundaries(ctx)
                    outcome, note = "ok", None
                elif job.step == "photos":
                    await ingest.recheck_photos(ctx)
                    outcome = "partial" if ctx.stats.get("errors") else "ok"
                    note = None
                else:
                    raise KeyError(f"no runner for step {job.step!r}")
        finally:
            polite.TALLY.reset(token)
        return Result(
            outcome=outcome,
            started_at=started,
            finished_at=utcnow(),
            step=job.step,
            body_id=body_id,
            failure=ctx.failure,
            note=note,
            changed=ctx.changed,
            new_docs=ctx.new_docs,
            stats=ctx.stats,
            tally=tally,
        )

    async def run_summaries(self, job: Job) -> Result:
        assert self.client is not None
        started = utcnow()
        async with self.sessions() as db:
            ctx = ingest.Ctx(
                db=db, client=self.client, use_ocr=self.use_ocr, bodies=await ingest.load_bodies(db)
            )
            await ingest.run_summaries(ctx)
            # The balance after the money this batch spent.
            await key_balance.write(db, utcnow(), BALANCE_STALE_SECONDS)
            await db.commit()
        return Result(
            outcome="partial" if ctx.stats.get("errors") else "ok",
            started_at=started,
            finished_at=utcnow(),
            stats=ctx.stats,
            check=False,
        )

    # -- workers -----------------------------------------------------------

    async def run_job(self, job: Job, worker: str) -> str:
        renewing = asyncio.create_task(self.renew(job, worker))
        try:
            handler = self.handlers[job.kind]
            try:
                res = await handler(job)
            except Exception as exc:
                log.exception("docket job %s (%s) raised", job.id, job.key)
                return await self.crashed(job, worker, exc)
            status = await self.finish(job, worker, res)
            log.info(
                "docket job: key=%s status=%s outcome=%s changed=%s seconds=%.1f",
                job.key,
                status,
                res.outcome,
                res.changed,
                (res.finished_at - res.started_at).total_seconds(),
            )
            return status
        finally:
            renewing.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await renewing

    async def worker(self, n: int, stop: asyncio.Event, *, until_idle: bool = False) -> None:
        """Claim and run jobs until ``stop``; ``until_idle`` (tests, replays)
        also returns once nothing runs and nothing is due."""
        name = f"{self.name}:{n}"
        while not stop.is_set():
            try:
                job = await self.claim(name)
            except Exception:
                log.exception("docket job claim failed")
                await _wait(stop, IDLE_SECONDS)
                continue
            if job is None:
                if until_idle and not await self.busy():
                    return
                await _wait(stop, 0.02 if until_idle else IDLE_SECONDS)
                continue
            await self.run_job(job, name)

    async def tick(self, now: datetime | None = None, *, prune: bool = False) -> None:
        now = now or utcnow()
        async with self.sessions() as db:
            reaped = await self.reap(db, now)
            if reaped:
                log.warning("docket jobs: %d leases expired; handed back", reaped)
            await self.plan(db, now)
            if prune:
                await self.prune(db, now)
            await db.commit()

    async def scheduler(self, stop: asyncio.Event) -> None:
        last_prune = last_beat = last_balance = None
        while not stop.is_set():
            now = utcnow()
            try:
                await self.tick(now, prune=last_prune is None or now - last_prune >= PRUNE_EVERY)
                if last_prune is None or now - last_prune >= PRUNE_EVERY:
                    last_prune = now
            except Exception:
                log.exception("docket job tick failed")
            if last_beat is None or now - last_beat >= BEAT_EVERY:
                await self.beat(now)
                last_beat = now
            if last_balance is None or now - last_balance >= BALANCE_EVERY:
                await self.balance(now)
                last_balance = now
            await _wait(stop, TICK_SECONDS)

    async def beat(self, now: datetime) -> None:
        """The ingester's heartbeat, so the health board sees the queue alive."""
        try:
            async with self.sessions() as db:
                await heartbeat.beat(
                    db,
                    heartbeat.INGESTER,
                    started_at=self.started_at,
                    finished_at=now,
                    status="ok",
                    stats={"queue": 1, **self.counts},
                    next_due_at=now + BEAT_EVERY,
                )
                await db.commit()
        except Exception:
            log.warning("docket job heartbeat not written", exc_info=True)

    async def balance(self, now: datetime) -> None:
        try:
            async with self.sessions() as db:
                await key_balance.write(db, now, BALANCE_STALE_SECONDS)
                await db.commit()
        except Exception:
            log.warning("docket key balances not written", exc_info=True)

    async def prepare(self) -> None:
        """What each serial run does first: the geography spine and the
        registry tables. Then hand back leases a dead process left."""
        async with self.sessions() as db:
            log.info("geo spine: %s", await geo_spine.ensure_loaded(db))
        async with self.sessions() as db:
            await ingest.ensure_registry(db)
        async with self.sessions() as db:
            await self.reap(db, utcnow())
            await db.commit()

    async def drain(self, workers: int = WORKERS, *, plan: bool = True) -> None:
        """Plan once, then run every due job with ``workers`` workers until
        nothing is due (tests and replays)."""
        if plan:
            await self.tick()
        stop = asyncio.Event()
        await asyncio.gather(*(self.worker(i, stop, until_idle=True) for i in range(workers)))


async def serve(
    use_ocr: bool = True,
    summaries: bool = True,
    workers: int = WORKERS,
    sessions: async_sessionmaker[AsyncSession] | None = None,
    client: httpx.AsyncClient | None = None,
    stop: asyncio.Event | None = None,
) -> None:
    """The ingester's queue mode: a scheduler and ``workers`` workers until
    SIGTERM, then running jobs go back in the queue."""
    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, stop.set)
    async with contextlib.AsyncExitStack() as stack:
        if sessions is None:
            # Its own pool: each worker holds a session for its whole check, and
            # the polite layer's host state, the scheduler and the lease
            # renewals need a few more. The shared default (5 + 10) would make
            # workers wait on each other for a connection.
            engine = create_async_engine(
                get_settings().database_url,
                pool_pre_ping=True,
                pool_size=workers + 6,
                max_overflow=4,
            )
            stack.push_async_callback(engine.dispose)
            sessions = async_sessionmaker(engine, expire_on_commit=False)
        if client is None:
            client = await stack.enter_async_context(
                crawler_client(hosts=polite.DbHostStore(sessions))
            )
        q = Queue(sessions, client, use_ocr=use_ocr, summaries=summaries)
        await q.prepare()
        log.info("docket job queue: %d workers as %s", workers, q.name)
        tasks = [asyncio.create_task(q.scheduler(stop))] + [
            asyncio.create_task(q.worker(i, stop)) for i in range(workers)
        ]
        await stop.wait()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        handed = await q.release()
        log.info("docket job queue stopped; %d running jobs handed back", handed)


async def status(sessions: async_sessionmaker[AsyncSession] | None = None) -> list[str]:
    """One line per open job, soonest first, then counts by status."""
    now = utcnow()
    async with (sessions or sessionmaker())() as db:
        jobs = (
            (
                await db.execute(
                    select(LocalJob)
                    .where(LocalJob.status.in_(OPEN))
                    .order_by(LocalJob.due_at, LocalJob.key)
                )
            )
            .scalars()
            .all()
        )
        counts = (
            await db.execute(
                select(LocalJob.status, func.count())
                .group_by(LocalJob.status)
                .order_by(LocalJob.status)
            )
        ).all()
    lines = []
    for j in jobs:
        wait = (j.due_at - now).total_seconds()
        when = "due now" if wait <= 0 else f"in {wait / 3600:.1f}h"
        lines.append(
            f"{j.status:8} {j.key:40} {when:12} {j.cadence_class or '':17}"
            f" attempts={j.attempts} buckets={','.join(j.buckets)}"
        )
    lines.append(" ".join(f"{s}={n}" for s, n in counts) or "no jobs")
    return lines


async def _main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["status"])
    ap.parse_args()
    for line in await status():
        print(line)


if __name__ == "__main__":
    asyncio.run(_main())
