"""Notifier dispatch POLICY — the gates that stop the email flood.

DB-backed (unlike test_notifier_throttle, which stubs the session): seeds real
users + bill + alert_events and asserts which rows the dispatch SELECT actually
picks up. Proves:
  1. Only EMAILABLE_EVENT_TYPES email — the action_added firehose is excluded.
  2. Recency floor — events older than alert_dispatch_floor_hours never send
     (the historical-backlog guard from the 2026-06-09 flood).
  3. email_enabled gate — a user with the account toggle OFF gets no email.
  4. NULL-email gate — opted-in users without an address are never selected.
Plus the retirement sweep: undispatched rows older than the floor get
dispatched_at stamped (no email) so the outbox/partial-index stay bounded
and a raised floor can't replay the backlog.

_render_email and the Resend send are stubbed; ground truth is which
alert_events rows end up with dispatched_at set after the run, and how many
sends were attempted (a swept row has dispatched_at set but zero sends).
"""

import datetime
import json
import types
import typing
import uuid

import asyncpg
import pytest

from legtrack_platform.email_subscribers import legacy_to_cadences
from legtrack_platform.models import EmailCadence
from legtrack_platform.workers import notifier
from tests.conftest import TEST_DB_DSN

_DEFAULT_EMAIL = object()


async def _create_user(
    conn,
    clerk_id: str,
    *,
    email_enabled: bool,
    email=_DEFAULT_EMAIL,
    event_types: list[str] | None = None,
    cadence: str = "immediate",
    cadences: dict[str, str] | None = None,
    last_digest_at: datetime.datetime | None = None,
) -> uuid.UUID:
    """Seeds the per-type cadence map from the older scalar arguments.

    The signature still speaks `event_types` + `cadence` because that is how
    these tests describe a subscriber, and because saying it that way keeps
    them readable. Underneath it writes `email_event_cadences`, using the same
    translation migration 0044 applies: the given cadence for every enabled
    type, nothing (which reads as `off`) for the rest.

    `event_types=None` means every emailable type, the old NULL allowlist.
    Pass a list (possibly empty) to narrow.

    `last_digest_at=None` leaves that bucket's clock absent — "never sent",
    which means a non-immediate subscriber is due on the very next poll. Pass a
    timestamp to place them inside or beyond their window.

    Pass `cadences=` instead for a genuinely MIXED map, which is the thing the
    scalar arguments cannot express.
    """
    if email is _DEFAULT_EMAIL:
        email = f"{clerk_id}@example.com"
    if cadences is None:
        cadences = legacy_to_cadences(cadence, event_types)
    # One clock per bucket, keyed by cadence — `users.email_digest_clocks`
    # mirrors `email_subscribers.last_digest_at`.
    clocks = {}
    if last_digest_at is not None:
        for c in set(cadences.values()):
            if c != "immediate":
                clocks[c] = last_digest_at.isoformat()
    uid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO users "
        "  (id, clerk_user_id, email, email_enabled, "
        "   email_event_cadences, email_digest_clocks) "
        "VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb) "
        "ON CONFLICT (clerk_user_id) DO UPDATE SET "
        "  email_enabled = EXCLUDED.email_enabled, "
        "  email_event_cadences = EXCLUDED.email_event_cadences, "
        "  email_digest_clocks = EXCLUDED.email_digest_clocks",
        uid,
        clerk_id,
        email,
        email_enabled,
        json.dumps(cadences),
        json.dumps(clocks),
    )
    row = await conn.fetchrow("SELECT id FROM users WHERE clerk_user_id = $1", clerk_id)
    return row["id"]


