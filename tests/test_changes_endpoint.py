"""GET /api/changes: the mark moves when a reader-visible record changes, and
only then; it is public and cacheable for 30 seconds."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest
from tests.conftest import TEST_DB_DSN


def _get(client, code):
    r = client.get("/api/changes", params={"session_code": code})
    assert r.status_code == 200, r.text
    return r


@pytest.mark.asyncio
async def test_changes_mark_moves_on_a_real_change_only(endpoint_client) -> None:
    run = uuid.uuid4().hex[:8]
    code = f"C{run}"
    sess, bill = uuid.uuid4(), uuid.uuid4()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,$3,$4,$5)",
            sess, code, 2027, "regular", "Test Session",
        )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7)",
            bill, sess, "HB1", "H", "HB", 1, "An act",
        )
        r0 = _get(endpoint_client, code)
        assert r0.headers["cache-control"] == "public, max-age=30"
        first = r0.json()
        assert first["parts"]["bills"]["count"] == 1
        assert first["parts"]["actions"]["count"] == 0
        # Nothing changed: the same mark.
        assert _get(endpoint_client, code).json()["mark"] == first["mark"]

        # A new action moves the actions part and the mark.
        await conn.execute(
            "INSERT INTO bill_actions (id, bill_id, action_date, chamber, action_description, sequence) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            uuid.uuid4(), bill, datetime(2027, 1, 12, 10, 5, tzinfo=timezone.utc), "H",
            "Read the first time, rules suspended", 1,
        )
        second = _get(endpoint_client, code).json()
        assert second["parts"]["actions"]["count"] == 1
        assert second["mark"] != first["mark"]
        assert second["parts"]["bills"] == first["parts"]["bills"]

        # A status rollup moves the bills part.
        await conn.execute("UPDATE bills SET status = $1 WHERE id = $2", "Read the first time", bill)
        third = _get(endpoint_client, code).json()
        assert third["parts"]["bills"]["hash"] != second["parts"]["bills"]["hash"]
        assert third["mark"] != second["mark"]

        # Wiping and re-inserting the same action (the ingester's rebuild)
        # leaves the mark alone.
        await conn.execute("DELETE FROM bill_actions WHERE bill_id = $1", bill)
        await conn.execute(
            "INSERT INTO bill_actions (id, bill_id, action_date, chamber, action_description, sequence) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            uuid.uuid4(), bill, datetime(2027, 1, 12, 10, 5, tzinfo=timezone.utc), "H",
            "Read the first time, rules suspended", 1,
        )
        assert _get(endpoint_client, code).json()["mark"] == third["mark"]
    finally:
        await conn.execute("DELETE FROM bill_actions WHERE bill_id = $1", bill)
        await conn.execute("DELETE FROM bills WHERE id = $1", bill)
        await conn.execute("DELETE FROM sessions WHERE id = $1", sess)
        await conn.close()


@pytest.mark.asyncio
async def test_changes_meetings_part_sees_a_posted_meeting(endpoint_client) -> None:
    run = uuid.uuid4().hex[:8]
    mid = uuid.uuid4()
    before = endpoint_client.get("/api/changes").json()["parts"]["meetings"]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO scheduled_meetings (id, jurisdiction, arkleg_meeting_id, meeting_date, location, description) "
            "VALUES ($1,'AR',$2,$3,$4,$5)",
            mid, f"T{run}", datetime.now(timezone.utc) + timedelta(days=2), "Room A", "Test committee",
        )
        after = endpoint_client.get("/api/changes").json()["parts"]["meetings"]
        assert after["count"] == before["count"] + 1
        assert after["hash"] != before["hash"]
    finally:
        await conn.execute("DELETE FROM scheduled_meetings WHERE id = $1", mid)
        await conn.close()


@pytest.mark.asyncio
async def test_changes_sees_sponsors_and_agenda_items(endpoint_client) -> None:
    run = uuid.uuid4().hex[:8]
    code = f"C{run}"
    sess, bill, leg, comm = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    when = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)

    async def agenda_item():
        await conn.execute(
            "INSERT INTO committee_agendas (id, committee_id, meeting_date, bill_id, item_order) "
            "VALUES ($1,$2,$3,$4,$5)",
            uuid.uuid4(), comm, when, bill, 1,
        )

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,$3,$4,$5)",
            sess, code, 2027, "regular", "Test Session",
        )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7)",
            bill, sess, "HB1", "H", "HB", 1, "An act",
        )
        await conn.execute(
            "INSERT INTO legislators (id, jurisdiction, arkleg_member_id, full_name) VALUES ($1,'AR',$2,$3)",
            leg, f"M{run}", "Test Member",
        )
        await conn.execute(
            "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) VALUES ($1,$2,$3,$4,$5)",
            comm, sess, f"K{run}", "Test Committee", "H",
        )
        first = _get(endpoint_client, code).json()

        # A sponsor added from BillSponsors.txt moves the mark.
        await conn.execute(
            "INSERT INTO bill_sponsors (id, bill_id, legislator_id, sponsor_type) VALUES ($1,$2,$3,$4)",
            uuid.uuid4(), bill, leg, "primary",
        )
        second = _get(endpoint_client, code).json()
        assert second["parts"]["sponsors"]["count"] == first["parts"]["sponsors"]["count"] + 1
        assert second["mark"] != first["mark"]

        # A member's details changing from LegislativeMembers.txt moves the
        # sponsors part, with the same sponsors.
        await conn.execute("UPDATE legislators SET party = 'R', district = '12' WHERE id = $1", leg)
        moved = _get(endpoint_client, code).json()
        assert moved["parts"]["sponsors"]["count"] == second["parts"]["sponsors"]["count"]
        assert moved["parts"]["sponsors"]["hash"] != second["parts"]["sponsors"]["hash"]
        second = moved

        # A member filled in on a roll call whose tallies stay the same moves
        # the vote_members part.
        rc = uuid.uuid4()
        await conn.execute(
            "INSERT INTO roll_call_votes (id, bill_id, chamber, arkleg_rcs, yeas) VALUES ($1,$2,'H',$3,1)",
            rc, bill, f"R{run}",
        )
        before = _get(endpoint_client, code).json()
        await conn.execute(
            "INSERT INTO legislator_votes (vote_id, legislator_id, position) VALUES ($1,$2,'Y')",
            rc, leg,
        )
        filled = _get(endpoint_client, code).json()
        assert filled["parts"]["votes"] == before["parts"]["votes"]
        assert filled["parts"]["vote_members"]["hash"] != before["parts"]["vote_members"]["hash"]
        assert filled["mark"] != before["mark"]
        second = filled

        # A version's text extracted after the version row landed moves the
        # versions part (the bills API shows has_text and the PDF from it).
        ver = uuid.uuid4()
        await conn.execute(
            "INSERT INTO bill_versions (id, bill_id, version_label, doc_id) VALUES ($1,$2,'Introduced',$3)",
            ver, bill, int(run[:7], 16),
        )
        listed = _get(endpoint_client, code).json()
        await conn.execute(
            "INSERT INTO bill_version_texts (id, bill_version_id, extract_status, text_content) VALUES ($1,$2,'ok','An act')",
            uuid.uuid4(), ver,
        )
        extracted = _get(endpoint_client, code).json()
        assert extracted["parts"]["versions"]["count"] == listed["parts"]["versions"]["count"]
        assert extracted["parts"]["versions"]["hash"] != listed["parts"]["versions"]["hash"]
        second = extracted

        # A bill put on a committee agenda moves the agendas part.
        await agenda_item()
        third = _get(endpoint_client, code).json()
        assert third["parts"]["agendas"]["hash"] != second["parts"]["agendas"]["hash"]
        assert third["mark"] != second["mark"]

        # The ingester replaces agenda rows every poll: the same item again
        # under a new row id leaves the mark alone.
        await conn.execute("DELETE FROM committee_agendas WHERE committee_id = $1", comm)
        await agenda_item()
        assert _get(endpoint_client, code).json()["mark"] == third["mark"]
    finally:
        await conn.execute("DELETE FROM committee_agendas WHERE committee_id = $1", comm)
        await conn.execute("DELETE FROM bill_versions WHERE bill_id = $1", bill)
        await conn.execute("DELETE FROM roll_call_votes WHERE bill_id = $1", bill)
        await conn.execute("DELETE FROM bill_sponsors WHERE bill_id = $1", bill)
        await conn.execute("DELETE FROM committees WHERE id = $1", comm)
        await conn.execute("DELETE FROM legislators WHERE id = $1", leg)
        await conn.execute("DELETE FROM bills WHERE id = $1", bill)
        await conn.execute("DELETE FROM sessions WHERE id = $1", sess)
        await conn.close()
