"""SEC-022: a viewer or team leader an admin limited to some watch lists reads
only the reports, notes, shares, feedback, alerts and outside reviewers tied to
those lists. watch_list_scope.py holds the policy; api/member_access.py gives
the same answer to sibling services.

Every surface is read as each kind of caller. All names and addresses are
synthetic.
"""

# The fixtures come from test_org_members_admin; tests take them by name.
# ruff: noqa: F811

from __future__ import annotations

import json
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform import org_roles, watch_list_scope
from legtrack_platform.api import calendar, org_ai_policy, org_members, org_review
from legtrack_platform.models import User
from tests.conftest import TEST_DB_URL
from tests.test_org_members_admin import (  # noqa: F401  (fixtures)
    _run,
    _sql,
    as_caller,
    clerk,
    firm,
)

LEADERS = ("viewer", "team_leader")


async def _world(clerk, firm) -> dict:
    """Lists alpha (HB1) and beta (HB2), one of each record on both, a scoped
    viewer and a scoped team leader on alpha, a viewer on every list, a removed
    member, and the admin of another organization."""
    org, run = firm["org"], firm["run"]
    tk = f"org:{org}"
    w = {**firm, "tk": tk, "code": f"T{run}".upper(), "scoped": {}, "bills": {}, "ids": {}}
    for kind, stored, clerk_meta in (
        ("viewer", "viewer", {"sg_role": "viewer"}),
        # Recorded only in org_member_roles: Clerk says plain member.
        ("team_leader", "team_leader", {}),
    ):
        uid = f"user_{kind.replace('_', '')}{run}"
        clerk.add_user(uid, "Sam", kind.title(), f"{kind}.{run}@firm.example")
        clerk.join(org, uid, "org:member")
        clerk.orgs[org]["meta"][uid] = clerk_meta
        await _sql("INSERT INTO org_member_roles (org_id, user_id, role) VALUES ($1,$2,$3)", org, uid, stored)
        await _sql("INSERT INTO org_member_list_scope (org_id, user_id, scoped) VALUES ($1,$2,true)", org, uid)
        await _sql("INSERT INTO watch_list_viewer_grants (org_id, user_id, list_id) VALUES ($1,$2,'alpha')", org, uid)
        w["scoped"][kind] = uid
    # `firm["viewer"]` holds Clerk's own viewer role and no scope row: every list.
    w["removed"] = f"user_removed{run}"
    clerk.add_user(w["removed"], "Rae", "Removed", f"rae.{run}@firm.example")
    w["other_org"], w["other_admin"] = f"org_x{run}", f"user_other{run}"
    clerk.add_org(w["other_org"])
    clerk.add_user(w["other_admin"], "Oz", "Other", f"oz.{run}@other.example")
    clerk.join(w["other_org"], w["other_admin"], "org:admin")

    sid = uuid.uuid4()
    await _sql("INSERT INTO sessions (id, jurisdiction, code, year, session_type, name) "
               "VALUES ($1,'AR',$2,2027,'regular','Test Session')", sid, w["code"])
    sender = uuid.uuid4()
    await _sql("INSERT INTO users (id, clerk_user_id, email) VALUES ($1,$2,$3)",
               sender, firm["editor"], f"eli.{run}@firm.example")
    for n, lid in ((1, "alpha"), (2, "beta")):
        bill, key = uuid.uuid4(), f"{w['code']}:HB{n}"
        w["bills"][lid] = key
        await _sql("INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
                   "VALUES ($1,$2,$3,'H','B',$4,'Test bill')", bill, sid, f"HB{n}", n)
        await _sql("INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) "
                   "VALUES ($1,$2,$2,$3::jsonb)", tk, lid, json.dumps({"list": {"bills": [f"bill:{key}"]}}))
        req, rec = uuid.uuid4(), uuid.uuid4()
        await _sql("INSERT INTO review_requests (id, sender_user_id, sender_tenant_key, sender_name, bill_id) "
                   "VALUES ($1,$2,$3,'Eli Editor',$4)", req, sender, tk, bill)
        await _sql("INSERT INTO review_recipients (id, request_id, token_hash, email, name, status, expires_at) "
                   "VALUES ($1,$2,$3,$4,$5,'active',$6)", rec, req, secrets.token_hex(16),
                   f"{lid}.{run}@guest.example", f"Guest {lid}", datetime.now(UTC) + timedelta(days=5))
        await _sql("INSERT INTO review_comments (id, request_id, recipient_id, anchor_kind, body) "
                   "VALUES ($1,$2,$3,'bill',$4)", uuid.uuid4(), req, rec, f"Comment {lid}")
        await _sql("INSERT INTO org_shares (id, tenant_key, sender_user_id, recipient_email, ref, note) "
                   "VALUES ($1,$2,$3,'x@firm.example',$4,$5)",
                   uuid.uuid4(), tk, firm["editor"], f"bill:{key}", f"Share {lid}")
        await _sql("INSERT INTO org_experts (tenant_key, expert_id, doc, created_by, updated_by) "
                   "VALUES ($1,$2,$3::jsonb,$4,$4)", tk, f"x-{lid}",
                   json.dumps({"name": f"Guest {lid}", "email": f"{lid.title()}.{run}@guest.example"}),
                   firm["editor"])
        await _sql("INSERT INTO org_feedback_requests (tenant_key, request_id, doc) VALUES ($1,$2,$3::jsonb)",
                   tk, f"f-{lid}", json.dumps({"key": key}))
        await _sql("INSERT INTO org_public_trackers (tenant_key, org_slug, slug, organization_name, title, "
                   "watch_list_id) VALUES ($1,$2,$3,'Firm','T',$3)", tk, f"o{run}", lid)
    await _sql("INSERT INTO org_shares (id, tenant_key, sender_user_id, recipient_email, ref, note) "
               "VALUES ($1,$2,$3,'x@firm.example','hearing:123','Share hearing')", uuid.uuid4(), tk, firm["editor"])
    await _sql("INSERT INTO tenant_watch_settings (tenant_key, notify_emails) VALUES ($1,$2::jsonb)",
               tk, json.dumps([f"desk.{run}@outside.example"]))
    for scope in ("alpha", "beta", "all", "every", "client:c1", "deleted-list"):
        rid = uuid.uuid4()
        w["ids"][scope] = str(rid)
        await _sql("INSERT INTO org_reports (id, tenant_key, scope_key, title, sections, status, revision, "
                   "created_by, updated_by) VALUES ($1,$2,$3,$3,$4::jsonb,'draft',1,$5,$5)",
                   rid, tk, scope, json.dumps([{"heading": "H", "text": "T"}]), firm["admin"])
        await _sql("INSERT INTO org_saved_reports (tenant_key, report_id, doc) VALUES ($1,$2,$3::jsonb)",
                   tk, f"s-{scope.replace(':', '-')}", json.dumps({"kind": "weekly", "scope": scope}))
    for nid, lid, scope in (
        ("n-general", "alpha", None), ("n-alpha", "alpha", "alpha"), ("n-client", "alpha", "client:c1"),
        ("n-beta-general", "beta", None), ("n-beta", "alpha", "beta"),
    ):
        await _sql("INSERT INTO org_bill_notes (tenant_key, note_id, bill_ref, author_id, author_name, "
                   "visibility, body, scope) VALUES ($1,$2,$3,$4,'Ada','organization',$2,$5)",
                   tk, nid, w["bills"][lid], firm["admin"], scope)
    return w