async def _seed_bill(conn, bill_number: str, *, status: str | None = None) -> uuid.UUID:
    sid_row = await conn.fetchrow("SELECT id FROM sessions WHERE code='2025R'")
    if sid_row is None:
        sid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) "
            "VALUES ($1, '2025R', 2025, 'regular', '2025 Regular Session')",
            sid,
        )
        sid_v = sid
    else:
        sid_v = sid_row["id"]
    bid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO bills "
        "  (id, session_id, bill_id, chamber, bill_type, bill_number, title, disposition) "
        "VALUES ($1, $2, $3, 'H', 'HB', $4, 'Test', 'pending') "
        "ON CONFLICT (session_id, bill_id) DO NOTHING",
        bid, sid_v, bill_number, int(bill_number[2:]),
    )
    row = await conn.fetchrow(
        "SELECT b.id FROM bills b JOIN sessions s ON s.id=b.session_id "
        "WHERE b.bill_id=$1 AND s.code='2025R'",
        bill_number,
    )
    if status is not None:
        await conn.execute(
            "UPDATE bills SET status=$2, last_action_date=now() WHERE id=$1",
            row["id"], status,
        )
    return row["id"]


async def _add_event(
    conn, user_id, bill_id, event_type, created_at, payload: dict | None = None
) -> uuid.UUID:
    eid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO alert_events "
        "  (id, user_id, bill_id, event_type, payload, created_at, dispatched_at) "
        "VALUES ($1, $2, $3, $4, $6::jsonb, $5, NULL)",
        eid, user_id, bill_id, event_type, created_at,
        json.dumps(payload or {}),
    )
    return eid


def _patch(monkeypatch):
    sends = {"n": 0, "to": [], "subjects": [], "bodies": []}

    async def fake_send(*a, **k):
        sends["n"] += 1
        sends["to"].append(a[3])  # (api_key, from, name, to, subject, html, text)
        sends["subjects"].append(a[4])
        sends["bodies"].append(a[6])
        return True

    async def fake_sleep(_s):
        pass

    monkeypatch.setattr(notifier.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(notifier, "_send_via_resend", fake_send)
    monkeypatch.setattr(notifier, "_render_email", lambda row, recipient: ("s", "h", "t"))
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


@pytest.mark.asyncio
async def test_dispatch_gates_event_type_recency_and_optin(db, monkeypatch):
    """Across one run, only the qualifying + recent + opted-in event dispatches."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)
    old = now - datetime.timedelta(hours=72)  # beyond the 48h floor

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u_on = await _create_user(conn, f"np_on_{run}", email_enabled=True)
        u_off = await _create_user(conn, f"np_off_{run}", email_enabled=False)
        bill = await _seed_bill(conn, f"HB{7000 + int(run, 16) % 2000}")

        # The one that SHOULD send: qualifying type, recent, opted-in user.
        e_good = await _add_event(conn, u_on, bill, "status_changed", now)
        # Excluded by event-type gate (the action firehose).
        e_action = await _add_event(conn, u_on, bill, "action_added", now)
        # Excluded by recency floor (qualifying type but stale).
        e_old = await _add_event(conn, u_on, bill, "amendment_filed", old)
        # Excluded by the opt-in gate (qualifying + recent but user OFF).
        e_optout = await _add_event(conn, u_off, bill, "agenda_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        async def dispatched(eid):
            return await conn.fetchval(
                "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", eid
            )

        assert await dispatched(e_good) is True
        assert await dispatched(e_action) is False
        # Stale row: RETIRED by the sweep (dispatched_at stamped, no email).
        # The sends count below is the proof the floor gate held.
        assert await dispatched(e_old) is True
        assert await dispatched(e_optout) is False
    finally:
        await conn.close()

    assert sends["n"] == 1  # exactly one email left the building


@pytest.mark.asyncio
async def test_sweep_retires_stale_undispatched_events(db, monkeypatch):
    """An undispatched event older than the floor gets dispatched_at stamped
    by the retirement sweep — and no email is attempted for it."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    old = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=72)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        # Opted-in user + emailable type: the ONLY thing excluding this row
        # from email is the recency floor, so the sweep is what must catch it.
        u_on = await _create_user(conn, f"np_sweep_{run}", email_enabled=True)
        bill = await _seed_bill(conn, f"HB{5000 + int(run, 16) % 1000}")
        e_stale = await _add_event(conn, u_on, bill, "status_changed", old)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1",
            e_stale,
        ) is True
    finally:
        await conn.close()

    # Retired, not emailed — nothing went to this user's address.
    assert f"np_sweep_{run}@example.com" not in sends["to"]


