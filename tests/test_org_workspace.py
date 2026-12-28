
"""The organization workspace (api/org_workspace.py): roles, every saved item
round trip, tenant isolation, the one-time move, purge and export."""

import asyncio
import json
import uuid

import asyncpg
import pytest

from legtrack_platform import account_purge, org_roles
from legtrack_platform.api import follows
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.main import app
from legtrack_platform.org_export import export_workspace, to_csv
from legtrack_platform.org_roles import map_clerk_role, token_role
from tests.conftest import TEST_DB_DSN


def _run() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture
def as_member(endpoint_client, monkeypatch):
    """Sign requests in as a Clerk user, optionally in an org with a Clerk role."""
    who: dict = {}

    async def _claims() -> dict:
        return dict(who)

    async def _no_members(_org):
        return None

    async def _no_name(_org):
        return None

    async def _no_role(_org, _user):
        return None

    monkeypatch.setattr(follows, "clerk_org_member_ids", _no_members)
    monkeypatch.setattr(org_roles, "clerk_member_role", _no_role)
    monkeypatch.setattr(org_roles, "clerk_org_name", _no_name)
    from legtrack_platform.api import org_workspace

    monkeypatch.setattr(org_workspace, "clerk_org_name", _no_name)
    app.dependency_overrides[get_clerk_claims] = _claims

    def set_caller(
        sub: str, org: str | None = None, role: str | None = "org:member", v2: bool = False
    ):
        who.clear()
        who["sub"] = sub
        if org:
            if v2:
                who["o"] = (
                    {"id": org, "rol": (role or "").removeprefix("org:")} if role else {"id": org}
                )
            else:
                who["org_id"] = org
                if role:
                    who["org_role"] = role
        return endpoint_client

    yield set_caller
    app.dependency_overrides.pop(get_clerk_claims, None)


async def _count(sql: str, *args) -> int:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetchval(sql, *args)
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------


def test_clerk_roles_map_onto_four_roles():
    assert map_clerk_role("org:admin") == "admin"
    assert map_clerk_role("org:member") == "editor"
    assert map_clerk_role("org:owner") == "owner"
    assert map_clerk_role("org:viewer") == "viewer"
    assert map_clerk_role("admin") == "admin"
    assert map_clerk_role("org:something_new") == "viewer"
    assert map_clerk_role(None) is None
    assert token_role({"org_role": "org:admin"}) == "admin"
    assert token_role({"o": {"id": "org_x", "rol": "member"}}) == "editor"
    assert token_role({"sub": "u"}) is None


def test_me_reports_org_and_role(as_member):
    run = _run()
    c = as_member(f"user_{run}", f"org_{run}", "org:admin")
    me = c.get("/api/me").json()
    assert me["org"]["id"] == f"org_{run}"
    assert me["role"] == "admin" and me["can_admin"] and me["can_write"]
    assert me["workspace"] == f"org:org_{run}"
    c = as_member(f"user_{run}b", f"org_{run}", "viewer", v2=True)
    me = c.get("/api/me").json()
    assert me["role"] == "viewer" and not me["can_write"]
    c = as_member(f"user_{run}c")
    me = c.get("/api/me").json()
    assert me["org"] is None and me["workspace"] == f"user:user_{run}c" and me["role"] == "owner"


def test_no_role_on_token_and_no_clerk_answer_reads_as_viewer(as_member):
    run = _run()
    c = as_member(f"user_{run}", f"org_{run}", None)
    assert c.get("/api/me").json()["role"] == "viewer"
    r = c.put("/api/org/bills/bill:2025R:HB1", json={"position": "support"})
    assert r.status_code == 403


# ---------------------------------------------------------------------------
# Round trip of every item
# ---------------------------------------------------------------------------


def _write_everything(c, run: str) -> None:
    assert (
        c.put(
            "/api/org/bills/bill:2025R:HB10",
            json={
                "position": "support",
                "status": "reviewing",
                "review": {"sections": ["a"], "kind": "comment"},
            },
        ).status_code
        == 200
    )
    assert (
        c.put(
            f"/api/org/notes/n-org-{run}",
            json={
                "bill_ref": "bill:2025R:HB10",
                "body": "Shared note",
                "visibility": "organization",
                "author_name": "A",
            },
        ).status_code
        == 200
    )
    assert (
        c.put(
            f"/api/org/notes/n-me-{run}",
            json={
                "bill_ref": "bill:2025R:HB10",
                "body": "Only mine",
                "visibility": "personal",
            },
        ).status_code
        == 200
    )
    assert (
        c.put(
            "/api/org/saved-reports/rpt-1",
            json={"doc": {"id": "rpt-1", "kind": "final", "notes": {"x": "y"}}},
        ).status_code
        == 200
    )
    assert (
        c.put(
            "/api/org/feedback-requests/fr-1",
            json={"doc": {"id": "fr-1", "key": "2025R:HB10", "closed": False}},
        ).status_code
        == 200
    )
    assert (
        c.put(
            "/api/org/experts/ex-1",
            json={
                "doc": {"id": "ex-1", "name": "Pat Doe", "email": "pat@example.org", "role": "Dean"}
            },
        ).status_code
        == 200
    )
    assert (
        c.put(
            "/api/org/feedback-positions/2025R:HB10",
            json={"doc": {"position": "Amend", "note": "n"}},
        ).status_code
        == 200
    )
    assert (
        c.put(
            "/api/org/alert-routing/my-list1",
            json={
                "default_level": "now",
                "added": [{"id": "p-1", "name": "Sam", "email": "sam@example.org"}],
            },
        ).status_code
        == 200
    )
    assert (
        c.put("/api/org/alert-routing/my-list1/levels/p-1", json={"level": "off"}).status_code
        == 200
    )


