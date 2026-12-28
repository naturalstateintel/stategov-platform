"""Unified alert control, Wave C: SMS and push (docs/specs/unified-alert-control.md, Wave 3).

Covers phone verification (US E.164 only, hashed one-time code, attempt
limit, expiry), the inbound Twilio STOP/START webhook and its signature,
consent beating an org lock (no text after STOP), the SMS adapter's
320-character limit, 60-second burst coalescing and daily cap, push device
registration and fan-out with token invalidation, the org digest schedule
driving the org-mail digest, and the account purge and personal export.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform import account_purge, org_export, org_roles
from legtrack_platform.alert_policy import digest_slot_at
from legtrack_platform.alert_transports import (
    PushResult,
    SmsResult,
    expo_result,
    mask_token,
    normalize_us_phone,
    twilio_signature,
)
from legtrack_platform.api import alert_channels, follows
from legtrack_platform.api.alert_channels import central_day
from legtrack_platform.auth import get_clerk_claims, get_optional_claims
from legtrack_platform.config import get_settings
from legtrack_platform.main import app
from legtrack_platform.org_mail import evening
from legtrack_platform.workers import notification_router as nr
from tests.conftest import TEST_DB_DSN, TEST_DB_URL

URL_ME = "/api/me/alert-policy"
URL_ORG = "/api/org/alert-policy"
URL_MEMBERS = "/api/org/members/alert-policies"
URL_WEBHOOK = "/api/webhooks/twilio/sms"
CT = ZoneInfo("America/Chicago")

# The router tests here route events of every type, which the router does only
# inside a router window (workers/alert_router_cutover.py). Nothing in this
# module runs the legacy notifier.
pytestmark = pytest.mark.usefixtures("router_window")

_MADE: dict[str, list] = {"runs": [], "users": [], "events": [], "bills": []}


def _run() -> str:
    token = uuid.uuid4().hex[:10]
    _MADE["runs"].append(token)
    return token


async def _q(sql: str, *args):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(sql, *args)
    finally:
        await conn.close()


def _phone() -> str:
    """A fresh, valid US number (555-01xx is reserved for fiction; any NANP shape works here)."""
    n = uuid.uuid4().int % 10_000_000
    return f"+1501{2_000_000 + n % 8_000_000:07d}"


async def _user(clerk: str | None = None, *, phone: str | None = None) -> tuple[uuid.UUID, str]:
    uid = uuid.uuid4()
    clerk = clerk or f"user_w{uid.hex[:12]}"
    await _q(
        "INSERT INTO users (id, clerk_user_id, email, email_enabled, email_event_cadences) "
        "VALUES ($1, $2, $3, TRUE, '{}'::jsonb)",
        uid,
        clerk,
        f"{clerk}@example.com",
    )
    _MADE["users"].append(uid)
    if phone:
        # Every bill alert may be texted here; the Hot Bills gate has its own
        # tests (test_hot_bills_track.py).
        await _q(
            "INSERT INTO user_sms_channels (user_id, phone_e164, verified_at, opted_in_at, "
            "hot_bills_only) VALUES ($1, $2, now(), now(), FALSE)",
            uid,
            phone,
        )
    return uid, clerk


@pytest_asyncio.fixture
async def rdb():
    engine = create_async_engine(TEST_DB_URL, future=True)
    session = async_sessionmaker(engine, expire_on_commit=False)()
    try:
        yield session
    finally:
        await session.close()
        await engine.dispose()


@pytest_asyncio.fixture(autouse=True)
async def _clean_slate():
    """Every earlier event routed and nothing due; what the test made removed after."""
    await _q(
        "UPDATE notification_deliveries SET status = 'suppressed' "
        "WHERE status IN ('pending', 'failed', 'sending')"
    )
    await _q(
        "INSERT INTO notification_deliveries "
        "(alert_event_id, channel, cadence, status, scheduled_for, idempotency_key, last_error) "
        "SELECT e.id, 'in_app', 'immediate', 'suppressed', now(), e.id || ':routed', 'test' "
        "FROM alert_events e "
        "WHERE NOT EXISTS (SELECT 1 FROM notification_deliveries d WHERE d.alert_event_id = e.id)"
    )
    yield
    made = {k: list(v) for k, v in _MADE.items()}
    for v in _MADE.values():
        v.clear()
    tenants = [f"org:org_{t}" for t in made["runs"]]
    users = made["users"]
    await _q("DELETE FROM alert_events WHERE id = ANY($1::uuid[])", made["events"])
    await _q("DELETE FROM tenant_watch_settings WHERE tenant_key = ANY($1::text[])", tenants)
    await _q("DELETE FROM org_digest_prefs WHERE tenant_key = ANY($1::text[])", tenants)
    await _q(
        "DELETE FROM org_alert_policies WHERE tenant_key = ANY($1::text[]) "
        "OR updated_by = ANY($2::uuid[])",
        tenants,
        users,
    )
    await _q(
        "DELETE FROM user_alert_policies WHERE tenant_key = ANY($1::text[]) "
        "OR updated_by = ANY($2::uuid[]) OR user_id = ANY($2::uuid[])",
        tenants,
        users,
    )
    await _q("DELETE FROM users WHERE id = ANY($1::uuid[])", users)
    await _q("DELETE FROM bills WHERE id = ANY($1::uuid[])", made["bills"])


@pytest.fixture
def org_ctx(endpoint_client, monkeypatch):
    """Sign requests in as a Clerk user, optionally in an org; roles come from `members`."""
    who: dict = {}
    roles: dict[str, str] = {}

    async def _claims() -> dict:
        return dict(who)

    async def _role(_org, user):
        return roles.get(user)

    async def _members(_org):
        return (
            [
                {"user_id": u, "name": u, "email": f"{u}@example.com", "role": r}
                for u, r in sorted(roles.items())
            ],
            True,
        )

    async def _none(*_a):
        return None

    monkeypatch.setattr(follows, "clerk_org_member_ids", _none)
    monkeypatch.setattr(org_roles, "clerk_member_role", _role)
    monkeypatch.setattr(org_roles, "clerk_org_members", _members)
    monkeypatch.setattr(org_roles, "clerk_org_name", _none)
    app.dependency_overrides[get_clerk_claims] = _claims

    class Ctx:
        client = endpoint_client
        members = roles

        @staticmethod
        def sign_in(sub: str, org: str | None = None, role: str = "org:member"):
            who.clear()
            who["sub"] = sub
            if org:
                who["org_id"] = org
                who["org_role"] = role
            return endpoint_client

    yield Ctx
    app.dependency_overrides.pop(get_clerk_claims, None)
    app.dependency_overrides.pop(get_optional_claims, None)


@pytest.fixture
def texts(monkeypatch):
    """Capture every text the routes send instead of calling Twilio."""
    sent: list[tuple[str, str]] = []

    async def _fake(to: str, body: str) -> SmsResult:
        sent.append((to, body))
        return SmsResult(ok=True, provider_id=f"SM{len(sent)}")

    monkeypatch.setattr(alert_channels, "sms_sender", _fake)
    monkeypatch.setattr(alert_channels, "sms_live", lambda: True)
    return sent


def _no_store(r) -> None:
    assert r.headers["cache-control"] == "private, no-store"


def _code(body: str) -> str:
    return re.search(r"\b(\d{6})\b", body).group(1)


async def _bill() -> uuid.UUID:
    sid = await _q("SELECT id FROM sessions WHERE code='2025R' AND jurisdiction='AR'")
    if not sid:
        session_id = uuid.uuid4()
        await _q(
            "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
            "VALUES ($1, '2025R', 2025, 'regular', '2025R', 'AR')",
            session_id,
        )
    else:
        session_id = sid[0]["id"]
    bid = uuid.uuid4()
    n = 3_000_000 + uuid.uuid4().int % 900_000_000
    await _q(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
        "VALUES ($1, $2, $3, 'H', 'HB', $4, 'Broadband access')",
        bid,
        session_id,
        f"HB{n}",
        n,
    )
    _MADE["bills"].append(bid)
    return bid


async def _event(tenant_key: str) -> uuid.UUID:
    rows = await _q(
        "INSERT INTO alert_events (tenant_key, bill_id, event_type, payload) "
        "VALUES ($1, $2, 'status_changed', '{}'::jsonb) RETURNING id",
        tenant_key,
        await _bill(),
    )
    _MADE["events"].append(rows[0]["id"])
    return rows[0]["id"]


async def _org_with(clerk: str, rules: dict) -> str:
    """An org whose lists alert `clerk`, with `rules` as its alert policy."""
    org = f"org:org_{_run()}"
    await _q(
        "INSERT INTO tenant_watch_settings (tenant_key, notify_clerk_user_ids) "
        "VALUES ($1, $2::jsonb)",
        org,
        json.dumps([clerk]),
    )
    await _q(
        "INSERT INTO org_alert_policies (tenant_key, rules) VALUES ($1, $2::jsonb)",
        org,
        json.dumps(rules),
    )
    return org


async def _rows(event_ids: list, channel: str) -> list:
    return await _q(
        "SELECT * FROM notification_deliveries WHERE alert_event_id = ANY($1::uuid[]) "
        "AND channel = $2 ORDER BY created_at",
        event_ids,
        channel,
    )


class FakeSms:
    def __init__(self, result: SmsResult | None = None) -> None:
        self.sent: list[tuple[str, str]] = []
        self.result = result or SmsResult(ok=True, provider_id="SMfake")

    async def __call__(self, to: str, body: str) -> SmsResult:
        self.sent.append((to, body))
        return self.result


class FakePush:
    def __init__(self, invalid: set[str] | None = None) -> None:
        self.calls: list[list] = []
        self.invalid = invalid or set()

    async def __call__(self, messages: list) -> list[PushResult]:
        self.calls.append(messages)
        return [
            PushResult(ok=False, error="expo:DeviceNotRegistered", invalid_token=True)
            if m.token in self.invalid
            else PushResult(ok=True, provider_id=f"tk-{m.token[-4:]}")
            for m in messages
        ]


SMS_LOCK = {"bill_moves": {"sms": {"cadence": "immediate", "locked": True}}}
PUSH_LOCK = {"bill_moves": {"push": {"cadence": "immediate", "locked": True}}}


# ── Phone numbers ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("+15015550123", "+15015550123"),
        ("(501) 555-0123", "+15015550123"),
        ("1 501 555 0123", "+15015550123"),
        ("501.555.0123", "+15015550123"),
        ("+447911123456", None),  # not US
        ("+11235550123", None),  # area code cannot start with 1
        ("+15011230123", None),  # exchange cannot start with 1
        ("5550123", None),
        ("+1501555012x", None),
        ("", None),
        ("+1" + "5" * 40, None),
    ],
)
def test_normalize_us_phone(raw, want):
    assert normalize_us_phone(raw) == want


# ── Verification ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sms_verification_flow(org_ctx, texts, monkeypatch):
    uid, clerk = await _user()
    client = org_ctx.sign_in(clerk)

    for bad in ("+447911123456", "555-0123"):
        r = client.post("/api/me/sms/start", json={"phone": bad})
        assert r.status_code == 422
        assert r.json()["detail"]["code"] == "invalid_phone"
        _no_store(r)
    assert texts == []

    phone = _phone()
    r = client.post("/api/me/sms/start", json={"phone": phone})
    assert r.status_code == 200, r.text
    _no_store(r)
    body = r.json()
    assert body["pending_verification"] is True
    assert body["verified"] is False
    assert body["phone_masked"] == f"***-***-{phone[-4:]}"
    (to, message), = texts
    code = _code(message)
    assert to == phone
    # The raw code is never in a response, and only its hash is stored.
    assert code not in r.text
    (stored,) = await _q(
        "SELECT verification_code_hash, verification_expires_at FROM user_sms_channels "
        "WHERE user_id = $1",
        uid,
    )
    assert stored["verification_code_hash"] != code and len(stored["verification_code_hash"]) == 64
    assert stored["verification_expires_at"] > datetime.now(UTC) + timedelta(minutes=9)

    # A second code inside the cooldown is refused.
    r = client.post("/api/me/sms/start", json={"phone": phone})
    assert r.status_code == 429 and r.json()["detail"]["code"] == "verification_cooldown"

    wrong = f"{(int(code) + 1) % 10**6:06d}"
    r = client.post("/api/me/sms/verify", json={"code": wrong})
    assert r.status_code == 422
    assert r.json()["detail"] == {
        "code": "invalid_code",
        "message": "That code is not right.",
        "attempts_remaining": 4,
    }
    for _ in range(3):
        client.post("/api/me/sms/verify", json={"code": wrong})
    r = client.post("/api/me/sms/verify", json={"code": wrong})
    assert r.status_code == 429 and r.json()["detail"]["code"] == "too_many_attempts"
    # Locked out: even the right code is refused now.
    r = client.post("/api/me/sms/verify", json={"code": code})
    assert r.status_code == 429

    # An expired code is refused.
    monkeypatch.setattr(alert_channels, "OTP_RESEND_COOLDOWN", timedelta(0))
    client.post("/api/me/sms/start", json={"phone": phone})
    await _q(
        "UPDATE user_sms_channels SET verification_expires_at = now() - interval '1 second' "
        "WHERE user_id = $1",
        uid,
    )
    r = client.post("/api/me/sms/verify", json={"code": _code(texts[-1][1])})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "code_expired"

    # A fresh code verifies.
    client.post("/api/me/sms/start", json={"phone": phone})
    r = client.post("/api/me/sms/verify", json={"code": _code(texts[-1][1])})
    assert r.status_code == 200, r.text
    _no_store(r)
    assert r.json()["verified"] is True
    assert r.json()["deliverable"] is True
    (row,) = await _q("SELECT * FROM user_sms_channels WHERE user_id = $1", uid)
    assert row["verified_at"] and row["opted_in_at"] and row["opted_out_at"] is None
    assert row["verification_code_hash"] is None

    r = client.patch(URL_ME, json={"rules": {"bill_moves": {"sms": "immediate"}}})
    assert r.status_code == 200, r.text
    policy = client.get(URL_ME).json()
    assert policy["rules"]["bill_moves"]["sms"]["deliverable"] is True
    assert policy["rules"]["bill_moves"]["sms"]["blocked_reason"] is None
    assert policy["channels"]["sms"]["ready"] is True
    assert policy["channels"]["sms"]["phone_masked"] == f"***-***-{phone[-4:]}"
    assert phone not in client.get(URL_ME).text

    # Opting out, then removing the number.
    r = client.post("/api/me/sms/opt-out")
    assert r.status_code == 200 and r.json()["opted_out"] is True
    cell = client.get(URL_ME).json()["rules"]["bill_moves"]["sms"]
    assert cell["deliverable"] is False and cell["blocked_reason"] == "sms_opted_out"
    r = client.delete("/api/me/sms")
    assert r.status_code == 200 and r.json()["phone_masked"] is None
    cell = client.get(URL_ME).json()["rules"]["bill_moves"]["sms"]
    assert cell["blocked_reason"] == "no_verified_phone"


@pytest.mark.asyncio
async def test_carrier_opt_out_on_the_code_text_is_recorded(org_ctx, monkeypatch):
    uid, clerk = await _user()

    async def _refused(_to, _body):
        return SmsResult(ok=False, error="twilio_21610", opted_out=True)

    monkeypatch.setattr(alert_channels, "sms_sender", _refused)
    monkeypatch.setattr(alert_channels, "sms_live", lambda: True)
    r = org_ctx.sign_in(clerk).post("/api/me/sms/start", json={"phone": _phone()})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "sms_opted_out_at_carrier"
    (row,) = await _q("SELECT opted_out_at FROM user_sms_channels WHERE user_id = $1", uid)
    assert row["opted_out_at"] is not None


# ── STOP beats the org lock ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_stop_beats_org_lock_and_start_reenables(org_ctx, rdb, monkeypatch):
    phone = _phone()
    uid, clerk = await _user(phone=phone)
    _admin_id, admin = await _user()
    org = await _org_with(clerk, SMS_LOCK)
    org_id = org[4:]
    org_ctx.members.update({admin: "admin", clerk: "editor"})

    settings = get_settings()
    webhook_url = "https://api.example.test/api/webhooks/twilio/sms"
    monkeypatch.setattr(settings, "twilio_auth_token", "test-token-stop-start")
    monkeypatch.setattr(settings, "twilio_webhook_url", webhook_url)

    def _signed(form: dict[str, str]):
        sig = twilio_signature("test-token-stop-start", webhook_url, form.items())
        return member.post(URL_WEBHOOK, data=form, headers={"X-Twilio-Signature": sig})

    member = org_ctx.sign_in(clerk, org_id)
    cell = member.get(URL_ME).json()["rules"]["bill_moves"]["sms"]
    assert cell["locked"] is True and cell["deliverable"] is True

    r = _signed({"From": phone, "Body": " Stop. "})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/xml")
    assert "<Response>" in r.text
    (row,) = await _q("SELECT opted_out_at FROM user_sms_channels WHERE user_id = $1", uid)
    assert row["opted_out_at"] is not None

    cell = member.get(URL_ME).json()["rules"]["bill_moves"]["sms"]
    assert cell == {
        "cadence": "immediate",
        "source": "org_locked",
        "locked": True,
        "deliverable": False,
        "blocked_reason": "sms_opted_out",
    }
    listing = org_ctx.sign_in(admin, org_id, "org:admin").get(URL_MEMBERS).json()
    row = next(m for m in listing["members"] if m["user_id"] == clerk)
    assert row["channels"]["sms"]["blocked_reason"] == "sms_opted_out"
    member = org_ctx.sign_in(clerk, org_id)

    # Routing after STOP writes a suppressed row; the adapter sends nothing.
    event = await _event(org)
    await nr.route_pending_events(rdb, datetime.now(UTC))
    (sms,) = await _rows([event], "sms")
    assert sms["status"] == "suppressed" and sms["last_error"] == "sms_opted_out"
    sender = FakeSms()
    out = await nr.SmsAdapter(sender).drain(rdb, datetime.now(UTC) + timedelta(seconds=61))
    assert sender.sent == [] and out.sent == 0

    # A STOP that lands after routing still wins at send time.
    await _q("UPDATE user_sms_channels SET opted_out_at = NULL WHERE user_id = $1", uid)
    later = await _event(org)
    now = datetime.now(UTC)
    await nr.route_pending_events(rdb, now)
    (pending,) = await _rows([later], "sms")
    assert pending["status"] == "pending"
    assert _signed({"From": phone, "Body": "UNSUBSCRIBE"}).status_code == 200
    out = await nr.SmsAdapter(sender).drain(rdb, now + timedelta(seconds=61))
    assert sender.sent == [] and out.suppressed == 1
    (after,) = await _rows([later], "sms")
    assert after["status"] == "suppressed" and after["last_error"] == "sms_opted_out"

    # START opts back in.
    assert _signed({"From": phone, "Body": "start"}).status_code == 200
    (row,) = await _q("SELECT opted_out_at, opted_in_at FROM user_sms_channels WHERE user_id = $1", uid)
    assert row["opted_out_at"] is None and row["opted_in_at"] is not None
    cell = member.get(URL_ME).json()["rules"]["bill_moves"]["sms"]
    assert cell["deliverable"] is True and cell["blocked_reason"] is None


@pytest.mark.asyncio
async def test_twilio_webhook_checks_the_signature(org_ctx, monkeypatch):
    phone = _phone()
    uid, clerk = await _user(phone=phone)
    settings = get_settings()
    url = "https://api.example.test/api/webhooks/twilio/sms"
    monkeypatch.setattr(settings, "twilio_auth_token", "test-token-not-real")
    monkeypatch.setattr(settings, "twilio_webhook_url", url)
    client = org_ctx.sign_in(clerk)
    form = {"From": phone, "Body": "STOP", "MessageSid": "SM123"}

    r = client.post(URL_WEBHOOK, data=form)
    assert r.status_code == 403
    r = client.post(URL_WEBHOOK, data=form, headers={"X-Twilio-Signature": "bm90LXJpZ2h0"})
    assert r.status_code == 403
    (row,) = await _q("SELECT opted_out_at FROM user_sms_channels WHERE user_id = $1", uid)
    assert row["opted_out_at"] is None

    sig = twilio_signature("test-token-not-real", url, form.items())
    r = client.post(URL_WEBHOOK, data=form, headers={"X-Twilio-Signature": sig})
    assert r.status_code == 200
    (row,) = await _q("SELECT opted_out_at FROM user_sms_channels WHERE user_id = $1", uid)
    assert row["opted_out_at"] is not None


@pytest.mark.asyncio
async def test_twilio_webhook_fails_closed_when_unconfigured(org_ctx, monkeypatch):
    phone = _phone()
    uid, clerk = await _user(phone=phone)
    settings = get_settings()
    monkeypatch.setattr(settings, "twilio_auth_token", "")
    client = org_ctx.sign_in(clerk)

    r = client.post(URL_WEBHOOK, data={"From": phone, "Body": "STOP"})
    assert r.status_code == 503
    (row,) = await _q("SELECT opted_out_at FROM user_sms_channels WHERE user_id = $1", uid)
    assert row["opted_out_at"] is None


# ── SmsAdapter ────────────────────────────────────────────────────────────


def test_render_sms_fits_320_characters():
    link = "https://app.stategov.io/bills/HB1001?session=2025R"
    one = nr.render_sms([("HB1001 passed the House " * 30, link)])
    assert len(one) <= nr.SMS_MAX_CHARS
    assert link in one and one.endswith("Reply STOP to opt out.")
    many = nr.render_sms([(f"HB{n} moved to committee", f"{link}{n}") for n in range(40)])
    assert len(many) <= nr.SMS_MAX_CHARS
    assert many.startswith("StateGov: 40 updates.")
    assert "Reply STOP to opt out." in many
    # A link too long for a text falls back to the app.
    long_link = nr.render_sms([("Short", "https://app.stategov.io/" + "x" * 300)])
    assert "x" * 50 not in long_link and len(long_link) <= nr.SMS_MAX_CHARS


@pytest.mark.asyncio
async def test_sms_burst_coalesces_into_one_text(rdb):
    phone = _phone()
    uid, clerk = await _user(phone=phone)
    org = await _org_with(clerk, SMS_LOCK)
    now = datetime.now(UTC)
    events = [await _event(org) for _ in range(3)]
    await nr.route_pending_events(rdb, now)
    later = await _event(org)
    await nr.route_pending_events(rdb, now + timedelta(seconds=20))
    rows = await _rows([*events, later], "sms")
    assert len(rows) == 4
    assert len({r["batch_key"] for r in rows}) == 1
    assert {r["scheduled_for"] for r in rows} == {now + timedelta(seconds=60)}

    sender = FakeSms()
    early = await nr.SmsAdapter(sender).drain(rdb, now + timedelta(seconds=30))
    assert early.sent == 0 and sender.sent == []
    out = await nr.SmsAdapter(sender).drain(rdb, now + timedelta(seconds=61))
    assert out.messages == 1 and out.sent == 4
    ((to, body),) = sender.sent
    assert to == phone
    assert len(body) <= nr.SMS_MAX_CHARS
    assert body.startswith("StateGov: 4 updates.") and body.endswith("Reply STOP to opt out.")
    rows = await _rows([*events, later], "sms")
    assert {r["status"] for r in rows} == {"sent"}
    assert {r["provider_message_id"] for r in rows} == {"SMfake"}
    # Idempotent: a second drain sends nothing.
    await nr.SmsAdapter(sender).drain(rdb, now + timedelta(seconds=120))
    assert len(sender.sent) == 1
    (count,) = await _q("SELECT daily_sms_count FROM user_sms_channels WHERE user_id = $1", uid)
    assert count["daily_sms_count"] == 1


@pytest.mark.asyncio
async def test_sms_daily_cap(rdb):
    phone = _phone()
    uid, clerk = await _user(phone=phone)
    org = await _org_with(clerk, SMS_LOCK)
    cap = get_settings().sms_daily_cap
    now = datetime.now(UTC)
    await _q(
        "UPDATE user_sms_channels SET daily_sms_count = $2, daily_sms_date = $3 WHERE user_id = $1",
        uid,
        cap - 1,
        central_day(now),
    )
    sender = FakeSms()
    first = await _event(org)
    await nr.route_pending_events(rdb, now)
    out = await nr.SmsAdapter(sender).drain(rdb, now + timedelta(seconds=61))
    assert out.sent == 1 and len(sender.sent) == 1

    second = await _event(org)
    await nr.route_pending_events(rdb, now + timedelta(seconds=90))
    out = await nr.SmsAdapter(sender).drain(rdb, now + timedelta(seconds=151))
    assert len(sender.sent) == 1
    assert out.suppressed == 1 and out.reasons == {"sms_daily_cap": 1}
    (row,) = await _rows([second], "sms")
    assert row["status"] == "suppressed" and row["last_error"] == "sms_daily_cap"
    (done,) = await _rows([first], "sms")
    assert done["status"] == "sent"

    # A new Central day resets the count.
    await _q(
        "UPDATE user_sms_channels SET daily_sms_date = $2 WHERE user_id = $1",
        uid,
        central_day(now) - timedelta(days=1),
    )
    await _event(org)
    await nr.route_pending_events(rdb, now + timedelta(seconds=200))
    out = await nr.SmsAdapter(sender).drain(rdb, now + timedelta(seconds=261))
    assert out.sent == 1 and len(sender.sent) == 2


@pytest.mark.asyncio
async def test_sms_send_failure_retries_and_unverified_number_is_suppressed(rdb):
    phone = _phone()
    uid, clerk = await _user(phone=phone)
    org = await _org_with(clerk, SMS_LOCK)
    now = datetime.now(UTC)
    event = await _event(org)
    await nr.route_pending_events(rdb, now)
    flaky = FakeSms(SmsResult(ok=False, error="twilio_30003"))
    out = await nr.SmsAdapter(flaky).drain(rdb, now + timedelta(seconds=61))
    assert out.failed == 1
    (row,) = await _rows([event], "sms")
    assert row["status"] == "failed" and row["attempt_count"] == 1
    flaky.result = SmsResult(ok=True, provider_id="SMok")
    out = await nr.SmsAdapter(flaky).drain(rdb, now + timedelta(seconds=90))
    assert out.sent == 1
    (row,) = await _rows([event], "sms")
    assert row["status"] == "sent" and row["attempt_count"] == 2

    # The number lost its verification after routing: suppressed, not sent.
    other = await _event(org)
    await nr.route_pending_events(rdb, now + timedelta(seconds=100))
    await _q("UPDATE user_sms_channels SET verified_at = NULL WHERE user_id = $1", uid)
    out = await nr.SmsAdapter(flaky).drain(rdb, now + timedelta(seconds=200))
    assert out.reasons == {"no_verified_phone": 1}
    (row,) = await _rows([other], "sms")
    assert row["status"] == "suppressed"


# ── Push ──────────────────────────────────────────────────────────────────


def test_expo_ticket_mapping():
    assert expo_result({"status": "ok", "id": "abc"}) == PushResult(ok=True, provider_id="abc")
    gone = expo_result({"status": "error", "details": {"error": "DeviceNotRegistered"}})
    assert gone.invalid_token is True and gone.ok is False
    creds = expo_result({"status": "error", "details": {"error": "InvalidCredentials"}})
    assert creds.invalid_token is False
    assert expo_result(None).error == "no_ticket"
    assert mask_token("ExponentPushToken[abcdefghijklmnop]") == "…lmnop]"


@pytest.mark.asyncio
async def test_push_devices_fan_out_and_invalidation(org_ctx, rdb):
    _uid, clerk = await _user()
    _other_id, other = await _user()
    org = await _org_with(clerk, PUSH_LOCK)
    org_id = org[4:]
    org_ctx.members.update({clerk: "editor"})
    member = org_ctx.sign_in(clerk, org_id)

    cell = member.get(URL_ME).json()["rules"]["bill_moves"]["push"]
    assert cell["deliverable"] is False and cell["blocked_reason"] == "no_push_device"

    phone_token = f"ExponentPushToken[{uuid.uuid4().hex}]"
    tablet_token = f"ExponentPushToken[{uuid.uuid4().hex}]"
    r = member.post(
        "/api/me/push-devices", json={"platform": "ios", "token": phone_token, "label": "Phone"}
    )
    assert r.status_code == 201, r.text
    _no_store(r)
    assert phone_token not in r.text
    phone_id = r.json()["id"]
    # Idempotent upsert.
    r = member.post("/api/me/push-devices", json={"platform": "ios", "token": phone_token})
    assert r.status_code == 200 and r.json()["id"] == phone_id and r.json()["label"] == "Phone"
    r = member.post("/api/me/push-devices", json={"platform": "android", "token": tablet_token})
    assert r.status_code == 201
    r = member.post("/api/me/push-devices", json={"platform": "ios", "token": "bad token here"})
    assert r.status_code == 422

    listing = member.get("/api/me/push-devices")
    _no_store(listing)
    assert listing.json()["count"] == 2
    assert phone_token not in listing.text and tablet_token not in listing.text

    policy = member.get(URL_ME).json()
    assert policy["rules"]["bill_moves"]["push"]["deliverable"] is True
    assert policy["channels"]["push"] == {"ready": True, "blocked_reason": None, "device_count": 2}

    # Another account cannot delete this one's device.
    r = org_ctx.sign_in(other).delete(f"/api/me/push-devices/{phone_id}")
    assert r.status_code == 404
    member = org_ctx.sign_in(clerk, org_id)

    # Fan-out to both devices; the tablet's token is gone and is deactivated.
    now = datetime.now(UTC)
    first = await _event(org)
    await nr.route_pending_events(rdb, now)
    transport = FakePush(invalid={tablet_token})
    out = await nr.PushAdapter(transport).drain(rdb, now + timedelta(seconds=61))
    assert out.sent == 1 and out.devices_invalidated == 1
    ((m1, m2),) = transport.calls
    assert {m1.token, m2.token} == {phone_token, tablet_token}
    assert m1.title == "StateGov" and "/bills/" in (m1.url or "")
    (row,) = await _rows([first], "push")
    assert row["status"] == "sent"
    (tablet,) = await _q(
        "SELECT active, invalidated_at FROM notification_devices WHERE token = $1", tablet_token
    )
    assert tablet["active"] is False and tablet["invalidated_at"] is not None
    assert member.get("/api/me/push-devices").json()["count"] == 1

    # The phone goes too: the next batch is suppressed and readiness drops back.
    transport.invalid.add(phone_token)
    second = await _event(org)
    await nr.route_pending_events(rdb, now + timedelta(seconds=90))
    out = await nr.PushAdapter(transport).drain(rdb, now + timedelta(seconds=151))
    assert out.sent == 0 and out.reasons == {"no_push_device": 1}
    (row,) = await _rows([second], "push")
    assert row["status"] == "suppressed" and row["last_error"] == "no_push_device"
    cell = member.get(URL_ME).json()["rules"]["bill_moves"]["push"]
    assert cell["deliverable"] is False and cell["blocked_reason"] == "no_push_device"

    # Registering the token again brings the device back.
    r = member.post("/api/me/push-devices", json={"platform": "ios", "token": phone_token})
    assert r.status_code == 200 and r.json()["active"] is True
    assert member.get(URL_ME).json()["channels"]["push"]["ready"] is True
    r = member.delete(f"/api/me/push-devices/{phone_id}")
    assert r.status_code == 204
    assert member.get("/api/me/push-devices").json()["count"] == 0


@pytest.mark.asyncio
async def test_push_token_moves_to_the_last_account(org_ctx):
    a_id, a = await _user()
    b_id, b = await _user()
    token = f"ExponentPushToken[{uuid.uuid4().hex}]"
    org_ctx.sign_in(a).post("/api/me/push-devices", json={"platform": "ios", "token": token})
    org_ctx.sign_in(b).post("/api/me/push-devices", json={"platform": "ios", "token": token})
    rows = await _q(
        "SELECT user_id, active FROM notification_devices WHERE token = $1 ORDER BY created_at",
        token,
    )
    assert [(r["user_id"], r["active"]) for r in rows] == [(a_id, False), (b_id, True)]


# ── Digest schedule ───────────────────────────────────────────────────────


def _schedule(frequency: str, times: list[str], weekday: int = 1) -> dict:
    return {
        "frequency": frequency,
        "times": times,
        "weekday": weekday,
        "timezone": "America/Chicago",
        "quiet_hours": {"enabled": False, "start": "21:00", "end": "07:00"},
    }


def test_digest_slot_at():
    noon = datetime(2027, 1, 20, 12, 30, tzinfo=CT)  # a Wednesday
    assert digest_slot_at(_schedule("daily", ["07:30"]), noon) == datetime(
        2027, 1, 20, 7, 30, tzinfo=CT
    )
    assert digest_slot_at(_schedule("daily", ["18:00"]), noon) is None
    assert digest_slot_at(_schedule("twice_daily", ["07:00", "12:00"]), noon) == datetime(
        2027, 1, 20, 12, 0, tzinfo=CT
    )
    assert digest_slot_at(_schedule("weekly", ["07:00"], weekday=3), noon) is not None
    assert digest_slot_at(_schedule("weekly", ["07:00"], weekday=1), noon) is None
    assert digest_slot_at(_schedule("hourly", []), noon) == datetime(
        2027, 1, 20, 12, 0, tzinfo=CT
    )


@pytest.mark.asyncio
async def test_org_digest_schedule_drives_the_org_mail_digest(rdb, monkeypatch):
    scheduled = f"org:org_{_run()}"
    plain = f"org:org_{_run()}"
    reader = f"user_d{uuid.uuid4().hex[:10]}"
    for tk in (scheduled, plain):
        await _q(
            "INSERT INTO org_digest_prefs (tenant_key, clerk_user_id, enabled, hour) "
            "VALUES ($1, $2, TRUE, 18)",
            tk,
            reader,
        )
    await _q(
        "INSERT INTO org_alert_policies (tenant_key, rules, digest_schedule) "
        "VALUES ($1, '{}'::jsonb, $2::jsonb)",
        scheduled,
        json.dumps(_schedule("twice_daily", ["07:00", "12:00"])),
    )
    keys: list[str] = []

    async def _seen(_db, dk):
        keys.append(dk)
        return False

    monkeypatch.setattr(evening, "_due", _seen)

    # 12:30 Central: the org schedule's noon slot is due; the plain org's
    # reader waits for their 18:00 hour.
    await evening.evening_digest(rdb, datetime(2027, 1, 20, 12, 30, tzinfo=CT), None)
    assert [k for k in keys if reader in k] == [f"evening:{scheduled}:{reader}:2027-01-20T12:00"]

    # 06:00: nothing is due for either.
    keys.clear()
    await evening.evening_digest(rdb, datetime(2027, 1, 20, 6, 0, tzinfo=CT), None)
    assert not [k for k in keys if reader in k]

    # 18:30: the plain org falls back to the reader's hour; the scheduled org
    # is on its 12:00 slot still (already sent once, so the key repeats).
    keys.clear()
    await evening.evening_digest(rdb, datetime(2027, 1, 20, 18, 30, tzinfo=CT), None)
    assert sorted(k for k in keys if reader in k) == sorted(
        [
            f"evening:{plain}:{reader}:2027-01-20",
            f"evening:{scheduled}:{reader}:2027-01-20T12:00",
        ]
    )


# ── Purge and export ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_purge_and_personal_export_cover_alert_channels(rdb):
    phone = _phone()
    uid, clerk = await _user(phone=phone)
    token = f"ExponentPushToken[{uuid.uuid4().hex}]"
    await _q(
        "INSERT INTO notification_devices (user_id, platform, token) VALUES ($1, 'ios', $2)",
        uid,
        token,
    )
    data = await org_export.export_workspace(rdb, f"user:{clerk}")
    assert data["sms_channel"][0]["phone_masked"] == f"***-***-{phone[-4:]}"
    assert len(data["push_devices"]) == 1
    dumped = json.dumps(data)
    assert phone not in dumped and token not in dumped
    assert set(org_export.PERSONAL_EXPORTED) == set(account_purge.PERSON_TABLES)

    await account_purge.purge_clerk_user(rdb, clerk)
    await rdb.commit()
    assert await _q("SELECT 1 FROM notification_devices WHERE user_id = $1", uid) == []
    assert await _q("SELECT 1 FROM user_sms_channels WHERE user_id = $1", uid) == []
