"""Wave 105A security pass: scoped viewers never read another list through the
workspace, reports, the access roster or alert levels; the Clerk viewer check
fails closed; membership webhooks store every member's role and ignore a late
removal; a retried demotion reconciles the stored role; deleting a list drops
its viewer grants.

Clerk is the fake from test_org_members_admin (httpx.MockTransport). All names
and addresses are synthetic.
"""

# The fixtures come from test_org_members_admin; tests take them by name.
# ruff: noqa: F811

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import types
import uuid

import httpx

from legtrack_platform import org_roles
from legtrack_platform.api import clerk_webhooks
from legtrack_platform.config import get_settings
from tests.conftest import REAL_CLERK_VIEWER_MARKER
from tests.test_org_members_admin import (  # noqa: F401  (fixtures)
    _run,
    _sql,
    as_caller,
    clerk,
    firm,
)
from tests.test_w105a_viewer_scope_radar import _lists, _make_viewer

SECTIONS = [{"heading": "Summary", "text": "Two bills moved this week."}]


async def _scope(org: str, uid: str, *lists: str) -> None:
    await _sql("INSERT INTO org_member_list_scope (org_id, user_id, scoped) VALUES ($1, $2, true)", org, uid)
    for lid in lists:
        await _sql("INSERT INTO watch_list_viewer_grants (org_id, user_id, list_id) VALUES ($1, $2, $3)",
                   org, uid, lid)


async def _scoped_viewer(clerk, firm) -> str:
    """The firm's viewer, scoped to list alpha of alpha and beta."""
    vw = await _make_viewer(clerk, firm)
    await _lists(firm["org"], "alpha", "beta")
    await _scope(firm["org"], vw, "alpha")
    return vw


# ---------------------------------------------------------------------------
# Alert levels (PUT /api/org/alert-routing/{list_id}/levels/{who})
# ---------------------------------------------------------------------------


async def test_scoped_viewer_sets_levels_on_their_lists_only(as_caller, firm, clerk):
    org = firm["org"]
    vw = await _scoped_viewer(clerk, firm)
    v = as_caller(vw, org, "org:member")
    r = v.put(f"/api/org/alert-routing/beta/levels/u:{vw}", json={"level": "now"})
    assert r.status_code == 404 and r.json()["detail"]["code"] == "list_not_found"
    assert not await _sql("SELECT 1 FROM org_alert_levels WHERE tenant_key = $1 AND list_id = 'beta'",
                          f"org:{org}")
    r = v.put(f"/api/org/alert-routing/alpha/levels/u:{vw}", json={"level": "now"})
    assert r.status_code == 200, r.text
    # Editors are never scoped.
    e = as_caller(firm["editor"], org, "org:member")
    assert e.put(f"/api/org/alert-routing/beta/levels/u:{firm['editor']}",
                 json={"level": "off"}).status_code == 200


# ---------------------------------------------------------------------------
# GET /api/org/workspace and the saved reports collection
# ---------------------------------------------------------------------------


async def test_workspace_hides_another_lists_reports_notes_and_levels(as_caller, firm, clerk):
    org, tk = firm["org"], f"org:{firm['org']}"
    vw = await _scoped_viewer(clerk, firm)
    # A general note reads only for a bill on one of the viewer's lists.
    await _sql("UPDATE tenant_watch_groups SET app_state = $1::jsonb WHERE tenant_key = $2 AND watchlist_id = 'alpha'",
               json.dumps({"list": {"bills": ["bill:2027R:HB1"]}}), tk)
    for rid, scope in (("r-alpha", "alpha"), ("r-beta", "beta"), ("r-all", "all"),
                       ("r-client", "client:c1"), ("r-gone", "deleted-list")):
        await _sql("INSERT INTO org_saved_reports (tenant_key, report_id, doc) VALUES ($1, $2, $3::jsonb)",
                   tk, rid, json.dumps({"kind": "weekly", "scope": scope, "title": rid}))
    for nid, bill, scope in (("n-general", "HB1", None), ("n-alpha", "HB1", "alpha"), ("n-beta", "HB1", "beta"),
                             ("n-off-list", "HB2", None), ("n-off-alpha", "HB2", "alpha")):
        await _sql(
            "INSERT INTO org_bill_notes (tenant_key, note_id, bill_ref, author_id, author_name, "
            "visibility, body, scope) VALUES ($1, $2, $5, $3, 'Ada', 'organization', 'Note', $4)",
            tk, nid, firm["admin"], scope, f"2027R:{bill}",
        )
    for lid in ("alpha", "beta"):
        await _sql("INSERT INTO org_alert_levels (tenant_key, list_id, person_key, level) VALUES ($1, $2, $3, 'now')",
                   tk, lid, f"u:{vw}")

    v = as_caller(vw, org, "org:member")
    body = v.get("/api/org/workspace").json()
    assert sorted(r["id"] for r in body["reports"]) == ["r-all", "r-alpha", "r-client"]
    assert sorted(n["id"] for n in body["notes"]) == ["n-alpha", "n-general", "n-off-alpha"]
    assert set(body["alert_levels"]) == {"alpha"}
    items = v.get("/api/org/saved-reports").json()["items"]
    assert sorted(r["id"] for r in items) == ["r-all", "r-alpha", "r-client"]

    a = as_caller(firm["admin"], org)
    body = a.get("/api/org/workspace").json()
    assert len(body["reports"]) == 5 and len(body["notes"]) == 5
    assert len(a.get("/api/org/saved-reports").json()["items"]) == 5