@pytest.mark.asyncio
async def test_null_email_user_not_selected(db, monkeypatch):
    """Opted-in user with email IS NULL: their fresh emailable event is never
    selected (no send, no dispatched_at) and can't starve the batch — it stays
    pending until it ages past the floor, then the sweep retires it."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u_null = await _create_user(
            conn, f"np_null_{run}", email_enabled=True, email=None
        )
        bill = await _seed_bill(conn, f"HB{6000 + int(run, 16) % 1000}")
        e_fresh = await _add_event(conn, u_null, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        # Fresh + NULL email: skipped by the WHERE, untouched by the sweep.
        assert await conn.fetchval(
            "SELECT dispatched_at FROM alert_events WHERE id=$1", e_fresh
        ) is None
        # Age it past the floor; the sweep should now retire it.
        await conn.execute(
            "UPDATE alert_events SET created_at = now() - interval '72 hours' "
            "WHERE id=$1",
            e_fresh,
        )
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1",
            e_fresh,
        ) is True
    finally:
        await conn.close()

    assert sends["n"] == 0  # nothing ever sent for the NULL-email user


@pytest.mark.asyncio
async def test_emailable_set_matches_intent(db):
    """Guard the allowlist so a future edit can't silently re-add the firehose."""
    assert set(notifier.EMAILABLE_EVENT_TYPES) == {
        "status_changed",
        "hearing_scheduled",
        "amendment_filed",
        "agenda_changed",
        "agenda_amendment",
        "vote_recorded",
        # One individual important bill action, behind
        # IMPORTANT_ACTION_ALERTS_ENABLED (migration 20261028b).
        "important_action",
        "fiscal_impact_posted",
        "topic_match",
        # Interim intelligence feed (migration 0034).
        "agenda_published",
        "agenda_revised",
        "recommended_for_study",
        # Wave 106Q, policy-routed: emailable, but only through the
        # notification ledger, never by this module's passes.
        "watchlist_bill_added",
        "new_bill_filed",
    }
    assert set(notifier._LEGACY_PASS_EVENT_TYPES) == set(notifier.SUBSCRIBABLE_EVENT_TYPES) - {
        "watchlist_bill_added",
        "new_bill_filed",
    }
    assert "action_added" not in notifier.EMAILABLE_EVENT_TYPES
    assert "version_added" not in notifier.EMAILABLE_EVENT_TYPES


