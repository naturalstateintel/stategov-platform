"""Amended since review (review_baseline.py) and scoped organization bill notes.

External reviews (api/reviews.py) and the org desk's member reviews
(api/org_review.py) keep the bill's newest version and amendment count from
when they were sent or saved, and read back `amended_since_review` when the
bill has moved since. Organization notes (api/org_workspace.py) carry an
optional scope, and a report for one watch list or client (api/org_reports.py)
reads only that scope's notes, or the general ones, never another scope's.

Every test runs against the real routes and the test database.
"""

from __future__ import annotations

import random
import uuid
from datetime import date

import asyncpg
import pytest

from legtrack_platform import org_roles
from legtrack_platform.api import follows, org_review, org_workspace, reviews
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.main import app
from tests.conftest import TEST_DB_DSN

ADMIN = "user_baseAdminAAAA"
MEMBER = "user_baseMemberBBB"


@pytest.fixture
def as_caller(endpoint_client, monkeypatch):
    """Sign requests in as a Clerk user, optionally in an organization. Clerk
    itself is never called."""
    who: dict = {}

    async def _claims() -> dict:
        return dict(who)

    async def _none(*_a):
        return None

    async def _roster(_org):
        return [
            {"userId": ADMIN, "name": "Sample Admin", "role": "org:admin"},
            {"userId": MEMBER, "name": "Sample Member", "role": "org:member"},
        ]

    monkeypatch.setattr(reviews, "_clerk_name", _none)
    monkeypatch.setattr(reviews, "_deliver", _none)
    monkeypatch.setattr(follows, "clerk_org_member_ids", _none)
    monkeypatch.setattr(org_roles, "clerk_member_role", _none)
    monkeypatch.setattr(org_roles, "clerk_org_name", _none)
    monkeypatch.setattr(org_workspace, "clerk_org_name", _none)
    monkeypatch.setattr(org_review, "clerk_members", _roster)
    reviews.reset_rate_limits()
    app.dependency_overrides[get_clerk_claims] = _claims

    def set_caller(sub: str, org: str | None = None, role: str = "org:member"):
        who.clear()
        who["sub"] = sub
        if org:
            who.update(org_id=org, org_role=role)
        return endpoint_client

    yield set_caller
    app.dependency_overrides.pop(get_clerk_claims, None)
    reviews.reset_rate_limits()


def _org() -> str:
    return f"org_{uuid.uuid4().hex[:12]}"


async def _sql(query: str, *args):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(query, *args)
    finally:
        await conn.close()


async def _seed_bill(amendments: int = 1) -> dict:
    """An AR 2027R bill with one version and some amendments."""
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await conn.fetchval("SELECT id FROM sessions WHERE code='2027R' AND jurisdiction='AR'")
        if sid is None:
            sid = uuid.uuid4()
            await conn.execute(
                "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
                "VALUES ($1, '2027R', 2027, 'regular', '2027R', 'AR')",
                sid,
            )
        while True:
            n = random.randint(10_000, 99_999)
            taken = await conn.fetchval(
                "SELECT 1 FROM bills WHERE session_id = $1 AND bill_id = $2", sid, f"SB{n}"
            )
            if not taken:
                break
        bill = uuid.uuid4()
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "VALUES ($1, $2, $3, 'S', 'SB', $4, 'An act for baseline tests')",
            bill, sid, f"SB{n}", n,
        )
        v1, doc = uuid.uuid4(), random.randint(10**12, 10**13)
        await conn.execute(
            "INSERT INTO bill_versions (id, bill_id, doc_id, version_label, filed_date) "
            "VALUES ($1, $2, $3, 'Introduced', $4)",
            v1, bill, doc, date(2027, 1, 14),
        )
        for i in range(amendments):
            await conn.execute(
                "INSERT INTO amendments (id, bill_id, amendment_number, chamber, filed_date) "
                "VALUES ($1, $2, $3, 'S', $4)",
                uuid.uuid4(), bill, str(i + 1), date(2027, 1, 20),
            )
    finally:
        await conn.close()
    return {"bill": bill, "measure": f"SB{n}", "number": n, "v1": v1, "doc": doc,
            "key": f"2027R:SB{n}", "amendments": amendments}


