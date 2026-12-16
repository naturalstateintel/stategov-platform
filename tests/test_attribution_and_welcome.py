"""Tests for first-touch campaign attribution, personalized Day 0 welcome, and internal join alerts."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from datetime import UTC, datetime

import asyncpg
import httpx
import pytest_asyncio
from sqlalchemy import text

from legtrack_platform import account_purge
from legtrack_platform import attribution as attr_mod
from legtrack_platform.api import clerk_webhooks, org_workspace
from legtrack_platform.config import Settings
from legtrack_platform.db import get_session
from legtrack_platform.main import app
from legtrack_platform.onboarding import self_serve as ss
from tests.conftest import TEST_DB_DSN

NOW = datetime(2026, 12, 16, 1, 0, tzinfo=UTC)
WEBHOOK_SECRET = "whsec_" + base64.b64encode(b"attribution-test-webhook-secret!!").decode()


def _uid() -> str:
    return f"user_{uuid.uuid4().hex[:20]}"


def _email(prefix: str = "reader") -> str:
    return f"{prefix}.{uuid.uuid4().hex[:8]}@example.com"


def _settings(**over) -> Settings:
    base = dict(
        self_serve_onboarding_emails_enabled=True,
        signup_join_alert_enabled=True,
        signup_join_alert_to="admin@example.org",
        email_link_secret="test-email-link-secret-do-not-ship",
        resend_api_key="re_test_key",
        clerk_webhook_secret=WEBHOOK_SECRET,
        web_base_url="https://app.stategov.io",
        alert_email_only_to="",
    )
    base.update(over)
    return Settings(**base)


def _sign_webhook(payload: dict) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(payload).encode()
    msg_id = f"msg_{uuid.uuid4().hex[:12]}"
    ts = str(int(time.time()))
    key = base64.b64decode(WEBHOOK_SECRET.removeprefix("whsec_"))
    sig = base64.b64encode(
        hmac.new(key, f"{msg_id}.{ts}.".encode() + raw, hashlib.sha256).digest()
    ).decode()
    return raw, {"svix-id": msg_id, "svix-timestamp": ts, "svix-signature": f"v1,{sig}"}


class FakeMailer:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, **kw) -> str:
        self.sent.append(kw)
        return f"msg_{len(self.sent)}"


@pytest_asyncio.fixture(autouse=True)
async def _clean():
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute("DELETE FROM self_serve_onboarding_sends")
        await conn.execute("DELETE FROM self_serve_onboarding_enrollments")
        await conn.execute("DELETE FROM user_attributions")
        await conn.execute("DELETE FROM signup_join_notices")
    finally:
        await conn.close()
    yield


@pytest_asyncio.fixture
async def api_client(db):
    async def _override_db():
        yield db

    app.dependency_overrides[get_session] = _override_db
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_session, None)


def test_attribution_sanitizer_and_masking():
    raw = {
        "utm_source": "  meta \n",
        "utm_campaign": "jan11_prefile",
        "fbclid": "IwAR_secret_click_id_999",
        "gclid": "Cj0KCQiA_secret_gclid",
        "ref": "PARTNER7",
        "unknown_key": "ignored",
        "nested": {"bad": 1},
    }
    clean = attr_mod.sanitize_attribution(raw)
    assert clean == {
        "utm_source": "meta",
        "utm_campaign": "jan11_prefile",
        "fbclid": "IwAR_secret_click_id_999",
        "gclid": "Cj0KCQiA_secret_gclid",
        "ref": "PARTNER7",
    }
    masked = attr_mod.mask_for_display(clean)
    assert masked["fbclid"] == "present (redacted)"
    assert masked["gclid"] == "present (redacted)"
    summary = attr_mod.summarize_source(clean, "meta-reels-06-free")
    assert "meta / jan11_prefile" in summary
    assert "fbclid" in summary and "ref=PARTNER7" in summary
    assert "IwAR_secret_click_id_999" not in summary
    assert "Cj0KCQiA_secret_gclid" not in summary


def test_personalized_day0_welcome_copy_and_fallback():
    named = ss.render(
        "free_0",
        settings=_settings(),
        now=NOW,
        recipient_email="jordan@example.com",
        first_name="Jordan Lee",
    )
    assert named.subject == "Welcome to StateGov"
    assert named.text.startswith("Hey Jordan,\n\nThanks for signing up for StateGov.")
    assert "Quick question - how did you hear about us?" in named.text
    assert "<p>Hey Jordan,</p>" in named.html
    assert "\u2014" not in named.text and "\u2013" not in named.text
    assert "\u2014" not in named.html and "\u2013" not in named.html

    anon = ss.render(
        "free_0",
        settings=_settings(),
        now=NOW,
        recipient_email="anon@example.com",
        first_name="  ",
    )
    assert anon.text.startswith("Hey there,\n\n")
    assert "<p>Hey there,</p>" in anon.html


async def test_first_touch_immutability_and_purge(db):
    uid = _uid()
    ins1, sum1 = await attr_mod.record_first_touch(
        db,
        uid,
        attribution={"utm_source": "meta", "fbclid": "IwAR_raw_1"},
        sg_acquisition="meta-reels-06-free",
        captured_via="clerk_webhook",
    )
    await db.commit()
    assert ins1 is True
    assert "meta" in sum1

    ins2, _ = await attr_mod.record_first_touch(
        db,
        uid,
        attribution={"utm_source": "google", "utm_campaign": "later"},
        sg_acquisition="google",
        captured_via="app_bootstrap",
    )
    await db.commit()
    assert ins2 is False

    row = (
        await db.execute(
            text(
                "SELECT sg_acquisition, attribution, captured_via FROM user_attributions WHERE clerk_user_id = :u"
            ),
            {"u": uid},
        )
    ).mappings().one()
    assert row["sg_acquisition"] == "meta-reels-06-free"
    assert row["attribution"] == {"utm_source": "meta", "fbclid": "IwAR_raw_1"}
    assert row["captured_via"] == "clerk_webhook"

    await db.execute(
        text(
            "INSERT INTO signup_join_notices (clerk_user_id, account_kind, source_summary) "
            "VALUES (:u, :k, :s)"
        ),
        {"u": uid, "k": "free", "s": "meta"},
    )
    await db.commit()
    await account_purge.purge_clerk_user(db, uid)
    await db.commit()
    assert (
        await db.scalar(
            text("SELECT count(*) FROM user_attributions WHERE clerk_user_id = :u"), {"u": uid}
        )
        == 0
    )
    assert (
        await db.scalar(
            text("SELECT count(*) FROM signup_join_notices WHERE clerk_user_id = :u"), {"u": uid}
        )
        == 0
    )


async def test_webhook_captures_attribution_sends_personal_welcome_and_join_alert(
    api_client, monkeypatch
):
    uid = _uid()
    email = _email("alex")
    mailer = FakeMailer()
    clerk_patches: list[tuple[str, dict]] = []

    async def fake_live_tier(_uid):
        return "free"

    async def fake_orgs(_uid, *, fresh=False):
        return ()

    async def fake_patch(user_id, meta):
        clerk_patches.append((user_id, meta))
        return {"id": user_id, "public_metadata": meta}

    cfg = _settings()
    monkeypatch.setattr(clerk_webhooks, "get_settings", lambda: cfg)
    monkeypatch.setattr(ss, "live_tier", fake_live_tier)
    monkeypatch.setattr(ss.entitlements, "user_org_ids", fake_orgs)
    monkeypatch.setattr(ss, "ResendMailer", lambda _s: mailer)
    monkeypatch.setattr(attr_mod, "clerk_update_user_public_metadata", fake_patch)

    payload = {
        "type": "user.created",
        "data": {
            "id": uid,
            "first_name": "Alex",
            "last_name": "Morgan",
            "primary_email_address_id": "em_1",
            "email_addresses": [
                {"id": "em_1", "email_address": email, "verification": {"status": "verified"}}
            ],
            "organization_memberships": [],
            "unsafe_metadata": {
                "sg_acquisition": "meta-reels-06-free",
                "attribution": {
                    "utm_source": "meta",
                    "utm_campaign": "prefile_2027",
                    "fbclid": "IwAR_raw_never_in_email_9876",
                    "ref": "PARTNER2",
                },
            },
            "public_metadata": {},
        },
    }
    raw, headers = _sign_webhook(payload)
    r = await api_client.post("/api/clerk/webhooks", content=raw, headers=headers)
    assert r.status_code == 200
    assert r.json() == {"ok": True, "onboarding": "enrolled"}

    r2 = await api_client.post("/api/clerk/webhooks", content=raw, headers=headers)
    assert r2.status_code == 200

    assert len(mailer.sent) == 2
    welcome_msg = next(m for m in mailer.sent if m["to"] == email.lower())
    alert_msg = next(m for m in mailer.sent if m["to"] == "admin@example.org")

    assert welcome_msg["subject"] == "Welcome to StateGov"
    assert welcome_msg["text_body"].startswith("Hey Alex,\n\nThanks for signing up for StateGov.")
    assert "Quick question - how did you hear about us?" in welcome_msg["text_body"]

    assert "Alex Morgan" in alert_msg["subject"]
    assert "meta / prefile_2027" in alert_msg["subject"]
    assert "fbclid: present (redacted)" in alert_msg["text_body"]
    assert "IwAR_raw_never_in_email_9876" not in alert_msg["text_body"]
    assert "IwAR_raw_never_in_email_9876" not in alert_msg["html"]
    assert "IwAR_raw_never_in_email_9876" not in alert_msg["subject"]

    assert len(clerk_patches) == 1
    assert clerk_patches[0][0] == uid
    assert clerk_patches[0][1]["sg_acquisition"] == "meta-reels-06-free"
    assert clerk_patches[0][1]["attribution"]["utm_source"] == "meta"


async def test_tal_plus_test_account_skips_welcome_and_join_alert(api_client, monkeypatch):
    uid = _uid()
    email = f"tal+qa{uuid.uuid4().hex[:6]}@rvtownsquare.com"
    mailer = FakeMailer()
    cfg = _settings()
    monkeypatch.setattr(clerk_webhooks, "get_settings", lambda: cfg)
    monkeypatch.setattr(ss, "ResendMailer", lambda _s: mailer)

    payload = {
        "type": "user.created",
        "data": {
            "id": uid,
            "first_name": "Tal",
            "primary_email_address_id": "em_1",
            "email_addresses": [
                {"id": "em_1", "email_address": email, "verification": {"status": "verified"}}
            ],
            "organization_memberships": [],
            "unsafe_metadata": {},
            "public_metadata": {},
        },
    }
    raw, headers = _sign_webhook(payload)
    r = await api_client.post("/api/clerk/webhooks", content=raw, headers=headers)
    assert r.status_code == 200
    assert r.json() == {"ok": True, "onboarding": "skipped"}
    assert mailer.sent == []


async def test_org_member_skips_day0_welcome_but_sends_join_alert(api_client, monkeypatch):
    uid = _uid()
    email = _email("teamlead")
    mailer = FakeMailer()
    cfg = _settings()
    monkeypatch.setattr(clerk_webhooks, "get_settings", lambda: cfg)
    monkeypatch.setattr(ss, "ResendMailer", lambda _s: mailer)

    payload = {
        "type": "user.created",
        "data": {
            "id": uid,
            "first_name": "Dana",
            "last_name": "Smith",
            "primary_email_address_id": "em_1",
            "email_addresses": [
                {"id": "em_1", "email_address": email, "verification": {"status": "verified"}}
            ],
            "organization_memberships": [{"organization": {"id": "org_demo1", "name": "Demo Org"}}],
            "unsafe_metadata": {},
            "public_metadata": {},
        },
    }
    raw, headers = _sign_webhook(payload)
    r = await api_client.post("/api/clerk/webhooks", content=raw, headers=headers)
    assert r.status_code == 200
    assert r.json() == {"ok": True, "onboarding": "organization_member"}

    assert len(mailer.sent) == 1
    assert mailer.sent[0]["to"] == "admin@example.org"
    assert "Org (Demo Org)" in mailer.sent[0]["subject"]
    assert "Day 0 welcome: organization_member" in mailer.sent[0]["text_body"]


async def test_me_attribution_endpoint_is_first_touch_immutable(api_client, monkeypatch):
    uid = _uid()
    clerk_patches: list[tuple[str, dict]] = []

    async def fake_user(_uid):
        return {"id": _uid, "public_metadata": {}}

    async def fake_patch(user_id, meta):
        clerk_patches.append((user_id, meta))
        return {"id": user_id, "public_metadata": meta}

    ws = org_workspace.Workspace(
        tenant_key=f"user:{uid}",
        org_id=None,
        user_id=uid,
        role="admin",
        membership_verified=False,
    )
    app.dependency_overrides[org_workspace._member_workspace] = lambda: ws
    monkeypatch.setattr(attr_mod, "clerk_user", fake_user)
    monkeypatch.setattr(attr_mod, "clerk_update_user_public_metadata", fake_patch)
    try:
        r1 = await api_client.post(
            "/api/me/attribution",
            json={
                "sg_acquisition": "meta-reels-06-free",
                "attribution": {"utm_source": "meta", "fbclid": "IwAR_oauth_1", "bad": "drop"},
            },
        )
        assert r1.status_code == 200
        assert r1.json()["recorded"] is True
        assert "meta" in r1.json()["source_summary"]

        # Subsequent login never overwrites first touch.
        r2 = await api_client.post(
            "/api/me/attribution",
            json={"attribution": {"utm_source": "google", "utm_campaign": "later"}},
        )
        assert r2.status_code == 200
        assert r2.json()["recorded"] is False
    finally:
        app.dependency_overrides.pop(org_workspace._member_workspace, None)

    assert len(clerk_patches) == 1
    assert clerk_patches[0][1]["attribution"] == {"utm_source": "meta", "fbclid": "IwAR_oauth_1"}