def _reads(c, w: dict) -> dict:
    """What the caller sees on every surface, by the list each record belongs to."""

    def get(path: str, **params):
        r = c.get(path, params=params)
        return r.json() if r.status_code == 200 else None

    ws = get("/api/org/workspace") or {}
    roster = get("/api/org/access-roster") or {}
    shares = get("/api/org/shares") or {}
    alerts = get("/api/me/alerts") or []
    return {
        "reports": {r["scope"] for r in (get("/api/org/reports") or {}).get("reports", [])},
        "saved": {r["id"].removeprefix("s-") for r in ws.get("reports", [])},
        "saved_items": {r["id"].removeprefix("s-")
                        for r in (get("/api/org/saved-reports") or {}).get("items", [])},
        "notes": {n["id"] for n in ws.get("notes", [])},
        "experts": {e["doc"]["name"] for e in ws.get("experts", [])},
        "feedback": {f["id"] for f in ws.get("feedback_requests", [])},
        "shares": {s["note"] for s in shares.get("shares", [])},
        "guests": {g["name"] for g in roster.get("guest_reviewers", [])},
        "recipients": {r["email"].split(".")[0] for r in roster.get("alert_recipients", [])},
        "comments": {a["payload"]["snippet"] for a in alerts if a["event_type"] == "review_comment"},
        "trackers": {t["slug"] for t in (get("/api/org/public-trackers") or {}).get("trackers", [])},
        "previews": {s for s in ("alpha", "beta", "all", "client-c1")
                     if get(f"/api/me/org-mail/reports/s-{s}/preview") is not None},
        "opened": {s for s, rid in w["ids"].items() if get(f"/api/org/reports/{rid}") is not None},
    }


