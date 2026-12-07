"""Regression tests for ArkLeg far-future placeholder meetings and fast-poll snapshot ordering."""
from __future__ import annotations

import datetime
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

from legtrack_platform.config import get_settings
from legtrack_platform.workers import arkleg_ingester
from legtrack_platform.workers.alert_events import (
    emit_agenda_changed_events,
    emit_hearing_follow_events,
)


async def _seed_core(db):
    run_id = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.timezone.utc)
    sid = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO sessions (id, code, year, session_type, name) "
            "VALUES (:id, :code, 2027, 'regular', :name)"
        ),
        {"id": sid, "code": f"2027T{run_id[:3]}", "name": f"Test {run_id}"},
    )
    cid = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO committees (id, session_id, name, chamber) "
            "VALUES (:id, :sid, :name, 'H')"
        ),
        {"id": cid, "sid": sid, "name": f"Test Committee {run_id}"},
    )
    bid_a = uuid.uuid4()
    bid_b = uuid.uuid4()
    for i, bid in enumerate((bid_a, bid_b), start=1):
        await db.execute(
            text(
                "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
                "VALUES (:id, :sid, :bill_id, 'H', 'HB', :num, :title)"
            ),
            {
                "id": bid,
                "sid": sid,
                "bill_id": f"HB{run_id[:4]}{i}",
                "num": 1000 + i,
                "title": f"Test Bill {i}",
            },
        )
    uid = uuid.uuid4()
    await db.execute(
        text("INSERT INTO users (id, clerk_user_id) VALUES (:id, :clerk)"),
        {"id": uid, "clerk": f"clerk_placeholder_{run_id}"},
    )
    return run_id, now, sid, cid, bid_a, bid_b, uid


@pytest.mark.asyncio
async def test_far_future_placeholder_meeting_not_snapshotted(db):
    """ArkLeg parks training/placeholder meetings years out (e.g. 2030-12-25).
    _write_agenda_snapshots_for_current_meetings must skip meetings >1 year out."""
    run_id, now, _sid, cid, bid_a, _bid_b, _uid = await _seed_core(db)

    near_dt = now + datetime.timedelta(days=7)
    far_dt = now + datetime.timedelta(days=4 * 365)
    near_meeting = uuid.uuid4()
    far_meeting = uuid.uuid4()

    for mid, dt, ext in (
        (near_meeting, near_dt, f"NEAR-{run_id}"),
        (far_meeting, far_dt, f"FAR-{run_id}"),
    ):
        await db.execute(
            text(
                "INSERT INTO scheduled_meetings (id, committee_id, arkleg_meeting_id, meeting_date, location) "
                "VALUES (:id, :cid, :ext, :dt, 'Room A, MAC')"
            ),
            {"id": mid, "cid": cid, "ext": ext, "dt": dt},
        )
        await db.execute(
            text(
                "INSERT INTO committee_agendas (id, committee_id, meeting_date, bill_id, item_order, source) "
                "VALUES (gen_random_uuid(), :cid, :dt, :bid, 1, 'ftp')"
            ),
            {"cid": cid, "dt": dt, "bid": bid_a},
        )

    await arkleg_ingester._write_agenda_snapshots_for_current_meetings(db)

    near_count = (
        await db.execute(
            text("SELECT count(*) FROM agenda_snapshots WHERE meeting_id = :mid"),
            {"mid": near_meeting},
        )
    ).scalar_one()
    far_count = (
        await db.execute(
            text("SELECT count(*) FROM agenda_snapshots WHERE meeting_id = :mid"),
            {"mid": far_meeting},
        )
    ).scalar_one()

    assert near_count == 1
    assert far_count == 0


