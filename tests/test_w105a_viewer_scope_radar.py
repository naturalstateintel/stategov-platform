"""Wave 105A: the viewer role without Clerk custom roles, scoped watch-list
viewers and the watch-list radar.

Clerk is the fake from test_org_members_admin (httpx.MockTransport). Like
production on the free plan, it refuses the custom role `org:viewer` with 402
unsupported_features, so every viewer here goes through `org:member` plus
public_metadata.sg_role. All names and addresses are synthetic.
"""

# The fixtures come from test_org_members_admin; tests take them by name.
# ruff: noqa: F811

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg

from legtrack_platform import clerk_admin, org_roles
from legtrack_platform.api import clerk_webhooks, global_search
from legtrack_platform.api.watch_list_radar import highlight
from tests.conftest import TEST_DB_DSN
from tests.test_org_members_admin import (  # noqa: F401  (fixtures)
    PLAN_ROLES,
    _events,
    _run,
    _sql,
    as_caller,
    clerk,
    firm,
)

# ---------------------------------------------------------------------------
# Role resolution
# ---------------------------------------------------------------------------


def test_effective_role_only_lowers_editor_to_viewer():
    er = org_roles.effective_role
    assert er("org:member") == "editor"
    assert er("org:member", {"sg_role": "viewer"}) == "viewer"
    assert er("org:member", None, "viewer") == "viewer"
    assert er("org:member", {"sg_role": "editor"}, "editor") == "editor"
    # Never raises anyone, and never lowers an admin.
    assert er("org:admin", {"sg_role": "viewer"}, "viewer") == "admin"
    assert er("org:viewer") == "viewer"
    assert er(None, {"sg_role": "viewer"}) is None


def test_clerk_role_keys_never_use_the_paid_custom_role():
    assert set(clerk_admin.APP_TO_CLERK.values()) <= set(PLAN_ROLES)
    assert clerk_admin.clerk_role_for("viewer") == "org:member"
    assert clerk_admin.role_metadata("viewer") == {"sg_role": "viewer"}
    assert clerk_admin.role_metadata("editor") == {"sg_role": None}
    inv = clerk_admin.invitation_out(
        {"id": "orginv_1", "email_address": "a@x.example", "role": "org:member",
         "public_metadata": {"sg_role": "viewer"}, "status": "pending"}
    )
    assert inv["role"] == "viewer" and inv["clerk_role"] == "org:member"


# ---------------------------------------------------------------------------
# Inviting and changing roles at $0
# ---------------------------------------------------------------------------


async def test_invite_viewer_sends_member_role_with_viewer_metadata(as_caller, firm, clerk):
    c = as_caller(firm["admin"], firm["org"])
    r = c.post("/api/org/invitations", json={"email": "new.viewer@firm.example", "role": "viewer"})
    assert r.status_code == 201, r.text
    assert r.json()["role"] == "viewer"
    method, path, body = clerk.calls[-1]
    assert (method, path) == ("POST", f"/v1/organizations/{firm['org']}/invitations")
    assert body["role"] == "org:member"
    assert body["public_metadata"] == {"sg_role": "viewer"}

    # The pending invitation reads as Viewer right away, and a resend keeps it.
    inv = c.get("/api/org/invitations").json()["invitations"]
    assert [(i["email"], i["role"]) for i in inv] == [("new.viewer@firm.example", "viewer")]
    r = c.post(f"/api/org/invitations/{inv[0]['id']}/resend")
    assert r.status_code == 200, r.text
    assert clerk.calls[-1][2]["public_metadata"] == {"sg_role": "viewer"}

    # An editor invitation carries no marker.
    c.post("/api/org/invitations", json={"email": "new.editor@firm.example", "role": "editor"})
    assert "public_metadata" not in clerk.calls[-1][2]