SCOPES = {"alpha", "beta", "all", "every", "client:c1", "deleted-list"}
SAVED = {s.replace(":", "-") for s in SCOPES}
EVERYTHING = {
    "reports": SCOPES,
    "saved": SAVED,
    "saved_items": SAVED,
    "notes": {"n-general", "n-alpha", "n-client", "n-beta-general", "n-beta"},
    "experts": {"Guest alpha", "Guest beta"},
    "feedback": {"f-alpha", "f-beta"},
    "shares": {"Share alpha", "Share beta", "Share hearing"},
    "guests": {"Guest alpha", "Guest beta"},
    "recipients": {"desk"},
    "comments": {"Comment alpha", "Comment beta"},
    "trackers": {"alpha", "beta"},
    "previews": {"alpha", "beta", "all", "client-c1"},
    "opened": SCOPES,
}
ALPHA_ONLY = {
    "reports": {"alpha"},
    "saved": {"alpha"},
    "saved_items": {"alpha"},
    "notes": {"n-general", "n-alpha"},
    "experts": {"Guest alpha"},
    "feedback": {"f-alpha"},
    "shares": {"Share alpha"},
    "guests": {"Guest alpha"},
    "recipients": set(),
    "comments": {"Comment alpha"},
    "trackers": {"alpha"},
    "previews": {"alpha"},
    "opened": {"alpha"},
}
NOTHING = {k: set() for k in EVERYTHING}


async def test_each_caller_reads_only_what_they_were_given(as_caller, firm, clerk):
    w = await _world(clerk, firm)
    org = w["org"]
    # Nobody loses anything they had without a list scope.
    assert _reads(as_caller(w["admin"], org), w) == EVERYTHING
    assert _reads(as_caller(w["editor"], org, "org:member"), w) == EVERYTHING
    assert _reads(as_caller(w["viewer"], org, "org:viewer"), w) == EVERYTHING
    for kind in LEADERS:
        assert _reads(as_caller(w["scoped"][kind], org, "org:member"), w) == ALPHA_ONLY, kind
    # A removed member: Clerk no longer lists them and the token names no role.
    assert _reads(as_caller(w["removed"], org, None), w) == NOTHING
    assert _reads(as_caller(w["other_admin"], w["other_org"]), w) == NOTHING


@pytest.mark.parametrize("kind", LEADERS)
@pytest.mark.parametrize("remembered", (False, True), ids=("fresh", "remembered"))
async def test_a_limited_person_who_is_removed_reads_no_more_than_before(
    as_caller, firm, clerk, monkeypatch, kind, remembered
):
    """Removing a member deletes their role and list limits. Their session token
    still says org:member until it expires, which must not read as an editor."""
    w = await _world(clerk, firm)
    org, uid = w["org"], w["scoped"][kind]
    if kind == "viewer":  # Marked as a viewer in Clerk only.
        await _sql("DELETE FROM org_member_roles WHERE org_id = $1 AND user_id = $2", org, uid)
    assert _reads(as_caller(uid, org, "org:member"), w) == ALPHA_ONLY
    if remembered:
        # The admin's request reaches another web process, so this one still
        # remembers the person's role.
        monkeypatch.setattr(org_members, "forget_member", lambda *_: None)
    assert as_caller(w["admin"], org).delete(f"/api/org/members/{uid}").status_code == 200
    c = as_caller(uid, org, "org:member")
    assert _reads(c, w) == NOTHING
    assert c.delete("/api/org/saved-reports/s-beta").status_code == 403
    note = {"bill_ref": w["bills"]["beta"], "body": "New", "visibility": "organization"}
    assert c.put("/api/org/notes/n-left", json=note).status_code == 403
    # Nobody else changes: a viewer with no stored rows still reads every list,
    # and keeps doing so when Clerk cannot be asked.
    assert _reads(as_caller(w["viewer"], org, "org:viewer"), w) == EVERYTHING
    clerk.fail_members = True
    assert _reads(as_caller(w["viewer"], org, "org:viewer"), w) == EVERYTHING


