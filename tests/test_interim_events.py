"""Interim intelligence feed — study-agenda + recommended-for-study emitters.

Covers the substrate side of the interim feed (migration 0034):

  emit_study_agenda_events
    - a BILL-LESS committee agenda fires agenda_published for a committee sub,
      and a BILL-FUL agenda does NOT (agenda_posted already owns it — no
      double-fire);
    - a topic sub matches on agenda_text (bill-ful agendas included), carrying
      matched_terms;
    - a content-hash change fires agenda_revised exactly once per hash;
    - the no-backfill gate (agenda public before the sub existed) fires nothing;
    - cancelled / past / non-legislative meetings are excluded.

  emit_recommended_for_study_events
    - fires once per watcher when bills.status carries the interim phrase, with
      the last_action_date gate honored (no backfill of old bills);
    - idempotent.

  notifier
    - a COMMITTEE-keyed agenda_published fans out to tenant recipients even
      though it has no bill_id;
    - each new render branch produces a neutral subject.

Worker tests seed with raw asyncpg and call the emitter directly against the
`db` fixture session (mirrors test_alert_events_emitters / test_tenant_watch).
"""

import datetime
import json
import types
import uuid

import asyncpg
import pytest

from legtrack_platform.workers import alert_events, notifier
from legtrack_platform.workers.alert_events import (
    emit_recommended_for_study_events,
    emit_study_agenda_events,
    emit_tenant_committee_events,
    emit_topic_match_events,
)
from tests.conftest import TEST_DB_DSN


_HASH_A = "a" * 64
_HASH_B = "b" * 64


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


@pytest.fixture(autouse=True)
def _committee_match_cutoff(monkeypatch):
    # Committee-follow matches are gated to a fixed 2026-10-27 instant; pin a
    # recent one so agendas seeded hours ago count as new.
    monkeypatch.setattr(
        alert_events, "_COMMITTEE_CODE_MATCH_SINCE", _utcnow() - datetime.timedelta(days=1)
    )


# ── Seed helpers (asyncpg) ─────────────────────────────────────────────────


async def _seed_session(conn, code="2025R", jurisdiction="AR") -> uuid.UUID:
    row = await conn.fetchrow(
        "SELECT id FROM sessions WHERE code=$1 AND jurisdiction=$2", code, jurisdiction
    )
    if row:
        return row["id"]
    sid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
        "VALUES ($1, $2, $3, 'regular', $4, $5)",
        sid, code, int(code[:4]), f"{code} Session", jurisdiction,
    )
    return sid


async def _seed_committee(conn, name: str, chamber: str = "H") -> uuid.UUID:
    sid = await _seed_session(conn)
    cid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO committees (id, session_id, name, chamber) VALUES ($1, $2, $3, $4)",
        cid, sid, name, chamber,
    )
    return cid


async def _seed_meeting(
    conn,
    committee_id,
    *,
    meeting_date: datetime.datetime,
    agenda_text: str | None = "Review of Rule, 17 CAR pt. 120. General Provisions.",
    content_hash: str | None = _HASH_A,
    fetched_at: datetime.datetime | None = None,
    is_legislative: bool = True,
    is_cancelled: bool = False,
    location: str = "Room A, State Capitol",
    agenda_pdf_url: str = "https://arkleg.example/agenda.pdf",
) -> uuid.UUID:
    mid = uuid.uuid4()
    if fetched_at is None:
        fetched_at = _utcnow() - datetime.timedelta(hours=2)
    await conn.execute(
        "INSERT INTO scheduled_meetings "
        "  (id, arkleg_meeting_id, committee_id, meeting_date, location, "
        "   is_legislative, is_cancelled, agenda_pdf_url, agenda_pdf_fetched_at, "
        "   agenda_pdf_content_hash, agenda_text) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
        mid, f"IE-{mid.hex[:10]}", committee_id, meeting_date, location,
        is_legislative, is_cancelled, agenda_pdf_url, fetched_at,
        content_hash, agenda_text,
    )
    return mid


async def _set_meeting_hash(conn, meeting_id, content_hash, agenda_text=None) -> None:
    if agenda_text is None:
        await conn.execute(
            "UPDATE scheduled_meetings SET agenda_pdf_content_hash=$2 WHERE id=$1",
            meeting_id, content_hash,
        )
    else:
        await conn.execute(
            "UPDATE scheduled_meetings SET agenda_pdf_content_hash=$2, agenda_text=$3 "
            "WHERE id=$1",
            meeting_id, content_hash, agenda_text,
        )


