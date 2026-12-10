"""Cadence drain (story 3.3) — withhold a non-immediate subscriber from the
per-event passes, then drain everything they were owed into ONE digest when
their window elapses.

DB-backed, like test_notifier_policy: real users / tenants / alert_events, and
ground truth is which rows end up with `dispatched_at` set, which addresses
were mailed, and where the cadence clocks (`users.email_last_digest_at`,
`tenant_watch_settings.notify_last_digest_at`) ended up.

The clocks are BOOKKEEPING — they say *when* a subscriber was last mailed,
never *whether* a row was delivered. Every test below therefore asserts on
`dispatched_at` as well, because that is the delivery record.

Cadence leaks across tests: the retirement horizon widens to cover the longest
cadence in the whole database, so a weekly subscriber left behind by one test
would change the sweep's behaviour for every test after it. The autouse
fixture resets cadences before AND after each test in this module.
"""

import datetime
import json
import re
import types
import uuid

import asyncpg
import pytest
import pytest_asyncio

from legtrack_platform.email_subscribers import CADENCE_OFF
from legtrack_platform.workers import notifier
from tests.test_notifier_policy import (
    TEST_DB_DSN,
    _add_event,
    _create_user,
    _seed_bill,
)

# The digest subject is counts only now (specifics live in the preheader), and
# what these tests are about is the COUNT it promises: one email for N changes,
# not N emails. The exact wording is test_digest_renderer's business.
_PLAIN = re.compile(r"^(\d+) changes?$")
_IN_WINDOW = re.compile(r"^(\d+) in the next \d+ hours")
_OTHERS = re.compile(r"(\d+) other changes?$")
_TOPIC = re.compile(r"^(\d+) new filings? match")


def _claimed_items(subject: str) -> int:
    if re.match(r"[HS][A-Z]*\d+:", subject):
        return 1
    """How many distinct changes a digest subject claims."""
    for pattern in (_PLAIN, _TOPIC):
        match = pattern.match(subject)
        if match:
            return int(match.group(1))
    in_window = _IN_WINDOW.match(subject)
    assert in_window, f"unrecognised digest subject: {subject!r}"
    others = _OTHERS.search(subject)
    return int(in_window.group(1)) + (int(others.group(1)) if others else 0)


async def _reset_cadence() -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        # Empty the outbox too. These tests deliberately leave rows
        # undispatched (withheld, failed, narrowed out); left behind, the next
        # test's poll would mail them the moment the cadence reset above makes
        # their subscriber `immediate` again.
        await conn.execute(
            "UPDATE alert_events SET dispatched_at = now() WHERE dispatched_at IS NULL"
        )
        # Every non-immediate VALUE in the map, not one column: cadence is per
        # event type now, so a user with a single `weekly` key still widens the
        # horizon for every test after this one.
        await conn.execute(
            "UPDATE users SET "
            "  email_event_cadences = ("
            "    SELECT coalesce(jsonb_object_agg(k, CASE "
            "      WHEN k IN ('new_bill_filed', 'watchlist_bill_added') THEN email_event_cadences->>k "
            "      WHEN email_event_cadences->>k IN ('daily', 'weekly') THEN 'immediate' "
            "      ELSE email_event_cadences->>k END), '{}'::jsonb) "
            "    FROM jsonb_object_keys(email_event_cadences) AS k"
            "  ), "
            "  email_digest_clocks = '{}'::jsonb "
            "WHERE jsonb_path_exists("
            "  email_event_cadences, '$.* ? (@ == \"daily\" || @ == \"weekly\")'"
            ")"
        )
        await conn.execute(
            "UPDATE tenant_watch_settings "
            "SET notify_cadence='immediate', notify_last_digest_at=NULL "
            "WHERE notify_cadence <> 'immediate'"
        )
        # The DEAD scalar columns are normalised too. Nothing reads them, which
        # is exactly why leaving a stray `weekly` behind is dangerous HERE: it
        # would mask a regression in which the horizon derivation went back to
        # reading them, by making the wrong answer coincidentally right.
        await conn.execute(
            "UPDATE users SET email_cadence='immediate', "
            "email_event_types=NULL, email_last_digest_at=NULL "
            "WHERE email_cadence <> 'immediate' "
            "   OR email_event_types IS NOT NULL "
            "   OR email_last_digest_at IS NOT NULL"
        )
    finally:
        await conn.close()


@pytest_asyncio.fixture(autouse=True)
async def _cadence_isolation():
    """No cadence subscriber exists before or after any test in this file."""
    await _reset_cadence()
    yield
    await _reset_cadence()