@pytest.mark.asyncio
async def test_tenant_fanout_resolves_optin_and_retires_empty(db, monkeypatch):
    """Tenant rows fan out to the synced members — but ONLY those whose
    substrate account has email_enabled (opt-in enforced at send time, not
    sync time). A tenant row with zero resolvable recipients is retired
    (stamped, no send) instead of starving the batch."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _create_user(conn, f"np_tf_on_{run}", email_enabled=True)
        await _create_user(conn, f"np_tf_off_{run}", email_enabled=False)
        bill = await _seed_bill(conn, f"HB{9300 + int(run, 16) % 80}")

        tenant_a = f"np_tf_a_{run}"   # has one opted-in + one opted-out member
        tenant_b = f"np_tf_b_{run}"   # no members at all
        import json as _json
        for tk, ids in ((tenant_a, [f"np_tf_on_{run}", f"np_tf_off_{run}"]), (tenant_b, [])):
            await conn.execute(
                "INSERT INTO tenant_watch_settings (tenant_key, notify_clerk_user_ids) "
                "VALUES ($1, $2::jsonb)",
                tk, _json.dumps(ids),
            )
        e_a = uuid.uuid4()
        e_b = uuid.uuid4()
        for eid, tk in ((e_a, tenant_a), (e_b, tenant_b)):
            await conn.execute(
                "INSERT INTO alert_events "
                "  (id, tenant_key, bill_id, event_type, payload, created_at) "
                "VALUES ($1, $2, $3, 'topic_match', '{\"matched_terms\": [\"x\"]}'::jsonb, $4)",
                eid, tk, bill, now,
            )
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        async def dispatched(eid):
            return await conn.fetchval(
                "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", eid
            )

        assert await dispatched(e_a) is True   # sent + stamped
        assert await dispatched(e_b) is True   # retired (no recipients)
    finally:
        await conn.close()

    # Exactly one email: the opted-in member. The opted-out member and the
    # empty tenant never reached Resend.
    assert sends["to"] == [f"np_tf_on_{run}@example.com"]


@pytest.mark.asyncio
async def test_live_only_events_suppressed_on_terminal_bill(db, monkeypatch):
    """Gate 5 (bill liveness): a fresh `amendment_filed` on a bill already in a
    terminal disposition is a backfill artifact and never emails — but
    `status_changed` (the death notice itself) on the same bill still does.

    Regression for the 2026-06-12 bug: tracking a Sine-Die'd bill emailed its
    year-old amendment as if it were news.
    """
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u_on = await _create_user(conn, f"np_live_{run}", email_enabled=True)
        bill = await _seed_bill(conn, f"HB{8000 + int(run, 16) % 1500}")
        # Bill is dead — _seed_bill defaults to 'pending', so flip it.
        await conn.execute(
            "UPDATE bills SET disposition='died_at_sine_die' WHERE id=$1", bill
        )
        # Both fresh + emailable + opted-in. Only the liveness gate separates them.
        e_amend = await _add_event(conn, u_on, bill, "amendment_filed", now)
        e_status = await _add_event(conn, u_on, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        async def dispatched(eid):
            return await conn.fetchval(
                "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", eid
            )

        # Live-only event on a dead bill: suppressed (left undispatched, no email).
        assert await dispatched(e_amend) is False
        # The terminal-transition notice still emails.
        assert await dispatched(e_status) is True
    finally:
        await conn.close()

    assert sends["n"] == 1  # only the status_changed email went out


@pytest.mark.asyncio
async def test_topic_match_excluded_from_per_event_passes(db):
    """topic_match must NOT ride the per-event passes (it's digest-only), but it
    stays in the emailable allowlist — it's still emailable, just batched."""
    assert "topic_match" in notifier.EMAILABLE_EVENT_TYPES
    assert "topic_match" not in notifier._PER_EVENT_EMAILABLE
    assert "topic_match" not in notifier._MEETING_PER_EVENT_EMAILABLE
    # The other emailable types are untouched by the exclusion.
    assert "status_changed" in notifier._PER_EVENT_EMAILABLE
    assert "document_added" in notifier._MEETING_PER_EVENT_EMAILABLE


@pytest.mark.asyncio
async def test_topic_match_batched_into_single_digest(db, monkeypatch):
    """A burst of topic_match hits for one recipient collapses into ONE digest
    email (not one per filing) — and every batched row is stamped dispatched.

    Regression for the 2026-07-06 flood: a filing day fanned out dozens of
    near-identical "new filing matches your watch terms" alerts.
    """
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u_on = await _create_user(conn, f"np_tm_{run}", email_enabled=True)
        eids = []
        for i in range(3):
            bill = await _seed_bill(conn, f"HB{4100 + (int(run, 16) + i) % 60}")
            eids.append(await _add_event(conn, u_on, bill, "topic_match", now))
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for eid in eids:
            assert await conn.fetchval(
                "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", eid
            ) is True
    finally:
        await conn.close()

    # THE POINT: three filings, exactly one email to the one opted-in recipient.
    recipient = f"np_tm_{run}@example.com"
    assert sends["to"].count(recipient) == 1


# ── Cross-type digest renderer (story 3.2) ─────────────────────────────────
# The digest is now rendered by the cross-type renderer. Rendering itself is
# covered by the pure-unit test_digest_renderer; these two guard the seam —
# nothing a subscriber can opt into is unrenderable, and the rewire changed no
# dispatch behavior.


def test_every_subscribable_type_has_a_digest_group():
    """Every type a subscriber can opt into maps to exactly one display group.
    An unmapped type would silently vanish from that subscriber's digest."""
    for event_type in notifier.SUBSCRIBABLE_EVENT_TYPES:
        assert event_type in notifier.DIGEST_GROUPS, event_type
        assert notifier.DIGEST_GROUPS[event_type] in notifier.DIGEST_GROUP_ORDER
    # Anything outside the map still has a home rather than being dropped.
    assert notifier.DIGEST_OTHER_GROUP in notifier.DIGEST_GROUP_ORDER


@pytest.mark.asyncio
async def test_digest_rewire_keeps_one_email_per_recipient(db, monkeypatch):
    """After the rewire the shipped topic_match path is unchanged: each
    recipient still gets exactly ONE email, with today's subject wording, and
    every batched row is still stamped dispatched."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u_a = await _create_user(conn, f"np_dg_a_{run}", email_enabled=True)
        u_b = await _create_user(conn, f"np_dg_b_{run}", email_enabled=True)
        eids = []
        for i in range(2):
            bill = await _seed_bill(
                conn, f"HB{4200 + (int(run, 16) + i) % 60}", status="READ FIRST TIME"
            )
            payload = {"matched_terms": ["water rights"]}
            eids.append(await _add_event(conn, u_a, bill, "topic_match", now, payload))
            eids.append(await _add_event(conn, u_b, bill, "topic_match", now, payload))
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for eid in eids:
            assert await conn.fetchval(
                "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", eid
            ) is True
    finally:
        await conn.close()

    for who in (f"np_dg_a_{run}@example.com", f"np_dg_b_{run}@example.com"):
        assert sends["to"].count(who) == 1
    assert sends["subjects"].count("2 new filings match your watch terms") == 2

    # The queries must actually SELECT the provenance the renderer promises.
    # Since the digest redesign a routine row shows a date and hides the raw
    # action behind its source link, so the observable moved: the ArkLeg link
    # proves b.bill_id and the session code came back, and the date column
    # proves b.last_action_date did. (b.status still matters, since it renders
    # inline in the NEEDS YOU TODAY block, but a topic_match on a bill with no
    # meeting never reaches that block.) `e.event_type` is asserted separately
    # by test_digest_dispatch_reads_the_rows_own_event_type: it is what picks
    # the wording branch, so a batch of any other type would otherwise read as
    # a watch-term match.
    body = next(
        b for to, b in zip(sends["to"], sends["bodies"], strict=True)
        if to == f"np_dg_a_{run}@example.com"
    )
    assert "New filing matches your watch" in body
    assert "Matched terms: water rights" in body
    assert "Verify on ArkLeg: https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F" in body
    assert "Bills/Detail" not in body
    today_ct = datetime.datetime.now(tz=notifier.CT).strftime("%b %-d")
    assert f"({today_ct})" in body


# ── Per-type opt-in (story 3.1) ────────────────────────────────────────────
# users.email_event_types / tenant_watch_settings.notify_event_types narrow
# WHICH types email. NULL (every pre-existing row) means all of them, so the
# gate is inert until someone opts down. Cadence (story 3.3) withholds
# non-immediate subscribers from these passes; the drain is covered in
# tests/test_digest_drain.py.


@pytest.mark.asyncio
async def test_subscribable_set_excludes_the_firehose(db):
    """The opt-in menu is the union of the two emailable allowlists — so
    narrowing can only ever REMOVE types, never re-admit the clerk firehose."""
    assert set(notifier.SUBSCRIBABLE_EVENT_TYPES) == set(
        notifier.EMAILABLE_EVENT_TYPES
    ) | set(notifier.MEETING_EMAILABLE_EVENT_TYPES)
    assert "action_added" not in notifier.SUBSCRIBABLE_EVENT_TYPES
    assert "version_added" not in notifier.SUBSCRIBABLE_EVENT_TYPES
    # Sorted + deduped so the API echoes a stable menu.
    assert list(notifier.SUBSCRIBABLE_EVENT_TYPES) == sorted(
        set(notifier.SUBSCRIBABLE_EVENT_TYPES)
    )


@pytest.mark.asyncio
async def test_null_event_types_emails_every_type(db, monkeypatch):
    """The default (NULL allowlist) is today's behavior exactly: both
    emailable events still send."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"np_all_{run}", email_enabled=True)
        bill = await _seed_bill(conn, f"HB{3000 + int(run, 16) % 200}")
        e_status = await _add_event(conn, u, bill, "status_changed", now)
        e_hearing = await _add_event(conn, u, bill, "hearing_scheduled", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for eid in (e_status, e_hearing):
            assert await conn.fetchval(
                "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", eid
            ) is True
    finally:
        await conn.close()

    assert sends["to"].count(f"np_all_{run}@example.com") == 1


@pytest.mark.asyncio
async def test_user_event_type_optout_narrows_sends(db, monkeypatch):
    """A user who allowlists only status_changed gets that one email; the
    hearing_scheduled row is never selected (stays undispatched) and the
    existing sweep retires it once it ages past the floor."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(
            conn, f"np_narrow_{run}", email_enabled=True,
            event_types=["status_changed"],
        )
        bill = await _seed_bill(conn, f"HB{3200 + int(run, 16) % 200}")
        e_status = await _add_event(conn, u, bill, "status_changed", now)
        e_hearing = await _add_event(conn, u, bill, "hearing_scheduled", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", e_status
        ) is True
        assert await conn.fetchval(
            "SELECT dispatched_at FROM alert_events WHERE id=$1", e_hearing
        ) is None
        # Age the excluded row past the floor: the EXISTING sweep retires it.
        await conn.execute(
            "UPDATE alert_events SET created_at = now() - interval '72 hours' "
            "WHERE id=$1",
            e_hearing,
        )
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", e_hearing
        ) is True
    finally:
        await conn.close()

    assert sends["to"].count(f"np_narrow_{run}@example.com") == 1


@pytest.mark.asyncio
async def test_empty_event_type_list_sends_nothing(db, monkeypatch):
    """`[]` is a real all-off, distinct from NULL: no email of any type, and
    the rows retire normally once stale."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(
            conn, f"np_empty_{run}", email_enabled=True, event_types=[]
        )
        bill = await _seed_bill(conn, f"HB{3400 + int(run, 16) % 200}")
        e_status = await _add_event(conn, u, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT dispatched_at FROM alert_events WHERE id=$1", e_status
        ) is None
        # Age it so the existing sweep retires it: the shared test DB must not
        # be left holding an undispatched row that a later test would count.
        await conn.execute(
            "UPDATE alert_events SET created_at = now() - interval '72 hours' "
            "WHERE id=$1",
            e_status,
        )
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", e_status
        ) is True
    finally:
        await conn.close()

    assert f"np_empty_{run}@example.com" not in sends["to"]