DESK_WRITES = (
    ("PUT", "/bills/2027R/HB2/review", {"status": "reviewed"}),
    ("PUT", "/bills/2027R/HB2/markup", {"done": True}),
    ("POST", "/bills/2027R/HB2/annotations",
     {"docId": "d1", "start": [0, 0], "end": [0, 4], "quote": "Test", "comment": "New"}),
    ("DELETE", f"/bills/2027R/HB2/annotations/{uuid.uuid4()}", None),
    ("POST", "/routing-rules", {"match_type": "keyword", "match_value": "tax", "target_type": "section",
                                "target_value": "tax"}),
    ("DELETE", f"/routing-rules/{uuid.uuid4()}", None),
    ("PUT", "/sections", {"sections": []}),
)
DESK_READS = ("", "/queue?digit=2", "/sections/tax/report", "/members",
              "/actions?start=2027-01-01&end=2027-01-08")


def _desk(c) -> tuple[dict[str, int], dict[str, int]]:
    base = "/api/org/review"
    reads = {p: c.get(base + p).status_code for p in DESK_READS}
    return reads, {f"{m} {p}": c.request(m, base + p, json=b).status_code for m, p, b in DESK_WRITES}


@pytest.mark.parametrize("kind", ("stored", "clerk_marked", "team_leader"))
@pytest.mark.parametrize("remembered", (False, True), ids=("fresh", "remembered"))
async def test_the_review_desk_refuses_a_limited_person_who_was_removed(
    as_caller, firm, clerk, monkeypatch, kind, remembered
):
    w = await _world(clerk, firm)
    org, uid = w["org"], w["scoped"]["team_leader" if kind == "team_leader" else "viewer"]
    if kind == "clerk_marked":
        await _sql("DELETE FROM org_member_roles WHERE org_id = $1 AND user_id = $2", org, uid)
    admin = as_caller(w["admin"], org)
    assert admin.put("/api/org/review/sections", json={"sections": [{"id": "tax", "name": "Tax"}]}).status_code == 200
    assert admin.put("/api/org/review/bills/2027R/HB2/position", json={"position": "oppose", "basis": "Test"}).status_code == 200
    before = as_caller(uid, org, "org:member").get("/api/org/review")
    assert before.status_code == 200 and before.json()["bills"] == {}  # HB2 is on no list of theirs.
    if remembered:
        monkeypatch.setattr(org_members, "forget_member", lambda *_: None)
    assert as_caller(w["admin"], org).delete(f"/api/org/members/{uid}").status_code == 200

    for role in ("org:member", None):  # The old token, and one that names no role.
        reads, writes = _desk(as_caller(uid, org, role))
        assert set(reads.values()) == {403}, reads
        assert set(writes.values()) == {403}, writes
    r = as_caller(uid, org, "org:member").get("/api/org/review")
    assert r.json()["detail"]["code"] == "org_membership_required"
    assert not await _sql("SELECT 1 FROM org_review_entries WHERE org_id = $1 AND user_id = $2", org, uid)
    # Everyone still in the organization keeps the desk.
    assert set(as_caller(w["admin"], org).get("/api/org/review").json()["bills"]) == {"2027R:HB2"}
    for person, token in ((w["editor"], "org:member"), (w["viewer"], "org:viewer")):
        assert set(as_caller(person, org, token).get("/api/org/review").json()["bills"]) == {"2027R:HB2"}


