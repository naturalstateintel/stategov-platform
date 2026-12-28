"""Self-serve onboarding emails (W96A): templates, calendar copy, enrollment,
the outbox dispatcher, the internal activation endpoint, the Clerk
`user.created` hook, the first-sight hook in auth, and the D22 purge."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import time
import types
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import asyncpg
import httpx
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import text

from legtrack_platform import account_purge, auth, entitlements
from legtrack_platform.api import clerk_webhooks, internal_onboarding
from legtrack_platform.config import Settings
from legtrack_platform.main import app
from legtrack_platform.onboarding import self_serve as ss
from tests.conftest import TEST_DB_DSN

CT = ss.CENTRAL
NOW = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
TOKEN = "svc-token-for-tests"
POSTAL = "Natural State Intelligence LLC, 215 South Arkansas Ave, Russellville, AR 72802"


def _uid() -> str:
    return f"user_{uuid.uuid4().hex[:20]}"


def _org() -> str:
    return f"org_{uuid.uuid4().hex[:20]}"


def _email() -> str:
    return f"Buyer.{uuid.uuid4().hex[:8]}@Example.com"


def settings(**over) -> Settings:
    base = dict(
        self_serve_onboarding_emails_enabled=True,
        email_link_secret="test-email-link-secret-do-not-ship",
        resend_api_key="re_test_key",
        web_base_url="https://app.stategov.io",
        entitlements_service_token=TOKEN,
        alert_email_only_to="",
    )
    base.update(over)
    return Settings(**base)


class FakeMailer:
    def __init__(self, fail: Exception | None = None) -> None:
        self.sent: list[dict] = []
        self.fail = fail

    async def send(self, **kw) -> str:
        if self.fail:
            raise self.fail
        self.sent.append(kw)
        return f"msg_{len(self.sent)}"


@pytest_asyncio.fixture(autouse=True)
async def _clean_outbox():
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute("DELETE FROM self_serve_onboarding_sends")
        await conn.execute("DELETE FROM self_serve_onboarding_enrollments")
        await conn.execute("DELETE FROM user_attributions")
        await conn.execute("DELETE FROM signup_join_notices")
    finally:
        await conn.close()
    yield


@pytest.fixture
def tiers(monkeypatch):
    """Stub the live plan per person ("free", "pro", "enterprise" or None) and orgs."""
    plans: dict[str, str | None] = {}
    orgs: dict[str, tuple[str, ...] | None] = {}

    async def live_tier(uid):
        return plans.get(uid, "free")

    async def user_org_ids(uid, *, fresh=False):
        assert fresh is True
        return orgs.get(uid, ())

    monkeypatch.setattr(ss, "live_tier", live_tier)
    monkeypatch.setattr(ss.entitlements, "user_org_ids", user_org_ids)
    return types.SimpleNamespace(plans=plans, orgs=orgs)


async def _sends(db, uid: str) -> dict[str, dict]:
    rows = (
        await db.execute(
            text("SELECT * FROM self_serve_onboarding_sends WHERE clerk_user_id = :u"), {"u": uid}
        )
    ).mappings().all()
    return {r["email_key"]: dict(r) for r in rows}


async def _enrollments(db, uid: str) -> list[dict]:
    rows = (
        await db.execute(
            text("SELECT * FROM self_serve_onboarding_enrollments WHERE clerk_user_id = :u"),
            {"u": uid},
        )
    ).mappings().all()
    return [dict(r) for r in rows]


# ── Calendar copy ──────────────────────────────────────────────────────────


def _ct(*args) -> datetime:
    return datetime(*args, tzinfo=CT)


@pytest.mark.parametrize(
    ("when", "note"),
    [
        (_ct(2026, 12, 7, 9, 0), ss.FREE_NOTE_BEFORE_DEADLINE),
        (_ct(2026, 12, 11, 23, 59), ss.FREE_NOTE_BEFORE_DEADLINE),
        # 03:00 UTC on Dec 12 is still Dec 11 in Central time.
        (datetime(2026, 12, 12, 3, 0, tzinfo=UTC), ss.FREE_NOTE_BEFORE_DEADLINE),
        (_ct(2026, 12, 12, 0, 0), ss.FREE_NOTE_BEFORE_SESSION),
        (_ct(2027, 1, 11, 11, 59), ss.FREE_NOTE_BEFORE_SESSION),
        (_ct(2027, 1, 11, 12, 0), ss.FREE_NOTE_IN_SESSION),
        (_ct(2027, 3, 1, 8, 0), ss.FREE_NOTE_IN_SESSION),
    ],
)
def test_free_session_note_by_central_time(when, note):
    assert ss.free_session_note(when, session_ended=False) == note


def test_session_notes_after_session_override_dates():
    for when in (_ct(2026, 12, 1), _ct(2027, 1, 11, 12), _ct(2027, 6, 1)):
        assert ss.free_session_note(when, session_ended=True) == ss.FREE_NOTE_AFTER_SESSION
        assert ss.pro_session_note(when, session_ended=True) == ss.PRO_NOTE_AFTER_SESSION


@pytest.mark.parametrize(
    ("when", "note"),
    [
        (_ct(2026, 12, 7), ss.PRO_NOTE_BEFORE_SESSION),
        (_ct(2027, 1, 11, 11, 59, 59), ss.PRO_NOTE_BEFORE_SESSION),
        (datetime(2027, 1, 11, 17, 59, tzinfo=UTC), ss.PRO_NOTE_BEFORE_SESSION),
        (datetime(2027, 1, 11, 18, 0, tzinfo=UTC), ss.PRO_NOTE_IN_SESSION),
        (_ct(2027, 2, 1), ss.PRO_NOTE_IN_SESSION),
    ],
)
def test_pro_session_note_by_central_time(when, note):
    assert ss.pro_session_note(when, session_ended=False) == note


def test_calendar_copy_is_exact():
    assert ss.FREE_NOTE_BEFORE_DEADLINE == (
        "December 11 is the last day to request a feasibility study for certain health care "
        "bills. The regular session opens at noon on January 11. Get the bills you care about "
        "onto a watch list now."
    )
    assert ss.FREE_NOTE_BEFORE_SESSION.startswith("The December 11 deadline for feasibility-study")
    assert ss.FREE_NOTE_AFTER_SESSION.endswith("It's a quick way to see what changed.")
    assert ss.PRO_NOTE_IN_SESSION == "Pick the bills and committees you need to follow this week."


# ── Rendering ──────────────────────────────────────────────────────────────

SUBJECTS = {
    "free_0": "Welcome to StateGov",
    "free_1": "How to catch an Arkansas shell bill",
    "free_2": "When to move up to StateGov Pro",
    "pro_0": "You're in. Pro is active.",
    "pro_1": "What are you watching this session?",
    "pro_2": "A quick check on your session setup",
    "enterprise_0": "Your StateGov workspace is live",
}


def _render(key, **kw):
    kw.setdefault("settings", settings())
    kw.setdefault("now", NOW)
    kw.setdefault("recipient_email", "pat@example.com")
    if key == "enterprise_0":
        kw.setdefault("workspace_invite_url", "https://app.stategov.io/#/settings?invite=a&b=c")
    return ss.render(key, **kw)


@pytest.mark.parametrize("key", sorted(SUBJECTS))
def test_every_template_renders_fully(key):
    r = _render(key)
    assert r.subject == SUBJECTS[key]
    for part in (r.subject, r.text, r.html):
        assert "{{" not in part and "}}" not in part
    if key in ("free_1", "pro_1", "pro_2"):
        url = r.headers["List-Unsubscribe"][1:-1]
        assert r.text.rstrip().endswith("Email preferences\n" + url)
    assert r.html.startswith('<div style="font-family:Arial,Helvetica,sans-serif">')


def test_free_0_copy_is_exact():
    r = _render("free_0")
    assert r.text == (
        "Hey there,\n\n"
        "Thanks for signing up for StateGov. Wanted to check in personally and see if I can help make sure it is useful for you.\n\n"
        "We are constantly refining the product based on user feedback ahead of the January 11 session, so a lot is getting dialed in quickly.\n\n"
        "Quick question - how did you hear about us? And what bills or committees are you planning to watch? Happy to help get your watch lists set up or show you around if anything would help.\n\n"
        "Open StateGov\nhttps://app.stategov.io/\n\nThanks!\nTal\n"
    )
    assert "<p>Hey there,</p>" in r.html
    assert '<p><a href="https://app.stategov.io/">Open StateGov</a></p>' in r.html
    assert "\u2014" not in r.text and "\u2013" not in r.text
    assert "\u2014" not in r.html and "\u2013" not in r.html
    assert r.headers == {}


def test_pro_welcome_directs_buyers_to_the_account_that_started_checkout():
    message = _render("pro_0", recipient_email="billing@example.com")
    for body in (message.text, message.html):
        assert "Open StateGov with the same account you signed in with before checkout." in body
        assert "https://app.stategov.io/?welcome=pro" in body
        assert "email you used at checkout" not in body
        assert "billing@example.com" not in body


@pytest.mark.parametrize(
    ("key", "instruction"),
    [
        ("free_2", "Pro can email you about new filings and amendments"),
        ("pro_0", "Turn on email alerts for a bill you follow."),
        ("pro_2", "Check that your email alerts are on"),
    ],
)
def test_pro_alert_instructions_offer_email_only(key, instruction):
    message = _render(key)
    for body in (message.text, message.html):
        assert instruction in body
        assert not re.search(r"\b(?:text|sms)\b", body, re.IGNORECASE)


def test_day_zero_has_no_unsubscribe_headers_and_follow_ups_do():
    for key in ss.DAY_ZERO:
        assert _render(key).headers == {}
    for key in ss.FOLLOW_UPS:
        h = _render(key).headers
        assert h["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
        url = h["List-Unsubscribe"][1:-1]
        assert h["List-Unsubscribe"] == f"<{url}>"
        base = Settings().api_public_base_url.rstrip("/")
        assert url.startswith(f"{base}/api/email/onboarding/unsubscribe?token=")


def test_free_1_uses_send_time_calendar_note_and_unsubscribe():
    before = _render("free_1", now=_ct(2026, 12, 10, 9))
    after = _render("free_1", now=_ct(2026, 12, 20, 9))
    assert ss.FREE_NOTE_BEFORE_DEADLINE in before.text
    assert f"<p>{ss.FREE_NOTE_BEFORE_DEADLINE}</p>" in before.html
    assert ss.FREE_NOTE_BEFORE_SESSION in after.text
    assert "https://stategov.io/arkansas-legislature/2027-session/" in before.text
    ended = _render("free_1", settings=settings(regular_session_2027_ended=True))
    assert ss.FREE_NOTE_AFTER_SESSION in ended.text


def test_pro_2_uses_pro_session_note():
    r = _render("pro_2", now=_ct(2027, 1, 12, 9))
    assert r.text.startswith(ss.PRO_NOTE_IN_SESSION + "\n\n")
    assert f"<p>{ss.PRO_NOTE_IN_SESSION}</p>" in r.html


def test_free_2_carries_postal_address_and_unsubscribe():
    r = _render("free_2")
    assert r.text.rstrip().endswith(POSTAL)
    assert "Pro is $297 a month for one person." in r.text
    assert "https://stategov.io/upgrade/pro/?src=free-onboarding" in r.html
    assert "Unsubscribe from onboarding emails" in r.text
    assert settings().resend_postal_address == POSTAL


def test_dynamic_values_are_html_escaped():
    s = settings(resend_postal_address='Acme <script>alert("x")</script> & Co')
    r = _render("free_2", settings=s)
    assert "<script>" not in r.html
    assert "Acme &lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; Co" in r.html
    # The text body is plain text and keeps the value as is.
    assert 'Acme <script>alert("x")</script> & Co' in r.text
    e = _render("enterprise_0")
    assert 'href="https://app.stategov.io/#/settings?invite=a&amp;b=c"' in e.html
    assert "https://app.stategov.io/#/settings?invite=a&b=c" in e.text


def test_unresolved_placeholder_blocks_rendering():
    with pytest.raises(ValueError, match="unresolved placeholder"):
        ss.render("enterprise_0", settings=settings(), now=NOW, recipient_email="p@example.com")
    with pytest.raises(ValueError, match="unresolved placeholder"):
        _render("free_2", settings=settings(resend_postal_address="  "))


def test_follow_ups_refuse_without_link_secret():
    with pytest.raises(ValueError, match="EMAIL_LINK_SECRET"):
        _render("pro_1", settings=settings(email_link_secret=""))
    assert _render("pro_0", settings=settings(email_link_secret="")).subject == SUBJECTS["pro_0"]


@pytest.mark.parametrize(
    "url",
    [
        "http://app.stategov.io/#/settings",
        "https://evil.example.com/#/settings",
        "https://app.stategov.io.evil.com/",
        "https://user:pw@app.stategov.io/",
        "https://app.stategov.io:8443/",
        "javascript:alert(1)",
        "//app.stategov.io/",
        'https://app.stategov.io/"><script>',
        "https://app.stategov.io/ x",
        "",
    ],
)
def test_validate_url_rejects(url):
    with pytest.raises(ValueError):
        ss.validate_url(url, settings())
    with pytest.raises(ValueError):
        _render("enterprise_0", workspace_invite_url=url)


@pytest.mark.parametrize(
    "url",
    [
        "https://app.stategov.io/#/settings",
        "https://stategov.io/x",
        "https://api.stategov.io/x",
        "https://staging.stategov.io/x",
        "https://APP.stategov.io/x",
    ],
)
def test_validate_url_accepts_stategov_hosts(url):
    assert ss.validate_url(url, settings()) == url


def test_validate_url_accepts_configured_hosts():
    s = settings(
        self_serve_onboarding_app_url="https://preview.stategov.app",
        api_public_base_url="https://api.example.org",
    )
    assert ss.validate_url("https://preview.stategov.app/x", s)
    assert ss.validate_url("https://api.example.org/api/x", s)
    with pytest.raises(ValueError):
        ss.validate_url(
            "https://api.example.org/x",
            settings(api_public_base_url="https://api.stategov.io"),
        )


def test_idempotency_key_is_deterministic_sha256():
    eid = uuid.uuid4()
    expected = hashlib.sha256(f"ss-onb:{eid}:free_1".encode()).hexdigest()
    assert ss.idempotency_key(eid, "free_1") == expected == ss.idempotency_key(str(eid), "free_1")
    assert ss.idempotency_key(eid, "free_2") != expected


# ── Resend ─────────────────────────────────────────────────────────────────


def _mock_httpx(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    monkeypatch.setattr(ss.httpx, "AsyncClient", factory)


async def test_resend_mailer_request(monkeypatch):
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"id": "re_msg_1"})

    _mock_httpx(monkeypatch, handler)
    r = _render("free_1")
    mid = await ss.ResendMailer(settings()).send(
        to="pat@example.com", subject=r.subject, html=r.html, text_body=r.text,
        idempotency_key="idem-1", headers=r.headers,
    )
    assert mid == "re_msg_1"
    (req,) = seen
    assert str(req.url) == "https://api.resend.com/emails"
    assert req.headers["Authorization"] == "Bearer re_test_key"
    assert req.headers["Idempotency-Key"] == "idem-1"
    body = json.loads(req.content)
    assert body["from"] == "Records Reviewer <onboarding@example.org>"
    assert body["reply_to"] == "admin@example.org"
    assert body["to"] == ["pat@example.com"]
    assert body["subject"] == SUBJECTS["free_1"]
    assert body["text"] == r.text and body["html"] == r.html
    assert body["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"


async def test_resend_mailer_omits_headers_on_day_zero(monkeypatch):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "x"})

    _mock_httpx(monkeypatch, handler)
    r = _render("pro_0")
    await ss.ResendMailer(settings()).send(
        to="p@example.com", subject=r.subject, html=r.html, text_body=r.text,
        idempotency_key="k", headers=r.headers,
    )
    assert "headers" not in bodies[0]


@pytest.mark.parametrize("status", [400, 422, 429, 500, 503])
async def test_resend_errors_never_carry_the_address(monkeypatch, status):
    _mock_httpx(monkeypatch, lambda req: httpx.Response(status, json={"message": "pat@example.com"}))
    with pytest.raises(ss.SendError) as err:
        await ss.ResendMailer(settings()).send(
            to="pat@example.com", subject="s", html="h", text_body="t", idempotency_key="k",
            headers={},
        )
    assert "pat@example.com" not in str(err.value) and str(status) in str(err.value)


async def test_resend_network_error_is_send_error(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("boom pat@example.com")

    _mock_httpx(monkeypatch, handler)
    with pytest.raises(ss.SendError) as err:
        await ss.ResendMailer(settings()).send(
            to="pat@example.com", subject="s", html="h", text_body="t", idempotency_key="k",
            headers={},
        )
    assert "pat@example.com" not in str(err.value)


# ── Plans ──────────────────────────────────────────────────────────────────


async def test_live_tier_maps_d20_plans(monkeypatch):
    for plan, tier in (("free", "free"), ("solo", "free"), ("pro", "pro"), ("builder", "pro"),
                       ("enterprise", "enterprise"), ("all_access", "enterprise")):
        snap = entitlements.resolve({}, {}, {"plan": plan}, "d20", "free")

        async def lookup(org, uid, *, fresh=False, snap=snap):
            assert fresh is True
            return snap

        monkeypatch.setattr(entitlements, "lookup", lookup)
        assert await ss.live_tier("user_x") == tier, plan


async def test_live_tier_unknown_when_provider_down(monkeypatch):
    async def lookup(org, uid, **kw):
        return entitlements._unavailable()

    monkeypatch.setattr(entitlements, "lookup", lookup)
    assert await ss.live_tier("user_x") is None


async def test_live_tier_without_provider_is_free(monkeypatch):
    monkeypatch.setattr(entitlements, "SOLO_PLAN", "free")
    entitlements.clear_entitlements_cache()
    assert await ss.live_tier(_uid()) == "free"


# ── Enrollment ─────────────────────────────────────────────────────────────


async def test_enroll_free_user_queues_three_emails(db, tiers):
    uid, email = _uid(), _email()
    eid = await ss.enroll_free_user(db, uid, email, now=NOW)
    await db.commit()
    assert eid is not None
    (enrollment,) = await _enrollments(db, uid)
    assert enrollment["sequence"] == "free"
    assert enrollment["source_event_id"] == f"free:{uid}"
    assert enrollment["recipient_email"] == email.lower()
    sends = await _sends(db, uid)
    assert {k: s["due_at"] - NOW for k, s in sends.items()} == {
        "free_0": timedelta(0), "free_1": timedelta(days=2), "free_2": timedelta(days=5)
    }
    assert all(s["status"] == "pending" and s["attempts"] == 0 for s in sends.values())
    assert sends["free_1"]["idempotency_key"] == ss.idempotency_key(eid, "free_1")
    # A replay (webhook and first sign-in both firing) changes nothing.
    assert await ss.enroll_free_user(db, uid, email, now=NOW + timedelta(hours=1)) is None
    await db.commit()
    assert len(await _enrollments(db, uid)) == 1 and len(await _sends(db, uid)) == 3


async def test_enroll_free_skips_paid_and_org_people(db, tiers):
    pro, ent, member = _uid(), _uid(), _uid()
    tiers.plans[pro] = "pro"
    tiers.plans[ent] = "enterprise"
    tiers.orgs[member] = ("org_abc",)
    for uid in (pro, ent, member):
        assert await ss.enroll_free_user(db, uid, _email(), now=NOW) is None
    await db.commit()
    for uid in (pro, ent, member):
        assert await _enrollments(db, uid) == []


async def test_enroll_free_raises_when_plan_unknown(db, tiers):
    uid = _uid()
    tiers.plans[uid] = None
    with pytest.raises(ss.TierUnknownError):
        await ss.enroll_free_user(db, uid, _email(), now=NOW)
    other = _uid()
    tiers.orgs[other] = None
    with pytest.raises(ss.TierUnknownError):
        await ss.enroll_free_user(db, other, _email(), now=NOW)
    await db.rollback()


async def test_enroll_free_skips_existing_paid_enrollment(db, tiers):
    uid, email = _uid(), _email()
    await ss.record_pro_activation(db, event_id=f"evt_{uid}", clerk_user_id=uid, email=email, now=NOW)
    await db.commit()
    assert await ss.enroll_free_user(db, uid, email, now=NOW) is None
    await db.commit()
    assert [e["sequence"] for e in await _enrollments(db, uid)] == ["pro"]


async def test_enroll_free_needs_an_address(db, tiers):
    assert await ss.enroll_free_user(db, _uid(), None) is None
    assert await ss.enroll_free_user(db, _uid(), "not-an-email") is None


async def test_pro_activation_cancels_free_follow_ups_and_is_idempotent(db, tiers):
    uid, email = _uid(), _email()
    await ss.enroll_free_user(db, uid, email, now=NOW)
    await db.execute(
        text("UPDATE self_serve_onboarding_sends SET status='sent' WHERE clerk_user_id=:u AND email_key='free_0'"),
        {"u": uid},
    )
    later = NOW + timedelta(days=1)
    eid = await ss.record_pro_activation(db, event_id="evt_1", clerk_user_id=uid, email=email, now=later)
    await db.commit()
    assert eid is not None
    sends = await _sends(db, uid)
    assert sends["free_0"]["status"] == "sent"
    for key in ("free_1", "free_2"):
        assert sends[key]["status"] == "cancelled"
        assert sends[key]["skip_reason"] == "upgraded_to_pro"
    assert {k: sends[k]["due_at"] - later for k in ("pro_0", "pro_1", "pro_2")} == {
        "pro_0": timedelta(0), "pro_1": timedelta(days=3), "pro_2": timedelta(days=10)
    }
    # Replaying the event, or a renewal with a new event id, never restarts it.
    assert await ss.record_pro_activation(db, event_id="evt_1", clerk_user_id=uid, email=email) is None
    assert await ss.record_pro_activation(db, event_id="evt_renewal", clerk_user_id=uid, email=email) is None
    await db.commit()
    pro = [e for e in await _enrollments(db, uid) if e["sequence"] == "pro"]
    assert len(pro) == 1 and pro[0]["source_event_id"] == "evt_1"
    free = [e for e in await _enrollments(db, uid) if e["sequence"] == "free"]
    assert free[0]["cancel_reason"] == "upgraded_to_pro" and free[0]["cancelled_at"] is not None


async def test_source_event_id_is_unique_across_people(db, tiers):
    a, b = _uid(), _uid()
    assert await ss.record_pro_activation(db, event_id="evt_shared", clerk_user_id=a, email=_email())
    assert await ss.record_pro_activation(db, event_id="evt_shared", clerk_user_id=b, email=_email()) is None
    await db.commit()
    assert await _enrollments(db, b) == []


async def test_enterprise_activation_cancels_free_and_pro(db, tiers):
    uid, email, org = _uid(), _email(), _org()
    await ss.enroll_free_user(db, uid, email, now=NOW)
    await ss.record_pro_activation(db, event_id=f"p_{uid}", clerk_user_id=uid, email=email, now=NOW)
    eid = await ss.record_enterprise_activation(
        db, event_id=f"e_{uid}", clerk_user_id=uid, email=email, org_id=org,
        workspace_invite_url="https://app.stategov.io/#/settings", now=NOW,
    )
    await db.commit()
    assert eid
    sends = await _sends(db, uid)
    # free_1/free_2 went with the Pro upgrade; the rest with Enterprise.
    assert sends["free_1"]["skip_reason"] == "upgraded_to_pro"
    assert sends["free_0"]["skip_reason"] == "upgraded_to_pro"
    for key in ("pro_0", "pro_1", "pro_2"):
        assert sends[key]["status"] == "cancelled"
        assert sends[key]["skip_reason"] == "upgraded_to_enterprise"
    assert sends["enterprise_0"]["status"] == "pending"
    assert sends["enterprise_0"]["due_at"] == NOW
    # One Enterprise sequence per organization; another organization gets its own.
    assert await ss.record_enterprise_activation(
        db, event_id=f"e2_{uid}", clerk_user_id=uid, email=email, org_id=org,
        workspace_invite_url="https://app.stategov.io/#/settings",
    ) is None
    assert await ss.record_enterprise_activation(
        db, event_id=f"e3_{uid}", clerk_user_id=uid, email=email, org_id=_org(),
        workspace_invite_url="https://app.stategov.io/#/settings",
    )
    await db.commit()
    assert sum(e["sequence"] == "enterprise" for e in await _enrollments(db, uid)) == 2


# ── Dispatcher ─────────────────────────────────────────────────────────────


async def _free(db, tiers, now=NOW):
    uid, email = _uid(), _email()
    eid = await ss.enroll_free_user(db, uid, email, now=now)
    await db.commit()
    return uid, email, eid


async def test_dispatch_off_touches_nothing(db, tiers):
    uid, _, _ = await _free(db, tiers)
    mailer = FakeMailer()
    out = await ss.dispatch_self_serve_onboarding_outbox(
        db, settings(self_serve_onboarding_emails_enabled=False), now=NOW, mailer=mailer
    )
    assert out == {} and mailer.sent == []
    assert all(s["next_attempt_at"] is None and s["status"] == "pending"
               for s in (await _sends(db, uid)).values())


async def test_dispatch_sends_due_day_zero_only(db, tiers):
    uid, email, eid = await _free(db, tiers)
    mailer = FakeMailer()
    out = await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=mailer)
    assert out == {"sent": 1}
    (msg,) = mailer.sent
    assert msg["to"] == email.lower()
    assert msg["subject"] == "Welcome to StateGov"
    assert msg["idempotency_key"] == ss.idempotency_key(eid, "free_0")
    assert msg["headers"] == {}
    sends = await _sends(db, uid)
    assert sends["free_0"]["status"] == "sent"
    assert sends["free_0"]["provider_message_id"] == "msg_1"
    assert sends["free_0"]["sent_at"] == NOW and sends["free_0"]["attempts"] == 1
    assert sends["free_1"]["status"] == "pending" and sends["free_1"]["next_attempt_at"] is None
    # Nothing more is due until day 2.
    assert await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=mailer) == {}

    day2 = NOW + timedelta(days=2, minutes=1)
    assert await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=day2, mailer=mailer) == {"sent": 1}
    msg = mailer.sent[-1]
    assert msg["subject"] == "How to catch an Arkansas shell bill"
    assert msg["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert ss.FREE_NOTE_BEFORE_DEADLINE in msg["text_body"]


async def test_dispatch_renders_calendar_copy_at_send_time(db, tiers):
    uid, _, _ = await _free(db, tiers)
    mailer = FakeMailer()
    # free_1 was due Dec 9 but goes out Dec 12 after a deferral: the copy is Dec 12's.
    when = _ct(2026, 12, 9, 10).astimezone(UTC) + timedelta(days=0)
    await db.execute(
        text("UPDATE self_serve_onboarding_sends SET status='sent' WHERE clerk_user_id=:u AND email_key='free_0'"),
        {"u": uid},
    )
    await db.execute(
        text("UPDATE self_serve_onboarding_sends SET due_at=:d WHERE clerk_user_id=:u AND email_key='free_1'"),
        {"u": uid, "d": when},
    )
    await db.commit()
    send_at = _ct(2026, 12, 12, 8).astimezone(UTC)
    await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=send_at, mailer=mailer)
    assert ss.FREE_NOTE_BEFORE_SESSION in mailer.sent[0]["text_body"]


async def test_dispatch_skips_suppressed(db, tiers):
    uid, email, _ = await _free(db, tiers)
    await db.execute(
        text("INSERT INTO email_suppressions (email, source) VALUES (:e, 'one_click')"),
        {"e": email.lower()},
    )
    await db.commit()
    mailer = FakeMailer()
    out = await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=mailer)
    assert out == {"skipped": 1} and mailer.sent == []
    s = (await _sends(db, uid))["free_0"]
    assert (s["status"], s["skip_reason"]) == ("skipped", "suppressed")


async def test_opt_out_skips_follow_ups_but_not_day_zero(db, tiers):
    uid, email, _ = await _free(db, tiers)
    await db.execute(
        text("INSERT INTO onboarding_opt_outs (email) VALUES (:e) ON CONFLICT DO NOTHING"),
        {"e": email.lower()},
    )
    await db.commit()
    mailer = FakeMailer()
    assert await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=mailer) == {"sent": 1}
    for days in (2, 5):
        out = await ss.dispatch_self_serve_onboarding_outbox(
            db, settings(), now=NOW + timedelta(days=days, minutes=1), mailer=mailer
        )
        assert out == {"skipped": 1}
    assert len(mailer.sent) == 1
    sends = await _sends(db, uid)
    assert sends["free_1"]["skip_reason"] == sends["free_2"]["skip_reason"] == "opted_out"


async def test_free_follow_up_cancelled_when_person_upgraded(db, tiers):
    uid, _, _ = await _free(db, tiers)
    mailer = FakeMailer()
    await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=mailer)
    tiers.plans[uid] = "pro"
    out = await ss.dispatch_self_serve_onboarding_outbox(
        db, settings(), now=NOW + timedelta(days=2, minutes=1), mailer=mailer
    )
    assert out == {"cancelled": 1} and len(mailer.sent) == 1
    sends = await _sends(db, uid)
    for key in ("free_1", "free_2"):
        assert (sends[key]["status"], sends[key]["skip_reason"]) == ("cancelled", "tier_changed")


async def test_free_follow_up_cancelled_when_person_joined_an_org(db, tiers):
    uid, _, _ = await _free(db, tiers)
    tiers.orgs[uid] = ("org_1",)
    out = await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=FakeMailer())
    assert out == {"cancelled": 1}
    assert {s["status"] for s in (await _sends(db, uid)).values()} == {"cancelled"}


async def test_free_send_deferred_when_plan_unknown(db, tiers):
    uid, _, _ = await _free(db, tiers)
    tiers.plans[uid] = None
    mailer = FakeMailer()
    out = await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=mailer)
    assert out == {"deferred": 1} and mailer.sent == []
    s = (await _sends(db, uid))["free_0"]
    assert s["status"] == "pending" and s["attempts"] == 0
    assert s["next_attempt_at"] == NOW + ss.TIER_DEFER
    # Not retried before the deferral ends, then sent once the plan answers.
    assert await ss.dispatch_self_serve_onboarding_outbox(
        db, settings(), now=NOW + timedelta(minutes=5), mailer=mailer
    ) == {}
    tiers.plans[uid] = "free"
    assert await ss.dispatch_self_serve_onboarding_outbox(
        db, settings(), now=NOW + ss.TIER_DEFER, mailer=mailer
    ) == {"sent": 1}


async def _pro(db, now=NOW):
    uid, email = _uid(), _email()
    eid = await ss.record_pro_activation(db, event_id=f"evt_{uid}", clerk_user_id=uid, email=email, now=now)
    await db.commit()
    return uid, email, eid


async def test_pro_sequence_and_lapse(db, tiers):
    uid, _, _ = await _pro(db)
    tiers.plans[uid] = "pro"
    mailer = FakeMailer()
    assert await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=mailer) == {"sent": 1}
    assert mailer.sent[0]["subject"] == "You're in. Pro is active."
    assert mailer.sent[0]["headers"] == {}
    d3 = NOW + timedelta(days=3)
    assert await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=d3, mailer=mailer) == {"sent": 1}
    assert mailer.sent[1]["subject"] == "What are you watching this session?"
    assert "List-Unsubscribe" in mailer.sent[1]["headers"]
    tiers.plans[uid] = "free"
    d10 = NOW + timedelta(days=10)
    assert await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=d10, mailer=mailer) == {"cancelled": 1}
    s = (await _sends(db, uid))["pro_2"]
    assert (s["status"], s["skip_reason"]) == ("cancelled", "tier_changed")


async def test_pro_follow_up_cancelled_on_enterprise_and_deferred_when_unknown(db, tiers):
    uid, _, _ = await _pro(db)
    await db.execute(
        text("UPDATE self_serve_onboarding_sends SET status='sent' WHERE clerk_user_id=:u AND email_key='pro_0'"),
        {"u": uid},
    )
    await db.commit()
    tiers.plans[uid] = None
    d3 = NOW + timedelta(days=3)
    assert await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=d3, mailer=FakeMailer()) == {"deferred": 1}
    assert (await _sends(db, uid))["pro_1"]["status"] == "pending"
    tiers.plans[uid] = "enterprise"
    out = await ss.dispatch_self_serve_onboarding_outbox(
        db, settings(), now=d3 + ss.TIER_DEFER, mailer=FakeMailer()
    )
    assert out == {"cancelled": 1}
    sends = await _sends(db, uid)
    assert sends["pro_1"]["skip_reason"] == sends["pro_2"]["skip_reason"] == "tier_changed"


async def test_pro_day_zero_sends_before_d20_syncs(db, tiers):
    uid, _, _ = await _pro(db)
    tiers.plans[uid] = None  # D20 has not caught up: pro_0 still goes.
    assert await ss.dispatch_self_serve_onboarding_outbox(
        db, settings(), now=NOW, mailer=FakeMailer()
    ) == {"sent": 1}


async def test_enterprise_day_zero_carries_invite_link(db, tiers):
    uid, email, org = _uid(), _email(), _org()
    await ss.record_enterprise_activation(
        db, event_id=f"e_{uid}", clerk_user_id=uid, email=email, org_id=org,
        workspace_invite_url="https://app.stategov.io/#/settings?org=1&x=2", now=NOW,
    )
    await db.commit()
    mailer = FakeMailer()
    assert await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=mailer) == {"sent": 1}
    msg = mailer.sent[0]
    assert msg["subject"] == "Your StateGov workspace is live"
    assert "Invite teammates\nhttps://app.stategov.io/#/settings?org=1&x=2\n" in msg["text_body"]
    assert 'href="https://app.stategov.io/#/settings?org=1&amp;x=2"' in msg["html"]


async def test_bad_stored_link_fails_without_sending(db, tiers):
    uid, email = _uid(), _email()
    await ss.record_enterprise_activation(
        db, event_id=f"e_{uid}", clerk_user_id=uid, email=email, org_id=_org(),
        workspace_invite_url="https://evil.example.com/steal", now=NOW,
    )
    await db.commit()
    mailer = FakeMailer()
    assert await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=mailer) == {"failed": 1}
    s = (await _sends(db, uid))["enterprise_0"]
    assert (s["status"], s["skip_reason"]) == ("failed", "render_error") and mailer.sent == []


async def test_send_failures_back_off_then_fail(db, tiers):
    uid, _, _ = await _free(db, tiers)
    mailer = FakeMailer(fail=ss.SendError("Resend returned 500"))
    now = NOW
    waits = []
    for attempt in range(1, ss.MAX_ATTEMPTS + 1):
        out = await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=now, mailer=mailer)
        s = (await _sends(db, uid))["free_0"]
        assert s["attempts"] == attempt and s["last_attempted_at"] == now
        if attempt < ss.MAX_ATTEMPTS:
            assert out == {"retry": 1} and s["status"] == "pending"
            waits.append(s["next_attempt_at"] - now)
            # Not picked up before the backoff ends.
            assert await ss.dispatch_self_serve_onboarding_outbox(
                db, settings(), now=now + timedelta(seconds=30), mailer=mailer
            ) == {}
            now = s["next_attempt_at"]
        else:
            assert out == {"failed": 1}
            assert (s["status"], s["skip_reason"], s["next_attempt_at"]) == ("failed", "send_failed", None)
    assert waits == [timedelta(minutes=5), timedelta(minutes=15), timedelta(hours=1),
                     timedelta(hours=4), timedelta(hours=12)]


async def test_failure_logs_never_carry_the_address(db, tiers, caplog):
    _, email, _ = await _free(db, tiers)
    mailer = FakeMailer(fail=RuntimeError(f"rejected {email}"))
    with caplog.at_level("DEBUG"):
        await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=mailer)
    assert email.lower() not in caplog.text.lower()
    assert "re_test_key" not in caplog.text


async def test_stale_sends_are_skipped(db, tiers):
    uid, _, _ = await _free(db, tiers, now=NOW - timedelta(days=30))
    mailer = FakeMailer()
    out = await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=mailer)
    assert out == {"skipped": 3} and mailer.sent == []
    assert {s["skip_reason"] for s in (await _sends(db, uid)).values()} == {"stale"}


async def test_allowlist_holds_other_addresses(db, tiers):
    uid, _, _ = await _free(db, tiers)
    out = await ss.dispatch_self_serve_onboarding_outbox(
        db, settings(alert_email_only_to="tal@example.com"), now=NOW, mailer=FakeMailer()
    )
    assert out == {"skipped": 1}
    assert (await _sends(db, uid))["free_0"]["skip_reason"] == "not_allowlisted"


async def test_claim_leases_rows_so_a_second_worker_skips_them(db, tiers):
    await _free(db, tiers)
    rows = await ss._claim(db, NOW, 50, None)
    assert [r["email_key"] for r in rows] == ["free_0"]
    assert await ss._claim(db, NOW, 50, None) == []
    assert await ss._claim(db, NOW + ss.CLAIM_LEASE, 50, None) != []


async def test_dispatch_can_be_limited_to_one_enrollment(db, tiers):
    a, _, eid_a = await _free(db, tiers)
    b, _, _ = await _free(db, tiers)
    mailer = FakeMailer()
    out = await ss.dispatch_self_serve_onboarding_outbox(
        db, settings(), now=NOW, mailer=mailer, enrollment_id=eid_a
    )
    assert out == {"sent": 1}
    assert (await _sends(db, a))["free_0"]["status"] == "sent"
    assert (await _sends(db, b))["free_0"]["status"] == "pending"


async def test_dispatch_without_resend_key_sends_nothing(db, tiers):
    uid, _, _ = await _free(db, tiers)
    assert await ss.dispatch_self_serve_onboarding_outbox(db, settings(resend_api_key=""), now=NOW) == {}
    assert (await _sends(db, uid))["free_0"]["next_attempt_at"] is None


# ── Internal endpoint ──────────────────────────────────────────────────────


@pytest.fixture
def api(endpoint_client, monkeypatch, tiers):
    s = settings()
    monkeypatch.setattr(internal_onboarding, "get_settings", lambda: s)
    sent: list[dict] = []

    class Mailer(FakeMailer):
        def __init__(self, _settings):
            super().__init__()
            self.sent = sent

    monkeypatch.setattr(ss, "ResendMailer", Mailer)
    return types.SimpleNamespace(client=endpoint_client, settings=s, sent=sent, tiers=tiers)


def _event(**over):
    body = {"event_id": f"evt_{uuid.uuid4().hex}", "kind": "pro_activated",
            "clerk_user_id": _uid(), "email": _email()}
    body.update(over)
    return body


def _post_event(client, body, token=TOKEN):
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return client.post("/api/internal/onboarding/events", json=body, headers=headers)


def test_endpoint_fails_closed_without_token(endpoint_client, monkeypatch):
    monkeypatch.setattr(internal_onboarding, "get_settings", lambda: settings(entitlements_service_token=""))
    assert _post_event(endpoint_client, _event()).status_code == 503


def test_endpoint_rejects_missing_or_wrong_token(api):
    assert _post_event(api.client, _event(), token=None).status_code == 401
    assert _post_event(api.client, _event(), token="nope").status_code == 401
    r = api.client.post("/api/internal/onboarding/events", json=_event(),
                        headers={"Authorization": f"Basic {TOKEN}"})
    assert r.status_code == 401


@pytest.mark.parametrize(
    "over",
    [
        {"event_id": ""},
        {"event_id": "x" * 201},
        {"kind": "free_activated"},
        {"clerk_user_id": "user_short"},
        {"clerk_user_id": "usr_abcdefghijkl"},
        {"email": "not an email"},
        {"email": "a@b"},
        {"kind": "enterprise_activated"},
        {"kind": "enterprise_activated", "org_id": "org_bad!"},
        {"kind": "enterprise_activated", "org_id": "org_abcdefghijkl",
         "workspace_invite_url": "https://evil.example.com/x"},
        {"kind": "enterprise_activated", "org_id": "org_abcdefghijkl",
         "workspace_invite_url": "http://app.stategov.io/x"},
    ],
)
def test_endpoint_validates_body(api, over):
    assert _post_event(api.client, _event(**over)).status_code == 422


async def test_endpoint_pro_activation_sends_day_zero_now(api, db):
    uid = _uid()
    body = _event(clerk_user_id=uid)
    r = _post_event(api.client, body)
    assert r.status_code == 200, r.text
    assert r.json()["enrolled"] is True and r.json()["dispatched"] == {"sent": 1}
    assert [m["subject"] for m in api.sent] == ["You're in. Pro is active."]
    sends = await _sends(db, uid)
    assert sends["pro_0"]["status"] == "sent"
    assert sends["pro_1"]["status"] == sends["pro_2"]["status"] == "pending"
    # A replay is acknowledged and changes nothing.
    r = _post_event(api.client, body)
    assert r.status_code == 200 and r.json()["enrolled"] is False and len(api.sent) == 1


async def test_endpoint_ack_survives_send_failure(api, db, monkeypatch):
    class Broken(FakeMailer):
        def __init__(self, _settings):
            super().__init__(fail=ss.SendError("Resend returned 503"))

    monkeypatch.setattr(ss, "ResendMailer", Broken)
    uid = _uid()
    r = _post_event(api.client, _event(clerk_user_id=uid))
    assert r.status_code == 200 and r.json()["enrolled"] is True
    s = (await _sends(db, uid))["pro_0"]
    assert s["status"] == "pending" and s["attempts"] == 1 and s["next_attempt_at"] is not None


async def test_endpoint_ack_survives_dispatch_crash(api, db, monkeypatch):
    async def boom(*a, **kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(ss, "dispatch_self_serve_onboarding_outbox", boom)
    uid = _uid()
    r = _post_event(api.client, _event(clerk_user_id=uid))
    assert r.status_code == 200
    assert (await _sends(db, uid))["pro_0"]["status"] == "pending"


async def test_endpoint_does_not_send_when_disabled(api, db, monkeypatch):
    monkeypatch.setattr(
        internal_onboarding, "get_settings",
        lambda: settings(self_serve_onboarding_emails_enabled=False),
    )
    uid = _uid()
    r = _post_event(api.client, _event(clerk_user_id=uid))
    assert r.status_code == 200 and r.json()["dispatched"] == {} and api.sent == []
    assert len(await _sends(db, uid)) == 3


async def test_endpoint_enterprise_activation(api, db):
    uid, email = _uid(), _email()
    await ss.enroll_free_user(db, uid, email, now=datetime.now(UTC) - timedelta(minutes=5))
    await db.commit()
    org = "org_" + "a" * 12
    r = _post_event(api.client, _event(kind="enterprise_activated", clerk_user_id=uid,
                                       email=email, org_id=org))
    assert r.status_code == 200, r.text
    assert r.json()["dispatched"] == {"sent": 1}
    (msg,) = api.sent
    assert msg["subject"] == "Your StateGov workspace is live"
    assert ss.DEFAULT_WORKSPACE_INVITE_URL in msg["text_body"]
    sends = await _sends(db, uid)
    assert {sends[k]["skip_reason"] for k in ("free_0", "free_1", "free_2")} == {"upgraded_to_enterprise"}
    (ent,) = [e for e in await _enrollments(db, uid) if e["sequence"] == "enterprise"]
    assert ent["org_id"] == org and ent["workspace_invite_url"] == ss.DEFAULT_WORKSPACE_INVITE_URL


# ── Clerk user.created ─────────────────────────────────────────────────────


def _sign(secret: str, msg_id: str, ts: str, body: bytes) -> str:
    key = base64.b64decode(secret[len("whsec_"):])
    return "v1," + base64.b64encode(
        hmac.new(key, f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()
    ).decode()


@pytest.fixture
def webhook(endpoint_client, monkeypatch, tiers):
    secret = "whsec_" + base64.b64encode(b"s" * 24).decode()
    s = settings(clerk_webhook_secret=secret, self_serve_onboarding_emails_enabled=False)
    monkeypatch.setattr(clerk_webhooks, "get_settings", lambda: s)

    def post(data: dict):
        body = json.dumps({"type": "user.created", "data": data}).encode()
        ts, mid = str(int(time.time())), f"m{uuid.uuid4().hex[:8]}"
        return endpoint_client.post(
            "/api/clerk/webhooks", content=body,
            headers={"svix-id": mid, "svix-timestamp": ts, "svix-signature": _sign(secret, mid, ts, body)},
        )

    return types.SimpleNamespace(post=post, tiers=tiers)


def _user(uid, email, status="verified", **extra):
    return {
        "id": uid,
        "primary_email_address_id": "idn_1",
        "email_addresses": [
            {"id": "idn_0", "email_address": "other@example.com", "verification": {"status": "verified"}},
            {"id": "idn_1", "email_address": email, "verification": {"status": status}},
        ],
        **extra,
    }


async def test_user_created_enrolls_verified_free_user(webhook, db):
    uid, email = _uid(), _email()
    r = webhook.post(_user(uid, email, organization_memberships=[]))
    assert r.status_code == 200 and r.json()["onboarding"] == "enrolled"
    (e,) = await _enrollments(db, uid)
    assert e["sequence"] == "free" and e["recipient_email"] == email.lower()
    assert webhook.post(_user(uid, email)).json()["onboarding"] == "skipped"


async def test_user_created_skips_unverified_org_members_and_paid(webhook, db):
    a, b, c = _uid(), _uid(), _uid()
    assert webhook.post(_user(a, _email(), status="unverified")).json()["onboarding"] == "unverified"
    assert webhook.post(_user(b, _email(), organization_memberships=[{"id": "orgmem_1"}])).json()[
        "onboarding"] == "organization_member"
    webhook.tiers.plans[c] = "pro"
    assert webhook.post(_user(c, _email())).json()["onboarding"] == "skipped"
    for uid in (a, b, c):
        assert await _enrollments(db, uid) == []


async def test_user_created_asks_for_retry_when_plan_unknown(webhook, db):
    uid = _uid()
    webhook.tiers.plans[uid] = None
    assert webhook.post(_user(uid, _email())).status_code == 503
    assert await _enrollments(db, uid) == []


def test_verified_primary_email_requires_primary_and_verified():
    assert clerk_webhooks.verified_primary_email(_user("u", "p@example.com")) == "p@example.com"
    assert clerk_webhooks.verified_primary_email(_user("u", "p@example.com", status="unverified")) is None
    assert clerk_webhooks.verified_primary_email({"email_addresses": []}) is None


# ── First sight in auth ────────────────────────────────────────────────────


async def test_first_sight_without_org_enrolls_free(db, tiers, monkeypatch):
    uid, email = _uid(), _email()

    async def fetch(_uid):
        return email

    monkeypatch.setattr(auth, "_fetch_clerk_email", fetch)
    user = await auth.user_for_clerk_id(db, uid, claims={"sub": uid})
    assert user.clerk_user_id == uid
    (e,) = await _enrollments(db, uid)
    assert e["sequence"] == "free"


async def test_first_sight_skips_existing_users_orgs_paid_and_no_claims(db, tiers, monkeypatch):
    async def fetch(_uid):
        return "someone@example.com"

    monkeypatch.setattr(auth, "_fetch_clerk_email", fetch)
    in_org, paid, internal, existing = _uid(), _uid(), _uid(), _uid()
    await auth.user_for_clerk_id(db, in_org, claims={"sub": in_org, "org_id": "org_x"})
    tiers.plans[paid] = "enterprise"
    await auth.user_for_clerk_id(db, paid, claims={"sub": paid})
    await auth.user_for_clerk_id(db, internal)
    await auth.user_for_clerk_id(db, existing)  # row exists before the session's first request
    await auth.user_for_clerk_id(db, existing, claims={"sub": existing})
    for uid in (in_org, paid, internal, existing):
        assert await _enrollments(db, uid) == []
    await db.execute(text("DELETE FROM users WHERE clerk_user_id = ANY(:u)"),
                     {"u": [in_org, paid, internal, existing]})
    await db.commit()


async def test_first_sight_never_fails_on_plan_outage(db, tiers, monkeypatch):
    uid = _uid()

    async def fetch(_uid):
        return "x@example.com"

    monkeypatch.setattr(auth, "_fetch_clerk_email", fetch)
    tiers.plans[uid] = None
    user = await auth.user_for_clerk_id(db, uid, claims={"sub": uid})
    assert user.clerk_user_id == uid and await _enrollments(db, uid) == []


# ── D22 purge ──────────────────────────────────────────────────────────────


async def test_purge_user_removes_their_onboarding(db, tiers):
    uid, _, _ = await _free(db, tiers)
    other, _, _ = await _free(db, tiers)
    await ss.record_pro_activation(db, event_id=f"p_{uid}", clerk_user_id=uid, email=_email())
    await db.commit()
    counts = await account_purge.purge_clerk_user(db, uid)
    await db.commit()
    assert counts["self_serve_onboarding_enrollments"] == 2
    assert counts["self_serve_onboarding_sends"] == 6
    assert await _enrollments(db, uid) == [] and await _sends(db, uid) == {}
    assert len(await _sends(db, other)) == 3


async def test_purge_org_removes_enterprise_onboarding(db, tiers):
    uid, org, keep = _uid(), _org(), _org()
    for o in (org, keep):
        await ss.record_enterprise_activation(
            db, event_id=f"e_{o}", clerk_user_id=uid, email=_email(), org_id=o,
            workspace_invite_url="https://app.stategov.io/#/settings",
        )
    await db.commit()
    counts = await account_purge.purge_clerk_org(db, org)
    await db.commit()
    assert counts["self_serve_onboarding_enrollments"] == 1
    assert counts["self_serve_onboarding_sends"] == 1
    assert [e["org_id"] for e in await _enrollments(db, uid)] == [keep]


async def test_purge_org_without_onboarding_adds_no_keys(db):
    counts = await account_purge.purge_clerk_org(db, _org())
    await db.rollback()
    assert not any(k.startswith("self_serve") for k in counts)


# ── Worker ─────────────────────────────────────────────────────────────────


async def test_worker_pass_is_a_noop_when_disabled(monkeypatch):
    from legtrack_platform.workers import org_mail

    monkeypatch.setattr(org_mail, "get_settings", lambda: settings(self_serve_onboarding_emails_enabled=False))

    def never():
        raise AssertionError("no session when disabled")

    monkeypatch.setattr(org_mail, "sessionmaker", never)
    assert await org_mail.self_serve_onboarding_pass() == {}


async def test_worker_pass_never_raises(monkeypatch):
    from legtrack_platform.workers import org_mail

    monkeypatch.setattr(org_mail, "get_settings", lambda: settings())

    def broken():
        raise RuntimeError("no database")

    monkeypatch.setattr(org_mail, "sessionmaker", broken)
    assert await org_mail.self_serve_onboarding_pass() == {}


def test_routes_are_mounted():
    paths = {getattr(r, "path", "") for r in app.routes}
    assert "/api/internal/onboarding/events" in paths
    assert urlsplit(ss.DEFAULT_WORKSPACE_INVITE_URL).hostname == "app.stategov.io"
    assert isinstance(TestClient, type)


async def test_free_welcome_never_follows_pro_activation(db, tiers):
    uid, email, _ = await _free(db, tiers)
    await ss.record_pro_activation(db, event_id=f"p_{uid}", clerk_user_id=uid, email=email, now=NOW)
    await db.commit()
    tiers.plans[uid] = "pro"
    mailer = FakeMailer()
    out = await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=mailer)
    assert out == {"sent": 1}
    assert [m["subject"] for m in mailer.sent] == ["You're in. Pro is active."]
    s = (await _sends(db, uid))["free_0"]
    assert (s["status"], s["skip_reason"]) == ("cancelled", "upgraded_to_pro")


# ── Review fixes: token precedence, fresh plan reads, upgrade races ────────


def test_endpoint_prefers_onboarding_internal_token(endpoint_client, monkeypatch, tiers):
    s = settings(onboarding_internal_token="onb-token", entitlements_service_token=TOKEN)
    monkeypatch.setattr(internal_onboarding, "get_settings", lambda: s)
    monkeypatch.setattr(ss, "ResendMailer", lambda _s: FakeMailer())
    assert _post_event(endpoint_client, _event(), token=TOKEN).status_code == 401
    assert _post_event(endpoint_client, _event(), token="onb-token").status_code == 200


def test_endpoint_falls_back_to_entitlements_token(endpoint_client, monkeypatch, tiers):
    s = settings(onboarding_internal_token="", entitlements_service_token=TOKEN)
    monkeypatch.setattr(internal_onboarding, "get_settings", lambda: s)
    monkeypatch.setattr(ss, "ResendMailer", lambda _s: FakeMailer())
    assert _post_event(endpoint_client, _event(), token=TOKEN).status_code == 200
    assert _post_event(endpoint_client, _event(), token="onb-token").status_code == 401
    both_unset = settings(onboarding_internal_token="", entitlements_service_token="")
    monkeypatch.setattr(internal_onboarding, "get_settings", lambda: both_unset)
    assert _post_event(endpoint_client, _event(), token="").status_code == 503


async def test_live_tier_bypasses_the_cached_free_answer(monkeypatch):
    """Signed up (Free cached for 60s), paid seconds later: the plan reads as Pro."""
    uid = _uid()
    answers = iter([
        entitlements.resolve({}, {}, {"plan": "free"}, "d20", "free"),
        entitlements.resolve({}, {}, {"plan": "pro"}, "d20", "free"),
    ])

    async def solo(user_id):
        return next(answers)

    monkeypatch.setattr(entitlements, "_lookup_solo", solo)
    entitlements.clear_entitlements_cache()
    assert (await entitlements.lookup(None, uid)).plan == "free"  # now cached
    assert (await entitlements.lookup(None, uid)).plan == "free"  # the cache answers
    assert await ss.live_tier(uid) == "pro"


async def test_org_membership_read_is_fresh(monkeypatch):
    uid = _uid()
    answers = iter([(), ("org_new",)])

    async def fetch(user_id):
        return next(answers)

    monkeypatch.setattr(entitlements, "_fetch_user_org_ids", fetch)
    entitlements.clear_entitlements_cache()
    assert await entitlements.user_org_ids(uid) == ()
    assert await entitlements.user_org_ids(uid, fresh=True) == ("org_new",)


async def test_rapid_upgrade_never_gets_free_welcome(db, monkeypatch):
    """Free cached at sign-up, Pro bought before free_0 goes: no Free email."""
    uid, email = _uid(), _email()
    plan = {"now": "free"}

    async def solo(user_id):
        return entitlements.resolve({}, {}, {"plan": plan["now"]}, "d20", "free")

    async def no_orgs(user_id):
        return ()

    monkeypatch.setattr(entitlements, "_lookup_solo", solo)
    monkeypatch.setattr(entitlements, "_fetch_user_org_ids", no_orgs)
    entitlements.clear_entitlements_cache()
    assert await ss.enroll_free_user(db, uid, email, now=NOW)
    await db.commit()
    plan["now"] = "pro"  # paid; D20 knows, the cache still says Free
    assert (await entitlements.lookup(None, uid)).plan == "free"
    mailer = FakeMailer()
    out = await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=mailer)
    assert out == {"cancelled": 1} and mailer.sent == []
    s = (await _sends(db, uid))["free_0"]
    assert (s["status"], s["skip_reason"]) == ("cancelled", "tier_changed")


async def test_pro_activation_cancels_pending_free_welcome(db, tiers):
    uid, email, _ = await _free(db, tiers)
    await ss.record_pro_activation(db, event_id=f"p_{uid}", clerk_user_id=uid, email=email, now=NOW)
    await db.commit()
    sends = await _sends(db, uid)
    for key in ("free_0", "free_1", "free_2"):
        assert (sends[key]["status"], sends[key]["skip_reason"]) == ("cancelled", "upgraded_to_pro")


async def _activate_elsewhere(uid: str, email: str) -> None:
    """Pro activation committed from another connection (the endpoint)."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from tests.conftest import TEST_DB_URL

    engine = create_async_engine(TEST_DB_URL)
    try:
        async with async_sessionmaker(engine)() as other:
            await ss.record_pro_activation(
                other, event_id=f"race_{uid}", clerk_user_id=uid, email=email, now=NOW
            )
            await other.commit()
    finally:
        await engine.dispose()


