"""The org review desk (api/org_review.py): lanes by bill number, each member's
own review, the organization's position and referral, annotations, the queue
and the section report. Every test runs against the real routes and the test
database; Clerk is replaced by a fixed member list."""

from __future__ import annotations

import uuid

import asyncpg
import pytest

from legtrack_platform.api import org_review
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.main import app
from tests.conftest import TEST_DB_DSN

ADMIN = "user_adminAAAAAA"
READER = "user_readerBBBBB"
OTHER = "user_otherCCCCCC"


def _org() -> str:
    return f"org_{uuid.uuid4().hex[:12]}"


@pytest.fixture
def as_caller(endpoint_client, monkeypatch):
    """Sign requests in as a Clerk user in an org, with a role on the token."""
    who: dict = {}
    roster: dict = {"people": [
        {"userId": ADMIN, "name": "Sample Admin", "role": "org:admin"},
        {"userId": READER, "name": "Sample Reader", "role": "org:member"},
        {"userId": OTHER, "name": "Other Reader", "role": "org:member"},
    ]}

    async def _claims() -> dict:
        return dict(who)

    async def _members(_org):
        return roster["people"]

    monkeypatch.setattr(org_review, "clerk_members", _members)
    app.dependency_overrides[get_clerk_claims] = _claims

    def set_caller(sub: str, org: str | None, role: str | None = None, v2: bool = False):
        who.clear()
        who["sub"] = sub
        if org and v2:
            who["o"] = {"id": org, **({"rol": role} if role else {})}
        elif org:
            who["org_id"] = org
            if role:
                who["org_role"] = role
        return endpoint_client

    set_caller.roster = roster
    yield set_caller
    app.dependency_overrides.pop(get_clerk_claims, None)


def _sections():
    return [{"id": "tax", "name": "Tax Section"}, {"id": "family-law", "name": "Family Law"}]


def test_needs_an_active_organization(as_caller):
    r = as_caller(READER, None).get("/api/org/review")
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == "no_organization"


def test_default_desk_and_no_cache(as_caller):
    r = as_caller(READER, _org(), "org:member").get("/api/org/review")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "private, no-store"
    body = r.json()
    assert body["configured"] is False
    assert body["config"]["session"] == org_review.DEFAULT_SESSION
    assert [lane["digit"] for lane in body["config"]["lanes"]] == list(range(10))
    assert body["config"]["sections"] == []
    assert body["me"] == {"userId": READER, "name": "Sample Reader", "role": "org:member", "level": "editor", "tier": "editor"}


def test_admin_only_writes(as_caller):
    org = _org()
    c = as_caller(READER, org, "org:member")
    assert c.put("/api/org/review/sections", json={"sections": _sections()}).status_code == 403
    assert c.put("/api/org/review/config", json={"session": "2025R"}).status_code == 403
    assert c.put("/api/org/review/lanes/3", json={"userId": READER}).status_code == 403
    assert c.get("/api/org/review/members").status_code == 403


def test_role_read_from_membership_when_token_has_none(as_caller):
    org = _org()
    c = as_caller(ADMIN, org)
    r = c.put("/api/org/review/sections", json={"sections": _sections()})
    assert r.status_code == 200, r.text
    assert r.json()["me"]["role"] == "org:admin"


def test_v2_token_role(as_caller):
    org = _org()
    c = as_caller(ADMIN, org, "admin", v2=True)
    assert c.put("/api/org/review/sections", json={"sections": _sections()}).status_code == 200


