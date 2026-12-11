"""Wave 108: turning ALERT_ROUTER_ENABLED on without a double send, a replay or
a midnight email.

Four things are proven here, against the real test Postgres:

1. The boundary. An alert event has exactly one sender. Inside a router window
   (workers/alert_router_cutover.py) the notification router delivers it and
   the legacy notifier never selects it; outside one it is the other way
   round. Checked for every event type the legacy notifier can mail, with both
   senders run in the same poll, and with the flag off (legacy unchanged).
2. Personal-scoped events (`tenant_key IS NULL`, a committee or bill someone
   follows) for an organization member: the settings they saved in the
   organization apply, organization locks and quiet hours always apply, and no
   organization they do not belong to has any say.
3. The flip itself (`false -> true`) over a database full of history: nothing
   the legacy notifier already mailed is sent again, nothing old is replayed,
   and a held legacy digest and a new router digest never carry the same
   event. Then the way back (`true -> false`), and on again.
4. Parity: who the legacy notifier would have mailed (addresses on a notify
   list, an integration's own tenant, a member who muted a bill,
   ALERT_EMAIL_ONLY_TO) is who the router mails.

Every identifier here is synthetic (`org_qa_router_*`, `user_qa_router_*`,
`qa-*@example.com`).
"""

from __future__ import annotations

import inspect
import json
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.alert_policy import (
    CATEGORY_KEYS,
    CHANNEL_KEYS,
    POLICY_ROUTED_EVENT_TYPES,
    PRESETS,
    SYSTEM_DEFAULT_SCHEDULE,
    ConsentState,
    WorkspaceVoice,
    category_for,
    next_digest_at,
    quiet_release_all,
    resolve_alert_policy,
    resolve_personal_scoped_policy,
    scheduled_for,
)
from legtrack_platform.config import get_settings
from legtrack_platform.workers import alert_router_cutover as cutover
from legtrack_platform.workers import arkleg_ingester, arkleg_vote_ingester, notifier
from legtrack_platform.workers import notification_router as nr
from tests.conftest import TEST_DB_DSN, TEST_DB_URL

CT = ZoneInfo("America/Chicago")
QUIET = {"enabled": True, "start": "21:00", "end": "07:00"}

# Every event type a legacy notifier pass can mail.
LEGACY_TYPES = tuple(notifier._LEGACY_PASS_EVENT_TYPES)
# The legacy per-type map with every one of them on `immediate`.
ALL_IMMEDIATE = dict.fromkeys(LEGACY_TYPES, "immediate")

_MADE: dict[str, list] = {
    "users": [],
    "emails": [],
    "events": [],
    "bills": [],
    "committees": [],
    "tenants": [],
    "orgs": [],
}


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


@pytest_asyncio.fixture(autouse=True)
async def _clean_slate():
    """No router window, every earlier event already in the ledger (so neither
    sender touches another test's leftovers), and what the test made removed."""
    await _q("DELETE FROM alert_router_windows")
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
    org_ids = [o[4:] for o in made["orgs"]]
    await _q("DELETE FROM alert_router_windows")
    await _q("DELETE FROM alert_events WHERE id = ANY($1::uuid[])", made["events"])
    await _q("DELETE FROM alert_email_batches WHERE recipient = ANY($1::text[])", made["emails"])
    await _q("DELETE FROM email_suppressions WHERE email = ANY($1::text[])", made["emails"])
    await _q(
        "DELETE FROM tenant_watch_settings WHERE tenant_key = ANY($1::text[])", made["tenants"]
    )
    await _q("DELETE FROM org_bill_alert_mutes WHERE tenant_key LIKE '%qa_router%'")
    await _q("DELETE FROM org_alert_policies WHERE tenant_key = ANY($1::text[])", made["orgs"])
    await _q("DELETE FROM org_member_roles WHERE org_id = ANY($1::text[])", org_ids)
    await _q("DELETE FROM org_restricted_users WHERE clerk_org_id = ANY($1::text[])", org_ids)
    await _q(
        "DELETE FROM user_alert_policies WHERE user_id = ANY($1::uuid[]) OR updated_by = ANY($1::uuid[])",
        made["users"],
    )
    await _q("DELETE FROM users WHERE id = ANY($1::uuid[])", made["users"])
    await _q("DELETE FROM bills WHERE id = ANY($1::uuid[])", made["bills"])
    await _q("DELETE FROM committees WHERE id = ANY($1::uuid[])", made["committees"])


class _Env:
    """The settings both senders and the cutover read, changeable mid-test, and
    the mail either of them sent (they share one Resend call)."""

    def __init__(self, monkeypatch) -> None:
        self._monkeypatch = monkeypatch
        self._values: dict = {"resend_api_key": "re_test", "alert_router_enabled": False}
        self.mail: list[dict] = []
        self.set()

    def set(self, **changes) -> None:
        self._values.update(changes)
        settings = get_settings().model_copy(update=self._values)
        for module in (notifier, nr, cutover):
            self._monkeypatch.setattr(module, "get_settings", lambda s=settings: s)

    def to(self, address: str) -> list[dict]:
        return [m for m in self.mail if m["to"] == address]