def test_every_item_round_trips(as_member):
    run = _run()
    c = as_member(f"user_{run}", f"org_{run}", "org:admin")
    _write_everything(c, run)
    assert (
        c.put(
            "/api/org/branding", json={"doc": {"name": "Office of Example", "accent": "#335577"}}
        ).status_code
        == 200
    )
    ws = c.get("/api/org/workspace").json()
    assert ws["workspace"] == f"org:org_{run}"
    assert ws["bills"][0]["position"] == "support" and ws["bills"][0]["status"] == "reviewing"
    assert ws["bills"][0]["review"]["sections"] == ["a"]
    assert {n["body"] for n in ws["notes"]} == {"Shared note", "Only mine"}
    assert ws["reports"][0]["doc"]["notes"] == {"x": "y"}
    assert ws["feedback_requests"][0]["id"] == "fr-1"
    assert ws["experts"][0]["doc"]["name"] == "Pat Doe"
    assert ws["feedback_positions"][0]["id"] == "2025R:HB10"
    assert ws["branding"]["doc"]["name"] == "Office of Example"
    r = ws["alert_routing"][0]
    assert (
        r["default_level"] == "now"
        and r["added"][0]["name"] == "Sam"
        and r["levels"] == {"p-1": "off"}
    )
    assert ws["me"]["org"]["id"] == f"org_{run}"
    # single collection reads match
    assert c.get("/api/org/saved-reports").json()["items"][0]["id"] == "rpt-1"
    # deletes
    assert c.delete("/api/org/saved-reports/rpt-1").status_code == 204
    assert c.delete("/api/org/bills/bill:2025R:HB10").status_code == 204
    assert c.delete("/api/org/branding").status_code == 204
    assert c.delete("/api/org/alert-routing/my-list1").status_code == 204
    ws = c.get("/api/org/workspace").json()
    assert (
        ws["reports"] == []
        and ws["bills"] == []
        and ws["branding"] is None
        and ws["alert_routing"] == []
    )


def test_partial_bill_write_keeps_other_fields(as_member):
    run = _run()
    c = as_member(f"user_{run}", f"org_{run}")
    c.put("/api/org/bills/bill:2025R:HB11", json={"position": "oppose"})
    out = c.put("/api/org/bills/bill:2025R:HB11", json={"status": "tracking"}).json()
    assert out["position"] == "oppose" and out["status"] == "tracking" and out["revision"] == 2
    out = c.put("/api/org/bills/bill:2025R:HB11", json={"position": None}).json()
    assert out["position"] is None and out["status"] == "tracking"


def test_priority_sets_reads_back_and_clears(as_member):
    run = _run()
    c = as_member(f"user_{run}", f"org_{run}")
    out = c.put("/api/org/bills/bill:2025R:HB30", json={"priority": "top"}).json()
    assert out["priority"] == "top" and out["position"] is None
    c.put("/api/org/bills/bill:2025R:HB31", json={"position": "support"})
    # a write that leaves priority out keeps it, and one that sets it keeps the rest
    out = c.put("/api/org/bills/bill:2025R:HB30", json={"position": "oppose"}).json()
    assert out["priority"] == "top" and out["position"] == "oppose"
    out = c.put("/api/org/bills/bill:2025R:HB31", json={"priority": "watch"}).json()
    assert out["priority"] == "watch" and out["position"] == "support"
    bills = {b["bill_ref"]: b for b in c.get("/api/org/workspace").json()["bills"]}
    assert bills["bill:2025R:HB30"]["priority"] == "top"
    assert bills["bill:2025R:HB31"]["priority"] == "watch"
    # an empty string clears it, and so does null
    out = c.put("/api/org/bills/bill:2025R:HB30", json={"priority": ""}).json()
    assert out["priority"] is None and out["position"] == "oppose"
    c.put("/api/org/bills/bill:2025R:HB31", json={"priority": "high"})
    out = c.put("/api/org/bills/bill:2025R:HB31", json={"priority": None}).json()
    assert out["priority"] is None and out["position"] == "support"
    bills = {b["bill_ref"]: b for b in c.get("/api/org/workspace").json()["bills"]}
    assert bills["bill:2025R:HB30"]["priority"] is None
    assert bills["bill:2025R:HB31"]["priority"] is None