# ---------------------------------------------------------------------------
# Client reports (api/org_reports.py)
# ---------------------------------------------------------------------------


def _report(c, scope: str, approve: bool = True) -> dict:
    r = c.post("/api/org/reports", json={
        "scope": scope, "scope_label": scope, "kind": "weekly", "title": f"Report {scope}",
        "period": {"start": "2026-11-06", "end": "2026-11-13"}, "sections": SECTIONS,
        "approve": approve, "author": "Ada Admin",
    })
    assert r.status_code == 201, r.text
    return r.json()["report"]


async def test_scoped_viewer_never_reads_another_lists_reports(as_caller, firm, clerk):
    org = firm["org"]
    vw = await _scoped_viewer(clerk, firm)
    a = as_caller(firm["admin"], org)
    ids = {s: _report(a, s)["id"] for s in ("alpha", "beta", "all", "client:c1")}

    v = as_caller(vw, org, "org:member")
    listed = {r["scope"] for r in v.get("/api/org/reports").json()["reports"]}
    assert listed == {"alpha", "all", "client:c1"}
    assert v.get("/api/org/reports", params={"scope": "beta"}).status_code == 404
    assert v.get("/api/org/reports", params={"scope": "alpha"}).status_code == 200
    assert v.get(f"/api/org/reports/{ids['beta']}").status_code == 404
    assert v.get(f"/api/org/reports/{ids['beta']}/export", params={"format": "text"}).status_code == 404
    assert v.get("/api/org/report-notes", params={"scope": "beta"}).status_code == 404
    assert v.get(f"/api/org/reports/{ids['alpha']}").status_code == 200
    assert v.get(f"/api/org/reports/{ids['client:c1']}/export", params={"format": "text"}).status_code == 200
    assert v.get("/api/org/report-notes", params={"scope": "alpha"}).status_code == 200

    # The admin reads every report.
    a = as_caller(firm["admin"], org)
    assert len(a.get("/api/org/reports").json()["reports"]) == 4
    assert a.get(f"/api/org/reports/{ids['beta']}").status_code == 200


# ---------------------------------------------------------------------------
# GET /api/org/access-roster
# ---------------------------------------------------------------------------


async def test_access_roster_hides_another_lists_outside_people(as_caller, firm, clerk):
    org, tk, run = firm["org"], f"org:{firm['org']}", firm["run"]
    vw = await _scoped_viewer(clerk, firm)
    await _sql(
        "INSERT INTO tenant_watch_settings (tenant_key, notify_emails) VALUES ($1, $2::jsonb)",
        tk, json.dumps([f"desk.{run}@outside.example"]),
    )
    for lid, who in (("alpha", "amy"), ("beta", "ben")):
        await _sql(
            "INSERT INTO tenant_watch_subscriptions (id, tenant_key, watchlist_id, watchlist_label, "
            "item_type, topic_terms, jurisdiction) VALUES ($1, $2, $3, $4, 'topic', '[\"x\"]'::jsonb, 'AR')",
            uuid.uuid4(), tk, lid, f"Secret {lid}",
        )
        await _sql(
            "INSERT INTO org_alert_routing (tenant_key, list_id, default_level, added) VALUES ($1, $2, 'now', $3::jsonb)",
            tk, lid, json.dumps([{"id": who, "name": who.title(), "email": f"{who}.{run}@outside.example"}]),
        )
        await _sql("INSERT INTO org_alert_levels (tenant_key, list_id, person_key, level) VALUES ($1, $2, $3, 'now')",
                   tk, lid, f"u:{vw}")

    body = as_caller(vw, org, "org:member").get("/api/org/access-roster").json()
    emails = {r["email"] for r in body["alert_recipients"]}
    assert emails == {f"desk.{run}@outside.example", f"amy.{run}@outside.example"}
    assert "Secret beta" not in json.dumps(body)
    me = next(m for m in body["members"] if m["user_id"] == vw)
    assert me["alert_channels"]["list_levels"] == {"alpha": "now"}

    body = as_caller(firm["admin"], org).get("/api/org/access-roster").json()
    assert len(body["alert_recipients"]) == 3