async def _add_bill_agenda(conn, committee_id, meeting_date, bill_id) -> None:
    await conn.execute(
        "INSERT INTO committee_agendas "
        "  (id, committee_id, meeting_date, bill_id, item_order, source) "
        "VALUES ($1,$2,$3,$4,0,'ftp') ON CONFLICT DO NOTHING",
        uuid.uuid4(), committee_id, meeting_date, bill_id,
    )


async def _seed_committee_sub(
    conn, tenant_key, committee_id, *, created_at: datetime.datetime, watchlist_id="wl-c"
) -> uuid.UUID:
    sub = uuid.uuid4()
    await conn.execute(
        "INSERT INTO tenant_watch_subscriptions "
        "  (id, tenant_key, watchlist_id, item_type, jurisdiction, committee_id, created_at) "
        "VALUES ($1,$2,$3,'committee','AR',$4,$5)",
        sub, tenant_key, watchlist_id, committee_id, created_at,
    )
    return sub


async def _seed_topic_sub(
    conn, tenant_key, terms, *, created_at: datetime.datetime,
    jurisdiction="AR", watchlist_id="wl-t",
) -> uuid.UUID:
    sub = uuid.uuid4()
    await conn.execute(
        "INSERT INTO tenant_watch_subscriptions "
        "  (id, tenant_key, watchlist_id, item_type, jurisdiction, topic_terms, created_at) "
        "VALUES ($1,$2,$3,'topic',$4,$5::jsonb,$6)",
        sub, tenant_key, watchlist_id, jurisdiction, json.dumps(terms), created_at,
    )
    return sub


async def _seed_bill(
    conn, bill_number, *, title, subtitle=None, status=None,
    last_action_date=None, jurisdiction="AR",
) -> uuid.UUID:
    """Seed (or reuse) a bill in the shared 2025R session.

    Callers must derive `bill_number` from a wide per-run space. The shared test
    DB is never cleaned, so bills pile up across suite runs; on `ON CONFLICT DO
    NOTHING` a number collision silently returns an OLD bill whose title lacks
    this run's search term, and the emitter under test then finds nothing.
    """
    sid = await _seed_session(conn, jurisdiction=jurisdiction)
    bid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, "
        " title, subtitle, status, last_action_date, disposition) "
        "VALUES ($1,$2,$3,'H','HB',$4,$5,$6,$7,$8,'pending') "
        "ON CONFLICT (session_id, bill_id) DO NOTHING",
        bid, sid, bill_number, int(bill_number[2:]), title, subtitle,
        status, last_action_date,
    )
    row = await conn.fetchrow(
        "SELECT b.id FROM bills b JOIN sessions s ON s.id=b.session_id "
        "WHERE b.bill_id=$1 AND s.id=$2",
        bill_number, sid,
    )
    return row["id"]


async def _seed_user(conn, clerk_user_id, *, email_enabled=True, email=None) -> uuid.UUID:
    if email is None:
        email = f"{clerk_user_id}@example.com"
    uid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO users (id, clerk_user_id, email, email_enabled) "
        "VALUES ($1,$2,$3,$4) "
        "ON CONFLICT (clerk_user_id) DO UPDATE SET email_enabled=EXCLUDED.email_enabled",
        uid, clerk_user_id, email, email_enabled,
    )
    row = await conn.fetchrow("SELECT id FROM users WHERE clerk_user_id=$1", clerk_user_id)
    return row["id"]


async def _track_bill(conn, user_id, bill_id) -> None:
    await conn.execute(
        "INSERT INTO tracked_bills (user_id, bill_id, tag) VALUES ($1,$2,'monitor') "
        "ON CONFLICT DO NOTHING",
        user_id, bill_id,
    )


