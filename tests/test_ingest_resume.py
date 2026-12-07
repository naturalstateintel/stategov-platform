"""The ingester keeps running when ArkLeg empties LegislativeMeasures.txt.

Covers the 2026-10-27 unstall: stored bills and sessions stand in for the
empty file, meeting field changes are audit-logged, and the first resumed
poll does not alert on past meetings or replay sponsor rosters.
"""

import datetime
import uuid

import asyncpg
import pytest

from legtrack_platform.workers import alert_events, arkleg_ingester
from legtrack_platform.workers.alert_events import (
    emit_agenda_changed_events,
    emit_sponsor_changed_events,
)
from tests.conftest import TEST_DB_DSN
from tests.test_alert_events_emitters import (
    _add_agenda_snapshot,
    _add_sponsor,
    _create_user,
    _seed_legislator,
    _seed_meeting,
    _seed_session_and_bill,
    _track_bill,
)

UTC = datetime.timezone.utc


@pytest.mark.asyncio
async def test_bill_index_from_db_reads_stored_sessions_and_bills(db):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill_uuid = await _seed_session_and_bill(conn, f"HB9{uuid.uuid4().hex[:3]}")
        row = await conn.fetchrow(
            "SELECT b.bill_id, s.code FROM bills b JOIN sessions s ON s.id = b.session_id "
            "WHERE b.id = $1",
            bill_uuid,
        )
    finally:
        await conn.close()

    index = await arkleg_ingester._bill_index_from_db(db)

    assert row["code"] in index["_session_codes"]
    assert any(bid == bill_uuid for _intro, bid in index["_by_measure"][row["bill_id"]])


@pytest.mark.asyncio
async def test_meeting_changes_are_logged_before_overwrite(db):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        meeting = await _seed_meeting(conn)
        m = await conn.fetchrow("SELECT * FROM scheduled_meetings WHERE id = $1", meeting)
    finally:
        await conn.close()

    new_date = datetime.datetime(2026, 6, 16, 13, 30, tzinfo=UTC)
    row = {c: m[c] for c in arkleg_ingester._MEETING_UPDATE_COLUMNS}
    row["arkleg_meeting_id"] = m["arkleg_meeting_id"]
    unchanged = await arkleg_ingester._log_meeting_changes(
        db, [dict(row)], arkleg_ingester._MEETING_UPDATE_COLUMNS, source="ftp"
    )
    row["meeting_date"] = new_date
    row["is_cancelled"] = True
    changed = await arkleg_ingester._log_meeting_changes(
        db, [row], arkleg_ingester._MEETING_UPDATE_COLUMNS, source="ftp"
    )
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        logged = await conn.fetch(
            "SELECT field, old_value, new_value, source FROM scheduled_meeting_changes "
            "WHERE meeting_id = $1 ORDER BY field",
            meeting,
        )
    finally:
        await conn.close()

    assert unchanged == 0
    assert changed == 2
    assert [r["field"] for r in logged] == ["is_cancelled", "meeting_date"]
    assert logged[0]["old_value"] == "False" and logged[0]["new_value"] == "True"
    assert logged[1]["new_value"] == new_date.isoformat()
    assert {r["source"] for r in logged} == {"ftp"}


@pytest.mark.asyncio
async def test_agenda_changes_on_past_meetings_do_not_alert(db, monkeypatch):
    today = datetime.datetime.now(UTC).date()
    monkeypatch.setattr(alert_events, "_MEETING_ALERT_FLOOR", today)
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_resume_{run_id}")
        bill_a = await _seed_session_and_bill(conn, f"HBR{run_id[:4]}")
        bill_b = await _seed_session_and_bill(conn, f"HBS{run_id[:4]}")
        await _track_bill(conn, u, bill_b)
        past = await _seed_meeting(conn)
        future = await _seed_meeting(conn)
        now = datetime.datetime.now(UTC)
        for meeting, when in ((past, now - datetime.timedelta(days=3)),
                              (future, now + datetime.timedelta(days=2))):
            await conn.execute(
                "UPDATE scheduled_meetings SET meeting_date = $2 WHERE id = $1", meeting, when
            )
            await _add_agenda_snapshot(
                conn, meeting, [bill_a], captured_at=now - datetime.timedelta(minutes=45)
            )
            await _add_agenda_snapshot(
                conn, meeting, [bill_a, bill_b], captured_at=now - datetime.timedelta(minutes=1)
            )
    finally:
        await conn.close()

    await emit_agenda_changed_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT payload->>'meeting_id' AS meeting_id FROM alert_events "
            "WHERE event_type = 'agenda_changed' AND user_id = $1",
            u,
        )
    finally:
        await conn.close()

    assert [r["meeting_id"] for r in rows] == [str(future)]


@pytest.mark.asyncio
async def test_new_tenant_subscription_does_not_replay_sponsor_roster(db):
    run_id = uuid.uuid4().hex[:8]
    tenant = f"org:resume_{run_id}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill_uuid = await _seed_session_and_bill(conn, f"HBT{run_id[:4]}")
        old = await _seed_legislator(conn, f"Old{run_id[:4]}")
        await _add_sponsor(conn, bill_uuid, old, "primary")
        await conn.execute(
            "UPDATE bill_sponsors SET created_at = now() - interval '30 days' "
            "WHERE bill_id = $1",
            bill_uuid,
        )
        await conn.execute(
            "INSERT INTO tenant_watch_subscriptions "
            "(id, tenant_key, watchlist_id, item_type, jurisdiction, bill_id, created_at) "
            "VALUES ($1, $2, 'wl-resume', 'bill', 'AR', $3, now() - interval '1 day')",
            uuid.uuid4(), tenant, bill_uuid,
        )
        new = await _seed_legislator(conn, f"New{run_id[:4]}")
        await _add_sponsor(conn, bill_uuid, new, "co")
    finally:
        await conn.close()

    await emit_sponsor_changed_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        names = await conn.fetch(
            "SELECT payload->>'sponsor_name' AS name FROM alert_events "
            "WHERE event_type = 'sponsor_changed' AND tenant_key = $1",
            tenant,
        )
    finally:
        await conn.close()

    assert [r["name"] for r in names] == [f"New{run_id[:4]}"]
