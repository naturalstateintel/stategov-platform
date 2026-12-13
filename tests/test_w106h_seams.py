# ruff: noqa: F811  (pytest fixtures imported from shared test modules)
"""Wave 106H seam closers: the official PDF in every review invitation, the
review page's explicit "opened" call, the email-code sign-in line, a note on a
watch-list add, one party letter per legislator, and team-leader scope on
review links.

Every fixture is generic (example.org addresses, made-up names). Mail never
leaves the process: org mail runs dry or against a fake Resend.
"""

from __future__ import annotations

import json
import uuid
from datetime import date

import asyncpg
import pytest

from legtrack_platform import org_roles
from legtrack_platform.api import org_shares, reviews
from legtrack_platform.org_mail import templates
from legtrack_platform.party import party_code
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

PDF_PREFIX = "https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F"


async def _sql(q: str, *args):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(q, *args)
    finally:
        await conn.close()


@pytest.fixture(autouse=True)
def _no_clerk(monkeypatch):
    async def _none(*_a, **_k):
        return None

    monkeypatch.setattr(org_roles, "clerk_member_role", _none)
    monkeypatch.setattr(org_roles, "clerk_org_name", _none)
    org_roles.reset_caches()
    yield
    org_roles.reset_caches()


@pytest.fixture
def review_mail(monkeypatch):
    sent: list = []

    async def fake(to, subject, html, text_body):
        sent.append((to, subject, html, text_body))
        return True

    async def no_name(_sub):
        return None

    monkeypatch.setattr(reviews, "_deliver", fake)
    monkeypatch.setattr(reviews, "_clerk_name", no_name)
    reviews.reset_rate_limits()
    yield sent
    reviews.reset_rate_limits()


def _send(c, seed, bill: str | None = None, **extra):
    return c.post("/api/reviews", json={
        "bill_id": bill or seed["hb"], "session_code": seed["code"],
        "recipients": [{"email": "reviewer@example.org", "name": "Rae Reviewer"}],
        **extra,
    })


def _token(sent: dict) -> str:
    link = sent["recipients"][0]["link"]
    assert "#" not in link
    return link.split("?t=", 1)[1]


def _anonymous():
    from legtrack_platform.auth import get_clerk_claims
    from legtrack_platform.main import app

    app.dependency_overrides.pop(get_clerk_claims, None)


# ---------------------------------------------------------------------------
# 1. The official FTPDocument PDF in every review invitation
# ---------------------------------------------------------------------------


def test_feedback_request_and_nudge_carry_the_official_pdf():
    pdf = PDF_PREFIX + "2027R%2FPublic%2FHB1001.pdf"
    for kind in ("request", "nudge"):
        r = templates.feedback_email(
            kind, to="reviewer@example.org", first_name="Rae", sender_name="Sam Sender",
            org_name="Example Org", bill_id="HB1001", bill_title="An act", question=None,
            note=None, due_text=None, link="https://app.stategov.io/review.html?t=tok",
            expires_text=None, pdf_url=pdf,
        )
        assert f"Official PDF: {pdf}" in r.text
        assert "Open the bill and answer: https://app.stategov.io/review.html?t=tok" in r.text
        assert pdf.replace("&", "&amp;") in r.html
        assert "Bills/Detail" not in r.html + r.text
    bare = templates.feedback_email(
        "request", to="reviewer@example.org", first_name=None, sender_name="Sam Sender",
        org_name=None, bill_id="HB1001", bill_title=None, question=None, note=None,
        due_text=None, link="https://app.stategov.io/review.html?t=tok", expires_text=None,
    )
    assert "Official PDF" not in bare.text + bare.html


async def test_feedback_request_email_links_the_ftpdocument_pdf(
    as_caller, roster, review_mail, monkeypatch
):
    from legtrack_platform.org_mail import api as org_mail_api

    seen: list = []
    real = templates.feedback_email

    def spy(*a, **k):
        r = real(*a, **k)
        seen.append(r)
        return r

    monkeypatch.setattr(org_mail_api.templates, "feedback_email", spy)
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    c = as_caller(seed["owner"])
    r = _send(c, seed, purpose="feedback")
    assert r.status_code == 201, r.text
    (msg,) = seen
    assert f"Official PDF: {PDF_PREFIX}{seed['code']}%2FPublic%2F{seed['hb']}.pdf" in msg.text
    assert "review.html?t=" in msg.text
    assert "review.html#" not in msg.text
    assert "Bills/Detail" not in msg.text + msg.html


