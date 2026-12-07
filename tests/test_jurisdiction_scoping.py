"""Jurisdiction scoping — the Phase A leak-regression matrix.

Seeds AR + MS rows with deliberately colliding natural keys (same session
code, same measure number, same member id) and asserts the unified
semantics on every read surface:

    omitted ⇒ 'AR'   ·   explicit state ⇒ that state   ·   'ALL' ⇒ both

The MS session is seeded with a HIGHER year than AR's so the resolvers'
year-desc fallback would silently return the MS row if the default-AR
scope ever regresses — that's the exact production bug class this guards.

Endpoint tests seed via asyncpg with run-unique keys (the shared test DB
is not per-test isolated) — same pattern as test_bills.py. The detector
test seeds via ORM models with flush-only (no commit) so its rows discard
on session close.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from legtrack_platform.models import (
    Bill,
    BillSponsor,
    Legislator,
    LegislatorVote,
    RollCallVote,
    Session,
)
from legtrack_platform.workers.anomaly_detect import detect_voted_against_own_bill
from tests.conftest import TEST_DB_DSN


async def _seed_two_states(conn, run: str) -> dict:
    """AR + MS sessions with the SAME code, a bill with the SAME measure
    number in each, and a legislator with the SAME member id in each.
    MS session year > AR year (see module docstring)."""
    ids = {
        "sess_ar": uuid.uuid4(),
        "sess_ms": uuid.uuid4(),
        "bill_ar": uuid.uuid4(),
        "bill_ms": uuid.uuid4(),
        "leg_ar": uuid.uuid4(),
        "leg_ms": uuid.uuid4(),
        "code": f"X{run}",
        "measure": f"HB{run[:4]}",
        "member": f"M{run}",
    }
    for sess_key, juris, year in (("sess_ar", "AR", 2025), ("sess_ms", "MS", 2026)):
        await conn.execute(
            "INSERT INTO sessions (id, jurisdiction, code, year, session_type, name) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            ids[sess_key], juris, ids["code"], year, "regular", f"{juris} Test Session",
        )
    for bill_key, sess_key, juris in (("bill_ar", "sess_ar", "AR"), ("bill_ms", "sess_ms", "MS")):
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7)",
            ids[bill_key], ids[sess_key], ids["measure"], "H", "HB",
            int(run[:4], 16), f"{juris} bill {run}",
        )
    for leg_key, juris in (("leg_ar", "AR"), ("leg_ms", "MS")):
        await conn.execute(
            "INSERT INTO legislators (id, jurisdiction, arkleg_member_id, full_name) "
            "VALUES ($1,$2,$3,$4)",
            ids[leg_key], juris, ids["member"], f"{juris} Member {run}",
        )
    return ids


# ---------------------------------------------------------------------------
# /api/legislators
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legislators_list_scoping_matrix(endpoint_client) -> None:
    run = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_two_states(conn, run)
    finally:
        await conn.close()

    # Omitted ⇒ AR only.
    rows = endpoint_client.get(f"/api/legislators?q={run}").json()
    assert [r["jurisdiction"] for r in rows] == ["AR"]

    # Explicit state ⇒ that state; case-insensitive.
    rows = endpoint_client.get(f"/api/legislators?q={run}&jurisdiction=ms").json()
    assert [r["jurisdiction"] for r in rows] == ["MS"]

    # 'ALL' sentinel ⇒ both states.
    rows = endpoint_client.get(f"/api/legislators?q={run}&jurisdiction=ALL").json()
    assert sorted(r["jurisdiction"] for r in rows) == ["AR", "MS"]


@pytest.mark.asyncio
async def test_legislator_member_id_collision_resolves_ar(endpoint_client) -> None:
    """Numeric member-id collision (MS stores LegiScan people_id in
    arkleg_member_id) must resolve to AR by default — not 500 with
    MultipleResultsFound, not return the MS member."""
    run = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        ids = await _seed_two_states(conn, run)
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/legislators/{ids['member']}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["full_name"] == f"AR Member {run}"

    resp = endpoint_client.get(f"/api/legislators/{ids['member']}?jurisdiction=MS")
    assert resp.status_code == 200, resp.text
    assert resp.json()["full_name"] == f"MS Member {run}"


# ---------------------------------------------------------------------------
# /api/bills
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bills_list_scoping_matrix(endpoint_client) -> None:
    run = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        ids = await _seed_two_states(conn, run)
    finally:
        await conn.close()

    # Session-code collision (AR 2025R vs MS 2025R analog): omitted ⇒ AR.
    body = endpoint_client.get(f"/api/bills?session_code={ids['code']}").json()
    assert body["total"] == 1
    assert body["bills"][0]["title"] == f"AR bill {run}"
    assert body["bills"][0]["pdf_url"] is not None  # ArkLeg link for AR

    body = endpoint_client.get(
        f"/api/bills?session_code={ids['code']}&jurisdiction=MS"
    ).json()
    assert body["total"] == 1
    assert body["bills"][0]["title"] == f"MS bill {run}"
    assert body["bills"][0]["pdf_url"] is None  # no ArkLeg PDFs for MS

    body = endpoint_client.get(
        f"/api/bills?session_code={ids['code']}&jurisdiction=ALL"
    ).json()
    assert body["total"] == 2


@pytest.mark.asyncio
async def test_bare_bill_lookup_resolves_ar_even_when_ms_newer(endpoint_client) -> None:
    """The year-desc fallback in _resolve_bill would pick the MS bill
    (year 2026 > 2025) without the default-AR scope — the silent
    misresolution the critique flagged."""
    run = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        ids = await _seed_two_states(conn, run)
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills/{ids['measure']}")
    assert resp.status_code == 200, resp.text
    detail = resp.json()
    assert detail["title"] == f"AR bill {run}"
    assert detail["pdf_url"] is not None

    resp = endpoint_client.get(f"/api/bills/{ids['measure']}?jurisdiction=MS")
    assert resp.status_code == 200, resp.text
    detail = resp.json()
    assert detail["title"] == f"MS bill {run}"
    assert detail["pdf_url"] is None
    assert detail["session"]["year"] == 2026


# ---------------------------------------------------------------------------
# /api/sessions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sessions_list_scoping_matrix(endpoint_client) -> None:
    run = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        ids = await _seed_two_states(conn, run)
    finally:
        await conn.close()

    def _years(payload):
        return sorted(r["year"] for r in payload if r["code"] == ids["code"])

    assert _years(endpoint_client.get("/api/sessions").json()) == [2025]
    assert _years(
        endpoint_client.get("/api/sessions?jurisdiction=MS").json()
    ) == [2026]
    assert _years(
        endpoint_client.get("/api/sessions?jurisdiction=ALL").json()
    ) == [2025, 2026]


# ---------------------------------------------------------------------------
# /api/hearings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hearings_list_scoping_matrix(endpoint_client) -> None:
    run = uuid.uuid4().hex[:8]
    meeting_id = f"MT{run}"
    # Dynamic near-future timestamp inside the 1-year upcoming horizon so the
    # test never rots and stays included in default `upcoming=True` queries.
    # 15:00 UTC is 09:00 CST / 10:00 CDT (same calendar date in America/Chicago).
    seed_dt = datetime.now(UTC).replace(hour=15, minute=0, second=0, microsecond=0) + timedelta(days=30)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for juris in ("AR", "MS"):
            await conn.execute(
                "INSERT INTO scheduled_meetings "
                "(id, jurisdiction, arkleg_meeting_id, meeting_date, is_legislative) "
                "VALUES ($1,$2,$3,$4,$5)",
                uuid.uuid4(), juris, meeting_id,
                seed_dt, True,
            )
    finally:
        await conn.close()

    def _mine(payload):
        return [
            h for h in payload["hearings"]
            if h["arkleg_meeting_id"] == meeting_id
        ]

    # Pin the query to the seeded calendar date. The default upcoming page is
    # ordered by meeting_date ascending, so once the shared test DB holds more
    # than `limit` upcoming rows this run's seeds can fall off page one
    # and every assertion below reads 0. `on_date` overrides `upcoming` and
    # isolates the seeds regardless of how much other tests have accumulated.
    day = f"on_date={seed_dt.date().isoformat()}&limit=200"
    try:
        assert len(_mine(endpoint_client.get(f"/api/hearings?{day}").json())) == 1
        assert len(
            _mine(endpoint_client.get(f"/api/hearings?{day}&jurisdiction=MS").json())
        ) == 1
        assert len(
            _mine(endpoint_client.get(f"/api/hearings?{day}&jurisdiction=ALL").json())
        ) == 2

        # The default upcoming surface (no on_date) must be AR-scoped too. Its
        # page contents depend on how much the shared DB holds, so assert on
        # `total`, which counts the whole filtered set: default == AR, and ALL
        # is strictly larger while this test's MS seed exists.
        def _total(query):
            return endpoint_client.get(f"/api/hearings?{query}").json()["total"]

        assert _total("limit=1") == _total("limit=1&jurisdiction=AR")
        assert _total("limit=1&jurisdiction=ALL") > _total("limit=1")
    finally:
        # The seeds are committed and permanently 'upcoming' — without cleanup
        # they accumulate across suite runs until the limit=200 page can no
        # longer be guaranteed to contain this run's rows.
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            await conn.execute(
                "DELETE FROM scheduled_meetings WHERE arkleg_meeting_id = $1",
                meeting_id,
            )
        finally:
            await conn.close()


# ---------------------------------------------------------------------------
# /api/anomalies — list filter + payload bill hydration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_anomalies_scoping_and_hydration(endpoint_client) -> None:
    """An AR anomaly whose payload carries a bare measure number must
    hydrate to the AR bill even when an MS bill shares the number (and
    sits in a newer session)."""
    run = uuid.uuid4().hex[:8]
    rule = f"jx_{run}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        ids = await _seed_two_states(conn, run)
        for juris in ("AR", "MS"):
            await conn.execute(
                "INSERT INTO anomalies (id, jurisdiction, rule, payload) "
                "VALUES ($1,$2,$3,$4::jsonb)",
                uuid.uuid4(), juris, rule,
                '{"bill_ids": ["%s"]}' % ids["measure"],
            )
    finally:
        await conn.close()

    rows = endpoint_client.get(f"/api/anomalies?rule={rule}").json()
    assert len(rows) == 1
    assert rows[0]["bills"][0]["title"] == f"AR bill {run}"

    rows = endpoint_client.get(f"/api/anomalies?rule={rule}&jurisdiction=MS").json()
    assert len(rows) == 1
    assert rows[0]["bills"][0]["title"] == f"MS bill {run}"

    rows = endpoint_client.get(f"/api/anomalies?rule={rule}&jurisdiction=ALL").json()
    assert len(rows) == 2


# ---------------------------------------------------------------------------
# Detector scoping — MS votes must not surface under an AR run
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vote_detector_is_jurisdiction_scoped(db: AsyncSession) -> None:
    """Identical sponsor-defection setups in AR and MS; an AR detector run
    surfaces only the AR row, stamped jurisdiction='AR'. Flush-only — rows
    discard on session close."""
    run = uuid.uuid4().hex[:8]
    measure = f"VD{run[:4]}"

    legs = {}
    for juris in ("AR", "MS"):
        sess = Session(
            jurisdiction=juris, code=f"VD{run}", year=2025,
            session_type="regular", name=f"{juris} detector test",
        )
        leg = Legislator(
            jurisdiction=juris, arkleg_member_id=f"VD{run}{juris}",
            full_name=f"{juris} Defector {run}",
        )
        bill = Bill(
            session=sess, bill_id=measure, chamber="H",
            bill_type="HB", bill_number=int(run[:4], 16),
        )
        db.add_all([sess, leg, bill])
        await db.flush()
        vote = RollCallVote(
            bill_id=bill.id, chamber="H", arkleg_rcs=f"vd{run}{juris}",
        )
        db.add(vote)
        await db.flush()
        db.add(BillSponsor(bill_id=bill.id, legislator_id=leg.id, sponsor_type="primary"))
        db.add(LegislatorVote(vote_id=vote.id, legislator_id=leg.id, position="N"))
        await db.flush()
        legs[juris] = leg

    inserted = await detect_voted_against_own_bill(db)  # default jurisdiction='AR'
    assert inserted == 1

    rows = (
        await db.execute(
            text(
                "SELECT jurisdiction, payload->>'legislator_id' AS leg "
                "FROM anomalies WHERE rule = 'voted_against_own_bill' "
                "AND payload->>'bill_id' = :m"
            ),
            {"m": measure},
        )
    ).all()
    assert len(rows) == 1
    assert rows[0].jurisdiction == "AR"
    assert rows[0].leg == str(legs["AR"].id)

    # Symmetric: an MS-scoped run surfaces only the MS defection.
    assert await detect_voted_against_own_bill(db, "MS") == 1
    ms_rows = (
        await db.execute(
            text(
                "SELECT jurisdiction FROM anomalies "
                "WHERE rule = 'voted_against_own_bill' "
                "AND payload->>'bill_id' = :m AND jurisdiction = 'MS'"
            ),
            {"m": measure},
        )
    ).all()
    assert len(ms_rows) == 1


# ---------------------------------------------------------------------------
# /api/me/tracked-bills — track/untrack resolution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_track_bill_resolution_scoped(endpoint_client) -> None:
    run = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        ids = await _seed_two_states(conn, run)
    finally:
        await conn.close()

    # Bare measure number ⇒ AR, even though the MS session is newer.
    resp = endpoint_client.post(
        "/api/me/tracked-bills", json={"bill_id": ids["measure"]}
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["jurisdiction"] == "AR"
    assert body["title"] == f"AR bill {run}"

    # Explicit MS ⇒ the MS bill; both rows coexist with provenance.
    resp = endpoint_client.post(
        "/api/me/tracked-bills",
        json={"bill_id": ids["measure"], "jurisdiction": "MS"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["jurisdiction"] == "MS"

    mine = [
        r for r in endpoint_client.get("/api/me/tracked-bills").json()
        if r["bill_id"] == ids["measure"]
    ]
    assert sorted(r["jurisdiction"] for r in mine) == ["AR", "MS"]

    # Scoped untrack removes exactly the targeted state's row (cleanup).
    assert endpoint_client.delete(
        f"/api/me/tracked-bills/{ids['measure']}?jurisdiction=MS"
    ).status_code == 204
    mine = [
        r for r in endpoint_client.get("/api/me/tracked-bills").json()
        if r["bill_id"] == ids["measure"]
    ]
    assert [r["jurisdiction"] for r in mine] == ["AR"]
    assert endpoint_client.delete(
        f"/api/me/tracked-bills/{ids['measure']}"
    ).status_code == 204
