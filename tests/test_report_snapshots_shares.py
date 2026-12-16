"""Reports, shares and list notices that leave the app (W98A client feedback).

- Public report snapshots (org_mail/snapshots.py, GET /api/reports/public/{token}):
  made by the weekly report send, opened with no login, 404 when unknown,
  expired or revoked, never cached, and carrying nothing private.
- Every org mail link is free of "#" (Proofpoint rewrites it to "*").
- "Send via email" on a report (POST /api/me/org-mail/reports/{id}/send).
- Sharing a bill with teammates (POST and GET /api/org/shares).
- Telling a watch list's people about a new bill
  (POST /api/org/lists/{list_id}/notify-added).

Mail runs in dry run or against a fake Resend; nothing leaves the process.
Clerk's roster is a stub.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, date, datetime, timedelta

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform import entitlements as ent
from legtrack_platform import rate_limits
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.config import get_settings
from legtrack_platform.main import app
from legtrack_platform.org_mail import jobs, report_send, send, snapshots, sources, templates
from tests.conftest import TEST_DB_DSN, TEST_DB_URL

CENTRAL = jobs.CENTRAL


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


class FakeResend:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def __call__(self, payload, idem):
        self.sent.append({"payload": payload, "idem": idem})
        return True, f"re_{len(self.sent)}", None


def _mail(monkeypatch, **kw):
    s = get_settings().model_copy(update=kw)
    monkeypatch.setattr(send, "get_settings", lambda: s)
    return s


@pytest.fixture(autouse=True)
def _list_notice_now(monkeypatch):
    """These tests cover what a watch-list notice says and who gets it, so it
    goes out at once. The five-minute wait is covered in test_w106e_p0_fixes.py."""
    from legtrack_platform.api import org_shares

    s = get_settings().model_copy(update={"list_add_notice_delay_seconds": 0})
    monkeypatch.setattr(org_shares, "get_settings", lambda: s)


@pytest.fixture
def dry(monkeypatch):
    return _mail(monkeypatch, org_mail_mode="dry_run", org_mail_kill=False)


@pytest.fixture
def live(monkeypatch):
    """Live mode with the pilot gate unset: the new hand-sent kinds must still go out."""
    fake = FakeResend()
    monkeypatch.setattr(send, "resend_post", fake)
    _mail(
        monkeypatch,
        org_mail_mode="live",
        org_mail_kill=False,
        org_mail_only_to="",
        org_mail_new_kinds_only_to="",
        resend_api_key="re_test_key",
    )
    return fake


@pytest.fixture
def roster(monkeypatch):
    """Clerk's member list for every organization, as a test sets it."""
    members: dict[str, list[dict]] = {}

    async def fake(org_id):
        return list(members.get(org_id, [])), True

    monkeypatch.setattr(sources, "clerk_org_members", fake)
    return members


@pytest.fixture
def as_caller(endpoint_client):
    who: dict = {}

    async def _claims() -> dict:
        if not who:
            from fastapi import HTTPException

            raise HTTPException(status_code=401, detail="Missing Authorization: Bearer token")
        return dict(who)

    app.dependency_overrides[get_clerk_claims] = _claims
    rate_limits.reset()

    def set_caller(sub: str, org: str | None = None, role: str = "org:admin"):
        who.clear()
        who["sub"] = sub
        if org:
            who["org_id"] = org
            who["org_role"] = role
        return endpoint_client

    yield set_caller
    rate_limits.reset()
    app.dependency_overrides.pop(get_clerk_claims, None)


async def _sql(q: str, *args):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(q, *args)
    finally:
        await conn.close()


async def _db():
    engine = create_async_engine(TEST_DB_URL, future=True)
    return engine, async_sessionmaker(engine, expire_on_commit=False)()


def _run() -> str:
    return uuid.uuid4().hex[:8]