async def test_review_invitation_email_links_the_ftpdocument_pdf(
    as_caller, roster, review_mail, monkeypatch
):
    s = reviews.get_settings().model_copy(update={
        "review_email_enabled": True, "resend_api_key": "re_test", "email_link_secret": "x" * 32,
    })
    monkeypatch.setattr(reviews, "get_settings", lambda: s)
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    c = as_caller(seed["owner"])
    assert _send(c, seed).status_code == 201
    (_to, _subject, html, text_body) = review_mail[0]
    assert f"Official PDF: {PDF_PREFIX}{seed['code']}%2FPublic%2F{seed['hb']}.pdf" in text_body
    assert "Bills/Detail" not in html + text_body


# ---------------------------------------------------------------------------
# 2. GET is read only; the page records an open with POST .../opened
# ---------------------------------------------------------------------------


async def _opened(rid: uuid.UUID):
    return (await _sql("SELECT status, opened_at FROM review_recipients WHERE id = $1", rid))[0]


async def test_get_never_stamps_opened_and_post_opened_is_idempotent(
    as_caller, roster, review_mail, endpoint_client
):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    c = as_caller(seed["owner"])
    sent = _send(c, seed).json()
    rid, token = uuid.UUID(sent["recipients"][0]["id"]), _token(sent)
    _anonymous()

    # A scanner prefetching ten times, and a browser, change nothing.
    for ua in ["Proofpoint URL Defense"] * 10 + ["Mozilla/5.0 (Macintosh)"]:
        r = endpoint_client.get(f"/api/reviews/public/{token}", headers={"User-Agent": ua})
        assert r.status_code == 200
    assert (await _opened(rid))["opened_at"] is None

    # A scanner or a browser prefetch calling the open endpoint stamps nothing.
    for headers in ({"User-Agent": "Proofpoint URL Defense"}, {"Sec-Purpose": "prefetch"},
                    {"User-Agent": ""}):
        assert endpoint_client.post(f"/api/reviews/public/{token}/opened", headers=headers).status_code == 204
    assert (await _opened(rid))["opened_at"] is None

    # The page, once it is showing to a person: 204, stamped once.
    r = endpoint_client.post(f"/api/reviews/public/{token}/opened")
    assert r.status_code == 204 and r.content == b""
    first = (await _opened(rid))["opened_at"]
    assert first is not None
    # Again, and by the short path: still the first time, still open.
    assert endpoint_client.post(f"/api/reviews/{token}/opened").status_code == 204
    row = await _opened(rid)
    assert row["opened_at"] == first and row["status"] == "active"


async def test_opened_on_a_bad_or_closed_link(as_caller, roster, review_mail, endpoint_client):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    c = as_caller(seed["owner"])
    sent = _send(c, seed).json()
    token = _token(sent)
    assert c.delete(f"/api/me/reviews/{sent['id']}").status_code == 200
    _anonymous()
    assert endpoint_client.post(f"/api/reviews/public/{token}/opened").status_code == 410
    assert endpoint_client.post("/api/reviews/public/not-a-token/opened").status_code == 404
    assert endpoint_client.post(f"/api/reviews/{'x' * 32}/opened").status_code == 404


async def test_a_comment_counts_as_an_open(as_caller, roster, review_mail, endpoint_client):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    c = as_caller(seed["owner"])
    sent = _send(c, seed).json()
    rid, token = uuid.UUID(sent["recipients"][0]["id"]), _token(sent)
    _anonymous()
    r = endpoint_client.post(f"/api/reviews/public/{token}/comments", json={"body": "Looks fine."})
    assert r.status_code == 201, r.text
    assert (await _opened(rid))["opened_at"] is not None


# ---------------------------------------------------------------------------
# 3. One line on email-code sign-in
# ---------------------------------------------------------------------------

CODE_LINE = "Sign in anytime with your email code at app.stategov.io."


def test_member_invite_email_has_the_code_line_once():
    r = templates.member_invite_email(
        to="new.lead@example.org", admin_name="Ada Admin", org_name="Example Org",
        role_label="a team leader", link="https://clerk.example/accept?ticket=t",
    )
    assert r.subject == "Join Example Org on StateGov"
    assert r.text.count(CODE_LINE) == 1 and r.html.count(CODE_LINE) == 1
    assert "Ada Admin invited you to Example Org on StateGov as a team leader." in r.text
    assert "Accept the invitation: https://clerk.example/accept?ticket=t" in r.text
    assert "password" not in r.text.lower()
    for ch in ("\u2014", "\u2013"):
        assert ch not in r.text + r.html + r.subject


def test_signin_link_email_says_email_code_not_password():
    r = templates.signin_link_email(
        to="lead@example.org", first_name="Lee", admin_name="Ada Admin", org_name="Example Org",
        link="https://app.stategov.io/signin.html?__clerk_ticket=t", minutes=60,
    )
    assert r.text.count(CODE_LINE) == 1
    assert "password" not in r.text.lower()


