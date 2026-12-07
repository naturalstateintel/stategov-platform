"""Committee follows match meetings by ArkLeg committee code.

`committees` holds one row per (session, ArkLeg code) and the ingester links
meetings and agendas to the newest session's row, so a follow of an older
session's row has to reach its same-code kin. Every committee match, the
followed row included, is gated to changes first detected at or after
_COMMITTEE_CODE_MATCH_SINCE (no replay of what the old join missed).

Seeding via raw asyncpg (auto-commits); emitters run against the conftest
`db` session, same pattern as test_hearing_follows.py.
"""

import datetime
import json
import uuid

import asyncpg
import pytest

from legtrack_platform.workers import alert_events
from legtrack_platform.workers.alert_events import (
    _emit_agenda_posted_events,
    emit_agenda_amendment_events,
    emit_hearing_follow_events,
    emit_tenant_committee_events,
)
from tests.conftest import TEST_DB_DSN

UTC = datetime.UTC
# The shipped cutoff is a fixed instant; pin a recent one so "after the
# cutoff" means "now" whenever the suite runs.
CUTOFF = datetime.datetime.now(UTC) - datetime.timedelta(days=1)
BEFORE_CUTOFF = CUTOFF - datetime.timedelta(days=30)


@pytest.fixture(autouse=True)
def _cutoff(monkeypatch):
    monkeypatch.setattr(alert_events, "_COMMITTEE_CODE_MATCH_SINCE", CUTOFF)


async def _session(conn, run: str, suffix: str, jurisdiction: str = "AR") -> uuid.UUID:
    sid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
        "VALUES ($1,$2,2026,'regular','Test Session',$3)",
        sid, f"CM{run}{suffix}", jurisdiction,
    )
    return sid


async def _committee(conn, session_id: uuid.UUID, code: str) -> uuid.UUID:
    cid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
        "VALUES ($1,$2,$3,'Code Match Test Committee','S')",
        cid, session_id, code,
    )
    return cid


async def _seed_kin(conn) -> dict:
    """Followed row (old session) + same-code row (new session, where the
    meeting lives) + same-code row in another jurisdiction."""
    run = uuid.uuid4().hex[:8]
    code = f"CM{run}"
    old_s = await _session(conn, run, "a")
    new_s = await _session(conn, run, "b")
    other_s = await _session(conn, run, "c", jurisdiction="XX")
    followed = await _committee(conn, old_s, code)
    current = await _committee(conn, new_s, code)
    foreign = await _committee(conn, other_s, code)
    return {"run": run, "followed": followed, "current": current, "foreign": foreign}


async def _meeting(conn, committee_id: uuid.UUID, run: str, days: int = 3):
    mid = uuid.uuid4()
    when = datetime.datetime.now(UTC) + datetime.timedelta(days=days)
    await conn.execute(
        "INSERT INTO scheduled_meetings (id, arkleg_meeting_id, committee_id, meeting_date) "
        "VALUES ($1,$2,$3,$4)",
        mid, f"CM{run}{uuid.uuid4().hex[:4]}", committee_id, when,
    )
    return mid, when


async def _bill(conn, run: str) -> uuid.UUID:
    sid = (await conn.fetchrow("SELECT id FROM sessions WHERE code LIKE $1", f"CM{run}a"))["id"]
    bid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, disposition) "
        "VALUES ($1,$2,$3,'S','SB',$4,'Test','pending')",
        bid, sid, f"SB{run}", int(run[:6], 16) % 100000,
    )
    return bid


async def _agenda(conn, committee_id, meeting_date, bill_id) -> None:
    await conn.execute(
        "INSERT INTO committee_agendas (id, committee_id, meeting_date, bill_id, item_order, source) "
        "VALUES ($1,$2,$3,$4,0,'ftp')",
        uuid.uuid4(), committee_id, meeting_date, bill_id,
    )