@pytest.mark.asyncio
async def test_priority_refuses_other_words_and_is_audited(as_member):
    run = _run()
    org = f"org_{run}"
    c = as_member(f"user_{run}", org)
    for bad in ("low", "Top", "urgent", 1):
        r = c.put("/api/org/bills/bill:2025R:HB32", json={"priority": bad})
        assert r.status_code == 422, (bad, r.status_code)
    assert c.get("/api/org/workspace").json()["bills"] == []
    assert c.put("/api/org/bills/bill:2025R:HB32", json={"priority": "high"}).status_code == 200
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        detail = await conn.fetchval(
            "SELECT detail FROM org_audit_events WHERE tenant_key = $1 AND action = 'bill.set'",
            f"org:{org}",
        )
        # the database refuses a value the API would never write
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "UPDATE org_bill_records SET priority = 'low' WHERE tenant_key = $1",
                f"org:{org}",
            )
    finally:
        await conn.close()
    detail = json.loads(detail) if isinstance(detail, str) else detail
    assert detail["fields"] == ["priority"]


def test_priority_needs_an_editor_and_stays_in_its_org(as_member):
    run = _run()
    org = f"org_{run}"
    ed = as_member(f"user_{run}e", org, "org:member")
    ed.put("/api/org/bills/bill:2025R:HB33", json={"priority": "top"})
    ed.put("/api/org/bills/bill:2025R:HB34", json={"priority": "high"})
    v_uid = f"user_{run}v"
    v = as_member(v_uid, org, "org:viewer")
    # team leader gets can_priority=True, cannot write position/status, and respects watch-list scope
    me_res = v.get("/api/me").json()
    assert me_res["can_priority"] is True
    for bad_body in (
        {"position": "support"},
        {"status": "tracking"},
        {"priority": "watch", "position": "support"},
    ):
        assert v.put("/api/org/bills/bill:2025R:HB33", json=bad_body).status_code == 403
    assert v.delete("/api/org/bills/bill:2025R:HB33").status_code == 403
    # Scope the team leader to list-a (which only has HB34) and verify out_of_scope vs allowed
    async def _scope_leader():
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            await conn.execute(
                "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) "
                "VALUES ($1, 'list-a', 'List A', $2::jsonb)",
                f"org:{org}",
                json.dumps({"list": {"bills": ["bill:2025R:HB34"]}}),
            )
            await conn.execute(
                "INSERT INTO org_member_list_scope (org_id, user_id, scoped) VALUES ($1, $2, true)",
                org, v_uid,
            )
            await conn.execute(
                "INSERT INTO watch_list_viewer_grants (org_id, user_id, list_id) VALUES ($1, $2, 'list-a')",
                org, v_uid,
            )
        finally:
            await conn.close()
    asyncio.run(_scope_leader())
    # HB33 is outside list-a -> 403 out_of_scope
    for body in ({"priority": "watch"}, {"priority": ""}, {"priority": None}):
        r = v.put("/api/org/bills/bill:2025R:HB33", json=body)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "out_of_scope"
    # HB34 is on list-a -> team leader can set and clear priority without touching other fields
    assert v.put("/api/org/bills/bill:2025R:HB34", json={"priority": "watch"}).json()["priority"] == "watch"
    assert v.put("/api/org/bills/bill:2025R:HB34", json={"priority": ""}).json()["priority"] is None
    # the scoped team leader reads only the bill on their list
    assert [b["bill_ref"] for b in v.get("/api/org/workspace").json()["bills"]] == ["bill:2025R:HB34"]
    # Restore HB33 check: untouched
    ed = as_member(f"user_{run}e", org, "org:member")
    by_ref = {b["bill_ref"]: b for b in ed.get("/api/org/workspace").json()["bills"]}
    assert by_ref["bill:2025R:HB33"]["priority"] == "top"
    assert by_ref["bill:2025R:HB34"]["priority"] is None
    # another organization never sees it, and its own write stays its own
    o = as_member(f"user_{run}o", f"org_O{run}", "org:admin")
    assert o.get("/api/org/workspace").json()["bills"] == []
    o.put("/api/org/bills/bill:2025R:HB33", json={"priority": "watch"})
    ed = as_member(f"user_{run}e", org, "org:member")
    by_ref = {b["bill_ref"]: b for b in ed.get("/api/org/workspace").json()["bills"]}
    assert by_ref["bill:2025R:HB33"]["priority"] == "top"
    assert by_ref["bill:2025R:HB34"]["priority"] is None
    # a personal workspace keeps its own
    me = as_member(f"user_{run}p")
    me.put("/api/org/bills/bill:2025R:HB33", json={"priority": "high"})
    assert me.get("/api/org/workspace").json()["bills"][0]["priority"] == "high"