async def test_activation_after_checks_but_before_send_wins(db, tiers, monkeypatch):
    """The plan checks pass, then Pro activates before Resend is called: nothing is sent."""
    uid, email, _ = await _free(db, tiers)
    real = ss.free_applies

    async def checks_then_upgrade(session, user_id):
        answer = await real(session, user_id)
        await _activate_elsewhere(uid, email)
        return answer

    monkeypatch.setattr(ss, "free_applies", checks_then_upgrade)
    mailer = FakeMailer()
    out = await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=mailer)
    assert out == {"cancelled": 1} and mailer.sent == []
    s = (await _sends(db, uid))["free_0"]
    assert (s["status"], s["skip_reason"]) == ("cancelled", "upgraded_to_pro")


async def test_higher_tier_enrollment_blocks_send_even_if_row_still_pending(db, tiers, monkeypatch):
    uid, email, _ = await _free(db, tiers)
    real = ss.free_applies

    async def checks_then_enroll(session, user_id):
        answer = await real(session, user_id)
        # A Pro enrollment that has not cancelled this row (as if mid-activation).
        await session.execute(
            text(
                "INSERT INTO self_serve_onboarding_enrollments "
                "(clerk_user_id, sequence, source_event_id, recipient_email) "
                "VALUES (:u, 'pro', :src, :e)"
            ),
            {"u": user_id, "src": f"raw_{user_id}", "e": email.lower()},
        )
        await session.commit()
        return answer

    monkeypatch.setattr(ss, "free_applies", checks_then_enroll)
    mailer = FakeMailer()
    out = await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=mailer)
    assert out == {"cancelled": 1} and mailer.sent == []
    assert (await _sends(db, uid))["free_0"]["status"] == "cancelled"


