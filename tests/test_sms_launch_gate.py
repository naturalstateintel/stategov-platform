"""Texts end to end against a fake Twilio, and the switch that guards them.

A small HTTP server stands in for Twilio's Messages API, so these tests run the
real `send_sms` and the real router pass, from adding a phone to STOP and START.
SMS_SEND_TO is the switch: nobody, a list of numbers, or everyone who opted in.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import httpx
import pytest

from legtrack_platform import alert_transports as at
from legtrack_platform.alert_policy import SYSTEM_DEFAULT_SCHEDULE
from legtrack_platform.alert_transports import twilio_signature
from legtrack_platform.api import alert_channels
from legtrack_platform.config import Settings, get_settings
from legtrack_platform.workers import notification_router as nr
from tests import test_alert_channels_wave_c as wave_c
from tests.test_alert_channels_wave_c import (
    CT,
    SMS_LOCK,
    URL_WEBHOOK,
    _code,
    _event,
    _org_with,
    _phone,
    _q,
    _rows,
    _user,
)

pytestmark = pytest.mark.usefixtures("router_window")
_clean_slate = wave_c._clean_slate
org_ctx = wave_c.org_ctx
rdb = wave_c.rdb

SID, TOKEN, SENDER = "ACtest", "test-token-not-real", "+18885550100"
HOOK = "https://api.example.test/api/webhooks/twilio/sms"
DUE = timedelta(seconds=61)


class FakeTwilio:
    """What Twilio accepted, and what it answers next: "ok", "drop", 429, 500 or 21610."""

    def __init__(self) -> None:
        self.accepted: list[dict[str, str]] = []
        self.auth: list[str | None] = []
        self.answer: str | int = "ok"
        self.url = ""


@pytest.fixture
def twilio(monkeypatch):
    fake = FakeTwilio()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            fake.auth.append(self.headers.get("Authorization"))
            if fake.answer in (429, 21610):
                status = 429 if fake.answer == 429 else 400
                payload = {"code": 20429 if fake.answer == 429 else 21610}
            else:
                # "drop" and 500: Twilio took the text, and the answer is lost.
                fake.accepted.append({k: v[0] for k, v in form.items()})
                if fake.answer == "drop":
                    self.connection.close()
                    return
                status = 500 if fake.answer == 500 else 201
                payload = {"sid": f"SM{len(fake.accepted)}"}
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    fake.url = f"http://127.0.0.1:{server.server_port}"
    s = get_settings()
    monkeypatch.setattr(at, "TWILIO_API", fake.url)
    monkeypatch.setattr(s, "twilio_account_sid", SID)
    monkeypatch.setattr(s, "twilio_auth_token", TOKEN)
    monkeypatch.setattr(s, "twilio_from_number", SENDER)
    monkeypatch.setattr(s, "twilio_webhook_url", HOOK)
    monkeypatch.setattr(s, "sms_send_to", "*")
    monkeypatch.setattr(s, "resend_api_key", "")
    yield fake
    server.shutdown()
    server.server_close()


def _inbound(client, phone: str, body: str, **extra: str):
    form = {"From": phone, "Body": body, **extra}
    sig = twilio_signature(TOKEN, HOOK, form.items())
    return client.post(URL_WEBHOOK, data=form, headers={"X-Twilio-Signature": sig})


async def _pass(rdb, now):
    return (await nr._router_pass(rdb, now, only_types=None)).sms


async def _routed(rdb, org: str, now: datetime):
    event = await _event(org)
    await nr.route_pending_events(rdb, now)
    return event


async def _sms_row(event) -> dict:
    (row,) = await _rows([event], "sms")
    return row


@pytest.mark.asyncio
async def test_a_phone_from_first_code_to_stop_and_start(org_ctx, rdb, twilio):
    phone = _phone()
    _uid, clerk = await _user()
    org = await _org_with(clerk, SMS_LOCK)
    org_ctx.members[clerk] = "editor"
    client = org_ctx.sign_in(clerk, org[4:])

    r = client.post("/api/me/sms/start", json={"phone": phone})
    assert r.status_code == 200 and r.json()["sent"] is True
    code_text = twilio.accepted[-1]
    assert (code_text["To"], code_text["From"]) == (phone, SENDER)
    assert twilio.auth[-1].startswith("Basic ")

    r = client.post("/api/me/sms/verify", json={"code": _code(code_text["Body"])})
    assert r.status_code == 200 and r.json()["deliverable"] is True
    assert twilio.accepted[-1]["Body"] == alert_channels.OPT_IN_CONFIRMATION
    r = client.patch("/api/me/sms/preferences", json={"hot_bills_only": False})
    assert r.status_code == 200

    now = datetime.now(UTC)
    event = await _routed(rdb, org, now)
    out = await _pass(rdb, now + DUE)
    assert out.messages == 1 and len(twilio.accepted) == 3
    alert = twilio.accepted[-1]
    assert alert["To"] == phone and alert["Body"].startswith("StateGov: HB")
    assert "https://" in alert["Body"] and alert["Body"].endswith("Reply STOP to opt out.")
    row = await _sms_row(event)
    assert (row["status"], row["provider_message_id"]) == ("sent", "SM3")

    assert _inbound(client, phone, "STOP").status_code == 200
    event = await _routed(rdb, org, now + timedelta(minutes=2))
    await _pass(rdb, now + timedelta(minutes=4))
    assert len(twilio.accepted) == 3
    assert (await _sms_row(event))["last_error"] == "sms_opted_out"

    assert _inbound(client, phone, "START").status_code == 200
    await _routed(rdb, org, now + timedelta(minutes=6))
    await _pass(rdb, now + timedelta(minutes=8))
    assert len(twilio.accepted) == 4


# ── SMS_SEND_TO ───────────────────────────────────────────────────────────


def test_the_switch_is_off_unless_someone_sets_it():
    assert Settings.model_fields["sms_send_to"].default == ""


@pytest.mark.parametrize(
    ("value", "live", "tal", "other"),
    [
        ("", False, False, False),
        ("  ", False, False, False),
        (" , ", False, False, False),
        ("+15015550123", True, True, False),
        ("(501) 555-0123, 5015550199", True, True, False),
        ("*", True, True, True),
        # A typo texts nobody, never everybody.
        ("+15015550123, tal", False, False, False),
        ("+15015550123,*", False, False, False),
        ("all", False, False, False),
    ],
)
def test_sms_send_to_values(twilio, monkeypatch, value, live, tal, other):
    monkeypatch.setattr(get_settings(), "sms_send_to", value)
    assert at.sms_live() is live
    assert at.sms_allowed("+15015550123") is tal
    assert at.sms_allowed("+15015550177") is other


@pytest.mark.parametrize("missing", ["twilio_account_sid", "twilio_auth_token", "twilio_from_number"])
def test_texts_stay_off_until_all_three_twilio_settings_exist(twilio, monkeypatch, missing):
    monkeypatch.setattr(get_settings(), missing, "")
    assert at.sms_live() is False


@pytest.mark.asyncio
async def test_the_pilot_texts_only_the_listed_number(org_ctx, rdb, twilio, monkeypatch):
    listed, unlisted = _phone(), _phone()
    monkeypatch.setattr(get_settings(), "sms_send_to", listed)
    _a, clerk_a = await _user(phone=listed)
    _b, clerk_b = await _user(phone=unlisted)
    now = datetime.now(UTC)
    in_pilot = await _routed(rdb, await _org_with(clerk_a, SMS_LOCK), now)
    waiting = await _routed(rdb, await _org_with(clerk_b, SMS_LOCK), now)
    await _pass(rdb, now + DUE)
    assert [m["To"] for m in twilio.accepted] == [listed]
    assert (await _sms_row(in_pilot))["status"] == "sent"
    row = await _sms_row(waiting)
    assert (row["status"], row["last_error"]) == ("suppressed", "not_allowlisted")

    # Nobody outside the pilot gets a code either, and nothing is stored for them.
    uid_c, clerk_c = await _user()
    r = org_ctx.sign_in(clerk_c).post("/api/me/sms/start", json={"phone": unlisted})
    assert r.status_code == 503 and r.json()["detail"]["code"] == "sms_unavailable"
    assert await _q("SELECT 1 FROM user_sms_channels WHERE user_id = $1", uid_c) == []
    # send_sms itself refuses, whoever calls it.
    assert (await at.send_sms(unlisted, "x")).error == "not_allowlisted"
    assert len(twilio.accepted) == 1


@pytest.mark.asyncio
async def test_off_switch_stops_texts_and_leaves_stop_and_help_working(
    org_ctx, rdb, twilio, monkeypatch
):
    phone = _phone()
    uid, clerk = await _user(phone=phone)
    org = await _org_with(clerk, SMS_LOCK)
    monkeypatch.setattr(get_settings(), "sms_send_to", "")
    now = datetime.now(UTC)
    event = await _routed(rdb, org, now)
    await _pass(rdb, now + DUE)
    assert twilio.accepted == [] and (await _sms_row(event))["status"] == "pending"
    client = org_ctx.sign_in(clerk)
    assert "Email contact@example.org" in _inbound(client, phone, "help").text
    assert _inbound(client, phone, "STOP").status_code == 200
    (row,) = await _q("SELECT opted_out_at FROM user_sms_channels WHERE user_id = $1", uid)
    assert row["opted_out_at"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("quiet", [False, True])
async def test_turning_texts_on_never_sends_the_backlog(rdb, twilio, monkeypatch, quiet):
    """Rows held while texts were off are dropped, even when the switch comes on
    inside quiet hours, which would otherwise give them a new due time."""
    uid, clerk = await _user(phone=_phone())
    org = await _org_with(clerk, SMS_LOCK)
    at_ct = datetime.now(CT).replace(hour=12, minute=0, second=0, microsecond=0)
    if at_ct <= datetime.now(CT):
        at_ct += timedelta(days=1)
    now = at_ct.astimezone(UTC)
    if quiet:
        schedule = {
            **SYSTEM_DEFAULT_SCHEDULE,
            "quiet_hours": {"enabled": True, "start": "21:00", "end": "07:00"},
            "set_by": "user",
        }
        await _q(
            "INSERT INTO user_alert_policies (user_id, tenant_key, rules, digest_schedule) "
            "VALUES ($1, $2, '{}'::jsonb, $3::jsonb)",
            uid,
            org,
            json.dumps(schedule),
        )
    monkeypatch.setattr(get_settings(), "sms_send_to", "")
    old = await _routed(rdb, org, now)
    await _pass(rdb, now + DUE)

    monkeypatch.setattr(get_settings(), "sms_send_to", "*")
    on = now + timedelta(hours=11)  # 23:00 Central
    await _pass(rdb, on)
    row = await _sms_row(old)
    assert (row["status"], row["last_error"]) == ("suppressed", "sms_too_late")
    fresh = await _routed(rdb, org, on)
    await _pass(rdb, on + DUE)
    if quiet:
        assert twilio.accepted == [] and (await _sms_row(fresh))["status"] == "pending"
        await _pass(rdb, now + timedelta(hours=19, seconds=1))  # 07:00 Central
    assert len(twilio.accepted) == 1


# ── One alert, one text ───────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["drop", 500])
async def test_a_lost_answer_never_sends_the_text_twice(rdb, twilio, answer):
    _uid, clerk = await _user(phone=_phone())
    org = await _org_with(clerk, SMS_LOCK)
    now = datetime.now(UTC)
    event = await _routed(rdb, org, now)
    twilio.answer = answer
    out = await _pass(rdb, now + DUE)
    assert out.quarantined == 1 and len(twilio.accepted) == 1
    twilio.answer = "ok"
    for minutes in (2, 5, 90):
        await _pass(rdb, now + timedelta(minutes=minutes))
    assert len(twilio.accepted) == 1
    row = await _sms_row(event)
    assert (row["status"], row["last_error"]) == ("quarantined", "send_uncertain")


@pytest.mark.asyncio
async def test_a_text_twilio_never_took_is_tried_again(rdb, twilio, monkeypatch):
    _uid, clerk = await _user(phone=_phone())
    org = await _org_with(clerk, SMS_LOCK)
    now = datetime.now(UTC)
    event = await _routed(rdb, org, now)
    monkeypatch.setattr(at, "TWILIO_API", "http://127.0.0.1:1")  # nothing listens
    assert (await _pass(rdb, now + DUE)).failed == 1
    monkeypatch.setattr(at, "TWILIO_API", twilio.url)
    twilio.answer = 429
    assert (await _pass(rdb, now + timedelta(minutes=2))).failed == 1
    twilio.answer = "ok"
    assert (await _pass(rdb, now + timedelta(minutes=3))).sent == 1
    assert len(twilio.accepted) == 1 and (await _sms_row(event))["attempt_count"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "uncertain"),
    [(httpx.ConnectTimeout, False), (httpx.ReadTimeout, True), (httpx.WriteTimeout, True)],
)
async def test_which_timeouts_may_be_retried(twilio, monkeypatch, error, uncertain):
    async def _raise(*_a, **_k):
        raise error("x")

    monkeypatch.setattr(httpx.AsyncClient, "post", _raise)
    result = await at.send_sms("+15015550123", "x")
    assert result.ok is False and result.uncertain is uncertain


@pytest.mark.asyncio
async def test_a_number_the_carrier_blocks_is_opted_out(rdb, twilio):
    uid, clerk = await _user(phone=_phone())
    org = await _org_with(clerk, SMS_LOCK)
    now = datetime.now(UTC)
    twilio.answer = 21610
    event = await _routed(rdb, org, now)
    await _pass(rdb, now + DUE)
    assert (await _sms_row(event))["last_error"] == "sms_opted_out"
    (row,) = await _q("SELECT opted_out_at FROM user_sms_channels WHERE user_id = $1", uid)
    assert row["opted_out_at"] is not None


# ── What people text back ─────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["STOP", "stop.", "Opt out", "REVOKE", "unsubscribe", "End"])
async def test_every_stop_word_opts_out(org_ctx, twilio, word):
    phone = _phone()
    uid, clerk = await _user(phone=phone)
    r = _inbound(org_ctx.sign_in(clerk), phone, word)
    assert r.status_code == 200 and "<Message>" not in r.text
    (row,) = await _q("SELECT opted_out_at FROM user_sms_channels WHERE user_id = $1", uid)
    assert row["opted_out_at"] is not None


@pytest.mark.asyncio
async def test_help_names_the_sender_and_answers_once(org_ctx, twilio):
    _uid, clerk = await _user()
    client = org_ctx.sign_in(clerk)
    r = _inbound(client, _phone(), "HELP")
    for part in ("StateGov", "Natural State Intelligence", "Msg &amp; data rates", "STOP"):
        assert part in r.text
    # Twilio's Advanced Opt-Out already replied.
    assert "<Message>" not in _inbound(client, _phone(), "HELP", OptOutType="HELP").text


@pytest.mark.asyncio
async def test_the_confirmation_text_counts_toward_the_cap(org_ctx, twilio, monkeypatch):
    monkeypatch.setattr(get_settings(), "sms_daily_cap", 1)
    _uid, clerk = await _user()
    client = org_ctx.sign_in(clerk)
    client.post("/api/me/sms/start", json={"phone": _phone()})
    r = client.post("/api/me/sms/verify", json={"code": _code(twilio.accepted[0]["Body"])})
    assert r.status_code == 200 and r.json()["deliverable"] is True
    assert len(twilio.accepted) == 1


# ── Text cost ─────────────────────────────────────────────────────────────


def test_texts_stay_in_the_cheap_alphabet():
    link = "https://app.stategov.io/bills/HB1001?session=2027R"
    text = nr.render_sms([("HB1001: “Governor’s” budget \u2013 passed · 88\u20135 → Senate… ✓", link)])
    assert text.startswith(
        'StateGov: HB1001: "Governor\'s" budget - passed - 88-5 to Senate... '
    )
    long = nr.render_sms([("HB1001 “passed” … " * 40, link)])
    assert len(long) <= nr.SMS_MAX_CHARS and "... https" in long
    for body in (text, long, alert_channels.HELP_REPLY, alert_channels.OPT_IN_CONFIRMATION):
        assert set(body) <= nr._GSM7

