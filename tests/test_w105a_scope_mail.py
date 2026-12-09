"""Wave 105A security pass, organization mail: a viewer an admin scoped to some
watch lists gets no mail about the others (amendment and agenda alerts via
sources.people_of, the evening digest and its preview, weekly report previews).

Every test runs in dry run; nothing leaves the process. Clerk's roster is a
stub. All names and addresses are synthetic.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from legtrack_platform import org_roles
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.main import app
from legtrack_platform.org_mail import jobs, sources
from tests.test_org_mail import _db, _run, _seed, _settings, _sql
from tests.test_org_mail_agenda import sub
from tests.test_org_mail_evening import BEFORE, EVE, action, build, event, extra_bill


@pytest.fixture
def dry(monkeypatch):
    return _settings(monkeypatch, org_mail_mode="dry_run", org_mail_kill=False)


@pytest.fixture
def as_caller(endpoint_client):
    who: dict = {}

    async def _claims() -> dict:
        return dict(who)

    app.dependency_overrides[get_clerk_claims] = _claims

    def set_caller(sub: str, **extra):
        who.clear()
        who["sub"] = sub
        who.update(extra)
        return endpoint_client

    yield set_caller
    app.dependency_overrides.pop(get_clerk_claims, None)


def _wl(list_id: str) -> sources.WatchList:
    return sources.WatchList(
        owner_key="org:o", list_id=list_id, name=list_id, bills=[], amend_on=True, campuses=[],
        excluded=[], route_def="now", route_people={}, added=[],
    )


def test_people_of_leaves_a_scoped_viewer_off_other_lists():
    owner = sources.Owner(
        key="org:o", org_id="o",
        members=[{"user_id": "v", "email": "v@firm.example", "role": "viewer"},
                 {"user_id": "e", "email": "e@firm.example", "role": "editor"}],
        list_scope={"v": frozenset({"alpha"})},
    )
    assert [p.pid for p in sources.people_of(_wl("alpha"), owner)] == ["u:v", "u:e"]
    assert [p.pid for p in sources.people_of(_wl("beta"), owner)] == ["u:e"]


async def _org_world(monkeypatch, at: datetime = BEFORE) -> dict:
    """An organization with lists alpha (the seed bill) and beta (another bill),
    an event on each, a viewer scoped to alpha and an editor."""
    run = _run()
    seed = await _seed(run)
    org, tk = seed["org"], f"org:{seed['org']}"
    alpha, beta = f"my-a-{run}", f"my-b-{run}"
    beta_bill, beta_key = await extra_bill(seed, "SB7", "An act on a secret client matter")
    for lid, name, bill, key in ((alpha, "Alpha", seed["bill"], seed["key"]),
                                 (beta, "Beta secret", beta_bill, beta_key)):
        await _sql(
            "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) "
            "VALUES ($1,$2,$3,$4::jsonb)",
            tk, lid, name, json.dumps({"v": 1, "list": {"id": lid, "name": name, "bills": [key]}}),
        )
        sid = await sub(tk, lid, bill)
        await event(tk, sid, bill, "action_added", action(f"Do pass {name}"), at)
    viewer, editor = f"viewer_{run}", f"editor_{run}"

    async def members(org_id):
        if org_id != org:
            return [], True
        # Clerk reads the viewer as editor; org_member_roles lowers them.
        return [
            {"user_id": viewer, "name": "Vic", "email": f"vic-{run}@example.com", "role": "editor"},
            {"user_id": editor, "name": "Eli", "email": f"eli-{run}@example.com", "role": "editor"},
        ], True

    monkeypatch.setattr(jobs.sources, "clerk_org_members", members)
    await _sql("INSERT INTO org_member_roles (org_id, user_id, role) VALUES ($1,$2,'viewer')", org, viewer)
    for uid in (viewer, editor):
        # Scoping rows on an editor grant and take away nothing.
        await _sql("INSERT INTO org_member_list_scope (org_id, user_id, scoped) VALUES ($1,$2,true)", org, uid)
        await _sql("INSERT INTO watch_list_viewer_grants (org_id, user_id, list_id) VALUES ($1,$2,$3)",
                   org, uid, alpha)
    return {"seed": seed, "org": org, "tk": tk, "alpha": alpha, "beta": beta,
            "alpha_key": seed["key"], "beta_key": beta_key, "viewer": viewer, "editor": editor}


@pytest.mark.asyncio
async def test_owner_reads_scope_for_viewers_only(dry, monkeypatch):
    w = await _org_world(monkeypatch)
    engine, db = await _db()
    try:
        o = await sources.owner(db, w["tk"])
    finally:
        await db.close()
        await engine.dispose()
    assert o.list_scope == {w["viewer"]: frozenset({w["alpha"]})}
    assert o.reads(w["viewer"], w["alpha"]) and not o.reads(w["viewer"], w["beta"])
    assert o.reads(w["editor"], w["beta"])


@pytest.mark.asyncio
async def test_scoped_viewer_digest_leaves_out_other_lists(dry, monkeypatch):
    w = await _org_world(monkeypatch)
    d = await build(w["tk"], w["viewer"], EVE)
    assert [b.bill_key for b in d.bills] == [w["alpha_key"]]
    assert "secret" not in d.render().text.lower()
    d = await build(w["tk"], w["editor"], EVE)
    assert sorted(b.bill_key for b in d.bills) == sorted([w["alpha_key"], w["beta_key"]])


@pytest.mark.asyncio
async def test_scoped_viewer_digest_preview_leaves_out_other_lists(as_caller, dry, monkeypatch):
    w = await _org_world(monkeypatch, datetime.now(UTC) - timedelta(hours=1))

    async def no_college():
        return None

    monkeypatch.setattr("legtrack_platform.org_mail.evening.college_cached", no_college)
    c = as_caller(w["viewer"], org_id=w["org"], org_role="org:member")
    res = c.get("/api/me/digest/preview", params={"days": 1})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["bills"] == 1 and "secret" not in body["text"].lower()


@pytest.mark.asyncio
async def test_report_bills_keeps_to_the_readers_lists(dry, monkeypatch):
    w = await _org_world(monkeypatch)
    engine, db = await _db()
    try:
        everything, _ = await jobs.report_bills(db, w["tk"], "all")
        assert sorted(everything) == sorted([w["alpha_key"], w["beta_key"]])
        mine, _ = await jobs.report_bills(db, w["tk"], "all", frozenset({w["alpha"]}))
        assert mine == [w["alpha_key"]]
        with pytest.raises(Exception) as exc:
            await jobs.report_bills(db, w["tk"], w["beta"], frozenset({w["alpha"]}))
        assert getattr(exc.value, "status_code", None) == 404
        # Inside a request, the caller's workspace decides.
        ws = org_roles.Workspace(tenant_key=w["tk"], user_id=w["viewer"], org_id=w["org"], role="viewer")
        token = org_roles._REQUEST_WS.set(ws)
        try:
            mine, _ = await jobs.report_bills(db, w["tk"], "all")
            assert mine == [w["alpha_key"]]
        finally:
            org_roles._REQUEST_WS.reset(token)
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_scoped_viewer_report_preview_is_404_for_another_list(as_caller, dry, monkeypatch):
    w = await _org_world(monkeypatch)
    for rid, scope in (("r-alpha", w["alpha"]), ("r-beta", w["beta"]), ("r-all", "all")):
        await _sql(
            "INSERT INTO org_saved_reports (tenant_key, report_id, doc) VALUES ($1,$2,$3::jsonb)",
            w["tk"], rid,
            json.dumps({"kind": "weekly", "scope": scope,
                        "send": {"on": True, "to": ["x@example.com"], "title": rid}}),
        )
    v = as_caller(w["viewer"], org_id=w["org"], org_role="org:member")
    assert v.get("/api/me/org-mail/reports/r-beta/preview").status_code == 404
    res = v.get("/api/me/org-mail/reports/r-all/preview")
    assert res.status_code == 200, res.text
    assert "secret" not in res.json()["text"].lower()
    assert v.get("/api/me/org-mail/reports/r-alpha/preview").status_code == 200
    e = as_caller(w["editor"], org_id=w["org"], org_role="org:member")
    assert e.get("/api/me/org-mail/reports/r-beta/preview").status_code == 200


def test_people_of_still_reaches_everyone_unscoped():
    owner = sources.Owner(key="org:o", org_id="o",
                          members=[{"user_id": "v", "email": "v@firm.example", "role": "viewer"}])
    assert [p.pid for p in sources.people_of(_wl(f"any-{uuid.uuid4().hex[:4]}"), owner)] == ["u:v"]