@pytest.fixture
def env(monkeypatch) -> _Env:
    out = _Env(monkeypatch)

    async def fake_send(_key, _from, _name, to, subject, _html, text_body, **kwargs):
        out.mail.append(
            {"to": to, "subject": subject, "text": text_body, "key": kwargs.get("idempotency_key")}
        )
        return True

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(notifier, "_send_via_resend", fake_send)
    monkeypatch.setattr(notifier.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(nr, "_RESEND_MIN_INTERVAL_S", 0)
    return out


async def _poll(db, now: datetime | None = None):
    """The delivery tail of one ArkLeg ingester poll, in its order: the router
    window, the legacy notifier, the router."""
    await arkleg_ingester._sync_alert_router_window(db)
    await notifier.dispatch_pending_alerts(db)
    if nr.get_settings().alert_router_enabled:
        return await nr.run_notification_router(db, now)
    return await nr.run_policy_alert_router(db, now)


async def _session_id() -> uuid.UUID:
    rows = await _q("SELECT id FROM sessions WHERE code='2025R' AND jurisdiction='AR'")
    if rows:
        return rows[0]["id"]
    new = uuid.uuid4()
    await _q(
        "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
        "VALUES ($1, '2025R', 2025, 'regular', '2025R', 'AR')",
        new,
    )
    return new


async def _bill() -> uuid.UUID:
    bid = uuid.uuid4()
    n = 4_000_000 + uuid.uuid4().int % 900_000_000
    await _q(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
        "VALUES ($1, $2, $3, 'H', 'HB', $4, 'Broadband access')",
        bid,
        await _session_id(),
        f"HB{n}",
        n,
    )
    _MADE["bills"].append(bid)
    return bid


async def _committee() -> uuid.UUID:
    cid = uuid.uuid4()
    await _q(
        "INSERT INTO committees (id, session_id, name, chamber) VALUES ($1, $2, $3, 'H')",
        cid,
        await _session_id(),
        f"QA Router Committee {cid.hex[:8]}",
    )
    _MADE["committees"].append(cid)
    return cid


async def _user(
    cadences: dict | None = None, *, clocks: dict | None = None
) -> tuple[uuid.UUID, str, str]:
    """(users.id, Clerk id, address) of a new synthetic account."""
    uid = uuid.uuid4()
    clerk = f"user_qa_router_{uid.hex[:12]}"
    email = f"qa-{uid.hex[:12]}@example.com"
    await _q(
        "INSERT INTO users (id, clerk_user_id, email, email_enabled, email_event_cadences, "
        "email_digest_clocks) VALUES ($1, $2, $3, true, $4::jsonb, $5::jsonb)",
        uid,
        clerk,
        email,
        json.dumps(cadences or {}),
        json.dumps(clocks or {}),
    )
    _MADE["users"].append(uid)
    _MADE["emails"].append(email)
    return uid, clerk, email


def _org() -> str:
    key = f"org:org_qa_router_{uuid.uuid4().hex[:10]}"
    _MADE["orgs"].append(key)
    _MADE["tenants"].append(key)
    return key


async def _member(org: str, clerk: str, role: str = "editor") -> None:
    await _q(
        "INSERT INTO org_member_roles (org_id, user_id, role) VALUES ($1, $2, $3)",
        org[4:],
        clerk,
        role,
    )


def _cells(rules: dict[str, dict[str, str]]) -> dict:
    """{category: {channel: cadence}} as a stored member policy."""
    return {
        cat: {ch: {"cadence": cadence, "set_by": "user"} for ch, cadence in row.items()}
        for cat, row in rules.items()
    }


async def _policy_row(
    uid: uuid.UUID,
    tenant_key: str | None,
    rules: dict[str, dict[str, str]],
    *,
    quiet: dict | None = None,
    saved_at: datetime | None = None,
) -> None:
    schedule = None
    if quiet is not None:
        schedule = {**SYSTEM_DEFAULT_SCHEDULE, "quiet_hours": quiet, "set_by": "user"}
    await _q(
        "INSERT INTO user_alert_policies (user_id, tenant_key, rules, digest_schedule, updated_at) "
        "VALUES ($1, $2, $3::jsonb, $4::jsonb, $5)",
        uid,
        tenant_key,
        json.dumps(_cells(rules)),
        json.dumps(schedule) if schedule is not None else None,
        saved_at or datetime.now(UTC),
    )


async def _org_policy(org: str, rules: dict, schedule: dict | None = None) -> None:
    await _q(
        "INSERT INTO org_alert_policies (tenant_key, rules, digest_schedule) "
        "VALUES ($1, $2::jsonb, $3::jsonb)",
        org,
        json.dumps(rules),
        json.dumps(schedule or {}),
    )


async def _event(
    event_type: str = "status_changed",
    *,
    user_id=None,
    tenant_key=None,
    bill=None,
    committee=None,
    payload=None,
    created_at: datetime | None = None,
    dispatched_at: datetime | None = None,
) -> uuid.UUID:
    if bill is None and committee is None:
        bill = await _bill()
    rows = await _q(
        "INSERT INTO alert_events (user_id, tenant_key, bill_id, committee_id, event_type, "
        "payload, created_at, dispatched_at) "
        "VALUES ($1, $2, $3, $4, $5, $6::jsonb, coalesce($7, clock_timestamp()), $8) RETURNING id",
        user_id,
        tenant_key,
        bill,
        committee,
        event_type,
        json.dumps(payload or {}),
        created_at,
        dispatched_at,
    )
    _MADE["events"].append(rows[0]["id"])
    return rows[0]["id"]


async def _ledger(event_ids: list, channel: str | None = None) -> list:
    rows = await _q(
        "SELECT * FROM notification_deliveries WHERE alert_event_id = ANY($1::uuid[]) "
        "ORDER BY channel, created_at",
        event_ids,
    )
    return [r for r in rows if channel is None or r["channel"] == channel]


async def _receipts(event_ids: list) -> dict:
    """{event id: how many addresses hold a receipt for it}."""
    rows = await _q(
        "SELECT event_id, count(*) AS n FROM alert_email_receipts "
        "WHERE event_id = ANY($1::uuid[]) GROUP BY event_id",
        event_ids,
    )
    return {r["event_id"]: r["n"] for r in rows}


async def _windows() -> list:
    return await _q("SELECT * FROM alert_router_windows ORDER BY id")


def _next_ct(hour: int, minute: int) -> datetime:
    """The next time a Central clock reads hour:minute, in UTC (within a day,
    so an event created now is still inside the dispatch floor then)."""
    local = datetime.now(CT)
    at = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if at <= local:
        at += timedelta(days=1)
    return at.astimezone(UTC)


# ── 1. The boundary ───────────────────────────────────────────────────────


def test_every_legacy_type_is_one_the_router_can_deliver():
    """Inside a window the legacy notifier mails nothing, so each of its types
    must be categorized and external in the router, or its mail would vanish."""
    assert LEGACY_TYPES, "the legacy notifier mails something"
    for event_type in LEGACY_TYPES:
        assert category_for(event_type) is not None, event_type
        assert event_type in nr.EXTERNAL_EVENT_TYPES, event_type
    # The policy-routed types were never the legacy notifier's.
    assert not set(POLICY_ROUTED_EVENT_TYPES) & set(LEGACY_TYPES)
    assert not set(POLICY_ROUTED_EVENT_TYPES) & set(notifier._LEGACY_PASS_EMAILABLE)
    assert nr._UNCOVERED_LEGACY_TYPES == []


def test_the_two_ownership_rules_cannot_both_hold():
    """Read as SQL: legacy requires `NOT in window`, the router `in window`."""
    assert cutover.LEGACY_OWNED_SQL.startswith(f"(NOT {cutover.IN_ROUTER_WINDOW_SQL}")
    assert cutover.ROUTER_OWNED_SQL.startswith(f"({cutover.IN_ROUTER_WINDOW_SQL}")
    assert "notification_deliveries" in cutover.LEGACY_OWNED_SQL
    assert "dispatched_at IS NULL" in cutover.ROUTER_OWNED_SQL
    assert "alert_email_receipts" in cutover.ROUTER_OWNED_SQL
    # Every legacy pass carries the rule: the immediate pass and the three
    # cadence sources.
    source = inspect.getsource(notifier)
    assert source.count("{LEGACY_OWNED_SQL}") == 4


def test_the_poll_sets_the_boundary_before_either_sender_runs():
    source = inspect.getsource(arkleg_ingester.poll_once)
    sync = source.index("_sync_alert_router_window(db)")
    legacy = source.index("dispatch_pending_alerts(db)")
    router = source.index("_run_notification_router()")
    assert source.index("emit_alert_events(db)") < sync < legacy < router
    # The vote ingester runs the legacy notifier too. It reads the windows (the
    # rule is in the SQL), and routes its own events when the router owns them.
    vote = inspect.getsource(arkleg_vote_ingester.poll_once)
    assert vote.index("dispatch_pending_alerts(db)") < vote.index("_run_router_if_owned()")


@pytest.mark.asyncio
async def test_flag_off_is_the_legacy_notifier_exactly_as_before(rdb, env):
    """ALERT_ROUTER_ENABLED=false with no window ever opened: every legacy type
    is mailed by the legacy notifier, the router's ledger stays empty."""
    uid, _clerk, email = await _user(ALL_IMMEDIATE)
    committee = await _committee()
    events = [await _event(t, user_id=uid) for t in LEGACY_TYPES]
    events.append(await _event("document_revised", user_id=uid, committee=committee))

    await _poll(rdb)

    assert await _windows() == []
    assert len(env.to(email)) == 1, "one immediate digest per address"
    assert await _receipts(events) == dict.fromkeys(events, 1)
    assert await _ledger(events) == []
    stamped = await _q(
        "SELECT count(*) AS n FROM alert_events WHERE id = ANY($1::uuid[]) "
        "AND dispatched_at IS NOT NULL",
        events,
    )
    assert stamped[0]["n"] == len(events)

    # Nothing more on later polls, from either sender.
    await _poll(rdb, datetime.now(UTC) + timedelta(seconds=61))
    assert len(env.to(email)) == 1
    assert await _ledger(events) == []


@pytest.mark.asyncio
async def test_flag_on_every_event_type_is_sent_exactly_once(rdb, env):
    """Both senders run in the same poll, and the account would be mailed at
    once by either of them. Each event still gets one email, from the router."""
    env.set(alert_router_enabled=True)
    uid, _clerk, email = await _user(ALL_IMMEDIATE)
    committee = await _committee()
    now = datetime.now(UTC)
    await _poll(rdb, now)  # opens the window; nothing to send yet
    (window,) = await _windows()
    assert window["ended_at"] is None
    assert env.to(email) == []

    events = [await _event(t, user_id=uid) for t in LEGACY_TYPES]
    events.append(await _event("document_revised", user_id=uid, committee=committee))
    events.append(await _event("document_added", user_id=uid, committee=committee))
    # The clerk firehose and a posted agenda never leave the app, from either sender.
    in_app_only = [
        await _event(t, user_id=uid) for t in ("action_added", "version_added", "agenda_posted")
    ]

    await _poll(rdb, now)
    # The legacy notifier selected none of them, in a poll where it ran first.
    assert env.to(email) == []
    assert await _receipts(events) == {}
    untouched = await _q(
        "SELECT count(*) AS n FROM alert_events WHERE id = ANY($1::uuid[]) "
        "AND dispatched_at IS NULL",
        events,
    )
    assert untouched[0]["n"] == len(events)
    email_rows = await _ledger(events, "email")
    assert {r["alert_event_id"] for r in email_rows} == set(events)
    assert {r["status"] for r in email_rows} == {"pending"}

    # The burst window closes: one message carries them all.
    await _poll(rdb, now + timedelta(seconds=61))
    assert len(env.to(email)) == 1
    assert await _receipts(events) == dict.fromkeys(events, 1)
    assert {r["status"] for r in await _ledger(events, "email")} == {"sent"}

    # Three more polls, and the legacy notifier called on its own (as the vote
    # ingester calls it): nothing is sent again.
    for seconds in (120, 900, 3600):
        await _poll(rdb, now + timedelta(seconds=seconds))
    await notifier.dispatch_pending_alerts(rdb)
    assert len(env.to(email)) == 1
    assert await _receipts(events) == dict.fromkeys(events, 1)
    assert await _receipts(in_app_only) == {}
    assert {r["channel"] for r in await _ledger(in_app_only)} <= {"in_app"}


@pytest.mark.asyncio
async def test_flag_on_policy_routed_types_stay_with_the_router_only(rdb, env):
    """`new_bill_filed` and `watchlist_bill_added` were never the legacy
    notifier's. A legacy map that names them changes nothing."""
    env.set(alert_router_enabled=True)
    uid, _clerk, email = await _user(
        {"new_bill_filed": "immediate", "watchlist_bill_added": "immediate"}
    )
    await _policy_row(uid, None, {"new_bills": {"email": "immediate", "in_app": "immediate"}})
    now = datetime.now(UTC)
    await _poll(rdb, now)
    filed = await _event("new_bill_filed", tenant_key="broadcast:new_bills")
    added = await _event("watchlist_bill_added", user_id=uid)  # no list behind it

    await _poll(rdb, now)
    assert env.to(email) == []
    await _poll(rdb, now + timedelta(seconds=61))
    await notifier.dispatch_pending_alerts(rdb)
    assert len(env.to(email)) == 1
    assert (await _receipts([filed, added])) == {filed: 1}


@pytest.mark.asyncio
async def test_a_service_without_the_flag_still_honors_the_window(rdb, env):
    """The vote ingester has its own environment. Its legacy notifier call reads
    the window from the database, so it never mails a router-owned event, and
    it routes the event itself instead of leaving it for the next poll."""
    uid, _clerk, email = await _user(ALL_IMMEDIATE)
    env.set(alert_router_enabled=False)  # this process never set the flag

    # No window: the router does nothing here, the legacy notifier delivers.
    before = await _event("vote_recorded", user_id=uid)
    assert await nr.run_router_if_owned(rdb) is None
    await notifier.dispatch_pending_alerts(rdb)
    assert len(env.to(email)) == 1
    assert await _ledger([before]) == []

    # The ArkLeg ingester opens a window. The same code, still without the flag.
    await cutover.sync_router_window(rdb, enabled=True)
    now = datetime.now(UTC)
    event = await _event("vote_recorded", user_id=uid)
    await notifier.dispatch_pending_alerts(rdb)
    assert len(env.to(email)) == 1, "the legacy notifier left the in-window event alone"
    assert await _receipts([event]) == {}

    assert await nr.run_router_if_owned(rdb, now) is not None
    await nr.run_router_if_owned(rdb, now + timedelta(seconds=61))
    await notifier.dispatch_pending_alerts(rdb)
    assert len(env.to(email)) == 2
    assert await _receipts([before, event]) == {before: 1, event: 1}


@pytest.mark.asyncio
async def test_flag_on_without_a_window_routes_nothing_and_legacy_delivers(rdb, env):
    """The flag alone moves nothing. Until a window is open the legacy notifier
    owns every event and a full router pass finds none to route."""
    env.set(alert_router_enabled=True)
    uid, _clerk, email = await _user(ALL_IMMEDIATE)
    event = await _event(user_id=uid)
    await nr.run_notification_router(rdb, datetime.now(UTC))
    assert await _ledger([event]) == []
    await notifier.dispatch_pending_alerts(rdb)
    await nr.run_notification_router(rdb, datetime.now(UTC) + timedelta(seconds=61))
    assert len(env.to(email)) == 1
    assert await _ledger([event]) == []


# ── 2. Personal-scoped events for an organization member ──────────────────


def _voice(
    tenant_key: str | None,
    *,
    org: dict | None = None,
    member: dict | None = None,
    quiet: dict | None = None,
    saved: datetime | None = None,
) -> WorkspaceVoice:
    doc = None
    if member is not None or quiet is not None:
        doc = {"rules": _cells(member or {}), "digest_schedule": None}
        if quiet is not None:
            doc["digest_schedule"] = {**SYSTEM_DEFAULT_SCHEDULE, "quiet_hours": quiet}
    return WorkspaceVoice(tenant_key, resolve_alert_policy(org, doc, ConsentState()), saved)


def _legacy_voice(cadences: dict) -> WorkspaceVoice:
    """The personal workspace of an account with no policy row: the legacy map."""
    from legtrack_platform.alert_policy import legacy_email_rules

    doc = {"rules": legacy_email_rules(cadences), "digest_schedule": None}
    return WorkspaceVoice(None, resolve_alert_policy(None, doc, ConsentState()), None)


T0 = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)


