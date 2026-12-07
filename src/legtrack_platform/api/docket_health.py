"""GET /api/docket/health: is The Square's pipeline alive and its data current?

Public and read-only, for the stategov-ops board (Gatus). It returns aggregate
counts and job times only: no addresses, no device or follow data, no key
values. Definitions are in ``docs/docket-health.md``; the stale and dark rule
is ``docket.ledger`` and nothing here re-defines it.

- ``heartbeat``: the last run of each docket job (``local_heartbeats``) and
  whether it is late.
- ``queue``: the oldest job past its due time. While the ingester runs its
  serial loop, the jobs are loops that write their own next due time
  (``local_heartbeats``). Once the WS4 job queue runs (DOCKET_JOB_QUEUE=1 on
  the ingester), ``local_jobs`` holds open jobs and is the source, with the
  same fields plus ``jobs_running``.
- ``bodies``: ledger counts (fresh, stale, dark, ...) with every tracked body
  that is not fresh listed by slug and reason.
- ``keys``: OpenRouter key balance as the docket-ingester last read it
  (``docket.key_balance``). This service holds no key and asks OpenRouter
  nothing; a missing, stale or unreadable row is not ok.
- ``photos``: our copies of approved member photos (``docket.photos``):
  members with an approved photo, how many have a copy, and each copy whose
  origin now serves a different image (flagged for review; the approved copy
  is still served).
- ``pushes``: push alerts in the last 24 hours, counts only: sent, delivered,
  waiting for a receipt, failed (refused tickets plus failed receipts), the
  failures from uninstalled apps, every other failure by Expo's error code,
  and unconfirmed.
- ``checks``: booleans the board alarms on.
- ``breakers`` and ``records`` are null until WS1/WS4 (breakers) and WS9
  (records requests) build them.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Response
from sqlalchemy import func, or_, select

from ..docket import key_balance, ledger
from ..docket.app_state import AppSentAlert
from ..docket.heartbeat import ALERTS, INGESTER, STEP_PREFIX, SUCCESS, LocalHeartbeat
from ..docket.models import (
    LocalBody,
    LocalJob,
    LocalMeeting,
    LocalMember,
    LocalPhotoCopy,
    LocalSourceDocument,
)
from ..docket.parsing import CHICAGO
from ..docket.records import desk as records_desk
from .docket import DbSession, rate_limit

log = logging.getLogger(__name__)

router = APIRouter(prefix="/docket", tags=["docket"], dependencies=[Depends(rate_limit)])


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def key_view(row: key_balance.LocalKeyBalance | None, now: datetime) -> dict:
    """One key role as the docket-ingester last read it. A missing, stale or
    unreadable row never counts as ok (``docs/docket-health.md`` section 7)."""
    if row is None:
        return {
            "source": "docket-ingester",
            "env": None,
            "configured": None,
            "limit_usd": None,
            "usage_usd": None,
            "usage_weekly_usd": None,
            "remaining_usd": None,
            "limit_reset": None,
            "low": None,
            "checked_at": None,
            "age_seconds": None,
            "stale_after_seconds": None,
            "stale": True,
            "error": "The docket-ingester has not written a balance yet.",
            "ok": False,
        }
    age = int((now - row.checked_at).total_seconds())
    stale = age > row.stale_after_seconds
    return {
        "source": "docket-ingester",
        "env": row.env,
        "configured": row.env is not None,
        "limit_usd": row.limit_usd,
        "usage_usd": row.usage_usd,
        "usage_weekly_usd": row.usage_weekly_usd,
        "remaining_usd": row.remaining_usd,
        "limit_reset": row.limit_reset,
        "low": row.low,
        "checked_at": _iso(row.checked_at),
        "age_seconds": age,
        "stale_after_seconds": row.stale_after_seconds,
        "stale": stale,
        "error": row.error,
        "ok": row.error is None and row.low is False and not stale,
    }


async def keys_view(db, now: datetime) -> dict:
    rows = {
        r.role: r for r in (await db.execute(select(key_balance.LocalKeyBalance))).scalars().all()
    }
    return {role: key_view(rows.get(role), now) for role in key_balance.KEY_ROLES}


def job_view(hb: LocalHeartbeat | None, now: datetime) -> dict:
    if hb is None:
        return {
            "present": False,
            "last_started_at": None,
            "last_finished_at": None,
            "last_success_at": None,
            "last_status": None,
            "last_note": None,
            "next_due_at": None,
            "success_age_seconds": None,
            "late": None,
            "on_time": False,
        }
    late = None
    if hb.next_due_at is not None:
        late = now > hb.next_due_at + ledger.HEARTBEAT_GRACE
    age = int((now - hb.last_success_at).total_seconds()) if hb.last_success_at else None
    return {
        "present": True,
        "last_started_at": _iso(hb.last_started_at),
        "last_finished_at": _iso(hb.last_finished_at),
        "last_success_at": _iso(hb.last_success_at),
        "last_status": hb.last_status,
        "last_note": hb.last_note,
        "next_due_at": _iso(hb.next_due_at),
        "success_age_seconds": age,
        "late": late,
        "on_time": hb.last_status in SUCCESS and late is not True,
    }


def queue_view(rows: list[LocalHeartbeat], now: datetime) -> dict:
    due = sorted(hb.next_due_at for hb in rows if hb.next_due_at is not None)
    past = [d for d in due if d <= now]
    oldest = past[0] if past else None
    return {
        "source": "job loops (next_due_at in local_heartbeats)",
        "jobs_scheduled": len(due),
        "jobs_due": len(past),
        "oldest_due_at": _iso(oldest),
        "oldest_due_age_seconds": int((now - oldest).total_seconds()) if oldest else 0,
    }


async def jobs_queue_view(db, now: datetime) -> dict | None:
    """The queue from ``local_jobs``, or None while it holds no open job (the
    serial loop is running, or the queue has never run)."""
    rows = (
        await db.execute(
            select(LocalJob.status, LocalJob.due_at).where(
                LocalJob.status.in_(("queued", "running"))
            )
        )
    ).all()
    if not rows:
        return None
    due = sorted(d for status, d in rows if status == "queued")
    past = [d for d in due if d <= now]
    oldest = past[0] if past else None
    return {
        "source": "job queue (local_jobs)",
        "jobs_scheduled": len(due),
        "jobs_due": len(past),
        "jobs_running": sum(1 for status, _ in rows if status == "running"),
        "oldest_due_at": _iso(oldest),
        "oldest_due_age_seconds": int((now - oldest).total_seconds()) if oldest else 0,
    }


async def records_feeds(db) -> dict:
    """body_id -> ledger.RecordsFeed, built from the records desk tables
    (``docket_records``, WS9). Empty while the desk has no custodian rows."""
    return await records_desk.records_feeds(db)


async def body_inputs(db, today) -> list[ledger.BodyInputs]:
    bodies = (
        (
            await db.execute(
                select(LocalBody).where(LocalBody.level != "state").order_by(LocalBody.slug)
            )
        )
        .scalars()
        .all()
    )
    doc = LocalSourceDocument
    seen = func.greatest(doc.created_at, func.coalesce(doc.changed_at, doc.created_at))
    newest = dict(
        (
            await db.execute(
                select(LocalMeeting.body_id, func.max(seen))
                .join(
                    doc,
                    or_(
                        doc.id == LocalMeeting.agenda_source_id,
                        doc.id == LocalMeeting.minutes_source_id,
                        doc.id == LocalMeeting.video_source_id,
                    ),
                )
                .group_by(LocalMeeting.body_id)
            )
        ).all()
    )
    rank = (
        func.row_number()
        .over(partition_by=LocalMeeting.body_id, order_by=LocalMeeting.meeting_date.desc())
        .label("rank")
    )
    held = (
        select(LocalMeeting.body_id, LocalMeeting.meeting_date, rank)
        .where(
            LocalMeeting.meeting_date <= today,
            or_(LocalMeeting.status.is_(None), LocalMeeting.status != "cancelled"),
            or_(
                LocalMeeting.agenda_source_id.is_not(None),
                LocalMeeting.minutes_source_id.is_not(None),
            ),
        )
        .subquery()
    )
    dates: dict = {}
    for body_id, d in (
        await db.execute(
            select(held.c.body_id, held.c.meeting_date).where(
                held.c.rank <= ledger.INTERVAL_SAMPLES
            )
        )
    ).all():
        dates.setdefault(body_id, []).append(d)
    records = await records_feeds(db)
    return [
        ledger.BodyInputs(
            slug=b.slug,
            level=b.level,
            kind=b.kind,
            checked_at=b.checked_at,
            check_status=b.check_status,
            last_success_at=b.last_success_at,
            created_at=b.created_at,
            last_new_doc_at=newest.get(b.id),
            meeting_dates=dates.get(b.id, []),
            records=records.get(b.id),
            override=getattr(b, "coverage_override", None),
        )
        for b in bodies
    ]


async def photos_view(db) -> dict:
    """Approved member photos and our copies of them. Names and body slugs
    only: the same facts every member answer already carries."""
    approved = (
        await db.execute(select(func.count()).where(LocalMember.photo_url.is_not(None)))
    ).scalar_one()
    copied = (
        await db.execute(
            select(func.count()).where(
                LocalMember.photo_url.is_not(None), LocalMember.photo_sha256.is_not(None)
            )
        )
    ).scalar_one()
    rows = (
        await db.execute(
            select(
                LocalBody.slug,
                LocalMember.full_name,
                LocalPhotoCopy.check_status,
                LocalPhotoCopy.checked_at,
                LocalPhotoCopy.changed_at,
                LocalPhotoCopy.check_note,
            )
            .join(LocalMember, LocalMember.photo_sha256 == LocalPhotoCopy.sha256)
            .join(LocalBody, LocalBody.id == LocalMember.body_id)
            .order_by(LocalBody.slug, LocalMember.full_name)
        )
    ).all()
    checked = [r.checked_at for r in rows if r.checked_at is not None]
    return {
        "approved": approved,
        "copied": copied,
        # Approved but no copy: these members show initials.
        "missing": approved - copied,
        "check_failed": sum(1 for r in rows if r.check_status == "failed"),
        "oldest_check_at": _iso(min(checked)) if checked else None,
        "changed": [
            {
                "body": r.slug,
                "member": r.full_name,
                "since": _iso(r.changed_at),
                "note": r.check_note,
            }
            for r in rows
            if r.check_status == "changed"
        ],
    }


# Expo's code for an app that was uninstalled: normal churn, not a fault.
UNINSTALLED = "DeviceNotRegistered"


async def pushes_view(db, now: datetime) -> dict:
    """Push alerts sent in the last 24 hours, by outcome. Counts only: no
    device, token, follow or alert text."""
    since = now - timedelta(hours=24)
    by_status = dict(
        (
            await db.execute(
                select(AppSentAlert.status, func.count())
                .where(AppSentAlert.created_at >= since)
                .group_by(AppSentAlert.status)
            )
        ).all()
    )
    code = func.split_part(func.coalesce(AppSentAlert.error, "Unknown"), ":", 1)
    failed_by = dict(
        (
            await db.execute(
                select(code, func.count())
                .where(
                    AppSentAlert.created_at >= since,
                    AppSentAlert.status.in_(("error", "failed")),
                )
                .group_by(code)
            )
        ).all()
    )
    return {
        "window_hours": 24,
        "sent_24h": sum(n for s, n in by_status.items() if s != "queued"),
        "delivered_24h": by_status.get("delivered", 0),
        "awaiting_receipt": by_status.get("ok", 0),
        "failed_24h": by_status.get("error", 0) + by_status.get("failed", 0),
        "failed_uninstalled_24h": failed_by.get(UNINSTALLED, 0),
        # Everything else: credentials, sender id, size, rate. Each one is ours to fix.
        "failed_by_error_24h": {c: n for c, n in sorted(failed_by.items()) if c != UNINSTALLED},
        "unconfirmed_24h": by_status.get("unconfirmed", 0),
    }


async def build_health(db, now: datetime) -> dict:
    today = now.astimezone(CHICAGO).date()
    states = [ledger.body_state(b, now, today) for b in await body_inputs(db, today)]
    counts = ledger.tally(states)
    by_level: dict[str, dict] = {}
    for level in sorted({s.level for s in states}):
        t = ledger.tally([s for s in states if s.level == level])
        by_level[level] = {k: t[k] for k in ("tracked", "fresh", "stale", "dark", "checking")}

    beats = (await db.execute(select(LocalHeartbeat).order_by(LocalHeartbeat.job))).scalars().all()
    by_job = {hb.job: hb for hb in beats}
    heartbeat = {"ingester": job_view(by_job.get(INGESTER), now)}
    heartbeat["alerts"] = job_view(by_job.get(ALERTS), now)
    steps = {
        job[len(STEP_PREFIX) :]: job_view(hb, now)
        for job, hb in by_job.items()
        if job.startswith(STEP_PREFIX)
    }
    keys = await keys_view(db, now)
    photos = await photos_view(db)
    pushes = await pushes_view(db, now)
    return {
        "generated_at": now.isoformat(),
        "definition": ledger.DEFINITION,
        "checks": {
            "ingester_on_time": heartbeat["ingester"]["on_time"],
            "alerts_on_time": heartbeat["alerts"]["on_time"],
            "stale_ok": not ledger.stale_alarm(counts),
            "dark_ok": not ledger.dark_alarm(counts),
            # Each key read by the ingester within twice its interval, with
            # a balance at or over the low line. Unknown is never ok.
            "keys_ok": all(k["ok"] for k in keys.values()),
            # The ingester's last read is fresh and OpenRouter answered it.
            "keys_readable": all(not k["stale"] and k["error"] is None for k in keys.values()),
            # Every approved photo is served from our copy.
            "photos_copied": photos["missing"] == 0,
            # No origin serves a different image from the one approved.
            "photos_unchanged": not photos["changed"],
            # No push failed in the last day for a reason other than an
            # uninstalled app (credentials, sender id, size, rate).
            "pushes_ok": not pushes["failed_by_error_24h"],
        },
        "heartbeat": heartbeat,
        "steps": steps,
        "queue": await jobs_queue_view(db, now) or queue_view(list(beats), now),
        "bodies": {
            **counts,
            "by_level": by_level,
            # Bodies with no feed are counted, not listed: nothing was promised.
            "not_fresh": [s.as_dict() for s in states if s.state not in ("fresh", "not_collected")],
        },
        "keys": keys,
        "photos": photos,
        "pushes": pushes,
        "breakers": None,
        "records": None,
    }


@router.get("/health")
async def docket_health(db: DbSession, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return await build_health(db, datetime.now(UTC))