async def test_change_to_viewer_and_back_at_zero_cost(as_caller, firm, clerk):
    org, ed = firm["org"], firm["editor"]
    c = as_caller(firm["admin"], org)
    r = c.patch(f"/api/org/members/{ed}/role", json={"role": "viewer"})
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "viewer"
    writes = [(m, p, b) for m, p, b in clerk.calls if m == "PATCH"]
    # The marker goes on before the role, so the member never reads as editor in between.
    assert writes == [
        ("PATCH", f"/v1/organizations/{org}/memberships/{ed}/metadata",
         {"public_metadata": {"sg_role": "viewer"}}),
        ("PATCH", f"/v1/organizations/{org}/memberships/{ed}", {"role": "org:member"}),
    ]
    rows = await _sql("SELECT role, email, updated_by FROM org_member_roles WHERE org_id = $1 AND user_id = $2", org, ed)
    assert [dict(x) for x in rows] == [
        {"role": "viewer", "email": f"eli.{firm['run']}@firm.example", "updated_by": firm["admin"]}]
    roster = {m["user_id"]: m["role"] for m in c.get("/api/org/access-roster").json()["members"]}
    assert roster[ed] == "viewer"

    clerk.calls.clear()
    r = c.patch(f"/api/org/members/{ed}/role", json={"role": "member"})
    assert r.status_code == 200 and r.json()["role"] == "editor"
    writes = [(m, p, b) for m, p, b in clerk.calls if m == "PATCH"]
    assert writes == [
        ("PATCH", f"/v1/organizations/{org}/memberships/{ed}", {"role": "org:member"}),
        ("PATCH", f"/v1/organizations/{org}/memberships/{ed}/metadata",
         {"public_metadata": {"sg_role": None}}),
    ]
    assert clerk.orgs[org]["meta"][ed] == {}
    rows = await _sql("SELECT role FROM org_member_roles WHERE org_id = $1 AND user_id = $2", org, ed)
    assert rows[0]["role"] == "editor"
    roster = {m["user_id"]: m["role"] for m in c.get("/api/org/access-roster").json()["members"]}
    assert roster[ed] == "editor"
    events = [(e["action"], e["detail"]) for e in await _events(org)]
    assert events == [("member.role_changed", {"from": "editor", "to": "viewer"}),
                      ("member.role_changed", {"from": "viewer", "to": "editor"})]


