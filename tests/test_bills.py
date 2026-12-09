"""Bill detail — published text versions (LegiScan-ingested bill_versions).

Seeding is done with a direct asyncpg connection (separate from the TestClient's
own event loop), then the read goes through the shared ``endpoint_client``
fixture — same pattern as test_hearings.py.
"""

from __future__ import annotations

import uuid
from datetime import date

import asyncpg
import pytest

from tests.conftest import TEST_DB_DSN


async def _seed_bill(conn, *, sess, bill, run, measure) -> None:
    await conn.execute(
        "INSERT INTO sessions (id, code, year, session_type, name) "
        "VALUES ($1,$2,$3,$4,$5)",
        sess, f"T{run}", 2025, "regular", "Test Session",
    )
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7)",
        bill, sess, measure, "H", "HB", 1717, "An act concerning versions",
    )


@pytest.mark.asyncio
async def test_bill_detail_exposes_versions_ordered(endpoint_client) -> None:
    """A bill's published versions are surfaced as `versions`, ordered by
    filing date, with the version label + ArkLeg PDF link."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    measure = f"HB{run[:4]}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_bill(conn, sess=sess, bill=bill, run=run, measure=measure)
        # Two versions, inserted out of chronological order to prove sorting.
        await conn.execute(
            "INSERT INTO bill_versions "
            "(id, bill_id, doc_id, version_label, pdf_url, filed_date) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            uuid.uuid4(), bill, int(run[:6], 16) * 10 + 2, "Chaptered",
            "https://www.arkleg.state.ar.us/Acts/FTPDocument?file=952.pdf",
            date(2025, 4, 21),
        )
        await conn.execute(
            "INSERT INTO bill_versions "
            "(id, bill_id, doc_id, version_label, pdf_url, filed_date) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            uuid.uuid4(), bill, int(run[:6], 16) * 10 + 1, "Introduced",
            "https://www.arkleg.state.ar.us/Bills/2025R/Public/HB1717.pdf",
            date(2025, 3, 10),
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills/{bill}")
    assert resp.status_code == 200, resp.text
    versions = resp.json()["versions"]
    assert [v["version_label"] for v in versions] == ["Introduced", "Chaptered"]
    # A mutable current-file link is not a verified Introduced document.
    assert versions[0]["pdf_url"] is None
    assert versions[0]["has_text"] is False
    assert versions[0]["filed_date"] == "2025-03-10"


@pytest.mark.asyncio
async def test_bill_detail_versions_empty_when_none(endpoint_client) -> None:
    """A bill with no ingested versions returns an empty `versions` list — never
    a fabricated version row (hide-not-fake)."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    measure = f"SB{run[:4]}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_bill(conn, sess=sess, bill=bill, run=run, measure=measure)
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills/{bill}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["versions"] == []