# ---------------------------------------------------------------------------
# The Clerk viewer check fails closed
# ---------------------------------------------------------------------------


async def test_viewer_marker_fails_closed_without_a_key(monkeypatch):
    monkeypatch.delenv("CLERK_SECRET_KEY", raising=False)
    get_settings.cache_clear()
    try:
        assert await REAL_CLERK_VIEWER_MARKER("org_x", "user_x") is True
        assert ("org_x", "user_x") not in org_roles._MARKER_CACHE
    finally:
        get_settings.cache_clear()


async def test_viewer_marker_fails_closed_on_an_error_answer_or_exception(firm, clerk, monkeypatch):
    org, ed = firm["org"], firm["editor"]
    # Clerk answers: an editor with no marker is not a viewer.
    assert await REAL_CLERK_VIEWER_MARKER(org, ed) is False
    org_roles.reset_caches()
    clerk.fail_members = True
    assert await REAL_CLERK_VIEWER_MARKER(org, ed) is True
    assert (org, ed) not in org_roles._MARKER_CACHE
    # An editor with no stored row works as viewer while Clerk cannot say.
    ws = await org_roles.workspace_for({"sub": ed, "org_id": org, "org_role": "org:member"})
    assert ws.role == "viewer"
    clerk.fail_members = False

    def boom(*a, **kw):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "AsyncClient", boom)
    assert await REAL_CLERK_VIEWER_MARKER(org, ed) is True


async def test_a_stored_editor_row_skips_the_clerk_check(firm, clerk):
    org, ed = firm["org"], firm["editor"]
    await _sql("INSERT INTO org_member_roles (org_id, user_id, role) VALUES ($1, $2, 'editor')", org, ed)
    clerk.fail_members = True
    ws = await org_roles.workspace_for({"sub": ed, "org_id": org, "org_role": "org:member"})
    assert ws.role == "editor"
    assert not [c for c in clerk.calls if c[1].endswith("/memberships")]


# ---------------------------------------------------------------------------
# Membership webhooks
# ---------------------------------------------------------------------------