async def _seed(run: str, *, moved_on: date) -> dict:
    """An organization with an owner, a session with two bills (one moves on
    `moved_on`, one is quiet), an organization list holding both and a weekly
    report on it."""
    code = f"{1000 + int(run[:4], 16) % 9000}R{run[4:7].upper()}"
    n = 100000 + int(run[:5], 16) % 800000
    hb, sb = f"HB{n}", f"SB{n + 1}"
    org, owner = f"org_w98_{run}", f"user_w98_{run}"
    tk, lid, rid = f"org:{org}", f"my-w98-{run}", f"rpt-w98-{run}"
    sess, bill_hb, bill_sb, tenant = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _sql(
        "INSERT INTO tenants (id, clerk_org_id, name) VALUES ($1,$2,$3)",
        tenant, org, "Example State University System",
    )
    await _sql(
        "INSERT INTO users (id, clerk_user_id, email, tenant_id) VALUES ($1,$2,$3,$4)",
        uuid.uuid4(), owner, f"owner-{run}@example.edu", tenant,
    )
    await _sql(
        "INSERT INTO sessions (id, code, year, session_type, name) "
        "VALUES ($1,$2,2027,'regular','W98 Test')",
        sess, code,
    )
    for bid, measure, kind, title in (
        (bill_hb, hb, "HB", "An act concerning campus housing"),
        (bill_sb, sb, "SB", "An act concerning tuition"),
    ):
        await _sql(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, status) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,'In committee')",
            bid, sess, measure, kind[0], kind, int(measure[2:]), title,
        )
    await _sql(
        "INSERT INTO bill_actions (id, bill_id, action_date, chamber, action_description, sequence) "
        "VALUES ($1,$2,$3,'H','Do pass',1)",
        uuid.uuid4(), bill_hb, moved_on,
    )
    keys = [f"{code}:{hb}", f"{code}:{sb}"]
    lst = {"id": lid, "name": "Higher education", "bills": keys}
    await _sql(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) "
        "VALUES ($1,$2,$3,$4::jsonb)",
        tk, lid, "Higher education", json.dumps({"v": 1, "list": lst}),
    )
    doc = {
        "id": rid,
        "kind": "weekly",
        "scope": lid,
        "statement": "This week for the campuses.",
        "send": {
            "on": True, "day": 5, "at": "16:00", "title": "Higher education",
            "to": [f"vp-hr-{run}@example.edu"],
        },
    }
    await _sql(
        "INSERT INTO org_saved_reports (tenant_key, report_id, title, kind, doc, created_by, updated_by) "
        "VALUES ($1,$2,'Higher education weekly','weekly',$3::jsonb,$4,$4)",
        tk, rid, json.dumps(doc), owner,
    )
    return {
        "run": run, "code": code, "hb": hb, "sb": sb, "keys": keys, "org": org, "tk": tk,
        "owner": owner, "owner_email": f"owner-{run}@example.edu", "list": lid, "report": rid,
        "vp": f"vp-hr-{run}@example.edu",
    }


def _token(text: str) -> str:
    m = re.search(r"report\.html\?t=([A-Za-z0-9_-]+)", text)
    assert m, text
    return m.group(1)


def _no_hash_links(html: str, text: str) -> None:
    """No link in either part carries "#": Proofpoint turns it into "*"."""
    for href in re.findall(r'href="([^"]+)"', html):
        assert "#" not in href, href
    for url in re.findall(r"https?://\S+", text):
        assert "#" not in url, url


FRI_430 = datetime(2027, 1, 22, 16, 30, tzinfo=CENTRAL).astimezone(UTC)


async def _snapshots(tk: str, rid: str):
    return await _sql(
        "SELECT * FROM report_public_snapshots WHERE tenant_key = $1 AND report_id = $2 "
        "ORDER BY created_at",
        tk, rid,
    )


# ---------------------------------------------------------------------------
# Links without "#"
# ---------------------------------------------------------------------------


def test_app_links_carry_the_route_in_the_query_not_a_fragment():
    assert templates.app_url("#/bill/2027R:HB1001") == "https://app.stategov.io/?go=/bill/2027R:HB1001"
    assert (
        templates.app_url("#/amendments?list=my-a&range=30")
        == "https://app.stategov.io/?go=/amendments&list=my-a&range=30"
    )
    assert templates.app_url("#/reports/rpt%2Fx") == "https://app.stategov.io/?go=/reports/rpt%2Fx"
    assert templates.app_url("") == "https://app.stategov.io/"
    assert templates.app_url("#/") == "https://app.stategov.io/"
    assert templates.safe_app_url("bill/2027R:HB1") == "https://app.stategov.io/?go=/bill/2027R:HB1"
    url = snapshots.page_url("abc_DEF-123")
    assert url == "https://app.stategov.io/report.html?t=abc_DEF-123" and "#" not in url


def test_a_token_is_random_and_only_its_hash_is_kept():
    a, b = snapshots.new_token(), snapshots.new_token()
    assert a != b and len(a) >= 40 and snapshots.TOKEN_RE.match(a)
    assert snapshots.token_hash(a) != a and len(snapshots.token_hash(a)) == 64


def test_only_legislature_links_survive_into_a_snapshot():
    ok = "https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FAMEND%2Fx.pdf"
    assert snapshots.safe_link(ok) == ok
    for bad in (
        "http://www.arkleg.state.ar.us/x",
        "https://evil.example/arkleg.state.ar.us",
        "https://arkleg.state.ar.us.evil.example/x",
        "javascript:alert(1)",
        "https://evil.com\\@www.arkleg.state.ar.us/x.pdf",
        "https://evil.com\x0b@www.arkleg.state.ar.us/x.pdf",
        "https://user:pass@www.arkleg.state.ar.us/x.pdf",
        "https://www.arkleg.state.ar.us:8443/x.pdf",
        None,
        42,
    ):
        assert snapshots.safe_link(bad) is None, bad