def test_import_carries_priority_and_never_overwrites_it(as_member):
    run = _run()
    a = as_member(f"user_{run}a", f"org_{run}")
    a.put("/api/org/bills/bill:2025R:HB34", json={"priority": "top"})
    out = a.post(
        "/api/org/workspace/import",
        json={
            "bills": {
                "bill:2025R:HB34": {"priority": "watch"},
                "bill:2025R:HB35": {"position": "support", "priority": "high"},
            }
        },
    ).json()
    assert out["added"]["bills"] == 1 and out["kept"]["bills"] == 1
    bills = {b["bill_ref"]: b for b in a.get("/api/org/workspace").json()["bills"]}
    assert bills["bill:2025R:HB34"]["priority"] == "top"
    assert bills["bill:2025R:HB35"]["priority"] == "high"
    r = a.post("/api/org/workspace/import", json={"bills": {"bill:2025R:HB36": {"priority": "low"}}})
    assert r.status_code == 422


def test_stale_revision_is_refused_with_the_current_row(as_member):
    run = _run()
    a = as_member(f"user_{run}a", f"org_{run}")
    first = a.put("/api/org/bills/bill:2025R:HB12", json={"position": "support"}).json()
    a.put(
        "/api/org/bills/bill:2025R:HB12", json={"position": "oppose", "revision": first["revision"]}
    )
    r = a.put(
        "/api/org/bills/bill:2025R:HB12",
        json={"position": "neutral", "revision": first["revision"]},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["current"]["position"] == "oppose"
    r = a.put("/api/org/saved-reports/r9", json={"doc": {"a": 1}})
    r2 = a.put("/api/org/saved-reports/r9", json={"doc": {"a": 2}, "revision": r.json()["revision"] + 5})
    assert r2.status_code == 409


def test_too_large_is_refused(as_member):
    run = _run()
    c = as_member(f"user_{run}", f"org_{run}")
    r = c.put("/api/org/experts/big", json={"doc": {"name": "x" * 20_000}})
    assert r.status_code == 413


# ---------------------------------------------------------------------------
# Roles on writes
# ---------------------------------------------------------------------------


def test_viewer_reads_but_never_writes(as_member):
    run = _run()
    org = f"org_{run}"
    ed = as_member(f"user_{run}e", org, "org:member")
    _write_everything(ed, run)
    v = as_member(f"user_{run}v", org, "org:viewer")
    ws = v.get("/api/org/workspace").json()
    assert ws["bills"] and ws["reports"] and ws["experts"]
    for method, path, body in [
        ("put", "/api/org/bills/bill:2025R:HB10", {"position": "oppose"}),
        ("delete", "/api/org/bills/bill:2025R:HB10", None),
        ("put", "/api/org/saved-reports/rpt-2", {"doc": {}}),
        ("delete", "/api/org/saved-reports/rpt-1", None),
        ("put", "/api/org/experts/ex-2", {"doc": {}}),
        ("put", "/api/org/feedback-requests/fr-2", {"doc": {}}),
        ("put", "/api/org/feedback-positions/k", {"doc": {}}),
        ("put", "/api/org/alert-routing/my-list1", {"default_level": "app"}),
        ("put", "/api/org/alert-routing/my-list1/levels/p-1", {"level": "now"}),
        ("put", "/api/org/branding", {"doc": {}}),
        ("post", "/api/org/workspace/import", {"bills": {}}),
        ("put", "/api/follows/groups/my-x?scope=org", {"items": []}),
        ("delete", "/api/follows/groups/my-x?scope=org", None),
        ("put", "/api/follows/groups/my-x/alerts?scope=org", {"mode": "off"}),
    ]:
        r = getattr(v, method)(path, json=body) if body is not None else getattr(v, method)(path)
        assert r.status_code == 403, (method, path, r.status_code)
    # A viewer is a team leader (team_roles.py): notes and mark-up, yes.
    r = v.put("/api/org/notes/n-v", json={"bill_ref": "bill:2025R:HB10", "body": "x"})
    assert r.status_code == 200, r.text
    # but a viewer sets their own alert level
    r = v.put(f"/api/org/alert-routing/my-list1/levels/u:user_{run}v", json={"level": "digest"})
    assert r.status_code == 200
    ws = v.get("/api/org/workspace").json()
    assert ws["alert_routing"][0]["levels"][f"u:user_{run}v"] == "digest"


def test_branding_is_admin_only(as_member):
    run = _run()
    org = f"org_{run}"
    ed = as_member(f"user_{run}e", org, "org:member")
    assert ed.put("/api/org/branding", json={"doc": {"name": "x"}}).status_code == 403
    ad = as_member(f"user_{run}a", org, "org:admin")
    assert ad.put("/api/org/branding", json={"doc": {"name": "x"}}).status_code == 200
    assert ed.get("/api/org/workspace").json()["branding"]["doc"]["name"] == "x"


def test_editor_deletes_only_lists_they_made(as_member):
    run = _run()
    org = f"org_{run}"
    a = as_member(f"user_{run}a", org, "org:member")
    assert (
        a.put(
            "/api/follows/groups/my-a?scope=org", json={"label": "A", "items": [], "goals": []}
        ).status_code
        == 200
    )
    b = as_member(f"user_{run}b", org, "org:member")
    r = b.delete("/api/follows/groups/my-a?scope=org")
    assert r.status_code == 403
    ad = as_member(f"user_{run}c", org, "org:admin")
    assert ad.delete("/api/follows/groups/my-a?scope=org").status_code == 200
    a = as_member(f"user_{run}a", org, "org:member")
    a.put("/api/follows/groups/my-b?scope=org", json={"label": "B", "items": [], "goals": []})
    assert a.delete("/api/follows/groups/my-b?scope=org").status_code == 200


# ---------------------------------------------------------------------------
# Notes: personal versus organization
# ---------------------------------------------------------------------------


def test_personal_notes_stay_with_their_author(as_member):
    run = _run()
    org = f"org_{run}"
    a = as_member(f"user_{run}a", org)
    _write_everything(a, run)
    b = as_member(f"user_{run}b", org)
    notes = b.get("/api/org/workspace").json()["notes"]
    assert [n["body"] for n in notes] == ["Shared note"]
    # b cannot see, change or delete a's personal note: it does not exist for b
    r = b.put(f"/api/org/notes/n-me-{run}", json={"bill_ref": "bill:2025R:HB10", "body": "hijack"})
    assert r.status_code == 404
    assert b.delete(f"/api/org/notes/n-me-{run}").status_code == 404
    # b reads a's organization note but cannot change it
    r = b.put(
        f"/api/org/notes/n-org-{run}",
        json={"bill_ref": "bill:2025R:HB10", "body": "edit", "visibility": "organization"},
    )
    assert r.status_code == 403
    assert b.delete(f"/api/org/notes/n-org-{run}").status_code == 403
    # an admin may delete an organization note, never read a personal one
    ad = as_member(f"user_{run}c", org, "org:admin")
    assert [n["body"] for n in ad.get("/api/org/workspace").json()["notes"]] == ["Shared note"]
    assert ad.delete(f"/api/org/notes/n-org-{run}").status_code == 204
    # the author shares a personal note with the organization
    a = as_member(f"user_{run}a", org)
    a.put(
        f"/api/org/notes/n-me-{run}",
        json={"bill_ref": "bill:2025R:HB10", "body": "Only mine", "visibility": "organization"},
    )
    b = as_member(f"user_{run}b", org)
    assert [n["body"] for n in b.get("/api/org/workspace").json()["notes"]] == ["Only mine"]


# ---------------------------------------------------------------------------
# Tenant isolation: a member of org A never reads or writes org B
# ---------------------------------------------------------------------------


def test_org_a_never_reads_or_writes_org_b(as_member):
    run = _run()
    a = as_member(f"user_{run}a", f"org_A{run}", "org:admin")
    _write_everything(a, run)
    a.put("/api/org/branding", json={"doc": {"name": "A brand"}})
    a.put(
        "/api/follows/groups/my-list1?scope=org",
        json={"label": "A list", "items": [], "goals": ["g"]},
    )

    b = as_member(f"user_{run}b", f"org_B{run}", "org:admin")
    ws = b.get("/api/org/workspace").json()
    for k in (
        "bills",
        "notes",
        "reports",
        "feedback_requests",
        "experts",
        "feedback_positions",
        "alert_routing",
    ):
        assert ws[k] == [], k
    assert ws["branding"] is None and ws["alert_levels"] == {}
    assert b.get("/api/follows?scope=org").json()["groups"] == []
    for coll in ("saved-reports", "experts", "feedback-requests", "feedback-positions"):
        assert b.get(f"/api/org/{coll}").json()["items"] == []
    # the same ids written by B make B's own rows; A's are untouched
    b.put("/api/org/bills/bill:2025R:HB10", json={"position": "oppose"})
    b.put("/api/org/saved-reports/rpt-1", json={"doc": {"by": "B"}})
    b.delete("/api/org/experts/ex-1")
    b.delete("/api/org/alert-routing/my-list1")
    b.delete("/api/follows/groups/my-list1?scope=org")
    assert b.delete(f"/api/org/notes/n-org-{run}").status_code == 404
    assert (
        b.put(
            f"/api/org/notes/n-org-{run}", json={"bill_ref": "bill:2025R:HB10", "body": "B"}
        ).status_code
        == 200
    )

    a = as_member(f"user_{run}a", f"org_A{run}", "org:admin")
    ws = a.get("/api/org/workspace").json()
    assert ws["bills"][0]["position"] == "support"
    assert ws["reports"][0]["doc"] == {"id": "rpt-1", "kind": "final", "notes": {"x": "y"}}
    assert ws["experts"][0]["id"] == "ex-1"
    assert ws["alert_routing"][0]["list_id"] == "my-list1"
    assert [n["body"] for n in ws["notes"] if n["id"] == f"n-org-{run}"] == ["Shared note"]
    assert ws["branding"]["doc"]["name"] == "A brand"
    assert [g["id"] for g in a.get("/api/follows?scope=org").json()["groups"]] == ["my-list1"]

    # a personal workspace is separate from the person's organization
    solo = as_member(f"user_{run}a")
    ws = solo.get("/api/org/workspace").json()
    assert ws["workspace"] == f"user:user_{run}a" and ws["bills"] == [] and ws["notes"] == []


# ---------------------------------------------------------------------------
# The one-time move
# ---------------------------------------------------------------------------


def test_import_adds_never_overwrites_and_is_idempotent(as_member):
    run = _run()
    org = f"org_{run}"
    a = as_member(f"user_{run}a", org, "org:admin")
    a.put("/api/org/bills/bill:2025R:HB20", json={"position": "support"})
    a.put("/api/org/saved-reports/rpt-org", json={"doc": {"v": "org"}})
    b = as_member(f"user_{run}b", org, "org:member")
    payload = {
        "source": "device",
        "author_name": "B",
        "bills": {
            "bill:2025R:HB20": {"position": "oppose"},
            "bill:2025R:HB21": {
                "position": "monitor",
                "status": "tracking",
                "review": {"kind": "comment"},
            },
        },
        "notes": [{"id": "dev-n1", "bill_ref": "bill:2025R:HB21", "body": "from my device"}],
        "branding": {"name": "B brand"},
        "reports": {"rpt-org": {"v": "device"}, "rpt-dev": {"v": "device"}},
        "feedback_requests": {"fr-dev": {"key": "2025R:HB21"}},
        "experts": {"ex-dev": {"name": "Lee"}},
        "feedback_positions": {"2025R:HB21": {"position": "Support"}},
        "alert_routing": {
            "my-l": {"default_level": "app", "added": [], "levels": {f"u:user_{run}b": "now"}}
        },
    }
    r = b.post("/api/org/workspace/import", json=payload)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["added"]["bills"] == 1 and out["kept"]["bills"] == 1
    assert out["added"]["notes"] == 2  # the device note, and "My earlier position: Oppose"
    assert out["kept"]["branding"] == 1  # an editor never sets branding
    assert out["added"]["reports"] == 1 and out["kept"]["reports"] == 1
    ws = b.get("/api/org/workspace").json()
    bills = {x["bill_ref"]: x for x in ws["bills"]}
    assert bills["bill:2025R:HB20"]["position"] == "support"  # the organization's stands
    assert bills["bill:2025R:HB21"]["status"] == "tracking"
    bodies = sorted(n["body"] for n in ws["notes"])
    assert bodies == ["My earlier position: Oppose", "from my device"]
    assert all(n["visibility"] == "personal" for n in ws["notes"])
    assert {x["id"]: x["doc"] for x in ws["reports"]}["rpt-org"] == {"v": "org"}
    assert ws["alert_routing"][0]["levels"] == {f"u:user_{run}b": "now"}
    # again: nothing new
    out2 = b.post("/api/org/workspace/import", json=payload).json()
    assert out2["added"] == {}
    assert len(b.get("/api/org/workspace").json()["notes"]) == 2


# ---------------------------------------------------------------------------
# Feedback requests sent in the organization
# ---------------------------------------------------------------------------


def test_org_reviews_route_reads_the_workspace_only(as_member):
    run = _run()
    a = as_member(f"user_{run}a", f"org_{run}")
    r = a.get("/api/org/reviews")
    assert r.status_code == 200
    assert r.json()["workspace"] == f"org:org_{run}" and r.json()["reviews"] == []


# ---------------------------------------------------------------------------
# Purge and export
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_org_purge_removes_every_workspace_table_and_only_that_org(as_member, db):
    run = _run()
    a = as_member(f"user_{run}a", f"org_A{run}", "org:admin")
    _write_everything(a, run)
    a.put("/api/org/branding", json={"doc": {"name": "A"}})
    a.post(
        "/api/org/workspace/import",
        json={"notes": [{"id": "x1", "bill_ref": "bill:2025R:HB1", "body": "x"}]},
    )
    b = as_member(f"user_{run}b", f"org_B{run}", "org:admin")
    _write_everything(b, run)

    tk_a, tk_b = f"org:org_A{run}", f"org:org_B{run}"
    # The evening digest setting is written by org_mail, not this API.
    await _digest_pref(tk_a, f"user_{run}a")
    await _digest_pref(tk_b, f"user_{run}b")
    # Reviewer reminders: the opt-out and the worker's send log.
    await _reminder_send(tk_a, run)
    await _reminder_send(tk_b, run)
    for t in account_purge.WORKSPACE_TABLES:
        if t == "org_profiles":
            continue
        assert await _count(f"SELECT count(*) FROM {t} WHERE tenant_key = $1", tk_a) > 0, t
    await account_purge.purge_clerk_org(db, f"org_A{run}")
    await db.commit()
    for t in account_purge.WORKSPACE_TABLES:
        assert await _count(f"SELECT count(*) FROM {t} WHERE tenant_key = $1", tk_a) == 0, t
    assert await _count("SELECT count(*) FROM org_bill_records WHERE tenant_key = $1", tk_b) == 1
    assert await _count("SELECT count(*) FROM org_saved_reports WHERE tenant_key = $1", tk_b) == 1
    assert await _count("SELECT count(*) FROM org_digest_prefs WHERE tenant_key = $1", tk_b) == 1


async def _reminder_send(tk: str, run: str) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO review_reminder_sends (id, tenant_key, recipient_email, reminder_kind, "
            "window_key, dedupe_key, status) VALUES (gen_random_uuid(), $1, 'admin@example.org', "
            "'overdue_admin_digest', 'b1', $2, 'dry_run')",
            tk,
            f"overdue_admin_digest:{tk}:admin@example.org:b1:{run}",
        )
        await conn.execute(
            "INSERT INTO org_review_reminder_prefs (tenant_key, review_reminders_enabled) "
            "VALUES ($1, false)",
            tk,
        )
    finally:
        await conn.close()


async def _digest_pref(tk: str, uid: str) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO org_digest_prefs (tenant_key, clerk_user_id, enabled, hour) "
            "VALUES ($1, $2, true, 18)",
            tk,
            uid,
        )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_member_leaving_and_user_purge_drop_their_digest_prefs(db):
    run = _run()
    org, other = f"org:org_{run}", f"org:org_O{run}"
    a, b = f"user_{run}a", f"user_{run}b"
    await _digest_pref(org, a)
    await _digest_pref(org, b)
    await _digest_pref(other, b)
    await _digest_pref(f"user:{a}", a)

    await account_purge.remove_org_member(db, f"org_{run}", b)
    await db.commit()
    # b left this firm only: their setting at the other firm stays, a's stays
    q = "SELECT count(*) FROM org_digest_prefs WHERE tenant_key = $1 AND clerk_user_id = $2"
    assert await _count(q, org, b) == 0
    assert await _count(q, other, b) == 1
    assert await _count(q, org, a) == 1

    await account_purge.purge_clerk_user(db, a)
    await db.commit()
    # a's setting goes from the firm and from their personal workspace
    assert await _count("SELECT count(*) FROM org_digest_prefs WHERE clerk_user_id = $1", a) == 0
    assert await _count(q, other, b) == 1