def _patch(monkeypatch, *, fail_for: tuple[str, ...] = ()):
    """Stub Resend + settings. `fail_for` addresses get a failed send."""
    sends = {"n": 0, "to": [], "subjects": [], "bodies": []}

    async def fake_send(*a, **k):
        to = a[3]
        sends["n"] += 1
        sends["to"].append(to)
        sends["subjects"].append(a[4])
        sends["bodies"].append(a[6])
        return to not in fail_for

    async def fake_sleep(_s):
        pass

    monkeypatch.setattr(notifier.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(notifier, "_send_via_resend", fake_send)
    monkeypatch.setattr(notifier, "_render_email", lambda row, recipient: ("s", "h", "t"))
    monkeypatch.setattr(notifier, "_render_meeting_email", lambda row, recipient: ("s", "h", "t"))
    monkeypatch.setattr(
        notifier,
        "get_settings",
        lambda: types.SimpleNamespace(
            resend_api_key="re_test",
            resend_from_email="noreply@stateleg.com",
            resend_from_name="StateLeg",
            alert_dispatch_floor_hours=48,
            email_link_secret="test-email-link-secret-do-not-ship",
            web_base_url="https://app.stategov.io",
        ),
    )
    return sends


async def _dispatched(conn, eid):
    return await conn.fetchval(
        "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", eid
    )


async def _user_clock(conn, uid, cadence: str = "daily"):
    """One BUCKET's clock. `users.email_digest_clocks` is `{cadence: iso8601}`
    since cadence became per-type: a user can be mid-window on two cadences at
    once, so there is no single clock to read."""
    raw = await conn.fetchval(
        "SELECT email_digest_clocks->>$2 FROM users WHERE id=$1", uid, cadence
    )
    return None if raw is None else datetime.datetime.fromisoformat(raw)


async def _create_tenant(
    conn,
    tenant_key: str,
    *,
    emails: list[str],
    cadence: str = "daily",
    event_types: list[str] | None = None,
    last_digest_at: datetime.datetime | None = None,
) -> None:
    await conn.execute(
        "INSERT INTO tenant_watch_settings "
        "  (tenant_key, notify_emails, notify_cadence, notify_event_types, "
        "   notify_last_digest_at) "
        "VALUES ($1, $2::jsonb, $3, $4::jsonb, $5)",
        tenant_key,
        json.dumps(emails),
        cadence,
        None if event_types is None else json.dumps(event_types),
        last_digest_at,
    )


async def _add_tenant_event(
    conn, tenant_key, bill_id, event_type, created_at, payload: dict | None = None
) -> uuid.UUID:
    eid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO alert_events "
        "  (id, tenant_key, bill_id, event_type, payload, created_at) "
        "VALUES ($1, $2, $3, $4, $5::jsonb, $6)",
        eid, tenant_key, bill_id, event_type, json.dumps(payload or {}), created_at,
    )
    return eid


# ── Cadence per event type (Tal's decision D17d) ───────────────────────────


@pytest.mark.asyncio
async def test_one_type_mails_now_while_another_waits_for_the_daily_window(
    db, monkeypatch
):
    """THE PER-TYPE STORY: "hearing moves right away, everything else daily."

    One account, one poll, two event types, two different outcomes. This is the
    thing a scalar `email_cadence` could not express at all: it had to withhold
    both or send both.
    """
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn,
            f"dd_mixed_{run}",
            email_enabled=True,
            cadences={"hearing_scheduled": "immediate", "status_changed": "daily"},
            # Mid-window on `daily`: 1h into a 24h window, so the daily bucket
            # is deliberately NOT due on this poll.
            last_digest_at=now - datetime.timedelta(hours=1),
        )
        bill = await _seed_bill(conn, f"HB{1600 + int(run, 16) % 60}", status="READ")
        hearing = await _add_event(conn, uid, bill, "hearing_scheduled", now)
        status = await _add_event(conn, uid, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        # The `immediate` type went out on this poll, per event.
        assert await _dispatched(conn, hearing) is True
        # The `daily` type is withheld — undispatched, unmailed, not a failure.
        assert await _dispatched(conn, status) is False
    finally:
        await conn.close()

    recipient = f"dd_mixed_{run}@example.com"
    assert sends["to"] == [recipient]
    assert sends["n"] == 1

    # Now open the daily window. The withheld row drains, and only that row.
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "UPDATE users SET email_digest_clocks = "
            "  jsonb_build_object('daily', to_jsonb(now() - interval '25 hours')) "
            "WHERE id = $1",
            uid,
        )
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, status) is True
        # The daily BUCKET's clock advanced. Buckets are independent.
        assert await _user_clock(conn, uid, "daily") is not None
        assert await _user_clock(conn, uid, "immediate") is None
    finally:
        await conn.close()

    assert sends["to"] == [recipient, recipient]
    assert _claimed_items(sends["subjects"][1]) == 1