# ---------------------------------------------------------------------------
# The weekly report: one snapshot, a Proofpoint-safe link, the full report
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_weekly_report_links_a_public_snapshot_of_the_whole_report(
    dry, roster, monkeypatch, endpoint_client
):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    sent: list[send.Message] = []
    real = jobs.deliver

    async def capture(db, msg):
        sent.append(msg)
        return await real(db, msg)

    monkeypatch.setattr(jobs, "deliver", capture)
    engine, db = await _db()
    try:
        await jobs.weekly_reports(db, FRI_430)
        # Every later pass that day finds the send done: no second link.
        await jobs.weekly_reports(db, FRI_430 + timedelta(hours=1))
    finally:
        await db.close()
        await engine.dispose()

    mine = [m for m in sent if m.owner_key == seed["tk"]]
    assert [m.to for m in mine] == [seed["vp"]]
    msg = mine[0]
    _no_hash_links(msg.html, msg.text)
    assert "#/reports" not in msg.text and "#/bill" not in msg.text
    token = _token(msg.text)
    assert f"report.html?t={token}" in msg.html
    assert f"?go=/bill/{seed['keys'][0]}" in msg.text

    rows = await _snapshots(seed["tk"], seed["report"])
    assert len(rows) == 1
    row = rows[0]
    assert row["token_hash"] == snapshots.token_hash(token) and token not in json.dumps(dict(row), default=str)
    assert row["kind"] == "weekly" and row["week_label"] == "January 22"
    assert row["expires_at"] - row["created_at"] == timedelta(days=90)

    r = endpoint_client.get(f"/api/reports/public/{token}")
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert set(body) == {
        "title", "kind", "org_name", "week_label", "generated_at", "expires_at",
        "statement", "moved", "quiet", "quiet_count",
    }
    assert body["title"] == "Weekly report on Higher education"
    assert body["statement"] == "This week for the campuses."
    assert [b["bill_id"] for b in body["moved"]] == [seed["hb"]]
    assert body["moved"][0]["moves"] == [{"day": "2027-01-20", "text": "Do pass"}]
    assert body["moved"][0]["session"] == seed["code"]
    assert body["moved"][0]["arkleg_url"].startswith("https://www.arkleg.state.ar.us/")
    # The bill that did not move is in the report too.
    assert [b["bill_id"] for b in body["quiet"]] == [seed["sb"]] and body["quiet_count"] == 1
    # Nothing private: no workspace or organization id, no recipient, no owner.
    raw = r.text
    for private in (seed["org"], seed["tk"], seed["vp"], seed["owner"], seed["owner_email"], seed["list"]):
        assert private not in raw, private


@pytest.mark.asyncio
async def test_weekly_report_waits_for_the_plan_without_making_a_link(dry, roster, monkeypatch):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))

    async def unknown(workspace, user, key):
        return None if workspace == seed["tk"] else True

    monkeypatch.setattr(send, "workspace_feature", unknown)
    engine, db = await _db()
    try:
        out = await jobs.weekly_reports(db, FRI_430)
    finally:
        await db.close()
        await engine.dispose()
    assert out.get("weekly_report:plan_unknown", 0) >= 1
    assert await _snapshots(seed["tk"], seed["report"]) == []
    assert await _sql("SELECT 1 FROM org_mail_sends WHERE owner_key = $1", seed["tk"]) == []


@pytest.mark.asyncio
async def test_report_preview_links_without_a_fragment_and_stores_no_snapshot(
    as_caller, dry, roster
):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    c = as_caller(seed["owner"], seed["org"], "org:member")
    r = c.get(f"/api/me/org-mail/reports/{seed['report']}/preview")
    assert r.status_code == 200, r.text
    assert f"https://app.stategov.io/?go=/reports/{seed['report']}" in r.json()["text"]
    assert "#/reports" not in r.json()["text"] and "#/bill" not in r.json()["text"]
    assert await _snapshots(seed["tk"], seed["report"]) == []


# ---------------------------------------------------------------------------
# The public read
# ---------------------------------------------------------------------------


async def _make(tk: str, rid: str, **kw) -> tuple[str, str]:
    engine, db = await _db()
    try:
        token, url, _exp = await snapshots.create(
            db,
            tenant_key=tk,
            report_id=rid,
            title="Weekly report on Health care",
            data=snapshots.payload([{"bill_id": "HB1"}], [{"bill_id": "HB2"}, {"bill_id": "HB3"}]),
            org_name="Example System",
            week_label="January 22",
            **kw,
        )
    finally:
        await db.close()
        await engine.dispose()
    return token, url