async def test_the_review_desk_keeps_members_when_clerk_is_down(as_caller, firm, clerk):
    w = await _world(clerk, firm)
    org = w["org"]
    admin = as_caller(w["admin"], org)
    assert admin.put("/api/org/review/bills/2027R/HB2/position", json={"position": "oppose", "basis": "Test"}).status_code == 200
    clerk.fail_members = True
    org_roles.reset_caches()
    org_review.reset_member_cache()

    def desk(uid: str, token: str | None) -> tuple[int, set, int]:
        c = as_caller(uid, org, token)
        r = c.get("/api/org/review")
        write = c.put("/api/org/review/bills/2027R/HB2/review", json={"status": "reviewed"})
        return r.status_code, set(r.json()["bills"]), write.status_code

    assert desk(w["admin"], "org:admin") == (200, {"2027R:HB2"}, 200)
    # They read, and write nothing until Clerk confirms them.
    assert desk(w["scoped"]["viewer"], "org:member") == (200, set(), 403)
    # No role from the token or Clerk: the desk opens empty, as before.
    assert desk(w["viewer"], None) == (200, set(), 403)


async def test_the_calendar_drops_an_organization_the_reader_left(as_caller, firm, clerk):
    """The calendar took a missing list limit for no limit, so a limited person
    who was removed could bind their feed to every list with their old token."""
    w = await _world(clerk, firm)
    org, uid = w["org"], w["scoped"]["viewer"]
    for lid in ("alpha", "beta"):
        await _sql("INSERT INTO tenant_watch_subscriptions (id, tenant_key, item_type, jurisdiction, bill_id, "
                   "watchlist_id) SELECT $1, $2, 'bill', 'AR', b.id, $3 FROM bills b "
                   "JOIN sessions s ON s.id = b.session_id WHERE s.code = $4 AND b.bill_id = $5",
                   uuid.uuid4(), w["tk"], lid, w["code"], w["bills"][lid].split(":")[1])

    async def followed(user_id: str) -> int:
        engine = create_async_engine(TEST_DB_URL)
        try:
            async with async_sessionmaker(engine)() as db:
                user = User(clerk_user_id=user_id, email=None)
                return len(await calendar._org_watch_subscriptions(db, user, org))
        finally:
            await engine.dispose()

    assert await followed(uid) == 1
    assert as_caller(w["admin"], org).delete(f"/api/org/members/{uid}").status_code == 200
    assert await followed(uid) == 0
    assert await followed(w["editor"]) == 2 and await followed(w["viewer"]) == 2
    clerk.fail_members = True
    assert await followed(w["editor"]) == 2


async def test_an_answer_about_someone_else_removes_nobody(firm, clerk, monkeypatch):
    """If Clerk ignored the user_id filter, its first member would come back."""
    real = clerk._membership
    monkeypatch.setattr(clerk, "_membership", lambda org, _uid: real(org, firm["admin"]))
    assert await org_roles.has_left(firm["org"], firm["editor"]) is False
    assert await org_roles.clerk_viewer_marker(firm["org"], firm["editor"]) is True
    monkeypatch.setattr(clerk, "_membership", real)
    assert await org_roles.has_left(firm["org"], firm["editor"]) is False
    assert await org_roles.has_left(firm["org"], f"user_gone{firm['run']}") is True


async def test_clerk_outage_closes_viewers_and_keeps_admins(as_caller, firm, clerk):
    w = await _world(clerk, firm)
    clerk.fail_members = True
    org_roles.reset_caches()
    assert _reads(as_caller(w["admin"], w["org"]), w) == EVERYTHING
    # The grant is read from our own database, so the scope still holds.
    assert _reads(as_caller(w["scoped"]["viewer"], w["org"], "org:member"), w) == ALPHA_ONLY
    # No role in the token and none from Clerk: nothing opens.
    assert _reads(as_caller(w["viewer"], w["org"], None), w) == NOTHING