def test_config_sections_and_lanes(as_caller):
    org = _org()
    c = as_caller(ADMIN, org, "org:admin")
    r = c.put("/api/org/review/sections", json={"sections": _sections()})
    assert r.json()["configured"] is True
    assert r.json()["config"]["sections"] == _sections()
    assert c.put("/api/org/review/sections", json={"sections": [{"id": "Bad Id", "name": "x"}]}).status_code == 400
    assert c.put("/api/org/review/sections", json={"sections": [*_sections(), _sections()[0]]}).status_code == 400

    r = c.put("/api/org/review/lanes/3", json={"userId": READER})
    assert r.status_code == 200
    lane = r.json()["config"]["lanes"][3]
    assert lane == {"digit": 3, "reviewer": {"userId": READER, "label": "Sample Reader"}}
    assert c.put("/api/org/review/lanes/4", json={"userId": "user_notamember1"}).status_code == 400
    assert c.put("/api/org/review/lanes/x", json={"userId": READER}).status_code == 400
    r = c.put("/api/org/review/lanes/3", json={"userId": None})
    assert r.json()["config"]["lanes"][3]["reviewer"] == {"label": org_review.PLACEHOLDER_REVIEWER}

    # a session switch keeps lanes and sections
    c.put("/api/org/review/lanes/7", json={"userId": OTHER})
    r = c.put("/api/org/review/config", json={"session": "2025R"})
    cfg = r.json()["config"]
    assert cfg["session"] == "2025R"
    assert cfg["lanes"][7]["reviewer"]["userId"] == OTHER
    assert cfg["sections"] == _sections()

    # a whole config save never touches the sections
    lanes = [{"digit": d, "reviewer": {"label": f"Lane {d}"}} for d in range(10)]
    r = c.put("/api/org/review/config", json={"config": {"session": "2027R", "billTypes": ["hb", "SB", "HB"], "lanes": lanes}})
    assert r.status_code == 200
    cfg = r.json()["config"]
    assert cfg["billTypes"] == ["HB", "SB"]
    assert cfg["sections"] == _sections()
    assert c.put("/api/org/review/config", json={"config": {"session": "2027R", "billTypes": ["HB"], "lanes": lanes[:9]}}).status_code == 400

    members = c.get("/api/org/review/members").json()["members"]
    assert [m["userId"] for m in members] == [ADMIN, READER, OTHER]
    assert all(set(m) == {"userId", "name"} for m in members)


def test_each_member_keeps_their_own_review(as_caller):
    org = _org()
    as_caller(ADMIN, org, "org:admin").put("/api/org/review/sections", json={"sections": _sections()})

    r = as_caller(READER, org, "org:member").put(
        "/api/org/review/bills/2027R/hb1001/review",
        json={"status": "reviewed", "recommendation": "refer", "sections": ["tax", "tax"], "note": "  Reads fine. "},
    )
    assert r.status_code == 200, r.text
    assert r.json()["key"] == "2027R:HB1001"
    mine = r.json()["bill"]["reviews"][READER]
    assert mine["sections"] == ["tax"]
    assert mine["note"] == "Reads fine."
    assert mine["by"] == {"userId": READER, "name": "Sample Reader"}

    r = as_caller(OTHER, org, "org:member").put("/api/org/review/bills/2027R/HB 1001/review", json={"recommendation": "oppose"})
    reviews = r.json()["bill"]["reviews"]
    assert set(reviews) == {READER, OTHER}
    assert reviews[OTHER]["status"] == "unread"

    # a partial write keeps the rest
    r = as_caller(READER, org, "org:member").put("/api/org/review/bills/2027R/HB1001/review", json={"status": "needs_discussion"})
    mine = r.json()["bill"]["reviews"][READER]
    assert (mine["status"], mine["recommendation"], mine["sections"], mine["note"]) == ("needs_discussion", "refer", ["tax"], "Reads fine.")

    # Clerk cannot name the caller for a moment: the review keeps the name it has
    people = as_caller.roster["people"]
    as_caller.roster["people"] = []
    r = as_caller(READER, org, "org:member").put("/api/org/review/bills/2027R/HB1001/review", json={"note": "Reads fine."})
    as_caller.roster["people"] = people
    assert r.json()["bill"]["reviews"][READER]["by"]["name"] == "Sample Reader"

    c = as_caller(READER, org, "org:member")
    assert c.put("/api/org/review/bills/2027R/HB1001/review", json={"sections": ["nope"]}).status_code == 400
    assert c.put("/api/org/review/bills/2027R/HB1001/review", json={"status": "done"}).status_code == 400
    assert c.put("/api/org/review/bills/1999X/HB1001/review", json={}).status_code == 400
    assert c.put("/api/org/review/bills/2027R/XX1/review", json={}).status_code == 400

    # another organization sees none of it
    other = as_caller(READER, _org(), "org:member").get("/api/org/review").json()
    assert other["bills"] == {}
    mine_org = as_caller(READER, org, "org:member").get("/api/org/review").json()
    assert set(mine_org["bills"]) == {"2027R:HB1001"}
    assert as_caller(READER, org, "org:member").get("/api/org/review?session=2025R").json()["bills"] == {}