@pytest.mark.asyncio
async def test_public_snapshot_is_404_when_unknown_expired_or_revoked(as_caller):
    run = _run()
    tk, rid = f"org:org_pub_{run}", f"rpt-{run}"
    c = as_caller(f"user_pub_{run}", f"org_pub_{run}", "org:member")
    token, url = await _make(tk, rid)
    assert url.endswith(f"report.html?t={token}")
    ok = c.get(f"/api/reports/public/{token}")
    assert ok.status_code == 200 and ok.json()["quiet_count"] == 2
    assert ok.json()["org_name"] == "Example System"

    for bad in ("x" * 43, "short", "has space" + "a" * 30, "a" * 200):
        r = c.get(f"/api/reports/public/{bad}")
        assert r.status_code == 404, bad
        assert r.headers["cache-control"] == "no-store"
        assert r.json()["detail"]["code"] == "not_found"

    expired, _ = await _make(tk, f"{rid}-old", now=datetime.now(UTC) - timedelta(days=91))
    assert c.get(f"/api/reports/public/{expired}").status_code == 404

    # Revoking the report's links closes every one of them, and nothing else.
    other, _ = await _make(tk, f"{rid}-other")
    r = c.post(f"/api/me/org-mail/reports/{rid}/links/revoke")
    assert r.status_code == 200 and r.json() == {"ok": True, "revoked": 1}
    assert c.get(f"/api/reports/public/{token}").status_code == 404
    assert c.get(f"/api/reports/public/{other}").status_code == 200
    # Only an editor revokes, and only in their own workspace.
    viewer = as_caller(f"user_v_{run}", f"org_pub_{run}", "org:viewer")
    assert viewer.post(f"/api/me/org-mail/reports/{rid}-other/links/revoke").status_code == 403
    outsider = as_caller(f"user_o_{run}", f"org_else_{run}", "org:admin")
    assert outsider.post(f"/api/me/org-mail/reports/{rid}-other/links/revoke").json()["revoked"] == 0
    assert c.get(f"/api/reports/public/{other}").status_code == 200


@pytest.mark.asyncio
async def test_public_snapshot_needs_no_login_and_is_rate_limited(endpoint_client, monkeypatch):
    run = _run()
    token, _ = await _make(f"org:org_rl_{run}", f"rpt-{run}")
    rate_limits.reset()
    monkeypatch.setattr(report_send, "PAGES_PER_IP", 3)
    try:
        for _ in range(3):
            assert endpoint_client.get(f"/api/reports/public/{token}").status_code == 200
        r = endpoint_client.get(f"/api/reports/public/{token}")
        assert r.status_code == 429 and "retry-after" in r.headers
    finally:
        rate_limits.reset()


# ---------------------------------------------------------------------------
# Send via email (issue 91)
# ---------------------------------------------------------------------------


def _bills(seed: dict) -> list[dict]:
    return [
        {
            "bill_id": seed["hb"], "session": seed["code"], "title": "Campus housing",
            "status": "In committee", "priority": "top", "position": "Support",
            "note": "Our lead is on this.", "moved": True,
            "moves": [{"day": "2027-01-20", "text": "Do pass"}],
            "amendments": [
                {"name": "House amendment 1", "status": "Adopted",
                 "pdf": "https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FAMEND%2Fa.pdf"},
                {"name": "House amendment 2", "status": "Filed", "pdf": "https://evil.example/a.pdf"},
            ],
            "arkleg_url": "javascript:alert(1)",
        },
        {"bill_id": seed["sb"], "session": seed["code"], "title": "Tuition", "moved": False},
    ]