def test_no_organization_means_the_personal_policy_unchanged():
    personal = _legacy_voice({"document_revised": "immediate"})
    policy, also_quiet = resolve_personal_scoped_policy(personal, [])
    assert policy is personal.policy
    assert also_quiet == ()


def test_settings_saved_in_the_organization_govern_personal_events():
    """The reported case: Daily Brief and quiet hours saved inside the
    organization, an older all-immediate legacy map, no personal policy row."""
    personal = _legacy_voice(ALL_IMMEDIATE)
    org = _voice(
        "org:org_qa_router_a",
        member={"documents": {"email": "off"}, "hearings": {"email": "immediate"}},
        quiet=QUIET,
        saved=T0,
    )
    policy, _also = resolve_personal_scoped_policy(personal, [org])
    assert policy.cell("documents", "email").cadence == "off"
    assert not policy.cell("documents", "email").deliverable
    assert policy.cell("hearings", "email").cadence == "immediate"
    assert policy.digest_schedule["quiet_hours"] == QUIET


def test_the_most_recently_saved_workspace_wins_either_way():
    older, newer = T0, T0 + timedelta(days=3)
    org_rules = {"bill_moves": {"email": "digest"}}
    mine_rules = {"bill_moves": {"email": "immediate"}}
    # Saved in the organization last: the organization row wins.
    policy, _ = resolve_personal_scoped_policy(
        _voice(None, member=mine_rules, saved=older),
        [_voice("org:org_qa_router_a", member=org_rules, saved=newer)],
    )
    assert policy.cell("bill_moves", "email").cadence == "digest"
    # Saved in the personal workspace last: an explicit personal choice wins.
    policy, _ = resolve_personal_scoped_policy(
        _voice(None, member=mine_rules, saved=newer),
        [_voice("org:org_qa_router_a", member=org_rules, saved=older)],
    )
    assert policy.cell("bill_moves", "email").cadence == "immediate"
    # A tie goes to the personal workspace, then to the lowest organization key.
    policy, _ = resolve_personal_scoped_policy(
        _voice(None, member=mine_rules, saved=older),
        [_voice("org:org_qa_router_a", member=org_rules, saved=older)],
    )
    assert policy.cell("bill_moves", "email").cadence == "immediate"