async def _events(conn, *, subscription_item_id=None, tenant_key=None, event_type=None):
    q = "SELECT event_type, committee_id, bill_id, payload FROM alert_events WHERE 1=1"
    args = []
    if subscription_item_id is not None:
        args.append(subscription_item_id)
        q += f" AND subscription_item_id=${len(args)}"
    if tenant_key is not None:
        args.append(tenant_key)
        q += f" AND tenant_key=${len(args)}"
    if event_type is not None:
        args.append(event_type)
        q += f" AND event_type=${len(args)}"
    rows = await conn.fetch(q, *args)
    out = []
    for r in rows:
        p = r["payload"]
        if isinstance(p, str):
            p = json.loads(p)
        out.append({"event_type": r["event_type"], "committee_id": r["committee_id"],
                    "bill_id": r["bill_id"], "payload": p})
    return out


# ── emit_study_agenda_events ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_billless_agenda_publishes_for_committee_sub(db):
    """A bill-LESS interim agenda fires agenda_published for a committee sub."""
    run = uuid.uuid4().hex[:8]
    tenant = f"ie_billless_{run}"
    when = _utcnow() + datetime.timedelta(days=3)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        cid = await _seed_committee(conn, f"ALC Rules Review {run}")
        mid = await _seed_meeting(conn, cid, meeting_date=when, content_hash=_HASH_A)
        sub = await _seed_committee_sub(
            conn, tenant, cid, created_at=_utcnow() - datetime.timedelta(days=1)
        )
    finally:
        await conn.close()

    n = await emit_study_agenda_events(db)
    await db.commit()
    assert n == 1

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await _events(conn, subscription_item_id=sub)
    finally:
        await conn.close()

    assert len(rows) == 1
    ev = rows[0]
    assert ev["event_type"] == "agenda_published"
    assert str(ev["committee_id"]) == str(cid)
    assert ev["bill_id"] is None  # committee-keyed, no bill
    assert ev["payload"]["change"] == "posted"
    assert ev["payload"]["scheduled_meeting_id"] == str(mid)
    assert ev["payload"]["content_hash"] == _HASH_A
    assert ev["payload"]["is_legislative"] is True
    assert "matched_terms" not in ev["payload"]  # committee branch: no terms


@pytest.mark.asyncio
async def test_billful_agenda_no_double_fire_for_committee_sub(db):
    """A committee sub does NOT fire study events for a BILL-FUL agenda —
    agenda_posted/agenda_changed already own that meeting."""
    run = uuid.uuid4().hex[:8]
    tenant = f"ie_billful_{run}"
    when = _utcnow() + datetime.timedelta(days=3)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        cid = await _seed_committee(conn, f"House Rev & Tax {run}")
        mid = await _seed_meeting(conn, cid, meeting_date=when)
        bill = await _seed_bill(conn, f"HB{71000000 + int(run, 16) % 10000}", title="A bill")
        await _add_bill_agenda(conn, cid, when, bill)  # makes the agenda bill-ful
        sub = await _seed_committee_sub(
            conn, tenant, cid, created_at=_utcnow() - datetime.timedelta(days=1)
        )
    finally:
        await conn.close()

    n = await emit_study_agenda_events(db)
    await db.commit()
    assert n == 0  # bill-ful agenda excluded from the committee branch

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await _events(conn, subscription_item_id=sub)
    finally:
        await conn.close()
    assert rows == []

    # Consume the (committee sub, bill-ful future agenda) pair with the emitter
    # that legitimately owns it — the shared test DB has no per-test isolation,
    # so an unconsumed matchable pair inflates a later test's emitter count.
    await emit_tenant_committee_events(db)
    await db.commit()


@pytest.mark.asyncio
async def test_topic_sub_matches_agenda_text_including_billful(db):
    """A topic sub fires on agenda_text even for a BILL-FUL agenda (topics never
    had agenda coverage), and records matched_terms."""
    run = uuid.uuid4().hex[:8]
    tenant = f"ie_topic_{run}"
    term = f"aquifer {run}"
    when = _utcnow() + datetime.timedelta(days=3)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        cid = await _seed_committee(conn, f"Senate Ag {run}", "S")
        mid = await _seed_meeting(
            conn, cid, meeting_date=when,
            agenda_text=f"Testimony on the {term} conservation district plan.",
        )
        bill = await _seed_bill(conn, f"HB{72000000 + int(run, 16) % 10000}", title="A bill")
        await _add_bill_agenda(conn, cid, when, bill)  # bill-ful — topic still fires
        sub = await _seed_topic_sub(
            conn, tenant, [term, f"unrelated {run}"],
            created_at=_utcnow() - datetime.timedelta(days=1),
        )
    finally:
        await conn.close()

    n = await emit_study_agenda_events(db)
    await db.commit()
    assert n == 1

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await _events(conn, subscription_item_id=sub)
    finally:
        await conn.close()
    assert len(rows) == 1
    assert rows[0]["event_type"] == "agenda_published"
    assert rows[0]["payload"]["matched_terms"] == [term]  # only the matching term


