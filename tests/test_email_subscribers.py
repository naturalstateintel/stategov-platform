"""Email-only subscribers (story 3.5, FR73) — an address with NO app account.

The third recipient source. DB-backed, like test_notifier_policy and
test_digest_drain: real `email_subscribers`, real `tenant_watch_subscriptions`,
real `alert_events`, and ground truth is which rows end up with `dispatched_at`
set and which addresses were mailed.

What these prove, in order:
  1. A subscriber receives a matching alert with no `users` row anywhere.
  2. A SUPPRESSED subscriber receives nothing, because unsubscribe is enforced
     at send time for this source exactly as it is for the other two.
  3. An UNCONFIRMED subscriber receives nothing.
  4. The signed token round-trips to the preferences page for someone who has
     no user row, and the page is the self-serve form rather than the
     "your organization controls this" fallback.
  5. Per-type cadence routes each event to its OWN digest window: a subscriber
     who is daily on one type and weekly on another gets the daily batch when
     the daily window elapses and keeps the weekly one withheld.
  6. The existing two recipient paths do not see subscriber events.
  7. The emitters already target a subscriber, which is the whole reason the
     targeting reuses `tenant_watch_subscriptions`.

Cadence leaks across tests exactly as it does in test_digest_drain: the
retirement horizon widens to cover the longest cadence anywhere in the
database, so an autouse fixture removes every subscriber before AND after each
test in this module.
"""

import datetime
import json
import types
import uuid

import asyncpg
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.api import email_prefs
from legtrack_platform.db import get_session
from legtrack_platform.email_links import (
    PURPOSE_CONFIRM,
    PURPOSE_PREFERENCES,
    sign_email_token,
)
from legtrack_platform.email_subscribers import (
    CADENCE_OFF,
    DEFAULT_EVENT_CADENCES,
    SUBSCRIBER_CADENCES,
    subscriber_tenant_key,
    validate_event_cadences,
)
from legtrack_platform.main import app
from legtrack_platform.workers import alert_events as emitters
from legtrack_platform.workers import notifier
from tests.conftest import TEST_DB_URL
from tests.test_notifier_policy import TEST_DB_DSN, _create_user, _seed_bill

# ── Fixtures and helpers ───────────────────────────────────────────────────


async def _reset_subscribers() -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        # Empty the outbox first. These tests deliberately leave rows
        # undispatched (withheld, suppressed, unconfirmed); left behind, a
        # later test's poll could mail them.
        await conn.execute(
            "UPDATE alert_events SET dispatched_at = now() WHERE dispatched_at IS NULL"
        )
        await conn.execute(
            "DELETE FROM tenant_watch_subscriptions WHERE tenant_key LIKE 'sub:%'"
        )
        await conn.execute("DELETE FROM email_subscribers")
    finally:
        await conn.close()


@pytest_asyncio.fixture(autouse=True)
async def _subscriber_isolation():
    """No subscriber exists before or after any test in this file."""
    await _reset_subscribers()
    yield
    await _reset_subscribers()


@pytest.fixture
def public_client():
    """A client with the DB dep wired and NOTHING else overridden.

    Deliberately does not override the auth dep: "works with no login" is the
    whole point of this surface, and leaving auth in place is what proves the
    routes never touch it.
    """

    async def _override_session():
        engine = create_async_engine(TEST_DB_URL, future=True)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with session_factory() as s:
                yield s
        finally:
            await engine.dispose()

    app.dependency_overrides[get_session] = _override_session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_session, None)


