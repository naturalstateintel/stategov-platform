"""Sponsor fallback to bills.filed_by, former-member alias resolution, and the
sponsor field on report surfaces (org review queue, section report, and the
org_reports report-sponsors read). Synthetic bills and names only."""

from __future__ import annotations

import uuid

import asyncpg
import pytest

from legtrack_platform.api import org_review
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.bill_sponsor_view import is_committee_name
from legtrack_platform.main import app
from legtrack_platform.workers.arkleg_ingester import (
    SponsorAliasPerson,
    build_sponsor_alias_index,
    resolve_sponsor_alias,
)
from tests.conftest import TEST_DB_DSN

SESSION = "2093S7"
ADMIN = "user_w105aAdminAAAA"
READER = "user_w105aReaderBBB"


def _org() -> str:
    return f"org_w105a{uuid.uuid4().hex[:12]}"


async def _session_id(conn) -> uuid.UUID:
    sid = await conn.fetchval(
        "SELECT id FROM sessions WHERE code = $1 AND jurisdiction = 'AR'", SESSION
    )
    if sid is None:
        sid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
            "VALUES ($1, $2, 2093, 'special', $2, 'AR') ON CONFLICT DO NOTHING",
            sid, SESSION,
        )
        sid = await conn.fetchval(
            "SELECT id FROM sessions WHERE code = $1 AND jurisdiction = 'AR'", SESSION
        )
    return sid


async def _seed() -> dict:
    """Three bills: one member-sponsored (House primary, Senate carrier and a
    cosponsor), one committee-filed, one with nothing at all."""
    n = 20_000 + uuid.uuid4().int % 70_000
    tag = uuid.uuid4().hex[:8]
    out = {
        "member": f"HB{n}",
        "committee": f"HB{n + 1}",
        "bare": f"SB{n + 2}",
        "lead": f"Avery Testlead{tag}",
        "carrier": f"Blake Testcarrier{tag}",
        "co": f"Casey Testco{tag}",
        "filer": f"Joint Testbudget Committee {tag}",
    }
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _session_id(conn)
        ids = {}
        for key, chamber, kind, num, filed_by in (
            ("member", "H", "HB", n, None),
            ("committee", "H", "HB", n + 1, out["filer"]),
            ("bare", "S", "SB", n + 2, None),
        ):
            ids[key] = uuid.uuid4()
            await conn.execute(
                "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, "
                "title, disposition, introduced_date, filed_by) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, 'pending', DATE '2093-01-12', $8)",
                ids[key], sid, out[key], chamber, kind, num, f"W105a sponsor bill {tag}", filed_by,
            )
        for name, chamber, stype in (
            (out["carrier"], "S", "primary"),
            (out["lead"], "H", "primary"),
            (out["co"], "H", "cosponsor"),
        ):
            lid = uuid.uuid4()
            await conn.execute(
                "INSERT INTO legislators (id, jurisdiction, arkleg_member_id, full_name, chamber, party) "
                "VALUES ($1, 'AR', $2, $3, $4, 'I')",
                lid, f"w105a{uuid.uuid4().hex[:12]}", name, chamber,
            )
            await conn.execute(
                "INSERT INTO bill_sponsors (id, bill_id, legislator_id, sponsor_type) "
                "VALUES ($1, $2, $3, $4)",
                uuid.uuid4(), ids["member"], lid, stype,
            )
    finally:
        await conn.close()
    out["ids"] = ids
    return out


# ---------------------------------------------------------------------------
# api/bills.py
# ---------------------------------------------------------------------------


