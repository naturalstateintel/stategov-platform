"""Bill reviews (api/reviews.py): send a bill to anyone, they comment with no login.

Every test runs against the real routes and the test database. Mail never
leaves the process: org mail's one Resend call is replaced by a fake that records
what would have been sent, and the tests prove it records nothing while
REVIEW_EMAIL_ENABLED is off.
"""

from __future__ import annotations

import time
import types
import uuid
from datetime import date

import asyncpg
import httpx
import pytest

from legtrack_platform import org_roles
from legtrack_platform.api import reviews, tenant_watch
from legtrack_platform.auth import get_clerk_claims, get_clerk_user_id, get_or_create_user
from legtrack_platform.config import get_settings
from legtrack_platform.main import app
from legtrack_platform.org_mail import send
from legtrack_platform.review_text import bill_lines, find_line, find_section
from legtrack_platform.review_tokens import seal, token_hash, unseal
from tests.conftest import TEST_DB_DSN

BILL_TEXT = "\n".join(
    [
        "Stricken language would be deleted from and underlined language would be added to present law. ",
        "Act 2 of the Fiscal Session ",
        "*JAR101* 04/01/2026 2:34:56 PM JAR101 ",
        "State of Arkansas     1 ",
        "95th General Assembly  A Bill     2 ",
        "Fiscal Session, 2026  HOUSE BILL 1001 3 ",
        " 4 ",
        "For An Act To Be Entitled 5 ",
        "AN ACT TO MAKE AN APPROPRIATION FOR 2026. 6 ",
        " 7 ",
        " SECTION 1. APPROPRIATION - HOUSE EXPENSES.  There is hereby 8 ",
        "appropriated the sum of 9 ",
        "ITEM 1 EXPENSES 2025-2026 $1,250,000 10 ",
        "  HB1001 ",
        " 2 04/01/2026 2:34:56 PM JAR101 ",
        " SECTION 2. TRANSFERS.  If the Speaker determines 1 ",
        "that a transfer is needed. 2 ",
        " 3 ",
        " 4 ",
    ]
)


class FakeMail:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def __call__(self, payload, idem):
        self.sent.append({**payload, "to": payload["to"][0], "idem": idem})
        return True, f"re_{len(self.sent)}", None


@pytest.fixture
def mail(monkeypatch) -> FakeMail:
    fake = FakeMail()
    monkeypatch.setattr(send, "resend_post", fake)

    async def _no_name(_sub):
        return None

    monkeypatch.setattr(reviews, "_clerk_name", _no_name)
    reviews.reset_rate_limits()
    yield fake
    reviews.reset_rate_limits()


@pytest.fixture
def email_on(monkeypatch):
    """Turn review mail on for one test, with a fake Resend key. The fake
    sender still catches every message."""
    s = get_settings().model_copy(
        update={"review_email_enabled": True, "resend_api_key": "re_test_fake",
                "org_mail_mode": "live", "org_mail_kill": False, "org_mail_only_to": "",
                "alert_email_only_to": ""}
    )
    monkeypatch.setattr(reviews, "get_settings", lambda: s)
    monkeypatch.setattr(send, "get_settings", lambda: s)
    return s


@pytest.fixture
async def as_caller(endpoint_client):
    who: dict = {}
    callers = set()

    async def _claims() -> dict:
        return dict(who)

    app.dependency_overrides[get_clerk_claims] = _claims

    def set_caller(sub: str, org: str | None = None, role: str = "org:admin"):
        callers.add(sub)
        who.clear()
        who["sub"] = sub
        if org:
            who.update(org_id=org, org_role=role)
        return endpoint_client

    yield set_caller
    app.dependency_overrides.pop(get_clerk_claims, None)
    await _sql("DELETE FROM users WHERE clerk_user_id = ANY($1::text[])", list(callers))


@pytest.fixture
async def review_seed():
    """Own a session and its bill, versions, texts and dependent reviews for one test."""
    run = uuid.uuid4().hex[:8]
    session_code = f"R{run}"
    sess, bill = uuid.uuid4(), uuid.uuid4()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,2026,'regular',$3)",
            sess, session_code, "Review Test Session",
        )
        measure = f"HB{1_000_000 + int(run[:5], 16)}"
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "VALUES ($1,$2,$3,'H','HB',$4,'An act for the House')",
            bill, sess, measure, int(measure[2:]),
        )
        doc_base = int(run[:6], 16) * 10
        draft, chaptered = uuid.uuid4(), uuid.uuid4()
        await conn.execute(
            "INSERT INTO bill_versions (id, bill_id, doc_id, version_label, filed_date) "
            "VALUES ($1,$2,$3,'Draft',$4), ($5,$2,$6,'Chaptered',$7)",
            draft, bill, doc_base + 1, date(2026, 4, 1), chaptered, doc_base + 2, date(2026, 4, 16),
        )
        await conn.execute(
            "INSERT INTO bill_version_texts (id, bill_version_id, text_content, char_count, "
            "extract_status, extractor) VALUES ($1,$2,$3,$4,'ok','pypdf')",
            uuid.uuid4(), chaptered, BILL_TEXT, len(BILL_TEXT),
        )
        yield run, {"session": session_code, "measure": measure, "bill": bill,
                    "draft_doc": doc_base + 1, "doc": doc_base + 2}
    finally:
        try:
            await conn.execute("DELETE FROM sessions WHERE id = $1", sess)
        finally:
            await conn.close()