@pytest.mark.asyncio
async def test_far_future_placeholder_meeting_emits_no_agenda_or_hearing_follow_alerts(db):
    """Even when snapshots already exist for a >1yr placeholder meeting, neither
    emit_agenda_changed_events (added/removed) nor emit_hearing_follow_events
    (posted/added/removed) may emit alert_events for it."""
    run_id, now, _sid, cid, bid_a, bid_b, uid = await _seed_core(db)

    far_dt = now + datetime.timedelta(days=4 * 365)
    far_meeting = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO scheduled_meetings (id, committee_id, arkleg_meeting_id, meeting_date, location) "
            "VALUES (:id, :cid, :ext, :dt, 'IT Training Room')"
        ),
        {"id": far_meeting, "cid": cid, "ext": f"TRAIN-{run_id}", "dt": far_dt},
    )
    # Track both bills (triggers bill_watchers -> emit_agenda_changed_events)
    for bid in (bid_a, bid_b):
        await db.execute(
            text("INSERT INTO tracked_bills (user_id, bill_id) VALUES (:uid, :bid)"),
            {"uid": uid, "bid": bid},
        )
    # Follow the committee before both snapshots (triggers emit_hearing_follow_events)
    watcher_since = now - datetime.timedelta(hours=1)
    await db.execute(
        text(
            "INSERT INTO tracked_committees (user_id, committee_id, created_at) "
            "VALUES (:uid, :cid, :since)"
        ),
        {"uid": uid, "cid": cid, "since": watcher_since},
    )
    # Also follow the hearing via tenant_watch_subscriptions before snapshots
    # (exercises hearing-follow agenda_posted keyed by scheduled_meeting_id)
    sub_id = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO tenant_watch_subscriptions "
            "  (id, tenant_key, watchlist_id, item_type, jurisdiction, scheduled_meeting_id, created_at) "
            "VALUES (:id, :tenant, :wl, 'hearing', 'AR', :mid, :since)"
        ),
        {
            "id": sub_id,
            "tenant": f"tenant_{run_id}",
            "wl": f"wl_{run_id}",
            "mid": far_meeting,
            "since": watcher_since,
        },
    )
    # Seed two snapshots: bid_a removed, bid_b added
    await db.execute(
        text(
            "INSERT INTO agenda_snapshots (meeting_id, source, bill_ids, captured_at) "
            "VALUES (:mid, 'ftp', CAST(:ids1 AS jsonb), :t1), "
            "       (:mid, 'ftp', CAST(:ids2 AS jsonb), :t2)"
        ),
        {
            "mid": far_meeting,
            "ids1": f'["{bid_a}"]',
            "t1": now - datetime.timedelta(minutes=20),
            "ids2": f'["{bid_b}"]',
            "t2": now - datetime.timedelta(minutes=5),
        },
    )

    await emit_agenda_changed_events(db)
    await emit_hearing_follow_events(db)

    emitted = (
        await db.execute(
            text(
                "SELECT count(*) FROM alert_events "
                "WHERE payload->>'meeting_id' = :mid "
                "   OR payload->>'scheduled_meeting_id' = :mid"
            ),
            {"mid": str(far_meeting)},
        )
    ).scalar_one()
    assert emitted == 0


@pytest.mark.asyncio
async def test_fast_poll_writes_snapshots_after_scheduled_meetings(db, monkeypatch):
    """Fast poll must run _write_agenda_snapshots_for_current_meetings AFTER
    _ingest_scheduled_meetings so rescheduled/new meetings are snapshotted once."""
    monkeypatch.setenv("ARKLEG_FTP_PASSWORD", "test-placeholder")
    monkeypatch.setenv("ARKLEG_FTP_TLS_SPKI_PIN", "test-placeholder")
    get_settings.cache_clear()

    worker = arkleg_ingester
    worker._FILE_CACHE.clear()
    files = {name: b"" for name in worker.FILES_TO_SYNC}
    measure = ["H", "HB", "1011", f"Order test {uuid.uuid4()}"] + [""] * 9 + ["2026-12-01", "", "", "HB1011", "2027R"]
    files["LegislativeMeasures.txt"] = "|".join(measure).encode("utf-16")
    call_order: list[str] = []

    class FTP:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cwd(self, path):
            assert path == "/Session Information"

    @asynccontextmanager
    async def session():
        yield db

    async def fake_agendas(*args, **kwargs):
        call_order.append(f"agendas:write_snapshots={kwargs.get('write_snapshots', True)}")

    async def fake_meetings(*args, **kwargs):
        call_order.append("scheduled_meetings")

    async def fake_snapshots(*args, **kwargs):
        call_order.append("write_snapshots")

    monkeypatch.setattr(worker, "session_scope", session)
    monkeypatch.setattr(worker.arkleg_ftp, "connect", lambda **kw: FTP())
    monkeypatch.setattr(worker.arkleg_ftp, "fetch", lambda ftp, name: files[name])
    monkeypatch.setattr(worker, "_ingest_committee_agendas", fake_agendas)
    monkeypatch.setattr(worker, "_ingest_scheduled_meetings", fake_meetings)
    monkeypatch.setattr(worker, "_write_agenda_snapshots_for_current_meetings", fake_snapshots)
    monkeypatch.setattr(worker, "emit_alert_events", AsyncMock())
    monkeypatch.setattr(worker, "dispatch_pending_alerts", AsyncMock())
    monkeypatch.setattr(worker, "run_anomaly_detectors", AsyncMock())

    try:
        await worker.poll_once(full=False)
    finally:
        get_settings.cache_clear()

    assert call_order == [
        "agendas:write_snapshots=False",
        "scheduled_meetings",
        "write_snapshots",
    ]