@pytest.mark.asyncio
async def test_hash_change_fires_agenda_revised_once(db):
    """A content-hash change fires agenda_revised exactly once per hash; a
    re-poll with the same hash is a no-op."""
    run = uuid.uuid4().hex[:8]
    tenant = f"ie_rev_{run}"
    when = _utcnow() + datetime.timedelta(days=4)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        cid = await _seed_committee(conn, f"Joint Budget {run}")
        mid = await _seed_meeting(conn, cid, meeting_date=when, content_hash=_HASH_A)
        sub = await _seed_committee_sub(
            conn, tenant, cid, created_at=_utcnow() - datetime.timedelta(days=1)
        )
    finally:
        await conn.close()

    # First poll → published.
    assert await emit_study_agenda_events(db) == 1
    await db.commit()
    # Same hash again → nothing.
    assert await emit_study_agenda_events(db) == 0
    await db.commit()

    # Agenda PDF re-posted under the same url with new bytes → new hash.
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _set_meeting_hash(conn, mid, _HASH_B, agenda_text="Revised: item 3 added.")
    finally:
        await conn.close()

    assert await emit_study_agenda_events(db) == 1  # revised fires once
    await db.commit()
    assert await emit_study_agenda_events(db) == 0  # idempotent on the new hash
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await _events(conn, subscription_item_id=sub)
    finally:
        await conn.close()
    kinds = sorted(r["event_type"] for r in rows)
    assert kinds == ["agenda_published", "agenda_revised"]
    revised = next(r for r in rows if r["event_type"] == "agenda_revised")
    assert revised["payload"]["change"] == "revised"
    assert revised["payload"]["content_hash"] == _HASH_B


@pytest.mark.asyncio
async def test_no_backfill_gate_agenda_public_before_sub(db):
    """An agenda already fetched (public) BEFORE the subscription existed never
    alerts — agenda_pdf_fetched_at < sub.created_at is gated out."""
    run = uuid.uuid4().hex[:8]
    tenant = f"ie_backfill_{run}"
    when = _utcnow() + datetime.timedelta(days=3)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        cid = await _seed_committee(conn, f"House Education {run}")
        # Fetched two days ago …
        mid = await _seed_meeting(
            conn, cid, meeting_date=when,
            fetched_at=_utcnow() - datetime.timedelta(days=2),
        )
        # … but the sub was created only an hour ago.
        sub = await _seed_committee_sub(
            conn, tenant, cid, created_at=_utcnow() - datetime.timedelta(hours=1)
        )
    finally:
        await conn.close()

    n = await emit_study_agenda_events(db)
    await db.commit()
    assert n == 0


@pytest.mark.asyncio
async def test_cancelled_past_and_nonlegislative_excluded(db):
    """Cancelled, past, and non-legislative meetings never fire."""
    run = uuid.uuid4().hex[:8]
    tenant = f"ie_excl_{run}"
    future = _utcnow() + datetime.timedelta(days=3)
    past = _utcnow() - datetime.timedelta(days=3)
    created = _utcnow() - datetime.timedelta(days=1)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        cid = await _seed_committee(conn, f"House Aging {run}")
        await _seed_meeting(conn, cid, meeting_date=future, is_cancelled=True)
        await _seed_meeting(conn, cid, meeting_date=past)
        await _seed_meeting(conn, cid, meeting_date=future, is_legislative=False)
        sub = await _seed_committee_sub(conn, tenant, cid, created_at=created)
    finally:
        await conn.close()

    n = await emit_study_agenda_events(db)
    await db.commit()
    assert n == 0


# ── emit_recommended_for_study_events ──────────────────────────────────────


_STUDY_STATUS = "Recommended for study in the Interim by the House Committee."