async def _sql(query: str, *args):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(query, *args)
    finally:
        await conn.close()


def _send(c, seed, emails, **extra):
    body = {
        "bill_id": seed["measure"],
        "session_code": seed["session"],
        "recipients": [{"email": e} for e in emails],
        **extra,
    }
    return c.post("/api/reviews", json=body)


def _token(link: str) -> str:
    assert "#" not in link
    return link.split("?t=", 1)[1]


# ---------------------------------------------------------------------------
# Text parsing
# ---------------------------------------------------------------------------


def test_bill_lines_numbers_pages_and_sections():
    lines = bill_lines(BILL_TEXT)
    assert lines[0] == {"p": None, "n": None, "t": "Act 2 of the Fiscal Session", "s": None}
    # Stamps, the legend and the running header are gone.
    assert not any("JAR101" in ln["t"] or "Stricken" in ln["t"] or ln["t"] == "HB1001" for ln in lines)
    one = find_line(lines, 1, 8)
    assert one["t"].startswith(" SECTION 1. APPROPRIATION") and one["s"] == "1"
    # A dollar figure at the end of a line is content, not a line number.
    assert find_line(lines, 1, 10)["t"].endswith("$1,250,000")
    # Line numbers restart on page 2.
    assert find_line(lines, 2, 1)["s"] == "2"
    assert find_line(lines, 2, 2)["t"] == "that a transfer is needed."
    # Trailing empty numbered lines are dropped.
    assert find_line(lines, 2, 4) is None
    assert find_section(lines, "2")["n"] == 1
    assert bill_lines(None) == [] and bill_lines("") == []


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_with_email_off_returns_links_and_sends_nothing(as_caller, mail, review_seed):
    run, seed = review_seed
    c = as_caller(f"user_rv_{run}")
    r = _send(c, seed, ["Ann@Example.com", "ann@example.com ", "bo@example.org"],
              note="Can you check section 2?", sender_name="Tal S")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["email_sent"] is False
    # Deduplicated, normalized, one open link each.
    assert [x["email"] for x in body["recipients"]] == ["ann@example.com", "bo@example.org"]
    for x in body["recipients"]:
        assert x["status"] == "open" and x["emailed_at"] is None
        assert x["link"].startswith(get_settings().review_page_url + "?t=")
        assert "#" not in x["link"]
        assert len(_token(x["link"])) >= 30
    # The newest readable version is the one sent.
    assert body["doc_id"] == seed["doc"] and body["version_label"] == "Chaptered"
    assert body["sender_name"] == "Tal S" and body["note"] == "Can you check section 2?"
    assert mail.sent == []


@pytest.mark.asyncio
async def test_create_validates(as_caller, mail, review_seed):
    run, seed = review_seed
    c = as_caller(f"user_rv_{run}")
    r = _send(c, seed, ["fine@example.com", "not-an-email"])
    assert r.status_code == 422 and r.json()["detail"]["code"] == "bad_email"
    assert r.json()["detail"]["emails"] == ["not-an-email"]
    assert c.post("/api/reviews", json={"bill_id": seed["measure"], "recipients": []}).status_code == 422
    too_many = [f"p{i}@example.com" for i in range(reviews.MAX_RECIPIENTS + 1)]
    assert _send(c, seed, too_many).status_code == 422
    r = c.post("/api/reviews", json={"bill_id": "HB999999999", "session_code": seed["session"],
                                     "recipients": [{"email": "a@example.com"}]})
    assert r.status_code == 404 and r.json()["detail"]["code"] == "bill_not_found"
    r = _send(c, seed, ["a@example.com"], doc_id=1)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "version_not_found"
    # Nothing was stored by any refused send.
    rows = await _sql(
        "SELECT 1 FROM review_requests r JOIN users u ON u.id = r.sender_user_id "
        "WHERE u.clerk_user_id = $1", f"user_rv_{run}",
    )
    assert rows == []