@pytest.mark.asyncio
async def test_tenant_event_type_optout_retires_row(db, monkeypatch):
    """A tenant that allowlists only topic_match resolves ZERO recipients for
    a status_changed row — so it takes the existing zero-recipient path and is
    retired (stamped, no send) rather than lingering in the outbox."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _create_user(conn, f"np_tt_{run}", email_enabled=True)
        bill = await _seed_bill(conn, f"HB{3600 + int(run, 16) % 200}")
        tk = f"np_tt_tenant_{run}"
        await conn.execute(
            "INSERT INTO tenant_watch_settings "
            "  (tenant_key, notify_clerk_user_ids, notify_event_types) "
            "VALUES ($1, $2::jsonb, $3::jsonb)",
            tk, json.dumps([f"np_tt_{run}"]), json.dumps(["topic_match"]),
        )
        eid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO alert_events "
            "  (id, tenant_key, bill_id, event_type, payload, created_at) "
            "VALUES ($1, $2, $3, 'status_changed', '{}'::jsonb, $4)",
            eid, tk, bill, now,
        )
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", eid
        ) is True   # retired, not sent
    finally:
        await conn.close()

    assert f"np_tt_{run}@example.com" not in sends["to"]


@pytest.mark.asyncio
async def test_clerk_resolved_member_optout_drops_only_that_address(db, monkeypatch):
    """A tenant member's OWN allowlist is honored inside the tenant fan-out:
    the member who excluded the type is dropped, the other still gets it, and
    the row still stamps."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _create_user(conn, f"np_cm_all_{run}", email_enabled=True)
        await _create_user(
            conn, f"np_cm_narrow_{run}", email_enabled=True,
            event_types=["topic_match"],
        )
        bill = await _seed_bill(conn, f"HB{3800 + int(run, 16) % 200}")
        tk = f"np_cm_tenant_{run}"
        await conn.execute(
            "INSERT INTO tenant_watch_settings (tenant_key, notify_clerk_user_ids) "
            "VALUES ($1, $2::jsonb)",
            tk, json.dumps([f"np_cm_all_{run}", f"np_cm_narrow_{run}"]),
        )
        eid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO alert_events "
            "  (id, tenant_key, bill_id, event_type, payload, created_at) "
            "VALUES ($1, $2, $3, 'status_changed', '{}'::jsonb, $4)",
            eid, tk, bill, now,
        )
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", eid
        ) is True
    finally:
        await conn.close()

    assert f"np_cm_all_{run}@example.com" in sends["to"]
    assert f"np_cm_narrow_{run}@example.com" not in sends["to"]


