"""Text limits: per person a day and a month, and all of StateGov a month.

What must hold at every limit: email and in-app alerts still go out, and STOP,
HELP, opting out and removing the number still work.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform import sms_limits as sl
from legtrack_platform.api import alert_policy as policy_api
from legtrack_platform.config import get_settings
from legtrack_platform.workers import notification_router as nr
from legtrack_platform.workers import notifier
from tests import test_alert_channels_wave_c as wave_c
from tests import test_sms_launch_gate as gate
from tests.conftest import TEST_DB_URL
from tests.test_alert_channels_wave_c import SMS_LOCK, URL_ME, _code, _org_with, _phone, _q, _rows
from tests.test_sms_launch_gate import DUE, _inbound, _pass, _routed, _sms_row

pytestmark = pytest.mark.usefixtures("router_window")
_clean_slate = wave_c._clean_slate
org_ctx = wave_c.org_ctx
rdb = wave_c.rdb
twilio = gate.twilio


@pytest_asyncio.fixture(autouse=True)
async def _no_usage():
    await _q("DELETE FROM sms_monthly_usage")
    yield
    await _q("DELETE FROM sms_monthly_usage")


async def _spend(uid, *, day: int = 0, month: int = 0, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    await _q(
        "UPDATE user_sms_channels SET daily_sms_count = $2, daily_sms_date = $3, "
        "monthly_sms_count = $4, monthly_sms_month = $5 WHERE user_id = $1",
        uid,
        day,
        sl.central_day(now),
        month,
        sl.central_month(now),
    )


async def _total(texts: int, now: datetime | None = None, segments: int = 0) -> None:
    await _q(
        "INSERT INTO sms_monthly_usage (month, texts, segments) VALUES ($1, $2, $3) "
        "ON CONFLICT (month) DO UPDATE SET texts = $2, segments = $3",
        sl.central_month(now or datetime.now(UTC)),
        texts,
        segments,
    )


async def _counts(uid) -> tuple[int, int]:
    (row,) = await _q(
        "SELECT daily_sms_count, monthly_sms_count FROM user_sms_channels WHERE user_id = $1", uid
    )
    return row["daily_sms_count"], row["monthly_sms_count"]


def test_the_limits_tal_set():
    s = type(get_settings())(_env_file=None)
    assert (s.sms_daily_cap, s.sms_monthly_cap) == (20, 200)
    assert (s.sms_total_monthly_notice, s.sms_total_monthly_cap) == (3000, 5000)


def test_the_month_is_central():
    assert sl.central_month(datetime(2027, 2, 1, 5, 59, tzinfo=UTC)) == date(2027, 1, 1)
    assert sl.central_month(datetime(2027, 2, 1, 6, 0, tzinfo=UTC)) == date(2027, 2, 1)
    assert sl.next_month(date(2026, 12, 28)) == date(2027, 1, 1)


@pytest.mark.parametrize(
    ("body", "segments"),
    [
        ("a" * 160, 1),
        ("a" * 161, 2),
        ("a" * 306, 2),
        ("a" * 307, 3),
        ("a" * 159 + "[", 2),
        ("’" * 70, 1),
        ("’" * 71, 2),
    ],
)
def test_segments(body, segments):
    assert nr.sms_segments(body) == segments


# ── At each limit ─────────────────────────────────────────────────────────

LIMITS = {"day": sl.DAILY_CAP, "month": sl.MONTHLY_CAP, "service": sl.SERVICE_CAP}


async def _reach(uid, which: str) -> None:
    s = get_settings()
    if which == "day":
        await _spend(uid, day=s.sms_daily_cap, month=s.sms_daily_cap)
    elif which == "month":
        await _spend(uid, day=0, month=s.sms_monthly_cap)
    else:
        await _total(s.sms_total_monthly_cap)


@pytest.mark.asyncio
@pytest.mark.parametrize("which", LIMITS)
async def test_a_limit_stops_the_text_and_nothing_else(org_ctx, rdb, twilio, monkeypatch, which):
    s = get_settings()
    mailed: list[str] = []

    async def _mail(_db, _batch, address, *_a):
        mailed.append(address)
        return True

    monkeypatch.setattr(s, "resend_api_key", "test-key")
    monkeypatch.setattr(s, "email_link_secret", "test-secret")
    monkeypatch.setattr(nr.EmailAdapter, "_deliver", staticmethod(_mail))

    async def _owner(*_a, **_k):
        return True

    monkeypatch.setattr(notifier, "_send_via_resend", _owner)
    phone = _phone()
    uid, clerk = await wave_c._user(phone=phone)
    rules = {
        "bill_moves": {
            **SMS_LOCK["bill_moves"],
            "email": {"cadence": "immediate", "locked": True},
        }
    }
    org = await _org_with(clerk, rules)
    await _reach(uid, which)
    before = await _counts(uid)
    now = datetime.now(UTC)
    event = await _routed(rdb, org, now)
    await _pass(rdb, now + DUE)

    assert twilio.accepted == []
    row = await _sms_row(event)
    assert (row["status"], row["last_error"]) == ("suppressed", LIMITS[which])
    assert await _counts(uid) == before, "a refused text is not counted"
    (email,) = await _rows([event], "email")
    (in_app,) = await _rows([event], "in_app")
    assert (email["status"], in_app["status"]) == ("sent", "sent")
    assert mailed == [f"{clerk}@example.com"]

    # Every way out still works.
    client = org_ctx.sign_in(clerk)
    assert "<Message>" in _inbound(client, phone, "HELP").text
    assert _inbound(client, phone, "STOP").status_code == 200
    (row,) = await _q("SELECT opted_out_at FROM user_sms_channels WHERE user_id = $1", uid)
    assert row["opted_out_at"] is not None
    assert _inbound(client, phone, "START").status_code == 200
    assert client.post("/api/me/sms/opt-out").json()["opted_out"] is True
    assert client.delete("/api/me/sms").status_code == 200
    # Forgetting the number does not reset the counts.
    assert await _counts(uid) == before


@pytest.mark.asyncio
async def test_the_last_text_goes_and_the_next_month_starts_over(rdb, twilio):
    uid, _clerk = await wave_c._user(phone=_phone())
    s = get_settings()
    dec = datetime(2026, 12, 31, 18, tzinfo=UTC)
    await _spend(uid, day=0, month=s.sms_monthly_cap - 1, now=dec)
    assert await sl.claim_sms_slot(rdb, uid, dec, alert=True, segments=3) is None
    assert await sl.claim_sms_slot(rdb, uid, dec, alert=True) == sl.MONTHLY_CAP
    # 5:30 UTC on January 1 is still December in Arkansas.
    late = datetime(2027, 1, 1, 5, 30, tzinfo=UTC)
    assert await sl.claim_sms_slot(rdb, uid, late, alert=True) == sl.MONTHLY_CAP
    jan = datetime(2027, 1, 1, 6, 30, tzinfo=UTC)
    assert await sl.claim_sms_slot(rdb, uid, jan, alert=True) is None
    await rdb.commit()
    assert await _counts(uid) == (1, 1)
    rows = await _q("SELECT month, texts, segments FROM sms_monthly_usage ORDER BY month")
    assert [tuple(r) for r in rows] == [(date(2026, 12, 1), 1, 3), (date(2027, 1, 1), 1, 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["day", "month", "service"])
async def test_two_senders_cannot_both_take_the_last_slot(which, twilio):
    s = get_settings()
    uid, _ = await wave_c._user(phone=_phone())
    other, _ = await wave_c._user(phone=_phone())
    if which == "day":
        await _spend(uid, day=s.sms_daily_cap - 1)
    elif which == "month":
        await _spend(uid, month=s.sms_monthly_cap - 1)
    else:
        await _total(s.sms_total_monthly_cap - 1)
    engine = create_async_engine(TEST_DB_URL, future=True)
    now = datetime.now(UTC)

    async def _one(who):
        async with async_sessionmaker(engine)() as db:
            out = await sl.claim_sms_slot(db, who, now, alert=True)
            await asyncio.sleep(0.05)
            await db.commit()
            return out

    try:
        pair = (uid, other) if which == "service" else (uid, uid)
        got = await asyncio.gather(*(_one(x) for x in pair))
    finally:
        await engine.dispose()
    assert sorted(got, key=str) == sorted([None, LIMITS[which]], key=str)


@pytest.mark.asyncio
async def test_codes_count_toward_the_total_but_are_not_stopped_by_it(org_ctx, twilio):
    cap = get_settings().sms_total_monthly_cap
    await _total(cap)
    _uid, clerk = await wave_c._user()
    client = org_ctx.sign_in(clerk)
    assert client.post("/api/me/sms/start", json={"phone": _phone()}).status_code == 200
    r = client.post("/api/me/sms/verify", json={"code": _code(twilio.accepted[0]["Body"])})
    assert r.json()["deliverable"] is True and len(twilio.accepted) == 2
    (row,) = await _q("SELECT texts FROM sms_monthly_usage")
    assert row["texts"] == cap + 2


@pytest.mark.asyncio
async def test_codes_stop_at_the_persons_month(org_ctx, twilio):
    uid, clerk = await wave_c._user(phone=_phone())
    await _spend(uid, month=get_settings().sms_monthly_cap)
    r = org_ctx.sign_in(clerk).post("/api/me/sms/start", json={"phone": _phone()})
    assert r.status_code == 429 and r.json()["detail"]["code"] == "sms_monthly_cap"
    assert r.json()["detail"]["resumes_on"] == sl.next_month(
        sl.central_day(datetime.now(UTC))
    ).isoformat()
    assert twilio.accepted == []


# ── What Settings is told ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_settings_says_which_limit_and_when_it_ends(org_ctx, twilio, monkeypatch):
    s = get_settings()
    uid, clerk = await wave_c._user(phone=_phone())
    client = org_ctx.sign_in(clerk)

    def limit():
        return client.get(URL_ME).json()["channels"]["sms"]["limit"]

    today = sl.central_day(datetime.now(UTC))
    resumes = sl.next_month(today).isoformat()
    assert limit() is None
    await _spend(uid, day=s.sms_daily_cap, month=s.sms_daily_cap)
    assert limit() == {
        "reached": "day",
        "cap": 20,
        "resumes_on": (today + timedelta(days=1)).isoformat(),
    }
    await _total(s.sms_total_monthly_cap)
    assert limit() == {"reached": "service", "cap": None, "resumes_on": resumes}
    await _spend(uid, day=s.sms_daily_cap, month=s.sms_monthly_cap)
    assert limit() == {"reached": "month", "cap": 200, "resumes_on": resumes}
    # Yesterday's and last month's counts are over.
    await _q("DELETE FROM sms_monthly_usage")
    await _spend(uid, day=99, month=999, now=datetime.now(UTC) - timedelta(days=32))
    assert limit() is None

    # With texting off nothing is said, and the usage table is not read.
    async def _never(*_a):
        raise AssertionError("read while texting is off")

    monkeypatch.setattr(s, "sms_send_to", "")
    monkeypatch.setattr(policy_api, "limit_reached", _never)
    assert limit() is None


# ── The default ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_new_number_gets_texts_about_every_followed_bill(org_ctx, rdb, twilio):
    uid, clerk = await wave_c._user()
    client = org_ctx.sign_in(clerk)
    assert client.get("/api/me/hot-bills").json()["hot_bills_only"] is False
    client.post("/api/me/sms/start", json={"phone": _phone()})
    r = client.post("/api/me/sms/verify", json={"code": _code(twilio.accepted[0]["Body"])})
    assert r.json()["hot_bills_only"] is False
    (row,) = await _q("SELECT hot_bills_only FROM user_sms_channels WHERE user_id = $1", uid)
    assert row["hot_bills_only"] is False
    org = await _org_with(clerk, SMS_LOCK)
    now = datetime.now(UTC)
    await _routed(rdb, org, now)
    await _pass(rdb, now + DUE)
    assert len(twilio.accepted) == 3

    # Turned on, it survives removing the number.
    client.patch("/api/me/sms/preferences", json={"hot_bills_only": True})
    assert client.delete("/api/me/sms").json()["hot_bills_only"] is True
    assert client.get("/api/me/hot-bills").json()["hot_bills_only"] is True


# ── Telling the owner ─────────────────────────────────────────────────────


@pytest.fixture
def owner(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "resend_api_key", "test-key")
    box: dict = {"ok": True, "mail": []}

    async def _send(_key, _from, _name, to, subject, _html, body, **kw):
        box["mail"].append((to, subject, body, kw["idempotency_key"]))
        return box["ok"]

    monkeypatch.setattr(notifier, "_send_via_resend", _send)
    return box


@pytest.mark.asyncio
async def test_the_owner_hears_at_the_notice_and_at_the_stop(rdb, owner, monkeypatch):
    s = get_settings()
    now = datetime(2027, 1, 20, 18, tzinfo=UTC)
    assert await sl.tell_owner(rdb, now) is None
    await _total(2999, now)
    assert await sl.tell_owner(rdb, now) is None
    await _total(3000, now, segments=9000)
    owner["ok"] = False
    assert await sl.tell_owner(rdb, now) is None
    owner["ok"] = True
    assert await sl.tell_owner(rdb, now) == "notice"
    assert await sl.tell_owner(rdb, now) is None
    assert len(owner["mail"]) == 2 and owner["mail"][0] == owner["mail"][1]
    to, subject, body, _key = owner["mail"][1]
    assert to == s.ops_alert_email
    assert subject == "StateGov has sent 3,000 texts in January"
    assert "stop at 5,000 and start again February 1" in body and "$119.70" in body

    await _total(5000, now, segments=15000)
    assert await sl.tell_owner(rdb, now) == "stop"
    assert await sl.tell_owner(rdb, now) is None
    assert owner["mail"][2][1] == "StateGov text alerts stopped at 5,000 for January"
    # A higher limit is told about in its turn.
    monkeypatch.setattr(s, "sms_total_monthly_cap", 8000)
    assert await sl.tell_owner(rdb, now) is None
    await _total(8000, now)
    assert await sl.tell_owner(rdb, now) == "stop"
    assert "—" not in "".join(m[1] + m[2] for m in owner["mail"])


@pytest.mark.asyncio
async def test_a_broken_notice_never_breaks_the_pass(rdb, twilio, monkeypatch):
    async def _boom(*_a):
        raise RuntimeError("no")

    monkeypatch.setattr(nr, "tell_owner", _boom)
    _uid, clerk = await wave_c._user(phone=_phone())
    org = await _org_with(clerk, SMS_LOCK)
    now = datetime.now(UTC)
    event = await _routed(rdb, org, now)
    await _pass(rdb, now + DUE)
    assert (await _sms_row(event))["status"] == "sent"