def _sign(secret: str, msg_id: str, ts: str, body: bytes) -> str:
    key = base64.b64decode(secret[len("whsec_"):])
    return "v1," + base64.b64encode(
        hmac.new(key, f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()
    ).decode()


def _post_event(client, secret: str, event: dict):
    body = json.dumps(event).encode()
    ts, mid = str(int(time.time())), f"msg_{_run()}"
    return client.post("/api/clerk/webhooks", content=body, headers={
        "svix-id": mid, "svix-timestamp": ts, "svix-signature": _sign(secret, mid, ts, body)})


def _membership(org: str, uid: str, role: str, meta: dict | None, at_ms: int) -> dict:
    return {"organization": {"id": org}, "role": role, "public_metadata": meta or {},
            "public_user_data": {"user_id": uid, "identifier": f"{uid}@firm.example"},
            "updated_at": at_ms}


async def test_membership_created_stores_editors_and_a_late_removal_is_ignored(endpoint_client, monkeypatch):
    secret = "whsec_" + base64.b64encode(b"s" * 24).decode()
    monkeypatch.setattr(clerk_webhooks, "get_settings",
                        lambda: types.SimpleNamespace(clerk_webhook_secret=secret))
    org, uid = f"org_wh{_run()}", f"user_wh{_run()}"
    now_ms = int(time.time() * 1000)

    r = _post_event(endpoint_client, secret, {
        "type": "organizationMembership.created", "timestamp": now_ms,
        "data": _membership(org, uid, "org:member", None, now_ms)})
    assert r.status_code == 200, r.text
    rows = await _sql("SELECT role FROM org_member_roles WHERE org_id = $1 AND user_id = $2", org, uid)
    assert [x["role"] for x in rows] == ["editor"]

    # A removal from before the member was (re)added arrives late: kept.
    r = _post_event(endpoint_client, secret, {
        "type": "organizationMembership.deleted", "timestamp": now_ms - 60_000,
        "data": _membership(org, uid, "org:member", None, now_ms - 120_000)})
    assert r.json() == {"ok": True, "ignored": "stale"}
    assert await _sql("SELECT 1 FROM org_member_roles WHERE org_id = $1 AND user_id = $2", org, uid)
    # Credentials from the earlier membership are still revoked, up to the removal only.
    jobs = await _sql("SELECT cutoff FROM mcp_revocations WHERE member_org = $1 AND member_user = $2", org, uid)
    assert [round(x["cutoff"].timestamp() * 1000) for x in jobs] == [now_ms - 60_000]

    # A removal after it goes through.
    r = _post_event(endpoint_client, secret, {
        "type": "organizationMembership.deleted", "timestamp": now_ms + 60_000,
        "data": _membership(org, uid, "org:member", None, now_ms)})
    assert r.json() == {"ok": True}
    assert not await _sql("SELECT 1 FROM org_member_roles WHERE org_id = $1 AND user_id = $2", org, uid)


async def test_updated_membership_writes_admin_and_viewer_rows(db):
    org, adm, vw = f"org_wh{_run()}", f"user_a{_run()}", f"user_v{_run()}"
    now_ms = int(time.time() * 1000)
    await clerk_webhooks.sync_app_role(db, org, adm, _membership(org, adm, "org:admin", None, now_ms))
    await clerk_webhooks.sync_app_role(db, org, vw, _membership(org, vw, "org:member",
                                                                {"sg_role": "viewer"}, now_ms))
    await db.commit()
    rows = await _sql("SELECT user_id, role FROM org_member_roles WHERE org_id = $1", org)
    assert {r["user_id"]: r["role"] for r in rows} == {adm: "admin", vw: "viewer"}


# ---------------------------------------------------------------------------
# A demotion whose database write failed is reconciled on retry
# ---------------------------------------------------------------------------


async def test_retried_demotion_reconciles_the_stored_role(as_caller, firm, clerk):
    org, ed = firm["org"], firm["editor"]
    # Clerk took the demotion; the database still says editor.
    clerk.orgs[org]["meta"][ed] = {"sg_role": "viewer"}
    await _sql("INSERT INTO org_member_roles (org_id, user_id, role) VALUES ($1, $2, 'editor')", org, ed)
    ws = await org_roles.workspace_for({"sub": ed, "org_id": org, "org_role": "org:member"})
    assert ws.role == "editor"

    c = as_caller(firm["admin"], org)
    r = c.patch(f"/api/org/members/{ed}/role", json={"role": "viewer"})
    assert r.status_code == 200, r.text
    rows = await _sql("SELECT role FROM org_member_roles WHERE org_id = $1 AND user_id = $2", org, ed)
    assert rows[0]["role"] == "viewer"
    org_roles.reset_caches()
    ws = await org_roles.workspace_for({"sub": ed, "org_id": org, "org_role": "org:member"})
    assert ws.role == "viewer"
    # Nothing more to write on another retry, and Clerk is not written again.
    clerk.calls.clear()
    assert c.patch(f"/api/org/members/{ed}/role", json={"role": "viewer"}).status_code == 200
    assert not [x for x in clerk.calls if x[0] == "PATCH"]


# ---------------------------------------------------------------------------
# Deleting a list drops its viewer grants
# ---------------------------------------------------------------------------


async def test_deleting_a_list_drops_its_viewer_grants(as_caller, firm, clerk):
    org = firm["org"]
    vw = await _make_viewer(clerk, firm)
    lid = f"l{_run()}"
    a = as_caller(firm["admin"], org)
    assert a.put(f"/api/follows/groups/{lid}?scope=org", json={"label": "Doomed", "items": []}).status_code == 200
    await _scope(org, vw, lid, "keep")
    r = a.delete(f"/api/follows/groups/{lid}?scope=org")
    assert r.status_code == 200, r.text
    rows = await _sql("SELECT list_id FROM watch_list_viewer_grants WHERE org_id = $1", org)
    assert [x["list_id"] for x in rows] == ["keep"]
