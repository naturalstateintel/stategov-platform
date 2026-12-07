"""Arkansas vote thresholds (thresholds.py) and their place on bill detail."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

import asyncpg
import pytest

from legtrack_platform.thresholds import (
    committee_threshold,
    compute_vote_thresholds,
    seats_needed,
)
from tests.conftest import TEST_DB_DSN

APPROP_TITLE = (
    "AN ACT FOR THE DEPARTMENT OF FINANCE AND ADMINISTRATION - DIVISION OF "
    "REVENUE SERVICES APPROPRIATION FOR THE 2025-2026 FISCAL YEAR."
)
EMERGENCY_TEXT = (
    "SECTION 1. Arkansas Code is amended.\n\nSECTION 2. EMERGENCY CLAUSE. It is "
    "found and determined by the General Assembly ... an emergency is declared "
    "to exist, and this act being immediately necessary for the preservation of "
    "the public peace, health, and safety shall become effective on approval."
)


def test_seat_math_uses_elected_seats():
    assert seats_needed("simple_majority", 100) == 51
    assert seats_needed("simple_majority", 35) == 18
    assert seats_needed("three_fourths", 100) == 75
    assert seats_needed("three_fourths", 35) == 27
    assert seats_needed("two_thirds", 100) == 67
    assert seats_needed("two_thirds", 35) == 24


def test_simple_majority_is_the_default():
    t = compute_vote_thresholds(title="AN ACT CONCERNING PUBLIC NOTICE.", subjects=["municipalities"])
    assert t.is_appropriation is False
    assert t.base.kind == "simple_majority"
    assert (t.base.house, t.base.senate) == (51, 18)
    assert t.base.citation == "Ark. Const. Art. 5, § 22"
    assert t.advisory_cues == []
    assert t.emergency_clause.present is False
    assert t.emergency_clause.text_checked is False
    assert t.committee is None
    assert (t.house_seats, t.senate_seats) == (100, 35)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"title": "AN ACT CONCERNING THINGS.", "subjects": ["appropriations"]},
        {"title": APPROP_TITLE},
        {"title": "an act for the office of something reappropriation"},
        {"title": "AN ACT CONCERNING THINGS.", "text": "SECTION 2.  APPROPRIATION - OPERATIONS."},
    ],
)
def test_appropriation_needs_three_fourths(kwargs):
    t = compute_vote_thresholds(**kwargs)
    assert t.is_appropriation is True
    assert t.base.kind == "three_fourths"
    assert (t.base.house, t.base.senate) == (75, 27)
    assert "Amend. 19" in t.base.citation


def test_narrative_appropriation_mention_is_not_an_appropriation():
    t = compute_vote_thresholds(
        title="AN ACT CONCERNING REPORTS.", text="Section 3. Appropriation of funds is discussed."
    )
    assert t.is_appropriation is False


def test_education_appropriation_notes_the_carve_out():
    t = compute_vote_thresholds(
        title="AN ACT FOR THE DEPARTMENT OF EDUCATION - PUBLIC SCHOOL FUND APPROPRIATION "
        "FOR THE 2025-2026 FISCAL YEAR.",
        subjects=["appropriations", "k-12-education"],
    )
    assert t.base.kind == "three_fourths"
    assert t.base.note == (
        "Appropriation: 3/4 supermajority (75/27) unless exempt education, highway, "
        "or debt appropriation"
    )
    cue = next(c for c in t.advisory_cues if c.code == "appropriation_carve_out")
    assert (cue.house, cue.senate) == (51, 18)


def test_plain_appropriation_has_no_carve_out_note():
    t = compute_vote_thresholds(title=APPROP_TITLE)
    assert t.base.note == "Appropriation: 3/4 supermajority (75/27)"
    assert t.advisory_cues == []


def test_emergency_clause_is_a_separate_two_thirds_roll_call():
    t = compute_vote_thresholds(title="AN ACT CONCERNING THINGS.", text=EMERGENCY_TEXT)
    ec = t.emergency_clause
    assert ec.present is True and ec.text_checked is True
    assert ec.kind == "two_thirds"
    assert (ec.house, ec.senate) == (67, 24)
    assert ec.citation == "Ark. Const. Art. 5, § 1 (Amend. 7)"
    assert ec.note == "Separate roll call required for emergency clause"
    # The base threshold never absorbs the emergency clause.
    assert t.base.kind == "simple_majority"


def test_standard_immediate_effect_wording_without_header():
    text = (
        "SECTION 4. It is found ... this act being immediately necessary for the\n"
        "preservation of the public peace, health, and safety shall become effective"
    )
    assert compute_vote_thresholds(title="X", text=text).emergency_clause.present is True


def test_text_without_emergency_clause():
    t = compute_vote_thresholds(title="X", text="SECTION 1. Nothing urgent here.")
    assert t.emergency_clause.present is False
    assert t.emergency_clause.text_checked is True


def test_title_26_tax_rate_increase_is_advisory():
    t = compute_vote_thresholds(
        title="AN ACT TO INCREASE THE RATE OF THE TOBACCO PRODUCTS TAX.",
        code_titles=["26"],
    )
    assert t.base.kind == "simple_majority"
    cue = next(c for c in t.advisory_cues if c.code == "tax_rate_increase")
    assert cue.kind == "three_fourths"
    assert (cue.house, cue.senate) == (75, 27)
    assert cue.citation == "Ark. Const. Art. 5, § 38"


def test_tax_cue_needs_title_26_and_an_increase():
    no_title = compute_vote_thresholds(title="AN ACT TO INCREASE THE TAX RATE.", code_titles=["14"])
    no_increase = compute_vote_thresholds(title="AN ACT TO REDUCE THE TAX RATE.", code_titles=["26"])
    assert no_title.advisory_cues == [] and no_increase.advisory_cues == []


def test_fiscal_session_non_appropriation_cue():
    t = compute_vote_thresholds(title="AN ACT CONCERNING THINGS.", session_type="fiscal")
    cue = next(c for c in t.advisory_cues if c.code == "fiscal_session_introduction")
    assert cue.kind == "two_thirds"
    assert (cue.house, cue.senate) == (67, 24)
    assert "Amend. 86" in cue.citation
    approp = compute_vote_thresholds(title=APPROP_TITLE, session_type="fiscal")
    assert all(c.code != "fiscal_session_introduction" for c in approp.advisory_cues)
    regular = compute_vote_thresholds(title="AN ACT CONCERNING THINGS.", session_type="regular")
    assert regular.advisory_cues == []


def test_committee_majority_from_live_roster():
    cid = uuid.uuid4()
    c = committee_threshold(cid, "Senate Committee", "S", 0, 8)
    assert c.total_members == 8 and c.majority == 5 and c.is_joint is False
    assert c.house_majority is None and c.senate_majority is None
    joint = committee_threshold(cid, "Joint Committee", "J", 20, 9)
    assert joint.is_joint is True
    assert joint.total_members == 29 and joint.majority == 15
    assert (joint.house_majority, joint.senate_majority) == (11, 5)
    empty = committee_threshold(cid, "Empty", "H", 0, 0)
    assert empty.total_members == 0 and empty.majority is None


# ---------------------------------------------------------------------------
# GET /api/bills/{id}
# ---------------------------------------------------------------------------


async def _seed(conn, *, run: str, session_type: str, title: str, joint: bool) -> dict:
    sess, bill, cid, vid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await conn.execute(
        "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
        "VALUES ($1,$2,2026,$3,'Threshold Test','AR')",
        sess, f"V{run}", session_type,
    )
    await conn.execute(
        "INSERT INTO committees (id, session_id, name, chamber) VALUES ($1,$2,$3,$4)",
        cid, sess, f"Threshold Committee {run}", "J" if joint else "H",
    )
    seats = [("H", "house")] * 5 + ([("S", "senate")] * 3 if joint else [])
    for i, (seat, chamber) in enumerate(seats):
        lid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO legislators (id, arkleg_member_id, full_name, chamber, party) "
            "VALUES ($1,$2,$3,$4,'R')",
            lid, f"t-{lid.hex[:10]}", f"Member {run} {i}", chamber,
        )
        # Every other seat leaves the chamber blank, so the legislator's
        # own chamber decides it.
        await conn.execute(
            "INSERT INTO committee_members (committee_id, legislator_id, role, chamber) "
            "VALUES ($1,$2,'member',$3)",
            cid, lid, seat if i % 2 == 0 else None,
        )
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, "
        " current_committee_id) VALUES ($1,$2,$3,'H','HB',$4,$5,$6)",
        bill, sess, f"HB{run[:4]}", int(run[:4], 16), title, cid,
    )
    await conn.execute(
        "INSERT INTO bill_versions (id, bill_id, doc_id, version_label, pdf_url, filed_date) "
        "VALUES ($1,$2,$3,'Introduced',$4,$5)",
        vid, bill, int(run[:7], 16), "https://legiscan.example/text/threshold.pdf",
        date(2026, 4, 9),
    )
    await conn.execute(
        "INSERT INTO bill_version_texts (id, bill_version_id, source_url, text_content, "
        " char_count, extract_status, extractor, retrieved_at) "
        "VALUES ($1,$2,$3,$4,$5,'ok','pypdf',$6)",
        uuid.uuid4(), vid, "https://legiscan.example/text/threshold.pdf", EMERGENCY_TEXT,
        len(EMERGENCY_TEXT), datetime(2026, 4, 9, tzinfo=UTC),
    )
    return {"bill": bill, "committee": cid}


@pytest.mark.asyncio
async def test_bill_detail_carries_vote_thresholds(endpoint_client):
    run = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        seed = await _seed(
            conn, run=run, session_type="fiscal", title="AN ACT CONCERNING THINGS.", joint=True
        )
    finally:
        await conn.close()
    r = endpoint_client.get(f"/api/bills/{seed['bill']}")
    assert r.status_code == 200, r.text
    vt = r.json()["vote_thresholds"]
    assert vt["base"]["kind"] == "simple_majority"
    assert (vt["base"]["house"], vt["base"]["senate"]) == (51, 18)
    assert vt["emergency_clause"]["present"] is True
    assert (vt["emergency_clause"]["house"], vt["emergency_clause"]["senate"]) == (67, 24)
    assert [c["code"] for c in vt["advisory_cues"]] == ["fiscal_session_introduction"]
    cm = vt["committee"]
    assert cm["committee_id"] == str(seed["committee"])
    assert cm["is_joint"] is True
    assert (cm["total_members"], cm["majority"]) == (8, 5)
    assert (cm["house_members"], cm["senate_members"]) == (5, 3)
    assert (cm["house_majority"], cm["senate_majority"]) == (3, 2)


@pytest.mark.asyncio
async def test_bill_detail_appropriation_and_house_committee(endpoint_client):
    run = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        seed = await _seed(conn, run=run, session_type="regular", title=APPROP_TITLE, joint=False)
    finally:
        await conn.close()
    vt = endpoint_client.get(f"/api/bills/{seed['bill']}").json()["vote_thresholds"]
    assert vt["is_appropriation"] is True
    assert (vt["base"]["kind"], vt["base"]["house"], vt["base"]["senate"]) == ("three_fourths", 75, 27)
    assert vt["committee"]["is_joint"] is False
    assert (vt["committee"]["total_members"], vt["committee"]["majority"]) == (5, 3)
    assert vt["committee"]["house_majority"] is None


@pytest.mark.asyncio
async def test_bill_list_does_not_carry_vote_thresholds(endpoint_client):
    run = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed(conn, run=run, session_type="regular", title=APPROP_TITLE, joint=False)
    finally:
        await conn.close()
    r = endpoint_client.get(f"/api/bills?session_code=V{run}")
    assert r.status_code == 200, r.text
    bills = r.json()["bills"]
    assert bills and all("vote_thresholds" not in b for b in bills)