@pytest.mark.asyncio
async def test_a_type_set_to_off_is_never_mailed_by_any_pass(db, monkeypatch):
    """`off` IS the opt-out — there is no second allowlist. A type absent from
    the map is `off` too, and neither reaches the per-event pass nor the drain
    nor holds a row open at the sweep."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn,
            f"dd_off_{run}",
            email_enabled=True,
            cadences={"status_changed": "immediate", "vote_recorded": "off"},
        )
        bill = await _seed_bill(conn, f"HB{1660 + int(run, 16) % 60}", status="READ")
        on = await _add_event(conn, uid, bill, "status_changed", now)
        off = await _add_event(conn, uid, bill, "vote_recorded", now)
        # Absent from the map entirely, which reads the same as `off`.
        absent = await _add_event(conn, uid, bill, "amendment_filed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, on) is True
        assert await _dispatched(conn, off) is False
        assert await _dispatched(conn, absent) is False
    finally:
        await conn.close()

    assert sends["n"] == 1
    # An `off` type contributes nothing to the horizon either, so nothing about
    # this account holds the sweep open.
    assert await notifier._retention_hours(db, 48) == 48


# ── The window ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("caption", [None, "Funds water system repairs in Benton County."])
async def test_daily_subscriber_withheld_then_drained_into_one_digest(db, monkeypatch, caption):
    """THE STORY: a due daily subscriber's mixed-type backlog arrives as ONE
    email, every row is stamped together, and the clock advances."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn, f"dd_daily_{run}", email_enabled=True, cadence="daily",
            last_digest_at=now - datetime.timedelta(hours=25),
        )
        bill = await _seed_bill(conn, f"HB{1100 + int(run, 16) % 60}", status="READ")
        title = "An act concerning public utilities"
        await conn.execute("UPDATE bills SET title=$1, plain_caption=$2 WHERE id=$3", title, caption, bill)
        eids = [
            await _add_event(conn, uid, bill, "status_changed", now),
            await _add_event(conn, uid, bill, "vote_recorded", now),
            await _add_event(
                conn, uid, bill, "topic_match", now, {"matched_terms": ["water"]}
            ),
        ]
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for eid in eids:
            assert await _dispatched(conn, eid) is True
        assert await _user_clock(conn, uid) is not None
    finally:
        await conn.close()

    recipient = f"dd_daily_{run}@example.com"
    assert sends["to"] == [recipient]           # one email, not three
    assert _claimed_items(sends["subjects"][0]) == 3

    assert (caption or title) in sends["bodies"][0]
    if caption:
        assert title not in sends["bodies"][0]

    # A second poll immediately after has nothing left to say.
    before = sends["n"]
    await notifier.dispatch_pending_alerts(db)
    assert sends["n"] == before


@pytest.mark.asyncio
async def test_subscriber_inside_their_window_is_not_drained(db, monkeypatch):
    """Not yet due: no email, rows left undispatched and unstamped, and no
    failure counted."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn, f"dd_early_{run}", email_enabled=True, cadence="daily",
            last_digest_at=now - datetime.timedelta(hours=2),
        )
        bill = await _seed_bill(conn, f"HB{1200 + int(run, 16) % 60}")
        eid = await _add_event(conn, uid, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT dispatched_at FROM alert_events WHERE id=$1", eid
        ) is None
    finally:
        await conn.close()

    assert f"dd_early_{run}@example.com" not in sends["to"]


@pytest.mark.asyncio
async def test_never_sent_subscriber_is_due_immediately(db, monkeypatch):
    """A NULL clock means "never sent", which means due now — a subscriber who
    just switched off immediate doesn't wait out a phantom window."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn, f"dd_first_{run}", email_enabled=True, cadence="daily",
        )
        bill = await _seed_bill(conn, f"HB{1300 + int(run, 16) % 60}")
        eid = await _add_event(conn, uid, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, eid) is True
        assert await _user_clock(conn, uid) is not None
    finally:
        await conn.close()

    assert sends["to"] == [f"dd_first_{run}@example.com"]


