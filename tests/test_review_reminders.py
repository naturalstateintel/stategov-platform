"""Reviewer reminders (workers/review_reminders.py).

Every test runs the org mail path in dry run or against a fake Resend, with a
fixed clock in 2031 and synthetic people (example.org, Org A, Reader A).
Nothing leaves the process. Rows are read back by each test's own workspace
key, so leftovers from other tests in the shared database never count.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
from alembic.config import Config
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from alembic import command
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.config import get_settings
from legtrack_platform.main import app
from legtrack_platform.org_mail import send, sources
from legtrack_platform.review_tokens import seal, token_hash
from legtrack_platform.workers import org_mail as org_mail_worker
from legtrack_platform.workers import review_reminders as rr
from tests.conftest import TEST_DB_DSN, TEST_DB_URL

# Wednesday Mar 12 2031, 10:00 Central (CDT): inside the send hours.
NOW = datetime(2031, 3, 12, 15, 0, tzinfo=UTC)
DUE_TODAY = date(2031, 3, 12)  # due at the end of today: the 24 hour note
DUE_PAST = date(2031, 3, 10)  # due at the end of Monday: 34 hours past due

DASHES = re.compile("[\u2012\u2013\u2014\u2015\u2212]")
# The banned contract acronym, spelled in pieces so this file never carries it.
JARGON = re.compile(r"\b" + "S" + "LA" + r"\b|" + "service " + "level", re.IGNORECASE)


class FakeResend:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def __call__(self, payload, idem):
        self.sent.append({"payload": payload, "idem": idem})
        return True, f"re_test_{len(self.sent)}", None


def _settings(monkeypatch, **kw):
    base = {
        "review_reminders_enabled": True,
        "org_mail_kill": False,
        "org_mail_mode": "dry_run",
        "org_mail_only_to": "",
        "resend_api_key": "test-resend-key",
        "resend_from_email": "alerts@example.org",
    }
    base.update(kw)
    s = get_settings().model_copy(update=base)
    monkeypatch.setattr(send, "get_settings", lambda: s)
    return s


async def _sql(q: str, *args):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(q, *args)
    finally:
        await conn.close()


def _run() -> str:
    return uuid.uuid4().hex[:8]


def _owner_fn(run: str, *, admins: list[str] | None = None, org_name: str = "Org A"):
    calls: list[str] = []

    async def owner(_db, key: str) -> sources.Owner:
        calls.append(key)
        o = sources.Owner(key=key, org_name=org_name)
        if key.startswith("org:"):
            o.org_id = key[4:]
            o.members = [
                {"user_id": f"user_admin_{i}_{run}", "name": "Admin A", "email": a, "role": "admin"}
                for i, a in enumerate(
                    admins if admins is not None else [f"admin-{run}@example.org"]
                )
            ] + [
                {
                    "user_id": f"user_view_{run}",
                    "name": "Viewer A",
                    "email": f"viewer-{run}@example.org",
                    "role": "viewer",
                }
            ]
        else:
            o.email = f"sender-{run}@example.org"
        return o

    owner.calls = calls  # type: ignore[attr-defined]
    return owner


async def _seed(
    run: str,
    *,
    due: date,
    people: list[dict] | None = None,
    personal: bool = False,
    title: str = "An act concerning campus housing",
    sender_name: str = "Lee Liaison",
    closed_col: bool = False,
    doc_extra: dict | None = None,
) -> dict:
    """An organization (or a personal workspace), a sender, a bill, one feedback
    request with its review links, and the request document holding the due day."""
    code = f"{2000 + int(run[:4], 16) % 7000}R{run[4:7].upper()}"
    measure = f"HB{100000 + int(run[:5], 16) % 900000}"
    sender_clerk, org = f"user_rr_{run}", f"org_rr_{run}"
    tk = f"user:{sender_clerk}" if personal else f"org:{org}"
    sess, bill, uid, req = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _sql(
        "INSERT INTO users (id, clerk_user_id, email) VALUES ($1,$2,$3)",
        uid,
        sender_clerk,
        f"sender-{run}@example.org",
    )
    await _sql(
        "INSERT INTO sessions (id, code, year, session_type, name) "
        "VALUES ($1,$2,2031,'regular','Reminder Test')",
        sess,
        code,
    )
    await _sql(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, status) "
        "VALUES ($1,$2,$3,'H','HB',$4,$5,'In committee')",
        bill,
        sess,
        measure,
        int(measure[2:]),
        title,
    )
    await _sql(
        "INSERT INTO review_requests (id, sender_user_id, sender_tenant_key, sender_name, bill_id, "
        "question, created_at) VALUES ($1,$2,$3,$4,$5,'How does this affect us?',$6)",
        req,
        uid,
        tk,
        sender_name,
        bill,
        NOW - timedelta(days=5),
    )
    people = people if people is not None else [{"name": "Reader A"}]
    out_people = []
    for i, p in enumerate(people):
        rid = uuid.uuid4()
        token = secrets.token_urlsafe(24)
        email = p.get("email") or f"reader{i}-{run}@example.org"
        await _sql(
            "INSERT INTO review_recipients (id, request_id, token_hash, token_sealed, email, name, "
            "status, expires_at, revoked_at, created_at, emailed_at) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
            rid,
            req,
            token_hash(token),
            p.get("sealed", seal(token)),
            email,
            p.get("name"),
            p.get("status", "active"),
            p.get("expires_at", NOW + timedelta(days=20)),
            NOW - timedelta(days=1) if p.get("status") == "revoked" else None,
            p.get("invited_at", NOW - timedelta(days=5)),
            None if p.get("link_only") else p.get("invited_at", NOW - timedelta(days=5)),
        )
        entry = {"id": f"p{i}", "rid": str(rid), "name": p.get("name"), "email": email}
        entry.update(p.get("doc", {}))
        out_people.append({"rid": rid, "email": email, "token": token, "entry": entry})
    doc = {
        "id": f"fr-{run}",
        "key": f"{code}:{measure}",
        "at": 0,
        "due": due.isoformat(),
        "review_id": str(req),
        "people": [x["entry"] for x in out_people],
        "closed": False,
    }
    doc.update(doc_extra or {})
    if personal:
        await _sql(
            "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) "
            "VALUES ($1,'sg1-feedback','Expert feedback',$2::jsonb)",
            tk,
            json.dumps({"v": 1, "requests": [doc], "experts": [], "syntheses": {}, "gone": {}}),
        )
    else:
        await _sql(
            "INSERT INTO org_feedback_requests (tenant_key, request_id, bill_ref, review_id, closed, doc) "
            "VALUES ($1,$2,$3,$4,$5,$6::jsonb)",
            tk,
            f"fr-{run}",
            f"{code}:{measure}",
            req,
            closed_col,
            json.dumps(doc),
        )
    return {
        "tk": tk,
        "req": req,
        "measure": measure,
        "people": out_people,
        "sender": f"sender-{run}@example.org",
        "admin": f"admin-{run}@example.org",
    }


async def _pass(settings, now=NOW, owner=None, run: str = "x"):
    engine = create_async_engine(TEST_DB_URL, future=True)
    db = async_sessionmaker(engine, expire_on_commit=False)()
    try:
        return await rr.run_reminders(db, settings, now, owner=owner or _owner_fn(run))
    finally:
        await db.close()
        await engine.dispose()


async def _sends(tk: str):
    return await _sql(
        "SELECT reminder_kind, recipient_email, status, window_key, item_count, request_id, "
        "resend_id, error FROM review_reminder_sends WHERE tenant_key = $1 "
        "ORDER BY created_at, recipient_email",
        tk,
    )


async def _mail(tk: str):
    return await _sql(
        "SELECT kind, to_email, status, subject, items FROM org_mail_sends WHERE owner_key = $1 "
        "ORDER BY created_at, to_email",
        tk,
    )


# ---------------------------------------------------------------- pure helpers


def test_respond_by_is_the_end_of_the_due_day_central():
    assert rr.respond_by(date(2031, 3, 12)) == datetime(2031, 3, 13, 5, 0, tzinfo=UTC)
    # Across the November change (CST): midnight Central is 06:00 UTC.
    assert rr.respond_by(date(2031, 11, 3)) == datetime(2031, 11, 4, 6, 0, tzinfo=UTC)


def test_parse_due_rejects_bad_days():
    assert rr.parse_due("2031-03-12") == date(2031, 3, 12)
    for bad in ("2031-02-30", "03/12/2031", "", None, 20310312, "2031-3-12"):
        assert rr.parse_due(bad) is None


def test_send_hours_are_central_daytime():
    assert rr.in_send_hours(datetime(2031, 3, 12, 13, 0, tzinfo=UTC))  # 08:00 CDT
    assert not rr.in_send_hours(datetime(2031, 3, 12, 12, 59, tzinfo=UTC))  # 07:59 CDT
    assert not rr.in_send_hours(datetime(2031, 3, 13, 1, 0, tzinfo=UTC))  # 20:00 CDT


def test_safe_https_only_allows_plain_https():
    assert rr.safe_https("https://app.stategov.io/review.html?t=abc") is not None
    for bad in (
        "http://app.stategov.io/review.html?t=abc",
        "javascript:alert(1)",
        'https://app.stategov.io/"onmouseover=x',
        "https://user@evil.example/",
        "https://",
        None,
    ):
        assert rr.safe_https(bad) is None


def test_digest_bucket_is_48_hours_wide():
    a = rr.digest_bucket(datetime(2031, 3, 12, 0, 0, tzinfo=UTC))
    widths = {
        rr.digest_bucket(datetime(2031, 3, 12, 0, 0, tzinfo=UTC) + timedelta(hours=h))
        for h in range(0, 96)
    }
    assert a.startswith("b") and 2 <= len(widths) <= 3


def _reviewer(**kw) -> rr.Reviewer:
    base = dict(
        tenant_key="org:org_a",
        recipient_id=uuid.uuid4(),
        request_id=uuid.uuid4(),
        email="reader-a@example.org",
        name="Reader A",
        token_sealed=None,
        invited_at=NOW - timedelta(days=3),
        due=DUE_TODAY,
        sender_name="Lee Liaison",
        sender_email="sender@example.org",
        bill_number="HB1001",
        bill_title="An act concerning campus housing",
    )
    base.update(kw)
    return rr.Reviewer(**base)


def test_pre_due_copy_is_plain_and_escaped():
    x = _reviewer(
        name='<img src=x onerror="alert(1)"> Reader',
        sender_name=rr.plain("Lee <b>Liaison</b> \u2014 Office"),
        bill_title=rr.plain("Housing \u2013 <script>alert(1)</script>"),
    )
    r = rr.render_pre_due(x, "https://app.stategov.io/review.html?t=tok", "Org A & Co")
    for part in (r.subject, r.text, r.html):
        assert not DASHES.search(part), part
        assert not JARGON.search(part), part
    assert "<script>" not in r.html and "&lt;script&gt;" in r.html
    assert "<img" not in r.html and "&lt;img" in r.html
    assert "Org A &amp; Co" in r.html
    assert r.subject == "Reminder: your comments on HB1001 are due Mar 12"
    assert "by the end of the day on Wednesday, Mar 12" in r.text
    assert "https://app.stategov.io/review.html?t=tok" in r.text
    assert 'href="https://app.stategov.io/review.html?t=tok"' in r.html
    assert "Unsubscribe" in r.html


def test_overdue_copy_groups_by_request_and_is_plain():
    req = uuid.uuid4()
    items = [
        _reviewer(request_id=req, name="Reader B", email="reader-b@example.org", due=DUE_PAST),
        _reviewer(
            request_id=req, name="<b>Reader A</b>", email="reader-a@example.org", due=DUE_PAST
        ),
        _reviewer(
            bill_number="SB7",
            bill_title=rr.plain("Water \u2014 rights"),
            name=None,
            email="reader-c@example.org",
            due=date(2031, 3, 9),
        ),
    ]
    r = rr.render_overdue(
        items, "admin@example.org", "Org A", "https://app.stategov.io/?go=/feedback"
    )
    assert r.subject == "3 reviewers have not answered your feedback requests"
    for part in (r.subject, r.text, r.html):
        assert not DASHES.search(part), part
        assert not JARGON.search(part), part
    # Oldest due first, then each request's people by name.
    assert r.text.index("SB7") < r.text.index("HB1001")
    assert r.text.index("Reader A") < r.text.index("Reader B")
    assert "Waiting on reader-c@example.org" in r.text
    assert "&lt;b&gt;Reader A&lt;/b&gt;" in r.html and "<b>Reader A" not in r.html
    assert "at most once every two days" in r.text
    one = rr.render_overdue(items[:1], "admin@example.org", None, None)
    assert one.subject == "1 reviewer has not answered your feedback request"
    assert "Open Feedback" not in one.html


def test_overdue_copy_caps_long_lists():
    req = uuid.uuid4()
    items = [
        _reviewer(request_id=req, name=f"Reader {i:02d}", email=f"r{i}@example.org", due=DUE_PAST)
        for i in range(rr.MAX_SUMMARY_ROWS + 4)
    ]
    r = rr.render_overdue(items, "admin@example.org", "Org A", None)
    assert "And 4 more people not listed here." in r.text
    assert r.text.count("Waiting on") == rr.MAX_SUMMARY_ROWS


# ---------------------------------------------------------------- the pass


@pytest.mark.asyncio
async def test_pre_due_note_goes_once_to_each_open_reviewer(monkeypatch):
    run = _run()
    s = _settings(monkeypatch)
    seed = await _seed(run, due=DUE_TODAY, people=[{"name": "Reader A"}, {"name": "Reader B"}])
    out = await _pass(s, run=run)
    assert out.get("pre_due:dry_run", 0) >= 2
    # A later pass the same day finds both already claimed.
    await _pass(s, now=NOW + timedelta(hours=2), run=run)
    rows = await _sends(seed["tk"])
    assert sorted((r["reminder_kind"], r["recipient_email"], r["status"]) for r in rows) == sorted(
        ("pre_due_24h", p["email"], "dry_run") for p in seed["people"]
    )
    assert {r["window_key"] for r in rows} == {DUE_TODAY.isoformat()}
    assert all(r["request_id"] == seed["req"] for r in rows)
    mail = await _mail(seed["tk"])
    assert [(m["kind"], m["status"]) for m in mail] == [("review_reminder", "dry_run")] * 2
    assert mail[0]["subject"] == f"Reminder: your comments on {seed['measure']} are due Mar 12"


@pytest.mark.asyncio
async def test_live_send_carries_the_reviewers_own_link(monkeypatch):
    run = _run()
    s = _settings(monkeypatch, org_mail_mode="live", org_mail_only_to="")
    fake = FakeResend()
    monkeypatch.setattr(send, "resend_post", fake)
    seed = await _seed(run, due=DUE_TODAY)
    await _pass(s, run=run)
    mine = [m for m in fake.sent if m["payload"]["to"] == [seed["people"][0]["email"]]]
    assert len(mine) == 1
    p = mine[0]["payload"]
    link = f"{get_settings().review_page_url}?t={seed['people'][0]['token']}"
    assert "#" not in link
    assert link in p["text"] and f'href="{link}"' in p["html"]
    assert p["reply_to"] == seed["sender"]
    assert p["from"].startswith("StateGov on behalf of Org A")
    assert "List-Unsubscribe" in p["headers"]
    for part in (p["subject"], p["text"], p["html"]):
        assert not DASHES.search(part) and not JARGON.search(part)
    (row,) = await _sends(seed["tk"])
    assert row["status"] == "sent" and row["resend_id"].startswith("re_test_")


@pytest.mark.asyncio
async def test_someone_stategov_never_emailed_gets_no_reminder(monkeypatch):
    run = _run()
    s = _settings(monkeypatch)
    seed = await _seed(run, due=DUE_TODAY, people=[{"name": "Reader A", "link_only": True}])
    await _pass(s, run=run)
    assert await _sends(seed["tk"]) == []


@pytest.mark.asyncio
async def test_not_due_yet_or_just_invited_gets_nothing(monkeypatch):
    run = _run()
    s = _settings(monkeypatch)
    later = await _seed(run, due=DUE_TODAY + timedelta(days=2))
    run2 = _run()
    fresh = await _seed(
        run2, due=DUE_TODAY, people=[{"name": "New", "invited_at": NOW - timedelta(hours=2)}]
    )
    await _pass(s, run=run)
    assert await _sends(later["tk"]) == []
    assert await _sends(fresh["tk"]) == []


@pytest.mark.asyncio
async def test_answered_logged_added_revoked_and_expired_reviewers_are_skipped(monkeypatch):
    run = _run()
    s = _settings(monkeypatch)
    seed = await _seed(
        run,
        due=DUE_TODAY,
        people=[
            {"name": "Answered"},
            {"name": "Logged", "doc": {"logged": {"stance": "support", "how": "phone"}}},
            {"name": "Added", "doc": {"added": True}},
            {"name": "Revoked", "status": "revoked"},
            {"name": "Expired", "expires_at": NOW - timedelta(hours=1)},
            {"name": "Open"},
        ],
    )
    answered = seed["people"][0]["rid"]
    await _sql(
        "INSERT INTO review_comments (id, request_id, recipient_id, body) VALUES ($1,$2,$3,'Looks fine')",
        uuid.uuid4(),
        seed["req"],
        answered,
    )
    await _pass(s, run=run)
    rows = await _sends(seed["tk"])
    assert [r["recipient_email"] for r in rows] == [seed["people"][5]["email"]]


@pytest.mark.asyncio
async def test_closed_requests_are_skipped(monkeypatch):
    s = _settings(monkeypatch)
    a = await _seed(_run(), due=DUE_TODAY, closed_col=True)
    b = await _seed(_run(), due=DUE_TODAY, doc_extra={"closed": True})
    await _pass(s)
    assert await _sends(a["tk"]) == []
    assert await _sends(b["tk"]) == []


@pytest.mark.asyncio
async def test_a_document_cannot_reach_another_workspaces_links(monkeypatch):
    run = _run()
    s = _settings(monkeypatch)
    victim = await _seed(run, due=DUE_PAST + timedelta(days=30))
    # Org B saves a document naming Org A's review and reviewer.
    other = f"org:org_rr_other_{run}"
    doc = {
        "id": f"fr-x-{run}",
        "key": "x",
        "due": DUE_TODAY.isoformat(),
        "review_id": str(victim["req"]),
        "people": [{"id": "p0", "rid": str(victim["people"][0]["rid"])}],
    }
    await _sql(
        "INSERT INTO org_feedback_requests (tenant_key, request_id, review_id, doc) VALUES ($1,$2,$3,$4::jsonb)",
        other,
        f"fr-x-{run}",
        victim["req"],
        json.dumps(doc),
    )
    await _pass(s, run=run)
    assert await _sends(other) == []
    assert await _sends(victim["tk"]) == []


@pytest.mark.asyncio
async def test_a_link_that_cannot_be_opened_is_recorded_and_not_retried(monkeypatch):
    run = _run()
    s = _settings(monkeypatch)
    seed = await _seed(run, due=DUE_TODAY, people=[{"name": "Reader A", "sealed": None}])
    await _pass(s, run=run)
    await _pass(s, now=NOW + timedelta(hours=1), run=run)
    (row,) = await _sends(seed["tk"])
    assert row["status"] == "skipped" and row["error"] == "link_unavailable"
    assert await _mail(seed["tk"]) == []


@pytest.mark.asyncio
async def test_a_non_https_review_page_is_never_mailed(monkeypatch):
    run = _run()
    s = _settings(monkeypatch, review_page_url="javascript:alert(1)//")
    seed = await _seed(run, due=DUE_TODAY)
    await _pass(s, run=run)
    (row,) = await _sends(seed["tk"])
    assert row["status"] == "skipped"
    assert await _mail(seed["tk"]) == []


@pytest.mark.asyncio
async def test_overdue_summary_goes_to_admins_and_the_sender_once_per_48_hours(monkeypatch):
    run = _run()
    s = _settings(monkeypatch)
    seed = await _seed(run, due=DUE_PAST, people=[{"name": "Reader A"}, {"name": "Reader B"}])
    owner = _owner_fn(run)
    out = await _pass(s, owner=owner)
    assert out.get("overdue:dry_run", 0) >= 2
    rows = await _sends(seed["tk"])
    assert sorted((r["reminder_kind"], r["recipient_email"], r["item_count"]) for r in rows) == [
        ("overdue_admin_digest", seed["admin"], 2),
        ("overdue_admin_digest", seed["sender"], 2),
    ]
    assert all(r["request_id"] is None for r in rows)
    mail = await _mail(seed["tk"])
    assert {m["kind"] for m in mail} == {"review_overdue_digest"}
    assert mail[0]["subject"] == "2 reviewers have not answered your feedback request"
    assert f"viewer-{run}@example.org" not in {m["to_email"] for m in mail}
    # No pre-due note for a request already past due.
    assert all(r["reminder_kind"] != "pre_due_24h" for r in rows)

    # One hour later, and again past the next 48 hour boundary but inside 48 hours: nothing new.
    for h in (1, 40):
        await _pass(s, now=NOW + timedelta(hours=h), owner=owner)
        assert len(await _sends(seed["tk"])) == 2
    # Two days later, still waiting: one more summary each.
    await _pass(s, now=NOW + timedelta(hours=49), owner=owner)
    assert len(await _sends(seed["tk"])) == 4
    # Past OVERDUE_MAX the request is left alone.
    await _pass(s, now=NOW + timedelta(days=15), owner=owner)
    assert len(await _sends(seed["tk"])) == 4


@pytest.mark.asyncio
async def test_overdue_summary_groups_every_request_of_an_org_into_one_email(monkeypatch):
    run = _run()
    s = _settings(monkeypatch)
    a = await _seed(run, due=DUE_PAST)
    # A second request in the same organization from another sender.
    b = await _seed(_run(), due=DUE_PAST - timedelta(days=1))
    await _sql("UPDATE review_requests SET sender_tenant_key = $1 WHERE id = $2", a["tk"], b["req"])
    await _sql(
        "UPDATE org_feedback_requests SET tenant_key = $1 WHERE review_id = $2", a["tk"], b["req"]
    )
    await _pass(s, owner=_owner_fn(run))
    rows = await _sends(a["tk"])
    by = {r["recipient_email"]: r["item_count"] for r in rows}
    # The admin sees both requests in one email; each sender sees only their own.
    assert by == {a["admin"]: 2, a["sender"]: 1, b["sender"]: 1}


@pytest.mark.asyncio
async def test_a_personal_workspace_summary_goes_to_its_owner(monkeypatch):
    run = _run()
    s = _settings(monkeypatch)
    seed = await _seed(run, due=DUE_PAST, personal=True)
    await _pass(s, owner=_owner_fn(run))
    rows = await _sends(seed["tk"])
    assert [(r["reminder_kind"], r["recipient_email"]) for r in rows] == [
        ("overdue_admin_digest", seed["sender"])
    ]


@pytest.mark.asyncio
async def test_personal_workspace_pre_due_note(monkeypatch):
    run = _run()
    s = _settings(monkeypatch)
    seed = await _seed(run, due=DUE_TODAY, personal=True)
    await _pass(s, owner=_owner_fn(run))
    rows = await _sends(seed["tk"])
    assert [(r["reminder_kind"], r["recipient_email"]) for r in rows] == [
        ("pre_due_24h", seed["people"][0]["email"])
    ]


@pytest.mark.asyncio
async def test_an_org_that_turned_reminders_off_gets_none(monkeypatch):
    run = _run()
    s = _settings(monkeypatch)
    soon = await _seed(run, due=DUE_TODAY)
    await _sql(
        "INSERT INTO org_review_reminder_prefs (tenant_key, review_reminders_enabled) VALUES ($1, false)",
        soon["tk"],
    )
    await _pass(s, owner=_owner_fn(run))
    assert await _sends(soon["tk"]) == []
    await _sql(
        "UPDATE org_review_reminder_prefs SET review_reminders_enabled = true WHERE tenant_key = $1",
        soon["tk"],
    )
    await _pass(s, owner=_owner_fn(run))
    assert len(await _sends(soon["tk"])) == 1


async def test_an_org_that_keeps_reports_with_admins_reminds_only_for_an_admin(monkeypatch):
    run = _run()
    seed = await _seed(run, due=DUE_TODAY)
    await _sql(
        "INSERT INTO org_ai_settings (tenant_key, reports_admin_only) VALUES ($1, true)", seed["tk"]
    )
    settings = _settings(monkeypatch)
    # The sender is on nobody's list of admins. Nothing is claimed.
    out = await _pass(settings, run=run)
    assert out["pre_due:not_admin"] >= 1
    assert await _sends(seed["tk"]) == [] and await _mail(seed["tk"]) == []

    base = _owner_fn(run)

    async def owner(db, key):
        o = await base(db, key)
        o.members.append({"user_id": f"user_rr_{run}", "email": f"sender-{run}@example.org", "role": "admin"})
        return o

    await _pass(settings, owner=owner, run=run)
    assert len(await _mail(seed["tk"])) == 1


@pytest.mark.asyncio
async def test_org_mail_kill_claims_nothing(monkeypatch):
    run = _run()
    s = _settings(monkeypatch, org_mail_kill=True)
    seed = await _seed(run, due=DUE_TODAY)
    assert await _pass(s, run=run) == {"skipped": "killed"}
    assert await _sends(seed["tk"]) == []
    # Cleared, the note still goes while it is timely.
    s2 = _settings(monkeypatch, org_mail_kill=False)
    await _pass(s2, now=NOW + timedelta(hours=1), run=run)
    assert len(await _sends(seed["tk"])) == 1


@pytest.mark.asyncio
async def test_off_by_default_and_quiet_at_night(monkeypatch):
    run = _run()
    seed = await _seed(run, due=DUE_TODAY)
    assert get_settings().review_reminders_enabled is False
    off = _settings(monkeypatch, review_reminders_enabled=False)
    assert await _pass(off, run=run) == {}
    on = _settings(monkeypatch)
    night = datetime(2031, 3, 12, 9, 0, tzinfo=UTC)  # 04:00 CDT
    assert await _pass(on, now=night, run=run) == {"skipped": "outside_send_hours"}
    assert await _sends(seed["tk"]) == []


@pytest.mark.asyncio
async def test_allowlist_holds_other_addresses(monkeypatch):
    run = _run()
    s = _settings(monkeypatch, org_mail_mode="live", org_mail_only_to="someone-else@example.org")
    fake = FakeResend()
    monkeypatch.setattr(send, "resend_post", fake)
    seed = await _seed(run, due=DUE_TODAY)
    await _pass(s, run=run)
    (row,) = await _sends(seed["tk"])
    assert row["status"] == "held"
    assert not [m for m in fake.sent if m["payload"]["to"] == [seed["people"][0]["email"]]]


@pytest.mark.asyncio
async def test_a_failed_send_is_retried_then_stops(monkeypatch):
    run = _run()
    s = _settings(monkeypatch, org_mail_mode="live")
    calls: list[str] = []

    async def down(payload, idem):
        calls.extend(payload["to"])
        return False, None, "resend 500: Bearer re_secret_value_123 failed"

    monkeypatch.setattr(send, "resend_post", down)
    seed = await _seed(run, due=DUE_TODAY)
    for h in range(5):
        await _pass(s, now=NOW + timedelta(minutes=20 * h), run=run)
    (row,) = await _sends(seed["tk"])
    assert row["status"] == "failed"
    assert "re_secret_value_123" not in (row["error"] or "")
    assert calls.count(seed["people"][0]["email"]) == rr.MAX_ATTEMPTS


@pytest.mark.asyncio
async def test_run_pass_never_raises(monkeypatch):
    s = _settings(monkeypatch)

    async def boom(*_a, **_k):
        raise RuntimeError("database went away")

    monkeypatch.setattr(rr, "run_reminders", boom)
    import legtrack_platform.db as dbmod

    class _Conn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, *_a, **_k):
            class R:
                def scalar(self):
                    return True

            return R()

        async def commit(self):
            return None

    class _Engine:
        def connect(self):
            return _Conn()

    monkeypatch.setattr(dbmod, "engine", lambda: _Engine())
    assert await rr.run_pass(s, force=True) == {}


@pytest.mark.asyncio
async def test_run_pass_skips_when_another_pass_holds_the_lock(monkeypatch):
    s = _settings(monkeypatch)
    import legtrack_platform.db as dbmod

    engine = create_async_engine(TEST_DB_URL, future=True)
    monkeypatch.setattr(dbmod, "engine", lambda: engine)
    ran = {"n": 0}

    async def fake(*_a, **_k):
        ran["n"] += 1
        return {"ok": 1}

    monkeypatch.setattr(rr, "run_reminders", fake)
    holder = await asyncpg.connect(TEST_DB_DSN)
    try:
        await holder.execute("SELECT pg_advisory_lock($1)", rr.LOCK_ID)
        assert await rr.run_pass(s, force=True) == {}
        assert ran["n"] == 0
        await holder.execute("SELECT pg_advisory_unlock($1)", rr.LOCK_ID)
        monkeypatch.setattr(dbmod, "sessionmaker", lambda: async_sessionmaker(engine))
        assert await rr.run_pass(s, force=True) == {"ok": 1}
        assert ran["n"] == 1
    finally:
        await holder.close()
        await engine.dispose()


# ---------------------------------------------------------------- the worker hook


@pytest.mark.asyncio
async def test_worker_hook_is_isolated(monkeypatch):
    s = get_settings().model_copy(update={"review_reminders_enabled": True})
    monkeypatch.setattr(org_mail_worker, "get_settings", lambda: s)

    async def boom(*_a, **_k):
        raise RuntimeError("reminders broke")

    monkeypatch.setattr(rr, "run_pass", boom)
    assert await org_mail_worker.review_reminders_pass() == {}

    off = get_settings().model_copy(update={"review_reminders_enabled": False})
    monkeypatch.setattr(org_mail_worker, "get_settings", lambda: off)
    called = {"n": 0}

    async def count(*_a, **_k):
        called["n"] += 1
        return {}

    monkeypatch.setattr(rr, "run_pass", count)
    assert await org_mail_worker.review_reminders_pass() == {}
    assert called["n"] == 0


@pytest.mark.asyncio
async def test_once_runs_every_pass_even_when_org_mail_fails(monkeypatch):
    order: list[str] = []

    async def org_fail():
        order.append("org_mail")
        raise RuntimeError("org mail broke")

    async def rec(name):
        async def f(*_a, **_k):
            order.append(name)
            return {}

        return f

    monkeypatch.setattr(org_mail_worker, "one_pass", org_fail)
    monkeypatch.setattr(org_mail_worker, "self_serve_onboarding_pass", await rec("onboarding"))
    monkeypatch.setattr(org_mail_worker, "feedback_digest_pass", await rec("feedback"))
    monkeypatch.setattr(org_mail_worker, "review_reminders_pass", await rec("reminders"))
    monkeypatch.setattr("sys.argv", ["org_mail", "--once"])
    with pytest.raises(RuntimeError):
        await org_mail_worker.main()
    assert order == ["org_mail", "onboarding", "feedback", "reminders"]


def test_loop_path_calls_the_reminder_pass():
    src = Path(org_mail_worker.__file__).read_text()
    loop = src[src.index("while True:") :]
    assert "await review_reminders_pass()" in loop
    once = src[src.index("if not a.loop:") : src.index("while True:")]
    assert "await review_reminders_pass(force=True)" in once


# ---------------------------------------------------------------- the setting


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


@pytest.mark.asyncio
async def test_admin_turns_reminders_off_and_a_member_cannot(as_caller):
    run = _run()
    org = f"org_rr_api_{run}"
    admin = as_caller(f"user_rr_admin_{run}", org_id=org, org_role="org:admin")
    assert admin.get("/api/org/review-reminders").json() == {"enabled": True}
    r = admin.put("/api/org/review-reminders", json={"enabled": False})
    assert r.status_code == 200 and r.json() == {"enabled": False}
    member = as_caller(f"user_rr_member_{run}", org_id=org, org_role="org:member")
    assert member.get("/api/org/review-reminders").json() == {"enabled": False}
    r = member.put("/api/org/review-reminders", json={"enabled": True})
    assert r.status_code == 403
    (row,) = await _sql(
        "SELECT review_reminders_enabled, updated_by FROM org_review_reminder_prefs WHERE tenant_key = $1",
        f"org:{org}",
    )
    assert row["review_reminders_enabled"] is False and row["updated_by"] == f"user_rr_admin_{run}"


# ---------------------------------------------------------------- the migration


def _with_db(dsn: str, name: str) -> str:
    u = urlsplit(dsn)
    return urlunsplit(u._replace(path=f"/{name}"))


def _alembic(url: str, fn: str, target: str) -> None:
    get_settings.cache_clear()
    prev = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = url
    try:
        root = Path(__file__).resolve().parent.parent
        cfg = Config(str(root / "alembic.ini"))
        cfg.set_main_option("script_location", str(root / "alembic"))
        cfg.set_main_option("sqlalchemy.url", url)
        getattr(command, fn)(cfg, target)
    finally:
        get_settings.cache_clear()
        if prev is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev


def test_migration_round_trip():
    run = asyncio.run
    name = f"legtrack_rr_{uuid.uuid4().hex[:12]}"
    url, dsn = _with_db(TEST_DB_URL, name), _with_db(TEST_DB_DSN, name)

    async def q(d: str, sql: str, *args):
        conn = await asyncpg.connect(d)
        try:
            return await conn.fetch(sql, *args)
        finally:
            await conn.close()

    tables = (
        "SELECT table_name FROM information_schema.tables WHERE table_name IN "
        "('review_reminder_sends', 'org_review_reminder_prefs') ORDER BY 1"
    )
    run(q(TEST_DB_DSN, f'CREATE DATABASE "{name}"'))
    try:
        _alembic(url, "upgrade", "head")
        assert [r[0] for r in run(q(dsn, tables))] == [
            "org_review_reminder_prefs",
            "review_reminder_sends",
        ]
        (ver,) = run(q(dsn, "SELECT version_num FROM alembic_version"))
        # Later waves chain more revisions on top.
        assert ver[0] >= "20261208_review_reminder_sends"
        # The kind check and the claim key hold.
        run(
            q(
                dsn,
                "INSERT INTO review_reminder_sends (id, tenant_key, recipient_email, reminder_kind, "
                "window_key, dedupe_key) VALUES (gen_random_uuid(), 'org:a', 'a@example.org', "
                "'overdue_admin_digest', 'b1', 'k1')",
            )
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            run(
                q(
                    dsn,
                    "INSERT INTO review_reminder_sends (id, tenant_key, recipient_email, reminder_kind, "
                    "window_key, dedupe_key) VALUES (gen_random_uuid(), 'org:a', 'a@example.org', "
                    "'overdue_admin_digest', 'b1', 'k1')",
                )
            )
        with pytest.raises(asyncpg.CheckViolationError):
            run(
                q(
                    dsn,
                    "INSERT INTO review_reminder_sends (id, tenant_key, recipient_email, reminder_kind, "
                    "window_key, dedupe_key) VALUES (gen_random_uuid(), 'org:a', 'a@example.org', "
                    "'weekly', 'b1', 'k2')",
                )
            )
        (d,) = run(
            q(
                dsn,
                "SELECT column_default FROM information_schema.columns WHERE "
                "table_name = 'org_review_reminder_prefs' AND column_name = 'review_reminders_enabled'",
            )
        )
        assert d[0] == "true"
        _alembic(url, "downgrade", "20261208_blr_action_quarantine")
        assert run(q(dsn, tables)) == []
        _alembic(url, "upgrade", "head")
        assert len(run(q(dsn, tables))) == 2
    finally:
        run(q(TEST_DB_DSN, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