def test_an_organization_lock_always_caps_and_never_amplifies():
    locked_off = {"hearings": {"email": {"cadence": "off", "locked": True}}}
    locked_now = {"documents": {"email": {"cadence": "immediate", "locked": True}}}
    personal = _voice(
        None,
        member={"hearings": {"email": "immediate"}, "documents": {"email": "off"}},
        saved=T0 + timedelta(days=9),  # the most recent save by far
    )
    policy, _ = resolve_personal_scoped_policy(
        personal,
        [_voice("org:org_qa_router_a", org={"rules": {**locked_off, **locked_now}})],
    )
    hearings = policy.cell("hearings", "email")
    assert (hearings.cadence, hearings.locked, hearings.source) == ("off", True, "org_locked")
    # A lock to `immediate` does not turn on a personal alert someone has off.
    assert policy.cell("documents", "email").cadence == "off"


def test_no_row_anywhere_is_the_quietest_default_capped_by_the_legacy_map():
    session_live = {
        "rules": {
            "hearings": {"email": {"cadence": "immediate", "locked": False}},
            "bill_moves": {"email": {"cadence": "immediate", "locked": False}},
            "team": {"push": {"cadence": "immediate", "locked": False}},
        }
    }
    # The legacy map: hearings off, bill movement immediate.
    personal = _legacy_voice({"status_changed": "immediate"})
    policy, _ = resolve_personal_scoped_policy(
        personal,
        [
            _voice("org:org_qa_router_b", org=session_live),
            _voice("org:org_qa_router_a"),  # no organization policy: Daily Brief
        ],
    )
    # Quietest of the two organizations (digest), and no louder than the map.
    assert policy.cell("bill_moves", "email").cadence == "digest"
    # The organizations default hearings to immediate; the map has them off.
    assert policy.cell("hearings", "email").cadence == "off"
    # The map says nothing about push or about team alerts: no cap there.
    assert policy.cell("team", "push").cadence == "off"  # the quietest organization
    assert policy.cell("team", "email").cadence == "immediate"


def test_many_organizations_are_deterministic_and_every_quiet_window_holds():
    a = _voice(
        "org:org_qa_router_a",
        member={"bill_moves": {"email": "immediate"}},
        quiet={"enabled": True, "start": "21:00", "end": "07:00"},
        saved=T0,
    )
    b = _voice(
        "org:org_qa_router_b",
        org={"rules": {"documents": {"email": {"cadence": "off", "locked": True}}}},
        member={"bill_moves": {"email": "digest"}, "documents": {"email": "immediate"}},
        quiet={"enabled": True, "start": "22:00", "end": "08:00"},
        saved=T0 + timedelta(hours=1),
    )
    personal = _legacy_voice(ALL_IMMEDIATE)
    first = resolve_personal_scoped_policy(personal, [a, b])
    second = resolve_personal_scoped_policy(personal, [b, a])  # the order given is irrelevant
    assert first[0].to_dict() == second[0].to_dict()
    assert first[1] == second[1]
    policy, also_quiet = first
    assert policy.cell("bill_moves", "email").cadence == "digest"  # b was saved last
    assert policy.cell("documents", "email").cadence == "off"  # b's lock
    assert policy.digest_schedule["quiet_hours"]["start"] == "22:00"
    assert [s["quiet_hours"]["start"] for s in also_quiet] == ["21:00"]
    # 00:17 Central: held by both windows, released when the later one ends.
    midnight = datetime(2026, 12, 2, 0, 17, tzinfo=CT).astimezone(UTC)
    when, tag = scheduled_for(
        "immediate", "email", policy.digest_schedule, midnight, also_quiet=also_quiet
    )
    assert when == datetime(2026, 12, 2, 8, 0, tzinfo=CT).astimezone(UTC)
    assert tag.startswith("quiet:")


def test_quiet_hours_are_read_on_the_schedule_timezone_in_both_seasons():
    schedule = {**SYSTEM_DEFAULT_SCHEDULE, "quiet_hours": QUIET}
    for day in (datetime(2026, 1, 15, tzinfo=CT), datetime(2026, 7, 15, tzinfo=CT)):
        at = day.replace(hour=0, minute=17)  # CST in January, CDT in July
        when, tag = scheduled_for("immediate", "email", schedule, at.astimezone(UTC))
        assert when == day.replace(hour=7).astimezone(UTC), day
        assert tag.startswith("quiet:")
        # In-app is never held.
        assert scheduled_for("immediate", "in_app", schedule, at.astimezone(UTC))[1] == "now"
    eastern = {**schedule, "timezone": "America/New_York"}
    at = datetime(2026, 1, 15, 20, 30, tzinfo=CT)  # 21:30 Eastern: quiet there
    assert quiet_release_all([schedule], at.astimezone(UTC)) is None
    assert quiet_release_all([eastern], at.astimezone(UTC)) == datetime(
        2026, 1, 16, 7, 0, tzinfo=ZoneInfo("America/New_York")
    ).astimezone(UTC)


def test_nothing_external_is_scheduled_inside_quiet_hours():
    schedule = {**SYSTEM_DEFAULT_SCHEDULE, "quiet_hours": QUIET}
    release = datetime(2026, 12, 2, 7, 0, tzinfo=CT).astimezone(UTC)
    # A burst window that would close just inside quiet hours waits them out.
    edge = datetime(2026, 12, 1, 20, 59, 30, tzinfo=CT).astimezone(UTC)
    assert scheduled_for("immediate", "email", schedule, edge) == (
        release,
        f"quiet:{release.isoformat()}",
    )
    # Well before quiet hours it is an ordinary burst.
    early = datetime(2026, 12, 1, 20, 0, tzinfo=CT).astimezone(UTC)
    assert scheduled_for("immediate", "email", schedule, early)[1] == "burst"
    # An hourly digest overnight is not sent overnight.
    hourly = {**schedule, "frequency": "hourly", "times": []}
    late = datetime(2026, 12, 1, 23, 10, tzinfo=CT).astimezone(UTC)
    when, tag = scheduled_for("digest", "email", hourly, late)
    assert when == release and tag == f"digest:{release.isoformat()}"
    # A digest slot outside quiet hours is untouched.
    when, _tag = scheduled_for("digest", "email", schedule, late)
    assert when == next_digest_at(schedule, late)
    # With quiet hours off nothing moves.
    assert quiet_release_all([SYSTEM_DEFAULT_SCHEDULE], late) is None


DAILY_BRIEF = PRESETS["daily_brief"]