@pytest.mark.asyncio
async def test_quiet_window_sends_nothing_and_holds_the_clock(db, monkeypatch):
    """Due with zero undispatched events: no email, no failure, and the clock
    is NOT advanced — so the first event after a quiet spell goes out on the
    next poll rather than waiting another full window."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn, f"dd_quiet_{run}", email_enabled=True, cadence="weekly",
        )
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _user_clock(conn, uid) is None
    finally:
        await conn.close()

    assert f"dd_quiet_{run}@example.com" not in sends["to"]


@pytest.mark.asyncio
async def test_weekly_event_past_the_48h_floor_survives_the_sweep(db, monkeypatch):
    """The retirement horizon widens to cover the longest cadence in use, so a
    weekly subscriber's 100h-old event is neither swept nor lost — it drains.

    Without the widening this row would be stamped `dispatched_at` by the
    sweep before the window came due: silent mail loss.
    """
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    old = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=100)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn, f"dd_weekly_{run}", email_enabled=True, cadence="weekly",
        )
        bill = await _seed_bill(conn, f"HB{1400 + int(run, 16) % 60}")
        eid = await _add_event(conn, uid, bill, "status_changed", old)
        # The horizon really is the widened one, not the 48h floor.
        assert await notifier._retention_hours(db, 48) == 192
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, eid) is True
    finally:
        await conn.close()

    # Stamped because it was MAILED, not because it was retired.
    assert sends["to"] == [f"dd_weekly_{run}@example.com"]
    assert _claimed_items(sends["subjects"][0]) == 1


@pytest.mark.asyncio
async def test_weekly_accounts_backlog_survives_an_explicit_retirement_sweep(
    db, monkeypatch
):
    """The conversion's most dangerous edge, asserted directly.

    `_retention_hours` derives the retirement horizon from the cadences in USE.
    After the per-type conversion those cadences live in
    `users.email_event_cadences`, and the old `users.email_cadence` column is
    dead storage frozen at whatever it held on migration day. A derivation that
    still read the dead column would collapse the horizon to the 48h floor and
    the sweep would stamp this account's 100h-old backlog `dispatched_at`
    unmailed. That is real, unrecoverable mail loss.

    So this account's dead scalar column deliberately says `immediate` while
    its map says `weekly`. Both assertions below fail if anything still reads
    the scalar.
    """
    _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    old = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=100)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn, f"dd_wsweep_{run}", email_enabled=True, cadence="weekly"
        )
        # The dead column says the opposite of the live map, on purpose.
        await conn.execute(
            "UPDATE users SET email_cadence='immediate', "
            "email_event_types=NULL, email_last_digest_at=NULL WHERE id=$1",
            uid,
        )
        bill = await _seed_bill(conn, f"HB{1720 + int(run, 16) % 60}")
        eid = await _add_event(conn, uid, bill, "status_changed", old)
    finally:
        await conn.close()

    # 168h weekly window + 24h grace. Read off the MAP, not the scalar.
    horizon = await notifier._retention_hours(db, 48)
    assert horizon == 192

    await notifier._retire_stale_events(db, horizon)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        # Spared. Still owed, still sendable.
        assert await _dispatched(conn, eid) is False
    finally:
        await conn.close()

    # And it is spared even when the horizon COLLAPSES — the ceiling spare has
    # to recognise this account out of the map too, or the moment the last
    # weekly recipient downgrades, every withheld backlog is swept at 48h.
    await notifier._retire_stale_events(db, 48)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, eid) is False
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_horizon_ignores_the_dead_scalar_cadence_column(db):
    """The mirror image: a dead `email_cadence` of `weekly` next to an
    all-immediate map must NOT widen the horizon.

    Reading the frozen column would hold two weeks of every recipient's outbox
    open for a preference nobody has. This is the assertion that proves the
    derivation moved rather than merely gained a branch.
    """
    run = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn, f"dd_deadcol_{run}", email_enabled=True, cadence="immediate"
        )
        await conn.execute(
            "UPDATE users SET email_cadence='weekly', "
            "email_last_digest_at=now() WHERE id=$1",
            uid,
        )
    finally:
        await conn.close()

    assert await notifier._retention_hours(db, 48) == 48


@pytest.mark.asyncio
async def test_sweep_spare_is_per_type_for_accounts(db, monkeypatch):
    """Being weekly on ONE type must not hold open a row of a type the same
    account set to `off`.

    The account below can never be mailed a `vote_recorded` row, so sparing it
    to the 336h ceiling would only bloat the outbox and the undispatched index.
    """
    _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    old = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=100)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn,
            f"dd_pertype_sweep_{run}",
            email_enabled=True,
            cadences={"status_changed": "weekly", "vote_recorded": CADENCE_OFF},
        )
        bill = await _seed_bill(conn, f"HB{1780 + int(run, 16) % 60}")
        owed = await _add_event(conn, uid, bill, "status_changed", old)
        never = await _add_event(conn, uid, bill, "vote_recorded", old)
    finally:
        await conn.close()

    # Sweep at a horizon below the row age, so only the spare can save a row.
    await notifier._retire_stale_events(db, 48)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, owed) is False
        assert await _dispatched(conn, never) is True
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_sweep_spare_covers_only_types_the_drain_could_send(db, monkeypatch):
    """The ceiling spare must not hold rows no pass could ever email.

    Regression: the spare keyed on the subscriber's cadence alone, so one
    weekly subscriber pushed the entire non-emailable action firehose past the
    derived horizon all the way to the 336h ceiling, to protect rows that were
    never deliverable. (The derived horizon itself is still type-blind — see
    the deferred-work ledger.)
    """
    _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    old = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=250)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn, f"dd_sweep_{run}", email_enabled=True, cadence="weekly",
        )
        bill = await _seed_bill(conn, f"HB{1460 + int(run, 16) % 60}")
        sendable = await _add_event(conn, uid, bill, "status_changed", old)
        firehose = await _add_event(conn, uid, bill, "action_added", old)
        assert await notifier._retention_hours(db, 48) == 192
    finally:
        await conn.close()

    await notifier._retire_stale_events(db, 192)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        # Spared: the weekly subscriber is still owed it.
        assert await _dispatched(conn, sendable) is False
        # Retired at the derived horizon rather than riding to the ceiling:
        # no pass emails this type, ever.
        assert await _dispatched(conn, firehose) is True
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_cadence_constants_stay_in_lockstep():
    """The ceiling must cover the longest window plus the grace, and there must
    be at least one non-`immediate` window for the due-interval CASE to build.

    Both are asserted at import time in `notifier`; this pins the intent so a
    future cadence value cannot quietly break either.
    """
    assert any(c != "immediate" for c in notifier._CADENCE_WINDOW_HOURS)
    assert (
        max(notifier._CADENCE_WINDOW_HOURS.values())
        + notifier._CADENCE_RETENTION_GRACE_HOURS
        <= notifier._CADENCE_RETENTION_MAX_HOURS
    )


@pytest.mark.asyncio
async def test_horizon_is_the_plain_floor_with_no_cadence_subscriber(db):
    """No non-immediate subscriber configured: the retirement horizon is
    exactly `alert_dispatch_floor_hours`, byte-for-byte today's behaviour."""
    assert await notifier._retention_hours(db, 48) == 48