def _patch(monkeypatch, *, fail_for: tuple[str, ...] = ()):
    """Stub Resend + settings. Renders are stubbed so the tests assert on
    routing and gates, which is what this story changed, rather than on markup
    the digest-renderer tests already cover."""
    sends = {"n": 0, "to": [], "subjects": []}

    async def fake_send(*a, **k):
        to = a[3]
        sends["n"] += 1
        sends["to"].append(to)
        sends["subjects"].append(a[4])
        return to not in fail_for

    async def fake_sleep(_s):
        pass

    monkeypatch.setattr(notifier.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(notifier, "_send_via_resend", fake_send)
    monkeypatch.setattr(notifier, "_render_email", lambda row, recipient: ("s", "h", "t"))
    monkeypatch.setattr(
        notifier, "_render_meeting_email", lambda row, recipient: ("s", "h", "t")
    )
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


def _patch_signup(monkeypatch) -> list[str]:
    """Stub the signup route's send path and its settings.

    Settings have to be stubbed too: with no Resend key the route deliberately
    creates the subscriber and sends nothing, which is correct behaviour and
    would make these assertions vacuous.
    """
    sent: list[str] = []

    async def fake_send(settings, to, subject, html, text_body):
        sent.append(to)
        return True

    monkeypatch.setattr(email_prefs, "_send_alert_email", fake_send)
    monkeypatch.setattr(
        email_prefs,
        "get_settings",
        lambda: types.SimpleNamespace(
            resend_api_key="re_test",
            resend_from_email="noreply@stateleg.com",
            resend_from_name="StateLeg",
            email_link_secret="test-email-link-secret-do-not-ship",
        ),
    )
    return sent


async def _create_subscriber(
    conn,
    email: str,
    *,
    cadences: dict[str, str],
    confirmed: bool = True,
    last_digest_at: dict[str, str] | None = None,
) -> tuple[uuid.UUID, str]:
    sid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO email_subscribers "
        "  (id, email, tenant_key, confirmed_at, event_cadences, last_digest_at) "
        "VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb)",
        sid,
        email,
        subscriber_tenant_key(sid),
        datetime.datetime.now(datetime.UTC) if confirmed else None,
        json.dumps(cadences),
        json.dumps(last_digest_at or {}),
    )
    return sid, subscriber_tenant_key(sid)


async def _add_event(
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


async def _dispatched(conn, eid) -> bool:
    return await conn.fetchval(
        "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", eid
    )


async def _seed_committee(conn, name: str) -> uuid.UUID:
    sid = await conn.fetchval("SELECT id FROM sessions WHERE code='2025R'")
    if sid is None:
        sid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) "
            "VALUES ($1, '2025R', 2025, 'regular', '2025 Regular Session')",
            sid,
        )
    cid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
        "VALUES ($1, $2, $3, $4, 'H')",
        cid, sid, f"tc{cid.hex[:8]}", name,
    )
    return cid


async def _suppress(conn, email: str) -> None:
    await conn.execute(
        "INSERT INTO email_suppressions (email, source) VALUES ($1, 'link') "
        "ON CONFLICT (email) DO NOTHING",
        email,
    )


# ── 1. The story: a subscriber with no account receives a matching alert ───


@pytest.mark.asyncio
async def test_subscriber_with_no_account_receives_a_matching_alert(db, monkeypatch):
    """THE STORY. No `users` row exists for this address anywhere, and it still
    gets the email."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"sub_{run}@example.com"
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        _, tenant_key = await _create_subscriber(
            conn, email, cadences={"status_changed": "immediate"}
        )
        bill = await _seed_bill(conn, f"HB{4100 + int(run, 16) % 60}", status="READ")
        eid = await _add_event(conn, tenant_key, bill, "status_changed", now)
        # The claim in the title, asserted rather than assumed.
        assert await conn.fetchval(
            "SELECT count(*) FROM users WHERE lower(email) = $1", email
        ) == 0
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, eid) is True
    finally:
        await conn.close()
    assert sends["to"] == [email]


@pytest.mark.asyncio
async def test_type_set_to_off_is_never_mailed(db, monkeypatch):
    """A missing key and an explicit `off` both mean no mail. This is the
    per-type opt-in, and it is the reason the map has no second allowlist."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"off_{run}@example.com"
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        _, tenant_key = await _create_subscriber(
            conn,
            email,
            cadences={"status_changed": "immediate", "vote_recorded": CADENCE_OFF},
        )
        bill = await _seed_bill(conn, f"HB{4200 + int(run, 16) % 60}", status="READ")
        e_off = await _add_event(conn, tenant_key, bill, "vote_recorded", now)
        # Never mentioned in the map at all: reads as off, same outcome.
        e_absent = await _add_event(conn, tenant_key, bill, "amendment_filed", now)
        e_on = await _add_event(conn, tenant_key, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, e_on) is True
        assert await _dispatched(conn, e_off) is False
        assert await _dispatched(conn, e_absent) is False
    finally:
        await conn.close()
    assert sends["n"] == 1