@pytest.mark.asyncio
async def test_user_purge_and_member_leaving_drop_their_own_levels(as_member, db):
    run = _run()
    org = f"org_{run}"
    a = as_member(f"user_{run}a", org)
    a.put("/api/org/alert-routing/my-l", json={"default_level": "digest"})
    a.put(f"/api/org/alert-routing/my-l/levels/u:user_{run}a", json={"level": "now"})
    a.put(f"/api/org/alert-routing/my-l/levels/u:user_{run}b", json={"level": "app"})
    await account_purge.remove_org_member(db, org, f"user_{run}b")
    await db.commit()
    assert (
        await _count(
            "SELECT count(*) FROM org_alert_levels WHERE person_key = $1", f"u:user_{run}b"
        )
        == 0
    )
    await account_purge.purge_clerk_user(db, f"user_{run}a")
    await db.commit()
    assert (
        await _count(
            "SELECT count(*) FROM org_alert_levels WHERE person_key = $1", f"u:user_{run}a"
        )
        == 0
    )
    # the organization's routing stays
    assert (
        await _count("SELECT count(*) FROM org_alert_routing WHERE tenant_key = $1", f"org:{org}")
        == 1
    )


@pytest.mark.asyncio
async def test_export_has_every_table_and_no_link_tokens(as_member, db):
    run = _run()
    a = as_member(f"user_{run}a", f"org_{run}", "org:admin")
    _write_everything(a, run)
    a.put("/api/org/branding", json={"doc": {"name": "A"}})
    a.put(
        "/api/follows/groups/my-list1?scope=org", json={"label": "L", "items": [], "goals": ["g"]}
    )
    other = as_member(f"user_{run}z", f"org_Z{run}", "org:admin")
    other.put("/api/org/saved-reports/rpt-z", json={"doc": {"z": 1}})
    data = await export_workspace(db, f"org:org_{run}")
    assert len(data["org_bill_records"]) == 1
    assert {n["visibility"] for n in data["org_bill_notes"]} == {"personal", "organization"}
    assert [r["report_id"] for r in data["org_saved_reports"]] == ["rpt-1"]
    assert data["org_branding"][0]["doc"] == {"name": "A"}
    assert data["watch_lists"][0]["watchlist_id"] == "my-list1"
    assert data["org_alert_levels"][0]["level"] == "off"
    assert all("token" not in r for r in data["review_recipients"])
    csv_text = to_csv(data["org_saved_reports"])
    assert csv_text.splitlines()[0].startswith("tenant_key,report_id")