async def _amend(seed: dict) -> None:
    seed["amendments"] += 1
    await _sql(
        "INSERT INTO amendments (id, bill_id, amendment_number, chamber, filed_date) "
        "VALUES ($1, $2, $3, 'H', $4)",
        uuid.uuid4(), seed["bill"], str(seed["amendments"]), date(2027, 2, 2),
    )


async def _new_version(seed: dict) -> uuid.UUID:
    v2 = uuid.uuid4()
    await _sql(
        "INSERT INTO bill_versions (id, bill_id, doc_id, version_label, filed_date) "
        "VALUES ($1, $2, $3, 'Engrossed', $4)",
        v2, seed["bill"], random.randint(10**12, 10**13), date(2027, 2, 9),
    )
    return v2


def _send(c, seed: dict, **extra):
    return c.post(
        "/api/reviews",
        json={"bill_id": seed["measure"], "session_code": "2027R", "jurisdiction": "AR",
              "recipients": [{"email": "expert@example.com"}], **extra},
    )


def _sent(c, review_id: str) -> dict:
    found = [r for r in c.get("/api/me/reviews").json()["reviews"] if r["id"] == review_id]
    assert len(found) == 1
    return found[0]


# ---------------------------------------------------------------------------
# External reviews (api/reviews.py)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_review_auto_snapshots_and_a_new_amendment_flags_it(as_caller):
    seed = await _seed_bill(amendments=2)
    c = as_caller(f"user_base_{uuid.uuid4().hex[:8]}")
    r = _send(c, seed)
    assert r.status_code == 201, r.text
    body = r.json()
    # Left out by the sender, the baseline is the bill as it stands.
    assert body["reviewed_version_id"] == str(seed["v1"])
    assert body["reviewed_amendment_count"] == 2
    assert body["current_version_id"] == str(seed["v1"])
    assert body["current_amendment_count"] == 2
    assert body["amended_since_review"] is False and body["needs_re_review"] is False
    assert body["bill"]["version_id"] == str(seed["v1"]) and body["bill"]["amendment_count"] == 2
    assert body["reviewed_at"]
    stored = await _sql(
        "SELECT reviewed_version_id, reviewed_amendment_count FROM review_requests WHERE id = $1",
        uuid.UUID(body["id"]),
    )
    assert stored[0]["reviewed_version_id"] == seed["v1"] and stored[0]["reviewed_amendment_count"] == 2

    await _amend(seed)
    after = _sent(c, body["id"])
    assert after["amended_since_review"] is True and after["needs_re_review"] is True
    assert after["reviewed_amendment_count"] == 2 and after["current_amendment_count"] == 3
    # The workspace's list of sends says the same.
    assert after["bill"]["amendment_count"] == 3


@pytest.mark.asyncio
async def test_a_newer_version_flags_a_review(as_caller):
    seed = await _seed_bill(amendments=0)
    c = as_caller(f"user_base_{uuid.uuid4().hex[:8]}")
    body = _send(c, seed).json()
    assert body["amended_since_review"] is False
    v2 = await _new_version(seed)
    after = _sent(c, body["id"])
    assert after["amended_since_review"] is True
    assert after["reviewed_version_id"] == str(seed["v1"]) and after["current_version_id"] == str(v2)
    assert after["reviewed_amendment_count"] == after["current_amendment_count"] == 0