@pytest.mark.asyncio
async def test_midnight_document_revised_for_a_daily_brief_member_sends_nothing(rdb, env):
    """The observed failure. A member chose Daily Brief (documents email off)
    and quiet hours inside the organization; a committee they follow re-posted
    a document at 00:17 Central. The event has no tenant and they have no
    personal policy row. Nothing is mailed, at midnight or later."""
    env.set(alert_router_enabled=True)
    org = _org()
    uid, clerk, email = await _user(ALL_IMMEDIATE)  # the older all-immediate map
    await _member(org, clerk)
    await _policy_row(uid, org, DAILY_BRIEF, quiet=QUIET)
    committee = await _committee()
    await cutover.sync_router_window(rdb)

    midnight = _next_ct(0, 17)
    revised = await _event("document_revised", user_id=uid, committee=committee)
    hearing = await _event("hearing_scheduled", user_id=uid, committee=committee)
    await _poll(rdb, midnight)

    # Documents are off by email: no email row at all, only the in-app one.
    assert [r["channel"] for r in await _ledger([revised])] == ["in_app"]
    # Hearings are immediate in Daily Brief, so that one is held to 07:00 Central.
    (held,) = await _ledger([hearing], "email")
    release = midnight.astimezone(CT).replace(hour=7, minute=0).astimezone(UTC)
    assert held["scheduled_for"] == release
    assert held["batch_key"].endswith(f"quiet:{release.isoformat()}")
    assert held["tenant_key"] is None, "the row stays personal: no organization owns it"

    for later in (midnight + timedelta(minutes=2), release - timedelta(minutes=1)):
        await _poll(rdb, later)
        assert env.to(email) == [], later
    await _poll(rdb, release)
    assert len(env.to(email)) == 1
    assert await _receipts([revised, hearing]) == {hearing: 1}


@pytest.mark.asyncio
async def test_a_batch_that_falls_due_inside_quiet_hours_is_held_at_send_time(rdb, env):
    """Routing schedules around quiet hours, but a batch is sent by the first
    poll after it is due. A burst due at 20:50 that the 21:05 poll picks up is
    put back until quiet hours end."""
    env.set(alert_router_enabled=True)
    org = _org()
    uid, clerk, email = await _user(ALL_IMMEDIATE)
    await _member(org, clerk)
    await _policy_row(uid, org, {"hearings": {"email": "immediate"}}, quiet=QUIET)
    await cutover.sync_router_window(rdb)
    routed_at = _next_ct(20, 49)
    event = await _event("hearing_scheduled", user_id=uid)
    await nr.route_pending_events(rdb, routed_at)
    (row,) = await _ledger([event], "email")
    assert row["scheduled_for"] == routed_at + timedelta(seconds=60)
    assert "|burst:" in row["batch_key"]

    late_poll = routed_at + timedelta(minutes=16)  # 21:05 Central
    out = await nr.EmailAdapter().drain(rdb, late_poll)
    assert (out.held, out.messages) == (1, 0)
    assert env.to(email) == []
    (row,) = await _ledger([event], "email")
    release = late_poll.astimezone(CT).replace(hour=7, minute=0) + timedelta(days=1)
    assert row["status"] == "pending"
    assert row["scheduled_for"] == release.astimezone(UTC)
    assert "|quiet:" in row["batch_key"]

    out = await nr.EmailAdapter().drain(rdb, release.astimezone(UTC))
    assert out.messages == 1 and len(env.to(email)) == 1


@pytest.mark.asyncio
async def test_only_an_active_membership_gives_an_organization_a_say(rdb, env):
    """Tenant safety. A policy row left in an organization someone no longer
    belongs to, an outside reviewer's row, a walled-off member, and another
    organization's lock: none of them touch a personal event."""
    env.set(alert_router_enabled=True)
    await cutover.sync_router_window(rdb)
    now = datetime.now(UTC)
    off = {"bill_moves": {"email": "off"}}

    # Left the organization: the row is still there, the membership is not.
    left_org = _org()
    gone, _c, gone_email = await _user(ALL_IMMEDIATE)
    await _policy_row(gone, left_org, off, quiet=QUIET)
    # An outside reviewer is not a member.
    review_org = _org()
    reviewer, reviewer_clerk, reviewer_email = await _user(ALL_IMMEDIATE)
    await _member(review_org, reviewer_clerk, "outside_reviewer")
    await _policy_row(reviewer, review_org, off)
    # Walled off by the organization.
    wall_org = _org()
    walled, walled_clerk, walled_email = await _user(ALL_IMMEDIATE)
    await _member(wall_org, walled_clerk)
    await _policy_row(walled, wall_org, off)
    await _q(
        "INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id) VALUES ($1, $2)",
        wall_org[4:],
        walled_clerk,
    )
    # An organization that locks bill movement off, and that none of them is in.
    other_org = _org()
    await _org_policy(other_org, {"bill_moves": {"email": {"cadence": "off", "locked": True}}})
    # A real member of that organization, for contrast.
    member, member_clerk, member_email = await _user(ALL_IMMEDIATE)
    await _member(other_org, member_clerk)

    events = [await _event(user_id=u) for u in (gone, reviewer, walled, member)]
    await _poll(rdb, now)
    await _poll(rdb, now + timedelta(seconds=61))
    for address in (gone_email, reviewer_email, walled_email):
        assert len(env.to(address)) == 1, "the personal policy applied"
    assert env.to(member_email) == [], "the member's organization lock applied"
    assert await _receipts(events) == dict.fromkeys(events[:3], 1)


@pytest.mark.asyncio
async def test_member_of_two_organizations_personal_and_organization_events(rdb, env):
    """One person in two organizations. A personal event takes the row they
    saved last, both organizations' locks and both quiet windows. An
    organization's own event takes that organization's policy and nothing from
    the other."""
    env.set(alert_router_enabled=True)
    await cutover.sync_router_window(rdb)
    org_a, org_b = sorted((_org(), _org()))
    uid, clerk, email = await _user(ALL_IMMEDIATE)
    for org in (org_a, org_b):
        await _member(org, clerk)
        await _q(
            "INSERT INTO tenant_watch_settings (tenant_key, notify_clerk_user_ids) "
            "VALUES ($1, $2::jsonb)",
            org,
            json.dumps([clerk]),
        )
    saved = datetime.now(UTC) - timedelta(days=2)
    await _policy_row(uid, org_a, {"bill_moves": {"email": "immediate"}}, saved_at=saved)
    await _policy_row(
        uid,
        org_b,
        {"bill_moves": {"email": "digest"}, "hearings": {"email": "immediate"}},
        saved_at=saved + timedelta(days=1),
    )
    await _org_policy(org_a, {"hearings": {"email": {"cadence": "off", "locked": True}}})

    now = datetime.now(UTC)
    personal_move = await _event(user_id=uid)
    personal_hearing = await _event("hearing_scheduled", user_id=uid)
    a_move = await _event(tenant_key=org_a)
    b_move = await _event(tenant_key=org_b)
    b_hearing = await _event("hearing_scheduled", tenant_key=org_b)
    await _poll(rdb, now)

    def one(rows):
        (row,) = rows
        return row

    # Personal: organization B's row was saved last, so bill movement is a digest.
    assert one(await _ledger([personal_move], "email"))["cadence"] == "digest"
    # Personal: organization A locked hearings off. B's `immediate` does not lift it.
    assert await _ledger([personal_hearing], "email") == []
    # Organization A's event: A's policy (immediate). Not B's digest.
    row = one(await _ledger([a_move], "email"))
    assert (row["cadence"], row["tenant_key"]) == ("immediate", org_a)
    # Organization B's events: B's policy. A's lock on hearings is not B's.
    row = one(await _ledger([b_move], "email"))
    assert (row["cadence"], row["tenant_key"]) == ("digest", org_b)
    row = one(await _ledger([b_hearing], "email"))
    assert (row["cadence"], row["tenant_key"]) == ("immediate", org_b)

    await _poll(rdb, now + timedelta(seconds=61))
    assert len(env.to(email)) == 1, "the two immediate organization alerts, as one message"
    assert await _receipts([personal_hearing, a_move, b_hearing]) == {a_move: 1, b_hearing: 1}