@pytest.mark.asyncio
async def test_recommended_for_study_fires_once_with_date_gate(db):
    """Fires once per watcher when the bill's status carries the interim phrase
    and last_action_date is on/after the watcher's since-date; idempotent."""
    run = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        # email off: these tests cover emission only; an enabled user would leave an
        # undispatched emailable event for the notifier test to sweep up.
        u = await _seed_user(conn, f"ie_rfs_{run}", email_enabled=False)
        bill = await _seed_bill(
            conn, f"HB{73000000 + int(run, 16) % 10000}", title="An interim study act",
            status=_STUDY_STATUS, last_action_date=_utcnow(),
        )
        await _track_bill(conn, u, bill)  # tracked_bills.created_at = now (<= last action)
    finally:
        await conn.close()

    assert await emit_recommended_for_study_events(db) == 1
    await db.commit()
    assert await emit_recommended_for_study_events(db) == 0  # idempotent
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT bill_id, user_id, payload FROM alert_events "
            "WHERE event_type='recommended_for_study' AND bill_id=$1",
            bill,
        )
    finally:
        await conn.close()
    assert len(rows) == 1
    assert rows[0]["user_id"] == u
    payload = rows[0]["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    assert "recommended for study" in payload["status"].lower()
    assert payload["session_code"] == "2025R"


@pytest.mark.asyncio
async def test_recommended_for_study_no_backfill_old_bill(db):
    """A bill whose last action predates the watcher never replays as news."""
    run = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _seed_user(conn, f"ie_rfs_old_{run}", email_enabled=False)
        bill = await _seed_bill(
            conn, f"HB{74000000 + int(run, 16) % 10000}", title="An old interim study act",
            status=_STUDY_STATUS,
            last_action_date=_utcnow() - datetime.timedelta(days=60),
        )
        await _track_bill(conn, u, bill)  # tracked now, long after the action
    finally:
        await conn.close()

    assert await emit_recommended_for_study_events(db) == 0
    await db.commit()


@pytest.mark.asyncio
async def test_recommended_for_study_topic_sub_matches_title(db):
    """A tenant topic sub whose term matches the bill title also fires, keyed to
    the subscription, carrying matched_terms."""
    run = uuid.uuid4().hex[:8]
    tenant = f"ie_rfs_topic_{run}"
    term = f"telehealth {run}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill = await _seed_bill(
            conn, f"HB{75000000 + int(run, 16) % 10000}",
            title=f"An act concerning {term} reimbursement",
            status=_STUDY_STATUS, last_action_date=_utcnow(),
        )
        sub = await _seed_topic_sub(
            conn, tenant, [term], created_at=_utcnow() - datetime.timedelta(days=1)
        )
    finally:
        await conn.close()

    assert await emit_recommended_for_study_events(db) == 1
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await _events(conn, subscription_item_id=sub,
                             event_type="recommended_for_study")
    finally:
        await conn.close()
    assert len(rows) == 1
    assert str(rows[0]["bill_id"]) == str(bill)
    assert rows[0]["payload"]["matched_terms"] == [term]

    # Consume the (topic sub, title-matching bill) pair — topic_match also
    # legitimately fires for it, and the shared test DB has no isolation, so
    # leaving it unconsumed inflates a later test's topic_match count.
    await emit_topic_match_events(db)
    await db.commit()


# ── notifier: committee-keyed fan-out + render branches ────────────────────