@pytest.mark.asyncio
async def test_review_keeps_the_baseline_the_sender_names(as_caller):
    seed = await _seed_bill(amendments=1)
    v2 = await _new_version(seed)
    c = as_caller(f"user_base_{uuid.uuid4().hex[:8]}")
    # The app read the bill at v1 with one amendment: already behind.
    body = _send(c, seed, reviewed_version_id=str(seed["v1"]), reviewed_amendment_count=1).json()
    assert body["reviewed_version_id"] == str(seed["v1"]) and body["current_version_id"] == str(v2)
    assert body["amended_since_review"] is True
    # A doc_id names the same version.
    by_doc = _send(c, seed, reviewed_version_id=seed["doc"], reviewed_amendment_count=1).json()
    assert by_doc["reviewed_version_id"] == str(seed["v1"])
    # The current version and count: nothing to flag.
    now = _send(c, seed, reviewed_version_id=str(v2), reviewed_amendment_count=1).json()
    assert now["amended_since_review"] is False
    # An older count with the current version still flags.
    fewer = _send(c, seed, reviewed_version_id=str(v2), reviewed_amendment_count=0).json()
    assert fewer["amended_since_review"] is True and fewer["reviewed_amendment_count"] == 0
    # A version that is not this bill's is not trusted: the newest is taken.
    stray = _send(c, seed, reviewed_version_id=str(uuid.uuid4())).json()
    assert stray["reviewed_version_id"] == str(v2) and stray["amended_since_review"] is False
    assert _send(c, seed, reviewed_amendment_count=-1).status_code == 422


@pytest.mark.asyncio
async def test_a_review_with_no_baseline_is_never_flagged(as_caller):
    seed = await _seed_bill(amendments=0)
    c = as_caller(f"user_base_{uuid.uuid4().hex[:8]}")
    body = _send(c, seed).json()
    # As a send from before baselines were kept.
    await _sql(
        "UPDATE review_requests SET reviewed_version_id = NULL, reviewed_amendment_count = NULL "
        "WHERE id = $1",
        uuid.UUID(body["id"]),
    )
    await _amend(seed)
    await _new_version(seed)
    after = _sent(c, body["id"])
    assert after["reviewed_version_id"] is None and after["reviewed_amendment_count"] is None
    assert after["amended_since_review"] is False
    assert after["current_amendment_count"] == 1


# ---------------------------------------------------------------------------
# The org desk (api/org_review.py)
# ---------------------------------------------------------------------------


def _desk_review(c, seed: dict, member: str) -> dict:
    return c.get("/api/org/review").json()["bills"][seed["key"]]["reviews"][member]


@pytest.mark.asyncio
async def test_desk_review_snapshots_and_flags_after_an_amendment(as_caller):
    seed = await _seed_bill(amendments=1)
    org = _org()
    c = as_caller(MEMBER, org)
    url = f"/api/org/review/bills/2027R/{seed['measure']}/review"
    r = c.put(url, json={"status": "reviewed", "recommendation": "support", "note": "Read it."})
    assert r.status_code == 200, r.text
    mine = r.json()["bill"]["reviews"][MEMBER]
    assert mine["reviewed_version_id"] == str(seed["v1"]) and mine["reviewed_amendment_count"] == 1
    assert mine["amended_since_review"] is False

    await _amend(seed)
    mine = _desk_review(c, seed, MEMBER)
    assert mine["amended_since_review"] is True and mine["needs_re_review"] is True
    assert mine["current_amendment_count"] == 2

    # Marking actions seen is not a second read: the flag stays.
    r = c.put(url, json={"seenActionAt": "2027-02-03"})
    assert r.json()["bill"]["reviews"][MEMBER]["amended_since_review"] is True
    assert r.json()["bill"]["reviews"][MEMBER]["reviewed_amendment_count"] == 1

    # Saving the review again takes the bill as it now stands.
    r = c.put(url, json={"note": "Read the amendment too."})
    mine = r.json()["bill"]["reviews"][MEMBER]
    assert mine["amended_since_review"] is False and mine["reviewed_amendment_count"] == 2

    v2 = await _new_version(seed)
    mine = _desk_review(c, seed, MEMBER)
    assert mine["amended_since_review"] is True and mine["current_version_id"] == str(v2)
    # Another member reads the same flag on this member's review.
    other = as_caller(ADMIN, org, "org:admin")
    assert _desk_review(other, seed, MEMBER)["amended_since_review"] is True