@pytest.mark.asyncio
async def test_send_report_now_stores_a_snapshot_and_emails_each_recipient(
    as_caller, live, roster
):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    roster[seed["org"]] = [
        {"user_id": seed["owner"], "name": "Esther Example", "email": seed["owner_email"]},
    ]
    c = as_caller(seed["owner"], seed["org"], "org:member")
    body = {
        "recipients": [
            {"email": " Lori.Cooper@Example.edu ", "name": "Lori Cooper"},
            {"email": "lori.cooper@example.edu"},
            {"email": f"chancellor-{seed['run']}@example.edu"},
        ],
        "note": "Here is this week's report for the cabinet.",
        "title": "Higher education this week",
        "week_label": "January 22",
        "bills": _bills(seed),
    }
    r = c.post(f"/api/me/org-mail/reports/{seed['report']}/send", json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["ok"] is True and out["mode"] == "live" and out["sent_count"] == 2
    # The pilot gate (ORG_MAIL_NEW_KINDS_ONLY_TO) is unset and the mail still went.
    assert [x["status"] for x in out["results"]] == ["sent", "sent"]
    assert out["results"][0]["email"] == "lori.cooper@example.edu"
    assert "#" not in out["report_url"] and "report.html?t=" in out["report_url"]

    assert len(live.sent) == 2
    p = live.sent[0]["payload"]
    assert p["to"] == ["lori.cooper@example.edu"]
    assert p["subject"] == "Higher education this week, week ending January 22"
    assert p["reply_to"] == seed["owner_email"]
    assert "Hi Lori," in p["text"] and "Esther Example sent you this report" in p["text"]
    assert "Here is this week's report for the cabinet." in p["text"]
    assert "You do not need an account." in p["text"]
    assert out["report_url"] in p["text"]
    _no_hash_links(p["html"], p["text"])
    assert "evil.example" not in p["html"] + p["text"]
    assert live.sent[0]["idem"] != live.sent[1]["idem"]

    rows = await _sql(
        "SELECT kind, dedupe_key, status FROM org_mail_sends WHERE owner_key = $1 ORDER BY created_at",
        seed["tk"],
    )
    assert [(x["kind"], x["status"]) for x in rows] == [("report_send", "sent")] * 2
    assert all(x["dedupe_key"].startswith(f"report_send:{seed['tk']}:{seed['report']}:") for x in rows)

    snap = c.get(f"/api/reports/public/{_token(p['text'])}").json()
    assert snap["title"] == "Higher education this week" and snap["kind"] == "weekly"
    assert [b["bill_id"] for b in snap["moved"]] == [seed["hb"]]
    assert [b["bill_id"] for b in snap["quiet"]] == [seed["sb"]]
    hb = snap["moved"][0]
    assert hb["position"] == "Support" and hb["note"] == "Our lead is on this."
    assert hb["priority"] == "top"
    assert [a["pdf"] for a in hb["amendments"]] == [
        "https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FAMEND%2Fa.pdf", None]
    assert hb["arkleg_url"].startswith("https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F")
    assert "Bills/Detail" not in json.dumps(snap)
    assert "lori.cooper" not in json.dumps(snap) and seed["org"] not in json.dumps(snap)

    # A second send of the same report is a new send, never a duplicate.
    again = c.post(
        f"/api/me/org-mail/reports/{seed['report']}/send",
        json={**body, "recipients": [{"email": "lori.cooper@example.edu"}]},
    )
    assert [x["status"] for x in again.json()["results"]] == ["sent"]
    assert len(await _snapshots(seed["tk"], seed["report"])) == 2


@pytest.mark.asyncio
async def test_send_report_reads_the_saved_report_when_no_bills_are_sent(as_caller, dry, roster):
    yesterday = datetime.now(UTC).astimezone(CENTRAL).date() - timedelta(days=1)
    seed = await _seed(_run(), moved_on=yesterday)
    c = as_caller(seed["owner"], seed["org"], "org:member")
    r = c.post(
        f"/api/me/org-mail/reports/{seed['report']}/send",
        json={"recipients": [{"email": f"board-{seed['run']}@example.edu"}]},
    )
    assert r.status_code == 200, r.text
    assert [x["status"] for x in r.json()["results"]] == ["dry_run"]
    assert r.json()["sent_count"] == 1
    snap = c.get(f"/api/reports/public/{_token(r.json()['report_url'])}").json()
    assert snap["title"] == "Higher education weekly"
    assert snap["statement"] == "This week for the campuses."
    assert [b["bill_id"] for b in snap["moved"]] == [seed["hb"]]
    assert [b["bill_id"] for b in snap["quiet"]] == [seed["sb"]]

    missing = c.post(
        "/api/me/org-mail/reports/rpt-nope/send", json={"recipients": [{"email": "a@example.edu"}]}
    )
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_send_report_checks_addresses_role_plan_and_rate(as_caller, dry, roster, monkeypatch):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    url = f"/api/me/org-mail/reports/{seed['report']}/send"
    c = as_caller(seed["owner"], seed["org"], "org:member")
    bills = _bills(seed)

    r = c.post(url, json={"recipients": [{"email": "ok@example.edu"}, {"email": "not-an-email"}], "bills": bills})
    assert r.status_code == 422 and r.json()["detail"] == {
        "code": "bad_email", "message": "One of the addresses is not an email address.", "index": 1}
    r = c.post(url, json={"recipients": [], "bills": bills})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "no_recipients"
    many = [{"email": f"p{i}@example.edu"} for i in range(51)]
    r = c.post(url, json={"recipients": many, "bills": bills})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "too_many_recipients"
    r = c.post(url, json={"recipients": [{"email": "ok@example.edu"}], "bills": bills * 201})
    assert r.status_code == 413 and r.json()["detail"]["code"] == "payload_too_large"
    assert c.post("/api/me/org-mail/reports/bad%20id/send", json={"recipients": []}).status_code == 422
    assert await _snapshots(seed["tk"], seed["report"]) == []

    viewer = as_caller(f"user_view_{seed['run']}", seed["org"], "org:viewer")
    r = viewer.post(url, json={"recipients": [{"email": "ok@example.edu"}], "bills": bills})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "role"

    async def deny(org, user):
        return ent.resolve({}, {}, {"deny": ["reports"]}, "d20")

    real_lookup = ent.lookup
    monkeypatch.setattr(ent, "lookup", deny)
    monkeypatch.setenv("ENFORCE_ENTITLEMENTS", "1")
    c = as_caller(seed["owner"], seed["org"], "org:member")
    r = c.post(url, json={"recipients": [{"email": "ok@example.edu"}], "bills": bills})
    assert r.status_code == 403 and r.json()["detail"]["feature"] == "reports"
    monkeypatch.delenv("ENFORCE_ENTITLEMENTS")
    monkeypatch.setattr(ent, "lookup", real_lookup)
    assert await _snapshots(seed["tk"], seed["report"]) == []

    monkeypatch.setattr(report_send, "SENDS_PER_WINDOW", 2)
    rate_limits.reset()
    c = as_caller(seed["owner"], seed["org"], "org:member")
    ok = {"recipients": [{"email": "ok@example.edu"}], "bills": bills}
    assert c.post(url, json=ok).status_code == 200
    assert c.post(url, json=ok).status_code == 200
    r = c.post(url, json=ok)
    assert r.status_code == 429 and r.json()["detail"]["code"] == "rate_limited"


@pytest.mark.asyncio
async def test_send_report_skips_a_walled_off_recipient(as_caller, dry, roster):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    blocked = f"walled-{seed['run']}@example.edu"
    await _sql("INSERT INTO org_restricted_users (clerk_org_id, email) VALUES ($1,$2)", seed["org"], blocked)
    c = as_caller(seed["owner"], seed["org"], "org:member")
    r = c.post(
        f"/api/me/org-mail/reports/{seed['report']}/send",
        json={"recipients": [{"email": blocked}, {"email": "ok@example.edu"}], "bills": _bills(seed)},
    )
    assert [(x["email"], x["status"]) for x in r.json()["results"]] == [
        (blocked, "walled"), ("ok@example.edu", "dry_run")]
    assert await _sql("SELECT 1 FROM org_mail_sends WHERE to_email = $1", blocked) == []


# ---------------------------------------------------------------------------
# Shares (issue 92)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_share_a_bill_emails_teammates_and_keeps_a_record(as_caller, live, roster):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    mate = f"user_mate_{seed['run']}"
    roster[seed["org"]] = [
        {"user_id": seed["owner"], "name": "Esther Example", "email": seed["owner_email"]},
        {"user_id": mate, "name": "Mia Mate", "email": f"mia-{seed['run']}@example.edu"},
    ]
    c = as_caller(seed["owner"], seed["org"], "org:viewer")
    ref = f"bill:{seed['keys'][0].lower()}"
    r = c.post(
        "/api/org/shares",
        json={
            "ref": ref,
            "recipients": [
                {"email": f"MIA-{seed['run']}@example.edu", "name": "Mia Mate"},
                {"email": "outside@partner.example", "name": "Pat Partner", "user_id": "user_forged"},
            ],
            "note": "Can you take a look before Tuesday?",
        },
    )
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "private, no-store"
    out = r.json()
    assert out["ok"] is True and out["sent_count"] == 1
    assert [s["mail_status"] for s in out["shares"]] == ["sent"]
    assert {"email": "outside@partner.example", "status": "not_member"} in out["results"]
    assert len(live.sent) == 1
    first = out["shares"][0]
    assert first["ref"] == f"bill:{seed['keys'][0]}"
    # The title is read from the record when the app sends none.
    assert first["bill_title"] == "An act concerning campus housing"
    assert first["recipient_user_id"] == mate and first["sender_name"] == "Esther Example"

    p = live.sent[0]["payload"]
    assert p["subject"] == f"Esther Example shared {seed['hb']} with you"
    assert "Can you take a look before Tuesday?" in p["text"]
    assert f"https://app.stategov.io/?go=/bill/{seed['keys'][0]}" in p["text"]
    _no_hash_links(p["html"], p["text"])
    assert p["reply_to"] == seed["owner_email"]
    rows = await _sql("SELECT kind FROM org_mail_sends WHERE owner_key = $1", seed["tk"])
    assert {x["kind"] for x in rows} == {"teammate_share"}

    listed = c.get("/api/org/shares").json()["shares"]
    assert {s["id"] for s in listed} == {first["id"]}
    assert c.get("/api/org/shares", params={"ref": ref}).json()["shares"][0]["ref"] == first["ref"]
    assert c.get("/api/org/shares", params={"ref": "bill:2027R:HB1"}).json()["shares"] == []
    assert len(c.get("/api/org/shares", params={"limit": 1}).json()["shares"]) == 1
    assert c.get("/api/org/shares", params={"limit": 500}).status_code == 422

    # Another organization never sees them.
    other = as_caller(f"user_x_{seed['run']}", f"org_other_{seed['run']}", "org:admin")
    assert other.get("/api/org/shares").json()["shares"] == []
    assert other.get("/api/org/shares", params={"ref": ref}).json()["shares"] == []


@pytest.mark.asyncio
async def test_share_validation_and_who_may_share(as_caller, dry, roster, monkeypatch):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    roster[seed["org"]] = [
        {"user_id": seed["owner"], "name": "Esther Example", "email": seed["owner_email"]},
        {"user_id": f"user_a_{seed['run']}", "name": "Alex Member", "email": "a@example.edu"},
    ]
    c = as_caller(seed["owner"], seed["org"], "org:member")
    ref = f"bill:{seed['keys'][0]}"
    for bad_ref in ("bill:nope", "no colon", "Bill:2027R:HB1", "x" * 250, "bill:2027R:HB1<script>"):
        r = c.post("/api/org/shares", json={"ref": bad_ref, "recipients": [{"email": "a@example.edu"}]})
        assert r.status_code == 422, bad_ref
    r = c.post("/api/org/shares", json={"ref": ref, "recipients": [{"email": "a@b"}]})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "bad_email"
    many = [{"email": f"p{i}@example.edu"} for i in range(26)]
    r = c.post("/api/org/shares", json={"ref": ref, "recipients": many})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "too_many_recipients"
    # Something other than a bill can be shared too; it links to the app.
    r = c.post(
        "/api/org/shares",
        json={"ref": "hearing:abc-123", "bill_title": "House Education", "recipients": [{"email": "a@example.edu"}]},
    )
    assert r.status_code == 200 and r.json()["shares"][0]["bill_title"] == "House Education"
    assert await _sql("SELECT 1 FROM org_shares WHERE tenant_key = $1 AND ref LIKE 'bill:%'", seed["tk"]) == []

    solo = as_caller(f"user_solo_{seed['run']}")
    for method, path in (("POST", "/api/org/shares"), ("GET", "/api/org/shares")):
        r = solo.request(method, path, json={"ref": ref, "recipients": [{"email": "a@example.edu"}]})
        assert r.status_code == 403 and r.json()["detail"]["code"] == "org_required"

    monkeypatch.setattr("legtrack_platform.api.org_shares.SHARES_PER_WINDOW", 1)
    rate_limits.reset()
    c = as_caller(seed["owner"], seed["org"], "org:member")
    ok = {"ref": ref, "recipients": [{"email": "a@example.edu"}]}
    assert c.post("/api/org/shares", json=ok).status_code == 200
    assert c.post("/api/org/shares", json=ok).status_code == 429


# ---------------------------------------------------------------------------
# A bill added to a watch list (issue 90)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notify_added_reaches_leads_and_routed_people_but_never_the_adder(
    as_caller, dry, roster
):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    run, tk, lid = seed["run"], seed["tk"], seed["list"]
    lead = f"user_lead_{run}"
    quiet = f"user_quiet_{run}"
    app_only = f"user_app_{run}"
    nolevel = f"user_nolevel_{run}"
    roster[seed["org"]] = [
        {"user_id": seed["owner"], "name": "Esther Example", "email": seed["owner_email"]},
        {"user_id": lead, "name": "Lee Lead", "email": f"lee-{run}@example.edu"},
        {"user_id": f"user_tl_{run}", "name": "Tia Teamlead", "email": f"team-lead-{run}@example.edu"},
        {"user_id": quiet, "name": "Off Person", "email": f"off-{run}@example.edu"},
        {"user_id": app_only, "name": "App Only", "email": f"app-{run}@example.edu"},
        {"user_id": nolevel, "name": "No Level", "email": f"nolevel-{run}@example.edu"},
    ]
    await _sql(
        "INSERT INTO org_alert_routing (tenant_key, list_id, default_level, added) VALUES ($1,$2,'digest',$3::jsonb)",
        tk, lid,
        json.dumps([
            {"id": "p1", "name": "Campus Contact", "email": f"Contact-{run}@example.edu"},
            {"id": "p2", "name": "Muted Contact", "email": f"muted-{run}@example.edu"},
            # The adder added themselves to the routing; still never emailed.
            {"id": "p3", "name": "Esther", "email": seed["owner_email"]},
        ]),
    )
    for person, level in (
        (f"u:{lead}", "now"), (f"u:{quiet}", "off"), (f"u:{app_only}", "app"), ("p2", "off"),
        (f"u:{seed['owner']}", "now"),
    ):
        await _sql(
            "INSERT INTO org_alert_levels (tenant_key, list_id, person_key, level) VALUES ($1,$2,$3,$4)",
            tk, lid, person, level,
        )
    c = as_caller(seed["owner"], seed["org"], "org:member")
    body = {
        "list_name": "Higher education",
        "bill_ref": f"bill:{seed['keys'][0]}",
        "recipients": [
            {"email": f"team-lead-{run}@example.edu", "name": "Tia Teamlead"},
            {"email": seed["owner_email"].upper()},
        ],
    }
    url = f"/api/org/lists/{lid}/notify-added"
    r = c.post(url, json=body)
    assert r.status_code == 200, r.text
    got = {x["email"]: x["status"] for x in r.json()["results"]}
    assert got == {
        f"team-lead-{run}@example.edu": "dry_run",
        f"contact-{run}@example.edu": "dry_run",
        f"lee-{run}@example.edu": "dry_run",
    }
    assert r.json()["sent_count"] == 3
    sent = await _sql(
        "SELECT to_email, subject, dedupe_key, kind FROM org_mail_sends WHERE owner_key = $1", tk
    )
    assert seed["owner_email"] not in {x["to_email"] for x in sent}
    assert {x["kind"] for x in sent} == {"watchlist_bill_added"}
    assert {x["subject"] for x in sent} == {f"New bill on Higher education: {seed['hb']}"}
    today = datetime.now(UTC).date().isoformat()
    assert all(
        x["dedupe_key"] == f"watchlist_bill_added:{tk}:{lid}:bill:{seed['keys'][0]}:{x['to_email']}:{today}"
        for x in sent
    )

    # The same bill on the same list the same day is one email per person.
    again = c.post(url, json=body)
    assert {x["status"] for x in again.json()["results"]} == {"duplicate"}
    assert again.json()["sent_count"] == 0