def test_position_and_referral(as_caller):
    org = _org()
    a = as_caller(ADMIN, org, "org:admin")
    a.put("/api/org/review/sections", json={"sections": _sections()})
    assert as_caller(READER, org, "org:member").put(
        "/api/org/review/bills/2027R/SB12/position", json={"position": "support", "basis": "x"}
    ).status_code == 403

    a = as_caller(ADMIN, org, "org:admin")
    assert a.put("/api/org/review/bills/2027R/SB12/position", json={"position": "support"}).status_code == 400
    r = a.put("/api/org/review/bills/2027R/SB12/position", json={"position": "support", "basis": "Committee vote, 9 to 2"})
    assert r.json()["bill"]["position"]["position"] == "support"
    r = a.put("/api/org/review/bills/2027R/SB12/referral", json={"sections": ["family-law"], "kind": "comment", "respondBy": "2027-01-20"})
    ref = r.json()["bill"]["referral"]
    assert (ref["sections"], ref["kind"], ref["respondBy"]) == (["family-law"], "comment", "2027-01-20")
    assert a.put("/api/org/review/bills/2027R/SB12/referral", json={"sections": ["tax"], "respondBy": "2027-02-30"}).status_code == 400
    # kind carries over when left out
    r = a.put("/api/org/review/bills/2027R/SB12/referral", json={"sections": ["tax"], "respondBy": None})
    assert r.json()["bill"]["referral"]["kind"] == "comment"
    r = a.put("/api/org/review/bills/2027R/SB12/referral", json={"sections": []})
    assert "referral" not in r.json()["bill"]
    r = a.put("/api/org/review/bills/2027R/SB12/position", json={"position": None})
    assert "position" not in r.json()["bill"]


def test_annotations(as_caller):
    org = _org()
    body = {"docId": 123, "start": {"block": 1, "offset": 2}, "end": {"block": 1, "offset": 9}, "quote": "the words", "comment": "Why?"}
    r = as_caller(READER, org, "org:member").post("/api/org/review/bills/2027R/HB5/annotations", json=body)
    assert r.status_code == 200, r.text
    ann = r.json()["bill"]["annotations"][0]
    assert ann["by"]["userId"] == READER and ann["quote"] == "the words"
    bad = {**body, "end": {"block": 0, "offset": 0}}
    assert as_caller(READER, org, "org:member").post("/api/org/review/bills/2027R/HB5/annotations", json=bad).status_code == 400

    assert as_caller(OTHER, org, "org:member").delete(f"/api/org/review/bills/2027R/HB5/annotations/{ann['id']}").status_code == 403
    assert as_caller(ADMIN, _org(), "org:admin").delete(f"/api/org/review/bills/2027R/HB5/annotations/{ann['id']}").status_code == 404
    r = as_caller(ADMIN, org, "org:admin").delete(f"/api/org/review/bills/2027R/HB5/annotations/{ann['id']}")
    assert r.status_code == 200
    assert r.json()["bill"].get("annotations") is None


async def _seed_bills(numbers: list[int]) -> str:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await conn.fetchval("SELECT id FROM sessions WHERE code='2027R' AND jurisdiction='AR'")
        if sid is None:
            sid = uuid.uuid4()
            await conn.execute(
                "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) VALUES ($1, '2027R', 2027, 'regular', '2027R', 'AR')",
                sid,
            )
        for n in numbers:
            bid = uuid.uuid4()
            await conn.execute(
                "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, disposition, introduced_date) "
                "VALUES ($1, $2, $3, 'H', 'HB', $4, $5, 'pending', DATE '2026-11-16')",
                bid, sid, f"HB{n}", n, f"Desk test bill {n}",
            )
            await conn.execute(
                "INSERT INTO bill_actions (id, bill_id, action_date, action_description, sequence) VALUES ($1, $2, '2026-11-17T15:00:00Z', 'Read the first time', 1)",
                uuid.uuid4(), bid,
            )
    finally:
        await conn.close()
    return "2027R"


