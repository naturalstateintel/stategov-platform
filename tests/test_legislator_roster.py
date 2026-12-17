"""Roster status ingestion and /api/legislators scoping tests."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from legtrack_platform.models import Legislator
from legtrack_platform.workers import arkleg_ingester


def _row(
    member_id: str,
    first: str,
    last: str,
    member_type: str,
    district: str,
    party: str = "R",
) -> str:
    f = [""] * 19
    f[0] = member_id
    f[1] = first
    f[2] = last
    f[6] = member_type
    f[8] = district
    f[17] = party
    f[18] = last
    return "|".join(f)


@pytest.mark.asyncio
async def test_ingest_legislators_tracks_status_and_district_fallback(db):
    run = uuid.uuid4().hex[:6]
    # Simulate a full-assembly FTP snapshot (>=100 rows) plus a previously seated member absent from the file.
    lines = []
    for i in range(1, 101):
        lines.append(_row(f"H{run}-{i}", f"Rep{i}", f"Inc{run}", "Representative", str(i), "R"))
    # Add an -Elect replacing H-24, a Senator-Elect with District 0 fallback (#688), and resigned #583.
    lines.append(_row(f"HE{run}-24", "Charlene", f"Fite{run}", "Representative-Elect", "24", "R"))
    lines.append(_row("688", "Allison", "Sweatman", "Senator-Elect", "0", "D"))
    lines.append(_row("583", "Ben", "Gilmore", "Senator", "1", "R"))
    lines.append(_row("687", "Harrell", "Wilson", "Senator", "1", "R"))

    # Pre-seed an absent departed member that should flip to former on full ingest.
    departed_id = f"DEP-{run}"
    await arkleg_ingester._ingest_legislators(
        db, _row(departed_id, "Departed", f"Old{run}", "Representative", "8", "R")
    )
    await db.flush()

    await arkleg_ingester._ingest_legislators(db, "\n".join(lines))
    await db.flush()

    rows = {
        r.arkleg_member_id: r
        for r in (
            await db.execute(
                select(Legislator).where(
                    Legislator.arkleg_member_id.in_(
                        [f"H{run}-24", f"HE{run}-24", "688", "583", "687", departed_id]
                    )
                )
            )
        ).scalars().all()
    }
    assert rows[f"H{run}-24"].roster_status == "seated"
    assert rows[f"H{run}-24"].member_type == "Representative"
    assert rows[f"HE{run}-24"].roster_status == "elect"
    assert rows[f"HE{run}-24"].member_type == "Representative-Elect"
    assert rows["688"].roster_status == "elect"
    assert rows["688"].district == "13"  # District 0 fallback applied
    assert rows["583"].roster_status == "former"  # Resigned in-feed override
    assert rows["687"].roster_status == "seated"
    assert rows[departed_id].roster_status == "former"  # Absent from full roster -> former

    # Once ArkLeg populates a real non-zero district for #688, ArkLeg wins over fallback.
    await arkleg_ingester._ingest_legislators(
        db, _row("688", "Allison", "Sweatman", "Senator", "13", "D")
    )
    await db.flush()
    db.expire_all()
    refreshed = (
        await db.execute(select(Legislator).where(Legislator.arkleg_member_id == "688"))
    ).scalar_one()
    assert refreshed.roster_status == "seated"
    assert refreshed.member_type == "Senator"
    assert refreshed.district == "13"


@pytest.mark.asyncio
async def test_api_legislators_roster_scopes_and_jan11_transition(db, endpoint_client):
    run = uuid.uuid4().hex[:6]
    # Use unique high district numbers to isolate from any other test rows.
    d_house = "901"
    d_sen = "902"
    rows_to_add = [
        # Outgoing House incumbent in d_house
        Legislator(
            jurisdiction="AR",
            arkleg_member_id=f"inc-h-{run}",
            first_name="Outgoing",
            last_name=f"IncH{run}",
            full_name=f"Outgoing IncH{run}",
            chamber="H",
            party="R",
            district=d_house,
            member_type="Representative",
            roster_status="seated",
        ),
        # Incoming Rep-Elect replacing d_house
        Legislator(
            jurisdiction="AR",
            arkleg_member_id=f"el-h-{run}",
            first_name="Incoming",
            last_name=f"ElH{run}",
            full_name=f"Incoming ElH{run}",
            chamber="H",
            party="D",
            district=d_house,
            member_type="Representative-Elect",
            roster_status="elect",
        ),
        # Returning Senate incumbent in d_sen (no -Elect)
        Legislator(
            jurisdiction="AR",
            arkleg_member_id=f"ret-s-{run}",
            first_name="Returning",
            last_name=f"RetS{run}",
            full_name=f"Returning RetS{run}",
            chamber="S",
            party="R",
            district=d_sen,
            member_type="Senator",
            roster_status="seated",
        ),
        # Former member
        Legislator(
            jurisdiction="AR",
            arkleg_member_id=f"frm-h-{run}",
            first_name="Former",
            last_name=f"FrmH{run}",
            full_name=f"Former FrmH{run}",
            chamber="H",
            party="R",
            district=d_house,
            member_type="Representative",
            roster_status="former",
        ),
    ]
    db.add_all(rows_to_add)
    await db.commit()

    # Default (incoming): has Incoming ElH + Returning RetS; excludes Outgoing IncH and Former FrmH.
    inc = endpoint_client.get(f"/api/legislators?q={run}").json()
    inc_ids = {r["arkleg_member_id"] for r in inc}
    assert inc_ids == {f"el-h-{run}", f"ret-s-{run}"}

    # Searching the outgoing incumbent directly still excludes them from incoming roster!
    inc_out = endpoint_client.get(f"/api/legislators?q=IncH{run}").json()
    assert inc_out == []

    # Chamber filter works with both H/S and house/senate (case-insensitive).
    h_only = endpoint_client.get(f"/api/legislators?q={run}&chamber=house").json()
    assert [r["arkleg_member_id"] for r in h_only] == [f"el-h-{run}"]
    s_only = endpoint_client.get(f"/api/legislators?q={run}&chamber=S").json()
    assert [r["arkleg_member_id"] for r in s_only] == [f"ret-s-{run}"]

    # roster=seated returns sitting 95th GA rows only.
    seated = endpoint_client.get(f"/api/legislators?q={run}&roster=seated").json()
    assert {r["arkleg_member_id"] for r in seated} == {f"inc-h-{run}", f"ret-s-{run}"}

    # roster=all returns all 4 (including former + outgoing).
    all_rows = endpoint_client.get(f"/api/legislators?q={run}&roster=all").json()
    assert {r["arkleg_member_id"] for r in all_rows} == {
        f"inc-h-{run}",
        f"el-h-{run}",
        f"ret-s-{run}",
        f"frm-h-{run}",
    }

    # Single-legislator detail still resolves former members cleanly (no 404).
    detail = endpoint_client.get(f"/api/legislators/frm-h-{run}")
    assert detail.status_code == 200
    assert detail.json()["roster_status"] == "former"