@pytest.mark.parametrize("kind", LEADERS)
async def test_scoped_caller_note_and_share_edges(as_caller, firm, clerk, kind):
    w = await _world(clerk, firm)
    org, uid = w["org"], w["scoped"][kind]
    alpha, beta = w["bills"]["alpha"], w["bills"]["beta"]
    # Their own general note on a bill since taken off their list, their own note
    # for a list they lost (gone with the list), and a share sent to them.
    for nid, scope in (("n-own", None), ("n-own-beta", "beta")):
        await _sql("INSERT INTO org_bill_notes (tenant_key, note_id, bill_ref, author_id, visibility, body, scope) "
                   "VALUES ($1,$2,$3,$4,'organization','Mine',$5)", w["tk"], nid, beta, uid, scope)
    await _sql("INSERT INTO org_shares (id, tenant_key, sender_user_id, recipient_email, recipient_user_id, ref, note) "
               "VALUES ($1,$2,$3,'me@firm.example',$4,$5,'Share to me')",
               uuid.uuid4(), w["tk"], w["editor"], uid, f"bill:{beta}")
    c = as_caller(uid, org, "org:member")
    got = _reads(c, w)
    assert got["notes"] == ALPHA_ONLY["notes"] | {"n-own"}
    assert got["shares"] == {"Share alpha", "Share to me"}
    # The share feed for one bill follows the same rule.
    assert c.get("/api/org/shares", params={"ref": f"bill:{alpha}"}).json()["shares"]
    assert [s["note"] for s in c.get("/api/org/shares", params={"ref": f"bill:{beta}"}).json()["shares"]] == [
        "Share to me"]

    def put(note_id: str, **body) -> int:
        doc = {"bill_ref": alpha, "body": "New", "visibility": "organization", **body}
        return c.put(f"/api/org/notes/{note_id}", json=doc).status_code

    # General notes on their bills still work; a client or another list does not.
    assert put("n-new") == 200
    assert put("n-new2", scope="alpha") == 200
    assert put("n-new3", scope="client:c1") == 403
    assert put("n-new4", scope="beta") == 403
    # Notes they cannot read do not exist for them.
    assert put("n-client") == 404 and put("n-beta") == 404 and put("n-beta-general") == 404
    assert c.delete("/api/org/notes/n-client").status_code == 404
    assert c.delete("/api/org/notes/n-beta-general").status_code == 404
    assert put("n-own-beta") == 404 and c.delete("/api/org/notes/n-own-beta").status_code == 404

    def notes(scope: str):
        r = c.get("/api/org/report-notes", params={"scope": scope})
        return {n["id"] for n in r.json()["notes"]} if r.status_code == 200 else r.status_code

    assert notes("all") == {"n-general", "n-new"}
    assert notes("client:c1") == 404 and notes("beta") == 404
    for scope in ("beta", "all", "client:c1"):
        assert c.get("/api/org/reports", params={"scope": scope}).status_code == 404
        assert c.get(f"/api/org/reports/{w['ids'][scope]}/export", params={"format": "text"}).status_code == 404


async def test_report_history_limit_counts_only_readable_reports(as_caller, firm, clerk):
    w = await _world(clerk, firm)
    for _ in range(105):
        await _sql("INSERT INTO org_reports (id, tenant_key, scope_key, title, sections, status, revision, "
                   "created_by, updated_by) VALUES ($1,$2,'beta','B','[]'::jsonb,'draft',1,$3,$3)",
                   uuid.uuid4(), w["tk"], w["admin"])
    c = as_caller(w["scoped"]["viewer"], w["org"], "org:member")
    assert [r["scope"] for r in c.get("/api/org/reports").json()["reports"]] == ["alpha"]


async def test_live_bill_pings_stop_at_the_callers_bills(as_caller, firm, clerk):
    w = await _world(clerk, firm)
    for uid in (w["admin"], *w["scoped"].values()):
        for lid in ("alpha", "beta"):
            await _sql("INSERT INTO hearing_live_pings (tenant_key, user_id, hearing_key, bill_key, source, "
                       "channels_sent) VALUES ($1,$2,'h1',$3,'transcript','[\"in_app\"]')",
                       w["tk"], uid, w["bills"][lid])

    def pinged(uid: str, role: str) -> set[str]:
        body = as_caller(uid, w["org"], role).get("/api/hearing-coverage").json()
        return {p["bill_key"] for p in body["recent_pings"]}

    assert pinged(w["admin"], "org:admin") == set(w["bills"].values())
    for uid in w["scoped"].values():
        assert pinged(uid, "org:member") == {w["bills"]["alpha"]}