async def test_bill_detail_committee_filed_gets_synthetic_primary(endpoint_client):
    s = await _seed()
    r = endpoint_client.get(f"/api/bills/{s['ids']['committee']}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["primary_sponsor"] == s["filer"]
    assert body["filed_by"] == s["filer"]
    assert body["sponsor_count"] == 0
    assert body["sponsors"] == [
        {
            "arkleg_member_id": "",
            "full_name": s["filer"],
            "party": None,
            "chamber": None,
            "district": None,
            "sponsor_type": "primary",
            "role": "primary",
            "is_committee": True,
        }
    ]


async def test_bill_detail_member_sponsors_unchanged(endpoint_client):
    s = await _seed()
    body = endpoint_client.get(f"/api/bills/{s['ids']['member']}").json()
    assert body["primary_sponsor"] == s["lead"]
    assert body["sponsor_count"] == 3
    assert {sp["full_name"] for sp in body["sponsors"]} == {s["lead"], s["carrier"], s["co"]}
    assert all(sp["is_committee"] is False and sp["arkleg_member_id"] for sp in body["sponsors"])
    co = next(sp for sp in body["sponsors"] if sp["full_name"] == s["co"])
    assert (co["sponsor_type"], co["role"]) == ("cosponsor", "cosponsor")


async def test_bill_detail_no_sponsor_no_filer_stays_empty(endpoint_client):
    s = await _seed()
    body = endpoint_client.get(f"/api/bills/{s['ids']['bare']}").json()
    assert body["sponsors"] == []
    assert body["primary_sponsor"] is None


async def test_bill_list_primary_sponsor_falls_back_and_filter_matches_filer(endpoint_client):
    s = await _seed()
    tag = s["filer"].rsplit(" ", 1)[1]
    r = endpoint_client.get(
        "/api/bills", params={"session_code": SESSION, "sponsor": tag, "limit": 50}
    )
    assert r.status_code == 200, r.text
    got = {b["bill_id"]: b for b in r.json()["bills"]}
    # The filer tag also appears in the member names, so all sponsored bills match.
    assert s["committee"] in got
    assert got[s["committee"]]["primary_sponsor"] == s["filer"]
    assert got[s["committee"]]["sponsor_count"] == 0
    assert got[s["member"]]["primary_sponsor"] == s["lead"]
    assert s["bare"] not in got
    only_filer = endpoint_client.get(
        "/api/bills", params={"session_code": SESSION, "sponsor": f"Testbudget Committee {tag}"}
    ).json()["bills"]
    assert [b["bill_id"] for b in only_filer] == [s["committee"]]


def test_is_committee_name():
    assert is_committee_name("Joint Budget Committee")
    assert is_committee_name("House Management")
    assert is_committee_name("Senate Efficiency")
    assert not is_committee_name("S. Berry")
    assert not is_committee_name("Wing")
    assert not is_committee_name(None)


# ---------------------------------------------------------------------------
# api/org_review.py: the queue and the section report
# ---------------------------------------------------------------------------


@pytest.fixture
def as_caller(endpoint_client, monkeypatch):
    who: dict = {}

    async def _claims() -> dict:
        return dict(who)

    async def _members(_org):
        return [
            {"userId": ADMIN, "name": "Sample Admin", "role": "org:admin"},
            {"userId": READER, "name": "Sample Reader", "role": "org:member"},
        ]

    monkeypatch.setattr(org_review, "clerk_members", _members)
    app.dependency_overrides[get_clerk_claims] = _claims

    def set_caller(sub: str, org: str, role: str):
        who.clear()
        who.update({"sub": sub, "org_id": org, "org_role": role})
        return endpoint_client

    yield set_caller
    app.dependency_overrides.pop(get_clerk_claims, None)


async def test_review_queue_sponsor_is_lead_member_or_filer(as_caller):
    s = await _seed()
    a = as_caller(ADMIN, _org(), "org:admin")
    a.put("/api/org/review/config", json={"session": SESSION}).raise_for_status()
    r = a.get("/api/org/review/queue")
    assert r.status_code == 200, r.text
    bills = {b["billId"]: b for b in r.json()["bills"]}
    # Own-chamber primary wins over the Senate carrier, as in api/bills.py.
    assert bills[s["member"]]["sponsor"] == s["lead"]
    assert bills[s["committee"]]["sponsor"] == s["filer"]
    assert bills[s["bare"]]["sponsor"] is None


async def test_section_report_record_carries_sponsor(as_caller):
    s = await _seed()
    org = _org()
    a = as_caller(ADMIN, org, "org:admin")
    a.put("/api/org/review/sections", json={"sections": [{"id": "tax", "name": "Tax"}]})
    for bill in (s["member"], s["committee"]):
        a.put(
            f"/api/org/review/bills/{SESSION}/{bill}/referral",
            json={"sections": ["tax"], "kind": "information"},
        ).raise_for_status()
    r = as_caller(READER, org, "org:member").get("/api/org/review/sections/tax/report")
    assert r.status_code == 200, r.text
    rec = {b["bill"]: b["record"] for b in r.json()["bills"]}
    assert rec[s["member"]]["sponsor"] == s["lead"]
    assert rec[s["committee"]]["sponsor"] == s["filer"]


# ---------------------------------------------------------------------------
# api/org_reports.py: report-sponsors
# ---------------------------------------------------------------------------


async def test_report_sponsors_endpoint(as_caller):
    s = await _seed()
    c = as_caller(READER, _org(), "org:member")
    refs = ",".join(f"{SESSION}:{b}" for b in (s["member"], s["committee"], s["bare"]))
    r = c.get("/api/org/report-sponsors", params={"refs": refs + f",{SESSION}:HB1"})
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "private, no-store"
    out = r.json()["sponsors"]
    member = out[f"{SESSION}:{s['member']}"]
    assert member["primary_sponsor"] == s["lead"]
    assert member["filed_by"] is None
    assert [sp["full_name"] for sp in member["sponsors"]][:2] == sorted([s["lead"], s["carrier"]])
    assert member["sponsors"][-1] == {
        "full_name": s["co"], "sponsor_type": "cosponsor", "chamber": "H", "party": "I",
        "is_committee": False,
    }
    committee = out[f"{SESSION}:{s['committee']}"]
    assert committee == {
        "primary_sponsor": s["filer"],
        "sponsors": [{"full_name": s["filer"], "sponsor_type": "primary", "chamber": None,
                      "party": None, "is_committee": True}],
        "filed_by": s["filer"],
    }
    assert out[f"{SESSION}:{s['bare']}"] == {"primary_sponsor": None, "sponsors": [], "filed_by": None}


async def test_report_sponsors_leaves_out_a_hidden_bill(as_caller):
    s = await _seed()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO editorial_overlays (jurisdiction, operator_id, operator_name, target_type, "
            "target_id, overlay_kind, slot, payload, created_by, updated_by) "
            "VALUES ('AR', 'op_w105a', 'Operator', 'bill', $1, 'hide_bill', 'hide', "
            "'{\"reason\": \"Test bill\"}'::jsonb, 'op_w105a', 'op_w105a')",
            s["ids"]["committee"],
        )
    finally:
        await conn.close()
    c = as_caller(READER, _org(), "org:member")
    refs = ",".join(f"{SESSION}:{b}" for b in (s["member"], s["committee"]))
    out = c.get("/api/org/report-sponsors", params={"refs": refs}).json()["sponsors"]
    assert set(out) == {f"{SESSION}:{s['member']}"}


def test_report_sponsors_validation(as_caller):
    c = as_caller(READER, _org(), "org:member")
    assert c.get("/api/org/report-sponsors", params={"refs": "not a ref"}).status_code == 400
    assert c.get("/api/org/report-sponsors", params={"refs": ","}).status_code == 400
    many = ",".join(f"{SESSION}:HB{i}" for i in range(1, 202))
    assert c.get("/api/org/report-sponsors", params={"refs": many}).status_code == 400


def test_report_sponsors_needs_org(endpoint_client):
    async def _claims() -> dict:
        return {"sub": READER}

    app.dependency_overrides[get_clerk_claims] = _claims
    try:
        r = endpoint_client.get("/api/org/report-sponsors", params={"refs": f"{SESSION}:HB1"})
        assert r.status_code == 403
    finally:
        app.dependency_overrides.pop(get_clerk_claims, None)


# ---------------------------------------------------------------------------
# workers/arkleg_ingester.py: former-member and short-name aliases
# ---------------------------------------------------------------------------


def _index():
    return build_sponsor_alias_index(
        [
            SponsorAliasPerson("gary", "Gary", "Stubblefield", "G. Stubblefield"),
            SponsorAliasPerson("other", "Pat", "Stubblefield", "Stubblefield"),
            SponsorAliasPerson("wing", "Carlton", "Wing", "Wing"),
            SponsorAliasPerson("stu", "Stu", "Berry", "S. Berry"),
            SponsorAliasPerson("mark", "Mark", "Berry", "M. Berry"),
            SponsorAliasPerson("dana", "Dana", "Smith", None),
            SponsorAliasPerson("dale", "Dale", "Smith", None),
        ]
    )


def test_alias_unique_last_name():
    assert resolve_sponsor_alias("Wing", _index()) == "wing"


def test_alias_initial_disambiguates():
    idx = _index()
    assert resolve_sponsor_alias("G. Stubblefield", idx) == "gary"
    assert resolve_sponsor_alias("P Stubblefield", idx) == "other"
    assert resolve_sponsor_alias("S. Berry", idx) == "stu"
    assert resolve_sponsor_alias("m. berry", idx) == "mark"


def test_alias_ambiguous_or_unknown_is_none():
    idx = _index()
    assert resolve_sponsor_alias("Stubblefield", idx) is None
    assert resolve_sponsor_alias("Berry", idx) is None
    assert resolve_sponsor_alias("D. Smith", idx) is None
    assert resolve_sponsor_alias("Q. Nobody", idx) is None


def test_alias_committee_names_never_resolve():
    idx = _index()
    for name in ("Joint Budget Committee", "House Management", "Senate Efficiency", ""):
        assert resolve_sponsor_alias(name, idx) is None
