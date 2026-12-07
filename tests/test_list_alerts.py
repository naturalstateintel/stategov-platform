"""Alert settings per follow group (workers/list_alerts.py, api/follows.py).

Titles below are real 2025R records: appropriations name their institution in
the title, which is what the campus filter can rely on.
"""

import types
import uuid

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from legtrack_platform.api import follows
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.main import app
from legtrack_platform.workers.list_alerts import (
    ListAlertGate,
    campus_allows,
    list_allows,
    stage_of,
)
from tests.conftest import TEST_DB_DSN

UAMS = "AN ACT FOR THE UNIVERSITY OF ARKANSAS FOR MEDICAL SCIENCES APPROPRIATION FOR THE 2025-2026 FISCAL YEAR."
ASU = "AN ACT FOR THE ARKANSAS STATE UNIVERSITY APPROPRIATION FOR THE 2025-2026 FISCAL YEAR."
ASU_BEEBE = "AN ACT FOR THE ARKANSAS STATE UNIVERSITY - BEEBE APPROPRIATION FOR THE 2025-2026 FISCAL YEAR."
POLICY = "TO AMEND THE LAW CONCERNING CONCURRENT ENROLLMENT."


# -- Pure rules ---------------------------------------------------------------


def test_campus_names_match_whole_words_only():
    assert campus_allows(UAMS, None, ["University of Arkansas for Medical Sciences"], [])
    assert not campus_allows(UAMS, None, ["University of Arkansas at Little Rock"], [])
    # "ASU" inside another word never matches.
    assert not campus_allows("TO FUND THE MEASURE", None, ["ASU"], [])


def test_excluded_names_keep_a_parent_campus_from_matching_its_branches():
    names, but_not = ["Arkansas State University"], ["Arkansas State University - Beebe"]
    assert campus_allows(ASU, None, names, but_not)
    assert not campus_allows(ASU_BEEBE, None, names, but_not)
    # Dash spacing in the name does not matter.
    assert not campus_allows(ASU_BEEBE, None, names, ["Arkansas State University-Beebe"])


def test_policy_bills_that_name_no_campus_do_not_match():
    assert not campus_allows(POLICY, None, ["Arkansas State University"], [])
    assert campus_allows(POLICY, None, [], [])


def test_stage_mapping():
    assert stage_of("hearing_scheduled", {}) == "hearing"
    assert stage_of("important_action", {"kind": "amendment_adopted"}) == "amended"
    assert stage_of("important_action", {"kind": "failed"}) == "floor_vote"
    assert stage_of("important_action", {"kind": "placed_on_calendar"}) is None
    assert stage_of("status_changed", {}) == "final"
    assert stage_of("topic_match", {}) == "new_filing"
    assert stage_of("document_added", {}) is None


def test_list_modes():
    bill = dict(has_bill=True, title=UAMS, subtitle=None)
    assert list_allows({"mode": "all"}, "vote_recorded", {}, **bill)
    assert not list_allows({"mode": "off"}, "status_changed", {}, **bill)
    stages = {"mode": "stages", "stages": ["hearing", "final"]}
    assert list_allows(stages, "hearing_scheduled", {}, **bill)
    assert not list_allows(stages, "vote_recorded", {}, **bill)
    narrowed = {"mode": "all", "campuses": ["University of Arkansas at Little Rock"]}
    assert not list_allows(narrowed, "vote_recorded", {}, **bill)
    # A committee agenda has no bill to narrow by campus.
    assert list_allows(narrowed, "agenda_published", {}, has_bill=False, title=None, subtitle=None)


# -- API and gate ---------------------------------------------------------------


@pytest.fixture
def as_org(endpoint_client, monkeypatch):
    run = uuid.uuid4().hex[:8]
    who = {"sub": f"user_la_{run}", "org_id": f"org_la_{run}", "org_role": "org:admin"}

    async def _claims() -> dict:
        return dict(who)

    async def _no_members(_org):
        return None

    monkeypatch.setattr(follows, "clerk_org_member_ids", _no_members)
    app.dependency_overrides[get_clerk_claims] = _claims
    yield endpoint_client, who
    app.dependency_overrides.pop(get_clerk_claims, None)