async def test_activation_during_send_leaves_the_sending_row_alone(db, tiers):
    """Once a row is 'sending', an upgrade's cancellation does not overwrite it."""
    uid, email, _ = await _free(db, tiers)
    mailer_calls = []

    class SlowMailer(FakeMailer):
        async def send(self, **kw):
            # Pro activates while Resend is being called.
            await _activate_elsewhere(uid, email)
            mailer_calls.append(kw)
            return "msg_race"

    out = await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=SlowMailer())
    assert out == {"sent": 1} and len(mailer_calls) == 1
    sends = await _sends(db, uid)
    assert (sends["free_0"]["status"], sends["free_0"]["provider_message_id"]) == ("sent", "msg_race")
    assert sends["free_1"]["status"] == sends["free_2"]["status"] == "cancelled"


async def test_crashed_send_is_retried_after_its_lease_with_same_key(db, tiers):
    uid, _, eid = await _free(db, tiers)
    rows = await ss._claim(db, NOW, 50, None)
    assert await ss._begin_send(db, rows[0], NOW)  # then the worker dies
    assert (await _sends(db, uid))["free_0"]["status"] == "sending"
    mailer = FakeMailer()
    assert await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=NOW, mailer=mailer) == {}
    later = NOW + ss.CLAIM_LEASE
    assert await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=later, mailer=mailer) == {"sent": 1}
    assert mailer.sent[0]["idempotency_key"] == ss.idempotency_key(eid, "free_0")