def test_every_cadence_value_has_a_window():
    """The cadence enum lives in four places — the `EmailCadence` Literal, the
    0040 CHECK constraint, `_CADENCE_WINDOW_HOURS`, and the drain's SQL CASE
    (now built FROM that dict, so it can't drift on its own).

    A value added to the Literal but not to the window map would read as 0
    hours in SQL: always due, drained every single poll, and the retirement
    horizon never widened for it — silent over-mailing plus mail loss. Same
    spirit as the DIGEST_GROUPS / SUBSCRIBABLE_EVENT_TYPES guards above.
    """
    assert set(notifier._CADENCE_WINDOW_HOURS) == set(typing.get_args(EmailCadence))
    # `immediate` is the one that must stay at zero: it never withholds.
    assert notifier._CADENCE_WINDOW_HOURS["immediate"] == 0
    # Every other cadence is a real window, and each one has a bound parameter
    # in the generated CASE.
    for cadence, hours in notifier._CADENCE_WINDOW_HOURS.items():
        if cadence == "immediate":
            continue
        assert hours > 0, cadence
        assert f":cad_h_{cadence}" in notifier._due_interval_sql("u.email_cadence")
        assert notifier._CADENCE_WINDOW_PARAMS[f"cad_h_{cadence}"] == hours