async def test_clerk_402_reads_as_role_unavailable(as_caller, firm, clerk, monkeypatch):
    monkeypatch.setitem(clerk_admin.APP_TO_CLERK, "viewer", "org:viewer")
    c = as_caller(firm["admin"], firm["org"])
    r = c.post("/api/org/invitations", json={"email": "paid@firm.example", "role": "viewer"})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "role_unavailable"
    monkeypatch.setattr(clerk_admin, "clerk_set_member_metadata", _noop_metadata)
    r = c.patch(f"/api/org/members/{firm['editor']}/role", json={"role": "viewer"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "role_unavailable"


async def _noop_metadata(*a, **kw):
    return {}


async def test_a_stored_viewer_with_a_member_token_cannot_write(as_caller, firm, clerk):
    org, ed = firm["org"], firm["editor"]
    await _sql("INSERT INTO org_member_roles (org_id, user_id, role) VALUES ($1, $2, 'viewer')", org, ed)
    c = as_caller(ed, org, "org:member")
    r = c.put(f"/api/follows/groups/l{_run()}?scope=org", json={"label": "Nope", "items": []})
    assert r.status_code == 403
    me = c.get("/api/org/review").json()["me"]
    assert me["level"] == "viewer" and me["role"] == "org:viewer"
    ws = await org_roles.workspace_for({"sub": ed, "org_id": org, "org_role": "org:member"})
    assert ws.role == "viewer" and ws.membership_verified


async def test_accepted_viewer_invitation_reads_as_viewer_before_any_row(as_caller, firm, clerk):
    """No org_member_roles row yet: Clerk's membership metadata decides."""
    org, uid = firm["org"], f"user_new{firm['run']}"
    clerk.add_user(uid, "Nia", "New", f"nia.{firm['run']}@firm.example")
    clerk.join(org, uid, "org:member")
    clerk.orgs[org]["meta"][uid] = {"sg_role": "viewer"}
    ws = await org_roles.workspace_for({"sub": uid, "org_id": org, "org_role": "org:member"})
    assert ws.role == "viewer"
    roster = {m["user_id"]: m["role"] for m in
              as_caller(firm["admin"], org).get("/api/org/access-roster").json()["members"]}
    assert roster[uid] == "viewer"
    # An editor with no marker anywhere stays an editor.
    ws = await org_roles.workspace_for({"sub": firm["editor"], "org_id": org, "org_role": "org:member"})
    assert ws.role == "editor"


async def test_membership_webhook_keeps_org_member_roles_in_step(db):
    org, uid = f"org_wh{_run()}", f"user_wh{_run()}"
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    data = {"role": "org:member", "public_metadata": {"sg_role": "viewer"},
            "public_user_data": {"user_id": uid, "identifier": "Wh@Firm.Example"},
            "updated_at": now_ms}
    await clerk_webhooks.sync_app_role(db, org, uid, data)
    await db.commit()
    rows = await _sql("SELECT role, email FROM org_member_roles WHERE org_id = $1", org)
    assert [dict(r) for r in rows] == [{"role": "viewer", "email": "wh@firm.example"}]
    # A late delivery of an older event changes nothing.
    await clerk_webhooks.sync_app_role(db, org, uid, {**data, "public_metadata": {},
                                                     "updated_at": now_ms - 60_000})
    await db.commit()
    assert (await _sql("SELECT role FROM org_member_roles WHERE org_id = $1", org))[0]["role"] == "viewer"
    # A newer change away from viewer clears it.
    await clerk_webhooks.sync_app_role(db, org, uid, {**data, "public_metadata": {},
                                                     "updated_at": now_ms + 60_000})
    await db.commit()
    assert (await _sql("SELECT role FROM org_member_roles WHERE org_id = $1", org))[0]["role"] == "editor"
    # Every member is written, editors too, so their role is read from
    # Postgres and never from Clerk on each request.
    other = f"user_wh{_run()}"
    await clerk_webhooks.sync_app_role(db, org, other, {**data, "public_metadata": {}})
    await db.commit()
    rows = await _sql("SELECT role FROM org_member_roles WHERE user_id = $1", other)
    assert [r["role"] for r in rows] == ["editor"]


# ---------------------------------------------------------------------------
# Scoped watch-list viewers
# ---------------------------------------------------------------------------


async def _lists(org: str, *ids: str) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for i in ids:
            await conn.execute(
                "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label) VALUES ($1, $2, $3)",
                f"org:{org}", i, f"List {i}",
            )
    finally:
        await conn.close()


async def _make_viewer(clerk, firm) -> str:
    org, vw = firm["org"], firm["viewer"]
    clerk.join(org, vw, "org:member")
    clerk.orgs[org]["meta"][vw] = {"sg_role": "viewer"}
    await _sql("INSERT INTO org_member_roles (org_id, user_id, role) VALUES ($1, $2, 'viewer')", org, vw)
    return vw


async def test_existing_viewers_keep_every_list_until_scoped(as_caller, firm, clerk):
    org = firm["org"]
    vw = await _make_viewer(clerk, firm)
    await _lists(org, "alpha", "beta")
    v = as_caller(vw, org, "org:member")
    assert v.get(f"/api/org/members/{vw}/watch-lists").json() == {
        "user_id": vw, "scoped": False, "list_ids": [], "role": "viewer", "applies": True}
    groups = {g["id"] for g in v.get("/api/follows?scope=org").json()["groups"]}
    assert groups == {"alpha", "beta"}
    assert not await _sql("SELECT 1 FROM org_member_list_scope WHERE org_id = $1", org)


async def test_admin_scopes_a_viewer_and_reads_are_filtered(as_caller, firm, clerk):
    org = firm["org"]
    vw = await _make_viewer(clerk, firm)
    await _lists(org, "alpha", "beta", "gamma")
    a = as_caller(firm["admin"], org)
    r = a.put(f"/api/org/members/{vw}/watch-lists", json={"scoped": True, "list_ids": ["alpha"]})
    assert r.status_code == 200, r.text
    assert r.json() == {"user_id": vw, "scoped": True, "list_ids": ["alpha"], "role": "viewer",
                        "applies": True}
    assert a.put(f"/api/org/members/{vw}/watch-lists",
                 json={"scoped": True, "list_ids": ["nope"]}).json()["detail"]["code"] == "unknown_lists"
    assert a.put("/api/org/members/user_stranger/watch-lists",
                 json={"scoped": True, "list_ids": []}).status_code == 404

    v = as_caller(vw, org, "org:member")
    assert [g["id"] for g in v.get("/api/follows?scope=org").json()["groups"]] == ["alpha"]
    assert v.get("/api/org/lists/beta/radar").status_code == 404
    assert v.get("/api/org/lists/alpha/radar").status_code == 200
    # A viewer reads their own scope but never sets it, nor reads another's.
    assert v.get(f"/api/org/members/{vw}/watch-lists").json()["list_ids"] == ["alpha"]
    assert v.put(f"/api/org/members/{vw}/watch-lists",
                 json={"scoped": False, "list_ids": []}).status_code == 403
    assert v.get(f"/api/org/members/{firm['editor']}/watch-lists").status_code == 403

    # Editors and admins always read every list.
    e = as_caller(firm["editor"], org, "org:member")
    assert {g["id"] for g in e.get("/api/follows?scope=org").json()["groups"]} == {"alpha", "beta", "gamma"}

    # Turning scoping off keeps the grants for later and shows every list again.
    # (as_caller switches who one shared client signs in as.)
    a = as_caller(firm["admin"], org)
    r = a.put(f"/api/org/members/{vw}/watch-lists", json={"scoped": False, "list_ids": ["alpha", "gamma"]})
    assert r.status_code == 200, r.text
    assert r.json()["scoped"] is False
    v = as_caller(vw, org, "org:member")
    assert {g["id"] for g in v.get("/api/follows?scope=org").json()["groups"]} == {"alpha", "beta", "gamma"}
    events = [(e["action"], e["detail"]) for e in await _events(org)]
    assert events[-1] == ("member.watch_lists_scoped",
                          {"scoped": {"from": True, "to": False}, "added": ["gamma"], "removed": []})


async def test_scoped_viewer_workspace_routing_is_filtered(as_caller, firm, clerk):
    org = firm["org"]
    vw = await _make_viewer(clerk, firm)
    await _lists(org, "alpha", "beta")
    for lid in ("alpha", "beta"):
        await _sql("INSERT INTO org_alert_routing (tenant_key, list_id, default_level) VALUES ($1, $2, 'digest')",
                   f"org:{org}", lid)
    await _sql("INSERT INTO org_member_list_scope (org_id, user_id, scoped) VALUES ($1, $2, true)", org, vw)
    await _sql("INSERT INTO watch_list_viewer_grants (org_id, user_id, list_id) VALUES ($1, $2, 'beta')", org, vw)
    body = as_caller(vw, org, "org:member").get("/api/org/workspace").json()
    assert [r["list_id"] for r in body["alert_routing"]] == ["beta"]
    body = as_caller(firm["admin"], org).get("/api/org/workspace").json()
    assert sorted(r["list_id"] for r in body["alert_routing"]) == ["alpha", "beta"]


# ---------------------------------------------------------------------------
# The radar
# ---------------------------------------------------------------------------


async def _radar_world(org: str) -> dict:
    run = _run()
    term = f"zorblax{run}"
    tk = f"org:{org}"
    now = datetime.now(UTC)
    sess, comm, meet = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    bills = {k: uuid.uuid4() for k in ("hit", "listed", "excluded", "old")}
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,2026,'regular','Radar Session')",
            sess, f"R{run[:8]}",
        )
        for n, (k, title, when) in enumerate((
            ("hit", f"An act concerning {term} licensing", now - timedelta(days=3)),
            ("listed", f"An act to fund {term} research", now - timedelta(days=2)),
            ("excluded", f"An act on {term} and mining", now - timedelta(days=1)),
            ("old", f"An act on {term} long ago", now - timedelta(days=900)),
        )):
            await conn.execute(
                "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, last_action_date) "
                "VALUES ($1,$2,$3,'H','HB',$4,$5,$6)",
                bills[k], sess, f"HB{9100 + n}", 9100 + n, title, when,
            )
        await conn.execute("INSERT INTO committees (id, session_id, name) VALUES ($1,$2,'House Radar Committee')", comm, sess)
        await conn.execute(
            "INSERT INTO scheduled_meetings (id, arkleg_meeting_id, committee_id, meeting_date, description, agenda_text) "
            "VALUES ($1,$2,$3,$4,'Radar hearing',$5)",
            meet, f"m{run}", comm, now + timedelta(days=5),
            f"Item 1. Testimony on {term} permits from the public.",
        )
        await conn.execute(
            "INSERT INTO committee_agendas (id, committee_id, meeting_date, bill_id, bill_subtitle) "
            "VALUES ($1,$2,$3,$4,$5)",
            uuid.uuid4(), comm, now + timedelta(days=5), bills["hit"], f"To regulate {term} permits",
        )
        doc = uuid.uuid4()
        await conn.execute(
            "INSERT INTO meeting_documents (id, meeting_id, label, url, text_content) VALUES ($1,$2,'Exhibit A',$3,$4)",
            doc, meet, "https://example.test/a.pdf",
            "Background. " * 20 + f"The {term} fee schedule is attached. " + "More. " * 20,
        )
        await conn.execute(
            "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, muted_terms) VALUES ($1,'radar','Radar',$2::jsonb)",
            tk, json.dumps(["mining"]),
        )
        await conn.execute(
            "INSERT INTO tenant_watch_subscriptions (id, tenant_key, item_type, jurisdiction, watchlist_id, topic_terms) "
            "VALUES ($1,$2,'topic','AR','radar',$3::jsonb)",
            uuid.uuid4(), tk, json.dumps([term.upper()]),
        )
        await conn.execute(
            "INSERT INTO tenant_watch_subscriptions (id, tenant_key, item_type, jurisdiction, watchlist_id, bill_id) "
            "VALUES ($1,$2,'bill','AR','radar',$3)",
            uuid.uuid4(), tk, bills["listed"],
        )
    finally:
        await conn.close()
    return {"term": term, "bills": bills, "meeting": meet, "doc": doc}