# ── 2. Unsubscribe reaches this source too ─────────────────────────────────


@pytest.mark.asyncio
async def test_suppressed_subscriber_receives_nothing(db, monkeypatch):
    """A suppressed address gets no mail through the NEW path either.

    This is the gate that would be easiest to forget when adding a recipient
    source, and forgetting it means mailing someone who unsubscribed, which is
    the CAN-SPAM violation the whole 3.4/3.5 pair exists to prevent.
    """
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    gone = f"gone_{run}@example.com"
    stays = f"stays_{run}@example.com"
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        _, gone_key = await _create_subscriber(
            conn, gone, cadences={"status_changed": "immediate"}
        )
        _, stays_key = await _create_subscriber(
            conn, stays, cadences={"status_changed": "immediate"}
        )
        await _suppress(conn, gone)
        bill = await _seed_bill(conn, f"HB{4300 + int(run, 16) % 60}", status="READ")
        e_gone = await _add_event(conn, gone_key, bill, "status_changed", now)
        e_stays = await _add_event(conn, stays_key, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, e_stays) is True
        assert await _dispatched(conn, e_gone) is False
    finally:
        await conn.close()
    assert sends["to"] == [stays]


@pytest.mark.asyncio
async def test_suppressed_subscriber_is_also_excluded_from_the_digest_drain(
    db, monkeypatch
):
    """The same gate on the withheld path. A suppression that lands while a
    weekly subscriber's backlog is waiting must stop that backlog too."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"supdrain_{run}@example.com"
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        _, tenant_key = await _create_subscriber(
            conn,
            email,
            cadences={"status_changed": "daily"},
            last_digest_at={"daily": (now - datetime.timedelta(hours=25)).isoformat()},
        )
        await _suppress(conn, email)
        bill = await _seed_bill(conn, f"HB{4400 + int(run, 16) % 60}", status="READ")
        eid = await _add_event(conn, tenant_key, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, eid) is False
    finally:
        await conn.close()
    assert sends["n"] == 0


# ── 3. Confirmation ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_unconfirmed_subscriber_receives_nothing_until_confirmed(
    db, monkeypatch
):
    """Anyone can type anyone's address into a public form, so an unconfirmed
    address is never mailed. Confirming later delivers the SAME row, because
    the gate is at send time and not at signup time."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"unconf_{run}@example.com"
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid, tenant_key = await _create_subscriber(
            conn,
            email,
            cadences={"status_changed": "immediate"},
            confirmed=False,
        )
        bill = await _seed_bill(conn, f"HB{4500 + int(run, 16) % 60}", status="READ")
        eid = await _add_event(conn, tenant_key, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, eid) is False
        assert sends["n"] == 0
        await conn.execute(
            "UPDATE email_subscribers SET confirmed_at = now() WHERE id = $1", sid
        )
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, eid) is True
    finally:
        await conn.close()
    assert sends["to"] == [email]


# ── 4. The token round-trips for someone with no user row ──────────────────


@pytest.mark.asyncio
async def test_preferences_token_round_trips_for_a_subscriber_with_no_user_row(
    public_client,
):
    """The signed link from an email footer opens the SELF-SERVE form, not the
    "your organization controls this" fallback that a literal tenant address
    gets. Same token scheme as story 3.4, no second one."""
    run = uuid.uuid4().hex[:8]
    email = f"prefs_{run}@example.com"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _create_subscriber(
            conn, email, cadences={"topic_match": "immediate"}
        )
        assert await conn.fetchval(
            "SELECT count(*) FROM users WHERE lower(email) = $1", email
        ) == 0
    finally:
        await conn.close()

    token = sign_email_token(email, PURPOSE_PREFERENCES)
    r = public_client.get(f"/api/email/preferences?token={token}")

    assert r.status_code == 200
    assert email in r.text
    # The self-serve form, identified by controls only a subscriber gets.
    assert "Words and topics" in r.text
    assert "Committees" in r.text
    assert 'name="row_topics"' in r.text
    # And explicitly NOT the literal-tenant fallback copy.
    assert "set by that organization" not in r.text