def test_create_needs_sign_in(endpoint_client):
    r = endpoint_client.post("/api/reviews", json={"bill_id": "HB1", "recipients": [{"email": "a@b.co"}]})
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_daily_cap_and_burst_limit(as_caller, mail, monkeypatch, review_seed):
    run, seed = review_seed
    c = as_caller(f"user_rv_{run}")
    for batch in range(reviews.DAILY_RECIPIENT_CAP // reviews.MAX_RECIPIENTS):
        emails = [f"b{batch}x{i}@example.com" for i in range(reviews.MAX_RECIPIENTS)]
        assert _send(c, seed, emails).status_code == 201
    r = _send(c, seed, ["one.more@example.com"])
    assert r.status_code == 429 and r.json()["detail"]["code"] == "daily_cap"

    reviews.reset_rate_limits()
    monkeypatch.setattr(reviews, "SENDS_PER_WINDOW", 1)
    c2 = as_caller(f"user_rv2_{run}")
    assert _send(c2, seed, ["x@example.com"]).status_code == 201
    r = _send(c2, seed, ["y@example.com"])
    assert r.status_code == 429 and r.json()["detail"]["code"] == "rate_limited"
    assert "Retry-After" in r.headers


# ---------------------------------------------------------------------------
# The public page
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_public_page_shows_bill_and_only_what_the_sender_wrote(as_caller, mail, endpoint_client, review_seed):
    run, seed = review_seed
    sub = f"user_rv_{run}"
    c = as_caller(sub)
    await _sql("INSERT INTO users (id, clerk_user_id, email) VALUES ($1, $2, $3) ON CONFLICT DO NOTHING",
               uuid.uuid4(), sub, f"sender-{run}@firm.example")
    sent = _send(c, seed, ["ann@example.com", "bo@example.org"], note="Please look at the transfers.",
                 question="Is section 2 too broad?", sender_name="Tal S").json()
    tok = _token(sent["recipients"][0]["link"])

    app.dependency_overrides.pop(get_clerk_claims, None)
    r = endpoint_client.get(f"/api/reviews/public/{tok}")
    assert r.status_code == 200, r.text
    page = r.json()
    assert page["sender_name"] == "Tal S"
    assert page["note"] == "Please look at the transfers."
    assert page["question"] == "Is section 2 too broad?"
    assert page["bill"]["bill_id"] == seed["measure"]
    assert page["version"]["label"] == "Chaptered" and page["version"]["doc_id"] == seed["doc"]
    assert {"p": 2, "n": 2, "t": "that a transfer is needed.", "s": None} in page["lines"]
    assert page["comments"] == []
    flat = r.text
    # Nothing about the sender beyond their name and words; no other recipient.
    assert f"sender-{run}@firm.example" not in flat
    assert "bo@example.org" not in flat and "ann@example.com" not in flat
    # The GET is read only (W106H); the page records the open itself.
    opened = await _sql("SELECT opened_at FROM review_recipients WHERE token_hash = $1", token_hash(tok))
    assert opened[0]["opened_at"] is None
    assert endpoint_client.post(f"/api/reviews/public/{tok}/opened").status_code == 204
    opened = await _sql("SELECT opened_at FROM review_recipients WHERE token_hash = $1", token_hash(tok))
    assert opened[0]["opened_at"] is not None


@pytest.mark.asyncio
async def test_tokens_are_stored_hashed_and_sealed_never_plain(as_caller, mail, endpoint_client, monkeypatch, review_seed):
    run, seed = review_seed
    c = as_caller(f"user_rv_{run}")
    sent = _send(c, seed, ["ann@example.com"]).json()
    tok = _token(sent["recipients"][0]["link"])
    cols = {r["column_name"] for r in await _sql(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'review_recipients'"
    )}
    assert "token" not in cols
    row = (await _sql("SELECT * FROM review_recipients WHERE id = $1", uuid.UUID(sent["recipients"][0]["id"])))[0]
    assert row["token_hash"] == token_hash(tok)
    assert tok not in {str(v) for v in row.values()}
    assert unseal(row["token_sealed"]) == tok
    assert unseal(row["token_sealed"], secret="another-secret") is None
    # The sender can copy the link again later.
    assert c.get(f"/api/me/reviews/{sent['id']}").json()["recipients"][0]["link"] == sent["recipients"][0]["link"]

    # With no secret set: no sealed copy, the send still returns its link, and the link opens.
    from legtrack_platform import review_tokens

    monkeypatch.setattr(review_tokens, "get_settings", lambda: types.SimpleNamespace(email_link_secret=""))
    assert seal(tok) is None
    sent = _send(c, seed, ["bo@example.org"]).json()
    link = sent["recipients"][0]["link"]
    assert link and c.get(f"/api/me/reviews/{sent['id']}").json()["recipients"][0]["link"] is None
    assert endpoint_client.get(f"/api/reviews/public/{_token(link)}").status_code == 200


@pytest.mark.asyncio
async def test_public_page_without_text_still_opens(as_caller, mail, endpoint_client, review_seed):
    run, seed = review_seed
    c = as_caller(f"user_rv_{run}")
    sent = _send(c, seed, ["a@example.com"], doc_id=seed["draft_doc"]).json()
    assert sent["version_label"] == "Draft"
    page = endpoint_client.get(f"/api/reviews/public/{_token(sent['recipients'][0]['link'])}").json()
    # The Draft has no text: the page reads the bill's current readable
    # version (the same pick the reader makes) instead of opening blank, and
    # says which version was sent.
    assert page["lines"] and page["version"]["label"] == "Chaptered"
    assert page["version"]["is_sent_version"] is False
    assert page["version"]["sent_version_label"] == "Draft"


def test_public_page_unknown_and_malformed_tokens(endpoint_client, mail):
    assert endpoint_client.get("/api/reviews/public/short").status_code == 404
    r = endpoint_client.get(f"/api/reviews/public/{'x' * 32}")
    assert r.status_code == 404 and r.json()["detail"]["code"] == "not_found"


@pytest.mark.asyncio
async def test_revoked_and_expired_links_close(as_caller, mail, endpoint_client, review_seed):
    run, seed = review_seed
    c = as_caller(f"user_rv_{run}")
    sent = _send(c, seed, ["a@example.com", "b@example.com"]).json()
    tok_a, tok_b = (_token(x["link"]) for x in sent["recipients"])

    # Revoke one person's link only.
    r = c.delete(f"/api/me/reviews/{sent['id']}", params={"recipient_id": sent["recipients"][0]["id"]})
    assert r.status_code == 200
    assert [x["status"] for x in r.json()["recipients"]] == ["revoked", "open"]
    r = endpoint_client.get(f"/api/reviews/public/{tok_a}")
    assert r.status_code == 410 and r.json()["detail"]["code"] == "revoked"
    assert endpoint_client.post(f"/api/reviews/public/{tok_a}/comments", json={"body": "hi"}).status_code == 410

    await _sql("UPDATE review_recipients SET expires_at = now() - interval '1 minute' WHERE token_hash = $1", token_hash(tok_b))
    r = endpoint_client.get(f"/api/reviews/public/{tok_b}")
    assert r.status_code == 410 and r.json()["detail"]["code"] == "expired"

    # Another account cannot see or revoke this send.
    other = as_caller(f"user_other_{run}")
    assert other.get(f"/api/me/reviews/{sent['id']}").status_code == 404
    assert other.delete(f"/api/me/reviews/{sent['id']}").status_code == 404


# ---------------------------------------------------------------------------
# Comments
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_comments_anchor_and_come_back_to_the_sender(as_caller, mail, endpoint_client, review_seed):
    run, seed = review_seed
    sub = f"user_rv_{run}"
    c = as_caller(sub)
    sent = _send(c, seed, ["ann@example.com"], sender_name="Tal S").json()
    tok = _token(sent["recipients"][0]["link"])
    pub = f"/api/reviews/public/{tok}/comments"

    r = endpoint_client.post(pub, json={"body": "Looks right overall.", "name": "Ann"})
    assert r.status_code == 201 and r.json()["where"] == "the whole bill"
    r = endpoint_client.post(pub, json={"body": "Too broad.", "anchor": "line:2-2"})
    assert r.status_code == 201
    assert r.json()["quote"] == "that a transfer is needed." and r.json()["where"] == "page 2, line 2"
    r = endpoint_client.post(pub, json={"body": "Fine.", "anchor": "section:1"})
    assert r.status_code == 201 and r.json()["quote"].startswith("SECTION 1.")

    for bad in ("line:9-9", "section:7", "line:x", "page:1"):
        r = endpoint_client.post(pub, json={"body": "x", "anchor": bad})
        assert r.status_code == 422 and r.json()["detail"]["code"] == "bad_anchor"
    assert endpoint_client.post(pub, json={"body": "   "}).json()["detail"]["code"] == "empty"
    r = endpoint_client.post(pub, json={"body": "y" * (reviews.COMMENT_MAX + 1)})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "too_long"

    # The reviewer sees their own comments when they come back.
    page = endpoint_client.get(f"/api/reviews/public/{tok}").json()
    assert [x["where"] for x in page["comments"]] == ["the whole bill", "page 2, line 2", "section 1"]

    # The sender sees them, newest first, with a new count, then marks them read.
    mine = as_caller(sub).get("/api/me/reviews").json()
    item = next(x for x in mine["reviews"] if x["id"] == sent["id"])
    assert item["comment_count"] == 3 and item["new_count"] == 3
    assert item["comments"][0]["where"] == "section 1"
    assert item["comments"][-1]["reviewer_name"] == "Ann"
    assert item["comments"][1]["recipient_email"] == "ann@example.com"
    assert as_caller(sub).post(f"/api/me/reviews/{sent['id']}/seen").status_code == 204
    one = as_caller(sub).get(f"/api/me/reviews/{sent['id']}").json()
    assert one["new_count"] == 0
    # Email off: no sender notice either.
    assert mail.sent == []


@pytest.mark.asyncio
async def test_guest_comment_alert_payload_and_seen(as_caller, mail, monkeypatch, review_seed):
    run, seed = review_seed
    sub = f"user_rv_{run}"
    c = as_caller(sub)
    # Mark-seen must resolve the sender instead of endpoint_client's fixed user.
    monkeypatch.delitem(app.dependency_overrides, get_or_create_user)
    monkeypatch.setitem(app.dependency_overrides, get_clerk_user_id, lambda: sub)
    sent = _send(c, seed, ["ann@example.com"]).json()
    url = f"/api/reviews/public/{_token(sent['recipients'][0]['link'])}/comments"
    body = "Please check the allocation. " * 10
    reply = c.post(url, json={"name": "Ann", "anchor": "line:2-2", "body": body})
    assert reply.status_code == 201, reply.text
    comment = reply.json()
    alert, = c.get("/api/me/alerts").json()
    assert alert["event_type"] == "review_comment"
    assert alert["id"] == comment["id"]
    assert alert["created_at"] == comment["created_at"]
    assert (alert["bill_id"], alert["title"], alert["session_code"], alert["jurisdiction"]) == (
        seed["measure"], "An act for the House", seed["session"], "AR",
    )
    assert alert["payload"] == {
        "review_id": sent["id"], "comment_id": comment["id"], "reviewer_name": "Ann",
        "anchor": "line", "page": 2, "line": 2, "section": comment["section"],
        "where": "page 2, line 2", "quote": "that a transfer is needed.", "snippet": body[:240],
    }
    # The alert carries the same anchor and quote the review view shows.
    shown = next(x for x in c.get(f"/api/me/reviews/{sent['id']}").json()["comments"]
                 if x["id"] == comment["id"])
    assert {k: alert["payload"][k] for k in ("anchor", "page", "line", "section", "where", "quote")} == {
        k: shown[k] for k in ("anchor", "page", "line", "section", "where", "quote")}
    assert alert["dispatched_at"] is None and alert["read"] is False
    mark = c.post("/api/me/alerts/seen", json={"at": comment["created_at"]})
    assert mark.status_code == 200, mark.text
    assert c.get("/api/me/alerts").json()[0]["read"] is True
    later = c.post(url, json={"body": "One more point."}).json()
    newest, older = c.get("/api/me/alerts").json()
    assert newest["id"] == later["id"] and newest["read"] is False
    assert older["id"] == comment["id"] and older["read"] is True
    assert newest["payload"]["reviewer_name"] == "ann@example.com"
    assert newest["payload"]["where"] == "the whole bill"
    assert newest["payload"]["anchor"] == "bill"
    assert (newest["payload"]["page"], newest["payload"]["line"], newest["payload"]["quote"]) == (None, None, None)
    assert await _sql("SELECT id FROM alert_events WHERE bill_id = $1", seed["bill"]) == []


@pytest.mark.asyncio
async def test_guest_comment_alert_workspace_visibility_and_limit(as_caller, mail, monkeypatch, review_seed):
    run, seed = review_seed
    sender, org = f"user_sender_{run}", f"org_{run}"

    def send_reply(c):
        sent = _send(c, seed, [], recipients=[{"email": "ann@example.com", "name": "Ann"}]).json()
        url = f"/api/reviews/public/{_token(sent['recipients'][0]['link'])}/comments"
        reply = c.post(url, json={"body": "Looks right.", "anchor": "section:1"})
        assert reply.status_code == 201, reply.text
        return reply.json()["id"]

    private = send_reply(as_caller(sender))
    first = send_reply(as_caller(sender, org))
    watch_id = uuid.uuid4()
    await _sql(
        "INSERT INTO alert_events (id, tenant_key, bill_id, event_type) "
        "VALUES ($1, $2, $3, 'status_changed')", watch_id, f"org:{org}", seed["bill"],
    )
    latest = send_reply(as_caller(sender, org))
    assert [a["id"] for a in as_caller(sender, org).get("/api/me/alerts").json()] == [
        latest, str(watch_id), first, private,
    ]
    assert [a["id"] for a in as_caller(sender).get("/api/me/alerts").json()] == [latest, first, private]
    member = as_caller(f"user_member_{run}", org)
    shared = member.get("/api/me/alerts").json()
    assert [a["id"] for a in shared] == [latest, str(watch_id), first]
    assert shared[0]["payload"]["where"] == "section 1"
    assert shared[0]["payload"]["anchor"] == "section" and shared[0]["payload"]["section"] == "1"
    assert shared[0]["payload"]["quote"].startswith("SECTION 1.")
    assert len(shared[0]["payload"]["quote"]) <= 400
    assert shared[0]["payload"]["reviewer_name"] == "Ann"
    assert member.get("/api/me/alerts?limit=2").json() == shared[:2]
    for workspace in (None, f"org_other_{run}"):
        assert as_caller(f"user_other_{run}", workspace).get("/api/me/alerts").json() == []

    monkeypatch.setattr(tenant_watch, "get_settings", lambda: types.SimpleNamespace(app_sync_token="test"))
    headers = {"x-stateleg-service-token": "test"}

    def tenant_ids(key, limit=50):
        response = member.get(f"/api/tenants/{key}/alerts?limit={limit}", headers=headers)
        assert response.status_code == 200, response.text
        return [a["id"] for a in response.json()]

    assert tenant_ids(f"org:{org}", limit=2) == [latest, str(watch_id)]
    assert tenant_ids(f"user:{sender}") == [private]
    assert tenant_ids(f"org:org_other_{run}") == []


@pytest.mark.asyncio
async def test_honeypot_stores_nothing(as_caller, mail, endpoint_client, review_seed):
    run, seed = review_seed
    sent = _send(as_caller(f"user_rv_{run}"), seed, ["a@example.com"]).json()
    tok = _token(sent["recipients"][0]["link"])
    r = endpoint_client.post(f"/api/reviews/public/{tok}/comments",
                             json={"body": "buy now", "website": "http://spam.example"})
    assert r.status_code == 201
    rows = await _sql("SELECT 1 FROM review_comments WHERE request_id = $1", uuid.UUID(sent["id"]))
    assert rows == []


@pytest.mark.asyncio
async def test_comment_caps(as_caller, mail, endpoint_client, monkeypatch, review_seed):
    run, seed = review_seed
    sent = _send(as_caller(f"user_rv_{run}"), seed, ["a@example.com"]).json()
    pub = f"/api/reviews/public/{_token(sent['recipients'][0]['link'])}/comments"
    monkeypatch.setattr(reviews, "COMMENTS_PER_LINK", 2)
    assert endpoint_client.post(pub, json={"body": "one"}).status_code == 201
    assert endpoint_client.post(pub, json={"body": "two"}).status_code == 201
    r = endpoint_client.post(pub, json={"body": "three"})
    assert r.status_code == 429 and r.json()["detail"]["code"] == "link_full"
    reviews.reset_rate_limits()
    monkeypatch.setattr(reviews, "COMMENTS_PER_IP_WINDOW", 1)
    endpoint_client.post(pub, json={"body": "x"})
    r = endpoint_client.post(pub, json={"body": "y"})
    assert r.status_code == 429 and r.json()["detail"]["code"] == "rate_limited"


def test_body_size_cap(endpoint_client, mail):
    r = endpoint_client.post(
        f"/api/reviews/public/{'x' * 32}/comments",
        content=b"{" + b" " * (70 * 1024) + b"}",
        headers={"content-type": "application/json"},
    )
    assert r.status_code == 413


# ---------------------------------------------------------------------------
# Email on
# ---------------------------------------------------------------------------


@pytest.fixture
async def suppressed_email():
    email = f"gone-{uuid.uuid4().hex}@example.com"
    await _sql("INSERT INTO email_suppressions (email, source) VALUES ($1, 'link')", email)
    yield email
    await _sql("DELETE FROM email_suppressions WHERE email = $1", email)


@pytest.mark.asyncio
async def test_email_on_sends_invitation_and_honors_unsubscribe(as_caller, mail, email_on, review_seed, suppressed_email):
    run, seed = review_seed
    c = as_caller(f"user_rv_{run}")
    r = _send(c, seed, ["ann@example.com", suppressed_email],
              note="Can you <b>check</b> this?", sender_name="Tal S")
    assert r.status_code == 201
    body = r.json()
    assert body["email_sent"] is True
    assert [m["to"] for m in mail.sent] == ["ann@example.com"]
    msg = mail.sent[0]
    assert msg["subject"] == f"Tal S asked for your comments on {seed['measure']}"
    link = body["recipients"][0]["link"]
    assert link in msg["text"] and link in msg["html"]
    assert "Unsubscribe" in msg["text"]
    # The note is escaped in the HTML part.
    assert "&lt;b&gt;check&lt;/b&gt;" in msg["html"] and "<b>check</b>" not in msg["html"]
    assert body["recipients"][0]["emailed_at"] is not None
    assert body["recipients"][1]["emailed_at"] is None


@pytest.mark.asyncio
async def test_sender_notice_needs_their_email_turned_on(as_caller, mail, email_on, endpoint_client, review_seed):
    run, seed = review_seed
    sub = f"user_rv_{run}"
    c = as_caller(sub)
    # Email explicitly off: new accounts default to email_enabled=true, and this
    # test covers the opt-out branch before turning it on.
    await _sql("INSERT INTO users (id, clerk_user_id, email, email_enabled) VALUES ($1, $2, $3, false) "
               "ON CONFLICT (clerk_user_id) DO UPDATE SET email_enabled = false",
               uuid.uuid4(), sub, f"sender-{run}@example.com")
    sent = _send(c, seed, ["ann@example.com"], sender_name="Tal S").json()
    mail.sent.clear()
    pub = f"/api/reviews/public/{_token(sent['recipients'][0]['link'])}/comments"

    # The sender's account has email off: nothing goes out.
    assert endpoint_client.post(pub, json={"body": "First thought."}).status_code == 201
    assert mail.sent == []

    await _sql("UPDATE users SET email_enabled = true WHERE clerk_user_id = $1", sub)
    assert endpoint_client.post(pub, json={"body": "Second thought.", "name": "Ann",
                                           "anchor": "line:2-2"}).status_code == 201
    assert [m["to"] for m in mail.sent] == [f"sender-{run}@example.com"]
    assert "page 2, line 2" in mail.sent[0]["text"] and "Second thought." in mail.sent[0]["text"]

    # A reply goes to the reviewer. The note carries no signed link a reply would quote.
    note = mail.sent[0]
    assert note["reply_to"] == "ann@example.com" and note["from"].startswith("StateGov <")
    assert "List-Unsubscribe" in note["headers"]
    for part in (note["text"], note["html"]):
        assert "unsubscribe?token=" not in part and "review.html" not in part
        assert "Email settings" in part

    # A third comment inside the window does not mail again.
    assert endpoint_client.post(pub, json={"body": "Third."}).status_code == 201
    assert len(mail.sent) == 1


def test_typed_line_breaks_survive_in_the_html_part():
    from legtrack_platform.org_mail.templates import review_comment_email

    r = review_comment_email(
        to="a@example.com", who="Ann", bill_id="HB1", where="the bill", comment="One <b>\nTwo",
        link="https://app.stategov.io/", settings_url="https://app.stategov.io/",
    )
    assert "One &lt;b&gt;<br>Two" in r.html and "One <b>\nTwo" in r.text


async def _account(sub: str, email: str) -> None:
    await _sql("INSERT INTO users (id, clerk_user_id, email) VALUES ($1, $2, $3) "
               "ON CONFLICT (clerk_user_id) DO UPDATE SET email = $3", uuid.uuid4(), sub, email)


@pytest.mark.parametrize("purpose", ["review", "feedback"])
@pytest.mark.asyncio
async def test_a_request_reads_as_person_to_person_mail(as_caller, mail, email_on, review_seed, purpose):
    run, seed = review_seed
    sub = f"user_rv_{run}"
    c = as_caller(sub)
    await _account(sub, f"sam-{run}@sender.example")
    r = _send(c, seed, [f"ann-{run}@reader.example"], sender_name='Sam "S", Lee', purpose=purpose)
    assert r.status_code == 201, r.text
    (m,) = mail.sent
    assert m["from"].startswith("Sam S Lee via StateGov <")
    assert m["reply_to"] == f"sam-{run}@sender.example"
    assert "headers" not in m  # not a subscription: no List-Unsubscribe
    assert m["idem"].startswith("orgmail-")
    # Both parts are complete, and the opt-out is visible in each.
    link = r.json()["recipients"][0]["link"]
    for part in (m["text"], m["html"]):
        assert link in part and seed["measure"] in part
        assert "Unsubscribe from StateGov email" in part and "/api/email/unsubscribe?token=" in part
        assert "\u2014" not in part
    assert r.json()["mail"]["status"] == {r.json()["recipients"][0]["id"]: "sent"}


@pytest.mark.asyncio
async def test_a_colleague_or_your_own_address_never_sees_a_familiar_name_on_outside_mail(
    as_caller, mail, email_on, review_seed
):
    run, seed = review_seed
    sub, me = f"user_rv_{run}", f"sam-{run}@office.example"
    c = as_caller(sub)
    await _account(sub, me)
    assert _send(c, seed, [f"ann-{run}@office.example", me], sender_name="Sam Lee").status_code == 201
    by = {m["to"]: m for m in mail.sent}
    assert all(m["from"].startswith("StateGov <") for m in by.values())
    assert by[f"ann-{run}@office.example"]["reply_to"] == me
    assert "reply_to" not in by[me]


@pytest.mark.parametrize("purpose", ["review", "feedback"])
@pytest.mark.asyncio
async def test_links_without_email(as_caller, mail, email_on, endpoint_client, review_seed, purpose):
    run, seed = review_seed
    c = as_caller(f"user_rv_{run}")
    r = _send(c, seed, ["ann@example.com", "bo@example.com"], purpose=purpose, send_email=False)
    assert r.status_code == 201, r.text
    body = r.json()
    assert mail.sent == [] and body["email_sent"] is False
    assert set(body["mail"]["status"].values()) == {"link_only"}
    links = [x["link"] for x in body["recipients"]]
    assert len(set(links)) == 2 and all(x["emailed_at"] is None for x in body["recipients"])
    ids = [x["id"] for x in body["recipients"]]
    assert await _sql("SELECT 1 FROM org_mail_sends WHERE items && $1::text[]", ids) == []
    for link in links:
        assert endpoint_client.get(f"/api/reviews/public/{_token(link)}").status_code == 200


@pytest.mark.asyncio
async def test_alert_allowlist_still_holds_review_mail(as_caller, mail, email_on, monkeypatch, review_seed):
    run, seed = review_seed
    s = email_on.model_copy(update={"alert_email_only_to": "ok@example.com"})
    monkeypatch.setattr(reviews, "get_settings", lambda: s)
    body = _send(as_caller(f"user_rv_{run}"), seed, ["ok@example.com", "other@example.com"]).json()
    assert [m["to"] for m in mail.sent] == ["ok@example.com"]
    assert sorted(body["mail"]["status"].values()) == ["held", "sent"]


def test_email_ready_needs_flag_key_and_secret(monkeypatch):
    base = get_settings()
    for update, want in (
        ({"review_email_enabled": False, "resend_api_key": "k"}, False),
        ({"review_email_enabled": True, "resend_api_key": ""}, False),
        ({"review_email_enabled": True, "resend_api_key": "k", "email_link_secret": ""}, False),
        ({"review_email_enabled": True, "resend_api_key": "k"}, True),
    ):
        s = base.model_copy(update=update)
        monkeypatch.setattr(reviews, "get_settings", lambda s=s: s)
        assert reviews.email_ready() is want


def test_flag_defaults_off():
    from legtrack_platform.config import Settings

    assert Settings.model_fields["review_email_enabled"].default is False



# ---------------------------------------------------------------------------
# Roles: an organization viewer cannot change the workspace's sends
# ---------------------------------------------------------------------------


async def _org_send_with_a_reply(as_caller, endpoint_client, seed, sub, org):
    sent = _send(as_caller(sub, org, "org:member"), seed, ["ann@example.com"])
    assert sent.status_code == 201, sent.text
    sent = sent.json()
    tok = _token(sent["recipients"][0]["link"])
    reply = endpoint_client.post(f"/api/reviews/public/{tok}/comments", json={"body": "Looks right."})
    assert reply.status_code == 201, reply.text
    return sent


async def _link_and_seen(review_id: str):
    rows = await _sql(
        "SELECT rr.status, c.seen_at FROM review_recipients rr "
        "LEFT JOIN review_comments c ON c.recipient_id = rr.id WHERE rr.request_id = $1",
        uuid.UUID(review_id),
    )
    return [(r["status"], r["seen_at"] is not None) for r in rows]


@pytest.mark.asyncio
async def test_a_demoted_org_viewer_cannot_revoke_or_mark_seen(
    as_caller, mail, endpoint_client, review_seed, monkeypatch
):
    run, seed = review_seed
    sub, org = f"user_demoted_{run}", f"org_{run}"
    sent = await _org_send_with_a_reply(as_caller, endpoint_client, seed, sub, org)
    rid = sent["id"]

    # A viewer is a team leader (team_roles.py): they may close links they sent
    # themselves (checked at the end), never mark the desk's comments read.
    viewer = as_caller(sub, org, "org:viewer")
    r = viewer.post(f"/api/me/reviews/{rid}/seen")
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "role" and r.json()["detail"]["needs"] == "editor"
    # An unknown Clerk role reads as viewer too.
    assert as_caller(sub, org, "org:guest").post(f"/api/me/reviews/{rid}/seen").status_code == 403
    assert await _link_and_seen(rid) == [("active", False)]
    assert await _sql(
        "SELECT 1 FROM org_audit_events WHERE tenant_key = $1 AND action = 'review.revoke'", f"org:{org}"
    ) == []

    # Switching to the personal workspace does not lift the role: the role is
    # read for the organization that owns the send.
    asked: list[tuple[str, str]] = []

    async def _viewer(org_id, user_id, **_kw):
        asked.append((org_id, user_id))
        return "viewer"

    monkeypatch.setattr(org_roles, "clerk_member_role", _viewer)
    personal = as_caller(sub)
    assert personal.post(f"/api/me/reviews/{rid}/seen").status_code == 403
    assert asked and set(asked) == {(org, sub)}

    async def _gone(org_id, user_id, **_kw):
        return None

    monkeypatch.setattr(org_roles, "clerk_member_role", _gone)
    assert as_caller(sub).delete(f"/api/me/reviews/{rid}").status_code == 403
    assert as_caller(sub, f"org_other_{run}", "org:admin").delete(f"/api/me/reviews/{rid}").status_code == 403
    assert await _link_and_seen(rid) == [("active", False)]

    # Back as an editor, the same person marks the comments read.
    editor = as_caller(sub, org, "org:member")
    assert editor.post(f"/api/me/reviews/{rid}/seen").status_code == 204
    # As a team leader again, they close the link they sent (W106H).
    r = as_caller(sub, org, "org:viewer").delete(f"/api/me/reviews/{rid}")
    assert r.status_code == 200 and [x["status"] for x in r.json()["recipients"]] == ["revoked"]
    assert await _link_and_seen(rid) == [("revoked", True)]
    audit = await _sql(
        "SELECT actor_role FROM org_audit_events WHERE tenant_key = $1 AND action = 'review.revoke'", f"org:{org}"
    )
    assert [a["actor_role"] for a in audit] == ["viewer"]


@pytest.mark.asyncio
async def test_a_stale_cached_editor_role_does_not_outlive_a_demotion_across_workspaces(
    as_caller, mail, endpoint_client, review_seed, monkeypatch
):
    run, seed = review_seed
    sub, org = f"user_stale_{run}", f"org_{run}"
    sent = await _org_send_with_a_reply(as_caller, endpoint_client, seed, sub, org)
    rid = sent["id"]
    nudge = f"/api/me/reviews/{rid}/recipients/{sent['recipients'][0]['id']}/nudge"

    # The 60-second cache still says editor; Clerk now says viewer.
    monkeypatch.setitem(org_roles._ROLE_CACHE, (org, sub), ("editor", time.monotonic()))
    live = {"status": 200, "role": "org:viewer"}
    asked: list[str] = []

    class _Clerk:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            asked.append(url)
            if live["status"] is None:
                raise httpx.ConnectError("clerk down")
            body = {"data": [{"role": live["role"], "public_user_data": {"user_id": sub}}]}
            return httpx.Response(live["status"], json=body)

    monkeypatch.setattr(org_roles.httpx, "AsyncClient", _Clerk)
    s = get_settings().model_copy(update={"clerk_secret_key": "sk_test"})
    monkeypatch.setattr(org_roles, "get_settings", lambda: s)

    for caller in (as_caller(sub), as_caller(sub, f"org_other_{run}", "org:admin")):
        for r in (
            caller.post(f"/api/me/reviews/{rid}/seen"),
            caller.post(nudge, json={}),
        ):
            assert r.status_code == 403, r.text
            assert r.json()["detail"]["needs"] == "editor"
    assert len(asked) == 4
    assert org_roles._ROLE_CACHE[(org, sub)][0] == "viewer"

    # A Clerk failure fails closed and leaves no cached role behind.
    org_roles._ROLE_CACHE[(org, sub)] = ("editor", time.monotonic())
    live["status"] = None
    assert as_caller(sub).delete(f"/api/me/reviews/{rid}").status_code == 403
    assert (org, sub) not in org_roles._ROLE_CACHE
    assert await _link_and_seen(rid) == [("active", False)]

    # Clerk answers again: a viewer, so a team leader, who may close the
    # link they sent themselves (W106H), and only that.
    live["status"] = 200
    r = as_caller(sub).delete(f"/api/me/reviews/{rid}")
    assert r.status_code == 200, r.text
    assert await _link_and_seen(rid) == [("revoked", False)]


@pytest.mark.asyncio
async def test_a_personal_sender_still_revokes_and_marks_seen(
    as_caller, mail, endpoint_client, review_seed
):
    run, seed = review_seed
    sub = f"user_solo_{run}"
    sent = _send(as_caller(sub), seed, ["ann@example.com", "bo@example.com"]).json()
    tok = _token(sent["recipients"][0]["link"])
    assert endpoint_client.post(f"/api/reviews/public/{tok}/comments", json={"body": "Hi."}).status_code == 201

    c = as_caller(sub)
    assert c.post(f"/api/me/reviews/{sent['id']}/seen").status_code == 204
    r = c.delete(f"/api/me/reviews/{sent['id']}", params={"recipient_id": sent["recipients"][0]["id"]})
    assert r.status_code == 200
    # A personal send stays the sender's, even while a viewer in some organization.
    r = as_caller(sub, f"org_{run}", "org:viewer").delete(f"/api/me/reviews/{sent['id']}")
    assert r.status_code == 200, r.text
    assert [x["status"] for x in r.json()["recipients"]] == ["revoked", "revoked"]