async def test_a_granted_client_opens_that_client_only(as_caller, firm, clerk):
    w = await _world(clerk, firm)
    uid = w["scoped"]["viewer"]
    await _sql("INSERT INTO watch_list_viewer_grants (org_id, user_id, list_id) VALUES ($1,$2,'c1')", w["org"], uid)
    got = _reads(as_caller(uid, w["org"], "org:member"), w)
    assert got["reports"] == {"alpha", "client:c1"} and "n-client" in got["notes"]


async def test_the_policy_switches_loosen_every_surface(as_caller, firm, clerk, monkeypatch):
    """Two constants in watch_list_scope.py are the whole policy."""
    w = await _world(clerk, firm)
    c = as_caller(w["scoped"]["viewer"], w["org"], "org:member")
    monkeypatch.setattr(watch_list_scope, "SCOPED_READS_CLIENTS", True)
    got = _reads(c, w)
    assert got["reports"] == got["opened"] == {"alpha", "client:c1"}
    assert got["notes"] == {"n-general", "n-alpha", "n-client"}
    monkeypatch.setattr(watch_list_scope, "SCOPED_READS_GENERAL", True)
    got = _reads(c, w)
    assert got["reports"] == {"alpha", "client:c1", "all", "every"} and got["recipients"] == {"desk"}
    # Another list stays shut whatever the switches say.
    assert not {"beta", "deleted-list"} & got["reports"]


# ---------------------------------------------------------------------------
# GET /api/service/orgs/{org}/members/{user}/access
# ---------------------------------------------------------------------------


@pytest.fixture
def service_read(endpoint_client, monkeypatch):
    token = secrets.token_hex(20)
    monkeypatch.setattr(org_ai_policy.get_settings(), "org_ai_policy_service_token", token)

    def read(org: str, user: str, presented: str = token):
        # The FakeClerk fixture may have rebuilt the settings since.
        monkeypatch.setattr(org_ai_policy.get_settings(), "org_ai_policy_service_token", token)
        return endpoint_client.get(
            f"/api/service/orgs/{org}/members/{user}/access",
            headers={"x-stategov-service-token": presented},
        )

    return read


async def test_member_access_for_other_services(service_read, firm, clerk, monkeypatch):
    w = await _world(clerk, firm)
    org = w["org"]
    full = {"restricted": False, "scoped": False, "list_ids": [], "bills": [], "all_clients": True}
    shut = {"restricted": False, "role": None, "scoped": True, "list_ids": [], "bills": [], "all_clients": False}

    r = service_read(org, w["admin"])
    assert r.headers["cache-control"] == "private, no-store"
    assert r.json() == {**full, "role": "admin"}
    assert service_read(org, w["editor"]).json() == {**full, "role": "editor"}
    assert service_read(org, w["viewer"]).json() == {**full, "role": "viewer"}
    for uid in w["scoped"].values():
        assert service_read(org, uid).json() == {
            "restricted": False, "role": "viewer", "scoped": True, "list_ids": ["alpha"],
            "bills": [w["bills"]["alpha"]], "all_clients": False,
        }
    # Removed, another organization's admin, and a restricted member.
    assert service_read(org, w["removed"]).json() == shut
    assert service_read(org, w["other_admin"]).json() == shut
    await _sql("INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id) VALUES ($1,$2)", org, w["editor"])
    assert service_read(org, w["editor"]).json() == {**shut, "restricted": True}

    assert service_read(org, w["admin"], "x" * 40).status_code == 401
    assert service_read("nope", w["admin"]).status_code == 422
    monkeypatch.setattr(watch_list_scope, "SCOPED_READS_CLIENTS", True)
    assert service_read(org, w["scoped"]["viewer"]).json()["all_clients"] is True
    # Clerk down: the role is unconfirmed, never guessed.
    clerk.fail_members = True
    assert service_read(org, w["admin"]).json() == shut