@pytest.mark.asyncio
async def test_a_subscriber_can_save_cadence_terms_and_committees(public_client):
    """The self-serve write path: they select what they watch and how loud each
    row is, with no account. Ground truth is the spine the emitters read, not
    what the page says back."""
    run = uuid.uuid4().hex[:8]
    email = f"save_{run}@example.com"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid, tenant_key = await _create_subscriber(
            conn, email, cadences=dict(DEFAULT_EVENT_CADENCES)
        )
        # Seeded rather than borrowed from whatever the suite left behind, so
        # the committee half of this test cannot go vacuous depending on order.
        committee_id = await _seed_committee(conn, f"Test Committee {run}")
    finally:
        await conn.close()

    token = sign_email_token(email, PURPOSE_PREFERENCES)
    r = public_client.post(
        f"/api/email/preferences?token={token}",
        data={
            "action": "save",
            "row_agendas": "weekly",
            "row_hearings": "immediate",
            "row_documents": CADENCE_OFF,
            "row_bill_moves": "daily",
            "row_amendments": CADENCE_OFF,
            "row_topics": "immediate",
            "topic_terms": "Broadband\n\ncertificate of need\n",
            "committees": str(committee_id),
        },
    )
    assert r.status_code == 200

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        cadences = json.loads(
            await conn.fetchval(
                "SELECT event_cadences::text FROM email_subscribers WHERE id=$1", sid
            )
        )
        # A row's choice lands on every event type behind it.
        assert cadences["agenda_published"] == "weekly"
        assert cadences["agenda_revised"] == "weekly"
        assert cadences["agenda_changed"] == "weekly"
        assert cadences["hearing_scheduled"] == "immediate"
        assert cadences["status_changed"] == "daily"
        # `off` is stored as absence, not as a value.
        assert "document_added" not in cadences
        assert "amendment_filed" not in cadences

        terms = json.loads(
            await conn.fetchval(
                "SELECT topic_terms::text FROM tenant_watch_subscriptions "
                "WHERE tenant_key=$1 AND item_type='topic'",
                tenant_key,
            )
        )
        # Lowercased, because emit_topic_match_events matches against a
        # lowercased title and a capitalised term would silently never fire.
        assert terms == ["broadband", "certificate of need"]

        assert await conn.fetchval(
            "SELECT count(*) FROM tenant_watch_subscriptions "
            "WHERE tenant_key=$1 AND item_type='committee' AND committee_id=$2",
            tenant_key, committee_id,
        ) == 1
    finally:
        await conn.close()

    # And it renders back CHECKED, so the person can see what is stored.
    r = public_client.get(f"/api/email/preferences?token={token}")
    assert f'value="{committee_id}" checked' in r.text


@pytest.mark.asyncio
async def test_confirm_link_confirms_and_clears_a_prior_suppression(public_client):
    """A GET must NOT confirm (mail scanners fetch every link). The POST does,
    and clears any prior unsubscribe, because clicking a confirmation link is a
    fresher and stronger consent signal than an old suppression row."""
    run = uuid.uuid4().hex[:8]
    email = f"conf_{run}@example.com"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid, _ = await _create_subscriber(
            conn, email, cadences={"topic_match": "immediate"}, confirmed=False
        )
        await _suppress(conn, email)
    finally:
        await conn.close()

    token = sign_email_token(email, PURPOSE_CONFIRM)

    r = public_client.get(f"/api/email/confirm?token={token}")
    assert r.status_code == 200
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT confirmed_at FROM email_subscribers WHERE id=$1", sid
        ) is None
    finally:
        await conn.close()

    r = public_client.post(f"/api/email/confirm?token={token}")
    assert r.status_code == 200
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT confirmed_at FROM email_subscribers WHERE id=$1", sid
        ) is not None
        assert await conn.fetchval(
            "SELECT count(*) FROM email_suppressions WHERE lower(email)=$1", email
        ) == 0
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_a_preferences_token_cannot_confirm(public_client):
    """Purpose scoping, and it matters most here: a `preferences` token rides
    the footer of every email we send, so if confirmation accepted one, anyone
    forwarded a single alert could confirm an address that never agreed."""
    run = uuid.uuid4().hex[:8]
    email = f"purpose_{run}@example.com"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid, _ = await _create_subscriber(
            conn, email, cadences={"topic_match": "immediate"}, confirmed=False
        )
    finally:
        await conn.close()

    wrong = sign_email_token(email, PURPOSE_PREFERENCES)
    r = public_client.post(f"/api/email/confirm?token={wrong}")
    assert r.status_code == 400

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT confirmed_at FROM email_subscribers WHERE id=$1", sid
        ) is None
    finally:
        await conn.close()