# ── Failure semantics ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_send_failure_stamps_nothing_and_retries_next_poll(db, monkeypatch):
    """A failed digest leaves every row undispatched and the clock untouched,
    so the retry covers exactly the same events."""
    run = uuid.uuid4().hex[:8]
    recipient = f"dd_fail_{run}@example.com"
    sends = _patch(monkeypatch, fail_for=(recipient,))
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn, f"dd_fail_{run}", email_enabled=True, cadence="daily",
        )
        bill = await _seed_bill(conn, f"HB{1500 + int(run, 16) % 60}")
        eids = [
            await _add_event(conn, uid, bill, "status_changed", now),
            await _add_event(conn, uid, bill, "vote_recorded", now),
        ]
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for eid in eids:
            assert await conn.fetchval(
                "SELECT dispatched_at FROM alert_events WHERE id=$1", eid
            ) is None
        assert await _user_clock(conn, uid) is None
    finally:
        await conn.close()

    assert sends["to"] == [recipient]   # attempted once, and it failed

    # Second poll, Resend healthy again: the same two events land together.
    sends2 = _patch(monkeypatch)
    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for eid in eids:
            assert await _dispatched(conn, eid) is True
        assert await _user_clock(conn, uid) is not None
    finally:
        await conn.close()

    assert sends2["to"] == [recipient]
    assert _claimed_items(sends2["subjects"][0]) == 2


@pytest.mark.asyncio
async def test_partial_tenant_failure_stamps_nothing(db, monkeypatch):
    """Two tenant recipients, one send fails: no row is stamped and the tenant
    clock does not advance, so both addresses are re-sent next poll. A
    duplicate is recoverable; a dropped event is not."""
    run = uuid.uuid4().hex[:8]
    good = f"dd_t_good_{run}@example.com"
    bad = f"dd_t_bad_{run}@example.com"
    sends = _patch(monkeypatch, fail_for=(bad,))
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        tk = f"dd_tenant_partial_{run}"
        await _create_tenant(conn, tk, emails=[good, bad], cadence="daily")
        bill = await _seed_bill(conn, f"HB{1600 + int(run, 16) % 60}")
        eid = await _add_tenant_event(conn, tk, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT dispatched_at FROM alert_events WHERE id=$1", eid
        ) is None
        assert await conn.fetchval(
            "SELECT notify_last_digest_at FROM tenant_watch_settings "
            "WHERE tenant_key=$1",
            tk,
        ) is None
    finally:
        await conn.close()

    assert sorted(sends["to"]) == [bad, good]