async def _agenda_snapshot(conn, meeting_id, bill_ids, at) -> None:
    await conn.execute(
        "INSERT INTO agenda_snapshots (id, meeting_id, captured_at, bill_ids, source) "
        "VALUES ($1,$2,$3,$4::jsonb,'test')",
        uuid.uuid4(), meeting_id, at, json.dumps([str(b) for b in bill_ids]),
    )


async def _user_following(conn, committee_id, run: str) -> uuid.UUID:
    uid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO users (id, clerk_user_id, email) VALUES ($1,$2,$3)",
        uid, f"user_cm_{run}_{uuid.uuid4().hex[:4]}", f"cm{run}@example.com",
    )
    await conn.execute(
        "INSERT INTO tracked_committees (user_id, committee_id, created_at) VALUES ($1,$2,$3)",
        uid, committee_id, BEFORE_CUTOFF - datetime.timedelta(days=30),
    )
    return uid


async def _tenant_following(conn, committee_id, tenant: str) -> uuid.UUID:
    sid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO tenant_watch_subscriptions "
        "(id, tenant_key, watchlist_id, item_type, jurisdiction, committee_id, created_at) "
        "VALUES ($1,$2,'wl-cm','committee','AR',$3,$4)",
        sid, tenant, committee_id, BEFORE_CUTOFF - datetime.timedelta(days=30),
    )
    return sid


async def _user_events(conn, user_id, event_type) -> list:
    return await conn.fetch(
        "SELECT * FROM alert_events WHERE user_id=$1 AND event_type=$2", user_id, event_type
    )


async def _sub_events(conn, sub_id, event_type) -> list:
    return await conn.fetch(
        "SELECT * FROM alert_events WHERE subscription_item_id=$1 AND event_type=$2",
        sub_id, event_type,
    )


@pytest.mark.asyncio
async def test_agenda_posted_reaches_same_code_committee(db) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        k = await _seed_kin(conn)
        user = await _user_following(conn, k["followed"], k["run"])
        sub = await _tenant_following(conn, k["followed"], f"cm_{k['run']}")
        meet, when = await _meeting(conn, k["current"], k["run"])
        bill = await _bill(conn, k["run"])
        await _agenda(conn, k["current"], when, bill)
        await _agenda_snapshot(conn, meet, [], BEFORE_CUTOFF)
        await _agenda_snapshot(conn, meet, [bill], datetime.datetime.now(UTC))
    finally:
        await conn.close()

    await _emit_agenda_posted_events(db)
    await emit_tenant_committee_events(db)
    await db.commit()
    await _emit_agenda_posted_events(db)
    await emit_tenant_committee_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        user_rows = await _user_events(conn, user, "agenda_posted")
        sub_rows = await _sub_events(conn, sub, "agenda_posted")
    finally:
        await conn.close()
    assert len(user_rows) == 1
    assert len(sub_rows) == 1
    # Keyed to the followed row, so delivery and idempotency see the follow.
    assert user_rows[0]["committee_id"] == k["followed"]
    assert json.loads(user_rows[0]["payload"])["scheduled_meeting_id"] == str(meet)