# ── 5. Per-type cadence routes to the right window ─────────────────────────


@pytest.mark.asyncio
async def test_per_type_cadence_routes_events_to_their_own_digest_window(
    db, monkeypatch
):
    """One subscriber, two cadences, two independent windows.

    `status_changed` is daily and its window has elapsed. `topic_match` is
    weekly and its window has not. The daily batch drains; the weekly one stays
    withheld; and only the daily CLOCK moves. A single scalar clock could not
    express this, which is why `last_digest_at` is a per-cadence map.
    """
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"buckets_{run}@example.com"
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid, tenant_key = await _create_subscriber(
            conn,
            email,
            cadences={"status_changed": "daily", "topic_match": "weekly"},
            last_digest_at={
                # 25h since the daily digest: due.
                "daily": (now - datetime.timedelta(hours=25)).isoformat(),
                # 25h since the weekly one: nowhere near due (168h window).
                "weekly": (now - datetime.timedelta(hours=25)).isoformat(),
            },
        )
        bill = await _seed_bill(conn, f"HB{4600 + int(run, 16) % 60}", status="READ")
        e_daily = await _add_event(conn, tenant_key, bill, "status_changed", now)
        e_weekly = await _add_event(
            conn, tenant_key, bill, "topic_match", now, {"matched_terms": ["water"]}
        )
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, e_daily) is True
        assert await _dispatched(conn, e_weekly) is False
        clocks = json.loads(
            await conn.fetchval(
                "SELECT last_digest_at::text FROM email_subscribers WHERE id=$1", sid
            )
        )
        daily_clock = datetime.datetime.fromisoformat(clocks["daily"])
        weekly_clock = datetime.datetime.fromisoformat(clocks["weekly"])
        # The daily bucket drained, so its clock moved to ~now. The weekly one
        # never ran, so its clock is untouched — a shared clock would have
        # silently reset the weekly window here and delayed that digest a
        # further seven days.
        assert (now - daily_clock).total_seconds() < 300
        assert (now - weekly_clock).total_seconds() > 3600
    finally:
        await conn.close()
    # ONE email, carrying only the daily bucket.
    assert sends["to"] == [email]


@pytest.mark.asyncio
async def test_withheld_events_survive_the_retirement_sweep(db, monkeypatch):
    """The retirement horizon has to cover a subscriber's cadence, or the sweep
    stamps a withheld backlog `dispatched_at` before the window ever comes due.
    That is silent mail loss, and it is the failure the horizon exists for."""
    _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"horizon_{run}@example.com"
    now = datetime.datetime.now(datetime.UTC)
    # Older than the 48h recency floor, well inside a weekly window plus grace.
    old = now - datetime.timedelta(hours=72)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        _, tenant_key = await _create_subscriber(
            conn,
            email,
            cadences={"status_changed": "weekly"},
            last_digest_at={"weekly": (now - datetime.timedelta(hours=1)).isoformat()},
        )
        bill = await _seed_bill(conn, f"HB{4700 + int(run, 16) % 60}", status="READ")
        eid = await _add_event(conn, tenant_key, bill, "status_changed", old)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        # Not swept, not sent: still waiting for the weekly window.
        assert await _dispatched(conn, eid) is False
    finally:
        await conn.close()


# ── 6. The existing two paths are untouched ────────────────────────────────


