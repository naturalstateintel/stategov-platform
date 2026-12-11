"""The unified notification router (workers/notification_router.py).

Burst coalescing, quiet hours, digest timing, idempotency, consent gates at
route and send time, the legacy-receipt handshake, organization and
email-only subscriber fan-out, and the feature flag.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.alert_policy import (
    SYSTEM_DEFAULT_SCHEDULE,
    next_digest_at,
    quiet_hours_release,
)
from legtrack_platform.workers import notification_router as nr
from tests.conftest import TEST_DB_DSN, TEST_DB_URL

CT = ZoneInfo("America/Chicago")

# Every test here is of the full router, which routes an event only inside a
# router window (workers/alert_router_cutover.py).
pytestmark = pytest.mark.usefixtures("router_window")


# What each test made, removed again after it so the legacy notifier's own
# tests never see these users, subscribers or events.
_MADE: dict[str, list] = {
    "runs": [],
    "users": [],
    "emails": [],
    "events": [],
    "bills": [],
    "subs": [],
}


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


@pytest_asyncio.fixture
async def rdb():
    engine = create_async_engine(TEST_DB_URL, future=True)
    session = async_sessionmaker(engine, expire_on_commit=False)()
    try:
        yield session
    finally:
        await session.close()
        await engine.dispose()


@pytest.fixture
def sent(monkeypatch):
    """Capture sends instead of calling Resend."""
    calls: list[dict] = []

    async def _fake_send(_settings, to, subject, html, text_body, *, idempotency_key=None):
        calls.append({"to": to, "subject": subject, "text": text_body, "key": idempotency_key})
        return True

    monkeypatch.setattr(nr, "_send_alert_email", _fake_send)
    monkeypatch.setattr(nr, "_RESEND_MIN_INTERVAL_S", 0)
    return calls


@pytest_asyncio.fixture(autouse=True)
async def _clean_slate():
    """Each test starts with every earlier event routed and nothing due, and
    removes what it made afterwards."""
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
    emails = made["emails"]
    await _q("DELETE FROM alert_events WHERE id = ANY($1::uuid[])", made["events"])
    await _q("DELETE FROM alert_email_batches WHERE recipient = ANY($1::text[])", emails)
    await _q("DELETE FROM email_suppressions WHERE email = ANY($1::text[])", emails)
    await _q("DELETE FROM tenant_watch_settings WHERE tenant_key = ANY($1::text[])", tenants)
    await _q("DELETE FROM org_alert_policies WHERE tenant_key = ANY($1::text[])", tenants)
    await _q("DELETE FROM email_subscribers WHERE id = ANY($1::uuid[])", made["subs"])
    await _q("DELETE FROM users WHERE id = ANY($1::uuid[])", made["users"])
    await _q("DELETE FROM bills WHERE id = ANY($1::uuid[])", made["bills"])


async def _bill() -> uuid.UUID:
    sid = (await _q("SELECT id FROM sessions WHERE code='2025R' AND jurisdiction='AR'")) or None
    if sid is None:
        new = uuid.uuid4()
        await _q(
            "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
            "VALUES ($1, '2025R', 2025, 'regular', '2025R', 'AR')",
            new,
        )
        session_id = new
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


async def _user(cadences: dict | None = None, *, enabled: bool = True) -> tuple[uuid.UUID, str]:
    uid = uuid.uuid4()
    clerk = f"user_r{uid.hex[:12]}"
    email = f"{clerk}@example.com"
    await _q(
        "INSERT INTO users (id, clerk_user_id, email, email_enabled, email_event_cadences) "
        "VALUES ($1, $2, $3, $4, $5::jsonb)",
        uid,
        clerk,
        email,
        enabled,
        json.dumps(cadences or {}),
    )
    _MADE["users"].append(uid)
    _MADE["emails"].append(email)
    return uid, clerk


async def _event(
    event_type: str = "status_changed", *, user_id=None, tenant_key=None, payload=None
):
    rows = await _q(
        "INSERT INTO alert_events (user_id, tenant_key, bill_id, event_type, payload) "
        "VALUES ($1, $2, $3, $4, $5::jsonb) RETURNING id",
        user_id,
        tenant_key,
        await _bill(),
        event_type,
        json.dumps(payload or {}),
    )
    _MADE["events"].append(rows[0]["id"])
    return rows[0]["id"]


async def _rows(event_ids: list) -> list:
    return await _q(
        "SELECT * FROM notification_deliveries WHERE alert_event_id = ANY($1::uuid[]) "
        "ORDER BY channel, created_at",
        event_ids,
    )


IMMEDIATE_BILL_MOVES = {"status_changed": "immediate", "important_action": "immediate"}


@pytest.mark.asyncio
async def test_burst_coalesces_into_one_email_and_is_idempotent(rdb, sent):
    uid, _ = await _user(IMMEDIATE_BILL_MOVES)
    events = [await _event(user_id=uid) for _ in range(3)]
    now = datetime.now(UTC)

    result = await nr.route_pending_events(rdb, now)
    assert result.pending == 6  # 3 in-app + 3 email
    rows = await _rows(events)
    email = [r for r in rows if r["channel"] == "email"]
    in_app = [r for r in rows if r["channel"] == "in_app"]
    assert len({r["batch_key"] for r in email}) == 1
    assert email[0]["batch_key"].startswith(f"user:{uid}|email|burst:")
    assert all(r["scheduled_for"] == now + timedelta(seconds=60) for r in email)
    assert all(r["scheduled_for"] == now for r in in_app)
    assert {r["idempotency_key"] for r in email} == {f"{e}:user:{uid}:email" for e in events}

    # A second pass writes nothing.
    again = await nr.route_pending_events(rdb, now + timedelta(seconds=5))
    assert again.pending == 0
    assert len(await _rows(events)) == 6

    # Nothing is due before the window closes; in-app is.
    assert await nr.InAppAdapter().drain(rdb, now) >= 3
    out = await nr.EmailAdapter().drain(rdb, now + timedelta(seconds=30))
    assert out.messages == 0 and sent == []

    out = await nr.EmailAdapter().drain(rdb, now + timedelta(seconds=61))
    assert out.messages == 1 and out.sent == 3
    assert len(sent) == 1
    assert sent[0]["to"].endswith("@example.com")
    assert sent[0]["key"].startswith("stategov-alerts/")
    rows = await _rows(events)
    assert {r["status"] for r in rows} == {"sent"}
    batch_id = uuid.UUID(sent[0]["key"].split("/", 1)[1])
    receipts = await _q("SELECT event_id FROM alert_email_receipts WHERE batch_id = $1", batch_id)
    assert {r["event_id"] for r in receipts} == set(events)
    (batch,) = await _q("SELECT sent_at FROM alert_email_batches WHERE id = $1", batch_id)
    assert batch["sent_at"] is not None

    # Draining again sends nothing more.
    out = await nr.EmailAdapter().drain(rdb, now + timedelta(seconds=120))
    assert out.messages == 0 and len(sent) == 1


@pytest.mark.asyncio
async def test_later_event_joins_the_open_burst(rdb, sent):
    uid, _ = await _user(IMMEDIATE_BILL_MOVES)
    first = await _event(user_id=uid)
    now = datetime.now(UTC)
    await nr.route_pending_events(rdb, now)
    second = await _event(user_id=uid)
    await nr.route_pending_events(rdb, now + timedelta(seconds=20))
    email = [r for r in await _rows([first, second]) if r["channel"] == "email"]
    assert len(email) == 2
    assert len({r["batch_key"] for r in email}) == 1
    assert len({r["scheduled_for"] for r in email}) == 1


@pytest.mark.asyncio
async def test_quiet_hours_hold_email_but_not_in_app(rdb, sent):
    uid, _ = await _user(IMMEDIATE_BILL_MOVES)
    now = datetime.now(UTC)
    local = now.astimezone(CT)
    start = (local - timedelta(hours=1)).strftime("%H:%M")
    end = (local + timedelta(hours=2)).strftime("%H:%M")
    schedule = {
        **SYSTEM_DEFAULT_SCHEDULE,
        "quiet_hours": {"enabled": True, "start": start, "end": end},
        "set_by": "user",
    }
    await _q(
        "INSERT INTO user_alert_policies (user_id, rules, digest_schedule) VALUES ($1, $2::jsonb, $3::jsonb)",
        uid,
        json.dumps({"bill_moves": {"email": {"cadence": "immediate", "set_by": "user"}}}),
        json.dumps(schedule),
    )
    events = [await _event(user_id=uid) for _ in range(2)]
    await nr.route_pending_events(rdb, now)
    release = quiet_hours_release(schedule, now)
    assert release is not None and release > now
    rows = await _rows(events)
    email = [r for r in rows if r["channel"] == "email"]
    assert {r["scheduled_for"] for r in email} == {release}
    assert len({r["batch_key"] for r in email}) == 1
    assert email[0]["batch_key"].endswith(f"quiet:{release.isoformat()}")
    assert all(r["scheduled_for"] == now for r in rows if r["channel"] == "in_app")

    out = await nr.EmailAdapter().drain(rdb, now + timedelta(minutes=5))
    assert out.messages == 0
    out = await nr.EmailAdapter().drain(rdb, release)
    assert out.messages == 1 and len(sent) == 1


@pytest.mark.asyncio
async def test_digest_waits_for_the_next_schedule_slot(rdb, sent):
    uid, _ = await _user({"status_changed": "daily"})
    event = await _event(user_id=uid)
    now = datetime.now(UTC)
    await nr.route_pending_events(rdb, now)
    (email,) = [r for r in await _rows([event]) if r["channel"] == "email"]
    due = next_digest_at(SYSTEM_DEFAULT_SCHEDULE, now)
    assert email["cadence"] == "digest"
    assert email["scheduled_for"] == due
    assert email["batch_key"] == f"user:{uid}|email|digest:{due.isoformat()}"


@pytest.mark.asyncio
async def test_suppressed_address_writes_a_suppressed_row_and_sends_nothing(rdb, sent):
    uid, clerk = await _user(IMMEDIATE_BILL_MOVES)
    await _q(
        "INSERT INTO email_suppressions (email, source) VALUES ($1, 'test')", f"{clerk}@example.com"
    )
    event = await _event(user_id=uid)
    now = datetime.now(UTC)
    await nr.route_pending_events(rdb, now)
    (email,) = [r for r in await _rows([event]) if r["channel"] == "email"]
    assert email["status"] == "suppressed"
    assert email["last_error"] == "email_suppressed"
    out = await nr.EmailAdapter().drain(rdb, now + timedelta(seconds=61))
    assert out.messages == 0 and sent == []


@pytest.mark.asyncio
async def test_suppression_after_routing_still_stops_the_send(rdb, sent):
    uid, clerk = await _user(IMMEDIATE_BILL_MOVES)
    event = await _event(user_id=uid)
    now = datetime.now(UTC)
    await nr.route_pending_events(rdb, now)
    await _q(
        "INSERT INTO email_suppressions (email, source) VALUES ($1, 'test')", f"{clerk}@example.com"
    )
    out = await nr.EmailAdapter().drain(rdb, now + timedelta(seconds=61))
    assert out.messages == 0 and sent == []
    (email,) = [r for r in await _rows([event]) if r["channel"] == "email"]
    assert (email["status"], email["last_error"]) == ("suppressed", "email_suppressed")


@pytest.mark.asyncio
async def test_disabled_account_is_gated(rdb, sent):
    uid, _ = await _user(IMMEDIATE_BILL_MOVES, enabled=False)
    event = await _event(user_id=uid)
    await nr.route_pending_events(rdb, datetime.now(UTC))
    (email,) = [r for r in await _rows([event]) if r["channel"] == "email"]
    assert (email["status"], email["last_error"]) == ("suppressed", "email_disabled")


@pytest.mark.asyncio
async def test_pairs_the_legacy_notifier_already_sent_are_skipped(rdb, sent):
    uid, clerk = await _user(IMMEDIATE_BILL_MOVES)
    event = await _event(user_id=uid)
    now = datetime.now(UTC)
    await nr.route_pending_events(rdb, now)
    (batch,) = await _q(
        "INSERT INTO alert_email_batches (recipient, subject, html_body, text_body, sent_at) "
        "VALUES ($1, 's', 'h', 't', now()) RETURNING id",
        f"{clerk}@example.com",
    )
    await _q(
        "INSERT INTO alert_email_receipts (event_id, recipient, batch_id) VALUES ($1, $2, $3)",
        event,
        f"{clerk}@example.com",
        batch["id"],
    )
    out = await nr.EmailAdapter().drain(rdb, now + timedelta(seconds=61))
    assert out.messages == 0 and sent == []
    (email,) = [r for r in await _rows([event]) if r["channel"] == "email"]
    assert (email["status"], email["last_error"]) == ("suppressed", "already_dispatched")


@pytest.mark.asyncio
async def test_failed_send_retries_the_same_message(rdb, monkeypatch):
    uid, _ = await _user(IMMEDIATE_BILL_MOVES)
    event = await _event(user_id=uid)
    now = datetime.now(UTC)
    await nr.route_pending_events(rdb, now)
    keys: list[str] = []
    outcomes = iter([False, True])

    async def _flaky(_s, _to, _subj, _html, _text, *, idempotency_key=None):
        keys.append(idempotency_key)
        return next(outcomes)

    monkeypatch.setattr(nr, "_send_alert_email", _flaky)
    monkeypatch.setattr(nr, "_RESEND_MIN_INTERVAL_S", 0)
    out = await nr.EmailAdapter().drain(rdb, now + timedelta(seconds=61))
    assert out.failed == 1
    (email,) = [r for r in await _rows([event]) if r["channel"] == "email"]
    assert email["status"] == "failed" and email["attempt_count"] == 1
    out = await nr.EmailAdapter().drain(rdb, now + timedelta(seconds=90))
    assert out.sent == 1
    assert len(keys) == 2 and keys[0] == keys[1]
    (email,) = [r for r in await _rows([event]) if r["channel"] == "email"]
    assert email["status"] == "sent"


@pytest.mark.asyncio
async def test_org_event_fans_out_with_the_org_policy(rdb, sent):
    org = f"org:org_{_run()}"
    uid, clerk = await _user({})  # personally off; the org policy decides here
    await _q(
        "INSERT INTO tenant_watch_settings (tenant_key, notify_clerk_user_ids) VALUES ($1, $2::jsonb)",
        org,
        json.dumps([clerk, "user_unknown_x"]),
    )
    await _q(
        "INSERT INTO org_alert_policies (tenant_key, rules) VALUES ($1, $2::jsonb)",
        org,
        json.dumps({"bill_moves": {"email": {"cadence": "immediate", "locked": True}}}),
    )
    event = await _event(tenant_key=org)
    await nr.route_pending_events(rdb, datetime.now(UTC))
    rows = await _rows([event])
    email = [r for r in rows if r["channel"] == "email"]
    assert len(email) == 1
    assert email[0]["user_id"] == uid
    assert email[0]["tenant_key"] == org
    assert email[0]["status"] == "pending"


@pytest.mark.asyncio
async def test_firehose_types_stay_in_app(rdb, sent):
    uid, _ = await _user({})
    await _q(
        "INSERT INTO user_alert_policies (user_id, rules) VALUES ($1, $2::jsonb)",
        uid,
        json.dumps({"bill_moves": {"email": {"cadence": "immediate", "set_by": "user"}}}),
    )
    event = await _event("action_added", user_id=uid)
    await nr.route_pending_events(rdb, datetime.now(UTC))
    assert [r["channel"] for r in await _rows([event])] == ["in_app"]


@pytest.mark.asyncio
async def test_baseline_and_unreachable_events_get_one_marker(rdb, sent):
    uid, _ = await _user({})
    baseline = await _event(user_id=uid, payload={"baseline": True})
    nobody = await _event(tenant_key=f"org:org_{_run()}")
    await nr.route_pending_events(rdb, datetime.now(UTC))
    rows = {r["alert_event_id"]: r for r in await _rows([baseline, nobody])}
    assert rows[baseline]["last_error"] == "baseline"
    assert rows[nobody]["last_error"] == "no_recipients"
    assert rows[nobody]["idempotency_key"] == f"{nobody}:routed"
    again = await nr.route_pending_events(rdb, datetime.now(UTC))
    assert again.events == 0


@pytest.mark.asyncio
async def test_email_only_subscriber_routes_email_on_their_cadence(rdb, sent):
    sid = uuid.uuid4()
    tk = f"sub:{sid}"
    _MADE["subs"].append(sid)
    _MADE["emails"].append(f"sub{sid.hex[:8]}@example.com")
    await _q(
        "INSERT INTO email_subscribers (id, email, tenant_key, confirmed_at, event_cadences) "
        "VALUES ($1, $2, $3, now(), $4::jsonb)",
        sid,
        f"sub{sid.hex[:8]}@example.com",
        tk,
        json.dumps({"status_changed": "weekly"}),
    )
    event = await _event(tenant_key=tk)
    now = datetime.now(UTC)
    await nr.route_pending_events(rdb, now)
    (row,) = await _rows([event])
    assert row["channel"] == "email" and row["subscriber_id"] == sid
    assert row["cadence"] == "digest"
    weekly = {**SYSTEM_DEFAULT_SCHEDULE, "frequency": "weekly"}
    assert row["scheduled_for"] == next_digest_at(weekly, now)


@pytest.mark.asyncio
async def test_flag_off_is_a_no_op(rdb, sent, monkeypatch):
    uid, _ = await _user(IMMEDIATE_BILL_MOVES)
    event = await _event(user_id=uid)
    assert await nr.run_notification_router(rdb) is None
    assert await _rows([event]) == []