def _fake_media(term_box: dict):
    async def search(payload: dict) -> dict:
        term_box.setdefault("calls", []).append(payload)
        return {"transcripts": {"keyword": [{
            "hearing_id": 77, "segment_idx": 4, "start_ms": 1000, "end_ms": 4000,
            "hearing_title": "Radar hearing video", "hearing_date": "2026-12-01",
            "text": f"Members asked about {payload['q']} at length.",
        }]}}
    return search


async def test_radar_four_sources_and_triage(as_caller, firm, clerk, monkeypatch):
    org = firm["org"]
    w = await _radar_world(org)
    box: dict = {}
    monkeypatch.setattr(global_search, "_media_search", _fake_media(box))
    c = as_caller(firm["editor"], org, "org:member")
    r = c.get("/api/org/lists/radar/radar")
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "private, no-store"
    body = r.json()
    assert body["keywords"] == [w["term"]] and "mining" in body["excluded_terms"]
    assert body["unavailable"] == []

    bills = body["bills"]
    # Not the bill already on the list, not the excluded one, not the stale one.
    assert [b["source_id"] for b in bills] == [str(w["bills"]["hit"])]
    b = bills[0]
    assert b["matched_term"] == w["term"] and b["cite"]["bill_id"] == "HB9100"
    assert f"<mark>{w['term']}</mark>" in b["snippet_html"]
    s, e = b["highlights"][0]
    assert b["snippet"][s:e] == w["term"]

    kinds = {(h["source_type"], h["source_id"]) for h in body["hearings"]}
    assert ("hearing", str(w["meeting"])) in kinds
    assert any(t == "agenda" for t, _ in kinds)
    docs = {(h["source_type"], h["source_id"]): h for h in body["transcripts_docs"]}
    assert ("transcript", "77:4") in docs
    d = docs[("document", str(w["doc"]))]
    assert w["term"] in d["snippet"] and len(d["snippet"]) < 400
    assert box["calls"][0]["q"] == w["term"] and box["calls"][0]["embedding"] is None

    hits = body["hits"]
    assert len(hits) == len(bills) + len(body["hearings"]) + len(body["transcripts_docs"])
    assert all({"source_type", "source_id", "matched_term", "snippet", "date"} <= set(h) for h in hits)
    dates = [h["date"] for h in hits]
    assert dates == sorted(dates, reverse=True)

    # Ignore one, track another: neither comes back.
    r = c.post("/api/org/lists/radar/radar/ignore",
               json={"source_type": "bill", "source_id": str(w["bills"]["hit"])})
    assert r.status_code == 200 and r.json()["action"] == "ignored"
    r = c.post("/api/org/lists/radar/radar/ignore",
               json={"source_type": "document", "source_id": str(w["doc"]), "action": "track"})
    assert r.json()["action"] == "tracked"
    again = c.get("/api/org/lists/radar/radar").json()
    assert again["bills"] == [] and again["dismissed"] == 2
    ids = {(h["source_type"], h["source_id"]) for h in again["hits"]}
    assert ("document", str(w["doc"])) not in ids and ("bill", str(w["bills"]["hit"])) not in ids

    # Restore puts it back.
    r = c.delete(f"/api/org/lists/radar/radar/ignore?source_type=bill&source_id={w['bills']['hit']}")
    assert r.json() == {"ok": True, "restored": True}
    assert [b["source_id"] for b in c.get("/api/org/lists/radar/radar").json()["bills"]] == [
        str(w["bills"]["hit"])]
    actions = [e["action"] for e in await _events(org)]
    assert actions.count("list.radar.dismiss") == 2 and actions.count("list.radar.restore") == 1