async def test_failed_attempt_returns_row_to_pending(db, tiers):
    uid, _, _ = await _free(db, tiers)
    await ss.dispatch_self_serve_onboarding_outbox(
        db, settings(), now=NOW, mailer=FakeMailer(fail=ss.SendError("Resend returned 500"))
    )
    s = (await _sends(db, uid))["free_0"]
    assert s["status"] == "pending" and s["attempts"] == 1


async def test_welcome_link_is_an_opaque_once_only_prefill(db, tiers, endpoint_client):
    now = datetime.now(UTC)
    uid, email, _ = await _free(db, tiers, now=now)
    mailer = FakeMailer()
    await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=now, mailer=mailer)
    msg, = mailer.sent
    url = msg["text_body"].split("Open StateGov\n")[1].splitlines()[0]
    assert f'href="{url}"' in msg["html"]
    assert url.startswith("https://app.stategov.io/signin.html#welcome=")
    assert email.lower() not in url.lower() and uid not in url and not urlsplit(url).query
    token = urlsplit(url).fragment.removeprefix("welcome=")
    route = "/api/onboarding/welcome"
    assert endpoint_client.get(route).status_code == 405
    for bad in [token[:-1], token[:-1] + ("0" if token[-1] != "0" else "1"), email]:
        r = endpoint_client.post(route, json={"token": bad})
        assert r.status_code == 410 and bad not in r.text
    for active in (uid, _uid()):
        r = endpoint_client.post(route, json={"token": token, "active_user": active})
        assert r.json() == {"matches": active == uid}
    r = endpoint_client.post(route, json={"token": token})
    assert r.status_code == 200
    assert r.json() == {"email": email.lower()}
    assert "no-store" in r.headers["cache-control"]
    replay = endpoint_client.post(route, json={"token": token})
    assert replay.status_code == 410 and email.lower() not in replay.text
    assert len(mailer.sent) == 1