@pytest.mark.asyncio
async def test_queue_by_last_digit(as_caller):
    base = 10_000 + uuid.uuid4().int % 4_000 * 10
    await _seed_bills([base + 3, base + 13, base + 4])
    c = as_caller(READER, _org(), "org:member")
    r = c.get("/api/org/review/queue", params={"digit": "3", "from": "2026-11-16", "to": "2026-11-16"})
    assert r.status_code == 200, r.text
    ids = {b["billId"] for b in r.json()["bills"]}
    assert {f"HB{base + 3}", f"HB{base + 13}"} <= ids
    assert f"HB{base + 4}" not in ids
    one = next(b for b in r.json()["bills"] if b["billId"] == f"HB{base + 3}")
    assert one["filedOn"] == "2026-11-16"
    assert one["latestAction"] == {"date": "2026-11-17", "text": "Read the first time"}
    assert one["key"] == f"2027R:HB{base + 3}"
    assert c.get("/api/org/review/queue", params={"digit": "12"}).status_code == 400
    assert c.get("/api/org/review/queue", params={"from": "2026-13-01"}).status_code == 400
    r = c.get("/api/org/review/queue", params={"digit": "3", "to": "2026-11-15"})
    assert f"HB{base + 3}" not in {b["billId"] for b in r.json()["bills"]}


@pytest.mark.asyncio
async def test_section_report(as_caller):
    base = 50_000 + uuid.uuid4().int % 4_000 * 10
    await _seed_bills([base + 1])
    org = _org()
    a = as_caller(ADMIN, org, "org:admin")
    a.put("/api/org/review/sections", json={"sections": _sections()})
    # referred by the committee
    a.put(f"/api/org/review/bills/2027R/HB{base + 1}/referral", json={"sections": ["tax"], "kind": "comment", "respondBy": "2027-01-20"})
    # proposed by a reviewer, no referral yet
    as_caller(READER, org, "org:member").put(f"/api/org/review/bills/2027R/HB{base + 2}/review", json={"recommendation": "refer", "sections": ["tax"], "referKind": "information", "note": "For their files"})
    # proposed, but the committee referred it elsewhere: not on this section's list
    as_caller(READER, org, "org:member").put(f"/api/org/review/bills/2027R/HB{base + 3}/review", json={"recommendation": "refer", "sections": ["tax"]})
    as_caller(ADMIN, org, "org:admin").put(f"/api/org/review/bills/2027R/HB{base + 3}/referral", json={"sections": ["family-law"]})

    r = as_caller(OTHER, org, "org:member").get("/api/org/review/sections/tax/report")
    assert r.status_code == 200, r.text
    bills = r.json()["bills"]
    assert [b["bill"] for b in bills] == [f"HB{base + 1}", f"HB{base + 2}"]
    referred = bills[0]
    assert (referred["status"], referred["kind"], referred["respondBy"]) == ("referred", "comment", "2027-01-20")
    assert referred["record"]["title"] == f"Desk test bill {base + 1}"
    proposed = bills[1]
    assert (proposed["status"], proposed["kind"], proposed["respondBy"]) == ("proposed", "information", None)
    assert proposed["notes"] == [{"by": "Sample Reader", "note": "For their files"}]
    assert proposed["record"] is None
    assert as_caller(OTHER, org, "org:member").get("/api/org/review/sections/nope/report").status_code == 404


def test_bill_id_and_key():
    assert org_review.bill_id("sb 0615") == "SB615"
    assert org_review.bill_id("HJR1") == "HJR1"
    assert org_review.bill_id("ZZ1") is None
    assert org_review.review_key("2026S1", "hb1") == "2026S1:HB1"
    assert org_review.review_key("2026", "hb1") is None