@pytest.mark.asyncio
async def test_render_raise_fails_only_that_recipient(db, monkeypatch):
    """A render that raises must fail like a send that fails: the poll still
    completes and commits, and the rows retry. Letting it escape would roll
    back the stamps of mail the earlier passes already sent."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    def boom(items):
        raise ValueError("malformed item")

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn, f"dd_raise_{run}", email_enabled=True, cadence="daily",
        )
        bill = await _seed_bill(conn, f"HB{1700 + int(run, 16) % 60}")
        eid = await _add_event(conn, uid, bill, "status_changed", now)
    finally:
        await conn.close()

    monkeypatch.setattr(notifier, "_render_digest", boom)
    # Must not raise.
    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT dispatched_at FROM alert_events WHERE id=$1", eid
        ) is None
        assert await _user_clock(conn, uid) is None
    finally:
        await conn.close()

    assert sends["n"] == 0


# ── The drain delivers exactly what the immediate passes would have ────────


@pytest.mark.asyncio
async def test_per_type_narrowing_applies_inside_the_drain(db, monkeypatch):
    """A type the subscriber excluded is absent from the digest and its row is
    left undispatched — exactly as the immediate path leaves it."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn, f"dd_narrow_{run}", email_enabled=True, cadence="daily",
            event_types=["status_changed"],
        )
        bill = await _seed_bill(conn, f"HB{1800 + int(run, 16) % 60}")
        e_in = await _add_event(conn, uid, bill, "status_changed", now)
        e_out = await _add_event(conn, uid, bill, "hearing_scheduled", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, e_in) is True
        assert await conn.fetchval(
            "SELECT dispatched_at FROM alert_events WHERE id=$1", e_out
        ) is None
    finally:
        await conn.close()

    assert _claimed_items(sends["subjects"][0]) == 1


@pytest.mark.asyncio
async def test_zero_recipient_tenant_row_is_retired_not_mailed(db, monkeypatch):
    """A due tenant row whose type its allowlist excludes resolves to zero
    recipients: stamped and retired, no email — the immediate passes' path."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        tk = f"dd_tenant_zero_{run}"
        addr = f"{tk}@example.com"
        await _create_tenant(
            conn, tk, emails=[addr], cadence="daily", event_types=["topic_match"],
        )
        bill = await _seed_bill(conn, f"HB{1900 + int(run, 16) % 60}")
        eid = await _add_tenant_event(conn, tk, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, eid) is True   # retired, never sent
    finally:
        await conn.close()

    assert f"{tk}@example.com" not in sends["to"]


@pytest.mark.asyncio
async def test_disabled_account_is_never_drained(db, monkeypatch):
    """email_enabled = false outranks cadence: never mailed, never drained."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn, f"dd_off_{run}", email_enabled=False, cadence="daily",
        )
        bill = await _seed_bill(conn, f"HB{2000 + int(run, 16) % 60}")
        eid = await _add_event(conn, uid, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT dispatched_at FROM alert_events WHERE id=$1", eid
        ) is None
        assert await _user_clock(conn, uid) is None
    finally:
        await conn.close()

    assert sends["n"] == 0