async def test_radar_degrades_without_media_and_viewers_cannot_dismiss(as_caller, firm, clerk, monkeypatch):
    org = firm["org"]
    w = await _radar_world(org)

    async def down(payload):
        raise RuntimeError("media api not configured")

    monkeypatch.setattr(global_search, "_media_search", down)
    vw = await _make_viewer(clerk, firm)
    v = as_caller(vw, org, "org:member")
    body = v.get("/api/org/lists/radar/radar").json()
    assert body["unavailable"] == ["transcripts"]
    assert body["bills"] and all(h["source_type"] != "transcript" for h in body["hits"])
    r = v.post("/api/org/lists/radar/radar/ignore", json={"source_type": "bill", "source_id": str(w["bills"]["hit"])})
    assert r.status_code == 403
    assert v.get("/api/org/lists/missing-list/radar").status_code == 404
    assert as_caller(f"user_solo{_run()}").get("/api/org/lists/radar/radar").status_code == 403


async def test_radar_with_no_keywords_is_empty(as_caller, firm, clerk):
    org = firm["org"]
    await _lists(org, "plain")
    body = as_caller(firm["admin"], org).get("/api/org/lists/plain/radar").json()
    assert body["keywords"] == [] and body["hits"] == [] and body["bills"] == []


def test_highlight_escapes_and_merges():
    spans, out = highlight("Tax <b> and TAX credits, taxation", ["tax", "tax credits"])
    assert spans == [[0, 3], [12, 23], [25, 28]]
    assert out.startswith("<mark>Tax</mark> &lt;b&gt;")
    assert "<mark>TAX credits</mark>" in out