async def test_welcome_link_does_not_accept_a_pending_team_invitation(db, tiers, endpoint_client):
    now = datetime.now(UTC)
    uid, email, _ = await _free(db, tiers, now=now)
    mailer = FakeMailer()
    await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=now, mailer=mailer)
    url = mailer.sent[0]["text_body"].split("Open StateGov\n")[1].splitlines()[0]
    token = urlsplit(url).fragment.removeprefix("welcome=")
    invitation_id = await db.scalar(
        text("""INSERT INTO pending_watch_list_grants (org_id, email_lower, list_id, invited_by)
                VALUES (:org, :email, 'team', 'inviter') RETURNING id"""),
        {"org": f"org_{uid}", "email": email.lower()},
    )
    await db.commit()
    try:
        for payload in ({"token": token, "active_user": uid}, {"token": token}):
            response = endpoint_client.post("/api/onboarding/welcome", json=payload)
            assert response.status_code == 200
        pending = await db.scalar(
            text("""SELECT claimed_at IS NULL AND claimed_user_id IS NULL
                    FROM pending_watch_list_grants WHERE id=:id"""),
            {"id": invitation_id},
        )
        assert pending is True
    finally:
        await db.execute(
            text("DELETE FROM pending_watch_list_grants WHERE id=:id"), {"id": invitation_id}
        )
        await db.commit()