# ── 3. The flip, over history ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_false_to_true_over_history_replays_nothing_and_doubles_nothing(rdb, env):
    env.set(alert_router_enabled=False)
    now = datetime.now(UTC)
    quick, _c1, quick_email = await _user(ALL_IMMEDIATE)
    # Off in the legacy map, immediate in the policy: exactly the account a
    # replay would flood. Fifty undispatched rows from the last two days.
    quiet_user, _c2, quiet_email = await _user({})
    await _policy_row(
        quiet_user, None, {cat: {"email": "immediate"} for cat in ("bill_moves", "hearings")}
    )
    # Daily in the legacy map, mid-window: its row is being held for a digest.
    daily, _c3, daily_email = await _user(
        {"status_changed": "daily"}, clocks={"daily": (now - timedelta(hours=1)).isoformat()}
    )

    # Already mailed by the legacy notifier: stamped, with its receipt.
    mailed = await _event(
        user_id=quick,
        created_at=now - timedelta(hours=2),
        dispatched_at=now - timedelta(hours=2),
    )
    (batch,) = await _q(
        "INSERT INTO alert_email_batches (recipient, subject, html_body, text_body, sent_at) "
        "VALUES ($1, 's', 'h', 't', now()) RETURNING id",
        quick_email,
    )
    await _q(
        "INSERT INTO alert_email_receipts (event_id, recipient, batch_id) VALUES ($1, $2, $3)",
        mailed,
        quick_email,
        batch["id"],
    )
    # Stamped by the legacy notifier with no mail (retired): no receipt.
    retired = await _event(
        user_id=quiet_user,
        created_at=now - timedelta(hours=5),
        dispatched_at=now - timedelta(hours=4),
    )
    stale = [
        await _event(
            "hearing_scheduled" if i % 2 else "status_changed",
            user_id=quiet_user,
            created_at=now - timedelta(minutes=55 * (i + 1)),
        )
        for i in range(50)
    ]
    ancient = await _event(user_id=quick, created_at=now - timedelta(hours=60))
    held = await _event(user_id=daily, created_at=now - timedelta(hours=3))
    in_flight = await _event(user_id=quick, created_at=now - timedelta(seconds=20))
    history = [mailed, retired, *stale, ancient, held, in_flight]

    # ── The flip. The very first poll with the flag on.
    env.set(alert_router_enabled=True)
    await _poll(rdb, now)
    (window,) = await _windows()
    newest = await _q(
        "SELECT max(created_at) AS at FROM alert_events WHERE id = ANY($1::uuid[])", history
    )
    assert window["started_at"] > newest[0]["at"], "the window starts after all history"
    # The legacy notifier finished the one event it had in flight. Nothing else.
    assert len(env.to(quick_email)) == 1
    assert env.to(quiet_email) == [] and env.to(daily_email) == []
    assert await _ledger(history) == [], "the router routed no history at all"

    for seconds in (61, 900, 3600):
        await _poll(rdb, now + timedelta(seconds=seconds))
    assert len(env.mail) == len(env.to(quick_email)) == 1
    assert await _ledger(history) == []
    assert await _receipts(history) == {mailed: 1, in_flight: 1}

    # ── Fresh events after the flip route cleanly through the policy.
    later = now + timedelta(hours=2)
    fresh_quick = await _event(user_id=quick)
    fresh_quiet = await _event(user_id=quiet_user)
    fresh_daily = await _event(user_id=daily)
    await _poll(rdb, later)
    assert len(env.mail) == 1, "bursts are not due yet, and the legacy notifier sent none"
    await _poll(rdb, later + timedelta(seconds=61))
    assert len(env.to(quick_email)) == 2 and len(env.to(quiet_email)) == 1
    (digest_row,) = await _ledger([fresh_daily], "email")
    slot = next_digest_at(SYSTEM_DEFAULT_SCHEDULE, later)
    assert (digest_row["cadence"], digest_row["status"]) == ("digest", "pending")
    assert digest_row["scheduled_for"] == slot

    # ── Digest safety. The legacy digest that was being held comes due: it
    # carries the pre-cutover event only. The router's digest carries the new
    # one only. Neither is sent twice.
    await _q(
        "UPDATE users SET email_digest_clocks = $2::jsonb WHERE id = $1",
        daily,
        json.dumps({"daily": (now - timedelta(hours=25)).isoformat()}),
    )
    await _poll(rdb, later + timedelta(seconds=120))
    assert len(env.to(daily_email)) == 1
    assert await _receipts([held, fresh_daily]) == {held: 1}
    await _poll(rdb, slot)
    assert len(env.to(daily_email)) == 2
    await _poll(rdb, slot + timedelta(minutes=15))
    await notifier.dispatch_pending_alerts(rdb)

    everything = [*history, fresh_quick, fresh_quiet, fresh_daily]
    assert await _receipts(everything) == dict.fromkeys(
        [mailed, in_flight, held, fresh_quick, fresh_quiet, fresh_daily], 1
    )
    assert (len(env.to(quick_email)), len(env.to(quiet_email)), len(env.to(daily_email))) == (
        2,
        1,
        2,
    )
    assert len(env.mail) == 5
    assert await _ledger([*stale, retired, mailed, ancient]) == []


@pytest.mark.asyncio
async def test_rows_the_legacy_notifier_touched_are_never_routed_even_in_a_window(rdb, env):
    """Belt and braces under the window: a stamped row, and a row that holds a
    receipt, are not the router's whatever their `created_at` says."""
    env.set(alert_router_enabled=True)
    await cutover.sync_router_window(rdb)
    uid, _clerk, email = await _user(ALL_IMMEDIATE)
    now = datetime.now(UTC)
    stamped = await _event(user_id=uid, dispatched_at=now)
    receipted = await _event(user_id=uid)
    (batch,) = await _q(
        "INSERT INTO alert_email_batches (recipient, subject, html_body, text_body, sent_at) "
        "VALUES ($1, 's', 'h', 't', now()) RETURNING id",
        email,
    )
    await _q(
        "INSERT INTO alert_email_receipts (event_id, recipient, batch_id) VALUES ($1, $2, $3)",
        receipted,
        email,
        batch["id"],
    )
    fresh = await _event(user_id=uid)
    await _poll(rdb, now)
    await _poll(rdb, now + timedelta(seconds=61))
    assert await _ledger([stamped, receipted]) == []
    assert len(env.to(email)) == 1
    assert await _receipts([stamped, receipted, fresh]) == {receipted: 1, fresh: 1}