@pytest.mark.asyncio
async def test_bills_list_carries_revision_counts(endpoint_client) -> None:
    """The list endpoint surfaces amendment_count/version_count per bill (the
    index register's revision-activity metric) — aggregated, exact, 0 when a
    bill has none."""
    run = uuid.uuid4().hex[:8]
    sess, amended, quiet = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    m_amended, m_quiet = f"HB{run[:4]}", f"SB{run[:4]}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_bill(conn, sess=sess, bill=amended, run=run, measure=m_amended)
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7)",
            quiet, sess, m_quiet, "S", "SB", 99, "A quiet bill",
        )
        for n in (1, 2, 3):
            await conn.execute(
                "INSERT INTO amendments (id, bill_id, amendment_number, status) "
                "VALUES ($1,$2,$3,$4)",
                uuid.uuid4(), amended, f"A{n}", "filed",
            )
        for n in (1, 2):
            await conn.execute(
                "INSERT INTO bill_versions (id, bill_id, doc_id, version_label) "
                "VALUES ($1,$2,$3,$4)",
                uuid.uuid4(), amended, int(run[:6], 16) * 100 + n, f"V{n}",
            )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills?session_code=T{run}&limit=50")
    assert resp.status_code == 200, resp.text
    by_id = {b["bill_id"]: b for b in resp.json()["bills"]}
    assert by_id[m_amended]["amendment_count"] == 3
    assert by_id[m_amended]["version_count"] == 2
    assert by_id[m_quiet]["amendment_count"] == 0
    assert by_id[m_quiet]["version_count"] == 0

    # The detail carries the same counts (consistency with its own lists).
    detail = endpoint_client.get(f"/api/bills/{amended}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["amendment_count"] == 3
    assert detail.json()["version_count"] == 2


async def _seed_sponsor(
    conn, *, bill, name, sponsor_type, member_id, chamber=None
) -> None:
    leg = uuid.uuid4()
    await conn.execute(
        "INSERT INTO legislators (id, jurisdiction, arkleg_member_id, full_name, chamber) "
        "VALUES ($1,$2,$3,$4,$5)",
        leg, "AR", member_id, name, chamber,
    )
    await conn.execute(
        "INSERT INTO bill_sponsors (id, bill_id, legislator_id, sponsor_type) "
        "VALUES ($1,$2,$3,$4)",
        uuid.uuid4(), bill, leg, sponsor_type,
    )


@pytest.mark.asyncio
async def test_bills_list_carries_sponsor_summary(endpoint_client) -> None:
    """The list endpoint surfaces sponsor_count + the primary sponsor's FULL
    name per bill (index cards need names without per-bill fetches; several
    Arkansas members share surnames, so the summary is never a last name)."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    measure = f"HB{run[:4]}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_bill(conn, sess=sess, bill=bill, run=run, measure=measure)
        await _seed_sponsor(
            conn, bill=bill, name="Zed Primary", sponsor_type="primary",
            member_id=f"m{run[:6]}1",
        )
        await _seed_sponsor(
            conn, bill=bill, name="Alice Primary", sponsor_type="primary",
            member_id=f"m{run[:6]}2",
        )
        await _seed_sponsor(
            conn, bill=bill, name="Bob Cosponsor", sponsor_type="cosponsor",
            member_id=f"m{run[:6]}3",
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills?session_code=T{run}")
    assert resp.status_code == 200, resp.text
    rows = resp.json()["bills"]
    assert len(rows) == 1
    assert rows[0]["sponsor_count"] == 3
    # Deterministic pick among co-equal primaries: alphabetically first.
    assert rows[0]["primary_sponsor"] == "Alice Primary"

    # The detail response carries the same summary fields.
    detail = endpoint_client.get(f"/api/bills/{bill}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["sponsor_count"] == 3
    assert detail.json()["primary_sponsor"] == "Alice Primary"


@pytest.mark.asyncio
async def test_primary_sponsor_is_the_lead_from_the_bills_own_chamber(
    endpoint_client,
) -> None:
    """ArkLeg marks a House bill's Senate carrier "primary" too. The summary
    names the House lead even when the carrier sorts first (HB 1186 of 2025:
    Rep. DeAnn Vaught, carried by Sen. Clint Penzo)."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    measure = f"HB{run[:4]}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_bill(conn, sess=sess, bill=bill, run=run, measure=measure)
        await _seed_sponsor(
            conn, bill=bill, name="Clint Penzo", sponsor_type="primary",
            member_id=f"m{run[:6]}1", chamber="S",
        )
        await _seed_sponsor(
            conn, bill=bill, name="DeAnn Vaught", sponsor_type="primary",
            member_id=f"m{run[:6]}2", chamber="H",
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills?session_code=T{run}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["bills"][0]["primary_sponsor"] == "DeAnn Vaught"
    detail = endpoint_client.get(f"/api/bills/{bill}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["primary_sponsor"] == "DeAnn Vaught"


@pytest.mark.asyncio
async def test_bills_list_sponsor_summary_empty_for_committee_filed(
    endpoint_client,
) -> None:
    """Committee-filed bills (no individual sponsor rows) report 0/None —
    never a fabricated name (hide-not-fake)."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    measure = f"SB{run[:4]}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_bill(conn, sess=sess, bill=bill, run=run, measure=measure)
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills?session_code=T{run}")
    assert resp.status_code == 200, resp.text
    rows = resp.json()["bills"]
    assert len(rows) == 1
    assert rows[0]["sponsor_count"] == 0
    assert rows[0]["primary_sponsor"] is None


async def _seed_bill_full(
    conn, *, sess, bill, measure, chamber, bill_type, bill_number,
    disposition, introduced, last_action,
) -> None:
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, "
        "bill_number, title, disposition, introduced_date, last_action_date) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)",
        bill, sess, measure, chamber, bill_type, bill_number,
        f"An act {measure}", disposition, introduced, last_action,
    )


@pytest.mark.asyncio
async def test_bills_list_filters_and_sort(endpoint_client) -> None:
    """disposition (single + comma multi), date ranges, and sort=bill_id all
    work server-side — clients must never fake these over paginated data."""
    from datetime import datetime as dt

    run = uuid.uuid4().hex[:8]
    sess = uuid.uuid4()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) "
            "VALUES ($1,$2,$3,$4,$5)",
            sess, f"T{run}", 2025, "regular", "Facet Test Session",
        )
        b1, b2, b3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        await _seed_bill_full(
            conn, sess=sess, bill=b1, measure="HB2", chamber="H",
            bill_type="B", bill_number=2, disposition="enacted",
            introduced=date(2025, 1, 10), last_action=dt(2025, 4, 1, 12, 0),
        )
        await _seed_bill_full(
            conn, sess=sess, bill=b2, measure="HB10", chamber="H",
            bill_type="B", bill_number=10, disposition="vetoed",
            introduced=date(2025, 2, 20), last_action=dt(2025, 5, 15, 12, 0),
        )
        await _seed_bill_full(
            conn, sess=sess, bill=b3, measure="SB1", chamber="S",
            bill_type="B", bill_number=1, disposition="pending",
            introduced=date(2025, 3, 5), last_action=dt(2025, 3, 5, 12, 0),
        )
    finally:
        await conn.close()

    code = f"T{run}"

    # Single disposition.
    r = endpoint_client.get(f"/api/bills?session_code={code}&disposition=vetoed")
    assert r.status_code == 200, r.text
    assert [b["bill_id"] for b in r.json()["bills"]] == ["HB10"]
    assert r.json()["total"] == 1

    # Comma multi-select.
    r = endpoint_client.get(
        f"/api/bills?session_code={code}&disposition=enacted,pending"
    )
    assert {b["bill_id"] for b in r.json()["bills"]} == {"HB2", "SB1"}

    # Unknown value → 422, never silently ignored.
    r = endpoint_client.get(f"/api/bills?session_code={code}&disposition=nope")
    assert r.status_code == 422

    # Introduced date range (inclusive).
    r = endpoint_client.get(
        f"/api/bills?session_code={code}"
        "&introduced_after=2025-02-20&introduced_before=2025-03-05"
    )
    assert {b["bill_id"] for b in r.json()["bills"]} == {"HB10", "SB1"}

    # Last-action bound is inclusive of the named day.
    r = endpoint_client.get(
        f"/api/bills?session_code={code}&last_action_after=2025-05-15"
    )
    assert [b["bill_id"] for b in r.json()["bills"]] == ["HB10"]

    # sort=bill_id → chamber/type/number order (HB2 before HB10, House
    # before Senate) — not string order.
    r = endpoint_client.get(f"/api/bills?session_code={code}&sort=bill_id")
    assert [b["bill_id"] for b in r.json()["bills"]] == ["HB2", "HB10", "SB1"]

    # Bad sort value → 422.
    r = endpoint_client.get(f"/api/bills?session_code={code}&sort=title")
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_committee_filed_bill_carries_filed_by(endpoint_client) -> None:
    """A committee-filed bill (no individual sponsors) surfaces its filer
    string on both the list and detail responses, and shows the filer as its
    primary sponsor (W105a: committee-filed bills read with no sponsor)."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    measure = f"HB{run[:4]}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) "
            "VALUES ($1,$2,$3,$4,$5)",
            sess, f"T{run}", 2025, "regular", "Filer Test Session",
        )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, "
            "bill_number, title, filed_by) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
            bill, sess, measure, "H", "B", 1001,
            "An appropriation act", "House Management",
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills?session_code=T{run}")
    assert resp.status_code == 200, resp.text
    row = resp.json()["bills"][0]
    assert row["filed_by"] == "House Management"
    assert row["sponsor_count"] == 0
    assert row["primary_sponsor"] == "House Management"

    detail = endpoint_client.get(f"/api/bills/{bill}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["filed_by"] == "House Management"