@pytest.mark.asyncio
async def test_notify_added_email_names_the_bill_and_the_adder(as_caller, live, roster):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    roster[seed["org"]] = [
        {"user_id": seed["owner"], "name": "Esther Example", "email": seed["owner_email"]},
        {"user_id": f"user_ld_{seed['run']}", "name": "Lee Lead", "email": f"lead-{seed['run']}@example.edu"},
    ]
    c = as_caller(seed["owner"], seed["org"], "org:admin")
    # Unknown list_id is rejected (prevents dedupe bypass)
    assert c.post(
        "/api/org/lists/no-such-list/notify-added",
        json={"list_name": "Fake", "bill_ref": seed["keys"][0],
              "recipients": [{"email": f"lead-{seed['run']}@example.edu"}]},
    ).status_code == 404
    # Arbitrary external address not on roster or org_alert_routing is never emailed
    r_ext = c.post(
        f"/api/org/lists/{seed['list']}/notify-added",
        json={"list_name": "Higher education", "bill_ref": seed["keys"][0],
              "recipients": [{"email": "stranger@outside.example", "name": "Stranger"}]},
    )
    assert r_ext.status_code == 200 and r_ext.json()["sent_count"] == 0
    assert r_ext.json()["results"] == [{"email": "stranger@outside.example", "status": "not_member"}]
    r = c.post(
        f"/api/org/lists/{seed['list']}/notify-added",
        json={"list_name": "Higher education", "bill_ref": seed["keys"][0],
              "recipients": [{"email": f"lead-{seed['run']}@example.edu", "name": "Lee Lead"}]},
    )
    assert r.status_code == 200, r.text
    assert [x["status"] for x in r.json()["results"]] == ["sent"]
    p = live.sent[0]["payload"]
    assert p["subject"] == f"New bill on Higher education: {seed['hb']}"
    assert "Hi Lee," in p["text"]
    assert f"Esther Example added {seed['hb']} to Higher education: An act concerning campus housing." in p["text"]
    assert f"https://app.stategov.io/?go=/bill/{seed['keys'][0]}" in p["text"]
    _no_hash_links(p["html"], p["text"])