@pytest.mark.asyncio
async def test_rollback_hands_back_what_was_not_routed_and_sends_nothing_twice(rdb, env):
    env.set(alert_router_enabled=True)
    quick, _c1, quick_email = await _user(ALL_IMMEDIATE)
    daily, _c2, daily_email = await _user(
        {"status_changed": "daily"},
        clocks={"daily": (datetime.now(UTC) - timedelta(hours=30)).isoformat()},
    )
    now = datetime.now(UTC)
    await _poll(rdb, now)
    sent_by_router = await _event(user_id=quick)
    queued_digest = await _event(user_id=daily)
    await _poll(rdb, now)
    await _poll(rdb, now + timedelta(seconds=61))
    assert len(env.to(quick_email)) == 1 and env.to(daily_email) == []
    not_routed_yet = await _event(user_id=quick)

    # ── Rollback: the flag goes off.
    env.set(alert_router_enabled=False)
    await _poll(rdb, now + timedelta(seconds=120))
    (window,) = await _windows()
    created = await _q("SELECT created_at FROM alert_events WHERE id = $1", not_routed_yet)
    assert window["ended_at"] <= created[0]["created_at"], "the window ends at or before the handback"
    # The legacy notifier took the handed-back event in the same poll.
    assert len(env.to(quick_email)) == 2
    assert await _ledger([not_routed_yet]) == []
    # What the router had queued is stopped, not left to go out later.
    (row,) = await _ledger([queued_digest], "email")
    assert (row["status"], row["last_error"]) == ("suppressed", cutover.REASON_WINDOW_CLOSED)
    # The legacy digest is due for that account, and still does not pick the
    # router's event up: the ledger holds it.
    for seconds in (180, 1200):
        await _poll(rdb, now + timedelta(seconds=seconds))
    await _poll(rdb, next_digest_at(SYSTEM_DEFAULT_SCHEDULE, now))
    assert env.to(daily_email) == []
    assert len(env.to(quick_email)) == 2

    # Legacy behavior is back for everything new.
    after = await _event(user_id=quick)
    await _poll(rdb, now + timedelta(seconds=1300))
    assert len(env.to(quick_email)) == 3
    assert await _ledger([after]) == []

    # ── On again: a new window, after the old one. Nothing from before is
    # released or replayed.
    env.set(alert_router_enabled=True)
    again = datetime.now(UTC)
    await _poll(rdb, again)
    first, second = await _windows()
    assert first["ended_at"] is not None and second["ended_at"] is None
    assert second["started_at"] >= first["ended_at"]
    await _poll(rdb, again + timedelta(seconds=61))
    await _poll(rdb, next_digest_at(SYSTEM_DEFAULT_SCHEDULE, again))
    assert len(env.to(quick_email)) == 3 and env.to(daily_email) == []
    (row,) = await _ledger([queued_digest], "email")
    assert row["status"] == "suppressed"

    final = await _event(user_id=quick)
    await _poll(rdb, again + timedelta(seconds=120))
    await _poll(rdb, again + timedelta(seconds=200))
    assert len(env.to(quick_email)) == 4
    everything = [sent_by_router, queued_digest, not_routed_yet, after, final]
    assert await _receipts(everything) == dict.fromkeys(
        [sent_by_router, not_routed_yet, after, final], 1
    )


@pytest.mark.asyncio
async def test_cutover_after_names_a_start_and_a_bad_value_opens_nothing(rdb, env):
    uid, _clerk, email = await _user(ALL_IMMEDIATE)

    # Unreadable: no window, logged, and the legacy notifier keeps delivering.
    env.set(alert_router_enabled=True, alert_router_cutover_after="tomorrow at nine")
    with pytest.raises(cutover.CutoverConfigError):
        await cutover.sync_router_window(rdb)
    await rdb.rollback()
    with pytest.raises(cutover.CutoverConfigError):
        cutover.parse_cutover_after("2026-12-17T09:00:00")  # no offset: refused, not guessed
    first = await _event(user_id=uid)
    await _poll(rdb)
    assert await _windows() == []
    assert len(env.to(email)) == 1 and await _ledger([first]) == []

    # A future instant: the window is open but owns nothing until then.
    future = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=6)
    env.set(alert_router_cutover_after=future.isoformat().replace("+00:00", "Z"))
    second = await _event(user_id=uid)
    await _poll(rdb)
    (window,) = await _windows()
    assert window["started_at"] == future and window["ended_at"] is None
    assert len(env.to(email)) == 2 and await _ledger([second]) == []

    # Turned off before it ever started: an empty window, and nothing changed.
    env.set(alert_router_enabled=False)
    await _poll(rdb)
    (window,) = await _windows()
    assert window["ended_at"] == window["started_at"] == future

    # An instant in the past never reaches back: the window starts now.
    await _q("DELETE FROM alert_router_windows")
    past = datetime.now(UTC) - timedelta(days=3)
    env.set(alert_router_enabled=True, alert_router_cutover_after=past.isoformat())
    before = await _event(user_id=uid)
    await _poll(rdb)
    (window,) = await _windows()
    assert window["started_at"] > past + timedelta(days=2)
    assert len(env.to(email)) == 3 and await _ledger([before]) == []


# ── 4. Parity with who the legacy notifier mails ──────────────────────────


@pytest.mark.asyncio
async def test_notify_list_addresses_and_mutes_match_the_legacy_notifier(rdb, env):
    """An organization's notify list: two members and two bare addresses (one
    of them a member's own address, listed twice). One member muted the bill."""
    env.set(alert_router_enabled=True)
    await cutover.sync_router_window(rdb)
    org = _org()
    member, member_clerk, member_email = await _user(ALL_IMMEDIATE)
    muter, muter_clerk, muter_email = await _user(ALL_IMMEDIATE)
    outside = f"qa-outside-{uuid.uuid4().hex[:10]}@example.com"
    _MADE["emails"].append(outside)
    immediate = {"bill_moves": {"email": "immediate"}}
    for uid, clerk in ((member, member_clerk), (muter, muter_clerk)):
        await _member(org, clerk)
        await _policy_row(uid, org, immediate)
    await _q(
        "INSERT INTO tenant_watch_settings (tenant_key, notify_clerk_user_ids, notify_emails) "
        "VALUES ($1, $2::jsonb, $3::jsonb)",
        org,
        json.dumps([member_clerk, muter_clerk]),
        json.dumps([outside.upper(), member_email]),
    )
    bill = await _bill()
    key = await _q(
        "SELECT s.code || ':' || b.bill_id AS k FROM bills b JOIN sessions s "
        "ON s.id = b.session_id WHERE b.id = $1",
        bill,
    )
    await _q(
        "INSERT INTO org_bill_alert_mutes (tenant_key, user_id, bill_key) VALUES ($1, $2, $3)",
        org,
        muter_clerk,
        key[0]["k"],
    )
    now = datetime.now(UTC)
    event = await _event(tenant_key=org, bill=bill)
    await _poll(rdb, now)
    rows = await _ledger([event], "email")
    # The member once (not again for their listed address), the bare address
    # once, the muting member not at all.
    assert sorted(r["idempotency_key"].split(":", 1)[1] for r in rows) == sorted(
        [f"user:{member}:email", f"addr:{outside}:email"]
    )
    assert [r["channel"] for r in await _ledger([event]) if r["user_id"] == muter] == ["in_app"]

    await _poll(rdb, now + timedelta(seconds=61))
    await notifier.dispatch_pending_alerts(rdb)
    assert len(env.to(member_email)) == 1 and len(env.to(outside)) == 1
    assert env.to(muter_email) == []
    assert await _receipts([event]) == {event: 2}


@pytest.mark.asyncio
async def test_an_integration_tenant_and_a_weekly_notify_list(rdb, env):
    """A tenant key that names no organization or person, on a weekly cadence:
    its bare address gets a digest, as the legacy notifier would send one."""
    env.set(alert_router_enabled=True)
    await cutover.sync_router_window(rdb)
    tenant = f"qa_router_tenant_{uuid.uuid4().hex[:10]}"
    _MADE["tenants"].append(tenant)
    address = f"qa-list-{uuid.uuid4().hex[:10]}@example.com"
    _MADE["emails"].append(address)
    await _q(
        "INSERT INTO tenant_watch_settings (tenant_key, notify_emails, notify_cadence, "
        "notify_event_types) VALUES ($1, $2::jsonb, 'weekly', $3::jsonb)",
        tenant,
        json.dumps([address]),
        json.dumps(["status_changed"]),
    )
    now = datetime.now(UTC)
    wanted = await _event(tenant_key=tenant)
    filtered = await _event("vote_recorded", tenant_key=tenant)  # not on the allowlist
    await _poll(rdb, now)
    (row,) = await _ledger([wanted], "email")
    weekly = {**SYSTEM_DEFAULT_SCHEDULE, "frequency": "weekly"}
    assert (row["cadence"], row["scheduled_for"]) == ("digest", next_digest_at(weekly, now))
    assert await _ledger([filtered], "email") == []
    await _poll(rdb, now + timedelta(seconds=61))
    assert env.to(address) == []
    await _poll(rdb, next_digest_at(weekly, now))
    assert len(env.to(address)) == 1
    assert await _receipts([wanted, filtered]) == {wanted: 1}


