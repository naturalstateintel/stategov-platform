"""Reading the ArkLeg roster moves legislators.updated_at, even with no change.

The Square shows legislators.updated_at as the roster source's retrieved_at
("Sources checked ..."). Before 2026-10-27 the Core upsert never touched it,
so a roster read every 15 minutes still showed the day the row last changed.
"""

import uuid

import pytest
from sqlalchemy import text

from legtrack_platform.workers import arkleg_ingester


def _line(member_id: str, first: str, last: str) -> str:
    # LegislativeMembers.txt: 19+ pipe-separated fields; the ingester reads
    # id, first, last, member type, district, party and sponsor name.
    f = [""] * 19
    f[0], f[1], f[2], f[6], f[8], f[17], f[18] = member_id, first, last, "R", "7", "R", last
    return "|".join(f)


@pytest.mark.asyncio
async def test_roster_read_touches_updated_at_without_a_change(db):
    member_id = f"T{uuid.uuid4().hex[:8]}"
    roster = _line(member_id, "Pat", "Roster")
    await arkleg_ingester._ingest_legislators(db, roster)
    await db.execute(
        text(
            "UPDATE legislators SET updated_at = '2026-05-07T00:00:00Z' "
            "WHERE jurisdiction = 'AR' AND arkleg_member_id = :m"
        ),
        {"m": member_id},
    )

    await arkleg_ingester._ingest_legislators(db, roster)

    row = (
        await db.execute(
            text(
                "SELECT updated_at, updated_at > '2026-05-07T00:00:00Z' AS moved, full_name "
                "FROM legislators WHERE jurisdiction = 'AR' AND arkleg_member_id = :m"
            ),
            {"m": member_id},
        )
    ).one()
    assert row.moved
    assert row.full_name == "Pat Roster"
    await db.rollback()