@pytest.mark.asyncio
async def test_desk_review_takes_an_explicit_baseline(as_caller):
    seed = await _seed_bill(amendments=2)
    c = as_caller(MEMBER, _org())
    url = f"/api/org/review/bills/2027R/{seed['measure']}/review"
    r = c.put(url, json={"status": "screened", "reviewed_version_id": seed["doc"], "reviewed_amendment_count": 1})
    mine = r.json()["bill"]["reviews"][MEMBER]
    assert mine["reviewed_version_id"] == str(seed["v1"]) and mine["reviewed_amendment_count"] == 1
    assert mine["amended_since_review"] is True
    for bad in ({"reviewed_amendment_count": -1}, {"reviewed_amendment_count": "two"},
                {"reviewed_version_id": {"id": 1}}):
        assert c.put(url, json=bad).status_code == 400


def test_desk_review_of_a_bill_not_in_the_record(as_caller):
    c = as_caller(MEMBER, _org())
    r = c.put("/api/org/review/bills/2027R/HB99998/review", json={"status": "screened"})
    assert r.status_code == 200, r.text
    mine = r.json()["bill"]["reviews"][MEMBER]
    assert mine["reviewed_version_id"] is None and mine["current_version_id"] is None
    assert mine["amended_since_review"] is False


# ---------------------------------------------------------------------------
# Scoped organization notes (api/org_workspace.py, api/org_reports.py)
# ---------------------------------------------------------------------------

BILL_A = "bill:2027R:HB10"
BILL_B = "bill:2027R:HB11"


def _note(c, note_id: str, bill_ref: str, text: str, scope=..., visibility="organization"):
    body = {"bill_ref": bill_ref, "body": text, "visibility": visibility}
    if scope is not ...:
        body["scope"] = scope
    return c.put(f"/api/org/notes/{note_id}", json=body)