@pytest.mark.asyncio
async def test_cadence_withholds_only_non_immediate_subscribers(db, monkeypatch):
    """Story 3.3's gate 7, from the immediate side.

    An `immediate` subscriber's send and stamp are exactly what they were
    before cadence became a gate. A `daily` subscriber who is NOT yet due gets
    nothing at all from this poll — no per-event email, no digest — and their
    event stays undispatched for their window (the drain owns it; see
    tests/test_digest_drain.py). Withholding without that drain would be
    silent mail loss, which is why 3.1 left cadence inert.
    """
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill = await _seed_bill(conn, f"HB{4200 + int(run, 16) % 200}")
        u_imm = await _create_user(
            conn, f"np_cad_immediate_{run}", email_enabled=True, cadence="immediate"
        )
        # Clock set to now: inside their 24h window, so not due this poll.
        u_daily = await _create_user(
            conn, f"np_cad_daily_{run}", email_enabled=True, cadence="daily",
            last_digest_at=now,
        )
        e_imm = await _add_event(conn, u_imm, bill, "status_changed", now)
        e_daily = await _add_event(conn, u_daily, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", e_imm
        ) is True
        # Withheld, not dropped: still undispatched, waiting for the drain.
        assert await conn.fetchval(
            "SELECT dispatched_at FROM alert_events WHERE id=$1", e_daily
        ) is None
    finally:
        # Cleanup runs even when an assertion above fails: leave the shared
        # test DB with no non-immediate subscriber, so the retirement horizon
        # stays at the plain floor for the tests after this one. Inside the
        # `try` a failed assert would leak a cadence subscriber and widen the
        # horizon globally.
        try:
            await conn.execute(
                "UPDATE users SET email_cadence='immediate' WHERE id=$1", u_daily
            )
            await conn.execute("DELETE FROM alert_events WHERE id=$1", e_daily)
        finally:
            await conn.close()

    assert sends["to"] == [f"np_cad_immediate_{run}@example.com"]