def _patch_notifier(monkeypatch):
    sends = {"n": 0, "to": [], "subjects": [], "bodies": []}

    async def fake_send(
        api_key, from_addr, from_name, to, subject, html, text_body, **kwargs
    ):
        sends["n"] += 1
        sends["to"].append(to)
        sends["subjects"].append(subject)
        sends["bodies"].append(text_body)
        return True

    async def fake_sleep(_s):
        pass

    monkeypatch.setattr(notifier.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(notifier, "_send_via_resend", fake_send)
    monkeypatch.setattr(
        notifier,
        "get_settings",
        lambda: types.SimpleNamespace(
            resend_api_key="re_test",
            resend_from_email="noreply@stategov.io",
            resend_from_name="StateGov",
            alert_dispatch_floor_hours=48,
            email_link_secret="test-email-link-secret-do-not-ship",
            web_base_url="https://app.stategov.io",
        ),
    )
    return sends


@pytest.mark.asyncio
async def test_notifier_fans_out_committee_keyed_agenda_published(db, monkeypatch):
    """A COMMITTEE-keyed agenda_published (bill_id NULL) emails the tenant's
    opted-in members through the relaxed tenant fan-out pass."""
    sends = _patch_notifier(monkeypatch)
    run = uuid.uuid4().hex[:8]
    tenant = f"ie_notif_{run}"
    now = _utcnow()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        # The dispatch below is database-wide and this test asserts the exact
        # recipient list. Earlier emitter tests leave undispatched events for
        # users who (by default) have email on; drain them so only this test's
        # event is mailed.
        await conn.execute(
            "UPDATE alert_events SET dispatched_at = now() WHERE dispatched_at IS NULL"
        )
        u_on = await _seed_user(conn, f"ie_notif_on_{run}", email_enabled=True)
        cid = await _seed_committee(conn, f"ALC Study Section {run}")
        await conn.execute(
            "INSERT INTO tenant_watch_settings (tenant_key, notify_clerk_user_ids) "
            "VALUES ($1, $2::jsonb)",
            tenant, json.dumps([f"ie_notif_on_{run}"]),
        )
        payload = {
            "scheduled_meeting_id": str(uuid.uuid4()),
            "meeting_date": now.isoformat(),
            "committee_name": f"ALC Study Section {run}",
            "location": "Room 151",
            "agenda_pdf_url": "https://arkleg.example/study.pdf",
            "content_hash": _HASH_A,
            "change": "posted",
            "is_legislative": True,
        }
        eid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO alert_events "
            "  (id, tenant_key, committee_id, event_type, payload, created_at) "
            "VALUES ($1,$2,$3,'agenda_published',$4::jsonb,$5)",
            eid, tenant, cid, json.dumps(payload), now,
        )
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        dispatched = await conn.fetchval(
            "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=$1", eid
        )
    finally:
        await conn.close()

    assert dispatched is True
    assert sends["to"] == [f"ie_notif_on_{run}@example.com"]
    # Since the 2026-11-05 digest redesign the subject is counts-first for any
    # single item without a bill number; the agenda headline is in the body.
    assert sends["subjects"][0] == "1 change"
    assert "agenda posted for" in sends["bodies"][0]


def test_render_agenda_published_and_revised(monkeypatch):
    """The committee-agenda render branch produces neutral subjects for both
    posted and revised, and surfaces matched terms when present."""
    _patch_notifier(monkeypatch)
    base_payload = {
        "meeting_date": _utcnow().isoformat(),
        "committee_name": "House Public Health",
        "location": "Room B",
        "agenda_pdf_url": "https://arkleg.example/a.pdf",
        "content_hash": _HASH_A,
    }

    pub = types.SimpleNamespace(
        event_type="agenda_published",
        payload={**base_payload, "change": "posted", "matched_terms": ["opioid"]},
    )
    subject, html, text_body = notifier._render_email(pub, "to@example.com")
    # Counts-first subject since the 2026-11-05 digest redesign; the neutral
    # agenda headline moved to the body.
    assert subject == "1 change"
    assert "House Public Health: agenda posted for" in text_body
    assert "Matched terms: opioid" in text_body
    assert "opioid" in html

    rev = types.SimpleNamespace(
        event_type="agenda_revised",
        payload={**base_payload, "change": "revised"},
    )
    subject_r, _, text_r = notifier._render_email(rev, "to@example.com")
    assert subject_r == "1 change"
    assert "House Public Health: agenda revised for" in text_r


def test_render_recommended_for_study(monkeypatch):
    """The bill-keyed recommended_for_study branch renders a neutral subject and
    keeps the standard provenance body/link."""
    _patch_notifier(monkeypatch)
    row = types.SimpleNamespace(
        event_type="recommended_for_study",
        payload={
            "status": _STUDY_STATUS,
            "session_code": "2025R",
            "title": "An interim study act",
        },
        bill_number="HB1234",
        chamber="H",
        title="An interim study act",
        status=_STUDY_STATUS,
        last_action_date=_utcnow(),
        session_code="2025R",
    )
    subject, html, text_body = notifier._render_email(row, "to@example.com")
    assert "recommended for study in the interim" in subject.lower()
    assert "HB1234" in subject
    assert "app.stategov.io/bills/HB1234" in text_body  # standard bill link kept