@pytest.mark.asyncio
async def test_alert_email_only_to_is_honored_by_the_router(rdb, env):
    listed_user, _c1, listed = await _user(ALL_IMMEDIATE)
    other_user, _c2, other = await _user(ALL_IMMEDIATE)
    env.set(alert_router_enabled=True, alert_email_only_to=f" {listed.upper()} ")
    await cutover.sync_router_window(rdb)
    now = datetime.now(UTC)
    events = [await _event(user_id=listed_user), await _event(user_id=other_user)]
    await _poll(rdb, now)
    await _poll(rdb, now + timedelta(seconds=61))
    await _poll(rdb, now + timedelta(seconds=900))
    assert len(env.to(listed)) == 1 and env.to(other) == []
    (row,) = await _ledger([events[1]], "email")
    assert (row["status"], row["last_error"]) == ("suppressed", nr.REASON_NOT_ALLOWLISTED)
    assert await _receipts(events) == {events[0]: 1}


def test_every_cell_of_the_combined_policy_is_filled():
    """The combined policy is a whole policy: every category and channel."""
    policy, _ = resolve_personal_scoped_policy(
        _legacy_voice({}), [_voice("org:org_qa_router_a", member=DAILY_BRIEF, saved=T0)]
    )
    assert set(policy.rules) == set(CATEGORY_KEYS)
    for category in CATEGORY_KEYS:
        assert set(policy.rules[category]) == set(CHANNEL_KEYS)



@pytest.mark.asyncio
async def test_close_window_margin_hands_back_uncommitted_concurrent_insert(rdb, env):
    """P1-1: an uncommitted insert whose transaction started before window close is not orphaned."""
    env.set(alert_router_enabled=True)
    uid, _cid, email = await _user(ALL_IMMEDIATE)
    bill = await _bill()
    now = datetime.now(UTC)
    await _poll(rdb, now)
    (window,) = await _windows()
    # Backdate window start so the 15-minute close margin lands strictly inside the window.
    await _q(
        "UPDATE alert_router_windows SET started_at = now() - interval '1 hour' WHERE id = $1",
        window["id"],
    )

    # Start a concurrent transaction that inserts a vote_recorded event BEFORE window close,
    # but does not commit until AFTER sync_router_window closes the window.
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        tr = conn.transaction()
        await tr.start()
        concurrent_id = await conn.fetchval(
            """
            INSERT INTO alert_events
                (user_id, tenant_key, bill_id, event_type, payload, created_at)
            VALUES ($1, NULL, $2, 'vote_recorded', '{}'::jsonb, now())
            RETURNING id
            """,
            uid,
            bill,
        )
        _MADE["events"].append(concurrent_id)
        env.set(alert_router_enabled=False)
        await cutover.sync_router_window(rdb, enabled=False)
        await tr.commit()
    finally:
        await conn.close()

    # The concurrent event must be owned and delivered by legacy, never stranded.
    await _poll(rdb, datetime.now(UTC) + timedelta(seconds=10))
    assert len(env.to(email)) == 1
    assert await _ledger([concurrent_id]) == []


@pytest.mark.asyncio
async def test_admin_authored_org_policy_does_not_hijack_personal_alerts(rdb, env):
    """P1-2: an org admin edit on a member row never overrides personal alert cadences via Rule 1."""
    env.set(alert_router_enabled=True)
    member_id, member_cid, member_email = await _user(
        {"document_revised": "off", "status_changed": "immediate"}
    )
    admin_id, _admin_cid, _admin_email = await _user(ALL_IMMEDIATE)
    org_tk = _org()
    await _member(org_tk, member_cid, role="editor")

    # Org admin writes the member's org row (updated_by = admin_id != member_id), setting
    # documents email to immediate and locking bill_moves email off.
    await _q(
        """
        INSERT INTO user_alert_policies
            (user_id, tenant_key, rules, digest_schedule, updated_by, updated_at)
        VALUES ($1, $2, $3::jsonb, NULL, $4, now())
        """,
        member_id,
        org_tk,
        json.dumps(
            {
                "documents": {
                    "email": {"cadence": "immediate", "set_by": "admin", "locked_by_admin": False}
                },
                "bill_moves": {
                    "email": {"cadence": "off", "set_by": "admin", "locked_by_admin": True}
                },
            }
        ),
        admin_id,
    )

    now = datetime.now(UTC)
    await _poll(rdb, now)
    doc_ev = await _event("document_revised", user_id=member_id, tenant_key=None)
    move_ev = await _event("status_changed", user_id=member_id, tenant_key=None)
    await _poll(rdb, now)
    await _poll(rdb, now + timedelta(seconds=61))

    # Neither event emails: documents stayed off via member's legacy personal cap (admin row did not
    # hijack Rule 1), and bill_moves was quietened by the admin's lock via Rule 3.
    assert env.to(member_email) == []
    assert await _ledger([doc_ev], "email") == []
    assert await _ledger([move_ev], "email") == []
    assert await _ledger([doc_ev], "in_app")
    assert await _ledger([move_ev], "in_app")

    # Once the member saves their OWN org row (updated_by = member_id), Rule 1 takes effect.
    await _q(
        """
        UPDATE user_alert_policies
           SET rules = $1::jsonb, updated_by = $2, updated_at = now()
         WHERE user_id = $2 AND tenant_key = $3
        """,
        json.dumps({"documents": {"email": {"cadence": "immediate", "set_by": "user"}}}),
        member_id,
        org_tk,
    )
    doc_ev2 = await _event("document_revised", user_id=member_id, tenant_key=None)
    await _poll(rdb, now + timedelta(seconds=70))
    await _poll(rdb, now + timedelta(seconds=135))
    assert len(env.to(member_email)) == 1
    assert [r["status"] for r in await _ledger([doc_ev2], "email")] == ["sent"]


@pytest.mark.asyncio
async def test_close_window_stamps_dispatched_at_for_pre_w108_rollback_safety(rdb, env):
    """P2 #2: closing a window stamps dispatched_at on router-handled events so pre-W108 rollback cannot replay."""
    env.set(alert_router_enabled=True)
    uid, _cid, email = await _user({"document_revised": "off"})
    now = datetime.now(UTC)
    await _poll(rdb, now)
    skipped_ev = await _event("document_revised", user_id=uid)
    await _poll(rdb, now)
    assert env.to(email) == []
    assert await _ledger([skipped_ev], "email") == []
    assert await _ledger([skipped_ev], "in_app")

    unrouted_ev = await _event("status_changed", user_id=uid)
    env.set(alert_router_enabled=False)
    await cutover.sync_router_window(rdb, enabled=False)

    rows = await _q(
        "SELECT id, dispatched_at FROM alert_events WHERE id = ANY($1::uuid[])",
        [skipped_ev, unrouted_ev],
    )
    by_id = {r["id"]: r["dispatched_at"] for r in rows}
    assert by_id[skipped_ev] is not None, "router-handled event stamped so pre-W108 rollback skips it"
    assert by_id[unrouted_ev] is None, "unrouted event stays open for legacy notifier"
