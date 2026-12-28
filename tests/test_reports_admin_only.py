"""Reports kept with the admins (report_access.py, org_ai_settings.reports_admin_only).

Every way a report or a note can leave an organization is called directly as an
admin, an editor and a team leader, with the setting off and on. The people,
organizations and bills are made up. Mail runs in dry run or against a fake
Resend, and Clerk's roster is a stub.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import pytest
from fastapi.routing import APIRoute

from legtrack_platform import org_ai_settings
from legtrack_platform.api import org_review, org_shares
from legtrack_platform.main import app
from legtrack_platform.org_mail import jobs
from legtrack_platform.report_access import require_report_access
from tests.test_report_snapshots_shares import (  # noqa: F401  (fixtures)
    FRI_430,
    _bills,
    _db,
    _list_notice_now,
    _run,
    _seed,
    _snapshots,
    _sql,
    as_caller,
    dry,
    live,
    roster,
)

URL = "/api/org/settings"
ADMIN, EDITOR, LEADER = "org:admin", "org:member", "org:viewer"
MEMBERS = [EDITOR, LEADER]


@pytest.fixture
async def desk(as_caller, dry, roster, monkeypatch):  # noqa: F811
    """A made-up organization with an admin, an editor and a team leader, one
    saved weekly report and a note. `desk.sign_in(role)` returns the client."""
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    run = seed["run"]
    who = {
        ADMIN: (seed["owner"], "Avery Admin", seed["owner_email"], "admin"),
        EDITOR: (f"user_editor_{run}", "Ellis Editor", f"ellis-{run}@example.edu", "editor"),
        LEADER: (f"user_leader_{run}", "Lane Leader", f"lane-{run}@example.edu", "viewer"),
    }
    people = [
        {"user_id": uid, "name": name, "email": email, "role": role}
        for uid, name, email, role in who.values()
    ]
    roster[seed["org"]] = people

    async def members(_org):
        return [
            {"userId": uid, "name": name, "role": token}
            for token, (uid, name, _e, _r) in who.items()
        ]

    monkeypatch.setattr(org_review, "clerk_members", members)

    class Desk:
        pass

    d = Desk()
    d.seed, d.who, d.people = seed, who, people
    d.sign_in = lambda role: as_caller(who[role][0], seed["org"], role)

    def turn(on: bool):
        r = d.sign_in(ADMIN).patch(URL, json={"reports_admin_only": on})
        assert r.status_code == 200, r.text
        assert r.json()["reports_admin_only"] is on

    d.turn = turn
    return d


def _exits(seed: dict) -> list[tuple[str, str, dict | None]]:
    """Every request that makes, opens, exports, emails or schedules a report,
    or sends a bill to someone outside."""
    rid, day = seed["report"], "2027-01-20"
    none = "00000000-0000-0000-0000-000000000000"
    return [
        ("GET", "/api/org/reports", None),
        ("POST", "/api/org/reports", {}),
        ("GET", f"/api/org/reports/{none}", None),
        ("PUT", f"/api/org/reports/{none}", {}),
        ("GET", f"/api/org/reports/{none}/export?format=docx", None),
        ("GET", f"/api/org/reports/{none}/export?format=csv", None),
        ("GET", "/api/org/report-notes", None),
        ("GET", "/api/org/report-sponsors", None),
        ("GET", "/api/org/report-template", None),
        ("GET", "/api/org/email-layout", None),
        ("GET", f"/api/org/reports/{none}/constant-contact", None),
        ("POST", f"/api/org/reports/{none}/constant-contact", {}),
        ("GET", "/api/org/saved-reports", None),
        ("PUT", f"/api/org/saved-reports/{rid}", {"doc": {"title": "Mine"}}),
        ("DELETE", f"/api/org/saved-reports/{rid}", None),
        ("POST", "/api/org/saved-reports/edition", {"list_id": seed["list"], "title": "Mine"}),
        ("GET", f"/api/org/review/actions?start={day}&end={day}", None),
        ("GET", "/api/org/review/sections/tax/report", None),
        ("GET", f"/api/me/org-mail/reports/{rid}/preview", None),
        (
            "POST",
            f"/api/me/org-mail/reports/{rid}/send",
            {"recipients": [{"email": "press@example.com"}], "bills": _bills(seed)},
        ),
        ("POST", f"/api/me/org-mail/reports/{rid}/links/revoke", None),
        (
            "POST",
            "/api/reviews",
            {
                "bill_id": seed["hb"],
                "session_code": seed["code"],
                "recipients": [{"email": "press@example.com"}],
                "question": "Our section opposes this.",
            },
        ),
    ]


def _held(r) -> bool:
    detail = r.json().get("detail") if r.status_code == 403 else None
    return isinstance(detail, dict) and detail.get("code") == "reports_admin_only"


# ---------------------------------------------------------------------------
# The setting
# ---------------------------------------------------------------------------


async def test_only_an_admin_changes_it_and_the_change_is_logged(desk):
    for role in MEMBERS:
        c = desk.sign_in(role)
        assert c.get(URL).json()["reports_admin_only"] is False
        assert c.patch(URL, json={"reports_admin_only": True}).status_code == 403
        assert c.get(URL).json()["reports_admin_only"] is False
    desk.turn(True)
    desk.turn(True)  # no second event
    for role in MEMBERS:
        c = desk.sign_in(role)
        # The app reads it here to know what to show.
        assert c.get("/api/me").json()["org"]["settings"]["reports_admin_only"] is True
        assert c.patch(URL, json={"reports_admin_only": False}).status_code == 403
    rows = await _sql(
        "SELECT action, detail FROM org_audit_events WHERE tenant_key = $1 AND action LIKE 'org.settings%'",
        desk.seed["tk"],
    )
    assert [r["action"] for r in rows] == ["org.settings.reports_updated"]
    detail = json.loads(rows[0]["detail"])
    assert detail["before"] == {"reports_admin_only": False}
    assert detail["after"] == {"reports_admin_only": True}


async def test_an_ai_change_leaves_it_alone(desk):
    desk.turn(True)
    c = desk.sign_in(ADMIN)
    assert c.patch(URL, json={"ai_summaries_enabled": False}).json() == {
        "ai_summaries_enabled": False,
        "ai_connectors_enabled": True,
        "reports_admin_only": True,
    }


# ---------------------------------------------------------------------------
# Direct calls to every exit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", MEMBERS)
async def test_a_member_is_refused_at_every_exit(desk, live, role):  # noqa: F811
    desk.turn(True)
    c = desk.sign_in(role)
    for method, path, body in _exits(desk.seed):
        r = c.request(method, path, json=body)
        assert _held(r), (method, path, r.status_code, r.text[:200])
        assert r.headers["cache-control"] == "private, no-store", path
    assert live.sent == []
    assert await _snapshots(desk.seed["tk"], desk.seed["report"]) == []
    [row] = await _sql(
        "SELECT title, updated_by FROM org_saved_reports WHERE tenant_key = $1", desk.seed["tk"]
    )
    assert (row["title"], row["updated_by"]) == ("Higher education weekly", desk.seed["owner"])
    assert await _sql("SELECT 1 FROM review_requests WHERE sender_tenant_key = $1", desk.seed["tk"]) == []


@pytest.mark.parametrize(
    ("role", "on"), [(ADMIN, True), (ADMIN, False), (EDITOR, False), (LEADER, False)]
)
async def test_nobody_else_is_refused(desk, role, on):
    """An admin is never held back, and with the setting off nobody is."""
    if on:
        desk.turn(True)
    c = desk.sign_in(role)
    for method, path, body in _exits(desk.seed):
        r = c.request(method, path, json=body)
        assert not _held(r), (method, path, r.text[:200])


async def test_an_admin_still_reads_exports_and_emails_reports(desk, live):  # noqa: F811
    desk.turn(True)
    c = desk.sign_in(ADMIN)
    rid = desk.seed["report"]
    assert [x["id"] for x in c.get("/api/org/saved-reports").json()["items"]] == [rid]
    assert rid in json.dumps(c.get("/api/org/workspace").json()["reports"])
    r = c.post(
        f"/api/me/org-mail/reports/{rid}/send",
        json={"recipients": [{"email": "board@example.edu"}], "bills": _bills(desk.seed)},
    )
    assert r.status_code == 200 and r.json()["sent_count"] == 1
    assert len(live.sent) == 1


async def test_turning_it_off_gives_reports_back(desk):
    desk.turn(True)
    assert _held(desk.sign_in(EDITOR).get("/api/org/saved-reports"))
    desk.turn(False)
    assert desk.sign_in(EDITOR).get("/api/org/saved-reports").status_code == 200


async def test_another_organization_and_a_personal_account_are_untouched(desk, as_caller):  # noqa: F811
    desk.turn(True)
    uid = desk.who[EDITOR][0]
    assert as_caller(uid, f"org_else_{desk.seed['run']}", EDITOR).get(
        "/api/org/saved-reports"
    ).status_code == 200
    assert not _held(as_caller(uid).post("/api/reviews", json={}))


async def test_a_role_that_only_says_admin_in_the_token_of_another_org_does_not_carry(
    desk, as_caller  # noqa: F811
):
    """An admin elsewhere, signed in to this organization as an editor, is held."""
    desk.turn(True)
    uid = desk.who[EDITOR][0]
    assert as_caller(uid, f"org_else_{desk.seed['run']}", ADMIN).get(
        "/api/org/saved-reports"
    ).status_code == 200
    assert _held(as_caller(uid, desk.seed["org"], EDITOR).get("/api/org/saved-reports"))


# ---------------------------------------------------------------------------
# Side doors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", MEMBERS)
async def test_the_workspace_read_leaves_reports_out(desk, role):
    c = desk.sign_in(role)
    assert c.get("/api/org/workspace").json()["reports"]
    desk.turn(True)
    body = desk.sign_in(role).get("/api/org/workspace").json()
    assert body["reports"] == []
    assert desk.seed["report"] not in json.dumps(body)


async def test_an_import_cannot_plant_a_report(desk):
    desk.turn(True)
    doc = {"id": "rpt-planted", "kind": "weekly", "scope": desk.seed["list"]}
    c = desk.sign_in(EDITOR)
    r = c.post("/api/org/workspace/import", json={"reports": {"rpt-planted": doc}})
    assert r.status_code == 200, r.text
    assert r.json()["kept"]["reports"] == 1 and not r.json()["added"].get("reports")
    assert await _sql("SELECT 1 FROM org_saved_reports WHERE report_id = 'rpt-planted'") == []


async def test_a_report_kept_as_a_group_is_refused(desk):
    """A group named sg1-rpt-* can carry a weekly email schedule."""
    desk.turn(True)
    path = "/api/follows/groups/{}?scope=org"
    body = {"label": "Weekly", "items": [], "app_state": {"v": 1, "doc": {"kind": "weekly"}}}
    c = desk.sign_in(EDITOR)
    assert _held(c.put(path.format("sg1-rpt-x"), json=body))
    # An ordinary list still saves.
    r = c.put(path.format("my-other"), json={"label": "Other", "items": []})
    assert r.status_code == 200, r.text
    assert desk.sign_in(ADMIN).put(path.format("sg1-rpt-x"), json=body).status_code == 200


@pytest.mark.parametrize("role", MEMBERS)
async def test_a_teammate_share_carries_no_note(desk, live, role):  # noqa: F811
    desk.turn(True)
    c = desk.sign_in(role)
    mate = {"email": desk.seed["owner_email"], "name": "Avery Admin"}
    share = {"ref": f"bill:{desk.seed['keys'][0]}", "recipients": [mate]}
    r = c.post("/api/org/shares", json={**share, "note": "We are voting to oppose."})
    assert _held(r) and live.sent == []
    # The title is a second place to type; the record's own title goes out.
    r = c.post("/api/org/shares", json={**share, "bill_title": "We are voting to oppose."})
    assert r.status_code == 200, r.text
    assert len(live.sent) == 1
    mail = json.dumps(live.sent[0]["payload"])
    assert "voting to oppose" not in mail and "campus housing" in mail


async def test_a_list_notice_carries_no_words_of_the_members_own(desk, live):  # noqa: F811
    desk.turn(True)
    c = desk.sign_in(EDITOR)
    url = f"/api/org/lists/{desk.seed['list']}/notify-added"
    body = {
        "list_name": "Voting to oppose",
        "bill_ref": f"bill:{desk.seed['keys'][0]}",
        "bill_title": "Voting to oppose",
        "recipients": [{"email": desk.seed["owner_email"], "name": "Avery Admin"}],
    }
    assert _held(c.post(url, json={**body, "note": "Voting to oppose"}))
    r = c.post(url, json=body)
    assert r.status_code == 200, r.text
    assert len(live.sent) == 1
    mail = json.dumps(live.sent[0]["payload"])
    assert "Voting to oppose" not in mail and "Higher education" in mail


async def test_a_reminder_to_an_outside_reviewer_is_refused(desk, as_caller):  # noqa: F811
    """A member who sent a review link before the setting was on cannot nudge it,
    not even with another workspace active."""
    c = desk.sign_in(EDITOR)
    r = c.post(
        "/api/reviews",
        json={
            "bill_id": desk.seed["hb"],
            "session_code": desk.seed["code"],
            "purpose": "feedback",
            "recipients": [{"email": "expert@example.com"}],
        },
    )
    assert r.status_code == 201, r.text
    rid = r.json()["recipients"][0]["id"]
    url = f"/api/me/reviews/{r.json()['id']}/recipients/{rid}/nudge"
    desk.turn(True)
    assert _held(desk.sign_in(EDITOR).post(url, json={"note": "Hello"}))


async def test_a_personal_report_cannot_be_set_to_send_from_the_organization(desk, as_caller):  # noqa: F811
    """The weekly job also mails reports kept in a person's own workspace."""
    path = "/api/follows/groups/sg1-rpt-mine?scope=user"
    doc = {"id": "rpt-mine", "kind": "weekly", "scope": "my-x", "statement": "Voting to oppose."}
    on = {"on": True, "day": 5, "at": "16:00", "to": ["press@example.com"]}

    def body(send):
        return {"label": "W", "items": [], "app_state": {"v": 1, "doc": {**doc, "send": send}}}

    assert desk.sign_in(EDITOR).put(path, json=body(on)).status_code == 200
    desk.turn(True)
    for role in MEMBERS:
        c = desk.sign_in(role)
        assert _held(c.put(path, json=body(on))), role
        # Kept, but not sent.
        assert c.put(path, json=body({**on, "on": False})).status_code == 200, role
    assert desk.sign_in(ADMIN).put(path, json=body(on)).status_code == 200
    # Someone signed in to no organization is outside its rule.
    assert as_caller(f"user_alone_{desk.seed['run']}").put(path, json=body(on)).status_code == 200