@pytest.mark.asyncio
async def test_live_only_event_on_dead_bill_suppressed_in_the_drain(db, monkeypatch):
    """Gate 5 holds inside the drain: a fresh amendment on a terminal bill is a
    backfill artifact and stays out, while the death notice still goes."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(
            conn, f"dd_live_{run}", email_enabled=True, cadence="daily",
        )
        bill = await _seed_bill(conn, f"HB{2100 + int(run, 16) % 60}")
        await conn.execute(
            "UPDATE bills SET disposition='died_at_sine_die' WHERE id=$1", bill
        )
        e_amend = await _add_event(conn, uid, bill, "amendment_filed", now)
        e_status = await _add_event(conn, uid, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT dispatched_at FROM alert_events WHERE id=$1", e_amend
        ) is None
        assert await _dispatched(conn, e_status) is True
    finally:
        await conn.close()

    assert _claimed_items(sends["subjects"][0]) == 1


@pytest.mark.asyncio
async def test_due_tenant_drains_meeting_and_topic_rows_into_one_digest(
    db, monkeypatch
):
    """A due tenant's digest spans every shape its three immediate passes
    cover — bill-keyed, bill-less meeting document, and topic_match — in ONE
    email per resolved recipient."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        tk = f"dd_tenant_mix_{run}"
        addr = f"{tk}@example.com"
        await _create_tenant(conn, tk, emails=[addr], cadence="daily")
        bill = await _seed_bill(conn, f"HB{2200 + int(run, 16) % 60}")
        sid = await conn.fetchval("SELECT id FROM sessions WHERE code='2025R'")
        cid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO committees (id, session_id, name, chamber) "
            "VALUES ($1, $2, $3, 'H')",
            cid, sid, f"dd_committee_{run}",
        )
        e_bill = await _add_tenant_event(conn, tk, bill, "status_changed", now)
        e_topic = await _add_tenant_event(
            conn, tk, bill, "topic_match", now, {"matched_terms": ["water"]}
        )
        e_doc = uuid.uuid4()
        await conn.execute(
            "INSERT INTO alert_events "
            "  (id, tenant_key, committee_id, event_type, payload, created_at) "
            "VALUES ($1, $2, $3, 'document_added', $4::jsonb, $5)",
            e_doc, tk, cid, json.dumps({"document_label": "Handout"}), now,
        )
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for eid in (e_bill, e_topic, e_doc):
            assert await _dispatched(conn, eid) is True
        assert await conn.fetchval(
            "SELECT notify_last_digest_at FROM tenant_watch_settings "
            "WHERE tenant_key=$1",
            tk,
        ) is not None
    finally:
        await conn.close()

    assert sends["to"] == [f"dd_tenant_mix_{run}@example.com"]
    assert _claimed_items(sends["subjects"][0]) == 3


# ── The tenant (paying-customer) path ───────────────────────────────────────
# Everything above that exercises a tenant uses the `daily` default. These four
# cover the branches that default hides: the weekly tenant window, the tenant
# half of the retention UNION, a tenant withheld inside its window, and the
# rule that a tenant's clock waits for the last of its rows.


@pytest.mark.asyncio
async def test_weekly_tenant_is_drained_once_its_window_elapses(db, monkeypatch):
    """A `weekly` tenant past its 168h window drains like the daily one — the
    weekly branch of the tenant CASE, which no other test reaches."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        tk = f"dd_tenant_weekly_{run}"
        addr = f"{tk}@example.com"
        await _create_tenant(
            conn, tk, emails=[addr], cadence="weekly",
            last_digest_at=now - datetime.timedelta(hours=200),
        )
        bill = await _seed_bill(conn, f"HB{2300 + int(run, 16) % 60}")
        eids = [
            await _add_tenant_event(conn, tk, bill, "status_changed", now),
            await _add_tenant_event(conn, tk, bill, "vote_recorded", now),
        ]
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for eid in eids:
            assert await _dispatched(conn, eid) is True
        assert await conn.fetchval(
            "SELECT notify_last_digest_at FROM tenant_watch_settings "
            "WHERE tenant_key=$1",
            tk,
        ) is not None
    finally:
        await conn.close()

    assert sends["to"] == [f"dd_tenant_weekly_{run}@example.com"]
    assert _claimed_items(sends["subjects"][0]) == 2


@pytest.mark.asyncio
async def test_weekly_tenant_alone_widens_the_retention_horizon(db):
    """The tenant half of `_retention_hours`' UNION. A weekly TENANT and no
    cadence user at all must still push the sweep to 192h — otherwise the
    48h sweep eats a paying org's withheld backlog before its window."""
    run = uuid.uuid4().hex[:8]

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await notifier._retention_hours(db, 48) == 48   # nothing yet
        tk = f"dd_tenant_horizon_{run}"
        await _create_tenant(
            conn, tk, emails=[f"{tk}@example.com"], cadence="weekly",
        )
    finally:
        await conn.close()

    assert await notifier._retention_hours(db, 48) == 192