@pytest.mark.asyncio
async def test_notify_added_needs_an_editor_and_a_bill(as_caller, dry, roster):
    seed = await _seed(_run(), moved_on=date(2027, 1, 20))
    url = f"/api/org/lists/{seed['list']}/notify-added"
    body = {"list_name": "Higher education", "bill_ref": f"bill:{seed['keys'][0]}",
            "recipients": [{"email": "a@example.edu"}]}
    viewer = as_caller(f"user_v_{seed['run']}", seed["org"], "org:viewer")
    r = viewer.post(url, json=body)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "role"
    solo = as_caller(f"user_solo_{seed['run']}")
    assert solo.post(url, json=body).json()["detail"]["code"] == "org_required"
    c = as_caller(seed["owner"], seed["org"], "org:member")
    assert c.post(url, json={**body, "bill_ref": "hearing:1"}).json()["detail"]["code"] == "bad_ref"
    r = c.post(url, json={**body, "recipients": [{"email": "nope"}]})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "bad_email"
    assert c.post("/api/org/lists/bad%20list/notify-added", json=body).status_code == 422
    # No one to tell is not an error.
    r = c.post(url, json={**body, "recipients": []})
    assert r.status_code == 200 and r.json()["results"] == []
    assert await _sql("SELECT 1 FROM org_mail_sends WHERE owner_key = $1", seed["tk"]) == []