async def test_welcome_exchange_requires_recent_free_delivery(db, tiers, endpoint_client):
    from legtrack_platform.onboarding import welcome

    now = datetime.now(UTC) - timedelta(days=4)
    uid, _, _ = await _free(db, tiers, now=now)
    rows = await _sends(db, uid)
    route = "/api/onboarding/welcome"

    def claim(key):
        token = welcome.sign(rows[key]["id"], settings().email_link_secret)
        return endpoint_client.post(route, json={"token": token})

    assert claim("free_0").status_code == 410
    await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=now, mailer=FakeMailer())
    assert claim("free_0").status_code == 410
    await ss.dispatch_self_serve_onboarding_outbox(
        db, settings(), now=datetime.now(UTC), mailer=FakeMailer()
    )
    assert claim("free_1").status_code == 410
    assert all(r["welcome_claimed_at"] is None for r in (await _sends(db, uid)).values())


async def test_only_one_tab_can_exchange_a_welcome_link(db, tiers, endpoint_client):
    now = datetime.now(UTC)
    _, email, _ = await _free(db, tiers, now=now)
    mailer = FakeMailer()
    await ss.dispatch_self_serve_onboarding_outbox(db, settings(), now=now, mailer=mailer)
    message, = mailer.sent
    token = message["text_body"].split("#welcome=")[1].splitlines()[0]
    responses = await asyncio.gather(*(
        asyncio.to_thread(
            endpoint_client.post, "/api/onboarding/welcome", json={"token": token}
        ) for _ in range(4)
    ))
    assert sorted(r.status_code for r in responses) == [200, 410, 410, 410]
    assert sum(email.lower() in r.text for r in responses) == 1