# ---------------------------------------------------------------------------
# 4. A note on a watch-list add
# ---------------------------------------------------------------------------


def _members(roster, seed):
    roster[seed["org"]] = [
        {"user_id": seed["owner"], "name": "Esther Example", "email": seed["owner_email"], "role": "admin"},
        {"user_id": f"user_lead_{seed['run']}", "name": "Lee Lead",
         "email": f"lead-{seed['run']}@example.edu", "role": "editor"},
    ]


def _notify(c, seed, **extra):
    return c.post(f"/api/org/lists/{seed['list']}/notify-added", json={
        "list_name": "Higher education", "bill_ref": seed["keys"][0],
        "recipients": [{"email": f"lead-{seed['run']}@example.edu", "name": "Lee Lead"}],
        **extra,
    })


async def _flush() -> dict:
    engine, db = await _db()
    try:
        return await org_shares.flush_list_add_notices(db)
    finally:
        await db.close()
        await engine.dispose()


def _queue_now(monkeypatch, seconds: int):
    s = org_shares.get_settings().model_copy(update={"list_add_notice_delay_seconds": seconds})
    monkeypatch.setattr(org_shares, "get_settings", lambda: s)


async def test_notify_added_note_is_queued_trimmed_and_shown(as_caller, roster, live, monkeypatch):
    _queue_now(monkeypatch, 300)
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    _members(roster, seed)
    c = as_caller(seed["owner"], seed["org"], "org:admin")
    note = "  Watch section 3:\n the fee change hits our campuses.\x07  "
    r = _notify(c, seed, note=note)
    assert r.status_code == 200 and r.json()["queued"] is True, r.text
    # A second add in the wait, with no note, keeps the first note.
    assert _notify(c, seed).json()["queued"] is True
    (row,) = await _sql("SELECT payload FROM org_list_add_notices WHERE tenant_key = $1", seed["tk"])
    payload = json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]
    assert payload["note"] == "Watch section 3:\n the fee change hits our campuses."

    await _sql("UPDATE org_list_add_notices SET due_at = now() - interval '1 second' WHERE tenant_key = $1",
               seed["tk"])
    assert (await _flush()).get("sent") == 1
    (msg,) = [m["payload"] for m in live.sent]
    assert "Note from Esther Example:\nWatch section 3:\n the fee change hits our campuses." in msg["text"]
    assert "the fee change hits our campuses." in msg["html"]
    assert "border-left:3px solid" in msg["html"]
    assert "\x07" not in msg["text"]


async def test_notify_added_without_a_note_has_no_callout(as_caller, roster, live, monkeypatch):
    _queue_now(monkeypatch, 0)
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    _members(roster, seed)
    c = as_caller(seed["owner"], seed["org"], "org:admin")
    r = _notify(c, seed, note="   ")
    assert r.status_code == 200 and r.json()["sent_count"] == 1, r.text
    (msg,) = [m["payload"] for m in live.sent]
    assert "Note" not in msg["text"]
    assert _notify(c, seed, note="x" * 4001).status_code == 422


def test_watchlist_email_note_escapes_html():
    r = templates.watchlist_added_email(
        to="lead@example.org", first_name="Lee", adder_name=None, org_name="Example Org",
        list_name="Budget", bill_id="HB1", bill_title="An act", link="https://app.stategov.io/",
        note="<b>fees</b> & more",
    )
    assert "&lt;b&gt;fees&lt;/b&gt; &amp; more" in r.html and "<b>fees" not in r.html
    assert "Note:\n<b>fees</b> & more" in r.text


# ---------------------------------------------------------------------------
# 5. One party letter
# ---------------------------------------------------------------------------


def test_party_code_normalizes():
    cases = {
        "R": "R", "r": "R", "Rep": "R", "Republican": "R", "Republican Party": "R", "(R)": "R",
        "D": "D", "dem": "D", "Democrat": "D", "Democratic": "D", "Democratic Party": "D",
        "I": "I", "Ind": "I", "Independent": "I", "L": "L", "Libertarian": "L", "Green": "G",
        "Constitution": "C", "": None, "  ": None, None: None,
    }
    for raw, want in cases.items():
        assert party_code(raw) == want, raw


async def test_legislator_endpoints_serve_the_party_letter(endpoint_client):
    run = uuid.uuid4().hex[:8]
    rows = [("Rep", "R"), ("d", "D"), ("IND", "I"), (None, None)]
    ids = []
    for i, (raw, _want) in enumerate(rows):
        lid = uuid.uuid4()
        ids.append(lid)
        await _sql(
            "INSERT INTO legislators (id, jurisdiction, arkleg_member_id, full_name, chamber, party) "
            "VALUES ($1,'AR',$2,$3,'house',$4)",
            lid, f"W106H{run}{i}", f"Zz{run} Member{i}", raw,
        )
    try:
        out = endpoint_client.get(f"/api/legislators?q=Zz{run}").json()
        got = {x["arkleg_member_id"]: x["party"] for x in out}
        assert got == {f"W106H{run}{i}": want for i, (_raw, want) in enumerate(rows)}
        for lid, (_raw, want) in zip(ids, rows, strict=True):
            assert endpoint_client.get(f"/api/legislators/{lid}").json()["party"] == want
    finally:
        await _sql("DELETE FROM legislators WHERE id = ANY($1::uuid[])", ids)