def _earlier_doc(org: str) -> dict:
    by = {"userId": READER, "name": "Sample Reader"}
    adm = {"userId": ADMIN, "name": "Sample Admin"}
    lanes = [{"digit": d, "reviewer": {"label": "[Reviewer]"}} for d in range(10)]
    lanes[1] = {"digit": 1, "reviewer": {"userId": READER, "label": "Sample Reader"}}
    return {
        "schemaVersion": 1, "orgId": org, "createdAt": "2025-01-01T00:00:00Z", "updatedAt": "2025-03-01T00:00:00Z",
        "config": {"session": "2025R", "billTypes": ["HB", "SB"], "lanes": lanes, "sections": _sections()},
        "bills": {
            "2025R:SB 615": {
                "reviews": {READER: {"status": "reviewed", "recommendation": "refer", "note": "A note", "by": by,
                                     "at": "2025-03-01T10:00:00.000Z", "seenActionAt": "2025-02-28", "sections": ["tax", "gone"], "referKind": "comment"}},
                "barPosition": {"position": "support", "basis": "Voted", "by": adm, "at": "2025-03-02T10:00:00.000Z"},
                "referral": {"sections": ["tax"], "kind": "comment", "respondBy": "2025-03-10", "by": adm, "at": "2025-03-02T10:00:00.000Z"},
                "annotations": [{"id": str(uuid.uuid4()), "docId": 5, "start": {"block": 0, "offset": 0}, "end": {"block": 0, "offset": 4},
                                 "quote": "Word", "comment": "", "by": by, "at": "2025-03-01T10:00:00.000Z"}],
            },
            "nonsense": {"reviews": {}},
            "2025R:HB 2": {"reviews": {OTHER: {"status": "bogus", "recommendation": "none", "note": "", "by": {"userId": OTHER, "name": "x"}, "at": "2025-03-01T10:00:00Z", "seenActionAt": None}}},
        },
    }


@pytest.mark.asyncio
async def test_import_earlier_desk(as_caller):
    from legtrack_platform import org_review_import as imp

    org = _org()
    p = imp.plan(_earlier_doc("org_somethingelse"), org)
    s = p.summary()
    assert s == {"sections": 2, "lanes_assigned": 1, "bills": 1, "reviews": 1, "positions": 1, "referrals": 1,
                 "annotations": 1, "skipped": {"bad bill key": 1, "bad review": 1}}
    assert p.entries[0]["sections"] == ["tax"]
    with pytest.raises(ValueError):
        imp.plan({"schemaVersion": 2})

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await imp.existing(conn, org) == 0
        await imp.apply(conn, p)
        with pytest.raises(RuntimeError):
            await imp.apply(conn, p)
    finally:
        await conn.close()

    body = as_caller(READER, org, "org:member").get("/api/org/review").json()
    assert body["configured"] is True
    assert body["config"]["session"] == "2025R"
    assert body["config"]["lanes"][1]["reviewer"]["userId"] == READER
    bill = body["bills"]["2025R:SB615"]
    assert bill["reviews"][READER]["note"] == "A note"
    assert bill["reviews"][READER]["at"].startswith("2025-03-01T10:00:00")
    assert bill["position"]["position"] == "support"
    assert bill["referral"]["respondBy"] == "2025-03-10"
    assert bill["annotations"][0]["quote"] == "Word"


# The Arkansas ingester stores the chamber and the measure type apart: HB1015
# is chamber H, bill_type B. Older rows hold the whole code in bill_type.
PROD_SHAPED_SESSION = "2096S4"
PROD_SHAPED_ROWS = [
    ("HB1015", "H", "B", 1015),
    ("SB10", "S", "B", 10),
    ("HJR1001", "H", "JR", 1001),
    ("SR5", "S", "R", 5),
    ("HB7", "H", "HB", 7),  # legacy shape
]


def _desk_config(session: str, bill_types: list[str]) -> dict:
    lanes = [{"digit": d, "reviewer": {"label": "[Reviewer]"}} for d in range(10)]
    return {"config": {"session": session, "billTypes": bill_types, "lanes": lanes}}