def _bodies(notes: list[dict]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for n in notes:
        out.setdefault(n["bill_ref"], []).append(n["body"])
    return out


def _write_scoped(c, run: str) -> None:
    assert _note(c, f"g-a-{run}", BILL_A, "General on A").status_code == 200
    assert _note(c, f"l1-a-{run}", BILL_A, "List one on A", "list-1").status_code == 200
    assert _note(c, f"l2-a-{run}", BILL_A, "List two on A", "list-2").status_code == 200
    assert _note(c, f"c1-a-{run}", BILL_A, "Client one on A", "client:c1").status_code == 200
    assert _note(c, f"g-b-{run}", BILL_B, "General on B", None).status_code == 200
    # A personal note is never in a report, scoped or not.
    assert _note(c, f"p-a-{run}", BILL_A, "My own on A", "list-1", "personal").status_code == 200


def test_notes_carry_their_scope_in_the_workspace(as_caller):
    run = uuid.uuid4().hex[:8]
    org = _org()
    c = as_caller(f"user_note_{run}", org)
    _write_scoped(c, run)
    notes = {n["id"]: n for n in c.get("/api/org/workspace").json()["notes"]}
    assert notes[f"g-a-{run}"]["scope"] is None
    assert notes[f"g-b-{run}"]["scope"] is None
    assert notes[f"l1-a-{run}"]["scope"] == "list-1"
    assert notes[f"l2-a-{run}"]["scope"] == "list-2"
    assert notes[f"c1-a-{run}"]["scope"] == "client:c1"

    # An edit that leaves scope out keeps it; "all" is the general note.
    r = _note(c, f"l1-a-{run}", BILL_A, "List one on A, edited")
    assert r.status_code == 200 and r.json()["scope"] == "list-1"
    r = _note(c, f"l2-a-{run}", BILL_A, "Now general", "all")
    assert r.json()["scope"] is None
    r = _note(c, f"l2-a-{run}", BILL_A, "List two on A", "list-2")
    assert r.json()["scope"] == "list-2"
    assert _note(c, f"bad-{run}", BILL_A, "x", "list one!").status_code == 400
    # A note written without a scope, as every caller did before, is general.
    r = c.put(f"/api/org/notes/old-{run}", json={"bill_ref": BILL_B, "body": "Old style"})
    assert r.status_code == 200 and r.json()["scope"] is None


def test_report_notes_never_cross_scopes(as_caller):
    run = uuid.uuid4().hex[:8]
    org = _org()
    c = as_caller(f"user_note_{run}", org)
    _write_scoped(c, run)

    def notes(scope=None, bills=None):
        params: dict = {}
        if scope is not None:
            params["scope"] = scope
        if bills:
            params["bill"] = bills
        r = c.get("/api/org/report-notes", params=params)
        assert r.status_code == 200, r.text
        return r.json()["notes"]

    # Each list reads its own note on A in place of the general one, and the
    # general note on B, which has no note for that list.
    assert _bodies(notes("list-1")) == {BILL_A: ["List one on A"], BILL_B: ["General on B"]}
    assert _bodies(notes("list-2")) == {BILL_A: ["List two on A"], BILL_B: ["General on B"]}
    assert _bodies(notes("client:c1")) == {BILL_A: ["Client one on A"], BILL_B: ["General on B"]}
    # A scope with no notes of its own, and the general report, read general notes only.
    general = {BILL_A: ["General on A"], BILL_B: ["General on B"]}
    assert _bodies(notes("list-3")) == general
    assert _bodies(notes("all")) == general
    assert _bodies(notes()) == general
    assert _bodies(notes("list-1", [BILL_B])) == {BILL_B: ["General on B"]}
    every = [n["body"] for n in notes("list-1") + notes("list-2") + notes()]
    assert "My own on A" not in every
    assert c.get("/api/org/report-notes", params={"scope": "bad scope!"}).status_code == 400

    # A saved report reads its own scope's notes.
    rid = c.post(
        "/api/org/reports",
        json={"scope": "list-2", "scope_label": "Sample list", "kind": "weekly",
              "title": "Weekly report", "sections": [{"heading": "Bills", "text": "Two bills."}]},
    ).json()["report"]["id"]
    got = c.get(f"/api/org/reports/{rid}").json()
    assert _bodies(got["bill_notes"]) == {BILL_A: ["List two on A"], BILL_B: ["General on B"]}
    assert all(n["scope"] in (None, "list-2") for n in got["bill_notes"])

    # Another organization reads none of them.
    other = as_caller(f"user_note_{run}x", _org())
    assert other.get("/api/org/report-notes", params={"scope": "list-1"}).json()["notes"] == []
    # And the report notes need an organization.
    alone = as_caller(f"user_note_{run}y")
    assert alone.get("/api/org/report-notes").status_code == 403


def test_import_carries_a_note_scope(as_caller):
    run = uuid.uuid4().hex[:8]
    c = as_caller(f"user_note_{run}", _org())
    r = c.post(
        "/api/org/workspace/import",
        json={"notes": [
            {"id": f"imp-1-{run}", "bill_ref": BILL_A, "body": "Imported scoped",
             "visibility": "organization", "scope": "list-1"},
            {"id": f"imp-2-{run}", "bill_ref": BILL_A, "body": "Imported general",
             "visibility": "organization"},
        ]},
    )
    assert r.status_code == 200, r.text
    notes = {n["id"]: n for n in c.get("/api/org/workspace").json()["notes"]}
    assert notes[f"imp-1-{run}"]["scope"] == "list-1"
    assert notes[f"imp-2-{run}"]["scope"] is None
