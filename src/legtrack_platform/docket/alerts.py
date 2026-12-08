"""The Docket push alerts, sent through the Expo push API (no key needed).

    python -m legtrack_platform.docket.alerts --dry-run    # print what would go out
    python -m legtrack_platform.docket.alerts              # send once
    python -m legtrack_platform.docket.alerts --loop       # every DOCKET_ALERTS_INTERVAL_MINUTES

Three alerts, each sent at most once per device:

- ``tonight``: a followed item's meeting, or a followed body's meeting, is
  today. Sent from TONIGHT_HOUR local time until the meeting starts. A body's
  meeting is left out when the device already follows an item on it. Off
  unless the device turns it on: the app schedules its own morning alert.
- ``decided``: a followed item has an outcome (passed, failed, tabled,
  postponed, withdrawn or continued) that appeared after the device followed it.
  For a followed body, the new outcomes of one meeting go out as one alert
  ("School Board decided 12 items"), leaving out items the device follows
  directly, since those get their own alert.
- ``big``: a new item at or above the device's money threshold was posted for an
  upcoming meeting of a followed body (or, with no followed bodies, any body
  covering the device's zip). Off unless the device turns it on.

Every line is built from stored facts: the item's plain title as the API shows
it, the outcome label as the minutes give it, and the amount as printed. A
device row is written before its push goes out, so a crash never sends twice.

Expo's ticket only says it accepted a push. Each run also asks Expo for the
receipts of tickets at least RECEIPT_DELAY old: a receipt says whether Apple
or Google took the push. A failed receipt records Expo's error code with any
APNs or FCM detail, and DeviceNotRegistered disables the device, as it does on
a ticket. A ticket with no receipt after RECEIPT_TTL is marked unconfirmed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import sessionmaker
from . import geo_spine, heartbeat
from .app_state import AppDevice, AppFollow, AppSentAlert
from .models import LocalAgendaItem, LocalBody, LocalMeeting, LocalOutcome
from .parsing import CHICAGO

log = logging.getLogger(__name__)

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
EXPO_RECEIPTS_URL = "https://exp.host/--/api/v2/push/getReceipts"
EXPO_BATCH = 100
RECEIPT_BATCH = 300
# Expo asks for receipts to be read about 15 minutes after the send, and keeps
# them for at least a day.
RECEIPT_DELAY = timedelta(minutes=15)
RECEIPT_TTL = timedelta(hours=24)
TONIGHT_HOUR = 8
DECIDED_STATUSES = ("passed", "failed", "tabled", "postponed", "withdrawn", "continued")
DECIDED_WINDOW = timedelta(days=14)
BIG_WINDOW = timedelta(days=3)
MAX_PER_DEVICE = 5
# Devices are collected and sent a page at a time, in id order. Registration is
# anonymous, so the enabled-device count is not ours to bound: a page keeps every
# IN-list (asyncpg allows 32767 arguments) and the per-run memory constant, and a
# page that fails is logged and skipped instead of stopping every other device.
DEVICE_PAGE = 500
# Retention. A device the app has not checked in from for DEVICE_TTL is deleted
# with its follows and history; sent-alert rows older than SENT_TTL are deleted.
# SENT_TTL must stay longer than every alert window above, because a sent row is
# also what stops the same alert going out twice.
DEVICE_TTL = timedelta(days=180)
SENT_TTL = timedelta(days=90)
RETRIES = 3
_sleep = asyncio.sleep  # replaced in tests

# Tonight is off unless the device asks for it: the app schedules its own local
# morning alert, so a phone must never get both.
DEFAULT_PREFS = {"tonight": False, "decided": True, "big_items": False, "big_item_min_cents": None}


@dataclass
class Alert:
    device_id: uuid.UUID
    token: str
    key: str
    kind: str
    item_id: uuid.UUID | None
    meeting_id: uuid.UUID
    title: str
    body: str


def prefs_of(device: AppDevice) -> dict:
    return {**DEFAULT_PREFS, **(device.prefs or {})}


def plain_title(it: LocalAgendaItem) -> str:
    # Same rule as the API: the AI title only when it passed the fact checks, or
    # the title derived from the posted text by fixed rules.
    if it.plain_method in ("ai_from_source", "derived") and it.plain_title:
        return it.plain_title
    return " ".join(it.title_as_posted.split())


def clock(dt: datetime) -> str:
    """6 p.m., 6:30 p.m."""
    local = dt.astimezone(CHICAGO)
    hour = local.hour % 12 or 12
    suffix = "a.m." if local.hour < 12 else "p.m."
    return f"{hour}:{local.minute:02d} {suffix}" if local.minute else f"{hour} {suffix}"


def biggest(it: LocalAgendaItem) -> dict | None:
    amounts = [x for x in (it.money or []) if x.get("amount_cents")]
    return max(amounts, key=lambda x: x["amount_cents"]) if amounts else None


def _short(text: str, limit: int = 178) -> str:
    return text if len(text) <= limit else text[: limit - 3].rsplit(" ", 1)[0] + "..."


def _alert(
    d: AppDevice,
    key: str,
    kind: str,
    it: LocalAgendaItem | None,
    m: LocalMeeting,
    title: str,
    body: str,
) -> Alert:
    return Alert(d.id, d.expo_token, key, kind, it.id if it else None, m.id, title, body)


def _top_item(items: list[LocalAgendaItem]) -> LocalAgendaItem:
    """The item with the largest printed amount, else the first on the agenda."""
    return min(items, key=lambda it: (-((biggest(it) or {}).get("amount_cents") or 0), it.ordinal))


async def device_pages(db: AsyncSession, size: int | None = None):
    """Enabled devices, DEVICE_PAGE at a time in id order (keyset paging)."""
    size = size or DEVICE_PAGE
    after: uuid.UUID | None = None
    while True:
        q = select(AppDevice).where(AppDevice.disabled_at.is_(None))
        if after is not None:
            q = q.where(AppDevice.id > after)
        page = list((await db.execute(q.order_by(AppDevice.id).limit(size))).scalars().all())
        if not page:
            return
        # Read the cursor before yielding: the caller may commit, which expires rows.
        after = page[-1].id
        yield page
        if len(page) < size:
            return


async def collect(db: AsyncSession, now: datetime) -> list[Alert]:
    """Every alert due now that has not been sent to its device yet."""
    out: list[Alert] = []
    async for devices in device_pages(db):
        out += await collect_page(db, now, devices)
    return out


async def collect_page(db: AsyncSession, now: datetime, devices: list[AppDevice]) -> list[Alert]:
    """The alerts due now for one page of devices."""
    local_now = now.astimezone(CHICAGO)
    today = local_now.date()
    if not devices:
        return []
    follows = (
        (
            await db.execute(
                select(AppFollow).where(AppFollow.device_id.in_([d.id for d in devices]))
            )
        )
        .scalars()
        .all()
    )
    sent = {
        (r.device_id, r.alert_key)
        for r in (
            await db.execute(
                select(AppSentAlert.device_id, AppSentAlert.alert_key).where(
                    AppSentAlert.device_id.in_([d.id for d in devices])
                )
            )
        ).all()
    }
    bodies = {b.id: b for b in (await db.execute(select(LocalBody))).scalars()}

    item_ids = {f.target_id for f in follows if f.kind == "item"}
    items: dict[uuid.UUID, tuple[LocalAgendaItem, LocalMeeting, LocalOutcome | None]] = {}
    if item_ids:
        for it, m, o in (
            await db.execute(
                select(LocalAgendaItem, LocalMeeting, LocalOutcome)
                .join(LocalMeeting, LocalMeeting.id == LocalAgendaItem.meeting_id)
                .outerjoin(LocalOutcome, LocalOutcome.item_id == LocalAgendaItem.id)
                .where(LocalAgendaItem.id.in_(item_ids))
            )
        ).all():
            items[it.id] = (it, m, o)

    # Followed bodies: their meetings today, and their outcomes inside the window.
    body_ids = {f.target_id for f in follows if f.kind == "body"}
    body_today: dict[uuid.UUID, tuple[LocalMeeting, list[LocalAgendaItem]]] = {}
    body_decided: dict[uuid.UUID, list[tuple[LocalAgendaItem, LocalMeeting, LocalOutcome]]] = {}
    if body_ids:
        for m in (
            await db.execute(
                select(LocalMeeting).where(
                    LocalMeeting.body_id.in_(body_ids), LocalMeeting.meeting_date == today
                )
            )
        ).scalars():
            body_today[m.id] = (m, [])
        if body_today:
            for it in (
                await db.execute(
                    select(LocalAgendaItem).where(
                        LocalAgendaItem.meeting_id.in_(body_today),
                        LocalAgendaItem.kind != "procedural",
                    )
                )
            ).scalars():
                body_today[it.meeting_id][1].append(it)
        for it, m, o in (
            await db.execute(
                select(LocalAgendaItem, LocalMeeting, LocalOutcome)
                .join(LocalMeeting, LocalMeeting.id == LocalAgendaItem.meeting_id)
                .join(LocalOutcome, LocalOutcome.item_id == LocalAgendaItem.id)
                .where(
                    LocalMeeting.body_id.in_(body_ids),
                    LocalAgendaItem.kind != "procedural",
                    LocalOutcome.status.in_(DECIDED_STATUSES),
                    LocalOutcome.created_at >= now - DECIDED_WINDOW,
                )
                .order_by(LocalAgendaItem.ordinal)
            )
        ).all():
            body_decided.setdefault(m.body_id, []).append((it, m, o))

    big_pool: list[tuple[LocalAgendaItem, LocalMeeting]] = []
    if any(prefs_of(d)["big_items"] and prefs_of(d)["big_item_min_cents"] for d in devices):
        big_pool = list(
            (
                await db.execute(
                    select(LocalAgendaItem, LocalMeeting)
                    .join(LocalMeeting, LocalMeeting.id == LocalAgendaItem.meeting_id)
                    .where(
                        LocalMeeting.meeting_date >= today,
                        LocalAgendaItem.created_at >= now - BIG_WINDOW,
                        LocalAgendaItem.kind != "procedural",
                    )
                )
            ).all()
        )
    zip_bodies: dict[str, set[uuid.UUID]] = {}
    for z in {d.zip for d in devices if d.zip}:
        jur_ids = await geo_spine.zip_jurisdiction_ids(db, z)
        zip_bodies[z] = {b.id for b in bodies.values() if b.jurisdiction_id in jur_ids}

    by_device: dict[uuid.UUID, list[AppFollow]] = {}
    for f in follows:
        by_device.setdefault(f.device_id, []).append(f)

    out: list[Alert] = []
    for d in devices:
        prefs = prefs_of(d)
        mine = by_device.get(d.id, [])
        due: list[Alert] = []

        for f in mine:
            if f.kind != "item" or f.target_id not in items:
                continue
            it, m, o = items[f.target_id]
            b = bodies[m.body_id]
            if (
                prefs["tonight"]
                and m.meeting_date == today
                and m.status != "cancelled"
                and local_now.hour >= TONIGHT_HOUR
                and (m.starts_at is None or not m.time_known or m.starts_at > now)
            ):
                when = f" at {clock(m.starts_at)}" if m.starts_at and m.time_known else ""
                due.append(
                    _alert(
                        d,
                        f"tonight:{it.id}:{today.isoformat()}",
                        "tonight",
                        it,
                        m,
                        f"Tonight: {b.short_name}{when}",
                        _short(plain_title(it)),
                    )
                )
            if (
                prefs["decided"]
                and o is not None
                and o.status in DECIDED_STATUSES
                and o.created_at >= f.created_at
                and o.created_at >= now - DECIDED_WINDOW
            ):
                due.append(
                    _alert(
                        d,
                        f"decided:{it.id}",
                        "decided",
                        it,
                        m,
                        f"{b.short_name}: {o.label}",
                        _short(plain_title(it)),
                    )
                )
        due += _body_alerts(d, prefs, mine, items, bodies, body_today, body_decided, now)
        min_cents = prefs["big_item_min_cents"]
        if prefs["big_items"] and min_cents:
            followed_bodies = {f.target_id for f in mine if f.kind == "body"}
            scope = followed_bodies or zip_bodies.get(d.zip or "", set())
            for it, m in big_pool:
                top = biggest(it)
                if (
                    m.body_id in scope
                    and top
                    and top["amount_cents"] >= min_cents
                    and it.created_at >= d.created_at
                    and m.status != "cancelled"
                ):
                    b = bodies[m.body_id]
                    due.append(
                        _alert(
                            d,
                            f"big:{it.id}",
                            "big",
                            it,
                            m,
                            f"New on the {b.short_name} agenda",
                            _short(f"{plain_title(it)} ({top['as_written']})"),
                        )
                    )
        due = [a for a in due if (a.device_id, a.key) not in sent]
        if len(due) > MAX_PER_DEVICE:
            log.info("device %s has %d alerts due; sending %d", d.id, len(due), MAX_PER_DEVICE)
        out += due[:MAX_PER_DEVICE]
    return out


def _body_alerts(
    d: AppDevice,
    prefs: dict,
    mine: list[AppFollow],
    items: dict[uuid.UUID, tuple[LocalAgendaItem, LocalMeeting, LocalOutcome | None]],
    bodies: dict[uuid.UUID, LocalBody],
    body_today: dict[uuid.UUID, tuple[LocalMeeting, list[LocalAgendaItem]]],
    body_decided: dict[uuid.UUID, list[tuple[LocalAgendaItem, LocalMeeting, LocalOutcome]]],
    now: datetime,
) -> list[Alert]:
    """Tonight and decided alerts for the bodies this device follows."""
    local_now = now.astimezone(CHICAGO)
    today = local_now.date()
    followed_items = {f.target_id for f in mine if f.kind == "item"}
    item_meetings = {items[i][1].id for i in followed_items if i in items}
    due: list[Alert] = []
    for f in mine:
        if f.kind != "body" or f.target_id not in bodies:
            continue
        b = bodies[f.target_id]
        if prefs["tonight"] and local_now.hour >= TONIGHT_HOUR:
            for m, agenda in body_today.values():
                if (
                    m.body_id != b.id
                    or m.id in item_meetings
                    or m.status == "cancelled"
                    or (m.starts_at is not None and m.time_known and m.starts_at <= now)
                ):
                    continue
                when = f" at {clock(m.starts_at)}" if m.starts_at and m.time_known else ""
                text = (
                    plain_title(_top_item(agenda))
                    if agenda
                    else " ".join(m.title_as_posted.split())
                )
                due.append(
                    _alert(
                        d,
                        f"tonight-body:{m.id}:{today.isoformat()}",
                        "tonight",
                        None,
                        m,
                        f"Tonight: {b.short_name}{when}",
                        _short(text),
                    )
                )
        if not prefs["decided"]:
            continue
        by_meeting: dict[uuid.UUID, list[tuple[LocalAgendaItem, LocalMeeting, LocalOutcome]]] = {}
        for it, m, o in body_decided.get(b.id, []):
            if it.id in followed_items or o.created_at < f.created_at or m.status == "cancelled":
                continue
            by_meeting.setdefault(m.id, []).append((it, m, o))
        for decided in by_meeting.values():
            m = decided[0][1]
            if len(decided) == 1:
                it, _, o = decided[0]
                title, body, target = f"{b.short_name}: {o.label}", plain_title(it), it
            else:
                top = _top_item([it for it, _, _ in decided])
                title = f"{b.short_name} decided {len(decided)} items"
                body, target = plain_title(top), None
            due.append(
                _alert(d, f"decided-meeting:{m.id}", "decided", target, m, title, _short(body))
            )
    return due


async def _post(client: httpx.AsyncClient, messages: list[dict] | dict, url: str = EXPO_PUSH_URL):
    """POST one batch to Expo with retry and backoff on 429, 5xx and network errors.
    Returns the response's ``data``: a ticket list for a send, a dict of
    receipts by ticket id for a receipts read."""
    delay = 2.0
    for attempt in range(1, RETRIES + 1):
        try:
            resp = await client.post(
                url,
                json=messages,
                headers={"Accept": "application/json", "Content-Type": "application/json"},
            )
            if resp.status_code == 429 or resp.status_code >= 500:
                raise httpx.HTTPStatusError("retryable", request=resp.request, response=resp)
            resp.raise_for_status()
            return resp.json().get("data") or []
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if attempt == RETRIES:
                raise
            log.warning("Expo push attempt %d failed (%s); retrying", attempt, exc)
            await _sleep(delay)
            delay *= 2
    return []


async def send(
    db: AsyncSession, client: httpx.AsyncClient, alerts: list[Alert], dry_run: bool = False
) -> dict[str, int]:
    stats = {"due": len(alerts), "sent": 0, "errors": 0, "disabled": 0}
    if dry_run:
        for a in alerts:
            log.info("would send %s to %s: %s / %s", a.kind, a.device_id, a.title, a.body)
        return stats
    for i in range(0, len(alerts), EXPO_BATCH):
        batch = alerts[i : i + EXPO_BATCH]
        claimed: list[tuple[Alert, uuid.UUID]] = []
        for a in batch:
            row_id = (
                await db.execute(
                    insert(AppSentAlert)
                    .values(
                        id=uuid.uuid4(),
                        device_id=a.device_id,
                        alert_key=a.key,
                        kind=a.kind,
                        item_id=a.item_id,
                        title=a.title,
                        body=a.body,
                        status="queued",
                    )
                    .on_conflict_do_nothing(constraint="uq_docket_app_sent_device_key")
                    .returning(AppSentAlert.id)
                )
            ).scalar_one_or_none()
            if row_id is not None:
                claimed.append((a, row_id))
        await db.commit()
        if not claimed:
            continue
        messages = [
            {
                "to": a.token,
                "title": a.title,
                "body": a.body,
                "sound": "default",
                # A meeting alert has no item; the app opens the meeting.
                "data": {
                    "alert": a.kind,
                    **({"item_id": str(a.item_id)} if a.item_id else {}),
                    "meeting_id": str(a.meeting_id),
                },
            }
            for a, _ in claimed
        ]
        try:
            tickets = await _post(client, messages)
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            # Nothing was delivered; release the claims so the next run retries.
            log.error("Expo push failed after %d attempts: %s", RETRIES, exc)
            await db.execute(
                delete(AppSentAlert).where(AppSentAlert.id.in_([r for _, r in claimed]))
            )
            await db.commit()
            stats["errors"] += len(claimed)
            continue
        for (a, row_id), ticket in zip(claimed, tickets + [{}] * len(claimed), strict=False):
            row = await db.get(AppSentAlert, row_id)
            if ticket.get("status") == "ok":
                row.status, row.ticket_id = "ok", ticket.get("id")
                stats["sent"] += 1
                continue
            row.status = "error"
            row.error = _error_text(ticket) if ticket else "no ticket returned"
            stats["errors"] += 1
            if await _disable_if_gone(db, a.device_id, ticket):
                stats["disabled"] += 1
        await db.commit()
    return stats


def _error_text(result: dict) -> str:
    """One line for a failed ticket or receipt: Expo's error code first (so
    health can count by code), then its message, then any APNs or FCM detail."""
    details = result.get("details") or {}
    code = details.get("error") or "Unknown"
    extra = {k: v for k, v in details.items() if k != "error"}
    text = f"{code}: {result.get('message') or 'no message'}"
    if extra:
        text += " " + json.dumps(extra, sort_keys=True, default=str)
    return text[:1000]


async def _disable_if_gone(db: AsyncSession, device_id: uuid.UUID, result: dict) -> bool:
    """Disable a device Expo says is no longer registered. True when it was active."""
    if (result.get("details") or {}).get("error") != "DeviceNotRegistered":
        return False
    device = await db.get(AppDevice, device_id)
    if device is None or device.disabled_at is not None:
        return False
    device.disabled_at = datetime.now(CHICAGO)
    device.disabled_reason = "Expo: DeviceNotRegistered"
    return True


async def check_receipts(
    db: AsyncSession, client: httpx.AsyncClient, now: datetime
) -> dict[str, int]:
    """Read Expo receipts for accepted tickets (status ``ok``) at least
    RECEIPT_DELAY old. Delivered rows become ``delivered``; failed ones become
    ``failed`` with the error recorded; tickets with no receipt after
    RECEIPT_TTL become ``unconfirmed``. A failed read leaves rows as they are
    for the next run."""
    stats = {
        "receipts_delivered": 0,
        "receipts_failed": 0,
        "receipts_unconfirmed": 0,
        "receipts_disabled": 0,
    }
    rows = (
        (
            await db.execute(
                select(AppSentAlert).where(
                    AppSentAlert.status == "ok",
                    AppSentAlert.ticket_id.is_not(None),
                    AppSentAlert.created_at <= now - RECEIPT_DELAY,
                )
            )
        )
        .scalars()
        .all()
    )
    for i in range(0, len(rows), RECEIPT_BATCH):
        batch = rows[i : i + RECEIPT_BATCH]
        try:
            receipts = await _post(client, {"ids": [r.ticket_id for r in batch]}, EXPO_RECEIPTS_URL)
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            log.error("Expo receipts read failed after %d attempts: %s", RETRIES, exc)
            break
        if not isinstance(receipts, dict):
            receipts = {}
        for row in batch:
            receipt = receipts.get(row.ticket_id)
            if receipt is None:
                if row.created_at <= now - RECEIPT_TTL:
                    row.status = "unconfirmed"
                    stats["receipts_unconfirmed"] += 1
                continue
            if receipt.get("status") == "ok":
                row.status = "delivered"
                stats["receipts_delivered"] += 1
                continue
            row.status = "failed"
            row.error = _error_text(receipt)
            stats["receipts_failed"] += 1
            if (receipt.get("details") or {}).get("error") != "DeviceNotRegistered":
                # Credentials, sender id, size or rate: something we must fix.
                log.error("push receipt failed for alert %s: %s", row.id, row.error)
            if await _disable_if_gone(db, row.device_id, receipt):
                stats["receipts_disabled"] += 1
        await db.commit()
    return stats


async def expire(db: AsyncSession, now: datetime) -> dict[str, int]:
    """Delete devices with no check-in for DEVICE_TTL (follows and sent alerts go
    with them by cascade) and sent alerts older than SENT_TTL."""
    gone = await db.execute(
        delete(AppDevice).where(AppDevice.last_seen_at < now - DEVICE_TTL).returning(AppDevice.id)
    )
    devices = len(gone.all())
    old = await db.execute(
        delete(AppSentAlert)
        .where(AppSentAlert.created_at < now - SENT_TTL)
        .returning(AppSentAlert.id)
    )
    sent = len(old.all())
    await db.commit()
    return {"expired_devices": devices, "expired_sent": sent}


async def collect_and_send(
    db: AsyncSession, client: httpx.AsyncClient, now: datetime, dry_run: bool = False
) -> dict[str, int]:
    """Collect and send one device page at a time. A page that fails is rolled
    back, counted in failed_pages and skipped; the next page still runs."""
    stats = {"due": 0, "sent": 0, "errors": 0, "disabled": 0, "failed_pages": 0}
    async for devices in device_pages(db):
        try:
            page = await send(db, client, await collect_page(db, now, devices), dry_run)
        except Exception:
            log.exception("docket alerts: a page of %d devices failed", len(devices))
            await db.rollback()
            stats["failed_pages"] += 1
            continue
        for k, v in page.items():
            stats[k] = stats.get(k, 0) + v
    return stats


async def run_once(dry_run: bool = False, now: datetime | None = None) -> dict[str, int]:
    now = now or datetime.now(CHICAGO)
    async with sessionmaker()() as db, httpx.AsyncClient(timeout=30.0) as client:
        expired = {} if dry_run else await expire(db, now)
        stats = {**await collect_and_send(db, client, now, dry_run), **expired}
        if not dry_run:
            stats.update(await check_receipts(db, client, now))
    log.info("docket alerts: %s", stats)
    return stats


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--cron", action="store_true", help="single scheduled run that records next_due_at for /api/docket/health")
    args = ap.parse_args()
    interval = float(os.environ.get("DOCKET_ALERTS_INTERVAL_MINUTES", "15")) * 60
    while True:
        started = datetime.now(UTC)
        try:
            stats = await run_once(args.dry_run)
        except Exception:
            if not args.dry_run:
                await heartbeat.record(
                    heartbeat.ALERTS,
                    started_at=started,
                    finished_at=datetime.now(UTC),
                    status="failed",
                    note="The alerts run stopped on an error.",
                    next_due_at=datetime.now(UTC) + timedelta(seconds=interval)
                    if (args.loop or args.cron)
                    else None,
                )
            if not args.loop:
                raise
            log.exception("docket alerts run failed")
        else:
            if not args.dry_run:
                finished = datetime.now(UTC)
                await heartbeat.record(
                    heartbeat.ALERTS,
                    started_at=started,
                    finished_at=finished,
                    status="ok",
                    stats=stats,
                    next_due_at=finished + timedelta(seconds=interval) if (args.loop or args.cron) else None,
                )
        if not args.loop:
            break
        await asyncio.sleep(interval)


if __name__ == "__main__":
    asyncio.run(main())
