"""Verify ArkLeg IT Training Room and KIRTI TESTING placeholder meetings are filtered."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from legtrack_platform.meeting_filters import is_placeholder_meeting, real_meeting_sql
from tests.conftest import TEST_DB_DSN


def test_is_placeholder_meeting_unit() -> None:
    assert is_placeholder_meeting("IT Training Room", "EDUCATION COMMITTEE - SENATE") is True
    assert (
        is_placeholder_meeting("Room 130, Room 138", "EDUCATION COMMITTEE- HOUSE - KIRTI TESTING")
        is True
    )
    assert is_placeholder_meeting("Room 130", "EDUCATION COMMITTEE - SENATE KIRTI TESTING") is True
    assert is_placeholder_meeting("Room A, MAC", "EDUCATION COMMITTEE - SENATE") is False
    assert is_placeholder_meeting(None, None) is False
    assert (
        is_placeholder_meeting("Room 151", "Review of standardized testing in public schools")
        is False
    )


@pytest.mark.asyncio
async def test_upcoming_hearings_excludes_it_training_and_kirti_testing(endpoint_client) -> None:
    run = uuid.uuid4().hex[:8]
    now = datetime.now(UTC)
    soon = now + timedelta(days=5)
    conn = await asyncpg.connect(TEST_DB_DSN)
    ids: list[uuid.UUID] = []
    try:
        for idx, (loc, desc) in enumerate(
            [
                ("IT Training Room", "EDUCATION COMMITTEE - SENATE"),
                ("Room 130, Room 138, Room 149", "EDUCATION COMMITTEE- HOUSE - KIRTI TESTING"),
                ("Room A, MAC", f"Real Committee Hearing {run}"),
                (None, None),
            ]
        ):
            mid = uuid.uuid4()
            ids.append(mid)
            await conn.execute(
                """
                INSERT INTO scheduled_meetings
                    (id, arkleg_meeting_id, jurisdiction, meeting_date, location, description, is_legislative, is_cancelled)
                VALUES ($1, $2, $6, $3, $4, $5, true, false)
                """,
                mid,
                f"ph-{run}-{idx}",
                soon + timedelta(minutes=idx),
                loc,
                desc,
                "AR",
            )

        # Verify SQL predicate directly against Postgres
        rows = await conn.fetch(
            f"SELECT id FROM scheduled_meetings sm WHERE sm.id = ANY($1::uuid[]) AND {real_meeting_sql('sm')}",
            ids,
        )
        kept = {r["id"] for r in rows}
        assert ids[0] not in kept
        assert ids[1] not in kept
        assert ids[2] in kept
        assert ids[3] in kept

        # Verify public /api/hearings?upcoming=true hides the placeholders.
        # Walk every page: the shared suite DB holds upcoming meetings seeded
        # by other tests, and more than one page (limit max 200) of them can
        # sort ahead of ours, so reading only the first page is order-dependent.
        returned_ids: set[str] = set()
        offset = 0
        while True:
            resp = endpoint_client.get(
                "/api/hearings",
                params={"upcoming": "true", "limit": 200, "offset": offset},
            )
            assert resp.status_code == 200
            body = resp.json()
            page = body["hearings"]
            returned_ids.update(item["id"] for item in page)
            offset += len(page)
            if not page or offset >= body["total"]:
                break
        assert str(ids[0]) not in returned_ids
        assert str(ids[1]) not in returned_ids
        assert str(ids[2]) in returned_ids
        assert str(ids[3]) in returned_ids
    finally:
        await conn.execute("DELETE FROM scheduled_meetings WHERE id = ANY($1::uuid[])", ids)
        await conn.close()