def test_assigned_goal_matching():
    group = follows.TenantWatchGroup(goals=["track flood insurance policies"])
    assert follows.matches_goal(group, "SB7", "An act concerning a flood policy")
    assert not follows.matches_goal(group, "SB7", "An act concerning track events")
    group.muted_terms = ["policy"]
    assert not follows.matches_goal(group, "SB7", "An act concerning a policy")
    group.goals = ["Bills ending in 7"]
    assert follows.matches_goal(group, "SJR17", "")
    assert not follows.matches_goal(group, "SR17", "")


def test_assigned_review_is_scoped_and_additive(as_member):
    from tests.test_follows import _seed

    run = _run()
    org, uid = f"org_{run}", f"user_{run}v"
    data = asyncio.run(_seed(run))
    number = int(data["measure"][2:])
    key = f"2025R:HJR{number}"

    async def seed():
        db = await asyncpg.connect(TEST_DB_DSN)
        try:
            await db.execute(
                "INSERT INTO bills(id,session_id,bill_id,chamber,bill_type,bill_number,introduced_date) "
                "SELECT $1, session_id, $2, 'H', 'HJR', $3, current_date - 1 FROM bills WHERE id=$4",
                uuid.uuid4(), f"HJR{number}", number, data["bill"],
            )
            await db.execute("UPDATE bills SET introduced_date=current_date-1 WHERE id IN ($1,$2)",
                             data["bill"], data["dead_bill"])
            await db.execute(
                "INSERT INTO org_review_desks(org_id,session_code,bill_types,lanes,sections) "
                "VALUES($1,'2025R','[]','[]','[]')", org,
            )
            await db.execute("INSERT INTO org_member_list_scope (org_id,user_id,scoped) VALUES ($1,$2,true)", org, uid)
            await db.execute("INSERT INTO watch_list_viewer_grants (org_id,user_id,list_id) VALUES ($1,$2,'my-a')", org, uid)
        finally:
            await db.close()

    admin = as_member(f"user_{run}a", org, "org:admin")
    for lid in ["my-a", "my-b"]:
        assert admin.put(f"/api/follows/groups/{lid}?scope=org", json={
            "label": "List A", "goals": [f"Suggest every bill ending in {number % 10}"],
            "app_state": {"list": {"id": lid, "name": "List A", "bills": ["2025R:HB6"]}},
        }).status_code == 200
    path = "/api/follows/groups/my-a/suggestions"
    edition = "/api/org/saved-reports/edition"
    body = {"key": key, "decision": "accept"}
    v = as_member(uid, org, "org:viewer")
    assert v.post(path, json=body).status_code == 403
    admin = as_member(f"user_{run}a", org, "org:admin")
    meeting = {"doc": {"scope": "all", "edition": {"meeting": True, "text": "Staff only"}}}
    assert admin.put("/api/org/saved-reports/rpt-meeting", json=meeting).status_code == 200
    assert "Staff only" in admin.get("/api/org/workspace").text
    v = as_member(uid, org, "org:viewer")
    assert "Staff only" not in v.get("/api/org/workspace").text
    asyncio.run(seed())
    assert "Staff only" not in v.get("/api/org/saved-reports").text
    assert v.post(path.replace("my-a", "my-b"), json=body).status_code == 403
    assert v.post(path, json={**body, "key": f"2025R:{data['dead']}"}).status_code == 409
    assert v.post(path, json=body).status_code == 200
    assert v.post(path, json=body).status_code == 409
    assert v.post(path, json={"key": f"2025R:{data['measure']}", "decision": "dismiss"}).status_code == 200
    groups = v.get("/api/follows?scope=org").json()["groups"]
    assert len(groups) == 1 and groups[0]["assigned"]
    assert groups[0]["app_state"]["list"]["bills"] == [key, "2025R:HB6"]
    assert groups[0]["dismissed"] == [f"2025R:{data['measure']}"]
    assert groups[0]["items"][0]["bill"] == f"HJR{number}"
    assert v.put("/api/follows/groups/my-a?scope=org", json={"items": []}).status_code == 403
    payload = {"content": "Member report", "list_id": "my-a"}
    assert v.post(edition, json={**payload, "list_id": "my-b"}).status_code == 403
    assert v.post(edition, json={**payload, "send": True}).status_code == 422
    saved = v.post(edition, json=payload).json()
    assert saved["doc"]["scopes"] == ["my-a"] and saved["doc"]["edition"]["text"] == payload["content"]
    assert v.put("/api/org/saved-reports/" + saved["id"], json={"doc": {}}).status_code == 403
    assert as_member(uid, "org_other" + run, "org:viewer").post(path, json=body).status_code == 403


@pytest.mark.parametrize("team", [False, True])
def test_me_refreshes_only_the_current_buyer_after_checkout(as_member, monkeypatch, team):
    from legtrack_platform import entitlements

    user = "user_" + _run()
    org = "org_" + _run() if team else None
    paid = "enterprise" if team else "pro"
    calls = []

    async def lookup(*args):
        calls.append(args)
        plan = paid if len(calls) > 1 else "free"
        return entitlements.resolve({}, {}, {"plan": plan}, "d20")

    monkeypatch.setattr(entitlements, "_lookup" if team else "_lookup_solo", lookup)
    client = as_member(user, org)
    assert client.get("/api/me").json()["entitlements"]["plan"] == "free"
    assert client.get("/api/me").json()["entitlements"]["plan"] == "free"
    assert client.get("/api/me?refresh_plan=true").json()["entitlements"]["plan"] == paid
    assert client.get("/api/me").json()["entitlements"]["plan"] == paid
    assert calls == [(org, user) if team else (user,)] * 2
    for _ in range(11):
        assert client.get("/api/me?refresh_plan=true").status_code == 200
    assert client.get("/api/me?refresh_plan=true").status_code == 429
    assert client.get("/api/me").status_code == 200