@pytest.fixture
async def prod_shaped_bills():
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute("DELETE FROM sessions WHERE code = $1 AND jurisdiction = 'AR'", PROD_SHAPED_SESSION)
        sid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) VALUES ($1, $2, 2096, 'special', $2, 'AR')",
            sid, PROD_SHAPED_SESSION,
        )
        for bill_id, chamber, kind, number in PROD_SHAPED_ROWS:
            await conn.execute(
                "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, disposition, introduced_date) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, 'pending', DATE '2096-01-12')",
                uuid.uuid4(), sid, bill_id, chamber, kind, number, f"Bill {bill_id}",
            )
        yield PROD_SHAPED_SESSION
    finally:
        await conn.execute("DELETE FROM sessions WHERE code = $1 AND jurisdiction = 'AR'", PROD_SHAPED_SESSION)
        await conn.close()


async def test_queue_matches_chamber_and_measure_type(as_caller, prod_shaped_bills):
    a = as_caller(ADMIN, _org(), "org:admin")

    def queue(**params) -> list[str]:
        r = a.get("/api/org/review/queue", params=params)
        assert r.status_code == 200, r.text
        return [b["billId"] for b in r.json()["bills"]]

    # Default desk types are HB and SB; the session alone moves.
    a.put("/api/org/review/config", json={"session": prod_shaped_bills}).raise_for_status()
    assert queue() == ["HB7", "HB1015", "SB10"]
    bills = {b["billId"]: b for b in a.get("/api/org/review/queue").json()["bills"]}
    assert (bills["HB1015"]["chamber"], bills["SB10"]["chamber"]) == ("H", "S")
    assert queue(digit="5") == ["HB1015"]

    for bill_types, expected in [
        (["HB"], ["HB7", "HB1015"]),
        (["SB"], ["SB10"]),
        (["HJR", "SR"], ["HJR1001", "SR5"]),
        (["SJR", "HR"], []),
        (list(org_review.BILL_TYPES), ["HB7", "HB1015", "HJR1001", "SB10", "SR5"]),
    ]:
        r = a.put("/api/org/review/config", json=_desk_config(prod_shaped_bills, bill_types))
        assert r.status_code == 200, r.text
        assert queue() == expected, bill_types


def test_me_with_no_role_reads_as_viewer():
    """No role from the token or Clerk: `me` says viewer, matching the level."""
    m = org_review.Member(READER, "org_x", None, "Sample Reader")
    assert m.me() == {"userId": READER, "name": "Sample Reader", "role": "org:viewer", "level": "viewer", "tier": "team_leader"}
    m = org_review.Member(READER, "org_x", "", "Sample Reader")
    assert m.me()["role"] == "org:viewer" and m.me()["level"] == "viewer"
    assert org_review.Member(ADMIN, "org_x", "org:admin", "A").me()["role"] == "org:admin"
    assert org_review.Member(READER, "org_x", "org:member", "R").me()["role"] == "org:member"


def test_meeting_actions_use_decision_history_and_staff_scope(as_caller):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    org = _org()
    c = as_caller(ADMIN, org, "org:admin")
    c.put("/api/org/review/sections", json={"sections": _sections()})
    url = "/api/org/review/bills/2027R/SB12/"
    for pos in ("support", "oppose", None):
        assert c.put(url + "position", json={"position": pos, "basis": "Committee vote"}).status_code == 200
    assert c.put(url + "referral", json={"sections": ["tax"], "kind": "comment", "respondBy": "2027-01-20"}).status_code == 200
    assert c.put(url + "referral", json={"sections": []}).status_code == 200
    day = datetime.now(ZoneInfo("America/Chicago")).date()
    path = f"/api/org/review/actions?start={day}&end={day}"
    actions = c.get(path).json()["actions"]
    assert [a["position"] for a in actions if "position" in a] == ["support", "oppose", None]
    assert actions[3]["sections"] == ["tax"] and actions[3]["respondBy"] == "2027-01-20"
    assert actions[4]["sections"] == [] and all("actor_id" not in a and "detail" not in a for a in actions)
    assert c.get("/api/org/review/actions?start=2026-01-01&end=2026-01-02").json()["actions"] == []
    assert as_caller(ADMIN, _org(), "org:admin").get(path).json()["actions"] == []
    assert as_caller(OTHER, org, "org:viewer").get(path).status_code == 403
