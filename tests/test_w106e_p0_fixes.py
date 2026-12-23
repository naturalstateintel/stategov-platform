# ruff: noqa: F811  (pytest fixtures imported from test_report_snapshots_shares)
"""Wave 106E: review links, hidden bills, list alerts, email copy, report notes,
exhibits, the video SLA watch, team tiers and per-bill alert mutes.

Every fixture is generic (org_alpha, reviewer@example.org). Mail never leaves
the process: org mail runs dry or against a fake Resend.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta

import asyncpg
import pytest
from sqlalchemy import text

from legtrack_platform import org_roles
from legtrack_platform.agenda_outline import outline
from legtrack_platform.api import org_shares, reviews
from legtrack_platform.config import Settings, get_settings
from legtrack_platform.org_mail import jobs, sources, templates
from legtrack_platform.team_roles import tier
from legtrack_platform.watch_terms import context_ok, is_generic
from legtrack_platform.workers import arkleg_html_calendar, video_sla_watch
from tests.conftest import TEST_DB_DSN
from tests.test_report_snapshots_shares import (  # noqa: F401  (fixtures)
    _db,
    _run,
    _seed,
    as_caller,
    dry,
    live,
    roster,
)

_REAL_CLERK_ORG_NAME = org_roles.clerk_org_name


async def _sql(q: str, *args):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(q, *args)
    finally:
        await conn.close()


async def _hide(bill_id: uuid.UUID) -> uuid.UUID:
    oid = uuid.uuid4()
    await _sql(
        "INSERT INTO editorial_overlays (id, jurisdiction, operator_id, operator_name, target_type, "
        "target_id, overlay_kind, slot, payload, created_by, updated_by) "
        "VALUES ($1,'AR','op','Desk','bill',$2,'hide_bill','hide',$3::jsonb,'op','op')",
        oid, bill_id, json.dumps({"reason": "Test bill"}),
    )
    return oid


async def _bill_uuid(code: str, measure: str) -> uuid.UUID:
    rows = await _sql(
        "SELECT b.id FROM bills b JOIN sessions s ON s.id = b.session_id "
        "WHERE s.code = $1 AND b.bill_id = $2",
        code, measure,
    )
    return rows[0]["id"]


@pytest.fixture(autouse=True)
def _no_clerk(monkeypatch):
    async def _none(*_a, **_k):
        return None

    monkeypatch.setattr(org_roles, "clerk_member_role", _none)
    monkeypatch.setattr(org_roles, "clerk_org_name", _none)
    org_roles.reset_caches()
    yield
    org_roles.reset_caches()


# ---------------------------------------------------------------------------
# 1. Review links: text for every link, the official PDF, scanners
# ---------------------------------------------------------------------------


@pytest.fixture
def no_review_mail(monkeypatch):
    sent: list = []

    async def fake(_db, m):
        sent.append((m.to, m.subject, m.html, m.text))
        return "sent"

    async def no_name(_sub):
        return None

    monkeypatch.setattr(reviews, "_deliver", fake)
    monkeypatch.setattr(reviews, "_clerk_name", no_name)
    reviews.reset_rate_limits()
    yield sent
    reviews.reset_rate_limits()


async def test_review_link_sent_before_versions_loads_current_text_and_pdf(
    as_caller, roster, no_review_mail, endpoint_client
):
    """Root cause: a send made before the bill's versions were ingested kept
    doc_id NULL, and the public page returned no lines for it forever."""
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    c = as_caller(seed["owner"])
    r = c.post("/api/reviews", json={
        "bill_id": seed["hb"], "session_code": seed["code"],
        "recipients": [{"email": "reviewer@example.org"}],
    })
    assert r.status_code == 201, r.text
    sent = r.json()
    assert sent["doc_id"] is None  # no version existed at send time
    token = sent["recipients"][0]["link"].split("?t=", 1)[1]

    bill = await _bill_uuid(seed["code"], seed["hb"])
    vid = uuid.uuid4()
    await _sql(
        "INSERT INTO bill_versions (id, bill_id, doc_id, version_label, filed_date) "
        "VALUES ($1,$2,$3,'Introduced',$4)",
        vid, bill, 900_000_000 + int(seed["run"][:6], 16), date(2027, 1, 12),
    )
    body = "SECTION 1. The campus housing fund is created. 1 \nAnd shall be audited. 2 "
    await _sql(
        "INSERT INTO bill_version_texts (id, bill_version_id, text_content, char_count, "
        "extract_status, extractor) VALUES ($1,$2,$3,$4,'ok','pypdf')",
        uuid.uuid4(), vid, body, len(body),
    )
    from legtrack_platform.auth import get_clerk_claims
    from legtrack_platform.main import app

    app.dependency_overrides.pop(get_clerk_claims, None)
    page = endpoint_client.get(f"/api/reviews/public/{token}").json()
    assert page["lines"], "the current version's text must load"
    assert page["version"]["label"] == "Introduced"
    pdf = f"https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F{seed['code']}%2FPublic%2F{seed['hb']}.pdf"
    assert page["bill"]["pdf_url"] == pdf
    assert page["version"]["pdf_url"] == pdf
    assert "Bills/Detail" not in json.dumps(page)


async def test_review_link_get_is_read_only_and_scanners_do_not_open_it(
    as_caller, roster, no_review_mail, endpoint_client
):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    c = as_caller(seed["owner"])
    sent = c.post("/api/reviews", json={
        "bill_id": seed["hb"], "session_code": seed["code"],
        "recipients": [{"email": "reviewer@example.org"}],
    }).json()
    rid = uuid.UUID(sent["recipients"][0]["id"])
    token = sent["recipients"][0]["link"].split("?t=", 1)[1]
    from legtrack_platform.auth import get_clerk_claims
    from legtrack_platform.main import app

    app.dependency_overrides.pop(get_clerk_claims, None)
    # A link scanner fetches first: the link stays open and unopened.
    for _ in range(3):
        r = endpoint_client.get(
            f"/api/reviews/public/{token}",
            headers={"User-Agent": "Proofpoint URL Defense scanner"},
        )
        assert r.status_code == 200
    row = (await _sql("SELECT status, opened_at FROM review_recipients WHERE id = $1", rid))[0]
    assert row["status"] == "active" and row["opened_at"] is None
    # A plain GET, even from a browser, never stamps "opened" (W106H): the page
    # reports a person's open itself with POST .../opened.
    for _ in range(2):
        assert endpoint_client.get(f"/api/reviews/public/{token}").status_code == 200
    row = (await _sql("SELECT status, opened_at FROM review_recipients WHERE id = $1", rid))[0]
    assert row["status"] == "active" and row["opened_at"] is None
    assert endpoint_client.post(f"/api/reviews/public/{token}/opened").status_code == 204
    row = (await _sql("SELECT status, opened_at FROM review_recipients WHERE id = $1", rid))[0]
    assert row["status"] == "active" and row["opened_at"] is not None


# ---------------------------------------------------------------------------
# 2. Hidden bills stay out of every reader surface
# ---------------------------------------------------------------------------


async def test_hidden_bill_leaves_workspace_follows_hot_bills_and_lists(
    as_caller, roster, dry, endpoint_client
):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    hb_key = seed["keys"][0]
    hb = await _bill_uuid(seed["code"], seed["hb"])
    sb = await _bill_uuid(seed["code"], seed["sb"])
    tk = seed["tk"]
    # Saved everywhere a workspace keeps a bill.
    await _sql(
        "INSERT INTO org_bill_records (tenant_key, bill_ref, position, revision, updated_by) "
        "VALUES ($1,$2,'support',1,'u'), ($1,$3,'oppose',1,'u')",
        tk, f"bill:{hb_key}", f"bill:{seed['keys'][1]}",
    )
    await _sql(
        "INSERT INTO org_bill_notes (tenant_key, note_id, bill_ref, author_id, author_name, "
        "visibility, body, revision) VALUES ($1,$2,$3,'u','Ann','organization','Watch this.',1)",
        tk, f"rv|u|{hb_key}", f"bill:{hb_key}",
    )
    for bid in (hb, sb):
        await _sql(
            "INSERT INTO tenant_watch_subscriptions (id, tenant_key, item_type, jurisdiction, "
            "watchlist_id, bill_id) VALUES ($1,$2,'bill','AR',$3,$4)",
            uuid.uuid4(), tk, seed["list"], bid,
        )
    await _hide(hb)

    c = as_caller(seed["owner"], seed["org"], "org:admin")
    ws = c.get("/api/org/workspace").json()
    assert f"bill:{hb_key}" not in {b["bill_ref"] for b in ws["bills"]}
    assert f"bill:{seed['keys'][1]}" in {b["bill_ref"] for b in ws["bills"]}
    assert not [n for n in ws["notes"] if n["bill_ref"] == f"bill:{hb_key}"]
    assert hb_key in ws["hidden_bills"]

    fol = c.get("/api/follows?scope=org").json()
    bills = {i["bill"] for g in fol["groups"] for i in g["items"] if i["type"] == "bill"}
    assert seed["hb"] not in bills and seed["sb"] in bills
    assert hb_key in fol["hidden_bills"]
    # Saving the group without the hidden bill (the app never saw it) keeps it.
    r = c.put(f"/api/follows/groups/{seed['list']}?scope=org", json={
        "label": "Higher education",
        "items": [{"type": "bill", "bill_id": seed["sb"], "session_code": seed["code"]}],
    })
    assert r.status_code == 200, r.text
    kept = await _sql(
        "SELECT 1 FROM tenant_watch_subscriptions WHERE tenant_key = $1 AND bill_id = $2", tk, hb
    )
    assert kept, "a hidden bill's follow is never deleted by a save that could not see it"

    assert hb_key in c.get("/api/bills/hidden").json()["refs"]
    engine, db = await _db()
    try:
        wls = [wl for wl in await sources.watch_lists(db) if wl.owner_key == tk]
        assert wls and hb_key not in wls[0].bills and seed["keys"][1] in wls[0].bills
        keys, _ = await jobs.report_bills(db, tk, "all", None)
        assert hb_key not in keys
    finally:
        await db.close()
        await engine.dispose()


async def test_hidden_bill_leaves_hot_bills_and_report_notes(as_caller, roster, endpoint_client):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    hb_key = seed["keys"][0]
    c = as_caller(seed["owner"], seed["org"], "org:admin")
    assert c.put(f"/api/me/hot-bills/{hb_key}").status_code in (200, 201)
    await _sql(
        "INSERT INTO org_bill_notes (tenant_key, note_id, bill_ref, author_id, author_name, "
        "visibility, body, revision) VALUES ($1,$2,$3,'u','Ann','organization','Watch this.',1)",
        seed["tk"], f"rv|u|{hb_key}", f"bill:{hb_key}",
    )
    assert hb_key in {r["bill_ref"] for r in c.get("/api/me/hot-bills").json()["hot_bills"]}
    await _hide(await _bill_uuid(seed["code"], seed["hb"]))
    assert hb_key not in {r["bill_ref"] for r in c.get("/api/me/hot-bills").json()["hot_bills"]}
    notes = c.get("/api/org/report-notes?scope=all").json()["notes"]
    assert not [n for n in notes if hb_key in n["bill_ref"]]
    # Nothing was deleted: the rows are all still there for a restore.
    assert await _sql("SELECT 1 FROM user_hot_bills WHERE bill_ref = $1", hb_key)
    assert await _sql("SELECT 1 FROM org_bill_notes WHERE bill_ref = $1", f"bill:{hb_key}")


# ---------------------------------------------------------------------------
# 3. List alerts: who added it, a five-minute wait, generic keywords
# ---------------------------------------------------------------------------


def _notify(c, seed, **extra):
    return c.post(f"/api/org/lists/{seed['list']}/notify-added", json={
        "list_name": "Higher education", "bill_ref": seed["keys"][0],
        "recipients": [{"email": f"lead-{seed['run']}@example.edu", "name": "Lee Lead"}],
        **extra,
    })


def _members(roster, seed):
    roster[seed["org"]] = [
        {"user_id": seed["owner"], "name": "Esther Example", "email": seed["owner_email"], "role": "admin"},
        {"user_id": f"user_lead_{seed['run']}", "name": "Lee Lead",
         "email": f"lead-{seed['run']}@example.edu", "role": "editor"},
    ]


async def test_ai_added_bill_emails_nobody_and_is_logged_as_system(as_caller, roster, live):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    _members(roster, seed)
    c = as_caller(seed["owner"], seed["org"], "org:admin")
    r = _notify(c, seed, origin="ai")
    assert r.status_code == 200 and r.json()["skipped"] == "not_added_by_a_person"
    assert live.sent == []
    ev = await _sql(
        "SELECT actor_id, detail FROM org_audit_events WHERE tenant_key = $1 AND action = 'list.notice.skipped'",
        seed["tk"],
    )
    assert ev and ev[0]["actor_id"] == "system:ai"
    assert json.loads(ev[0]["detail"])["session_user"] == seed["owner"]


async def test_list_write_by_ai_is_audited_under_the_system(as_caller, roster):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    c = as_caller(seed["owner"], seed["org"], "org:admin")
    r = c.put(f"/api/follows/groups/{seed['list']}?scope=org", json={
        "label": "Higher education", "origin": "ai",
        "items": [{"type": "bill", "bill_id": seed["hb"], "session_code": seed["code"]}],
    })
    assert r.status_code == 200, r.text
    ev = await _sql(
        "SELECT actor_id FROM org_audit_events WHERE tenant_key = $1 AND action = 'list.set'", seed["tk"]
    )
    assert [e["actor_id"] for e in ev] == ["system:ai"]


async def test_add_then_remove_within_five_minutes_sends_nothing(as_caller, roster, live):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    _members(roster, seed)
    c = as_caller(seed["owner"], seed["org"], "org:admin")
    r = _notify(c, seed)
    assert r.status_code == 200 and r.json()["queued"] is True and live.sent == []
    # A second add inside the wait is the same notice.
    assert _notify(c, seed).json()["queued"] is True
    rows = await _sql("SELECT id FROM org_list_add_notices WHERE tenant_key = $1", seed["tk"])
    assert len(rows) == 1
    # Removed from the list before the wait is over.
    lst = {"id": seed["list"], "name": "Higher education", "bills": [seed["keys"][1]]}
    await _sql(
        "UPDATE tenant_watch_groups SET app_state = $1::jsonb WHERE tenant_key = $2",
        json.dumps({"v": 1, "list": lst}), seed["tk"],
    )
    await _sql("UPDATE org_list_add_notices SET due_at = now() - interval '1 second' WHERE tenant_key = $1", seed["tk"])
    engine, db = await _db()
    try:
        out = await org_shares.flush_list_add_notices(db)
    finally:
        await db.close()
        await engine.dispose()
    assert out.get("cancelled", 0) >= 1
    assert live.sent == []
    st = await _sql("SELECT status FROM org_list_add_notices WHERE tenant_key = $1", seed["tk"])
    assert st[0]["status"] == "cancelled"


async def test_kept_bill_sends_after_the_wait_with_the_official_pdf(as_caller, roster, live):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    _members(roster, seed)
    c = as_caller(seed["owner"], seed["org"], "org:admin")
    assert _notify(c, seed).json()["queued"] is True
    await _sql("UPDATE org_list_add_notices SET due_at = now() - interval '1 second' WHERE tenant_key = $1", seed["tk"])
    engine, db = await _db()
    try:
        out = await org_shares.flush_list_add_notices(db)
    finally:
        await db.close()
        await engine.dispose()
    assert out.get("sent") == 1
    (msg,) = [m["payload"] for m in live.sent]
    assert "Hi Lee," in msg["text"]
    assert "Esther Example added" in msg["text"]
    assert "Official PDF: https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F" in msg["text"]
    assert "reply" not in msg["text"].lower()
    assert ".." not in msg["text"].replace("...", "")


def test_generic_keyword_needs_a_specific_one():
    terms = ["freedom of information", "exemptions", "open meetings"]
    ag_title = "TO CREATE A SALES AND USE TAX EXEMPTIONS FOR FENCING MATERIALS AND TRACTOR PARTS"
    assert is_generic("exemptions") and not is_generic("public records exemptions")
    assert not context_ok(ag_title, "exemptions", terms)
    assert context_ok("FREEDOM OF INFORMATION ACT EXEMPTIONS FOR SECURITY PLANS", "exemptions", terms)
    # A list keyed on generic words alone keeps them as chosen.
    assert context_ok(ag_title, "exemptions", ["exemptions"])


async def test_topic_match_skips_a_generic_word_alone():
    run = _run()
    code = f"{2000 + int(run[:3], 16) % 999}R"
    sess, ag, foi = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    tk, sid = f"org:org_alpha_{run}", uuid.uuid4()
    await _sql("INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,2027,'regular','T')", sess, code)
    await _sql(
        "INSERT INTO tenant_watch_subscriptions (id, tenant_key, item_type, jurisdiction, watchlist_id, "
        "topic_terms, created_at) VALUES ($1,$2,'topic','AR','my-foia',$3::jsonb, now() - interval '2 days')",
        sid, tk, json.dumps(["freedom of information", "exemptions"]),
    )
    for bid, n, title in (
        (ag, 1, "TO CREATE A SALES AND USE TAX EXEMPTIONS FOR TRACTOR PARTS"),
        (foi, 2, "TO AMEND THE FREEDOM OF INFORMATION ACT EXEMPTIONS"),
    ):
        await _sql(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, "
            "introduced_date, disposition) VALUES ($1,$2,$3,'H','HB',$4,$5,current_date,'pending')",
            bid, sess, f"HB{n}", n, title,
        )
    from legtrack_platform.workers.alert_events import emit_topic_match_events

    engine, db = await _db()
    try:
        await emit_topic_match_events(db)
        await db.commit()
    finally:
        await db.close()
        await engine.dispose()
    got = {r["bill_id"] for r in await _sql(
        "SELECT bill_id FROM alert_events WHERE subscription_item_id = $1 AND event_type = 'topic_match'", sid
    )}
    assert got == {foi}
    await _sql("DELETE FROM alert_events WHERE subscription_item_id = $1", sid)
    await _sql("DELETE FROM tenant_watch_subscriptions WHERE id = $1", sid)
    await _sql("DELETE FROM sessions WHERE id = $1", sess)


# ---------------------------------------------------------------------------
# 4. Email copy, sender and multi-list weekly reports
# ---------------------------------------------------------------------------


def test_greeting_and_single_period():
    assert templates.greeting(None) == "Hi,"
    assert templates.greeting("reviewer@example.org") == "Hi,"
    assert templates.greeting("Ann") == "Hi Ann,"
    assert templates.sentence("AN ACT CONCERNING THE CREDENTIALING ACT.") == "AN ACT CONCERNING THE CREDENTIALING ACT."
    assert templates.sentence("A TITLE..") == "A TITLE."
    assert templates.sentence("A title") == "A title."
    from legtrack_platform.org_mail.api import _first
    from legtrack_platform.org_mail.recipients import first_name

    assert _first("reviewer@example.org") is None and first_name("reviewer@example.org") is None


def test_watchlist_email_title_ending_in_a_period_and_no_reply_copy():
    r = templates.watchlist_added_email(
        to="reviewer@example.org", first_name="reviewer@example.org", adder_name="Ann Admin",
        org_name="Org Alpha", list_name="Credentials", bill_id="HB1",
        bill_title="TO AMEND THE CREDENTIALING ACT.", link="https://app.stategov.io/?go=/bill/2027R:HB1",
        pdf_url="https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F2027R%2FPublic%2FHB1.pdf",
    )
    assert "CREDENTIALING ACT.." not in r.text and "CREDENTIALING ACT." in r.text
    assert r.text.startswith("Hi,")
    assert "reply" not in r.text.lower() and "reply" not in r.html.lower()
    assert "FTPDocument" in r.html and "Bills/Detail" not in r.html
    for dash in ("\u2013", "\u2014"):
        assert dash not in r.text and dash not in r.html


def test_no_template_footer_asks_for_a_reply():
    for f in (
        templates.feedback_email(
            "request", to="r@example.org", first_name=None, sender_name="Ann", org_name=None,
            bill_id="HB1", bill_title="T", question=None, note=None, due_text=None,
            link="https://x.example", expires_text=None,
        ),
        templates.teammate_share_email(
            to="r@example.org", first_name=None, sender_name="Ann", org_name=None, label="HB1",
            bill_title="T.", note=None, link="https://x.example",
        ),
        templates.review_invitation_email(
            to="r@example.org", first_name=None, sender_name="Ann", org_name="Org Alpha",
            bill_id="HB1", bill_title="AN ACT.", question="Q?", note=None,
            link="https://app.stategov.io/review.html?t=tok", expires_text="Jan 1, 2027",
        ),
    ):
        assert "reply" not in f.text.lower(), f.text
        assert "Hi," in f.text


def test_default_sender_is_on_the_stategov_domain():
    assert Settings.model_fields["resend_from_email"].default.endswith("stategov.io")


def test_report_scopes_read_several_lists_and_fall_back_to_scope():
    assert sources.report_scopes({"scope": "my-a"}) == ["my-a"]
    assert sources.report_scopes({"scope": "all", "scopes": []}) == ["all"]
    assert sources.report_scopes({"scope": "my-a", "scopes": ["my-a", "my-b", "my-a"]}) == ["my-a", "my-b"]
    assert sources.report_scopes({"scopes": ["my-a", "all"]}) == ["all"]
    assert sources.report_scopes(None) == ["all"]


async def test_weekly_report_covers_every_list_in_scopes(roster):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    other = f"my-w106-{seed['run']}"
    lst = {"id": other, "name": "Second list", "bills": [f"{seed['code']}:SB9"]}
    await _sql(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) VALUES ($1,$2,$3,$4::jsonb)",
        seed["tk"], other, "Second list", json.dumps({"v": 1, "list": lst}),
    )
    engine, db = await _db()
    try:
        keys, name = await jobs.report_bills(db, seed["tk"], [seed["list"], other], None)
        one, _ = await jobs.report_bills(db, seed["tk"], seed["list"], None)
    finally:
        await db.close()
        await engine.dispose()
    assert set(keys) == {*seed["keys"], f"{seed['code']}:SB9"}
    assert set(one) == set(seed["keys"])
    assert "Second list" in (name or "")


async def test_promoted_list_and_unknown_scope_never_leak_other_watch_lists(roster):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    promoted = f"list-{seed['run'][:16]}"
    promoted_key = f"{seed['code']}:SB9"
    lst = {"id": promoted, "name": "Promoted Team List", "bills": [promoted_key]}
    await _sql(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) VALUES ($1,$2,$3,$4::jsonb)",
        seed["tk"], promoted, "Promoted Team List", json.dumps({"v": 1, "list": lst}),
    )
    engine, db = await _db()
    try:
        got, name = await jobs.report_bills(db, seed["tk"], promoted, None)
        missing, missing_name = await jobs.report_bills(db, seed["tk"], "list-does-not-exist", None)
    finally:
        await db.close()
        await engine.dispose()
    assert got == [promoted_key]
    assert name == "Promoted Team List"
    assert missing == [] and missing_name is None


async def test_send_report_empty_bills_list_does_not_fall_back(as_caller, dry, roster):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    rid = f"rpt-empty-{seed['run']}"
    await _sql(
        "INSERT INTO org_saved_reports (tenant_key, report_id, title, kind, doc, created_by, updated_by) "
        "VALUES ($1,$2,'Empty report','weekly',$3::jsonb,$4,$4)",
        seed["tk"], rid,
        json.dumps({"id": rid, "kind": "weekly", "scope": "all"}),
        seed["owner"],
    )
    c = as_caller(seed["owner"], seed["org"], "org:admin")
    r = c.post(
        f"/api/me/org-mail/reports/{rid}/send",
        json={"recipients": [{"email": f"empty-{seed['run']}@example.edu"}], "bills": []},
    )
    assert r.status_code == 200, r.text
    token = r.json()["report_url"].split("?t=", 1)[1]
    snap = c.get(f"/api/reports/public/{token}").json()
    assert snap["moved"] == [] and snap["quiet"] == []


# ---------------------------------------------------------------------------
# 5. Report notes from the review desk, exhibits, agendas, official PDF
# ---------------------------------------------------------------------------


async def test_team_note_from_the_bill_page_shows_in_the_general_report(as_caller, roster):
    """Root cause: the bill page's Team note is the review-desk note
    (org_review_entries.note). Reports read only org_bill_notes, so that bill
    showed "Add a note" while bills noted the other way showed theirs."""
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    key = seed["keys"][0]
    await _sql(
        "INSERT INTO org_review_entries (org_id, bill_key, user_id, by_name, status, note) "
        "VALUES ($1,$2,$3,'Ann Admin','screened','Fiscal impact on campus housing.')",
        seed["org"], key, seed["owner"],
    )
    c = as_caller(seed["owner"], seed["org"], "org:admin")
    notes = c.get("/api/org/report-notes", params={"scope": "all", "bill": [f"bill:{key}"]}).json()["notes"]
    assert [n["body"] for n in notes] == ["Fiscal impact on campus housing."]
    assert notes[0]["source"] == "review_desk" and notes[0]["bill_ref"] == f"bill:{key}"


def test_agenda_outline_keeps_the_audited_entity_list_out_of_adjournment():
    text_ = "\n".join([
        "Sen. Chair One", "Senate Chair", "Rep. Chair Two", "House Chair",
        "A G E N D A", "LEGISLATIVE JOINT AUDITING COMMITTEE", "FRIDAY, DECEMBER 4, 2026",
        "A. Call to Order by Chair", "B. Adoption of Minutes",
        "C. Reports of Executive and Standing Committees:", " 1. Executive Committee", " 2. State Agencies",
        "D. Review of Reports:", "1. Special Report, Cybersecurity Incidents, For the Period",
        "July 1, 2025 through June 30, 2026",
        "E. Adjournment", "", "Standing Committee on Counties and Municipalities",
        "City of Example, 2025", "Example Water District", "  December 31, 2025",
    ])
    o = outline(text_)
    assert [i["label"] for i in o["items"]] == ["A", "B", "C", "D", "E"]
    assert o["items"][-1]["title"] == "Adjournment" and o["items"][-1]["children"] == []
    assert o["items"][2]["children"][1]["title"] == "State Agencies"
    assert o["items"][3]["children"][0]["title"].endswith("through June 30, 2026")
    assert o["appendix_title"] == "Standing Committee on Counties and Municipalities"
    assert "City of Example, 2025" in o["appendix"]
    assert "Senate Chair" in o["preamble"]
    assert outline(None) is None and outline("no letters here") is None


def test_docs_page_exhibits_are_read_from_the_meeting_body_only():
    page = """<html><body><nav><a href="/Home/FTPDocument?path=%2FBills%2FVetoBook.pdf">Veto Book</a></nav>
    <div id="meetingBodyWrapper"><b>Agenda Attachments</b><ul>
    <li><a href="/Home/FTPDocument?path=%2FAssembly%2FMeeting&#x2B;Attachments%2F905%2F1%2FExhibit&#x2B;A.pdf">Exhibit A</a> <img alt="pdf"/> PDF</li>
    <li><a href="/Home/FTPDocument?path=%2FAssembly%2FMeeting&#x2B;Attachments%2F905%2F1%2F1.pdf">Agenda</a> PDF</li>
    </ul></div></body></html>"""
    agenda = "https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FAssembly%2FMeeting+Attachments%2F905%2F1%2F1.pdf"
    docs = arkleg_html_calendar._parse_attachments_page(page, agenda)
    assert [d.label for d in docs] == ["Exhibit A"] and docs[0].file_type == "PDF"
    row = """<div role="row"><a href="/Calendars/Attachments?id=57999905" onclick="openModal('attachments', 57999905)">DOCS</a>
    <a href="/Committees/Detail?code=905">Joint Auditing</a></div>"""
    (found,) = arkleg_html_calendar._parse_calendar_html(row)
    assert found.arkleg_meeting_id == "57999"
    assert found.attachments_url == "https://www.arkleg.state.ar.us/Calendars/Attachments?id=57999905"


async def test_docs_pages_fill_rows_without_an_embedded_list(monkeypatch):
    row = arkleg_html_calendar.AgendaDiscovery(
        arkleg_meeting_id="1", agenda_pdf_url=None,
        attachments_url="https://www.arkleg.state.ar.us/Calendars/Attachments?id=1905",
    )

    class R:
        text = ('<div id="meetingBodyWrapper"><ul><li><a href="/Home/FTPDocument?path=%2FX%2FExhibit.pdf">'
                "Exhibit B</a> PDF</li></ul></div>")

    async def fake(url, **_kw):
        return R()

    monkeypatch.setattr(arkleg_html_calendar, "_get_with_retry", fake)
    (out,) = await arkleg_html_calendar.fill_attachments([row])
    assert [d.label for d in out.documents] == ["Exhibit B"]


async def test_bill_detail_and_versions_carry_the_official_pdf(endpoint_client):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    pdf = f"https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F{seed['code']}%2FPublic%2F{seed['hb']}.pdf"
    d = endpoint_client.get(f"/api/bills/{seed['hb']}", params={"session_code": seed["code"]}).json()
    assert d["official_pdf_url"] == pdf and d["pdf_url"] == pdf
    v = endpoint_client.get(f"/api/bills/{seed['hb']}/versions", params={"session_code": seed["code"]}).json()
    assert v["official_pdf_url"] == pdf


# ---------------------------------------------------------------------------
# 6. Video SLA watch
# ---------------------------------------------------------------------------


def _sla_settings(**kw) -> Settings:
    return get_settings().model_copy(update={
        "video_sla_alert_enabled": True, "video_sla_alert_to": "ops@example.org",
        "resend_api_key": "re_test", "org_mail_kill": False, **kw,
    })


def test_stuck_finds_a_transcript_with_no_video_past_two_hours():
    now = datetime(2026, 12, 8, 18, 0, tzinfo=UTC)
    base = {"has_transcript": True, "date": "2026-12-04", "title": "Joint Auditing"}
    rows = [
        {**base, "hearing_id": "a", "has_video": False, "ingest_status": "provisional",
         "ingest_status_at": "2026-12-04T17:00:00Z"},
        {**base, "hearing_id": "b", "has_video": True, "ingest_status": "matched",
         "ingest_status_at": "2026-12-04T17:00:00Z"},
        {**base, "hearing_id": "c", "has_video": False, "ingest_status": "provisional",
         "ingest_status_at": (now - timedelta(minutes=30)).isoformat()},
        {**base, "hearing_id": "d", "has_transcript": False, "has_video": False,
         "ingest_status": "discovered", "ingest_status_at": "2026-12-04T17:00:00Z"},
        # An older media API with no has_video: a provisional row is pending.
        {"hearing_id": "e", "has_transcript": True, "transcript_provisional": True,
         "ingest_status": "provisional", "date": "2026-12-04"},
    ]
    got = [r["hearing_id"] for r in video_sla_watch.stuck(rows, now, _sla_settings())]
    assert got == ["a", "e"]


async def test_sla_watch_alerts_once_then_waits_then_resolves():
    from sqlalchemy.ext.asyncio import create_async_engine

    from tests.conftest import TEST_DB_URL

    eng = create_async_engine(TEST_DB_URL)

    hid = f"h-{uuid.uuid4().hex[:8]}"
    now = datetime.now(UTC)
    stuck = [{"hearing_id": hid, "has_transcript": True, "has_video": False, "ingest_status": "provisional",
              "ingest_status_at": (now - timedelta(days=4)).isoformat(), "date": (now - timedelta(days=4)).date().isoformat(),
              "title": "Example Committee", "sliq_content_id": "123"}]
    sent: list = []

    async def post(payload, idem, _s):
        sent.append(payload)
        return True, "re_1", None

    async def fetch_stuck(_s):
        return stuck

    async def no_gaps(_s, ids):
        return {}

    s = _sla_settings()
    async with eng.connect() as conn:
        out = await video_sla_watch.run_watch(conn, s, now, fetch=fetch_stuck, post=post, fetch_gaps=no_gaps)
        assert out["status"] == "sent" and len(sent) == 1
        assert "Video pending" in sent[0]["subject"] and sent[0]["to"] == ["ops@example.org"]
        assert "speaker names" in sent[0]["text"]
        for dash in ("\u2013", "\u2014"):
            assert dash not in sent[0]["text"]
        out = await video_sla_watch.run_watch(conn, s, now + timedelta(hours=1), fetch=fetch_stuck, post=post, fetch_gaps=no_gaps)
        assert out["status"] == "not_due" and len(sent) == 1
        out = await video_sla_watch.run_watch(conn, s, now + timedelta(hours=25), fetch=fetch_stuck, post=post, fetch_gaps=no_gaps)
        assert out["status"] == "sent" and len(sent) == 2

        async def fetch_ok(_s):
            return [{**stuck[0], "has_video": True, "ingest_status": "matched"}]

        out = await video_sla_watch.run_watch(conn, s, now + timedelta(hours=26), fetch=fetch_ok, post=post, fetch_gaps=no_gaps)
        assert out["status"] == "none_stuck"
        row = (await conn.execute(text("SELECT notify_count, resolved_at FROM video_sla_alerts WHERE hearing_id = :h"),
                                  {"h": hid})).mappings().one()
        assert row["notify_count"] == 2 and row["resolved_at"] is not None
        await conn.execute(text("DELETE FROM video_sla_alerts WHERE hearing_id = :h"), {"h": hid})
        await conn.commit()
    await eng.dispose()


async def test_sla_watch_sends_nothing_without_a_recipient_or_key():
    from sqlalchemy.ext.asyncio import create_async_engine

    from tests.conftest import TEST_DB_URL

    eng = create_async_engine(TEST_DB_URL)

    async def boom(_s):
        raise AssertionError("must not fetch")

    async with eng.connect() as conn:
        s = _sla_settings(video_sla_alert_to="", feedback_digest_to="", ops_alert_email="")
        assert await video_sla_watch.run_watch(conn, s, fetch=boom) == {}
        assert await video_sla_watch.run_watch(conn, _sla_settings(resend_api_key=""), fetch=boom) == {}
    await eng.dispose()


# ---------------------------------------------------------------------------
# 7. Team tiers, Done marking up, per-bill mutes, the Clerk webhook
# ---------------------------------------------------------------------------


def test_tiers_and_viewer_alias():
    assert tier("owner") == tier("admin") == "admin"
    assert tier("editor") == "editor"
    assert tier("viewer") == "team_leader"
    assert org_roles.effective_role("org:member", {"sg_role": "team_leader"}) == "viewer"
    assert org_roles.effective_role("org:member", None, "team_leader") == "viewer"


async def _scope_leader(seed, leader: str, lists: list[str]) -> None:
    await _sql(
        "INSERT INTO org_member_list_scope (org_id, user_id, scoped) VALUES ($1,$2,true)", seed["org"], leader
    )
    for lid in lists:
        await _sql(
            "INSERT INTO watch_list_viewer_grants (org_id, user_id, list_id) VALUES ($1,$2,$3)",
            seed["org"], leader, lid,
        )


async def test_team_leader_marks_up_bills_on_their_lists_only(as_caller, roster):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    leader = f"user_tl_{seed['run']}"
    await _scope_leader(seed, leader, [seed["list"]])
    c = as_caller(leader, seed["org"], "org:viewer")
    me = c.get("/api/me").json()
    assert me["tier"] == "team_leader" and me["can_markup"] is True and me["can_edit_lists"] is False
    on = c.put(f"/api/org/notes/rv|{leader}|{seed['keys'][0]}", json={
        "bill_ref": f"bill:{seed['keys'][0]}", "body": "Needs a fiscal note.", "visibility": "organization",
    })
    assert on.status_code == 200, on.text
    off = c.put(f"/api/org/notes/rv|{leader}|{seed['code']}:HB9", json={
        "bill_ref": f"bill:{seed['code']}:HB9", "body": "Not mine.", "visibility": "organization",
    })
    assert off.status_code == 403 and off.json()["detail"]["code"] == "out_of_scope"
    # Never changes a list.
    r = c.put(f"/api/follows/groups/{seed['list']}?scope=org", json={"label": "x", "items": []})
    assert r.status_code == 403
    r = _notify(c, seed)
    assert r.status_code == 403


async def test_team_leader_done_marking_up_reopens_on_a_new_amendment(as_caller, roster, monkeypatch):
    from legtrack_platform.api import org_review

    async def no_members(_org):
        return []

    monkeypatch.setattr(org_review, "clerk_members", no_members)
    import random

    run = _run()
    sess, bid = uuid.uuid4(), uuid.uuid4()
    for _ in range(20):  # the desk takes real session codes ("2041S3"); find a free one
        code = f"20{random.randint(30, 99)}S{random.randint(1, 9)}"
        try:
            await _sql(
                "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
                "VALUES ($1,$2,2041,'special','Desk test','AR')", sess, code,
            )
            break
        except asyncpg.UniqueViolationError:
            continue
    await _sql(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
        "VALUES ($1,$2,'HB1','H','HB',1,'An act')", bid, sess,
    )
    seed = {"org": f"org_alpha_{run}", "code": code, "hb": "HB1", "keys": [f"{code}:HB1"], "run": run}
    leader = f"user_tl_{seed['run']}"
    c = as_caller(leader, seed["org"], "org:viewer")
    url = f"/api/org/review/bills/{seed['code']}/{seed['hb']}/markup"
    r = c.put(url, json={"done": True})
    assert r.status_code == 200, r.text
    assert r.json()["bill"]["markup"]["done"] is True
    await _sql(
        "INSERT INTO amendments (id, bill_id, amendment_number, chamber, filed_date, status) "
        "VALUES ($1,$2,'1','H',$3,'filed')",
        uuid.uuid4(), await _bill_uuid(seed["code"], seed["hb"]), date(2027, 1, 21),
    )
    desk = c.get("/api/org/review").json()
    m = desk["bills"][seed["keys"][0]]["markup"]
    assert m["done"] is False and m["reopened"] is True and m["newAmendments"] == 1
    assert c.put(url, json={"done": "yes"}).status_code == 400
    # An unscoped team leader may record their own (offline) review too.
    r = c.put(f"/api/org/review/bills/{seed['code']}/{seed['hb']}/review",
              json={"status": "reviewed", "note": "Discussed by phone."})
    assert r.status_code == 200, r.text
    await _sql("DELETE FROM sessions WHERE id = $1", sess)


async def test_per_bill_mute_stops_that_persons_list_mail(as_caller, roster, live):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    _members(roster, seed)
    lead = f"user_lead_{seed['run']}"
    c = as_caller(lead, seed["org"], "org:member")
    assert c.put(f"/api/org/alert-mutes/bill:{seed['keys'][0].lower()}").json() == {
        "bill_ref": seed["keys"][0], "muted": True,
    }
    assert c.get("/api/org/alert-mutes").json()["muted"] == [seed["keys"][0]]
    engine, db = await _db()
    try:
        m = await sources.alert_mutes(db, [seed["tk"]])
        p = sources.Person(f"u:{lead}", "Lee", f"lead-{seed['run']}@example.edu", "now")
        assert m.muted(seed["tk"], p, seed["keys"][0]) and not m.muted(seed["tk"], p, seed["keys"][1])
    finally:
        await db.close()
        await engine.dispose()
    owner = as_caller(seed["owner"], seed["org"], "org:admin")
    monkey_settings = get_settings().model_copy(update={"list_add_notice_delay_seconds": 0})
    import legtrack_platform.api.org_shares as shares

    orig = shares.get_settings
    shares.get_settings = lambda: monkey_settings
    try:
        r = _notify(owner, seed)
    finally:
        shares.get_settings = orig
    assert {x["status"] for x in r.json()["results"]} == {"muted"}
    assert live.sent == []
    c = as_caller(lead, seed["org"], "org:member")
    assert c.delete(f"/api/org/alert-mutes/{seed['keys'][0]}").json()["muted"] is False
    assert c.get("/api/org/alert-mutes").json()["muted"] == []


async def test_clerk_membership_events_persist_and_keep_the_team_leader_tier():
    from legtrack_platform.api.clerk_webhooks import sync_app_role

    org, uid = f"org_alpha_{_run()}", f"user_{_run()}"
    engine, db = await _db()
    try:
        await sync_app_role(db, org, uid, {
            "role": "org:member", "public_metadata": {"sg_role": "team_leader"},
            "public_user_data": {"identifier": "Lead@Example.org"}, "updated_at": 1_800_000_000_000,
        })
        await db.commit()
        row = (await db.execute(text("SELECT role, email FROM org_member_roles WHERE org_id = :o AND user_id = :u"),
                                {"o": org, "u": uid})).mappings().one()
        assert row["role"] == "team_leader" and row["email"] == "lead@example.org"
        # A later updated event that reads the member as a viewer keeps the tier.
        await sync_app_role(db, org, uid, {
            "role": "org:member", "public_metadata": {"sg_role": "viewer"}, "updated_at": 1_800_000_100_000,
        })
        await db.commit()
        assert (await db.execute(text("SELECT role FROM org_member_roles WHERE org_id = :o AND user_id = :u"),
                                 {"o": org, "u": uid})).scalar() == "team_leader"
        # Promoted to editor in Clerk: stored as editor.
        await sync_app_role(db, org, uid, {"role": "org:member", "public_metadata": {}, "updated_at": 1_800_000_200_000})
        await db.commit()
        assert (await db.execute(text("SELECT role FROM org_member_roles WHERE org_id = :o AND user_id = :u"),
                                 {"o": org, "u": uid})).scalar() == "editor"
        await db.execute(text("DELETE FROM org_member_roles WHERE org_id = :o"), {"o": org})
        await db.commit()
    finally:
        await db.close()
        await engine.dispose()


async def test_a_cosponsor_only_amendment_still_alerts(dry):
    """CRITICAL VETO: every filed amendment on a watched bill alerts, a
    cosponsor-only one included. Nothing in this wave narrows that."""
    from tests.test_org_mail import _college as om_college
    from tests.test_org_mail import _run as om_run
    from tests.test_org_mail import _seed as om_seed

    seed = await om_seed(om_run(), route={"def": "now", "people": {}, "added": []})
    aid = uuid.uuid4()
    await _sql(
        "INSERT INTO amendments (id, bill_id, amendment_number, chamber, filed_date, status) "
        "VALUES ($1,$2,'1','H',$3,'filed')",
        aid, seed["bill"], date(2027, 1, 20),
    )
    await _sql(
        "INSERT INTO amendment_texts (id, amendment_id, text_content, extract_status) VALUES ($1,$2,$3,'ok')",
        uuid.uuid4(), aid, "Amend House Bill No. 1.\nAdd Representative Doe as a cosponsor of the bill.\n",
    )
    now = datetime(2027, 1, 20, 15, 0, tzinfo=UTC)
    engine, db = await _db()
    try:
        await jobs.amendment_alerts(db, now, om_college(seed, now - timedelta(hours=1)))
    finally:
        await db.close()
        await engine.dispose()
    sent = await _sql(
        "SELECT kind, to_email FROM org_mail_sends WHERE owner_key = $1", f"user:{seed['clerk']}"
    )
    assert [(r["kind"], r["to_email"]) for r in sent] == [("amend_now", seed["owner"])]


# ---------------------------------------------------------------------------
# Security hardening pass regressions (P0, P1, P2)
# ---------------------------------------------------------------------------


async def test_hidden_bill_blocked_on_all_review_surfaces(as_caller, roster, no_review_mail):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    _members(roster, seed)
    hb_uuid = await _bill_uuid(seed["code"], seed["hb"])
    c = as_caller(seed["owner"], seed["org"], "org:admin")

    created = c.post(
        "/api/reviews",
        json={
            "bill_id": seed["hb"],
            "session_code": seed["code"],
            "recipients": [{"email": "reviewer@example.org", "name": "Sam"}],
        },
    )
    assert created.status_code == 201, created.text
    review_id = created.json()["id"]
    token = created.json()["recipients"][0]["link"].split("?t=", 1)[1]

    # Public GET emits Cache-Control: private, no-store.
    pub = c.get(f"/api/reviews/public/{token}")
    assert pub.status_code == 200
    assert pub.headers.get("cache-control") == "private, no-store"

    # Leave a comment before hiding so comment alerts can be checked too.
    assert (
        c.post(
            f"/api/reviews/public/{token}/comments",
            json={"body": "Looks good", "name": "Sam"},
        ).status_code
        == 201
    )

    await _hide(hb_uuid)

    # Public surfaces refuse hidden bill.
    assert c.get(f"/api/reviews/public/{token}").status_code == 404
    assert c.post(f"/api/reviews/public/{token}/opened").status_code == 404
    assert (
        c.post(
            f"/api/reviews/public/{token}/comments",
            json={"body": "After hide", "name": "Sam"},
        ).status_code
        == 404
    )
    # Creating a new review on a hidden bill fails (_resolve_bill).
    assert (
        c.post(
            "/api/reviews",
            json={
                "bill_id": seed["hb"],
                "session_code": seed["code"],
                "recipients": [{"email": "other@example.org"}],
            },
        ).status_code
        == 404
    )
    # Sender & org review listings omit hidden bills (_load).
    assert review_id not in {r["id"] for r in c.get("/api/me/reviews").json()["reviews"]}
    assert review_id not in {r["id"] for r in c.get("/api/org/reviews").json()["reviews"]}
    # Comment alerts omit hidden bills.
    owner_uid = (
        await _sql("SELECT id FROM users WHERE clerk_user_id = $1", seed["owner"])
    )[0]["id"]
    engine, db = await _db()
    try:
        alerts = await reviews.list_comment_alerts(db, [seed["tk"]], 50, sender_id=owner_uid)
        assert not [a for a in alerts if a["payload"]["review_id"] == review_id]
    finally:
        await db.close()
        await engine.dispose()


async def test_scoped_team_leader_note_scope_and_multilist_reports(as_caller, roster):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    run, org, tk = seed["run"], seed["org"], seed["tk"]
    list_a = seed["list"]
    list_b = f"my-other-{run}"
    leader = f"user_tl_{run}"
    await _sql(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) "
        "VALUES ($1,$2,'Other',$3::jsonb)",
        tk,
        list_b,
        json.dumps({"v": 1, "list": {"id": list_b, "name": "Other", "bills": [seed["keys"][1]]}}),
    )
    await _sql(
        "INSERT INTO org_member_list_scope (org_id, user_id, scoped) VALUES ($1,$2,true)",
        org,
        leader,
    )
    await _sql(
        "INSERT INTO watch_list_viewer_grants (org_id, user_id, list_id) VALUES ($1,$2,$3)",
        org,
        leader,
        list_a,
    )
    # Seed a note scoped to list_b authored by the leader (e.g. before scoping changed).
    hb_ref = f"bill:{seed['keys'][0]}"
    await _sql(
        "INSERT INTO org_bill_notes (tenant_key, note_id, bill_ref, author_id, author_name, "
        "visibility, body, scope, revision) VALUES ($1,'n-unassigned',$2,$3,'Lead','organization','old',$4,1)",
        tk,
        hb_ref,
        leader,
        list_b,
    )
    # Seed single-list (allowed) and multi-list (includes unassigned list_b) saved reports.
    for rid, doc in (
        ("rpt-ok", {"scope": list_a, "scopes": [list_a], "title": "Allowed"}),
        ("rpt-leak", {"scope": list_a, "scopes": [list_a, list_b], "title": "Multi"}),
    ):
        await _sql(
            "INSERT INTO org_saved_reports (tenant_key, report_id, title, kind, doc, created_by, updated_by) "
            "VALUES ($1,$2,$3,'weekly',$4::jsonb,$5,$5)",
            tk,
            rid,
            doc["title"],
            json.dumps(doc),
            seed["owner"],
        )

    c = as_caller(leader, org, "org:viewer")
    # Writing a note scoped to an unassigned list is refused.
    r_bad = c.put(
        "/api/org/notes/n-new-bad",
        json={"bill_ref": hb_ref, "body": "sneaky", "visibility": "organization", "scope": list_b},
    )
    assert r_bad.status_code == 403
    # Updating or deleting a prior note scoped to an unassigned list is refused.
    r_upd = c.put(
        "/api/org/notes/n-unassigned",
        json={"bill_ref": hb_ref, "body": "changed", "visibility": "organization", "scope": list_a},
    )
    assert r_upd.status_code in (403, 404)
    assert c.delete("/api/org/notes/n-unassigned").status_code == 404
    # Writing a note scoped to their allowed list succeeds.
    r_ok = c.put(
        "/api/org/notes/n-new-ok",
        json={"bill_ref": hb_ref, "body": "ok", "visibility": "organization", "scope": list_a},
    )
    assert r_ok.status_code == 200, r_ok.text

    # Multi-list saved report referencing list_b is excluded from workspace and saved-reports.
    ws_rpts = {r["id"] for r in c.get("/api/org/workspace").json()["reports"]}
    assert "rpt-ok" in ws_rpts and "rpt-leak" not in ws_rpts
    list_rpts = {r["id"] for r in c.get("/api/org/saved-reports").json()["items"]}
    assert "rpt-ok" in list_rpts and "rpt-leak" not in list_rpts


async def _seed_desk_pair() -> dict:
    import random

    run = _run()
    sess, bill_hb, bill_sb, tenant = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    code = ""
    for _ in range(30):
        code = f"20{random.randint(30, 99)}S{random.randint(1, 9)}"
        try:
            await _sql(
                "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
                "VALUES ($1,$2,2041,'special','Hardening test','AR')",
                sess,
                code,
            )
            break
        except asyncpg.UniqueViolationError:
            continue
    hb, sb = "HB101", "SB102"
    org, owner = f"org_sec_{run}", f"user_sec_{run}"
    tk, lid = f"org:{org}", f"my-sec-{run}"
    await _sql(
        "INSERT INTO tenants (id, clerk_org_id, name) VALUES ($1,$2,$3)",
        tenant,
        org,
        "Example Organization",
    )
    await _sql(
        "INSERT INTO users (id, clerk_user_id, email, tenant_id) VALUES ($1,$2,$3,$4)",
        uuid.uuid4(),
        owner,
        f"owner-{run}@example.edu",
        tenant,
    )
    for bid, measure, kind, num, title in (
        (bill_hb, hb, "HB", 101, "An act concerning housing"),
        (bill_sb, sb, "SB", 102, "An act concerning tuition"),
    ):
        await _sql(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, status) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,'In committee')",
            bid,
            sess,
            measure,
            kind[0],
            kind,
            num,
            title,
        )
    keys = [f"{code}:{hb}", f"{code}:{sb}"]
    await _sql(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) "
        "VALUES ($1,$2,'List A',$3::jsonb)",
        tk,
        lid,
        json.dumps({"v": 1, "list": {"id": lid, "name": "List A", "bills": keys}}),
    )
    return {
        "run": run,
        "sess": sess,
        "code": code,
        "hb": hb,
        "sb": sb,
        "hb_uuid": bill_hb,
        "sb_uuid": bill_sb,
        "org": org,
        "owner": owner,
        "owner_email": f"owner-{run}@example.edu",
        "tk": tk,
        "list": lid,
        "keys": keys,
    }


async def test_scoped_team_leader_read_isolation_and_org_reviews_membership(
    as_caller, roster, no_review_mail, monkeypatch
):
    from legtrack_platform.api import org_review

    async def no_members(_org):
        return []

    monkeypatch.setattr(org_review, "clerk_members", no_members)
    seed = await _seed_desk_pair()
    try:
        run, org, tk = seed["run"], seed["org"], seed["tk"]
        _members(roster, seed)
        hb_key, sb_key = seed["keys"][0], seed["keys"][1]
        list_a = seed["list"]
        list_b = f"my-b-{run}"
        leader = f"user_tl_{run}"
        # Put ONLY hb_key on list_a, and ONLY sb_key on list_b.
        await _sql(
            "UPDATE tenant_watch_groups SET app_state = $1::jsonb WHERE tenant_key = $2 AND watchlist_id = $3",
            json.dumps({"v": 1, "list": {"id": list_a, "name": "List A", "bills": [hb_key]}}),
            tk,
            list_a,
        )
        await _sql(
            "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) "
            "VALUES ($1,$2,'List B',$3::jsonb)",
            tk,
            list_b,
            json.dumps({"v": 1, "list": {"id": list_b, "name": "List B", "bills": [sb_key]}}),
        )
        await _sql(
            "INSERT INTO org_member_list_scope (org_id, user_id, scoped) VALUES ($1,$2,true)",
            org,
            leader,
        )
        await _sql(
            "INSERT INTO watch_list_viewer_grants (org_id, user_id, list_id) VALUES ($1,$2,$3)",
            org,
            leader,
            list_a,
        )

        admin = as_caller(seed["owner"], org, "org:admin")
        # Configure a section and refer both bills to it on the review desk.
        assert (
            admin.put(
                "/api/org/review/sections",
                json={"sections": [{"id": "higher-ed", "name": "Higher Ed"}]},
            ).status_code
            == 200
        )
        for measure, note in ((seed["hb"], "HB desk note"), (seed["sb"], "SB desk note")):
            assert (
                admin.put(
                    f"/api/org/review/bills/{seed['code']}/{measure}/review",
                    json={"status": "reviewed", "note": note},
                ).status_code
                == 200
            )
            assert (
                admin.put(
                    f"/api/org/review/bills/{seed['code']}/{measure}/referral",
                    json={"sections": ["higher-ed"], "kind": "comment"},
                ).status_code
                == 200
            )
            assert (
                admin.post(
                    "/api/reviews",
                    json={
                        "bill_id": measure,
                        "session_code": seed["code"],
                        "recipients": [{"email": f"rev-{measure.lower()}@example.org"}],
                    },
                ).status_code
                == 201
            )
        # Add general org_bill_notes on SB as well.
        await _sql(
            "INSERT INTO org_bill_notes (tenant_key, note_id, bill_ref, author_id, author_name, "
            "visibility, body, revision) VALUES ($1,'n-sb',$2,$3,'Admin','organization','Secret SB note',1)",
            tk,
            f"bill:{sb_key}",
            seed["owner"],
        )

        tl = as_caller(leader, org, "org:viewer")
        desk_bills = set(tl.get("/api/org/review").json()["bills"])
        assert hb_key in desk_bills and sb_key not in desk_bills

        sec_bills = {b["key"] for b in tl.get("/api/org/review/sections/higher-ed/report").json()["bills"]}
        assert hb_key in sec_bills and sb_key not in sec_bills

        org_revs = {
            f"{r['bill']['session_code']}:{r['bill']['bill_id']}"
            for r in tl.get("/api/org/reviews").json()["reviews"]
        }
        assert hb_key in org_revs and sb_key not in org_revs

        rep_notes = tl.get("/api/org/report-notes?scope=all").json()["notes"]
        assert any(hb_key in n["bill_ref"] for n in rep_notes)
        assert not any(sb_key in n["bill_ref"] for n in rep_notes)

        # The workspace read holds the same line: stances, general notes and reviewer
        # feedback on a bill that is on none of their lists stay out.
        admin = as_caller(seed["owner"], org, "org:admin")
        for key in (hb_key, sb_key):
            ref = f"bill:{key}"
            assert (
                admin.put(f"/api/org/bills/{ref}", json={"position": "oppose"}).status_code == 200
            )
            assert (
                admin.put(
                    f"/api/org/feedback-requests/rq-{key.replace(':', '-')}", json={"doc": {"key": ref}}
                ).status_code
                == 200
            )
            assert (
                admin.put(f"/api/org/feedback-positions/{ref}", json={"doc": {"x": 1}}).status_code
                == 200
            )
        await _sql(
            "INSERT INTO org_bill_notes (tenant_key, note_id, bill_ref, author_id, author_name, "
            "visibility, body, revision) VALUES ($1,'n-own',$2,$3,'Leader','personal','Mine',1)",
            tk,
            f"bill:{sb_key}",
            leader,
        )
        full = admin.get("/api/org/workspace").json()
        tl = as_caller(leader, org, "org:viewer")
        mine = tl.get("/api/org/workspace").json()
        for part in ("bills", "feedback_requests", "feedback_positions"):
            assert hb_key in json.dumps(mine[part]) and sb_key not in json.dumps(mine[part]), part
            assert sb_key in json.dumps(full[part]), part
        for path in ("feedback-requests", "feedback-positions"):
            got = json.dumps(tl.get(f"/api/org/{path}").json())
            assert hb_key in got and sb_key not in got, path
        assert {n["body"] for n in mine["notes"] if sb_key in n["bill_ref"]} == {"Mine"}

        # Unverified org member is refused on GET /api/org/reviews.
        unverified = as_caller(f"user_unv_{run}", org, "")
        assert unverified.get("/api/org/reviews").status_code == 403
    finally:
        await _sql("DELETE FROM sessions WHERE id = $1", seed["sess"])


async def test_remaining_hide_bill_leaks_closed(as_caller, roster, live, no_review_mail, monkeypatch):
    from legtrack_platform.api import org_review
    from legtrack_platform.workers import review_reminders

    async def no_members(_org):
        return []

    monkeypatch.setattr(org_review, "clerk_members", no_members)
    seed = await _seed_desk_pair()
    try:
        _members(roster, seed)
        run, org, tk = seed["run"], seed["org"], seed["tk"]
        hb_key, sb_key = seed["keys"][0], seed["keys"][1]
        hb_uuid = seed["hb_uuid"]

        c = as_caller(seed["owner"], org, "org:admin")
        # Create review, feedback request/position, share, and desk review on HB before hiding.
        created = c.post(
            "/api/reviews",
            json={
                "bill_id": seed["hb"],
                "session_code": seed["code"],
                "recipients": [{"email": "reviewer@example.org", "name": "Sam"}],
            },
        ).json()
        rid = created["id"]
        rec_id = created["recipients"][0]["id"]
        await _sql(
            "INSERT INTO org_feedback_requests (tenant_key, request_id, bill_ref, review_id, closed, doc) "
            "VALUES ($1,'fr-hb',$2,$3,false,$4::jsonb)",
            tk,
            hb_key,
            uuid.UUID(rid),
            json.dumps(
                {
                    "key": hb_key,
                    "review_id": rid,
                    "due": "2027-01-25",
                    "people": [{"rid": rec_id}],
                }
            ),
        )
        await _sql(
            "INSERT INTO org_feedback_positions (tenant_key, bill_ref, doc) VALUES ($1,$2,'{}'::jsonb)",
            tk,
            hb_key,
        )
        assert (
            c.post(
                "/api/org/shares",
                json={
                    "ref": f"bill:{hb_key}",
                    "recipients": [{"email": f"lead-{run}@example.edu", "name": "Lee Lead"}],
                },
            ).status_code
            == 200
        )
        assert (
            c.put(
                f"/api/org/review/bills/{seed['code']}/{seed['hb']}/review",
                json={"status": "reviewed", "note": "Before hide"},
            ).status_code
            == 200
        )

        await _hide(hb_uuid)

        # 1. Nudge refuses hidden bill.
        assert c.post(f"/api/me/reviews/{rid}/recipients/{rec_id}/nudge", json={}).status_code == 404

        # 2. Review reminders skip hidden bill.
        engine, db = await _db()
        try:
            open_revs = await review_reminders.open_reviewers(db, datetime(2027, 1, 20, 12, tzinfo=UTC))
            assert not [r for r in open_revs if str(r.recipient_id) == rec_id]
            # 5. Single-bill desk read (_bills with keys=[...]) filters hidden bill.
            assert await org_review._bills(db, org, keys=[hb_key]) == {}
        finally:
            await db.close()
            await engine.dispose()

        # 3. Shares GET omits hidden bill and POST refuses hidden bill.
        assert c.get("/api/org/shares").json()["shares"] == []
        assert (
            c.post(
                "/api/org/shares",
                json={
                    "ref": f"bill:{hb_key}",
                    "recipients": [{"email": f"lead-{run}@example.edu"}],
                },
            ).status_code
            == 404
        )

        # 4. notify_added with delay <= 0 enforces hidden-bill and bill-on-list checks.
        monkeypatch.setattr(
            org_shares,
            "get_settings",
            lambda: get_settings().model_copy(update={"list_add_notice_delay_seconds": 0}),
        )
        r_hid = _notify(c, seed)
        assert r_hid.status_code == 200 and r_hid.json().get("skipped") == "hidden"
        assert r_hid.json()["sent_count"] == 0
        # Remove SB from list and verify delay=0 skips not_on_list.
        await _sql(
            "UPDATE tenant_watch_groups SET app_state = $1::jsonb WHERE tenant_key = $2 AND watchlist_id = $3",
            json.dumps({"v": 1, "list": {"id": seed["list"], "name": "Higher education", "bills": []}}),
            tk,
            seed["list"],
        )
        r_off = c.post(
            f"/api/org/lists/{seed['list']}/notify-added",
            json={
                "list_name": "Higher education",
                "bill_ref": sb_key,
                "recipients": [{"email": f"lead-{run}@example.edu"}],
            },
        )
        assert r_off.status_code == 200 and r_off.json().get("skipped") == "not_on_list"
        assert r_off.json()["sent_count"] == 0

        # 5. Workspace & collection endpoints filter hidden feedback requests/positions.
        assert not [r for r in c.get("/api/org/feedback-requests").json()["items"] if r["id"] == "fr-hb"]
        assert not [r for r in c.get("/api/org/feedback-positions").json()["items"] if r["id"] == hb_key]
        ws_data = c.get("/api/org/workspace").json()
        assert not [r for r in ws_data["feedback_requests"] if r["id"] == "fr-hb"]
        assert not [r for r in ws_data["feedback_positions"] if r["id"] == hb_key]
    finally:
        await _sql("DELETE FROM sessions WHERE id = $1", seed["sess"])


async def test_crlf_stripping_and_https_pdf_guard(live):
    from legtrack_platform.org_mail import send
    from legtrack_platform.workers import version_identity as vi

    run = _run()
    org = f"org_crlf_{run}"
    await _sql(
        "INSERT INTO tenants (id, clerk_org_id, name) VALUES ($1,$2,$3)",
        uuid.uuid4(),
        org,
        "Alpha\r\nBcc: evil@example.org",
    )
    engine, db = await _db()
    try:
        disp = await sources.org_display_name(db, org)
        assert disp and "\r" not in disp and "\n" not in disp
        st = await send.deliver(
            db,
            send.Message(
                kind="teammate_share",
                dedupe_key=f"crlf-test-{run}",
                to="ok@example.org",
                subject="Hello\r\nBcc: evil@example.org",
                html="<p>Hi</p>",
                text="Hi",
                org_name="Alpha\r\nOrg",
            ),
        )
        assert st == "sent"
        assert "\r" not in live.sent[-1]["payload"]["subject"]
        assert "\n" not in live.sent[-1]["payload"]["subject"]
    finally:
        await db.close()
        await engine.dispose()

    # Verify version_identity & templates HTTPS scheme guard.
    assert vi.stable_link("javascript:alert(1)") is None
    assert vi.stable_link("http://example.org/bill.pdf") is None
    assert vi.stable_link("https://example.org/bill.pdf") == "https://example.org/bill.pdf"

    for bad_pdf in ("javascript:alert(1)", "http://arkleg.state.ar.us/x.pdf", "data:text/html,hi"):
        r1 = templates.feedback_email(
            "request",
            to="a@example.org",
            first_name="A",
            sender_name="S",
            org_name="Org",
            bill_id="HB1",
            bill_title="T",
            question=None,
            note=None,
            due_text=None,
            link="https://app.stategov.io/",
            expires_text=None,
            pdf_url=bad_pdf,
        )
        assert bad_pdf not in r1.html and bad_pdf not in r1.text
        r2 = templates.review_invitation_email(
            to="a@example.org",
            first_name="A",
            sender_name="S",
            org_name="Org",
            bill_id="HB1",
            bill_title="T",
            question=None,
            note=None,
            link="https://app.stategov.io/",
            expires_text=None,
            pdf_url=bad_pdf,
        )
        assert bad_pdf not in r2.html and bad_pdf not in r2.text
        r3 = templates.watchlist_added_email(
            to="a@example.org",
            first_name="A",
            adder_name="S",
            org_name="Org",
            list_name="L",
            bill_id="HB1",
            bill_title="T",
            link="https://app.stategov.io/",
            pdf_url=bad_pdf,
        )
        assert bad_pdf not in r3.html and bad_pdf not in r3.text


async def test_clerk_org_name_strips_crlf_and_client_ip_uses_rightmost_xff(monkeypatch):
    import httpx
    from starlette.requests import Request

    class _FakeResp:
        status_code = 200

        def json(self):
            return {"name": "Gamma\r\nHeader: bad"}

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def get(self, *_a, **_k):
            return _FakeResp()

    monkeypatch.setattr(
        org_roles,
        "get_settings",
        lambda: get_settings().model_copy(update={"clerk_secret_key": "sk_test"}),
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_k: _FakeClient())
    org_roles.reset_caches()
    name = await _REAL_CLERK_ORG_NAME(f"org_crlf_live_{_run()}")
    assert name == "Gamma Header: bad"
    assert "\r" not in name and "\n" not in name

    req = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/reviews/public/x",
            "headers": [(b"x-forwarded-for", b"198.51.100.1, 203.0.113.9")],
            "client": ("127.0.0.1", 12345),
        }
    )
    assert reviews._client_ip(req) == "203.0.113.9"
    req_direct = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/reviews/public/x",
            "headers": [],
            "client": ("10.0.0.5", 12345),
        }
    )
    assert reviews._client_ip(req_direct) == "10.0.0.5"


async def test_revoke_review_audit_records_bill_id(as_caller, roster, no_review_mail):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    _members(roster, seed)
    c = as_caller(seed["owner"], seed["org"], "org:admin")
    created = c.post(
        "/api/reviews",
        json={
            "bill_id": seed["hb"],
            "session_code": seed["code"],
            "recipients": [{"email": "reviewer@example.org"}],
        },
    ).json()
    rid = created["id"]
    assert c.delete(f"/api/me/reviews/{rid}").status_code == 200
    ev = await _sql(
        "SELECT detail FROM org_audit_events WHERE tenant_key = $1 AND action = 'review.revoke'",
        seed["tk"],
    )
    assert ev and json.loads(ev[0]["detail"]) == {"bill": seed["hb"]}


async def test_outside_reviewer_fails_closed_and_mutes_require_verified_membership(
    as_caller, monkeypatch
):
    assert org_roles.metadata_role({"sg_role": "outside_reviewer"}) == "viewer"
    assert org_roles.effective_role("org:member", app_role="outside_reviewer") == "viewer"

    org = f"org_or_{_run()}"
    uid = f"user_or_{_run()}"
    await _sql(
        "INSERT INTO org_member_roles (org_id, user_id, role) VALUES ($1,$2,'outside_reviewer')",
        org,
        uid,
    )
    engine, db = await _db()
    try:
        overlaid = await org_roles.overlay_app_roles(db, org, [{"user_id": uid, "role": "editor"}])
        assert overlaid == [{"user_id": uid, "role": "viewer"}]
    finally:
        await db.close()
        await engine.dispose()
    org_roles.reset_caches()
    assert await org_roles.lower_to_viewer(org, uid, "editor") == "viewer"
    await _sql("DELETE FROM org_member_roles WHERE org_id = $1", org)

    # Org alert mutes require verified membership when ws.is_org.
    unverified = as_caller(f"user_unv_{_run()}", org, "")
    assert unverified.get("/api/org/alert-mutes").status_code == 403
    assert unverified.put("/api/org/alert-mutes/2027R:HB1001").status_code == 403
    assert unverified.delete("/api/org/alert-mutes/2027R:HB1001").status_code == 403
    # Personal workspace still works.
    personal = as_caller(f"user_solo_{_run()}")
    assert personal.put("/api/org/alert-mutes/2027R:HB1001").status_code == 200
    assert personal.get("/api/org/alert-mutes").json()["muted"] == ["2027R:HB1001"]
    assert personal.delete("/api/org/alert-mutes/2027R:HB1001").status_code == 200