@pytest.mark.asyncio
async def test_meeting_keyed_tenant_pass_honours_type_optin(db, monkeypatch):
    """The meeting-keyed (bill-less) tenant pass must run AND respect the
    tenant allowlist.

    Regression guard: this pass shares `_tenant_recipients` with the bill-keyed
    pass, so its SELECT must carry `tws.notify_event_types` too. When it didn't,
    the whole poll raised AttributeError before the single commit — rolling back
    every dispatch stamp from the earlier passes AFTER those emails had already
    left, so the next poll re-sent them all.
    """
    sends = _patch(monkeypatch)
    monkeypatch.setattr(notifier, "_render_meeting_email", lambda row, recipient: ("s", "h", "t"))
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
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
            "INSERT INTO committees (id, session_id, name, chamber) "
            "VALUES ($1, $2, $3, 'H')",
            cid, sid, f"np_mk_committee_{run}",
        )

        # Tenant A takes everything (NULL allowlist); tenant B narrowed itself
        # to a type this event isn't.
        tk_all = f"np_mk_all_{run}"
        tk_narrow = f"np_mk_narrow_{run}"
        await conn.execute(
            "INSERT INTO tenant_watch_settings (tenant_key, notify_emails) "
            "VALUES ($1, $2::jsonb)",
            tk_all, json.dumps([f"{tk_all}@example.com"]),
        )
        await conn.execute(
            "INSERT INTO tenant_watch_settings "
            "  (tenant_key, notify_emails, notify_event_types) "
            "VALUES ($1, $2::jsonb, $3::jsonb)",
            tk_narrow,
            json.dumps([f"{tk_narrow}@example.com"]),
            json.dumps(["status_changed"]),
        )

        e_all = uuid.uuid4()
        e_narrow = uuid.uuid4()
        for eid, tk in ((e_all, tk_all), (e_narrow, tk_narrow)):
            await conn.execute(
                "INSERT INTO alert_events "
                "  (id, tenant_key, committee_id, event_type, payload, created_at) "
                "VALUES ($1, $2, $3, 'document_added', '{}'::jsonb, $4)",
                eid, tk, cid, now,
            )
    finally:
        await conn.close()

    # Must not raise — the pass reaches _render_meeting_email and commits.
    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        async def dispatched(eid):
            return await conn.fetchval(
                "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", eid
            )

        assert await dispatched(e_all) is True     # sent + stamped
        # Filtered to zero recipients: retired (stamped, never sent) rather
        # than left to loop forever.
        assert await dispatched(e_narrow) is True
    finally:
        await conn.close()

    assert f"{tk_all}@example.com" in sends["to"]
    assert f"{tk_narrow}@example.com" not in sends["to"]


@pytest.mark.asyncio
async def test_type_allowed_rejects_non_list_allowlist(db):
    """A non-array allowlist must fail closed, not become a substring test.

    The column CHECK constraint keeps arrays-only in the DB; this is the
    belt-and-braces for anything that gets past it.
    """
    assert notifier._type_allowed(None, "topic_match") is True
    assert notifier._type_allowed(["topic_match"], "topic_match") is True
    assert notifier._type_allowed([], "topic_match") is False
    # Would be True under a bare `in` against a string.
    assert notifier._type_allowed("topic_match_extra", "topic_match") is False
    assert notifier._type_allowed({"topic_match": 1}, "topic_match") is False


@pytest.mark.asyncio
async def test_superseded_tenant_never_mails(db, monkeypatch):
    """A legacy tenant whose follows were carried into the core's Clerk-keyed
    list (migration 0055) stops mailing, so a carried follow never sends
    twice. Its row is left undispatched for the stale-event sweep."""
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _create_user(conn, f"np_sup_{run}", email_enabled=True)
        bill = await _seed_bill(conn, f"HB{9400 + int(run, 16) % 80}")
        tk = f"np_sup_tenant_{run}"
        await conn.execute(
            "INSERT INTO tenant_watch_settings "
            "  (tenant_key, notify_clerk_user_ids, superseded_by, superseded_at) "
            "VALUES ($1, $2::jsonb, 'org:org_x', now())",
            tk, json.dumps([f"np_sup_{run}"]),
        )
        eid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO alert_events "
            "  (id, tenant_key, bill_id, event_type, payload, created_at) "
            "VALUES ($1, $2, $3, 'topic_match', '{\"matched_terms\": [\"x\"]}'::jsonb, $4)",
            eid, tk, bill, now,
        )
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    assert f"np_sup_{run}@example.com" not in sends["to"]