# ---------------------------------------------------------------------------
# 6. Team leaders: review links on their lists only; close their own links
# ---------------------------------------------------------------------------


async def _scope_leader(seed, leader: str, lists: list[str]) -> None:
    await _sql(
        "INSERT INTO org_member_list_scope (org_id, user_id, scoped) VALUES ($1,$2,true)", seed["org"], leader
    )
    for lid in lists:
        await _sql(
            "INSERT INTO watch_list_viewer_grants (org_id, user_id, list_id) VALUES ($1,$2,$3)",
            seed["org"], leader, lid,
        )


async def _leader_list(seed) -> str:
    """A second organization list holding only the session's HB."""
    lid = f"tl-{seed['run']}"
    lst = {"id": lid, "name": "Leader list", "bills": [seed["keys"][0]]}
    await _sql(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) VALUES ($1,$2,$3,$4::jsonb)",
        seed["tk"], lid, "Leader list", json.dumps({"v": 1, "list": lst}),
    )
    return lid


async def _status(rid: str) -> list[str]:
    return [r["status"] for r in await _sql(
        "SELECT status FROM review_recipients WHERE request_id = $1", uuid.UUID(rid))]


async def test_scoped_team_leader_sends_review_links_only_on_their_lists(
    as_caller, roster, review_mail
):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    leader = f"user_tl_{seed['run']}"
    await _scope_leader(seed, leader, [await _leader_list(seed)])
    c = as_caller(leader, seed["org"], "org:viewer")
    on = _send(c, seed, seed["hb"])
    assert on.status_code == 201, on.text
    # SB is on the organization's main list, which this leader was not given.
    off = _send(c, seed, seed["sb"])
    assert off.status_code == 403 and off.json()["detail"]["code"] == "out_of_scope"
    off = _send(c, seed, seed["sb"], purpose="feedback")
    assert off.status_code == 403
    # Notes and mark-up the same way.
    r = c.put(f"/api/org/notes/rv|{leader}|{seed['keys'][1]}", json={
        "bill_ref": f"bill:{seed['keys'][1]}", "body": "Not mine.", "visibility": "organization",
    })
    assert r.status_code == 403 and r.json()["detail"]["code"] == "out_of_scope"


async def test_team_leader_closes_own_link_never_an_admins(as_caller, roster, review_mail):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    leader = f"user_tl_{seed['run']}"
    await _scope_leader(seed, leader, [await _leader_list(seed)])

    admin = as_caller(seed["owner"], seed["org"], "org:admin")
    theirs = _send(admin, seed, seed["hb"]).json()

    c = as_caller(leader, seed["org"], "org:viewer")
    mine = _send(c, seed, seed["hb"]).json()
    # Their own link: closed.
    r = c.delete(f"/api/me/reviews/{mine['id']}")
    assert r.status_code == 200, r.text
    assert r.json()["recipients"][0]["status"] == "revoked"
    assert await _status(mine["id"]) == ["revoked"]
    # One recipient of their own link, too (already closed: still 200).
    rec = mine["recipients"][0]["id"]
    assert c.delete(f"/api/me/reviews/{mine['id']}?recipient_id={rec}").status_code == 200
    # An admin's link: not theirs, never closed.
    r = c.delete(f"/api/me/reviews/{theirs['id']}")
    assert r.status_code == 404
    assert await _status(theirs["id"]) == ["active"]
    ev = await _sql(
        "SELECT actor_id FROM org_audit_events WHERE tenant_key = $1 AND action = 'review.revoke'", seed["tk"]
    )
    assert [e["actor_id"] for e in ev] == [leader, leader]


async def test_team_leader_whose_membership_is_unconfirmed_cannot_close(
    as_caller, roster, review_mail, monkeypatch
):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    leader = f"user_tl_{seed['run']}"
    c = as_caller(leader, seed["org"], "org:viewer")
    mine = _send(c, seed, seed["hb"]).json()
    # The session loses its role (no token role, Clerk cannot confirm).
    c = as_caller(leader, seed["org"], "")
    r = c.delete(f"/api/me/reviews/{mine['id']}")
    assert r.status_code == 403
    assert await _status(mine["id"]) == ["active"]