async def test_an_old_report_kept_as_a_group_is_left_out_of_the_lists(desk):
    path = "/api/follows/groups/sg1-rpt-old?scope=org"
    doc = {"id": "rpt-old", "kind": "weekly", "statement": "Voting to oppose."}
    r = desk.sign_in(ADMIN).put(
        path, json={"label": "Old", "items": [], "app_state": {"v": 1, "doc": doc}}
    )
    assert r.status_code == 200, r.text

    def listed(role):
        r = desk.sign_in(role).get("/api/follows?scope=org")
        assert r.status_code == 200, r.text
        return {g["id"] for g in r.json()["groups"]}

    assert "sg1-rpt-old" in listed(EDITOR)
    desk.turn(True)
    for role in MEMBERS:
        assert listed(role) == {desk.seed["list"]}, role
    assert "sg1-rpt-old" in listed(ADMIN)


def _ask(desk, role: str):
    r = desk.sign_in(role).post(
        "/api/reviews",
        json={
            "bill_id": desk.seed["hb"],
            "session_code": desk.seed["code"],
            "purpose": "feedback",
            "recipients": [{"email": "expert@example.com"}],
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["recipients"][0]["link"]
    return r.json()


def _links(body) -> list[str]:
    return [x["link"] for rv in body.get("reviews", [body]) for x in rv["recipients"] if x["link"]]


async def test_a_review_link_already_sent_is_not_handed_back_to_a_member(desk, as_caller):  # noqa: F811
    sent = _ask(desk, EDITOR)
    uid, org = desk.who[EDITOR][0], desk.seed["org"]
    paths = ["/api/me/reviews", f"/api/me/reviews/{sent['id']}", "/api/org/reviews"]
    c = desk.sign_in(EDITOR)
    assert all(_links(c.get(p).json()) for p in paths)
    desk.turn(True)
    c = desk.sign_in(EDITOR)
    for p in paths:
        assert c.get(p).status_code == 200 and _links(c.get(p).json()) == [], p
    # Nor from no organization, nor as an admin of another one.
    for other in (None, f"org_else_{desk.seed['run']}"):
        c = as_caller(uid, other, ADMIN)
        assert all(_links(c.get(p).json()) == [] for p in paths[:2]), other
    # An admin keeps their own, and so does this person once an admin.
    mine = _ask(desk, ADMIN)
    c = desk.sign_in(ADMIN)
    assert _links(c.get(f"/api/me/reviews/{mine['id']}").json())
    assert _links(as_caller(uid, org, ADMIN).get(paths[1]).json())
    # A member may still close the link they sent.
    r = desk.sign_in(EDITOR).delete(f"/api/me/reviews/{sent['id']}")
    assert r.status_code == 200 and r.json()["recipients"][0]["status"] == "revoked"


async def test_a_member_logs_an_answer_but_does_not_ask_anyone_outside(desk):
    """The reminder job mails the people on a feedback request with a due day."""
    rid, p1, p2 = (f"00000000-0000-0000-0000-00000000000{n}" for n in (1, 2, 3))
    url = "/api/org/feedback-requests/{}"
    doc = {
        "id": "fr-1", "key": desk.seed["keys"][0], "due": "2027-02-01", "review_id": rid,
        "people": [{"id": "a", "rid": p1, "email": "expert@example.com"}],
    }
    assert desk.sign_in(EDITOR).put(url.format("fr-1"), json={"doc": doc}).status_code == 200
    desk.turn(True)
    c = desk.sign_in(EDITOR)
    more = [*doc["people"], {"id": "b", "rid": p2, "email": "press@example.com"}]
    assert _held(c.put(url.format("fr-2"), json={"doc": {**doc, "id": "fr-2"}}))
    for change in ({"due": "2027-02-02"}, {"review_id": p2}, {"people": more}):
        assert _held(c.put(url.format("fr-1"), json={"doc": {**doc, **change}})), change
    # A log with no review behind it mails no one.
    log = {"id": "fr-3", "key": doc["key"], "people": [{"id": "a", "logged": {"stance": "oppose"}}]}
    assert c.put(url.format("fr-3"), json={"doc": log}).status_code == 200
    answered = [{**doc["people"][0], "logged": {"stance": "oppose"}}]
    for change in ({"people": answered}, {"closed": True}):
        r = c.put(url.format("fr-1"), json={"doc": {**doc, **change}})
        assert r.status_code == 200, (change, r.text)
    # Closed is where a member leaves it. Only an admin opens it again.
    assert _held(c.put(url.format("fr-1"), json={"doc": doc}))
    r = c.post("/api/org/workspace/import", json={"feedback_requests": {"fr-4": {**doc, "id": "fr-4"}}})
    assert r.status_code == 200, r.text
    assert r.json()["kept"]["feedback-requests"] == 1
    c = desk.sign_in(ADMIN)
    assert c.put(url.format("fr-1"), json={"doc": doc}).status_code == 200
    assert c.put(url.format("fr-4"), json={"doc": {**doc, "id": "fr-4"}}).status_code == 200


def _notice(desk, role: str, live, note: str = "") -> dict[str, str]:  # noqa: F811
    """Add a bill notice as this person. address: the email as it left."""
    live.sent.clear()
    r = desk.sign_in(role).post(
        f"/api/org/lists/{desk.seed['list']}/notify-added",
        json={
            "list_name": "Higher education",
            "bill_ref": f"bill:{desk.seed['keys'][0 if role == EDITOR else 1]}",
            "note": note,
            "recipients": [{"email": p["email"], "name": p["name"]} for p in desk.people],
        },
    )
    assert r.status_code == 200, r.text
    out = {}
    for m in live.sent:
        to = m["payload"]["to"]
        out[to if isinstance(to, str) else to[0]] = json.dumps(m["payload"])
    return out


async def test_a_list_notice_leaves_out_an_outside_address(desk, live):  # noqa: F811
    """An editor may add any address to a list's alerts."""
    r = desk.sign_in(EDITOR).put(
        f"/api/org/alert-routing/{desk.seed['list']}",
        json={
            "default_level": "now",
            "added": [{"id": "x1", "name": "Press", "email": "press@example.com"}],
        },
    )
    assert r.status_code == 200, r.text
    desk.turn(True)
    by_member = _notice(desk, EDITOR, live)
    assert "press@example.com" not in by_member and desk.seed["owner_email"] in by_member
    by_admin = _notice(desk, ADMIN, live, "Voting to oppose")
    assert "Voting to oppose" not in by_admin["press@example.com"]
    assert "Voting to oppose" in by_admin[desk.who[EDITOR][2]]


async def test_a_notice_waiting_when_the_setting_turns_on_loses_its_note(
    desk, live, monkeypatch  # noqa: F811
):
    s = org_shares.get_settings().model_copy(update={"list_add_notice_delay_seconds": 300})
    monkeypatch.setattr(org_shares, "get_settings", lambda: s)
    assert _notice(desk, EDITOR, live, "Voting to oppose") == {}
    desk.turn(True)
    await _sql(
        "UPDATE org_list_add_notices SET due_at = now() - interval '1 second' WHERE tenant_key = $1",
        desk.seed["tk"],
    )
    engine, db = await _db()
    try:
        await org_shares.flush_list_add_notices(db)
    finally:
        await db.close()
        await engine.dispose()
    [row] = await _sql(
        "SELECT status FROM org_list_add_notices WHERE tenant_key = $1", desk.seed["tk"]
    )
    assert row["status"] == "sent" and live.sent
    assert "Voting to oppose" not in json.dumps(live.sent, default=str)


async def test_mail_keeps_going_before_the_column_exists(desk, monkeypatch):
    """The mail service can restart on new code before the web service migrates."""
    monkeypatch.setattr(
        org_ai_settings, "_SELECT", "SELECT no_such_column FROM org_ai_settings WHERE tenant_key = :tk"
    )
    sent, _ = await _weekly(monkeypatch, desk.seed["tk"])
    assert sent == [desk.seed["vp"]]


# ---------------------------------------------------------------------------
# The weekly report
# ---------------------------------------------------------------------------


async def _weekly(monkeypatch, tk: str, when: datetime = FRI_430):
    sent = []
    real = jobs.deliver

    async def capture(db, msg):
        sent.append(msg)
        return await real(db, msg)

    monkeypatch.setattr(jobs, "deliver", capture)
    engine, db = await _db()
    try:
        counts = await jobs.weekly_reports(db, when)
    finally:
        await db.close()
        await engine.dispose()
        monkeypatch.setattr(jobs, "deliver", real)
    return [m.to for m in sent if m.owner_key == tk], counts


async def test_the_weekly_report_goes_out_when_an_admin_saved_it(desk, monkeypatch):
    desk.turn(True)
    sent, _ = await _weekly(monkeypatch, desk.seed["tk"])
    assert sent == [desk.seed["vp"]]


async def test_the_weekly_report_a_member_saved_waits_for_an_admin(desk, monkeypatch):
    tk, rid = desk.seed["tk"], desk.seed["report"]
    await _sql(
        "UPDATE org_saved_reports SET updated_by = $1 WHERE tenant_key = $2",
        desk.who[EDITOR][0], tk,
    )
    desk.turn(True)
    sent, counts = await _weekly(monkeypatch, tk)
    assert sent == [] and counts["weekly_report:not_admin"] >= 1
    assert await _snapshots(tk, rid) == []
    # An admin saving it is what sends it.
    c = desk.sign_in(ADMIN)
    [item] = c.get("/api/org/saved-reports").json()["items"]
    r = c.put(f"/api/org/saved-reports/{rid}", json={"doc": item["doc"]})
    assert r.status_code == 200, r.text
    sent, _ = await _weekly(monkeypatch, tk, FRI_430 + timedelta(minutes=30))
    assert sent == [desk.seed["vp"]]


async def test_the_weekly_report_waits_when_the_saver_is_no_longer_an_admin(desk, monkeypatch):
    desk.turn(True)
    desk.people[0]["role"] = "editor"
    assert (await _weekly(monkeypatch, desk.seed["tk"]))[0] == []
    # Nor when Clerk names nobody.
    desk.people.clear()
    assert (await _weekly(monkeypatch, desk.seed["tk"]))[0] == []


async def test_the_weekly_report_a_member_saved_still_goes_out_with_the_setting_off(
    desk, monkeypatch
):
    await _sql(
        "UPDATE org_saved_reports SET updated_by = $1 WHERE tenant_key = $2",
        desk.who[EDITOR][0], desk.seed["tk"],
    )
    assert (await _weekly(monkeypatch, desk.seed["tk"]))[0] == [desk.seed["vp"]]


# ---------------------------------------------------------------------------
# What members keep
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", MEMBERS)
async def test_members_still_review_refer_and_write_notes(desk, role):
    admin = desk.sign_in(ADMIN)
    r = admin.put("/api/org/review/sections", json={"sections": [{"id": "tax", "name": "Tax Section"}]})
    assert r.status_code == 200, r.text
    desk.turn(True)
    c = desk.sign_in(role)
    base = "/api/org/review/bills/2027R/HB1001"
    r = c.put(f"{base}/review", json={"status": "reviewed", "note": "Refer to tax.", "sections": ["tax"]})
    assert r.status_code == 200, r.text
    note = {"bill_ref": f"bill:{desk.seed['keys'][0]}", "body": "A sample note.", "visibility": "organization"}
    nid = f"note-{role[4:]}-{desk.seed['run']}"
    r = c.put(f"/api/org/notes/{nid}", json=note)
    assert r.status_code == 200, r.text
    assert c.get("/api/org/review").status_code == 200
    # The admins read both.
    admin = desk.sign_in(ADMIN)
    assert "Refer to tax." in json.dumps(admin.get("/api/org/review").json())
    assert "A sample note." in json.dumps(admin.get("/api/org/workspace").json())
    r = admin.put(f"{base}/referral", json={"sections": ["tax"], "kind": "comment"})
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------------------
# New routes cannot slip past
# ---------------------------------------------------------------------------

# Open on purpose: reads one emailed link by its token, and takes browser
# security reports.
OPEN = {
    ("GET", "/api/reports/public/{token}"),
    ("POST", "/api/security/csp-report"),
}


def _asks(dependant) -> bool:
    return dependant.call is require_report_access or any(map(_asks, dependant.dependencies))


def test_every_report_route_asks():
    """A new route with "report" in its path must ask, or be listed as open."""
    missing = [
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute) and "report" in route.path
        for method in sorted(route.methods)
        if (method, route.path) not in OPEN and not _asks(route.dependant)
    ]
    assert missing == []