@pytest.mark.asyncio
async def test_the_tenant_passes_do_not_see_subscriber_events(db, monkeypatch):
    """A subscriber's reserved tenant key is invisible to the tenant fan-out,
    because that pass INNER JOINs `tenant_watch_settings` and a subscriber
    never has a row there. If this ever fails, a subscriber's mail is going out
    twice."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    email = f"nodouble_{run}@example.com"
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        _, tenant_key = await _create_subscriber(
            conn, email, cadences={"status_changed": "immediate"}
        )
        bill = await _seed_bill(conn, f"HB{4800 + int(run, 16) % 60}", status="READ")
        await _add_event(conn, tenant_key, bill, "status_changed", now)
        assert await conn.fetchval(
            "SELECT count(*) FROM tenant_watch_settings WHERE tenant_key = $1",
            tenant_key,
        ) == 0
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    # Exactly one email, from exactly one pass.
    assert sends["to"] == [email]


@pytest.mark.asyncio
async def test_an_account_holder_is_unaffected_by_the_new_source(db, monkeypatch):
    """The per-user pass still behaves exactly as it did. Seeded alongside a
    subscriber so a regression that crossed the two would show up here."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        uid = await _create_user(conn, f"es_user_{run}", email_enabled=True)
        user_email = f"es_user_{run}@example.com"
        sub_email = f"es_sub_{run}@example.com"
        _, tenant_key = await _create_subscriber(
            conn, sub_email, cadences={"status_changed": "immediate"}
        )
        bill = await _seed_bill(conn, f"HB{4900 + int(run, 16) % 60}", status="READ")
        e_user = await conn.fetchval(
            "INSERT INTO alert_events (id, user_id, bill_id, event_type, payload, "
            "created_at) VALUES ($1, $2, $3, 'status_changed', '{}'::jsonb, $4) "
            "RETURNING id",
            uuid.uuid4(), uid, bill, now,
        )
        e_sub = await _add_event(conn, tenant_key, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _dispatched(conn, e_user) is True
        assert await _dispatched(conn, e_sub) is True
    finally:
        await conn.close()
    assert sorted(sends["to"]) == sorted([user_email, sub_email])


# ── 7. The emitters already target a subscriber ────────────────────────────


@pytest.mark.asyncio
async def test_the_topic_emitter_targets_a_subscriber_with_no_changes(db):
    """The load-bearing claim of the model: because a subscriber's watches live
    in `tenant_watch_subscriptions`, every existing emitter fans out to them
    with no emission code duplicated. Proven against the real emitter."""
    run = uuid.uuid4().hex[:8]
    email = f"emit_{run}@example.com"
    term = f"zzterm{run}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        _, tenant_key = await _create_subscriber(
            conn, email, cadences={"topic_match": "immediate"}
        )
        await conn.execute(
            "INSERT INTO tenant_watch_subscriptions "
            "  (id, tenant_key, item_type, jurisdiction, topic_terms) "
            "VALUES ($1, $2, 'topic', 'AR', $3::jsonb)",
            uuid.uuid4(), tenant_key, json.dumps([term]),
        )
        # Filed AFTER the watch existed, which is the emitter's no-backfill
        # rule; a bill that predates the watch must never replay.
        sid = await conn.fetchval("SELECT id FROM sessions WHERE code='2025R'")
        bill = uuid.uuid4()
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, "
            "  bill_number, title, disposition, introduced_date) "
            "VALUES ($1, $2, $3, 'H', 'HB', 9911, $4, 'pending', CURRENT_DATE)",
            bill, sid, f"HB99{run[:2]}", f"An act concerning {term} matters",
        )
    finally:
        await conn.close()

    await emitters.emit_topic_match_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT count(*) FROM alert_events "
            "WHERE tenant_key = $1 AND event_type = 'topic_match' AND bill_id = $2",
            tenant_key, bill,
        ) == 1
        await conn.execute("DELETE FROM alert_events WHERE bill_id = $1", bill)
        await conn.execute("DELETE FROM bills WHERE id = $1", bill)
    finally:
        await conn.close()


# ── Lockstep guards ────────────────────────────────────────────────────────


def test_every_subscribable_type_appears_in_exactly_one_alert_row():
    """The six-row collapse is the ONLY surface a subscriber sets cadence from,
    so a type missing from it would be permanently unreachable — stuck at `off`
    with no control that could turn it on."""
    seen: list[str] = []
    for _key, _label, event_types in email_prefs.ALERT_ROWS:
        seen.extend(event_types)
    assert sorted(seen) == sorted(notifier.SUBSCRIBABLE_EVENT_TYPES)
    assert len(seen) == len(set(seen))