def test_unsigned_welcome_is_an_ordinary_link():
    message = ss.render(
        "free_0",
        settings=settings(email_link_secret=""),
        now=NOW,
        recipient_email=_email(),
        send_id=uuid.uuid4(),
    )
    assert "https://app.stategov.io/" in message.html
    assert "#welcome=" not in message.html + message.text


def test_welcome_limits_oversized_bodies(endpoint_client):
    r = endpoint_client.post("/api/onboarding/welcome", json={"token": "x" * 1_000_000})
    assert r.status_code == 413


def test_payment_link_alert_uses_only_the_private_signup_inbox(api, monkeypatch):
    url = "/api/internal/onboarding/payment-link-alerts"
    key = str(uuid.uuid4())
    headers = {"Authorization": f"Bearer {TOKEN}", "Idempotency-Key": key}
    notice = dict(amount_cents=24700, currency="usd", plan="pro", outcome="unclaimed",
                  paid_at="2026-12-26T16:00:00Z", stripe_checkout_session_id="cs_test_private")
    api.settings.signup_join_alert_to = "operator@example.test"
    api.settings.signup_join_alert_enabled = True

    def post(**changes):
        return api.client.post(url, headers=headers, json={**notice, **changes})

    assert api.client.post(url, json=notice).status_code == 401
    assert post(email="buyer@example.test").status_code == 422
    assert post(stripe_checkout_session_id="cs_test\nother").status_code == 422
    api.settings.signup_join_alert_enabled = False
    assert post().status_code == 503
    assert not api.sent
    api.settings.signup_join_alert_enabled = True
    assert post().json() == {"accepted": True}
    assert post().json() == {"accepted": True}
    first, retry = api.sent
    assert first == retry
    assert first["idempotency_key"] == f"payment-link-{key}"
    assert first["to"] == "operator@example.test"
    for field in ("html", "text_body"):
        for expected in ("USD 247.00", "pro", "unclaimed", "2026-12-26T16:00:00", "cs_test_private"):
            assert expected in first[field]
        assert "@" not in first[field]
    monkeypatch.setattr(ss, "ResendMailer", lambda _: FakeMailer(ss.SendError("fail")))
    failed = post()
    assert failed.status_code == 503 and "cs_test_private" not in failed.text