@pytest.mark.asyncio
async def test_tenant_inside_its_window_is_withheld(db, monkeypatch):
    """Not yet due on the tenant side: no email, and the row stays
    undispatched waiting for the drain rather than being dropped."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        tk = f"dd_tenant_early_{run}"
        await _create_tenant(
            conn, tk, emails=[f"{tk}@example.com"], cadence="daily",
            last_digest_at=now - datetime.timedelta(hours=2),
        )
        bill = await _seed_bill(conn, f"HB{2400 + int(run, 16) % 60}")
        eid = await _add_tenant_event(conn, tk, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT dispatched_at FROM alert_events WHERE id=$1", eid
        ) is None
        assert await conn.fetchval(
            "SELECT notify_last_digest_at FROM tenant_watch_settings "
            "WHERE tenant_key=$1",
            tk,
        ) is not None   # untouched: still the clock we seeded
    finally:
        await conn.close()

    assert sends["n"] == 0


@pytest.mark.asyncio
async def test_tenant_clock_is_held_while_rows_remain(db, monkeypatch):
    """A tenant whose digest sent fine but who still has REAL undispatched work
    inside the window keeps its clock — so the leftover drains on the NEXT poll
    instead of waiting out another whole window.

    The leftover here is a row another transaction holds locked, which the
    batch's `FOR UPDATE ... SKIP LOCKED` steps over; the same rule covers a
    batch that hit the 500 cap.
    """
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        tk = f"dd_tenant_held_{run}"
        addr = f"{tk}@example.com"
        await _create_tenant(conn, tk, emails=[addr], cadence="daily")
        bill = await _seed_bill(conn, f"HB{2500 + int(run, 16) % 60}")
        e_sent = await _add_tenant_event(conn, tk, bill, "status_changed", now)
        e_left = await _add_tenant_event(conn, tk, bill, "vote_recorded", now)
    finally:
        await conn.close()

    # Hold e_left in a concurrent transaction for the duration of the poll.
    holder = await asyncpg.connect(TEST_DB_DSN)
    tx = holder.transaction()
    await tx.start()
    try:
        await holder.execute(
            "SELECT 1 FROM alert_events WHERE id=$1 FOR UPDATE", e_left
        )
        await notifier.dispatch_pending_alerts(db)
    finally:
        await tx.rollback()
        await holder.close()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, e_sent) is True
        assert await conn.fetchval(
            "SELECT dispatched_at FROM alert_events WHERE id=$1", e_left
        ) is None
        # The clock did NOT advance, so this tenant is still due next poll.
        assert await conn.fetchval(
            "SELECT notify_last_digest_at FROM tenant_watch_settings "
            "WHERE tenant_key=$1",
            tk,
        ) is None
    finally:
        await conn.close()

    assert sends["to"] == [f"dd_tenant_held_{run}@example.com"]

    # Still due: with the lock released the row goes out on the very next poll,
    # without waiting another 24h.
    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, e_left) is True
        assert await conn.fetchval(
            "SELECT notify_last_digest_at FROM tenant_watch_settings "
            "WHERE tenant_key=$1",
            tk,
        ) is not None
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_undrainable_row_does_not_pin_the_clock(db, monkeypatch):
    """A row the drain can never turn into a send must NOT hold the clock.

    Regression: the clock-hold check reused the drain's own predicates, which
    a permanently-unnormalizable row still satisfies. It therefore held the
    clock on every poll for as long as the row lived (up to the 336h ceiling),
    leaving the subscriber permanently "due" — silently downgrading `daily` to
    a digest every 15-minute poll. The row costs its own delivery only, exactly
    as an unnormalizable row does in the immediate passes.
    """
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    real_normalize = notifier._normalize_or_skip

    def drop_votes(row, triage=None):
        if getattr(row, "event_type", None) == "vote_recorded":
            return None
        return real_normalize(row, triage)

    monkeypatch.setattr(notifier, "_normalize_or_skip", drop_votes)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        tk = f"dd_tenant_stuck_{run}"
        addr = f"{tk}@example.com"
        await _create_tenant(conn, tk, emails=[addr], cadence="daily")
        bill = await _seed_bill(conn, f"HB{2600 + int(run, 16) % 60}")
        e_sent = await _add_tenant_event(conn, tk, bill, "status_changed", now)
        e_bad = await _add_tenant_event(conn, tk, bill, "vote_recorded", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, e_sent) is True
        # The bad row stays undispatched and retries — no silent stamping.
        assert await conn.fetchval(
            "SELECT dispatched_at FROM alert_events WHERE id=$1", e_bad
        ) is None
        # ...but the clock DID advance, so the tenant is no longer due.
        assert await conn.fetchval(
            "SELECT notify_last_digest_at FROM tenant_watch_settings "
            "WHERE tenant_key=$1",
            tk,
        ) is not None
    finally:
        await conn.close()

    assert sends["n"] == 1

    # A second poll inside the window sends nothing, even with the bad row
    # still sitting there and a fresh event arriving.
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _add_tenant_event(conn, tk, bill, "hearing_scheduled", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)
    assert sends["n"] == 1
