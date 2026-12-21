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
    org_ids = [f"org_{t}" for t in made["runs"]]
    emails = made["emails"]
    await _q("DELETE FROM alert_events WHERE id = ANY($1::uuid[])", made["events"])
    await _q("DELETE FROM alert_email_batches WHERE recipient = ANY($1::text[])", emails)
    await _q("DELETE FROM email_suppressions WHERE email = ANY($1::text[])", emails)
    await _q("DELETE FROM tenant_watch_subscriptions WHERE tenant_key = ANY($1::text[])", tenants)
    await _q("DELETE FROM tenant_watch_settings WHERE tenant_key = ANY($1::text[])", tenants)
    await _q("DELETE FROM org_alert_policies WHERE tenant_key = ANY($1::text[])", tenants)
    await _q("DELETE FROM watch_list_viewer_grants WHERE org_id = ANY($1::text[])", org_ids)
    await _q("DELETE FROM org_member_list_scope WHERE org_id = ANY($1::text[])", org_ids)
    await _q("DELETE FROM org_restricted_users WHERE clerk_org_id = ANY($1::text[])", org_ids)
    await _q("DELETE FROM org_member_roles WHERE org_id = ANY($1::text[])", org_ids)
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
    event_type: str = "status_changed",
    *,
    user_id=None,
    tenant_key=None,
    payload=None,
    subscription_item_id=None,
    bill_id=None,
):
    rows = await _q(
        "INSERT INTO alert_events (user_id, tenant_key, bill_id, subscription_item_id, event_type, payload) "
        "VALUES ($1, $2, $3, $4, $5, $6::jsonb) RETURNING id",
        user_id,
        tenant_key,
        bill_id or await _bill(),
        subscription_item_id,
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


@pytest.mark.asyncio
async def test_org_event_fans_out_to_all_active_members_without_notify_list(rdb, sent):
    """Active org members in `org_member_roles` get org alerts automatically,
    even if they never edited a watch list (not in `notify_clerk_user_ids`) or
    if the org has no `tenant_watch_settings` row yet. Departed members left in
    `notify_clerk_user_ids` and `outside_reviewer` rows are excluded."""
    org_id = f"org_{_run()}"
    org = f"org:{org_id}"
    editor_uid, editor_clerk = await _user(IMMEDIATE_BILL_MOVES)
    silent_uid, silent_clerk = await _user(IMMEDIATE_BILL_MOVES)
    departed_uid, departed_clerk = await _user(IMMEDIATE_BILL_MOVES)
    reviewer_uid, reviewer_clerk = await _user(IMMEDIATE_BILL_MOVES)

    await _q(
        "INSERT INTO org_member_roles (org_id, user_id, role) VALUES "
        "($1, $2, 'editor'), ($1, $3, 'viewer'), ($1, $4, 'outside_reviewer')",
        org_id,
        editor_clerk,
        silent_clerk,
        reviewer_clerk,
    )
    # Only the editor + a departed member appear in notify_clerk_user_ids.
    await _q(
        "INSERT INTO tenant_watch_settings (tenant_key, notify_clerk_user_ids) VALUES ($1, $2::jsonb)",
        org,
        json.dumps([editor_clerk, departed_clerk]),
    )

    event = await _event(tenant_key=org)
    await nr.route_pending_events(rdb, datetime.now(UTC))
    rows = await _rows([event])
    emailed = {r["user_id"] for r in rows if r["channel"] == "email"}
    in_app = {r["user_id"] for r in rows if r["channel"] == "in_app"}
    assert emailed == {editor_uid, silent_uid}
    assert in_app == {editor_uid, silent_uid}
    assert departed_uid not in emailed and departed_uid not in in_app
    assert reviewer_uid not in emailed and reviewer_uid not in in_app

    # Works even when `tenant_watch_settings` has no row at all for the org.
    org2_id = f"org_{_run()}"
    org2 = f"org:{org2_id}"
    await _q(
        "INSERT INTO org_member_roles (org_id, user_id, role) VALUES ($1, $2, 'admin')",
        org2_id,
        silent_clerk,
    )
    ev2 = await _event(tenant_key=org2)
    await nr.route_pending_events(rdb, datetime.now(UTC))
    rows2 = await _rows([ev2])
    assert {r["user_id"] for r in rows2 if r["channel"] == "email"} == {silent_uid}
    assert {r["user_id"] for r in rows2 if r["channel"] == "in_app"} == {silent_uid}


@pytest.mark.asyncio
async def test_org_fanout_respects_walled_users_scoped_viewers_and_superseded(rdb, sent):
    """Tenant isolation on live org fan-out:
    - `org_restricted_users` (by user_id OR email) gets neither member nor literal delivery;
    - `org_member_list_scope` (`scoped=true`) gets only lists granted in `watch_list_viewer_grants`
      and cannot bypass via `notify_emails`;
    - a superseded org tenant (`superseded_at IS NOT NULL`) delivers to nobody."""
    org_id = f"org_{_run()}"
    org = f"org:{org_id}"
    ok_uid, ok_clerk = await _user(IMMEDIATE_BILL_MOVES)
    walled_id_uid, walled_id_clerk = await _user(IMMEDIATE_BILL_MOVES)
    walled_em_uid, walled_em_clerk = await _user(IMMEDIATE_BILL_MOVES)
    scoped_uid, scoped_clerk = await _user(IMMEDIATE_BILL_MOVES)

    for clerk, role in (
        (ok_clerk, "editor"),
        (walled_id_clerk, "editor"),
        (walled_em_clerk, "editor"),
        (scoped_clerk, "viewer"),
    ):
        await _q(
            "INSERT INTO org_member_roles (org_id, user_id, email, role) VALUES ($1, $2, $3, $4)",
            org_id,
            clerk,
            f"{clerk}@example.com",
            role,
        )

    await _q(
        "INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id) VALUES ($1, $2)",
        org_id,
        walled_id_clerk,
    )
    await _q(
        "INSERT INTO org_restricted_users (clerk_org_id, email) VALUES ($1, $2)",
        org_id,
        f"{walled_em_clerk}@example.com".upper(),
    )
    await _q(
        "INSERT INTO org_member_list_scope (org_id, user_id, scoped) VALUES ($1, $2, true)",
        org_id,
        scoped_clerk,
    )
    await _q(
        "INSERT INTO watch_list_viewer_grants (org_id, user_id, list_id) VALUES ($1, $2, 'my-granted')",
        org_id,
        scoped_clerk,
    )
    # Even if their emails are explicitly in notify_emails, walled & scoped-out members stay blocked.
    await _q(
        "INSERT INTO tenant_watch_settings (tenant_key, notify_emails) VALUES ($1, $2::jsonb)",
        org,
        json.dumps([
            f"{walled_id_clerk}@example.com",
            f"{walled_em_clerk}@example.com",
            f"{scoped_clerk}@example.com",
        ]),
    )

    bill_a = await _bill()
    bill_b = await _bill()
    sub_granted = uuid.uuid4()
    sub_secret = uuid.uuid4()
    await _q(
        "INSERT INTO tenant_watch_subscriptions (id, tenant_key, watchlist_id, item_type, jurisdiction, bill_id) "
        "VALUES ($1, $2, 'my-granted', 'bill', 'AR', $3), ($4, $2, 'my-secret', 'bill', 'AR', $5)",
        sub_granted,
        org,
        bill_a,
        sub_secret,
        bill_b,
    )

    ev_granted = await _event(tenant_key=org, bill_id=bill_a, subscription_item_id=sub_granted)
    ev_secret = await _event(tenant_key=org, bill_id=bill_b, subscription_item_id=sub_secret)
    await nr.route_pending_events(rdb, datetime.now(UTC))

    granted_rows = await _rows([ev_granted])
    secret_rows = await _rows([ev_secret])
    assert {r["user_id"] for r in granted_rows if r["channel"] == "email"} == {ok_uid, scoped_uid}
    assert {r["user_id"] for r in secret_rows if r["channel"] == "email"} == {ok_uid}
    assert {r["user_id"] for r in secret_rows if r["channel"] == "in_app"} == {ok_uid}
    # No literal addr: leak for walled or scoped-out members.
    assert [r for r in granted_rows + secret_rows if r["user_id"] is None] == []

    # Superseding the org stops all deliveries, even with active org_member_roles.
    await _q(
        "UPDATE tenant_watch_settings SET superseded_at = now() WHERE tenant_key = $1",
        org,
    )
    ev_after = await _event(tenant_key=org, bill_id=bill_a, subscription_item_id=sub_granted)
    await nr.route_pending_events(rdb, datetime.now(UTC))
    after_rows = await _rows([ev_after])
    assert len(after_rows) == 1 and after_rows[0]["last_error"] == nr.REASON_NO_RECIPIENTS
