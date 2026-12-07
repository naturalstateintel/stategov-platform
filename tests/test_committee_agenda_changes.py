"""GET /api/committees/{committee_id}/agenda-changes — public agenda-diff.

Seeds via raw asyncpg (auto-commits), then hits the endpoint through the
`client` fixture (which reads via the conftest `db` session). READ COMMITTED
means the endpoint's transaction, which begins on first query after seeding,
sees the committed seed rows.
"""

import datetime
import json as _json
import re
import uuid

import asyncpg
import pytest
from tests.conftest import TEST_DB_DSN


async def _ensure_session(conn) -> uuid.UUID:
    row = await conn.fetchrow("SELECT id FROM sessions WHERE code='2025R'")
    if row:
        return row["id"]
    sid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO sessions (id, code, year, session_type, name) "
        "VALUES ($1, '2025R', 2025, 'regular', '2025 Regular Session')",
        sid,
    )
    return sid


async def _seed_bill(conn, sid: uuid.UUID, bill_number: str) -> uuid.UUID:
    m = re.match(r"([A-Za-z]+)(\d+)", bill_number)
    btype, bnum = (m.group(1), int(m.group(2))) if m else ("HB", 0)
    bid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO bills "
        "  (id, session_id, bill_id, chamber, bill_type, bill_number, title, disposition) "
        "VALUES ($1,$2,$3,'H',$4,$5,$6,'pending') "
        "ON CONFLICT (session_id, bill_id) DO NOTHING",
        bid, sid, bill_number, btype, bnum, f"Title {bill_number}",
    )
    row = await conn.fetchrow(
        "SELECT id FROM bills WHERE session_id=$1 AND bill_id=$2", sid, bill_number
    )
    return row["id"]


async def _snapshot(conn, meeting_id, bill_uuids, captured_at) -> None:
    await conn.execute(
        "INSERT INTO agenda_snapshots (id, meeting_id, captured_at, bill_ids, source) "
        "VALUES ($1,$2,$3,$4::jsonb,'test')",
        uuid.uuid4(),
        meeting_id,
        captured_at,
        _json.dumps([str(b) for b in bill_uuids]),
    )


@pytest.mark.asyncio
async def test_committee_agenda_changes_added_and_removed(endpoint_client) -> None:
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.timezone.utc)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _ensure_session(conn)
        cid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO committees (id, session_id, name, chamber) VALUES ($1,$2,$3,'H')",
            cid, sid, f"House Public Health {run}",
        )
        bill_a = await _seed_bill(conn, sid, f"HBA{run[:4]}")
        bill_b = await _seed_bill(conn, sid, f"HBB{run[:4]}")
        bill_c = await _seed_bill(conn, sid, f"HBC{run[:4]}")
        mid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO scheduled_meetings "
            "  (id, arkleg_meeting_id, committee_id, meeting_date) VALUES ($1,$2,$3,$4)",
            mid, f"AC-{mid.hex[:10]}", cid, now + datetime.timedelta(days=3),
        )
        # Snapshot 1: [A, C].  Snapshot 2: [A, B] → B added, C removed.
        await _snapshot(conn, mid, [bill_a, bill_c], now - datetime.timedelta(hours=2))
        await _snapshot(conn, mid, [bill_a, bill_b], now)
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/committees/{cid}/agenda-changes")
    assert resp.status_code == 200
    body = resp.json()
    assert body["committee_id"] == str(cid)
    assert len(body["changes"]) == 1

    change = body["changes"][0]
    assert change["arkleg_meeting_id"].startswith("AC-")
    assert change["committee_name"] == f"House Public Health {run}"
    added = {b["bill_id"] for b in change["added"]}
    removed = {b["bill_id"] for b in change["removed"]}
    assert added == {f"HBB{run[:4]}"}
    assert removed == {f"HBC{run[:4]}"}
    assert change["added"][0]["title"] == f"Title HBB{run[:4]}"


@pytest.mark.asyncio
async def test_committee_agenda_changes_empty_when_single_snapshot(endpoint_client) -> None:
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.timezone.utc)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _ensure_session(conn)
        cid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO committees (id, session_id, name, chamber) VALUES ($1,$2,$3,'H')",
            cid, sid, f"Senate Ed {run}",
        )
        bill_a = await _seed_bill(conn, sid, f"SBA{run[:4]}")
        mid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO scheduled_meetings "
            "  (id, arkleg_meeting_id, committee_id, meeting_date) VALUES ($1,$2,$3,$4)",
            mid, f"AC1-{mid.hex[:9]}", cid, now + datetime.timedelta(days=2),
        )
        await _snapshot(conn, mid, [bill_a], now)  # only one snapshot → no diff
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/committees/{cid}/agenda-changes")
    assert resp.status_code == 200
    assert resp.json()["changes"] == []