def test_default_cadences_cover_every_subscribable_type():
    """A signup default that missed a type would leave it silently off for
    every new subscriber, which reads as "the product does not do that"."""
    assert sorted(DEFAULT_EVENT_CADENCES) == sorted(
        notifier.SUBSCRIBABLE_EVENT_TYPES
    )
    assert set(DEFAULT_EVENT_CADENCES.values()) <= set(SUBSCRIBER_CADENCES)


def test_validate_event_cadences_rejects_unknown_keys_and_values():
    """Both halves matter. An unknown TYPE could turn on the clerk firehose the
    notifier's allowlists exclude on purpose; an unknown CADENCE reads as zero
    hours in SQL, which means always due."""
    with pytest.raises(ValueError):
        validate_event_cadences({"action_added": "daily"})
    with pytest.raises(ValueError):
        validate_event_cadences({"status_changed": "hourly"})
    # `off` is stored as absence, so the map round-trips without it.
    assert validate_event_cadences(
        {"status_changed": "daily", "vote_recorded": CADENCE_OFF}
    ) == {"status_changed": "daily"}


# ── Signup ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_signup_creates_an_unconfirmed_subscriber_and_sends_one_email(
    public_client, monkeypatch
):
    """The public signup surface: no token, no account, and it creates a
    subscriber who is NOT yet mailable. It also throttles a repeat submission,
    which is what stops it being a mail-bomb aimed at a stranger's inbox."""
    sent = _patch_signup(monkeypatch)

    run = uuid.uuid4().hex[:8]
    email = f"Signup_{run}@Example.com"

    r = public_client.post("/api/email/subscribers", data={"email": email})
    assert r.status_code == 200
    assert r.json() == {"status": "pending_confirmation"}

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        row = await conn.fetchrow(
            "SELECT id, email, tenant_key, confirmed_at, confirmation_sent_at, "
            "       event_cadences::text AS cadences "
            "FROM email_subscribers WHERE lower(email) = $1",
            email.lower(),
        )
        assert row is not None
        # Normalized on the way in, so the token subject, the suppression key
        # and every send-time comparison are the same string.
        assert row["email"] == email.lower()
        assert row["tenant_key"].startswith("sub:")
        assert row["confirmed_at"] is None
        assert row["confirmation_sent_at"] is not None
        # The signup defaults, not an empty map: someone who changes nothing
        # still gets a good product once they confirm.
        assert json.loads(row["cadences"]) == {
            k: v for k, v in DEFAULT_EVENT_CADENCES.items() if v != CADENCE_OFF
        }
    finally:
        await conn.close()

    assert sent == [email.lower()]

    # Resubmitted inside the throttle window: no second email, and the row is
    # untouched rather than reset.
    r = public_client.post("/api/email/subscribers", data={"email": email})
    assert r.status_code == 200
    assert sent == [email.lower()]


@pytest.mark.asyncio
async def test_signup_never_reveals_whether_an_address_is_known(
    public_client, monkeypatch
):
    """Same body for a malformed address, a brand-new one, and one that
    unsubscribed. Any difference turns this route into an oracle for who is
    subscribed, which is precisely the enumeration the signed tokens prevent.

    A suppressed address is also NOT resurrected: someone who unsubscribed says
    otherwise on their preferences page, not by a third party typing their
    address into a signup box.
    """
    sent = _patch_signup(monkeypatch)

    run = uuid.uuid4().hex[:8]
    gone = f"gonesignup_{run}@example.com"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _suppress(conn, gone)
    finally:
        await conn.close()

    bodies = []
    for value in ("not-an-email", gone, f"fresh_{run}@example.com"):
        r = public_client.post("/api/email/subscribers", data={"email": value})
        assert r.status_code == 200
        bodies.append(r.json())
    assert bodies[0] == bodies[1] == bodies[2] == {"status": "pending_confirmation"}

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT count(*) FROM email_subscribers WHERE lower(email) = $1", gone
        ) == 0
        assert await conn.fetchval(
            "SELECT count(*) FROM email_subscribers WHERE lower(email) = $1",
            f"fresh_{run}@example.com",
        ) == 1
    finally:
        await conn.close()

    # Only the fresh address was mailed.
    assert sent == [f"fresh_{run}@example.com"]