async def _seed_bill(title: str) -> tuple[uuid.UUID, str]:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await conn.fetchval("SELECT id FROM sessions WHERE code='2025R' AND jurisdiction='AR'")
        if sid is None:
            sid = uuid.uuid4()
            await conn.execute(
                "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
                "VALUES ($1, '2025R', 2025, 'regular', '2025R', 'AR')",
                sid,
            )
        n = 1_500_000_000 + uuid.uuid4().int % 400_000_000
        bid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, disposition) "
            "VALUES ($1, $2, $3, 'S', 'SB', $4, $5, 'pending')",
            bid, sid, f"SB{n}", n, title,
        )
        return bid, f"SB{n}"
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_group_alerts_save_read_and_reset(as_org):
    client, who = as_org
    _, measure = await _seed_bill(UAMS)
    r = client.put(
        "/api/follows/groups/approps?scope=org",
        json={"label": "Appropriations", "items": [{"type": "bill", "bill": measure, "session_code": "2025R"}]},
    )
    assert r.status_code == 200, r.text
    r = client.put(
        "/api/follows/groups/approps/alerts?scope=org",
        json={"mode": "stages", "stages": ["final", "hearing", "hearing"], "campuses": [" UAMS ", "uams"], "excluded": []},
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"mode": "stages", "stages": ["hearing", "final"], "campuses": ["UAMS"], "excluded": []}
    groups = client.get("/api/follows?scope=org").json()["groups"]
    assert groups[0]["alerts"]["stages"] == ["hearing", "final"]
    assert client.put("/api/follows/groups/approps/alerts?scope=org", json={"mode": "stages", "stages": []}).status_code == 400
    assert client.put("/api/follows/groups/approps/alerts?scope=org", json={"mode": "stages", "stages": ["passed"]}).status_code == 400
    # Back to every update, no campuses: same as never set.
    assert client.put("/api/follows/groups/approps/alerts?scope=org", json={"mode": "all"}).status_code == 200
    assert client.get("/api/follows?scope=org").json()["groups"][0]["alerts"] is None


@pytest.mark.asyncio
async def test_gate_drops_only_the_off_lists_copy(as_org, db: AsyncSession):
    client, who = as_org
    bill, measure = await _seed_bill(ASU_BEEBE)
    item = {"type": "bill", "bill": measure, "session_code": "2025R"}
    for gid in ("quiet", "loud"):
        assert client.put(f"/api/follows/groups/{gid}?scope=org", json={"items": [item]}).status_code == 200
    assert client.put("/api/follows/groups/quiet/alerts?scope=org", json={"mode": "off"}).status_code == 200
    owner = f"org:{who['org_id']}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT id, watchlist_id FROM tenant_watch_subscriptions WHERE tenant_key=$1", owner
        )
    finally:
        await conn.close()
    by_group = {r["watchlist_id"]: r["id"] for r in rows}
    gate = ListAlertGate()

    def event(group: str, event_type: str = "status_changed"):
        return types.SimpleNamespace(
            tenant_key=owner, subscription_item_id=by_group[group], bill_id=bill, event_type=event_type, payload={}
        )

    assert not await gate.allows(db, event("quiet"))
    assert await gate.allows(db, event("loud"))
    # Campus narrowing on the loud list, with the branch excluded.
    assert client.put(
        "/api/follows/groups/loud/alerts?scope=org",
        json={"mode": "all", "campuses": ["Arkansas State University"], "excluded": ["Arkansas State University - Beebe"]},
    ).status_code == 200
    assert not await ListAlertGate().allows(db, event("loud"))
    # An owner with no settings, or an event with no follow, is never touched.
    other = types.SimpleNamespace(tenant_key="org:none", subscription_item_id=uuid.uuid4(), bill_id=bill, event_type="status_changed", payload={})
    assert await ListAlertGate().allows(db, other)