@pytest.mark.asyncio
async def test_agenda_posted_before_cutoff_is_not_replayed(db) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        k = await _seed_kin(conn)
        user = await _user_following(conn, k["followed"], k["run"])
        sub = await _tenant_following(conn, k["followed"], f"cm_{k['run']}")
        meet, when = await _meeting(conn, k["current"], k["run"])
        bill = await _bill(conn, k["run"])
        await _agenda(conn, k["current"], when, bill)
        # Bills were already on the agenda before the cutoff: that is the
        # backlog the old join missed, and it stays missed.
        await _agenda_snapshot(conn, meet, [bill], BEFORE_CUTOFF)
    finally:
        await conn.close()

    await _emit_agenda_posted_events(db)
    await emit_tenant_committee_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _user_events(conn, user, "agenda_posted") == []
        assert await _sub_events(conn, sub, "agenda_posted") == []
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_followed_row_before_cutoff_is_not_replayed(db) -> None:
    # The 2026-10-27 relink moved meetings onto the rows people follow, so a
    # direct match is gated too: what the old join missed stays missed.
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        k = await _seed_kin(conn)
        user = await _user_following(conn, k["followed"], k["run"])
        sub = await _tenant_following(conn, k["followed"], f"cm_{k['run']}")
        meet, when = await _meeting(conn, k["followed"], k["run"])
        bill = await _bill(conn, k["run"])
        await _agenda(conn, k["followed"], when, bill)
        await _agenda_snapshot(conn, meet, [bill], BEFORE_CUTOFF)
    finally:
        await conn.close()

    await _emit_agenda_posted_events(db)
    await emit_tenant_committee_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _user_events(conn, user, "agenda_posted") == []
        assert await _sub_events(conn, sub, "agenda_posted") == []
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_other_jurisdiction_same_code_does_not_match(db) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        k = await _seed_kin(conn)
        user = await _user_following(conn, k["followed"], k["run"])
        meet, when = await _meeting(conn, k["foreign"], k["run"])
        bill = await _bill(conn, k["run"])
        await _agenda(conn, k["foreign"], when, bill)
        await _agenda_snapshot(conn, meet, [bill], datetime.datetime.now(UTC))
    finally:
        await conn.close()

    await _emit_agenda_posted_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _user_events(conn, user, "agenda_posted") == []
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_agenda_amendment_code_match_gated_on_amendment_first_seen(db) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        k = await _seed_kin(conn)
        user = await _user_following(conn, k["followed"], k["run"])
        _meet, when = await _meeting(conn, k["current"], k["run"], days=2)
        bill = await _bill(conn, k["run"])
        await _agenda(conn, k["current"], when, bill)
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, amendment_number, filed_date, status, created_at) "
            "VALUES ($1,$2,'1',$3,'filed',$4)",
            uuid.uuid4(), bill, BEFORE_CUTOFF.date(), BEFORE_CUTOFF,
        )
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, amendment_number, filed_date, status) "
            "VALUES ($1,$2,'2',$3,'filed')",
            uuid.uuid4(), bill, datetime.date.today(),
        )
    finally:
        await conn.close()

    await emit_agenda_amendment_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await _user_events(conn, user, "agenda_amendment")
    finally:
        await conn.close()
    assert [json.loads(r["payload"])["amendment_number"] for r in rows] == ["2"]


@pytest.mark.asyncio
async def test_agenda_changed_reaches_code_followers_after_cutoff_only(db) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        k = await _seed_kin(conn)
        user = await _user_following(conn, k["followed"], k["run"])
        sub = await _tenant_following(conn, k["followed"], f"cm_{k['run']}")
        old_meet, _ = await _meeting(conn, k["current"], k["run"], days=4)
        new_meet, _ = await _meeting(conn, k["current"], k["run"], days=5)
        bill = await _bill(conn, k["run"])
        # Change detected before the cutoff: not replayed.
        await _agenda_snapshot(conn, old_meet, [], BEFORE_CUTOFF - datetime.timedelta(days=1))
        await _agenda_snapshot(conn, old_meet, [bill], BEFORE_CUTOFF)
        # Change detected after the cutoff: fires.
        now = datetime.datetime.now(UTC)
        await _agenda_snapshot(conn, new_meet, [], now - datetime.timedelta(minutes=5))
        await _agenda_snapshot(conn, new_meet, [bill], now)
    finally:
        await conn.close()

    await emit_hearing_follow_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        user_rows = await _user_events(conn, user, "agenda_changed")
        sub_rows = await _sub_events(conn, sub, "agenda_changed")
    finally:
        await conn.close()
    assert [json.loads(r["payload"])["meeting_id"] for r in user_rows] == [str(new_meet)]
    assert [json.loads(r["payload"])["meeting_id"] for r in sub_rows] == [str(new_meet)]
