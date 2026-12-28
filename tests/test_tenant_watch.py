"""Tenant watch subscriptions (stage-2 watchlists contract).

Covers the three legs:
  1. PUT /api/tenants/{key}/watch-subscriptions — service-token auth,
     declarative full-set sync, bill-ref resolution, unresolved reporting.
  2. The tenant emitters — topic_match fires for NEW filings only (no
     backlog replay), once per (subscription, bill), with matched_terms;
     committee subscriptions fire agenda_posted for upcoming agendas.
  3. GET /api/tenants/{key}/alerts — tenant-keyed feed with watchlist_id.
"""

import datetime
import types
import uuid

import asyncpg
import pytest

from legtrack_platform.api import tenant_watch
from legtrack_platform.workers.alert_events import (
    emit_alert_events,
    emit_amendment_filed_events,
    emit_tenant_committee_events,
    emit_topic_match_events,
)
from tests.conftest import TEST_DB_DSN

SVC_TOKEN = "svc-test-token"


@pytest.fixture
def svc(monkeypatch):
    """Configure the service token for the endpoints under test."""
    monkeypatch.setattr(
        tenant_watch,
        "get_settings",
        lambda: types.SimpleNamespace(app_sync_token=SVC_TOKEN),
    )
    return {"x-stateleg-service-token": SVC_TOKEN}


# ── Seed helpers (asyncpg, loop-safe) ──────────────────────────────────────

# Bills are unique on (session_id, bill_id) and `_seed_session` deliberately
# REUSES the shared 2025R/AR session, so every bill this module seeds outlives
# the run that created it in the shared test DB. `_seed_bill` upserts with DO
# NOTHING and then selects the row back, so a bill_id already claimed by an
# earlier run is silently returned in place of the one this run meant to
# create — with a previous run's title. That is how the topic-match test went
# flaky (matched 0 instead of 1) once its 100-wide HB84xx/HB85xx buckets
# filled up.
#
# `_measure` therefore namespaces every seeded bill three ways: a 1_xxx_xxx_xxx
# module prefix no other test module uses, a per-callsite `slot` so two bills
# in the same test can never land on each other, and 8 decimal digits derived
# from the per-test `run` uuid. That leaves 10^8 ids per slot instead of ~100.
# Constraints respected: the suffix stays all-decimal (it is re-parsed as
# `bill_number`, an int4 — max here is 1_999_999_999) and 12 chars fits
# `bill_id varchar(32)`.
_MEASURE_MODULE_BASE = 1_000_000_000
_MEASURE_SLOT_STRIDE = 100_000_000


def _measure(run: str, slot: int) -> str:
    """A bill_id for `slot` that cannot collide with another slot, another
    test module, or any earlier run of this one. `slot` must be 0-9."""
    if not 0 <= slot <= 9:
        # A real check, not an `assert` — this is the only thing keeping
        # `bill_number` inside int4, and `python -O` strips asserts.
        raise ValueError("slot must stay single-digit to remain within int4")
    number = (
        _MEASURE_MODULE_BASE
        + slot * _MEASURE_SLOT_STRIDE
        + int(run, 16) % _MEASURE_SLOT_STRIDE
    )
    return f"HB{number}"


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


async def _seed_bill(
    conn, bill_number: str, title: str, *, jurisdiction="AR", created_days_ago=0
) -> uuid.UUID:
    sid = await _seed_session(conn, jurisdiction=jurisdiction)
    bid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, "
        " title, disposition, created_at, introduced_date) "
        "VALUES ($1, $2, $3, 'H', 'HB', $4, $5, 'pending', now() - make_interval(days => $6), CURRENT_DATE - $6) "
        "ON CONFLICT (session_id, bill_id) DO NOTHING",
        bid, sid, bill_number, int(bill_number[2:]), title, created_days_ago,
    )
    row = await conn.fetchrow(
        "SELECT b.id FROM bills b JOIN sessions s ON s.id=b.session_id "
        "WHERE b.bill_id=$1 AND s.id=$2",
        bill_number, sid,
    )
    if row["id"] != bid:
        # DO NOTHING means a bill_id already claimed by an earlier run hands
        # back THAT row — a different title and created_at than this test
        # asked for. Fail loudly here instead of letting the assertion four
        # calls later fail for a reason no one can read.
        raise AssertionError(
            f"bill_id {bill_number} was already claimed in session {sid}; "
            "the seed namespace collided"
        )
    return row["id"]


async def _seed_committee_with_agenda(conn, run: str) -> uuid.UUID:
    sid = await _seed_session(conn)
    cid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO committees (id, session_id, name, chamber) "
        "VALUES ($1, $2, $3, 'S')",
        cid, sid, f"TW Test Committee {run}",
    )
    bill = await _seed_bill(conn, _measure(run, 0), "Agenda bill")
    meeting_date = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=3)
    mid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO scheduled_meetings (id, arkleg_meeting_id, committee_id, meeting_date) "
        "VALUES ($1, $2, $3, $4)",
        mid, f"TW-{mid.hex[:10]}", cid, meeting_date,
    )
    await conn.execute(
        "INSERT INTO committee_agendas (id, committee_id, meeting_date, bill_id, item_order, source) "
        "VALUES ($1, $2, $3, $4, 0, 'ftp') ON CONFLICT DO NOTHING",
        uuid.uuid4(), cid, meeting_date, bill,
    )
    # The ingester snapshots each current meeting's agenda every poll, and
    # committee matches date the agenda by its first snapshot with bills.
    await conn.execute(
        "INSERT INTO agenda_snapshots (id, meeting_id, captured_at, bill_ids, source) "
        "VALUES ($1, $2, now(), $3::jsonb, 'test')",
        uuid.uuid4(), mid, f'["{bill}"]',
    )
    return cid


async def _seed_user(conn, clerk_user_id: str) -> uuid.UUID:
    row = await conn.fetchrow(
        "SELECT id FROM users WHERE clerk_user_id=$1", clerk_user_id
    )
    if row:
        return row["id"]
    uid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO users (id, clerk_user_id) VALUES ($1, $2)", uid, clerk_user_id
    )
    return uid


async def _seed_tracked_bill(conn, user_id, bill_uuid, tag="monitor") -> None:
    await conn.execute(
        "INSERT INTO tracked_bills (user_id, bill_id, tag) VALUES ($1, $2, $3) "
        "ON CONFLICT (user_id, bill_id) DO NOTHING",
        user_id, bill_uuid, tag,
    )


async def _backdate_subscription(conn, sub_id: uuid.UUID, hours: int = 1) -> None:
    await conn.execute(
        "UPDATE tenant_watch_subscriptions "
        "SET created_at = now() - make_interval(hours => $2) WHERE id = $1",
        sub_id, hours,
    )


def _put(client, tenant_key, items, headers, notify_emails=None):
    return client.put(
        f"/api/tenants/{tenant_key}/watch-subscriptions",
        json={"items": items, "notify_emails": notify_emails or []},
        headers=headers,
    )


# ── Auth ───────────────────────────────────────────────────────────────────


def test_unconfigured_token_503(endpoint_client, monkeypatch):
    monkeypatch.setattr(
        tenant_watch, "get_settings", lambda: types.SimpleNamespace(app_sync_token="")
    )
    r = _put(endpoint_client, "t1", [], {"x-stateleg-service-token": "anything"})
    assert r.status_code == 503


def test_wrong_token_403(endpoint_client, svc):
    r = _put(endpoint_client, "t1", [], {"x-stateleg-service-token": "wrong"})
    assert r.status_code == 403
    r2 = endpoint_client.get(
        "/api/tenants/t1/alerts", headers={"x-stateleg-service-token": "wrong"}
    )
    assert r2.status_code == 403


# ── PUT sync ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_put_resolves_bills_and_full_set_replaces(endpoint_client, svc):
    run = uuid.uuid4().hex[:8]
    tenant = f"tw_sync_{run}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill = await _seed_bill(conn, _measure(run, 1), "Resolvable bill")
        # By id, not by title: every earlier run left a 'Resolvable bill' row
        # in this shared session, so a title lookup is a race against them.
        bill_number = (await conn.fetchrow(
            "SELECT bill_id FROM bills WHERE id=$1", bill
        ))["bill_id"]
    finally:
        await conn.close()

    item_bill = str(uuid.uuid4())
    item_topic = str(uuid.uuid4())
    r = _put(
        endpoint_client,
        tenant,
        [
            {"id": item_bill, "watchlist_id": "wl-1", "item_type": "bill",
             "jurisdiction": "AR", "bill_id": bill_number, "session_code": "2025R"},
            {"id": item_topic, "watchlist_id": "wl-1", "item_type": "topic",
             "jurisdiction": "AR", "topic_terms": ["School Safety ", "firearm"]},
            # Unresolvable measure → reported, not stored, never fabricated.
            {"id": str(uuid.uuid4()), "item_type": "bill", "jurisdiction": "AR",
             "bill_id": "HB9999", "session_code": "1999R"},
        ],
        svc,
        notify_emails=["a@example.com"],
    )
    assert r.status_code == 200
    body = r.json()
    assert body["accepted"] == 2
    assert body["unresolved"] == ["AR/HB9999"]

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT id, item_type, topic_terms FROM tenant_watch_subscriptions "
            "WHERE tenant_key=$1", tenant,
        )
        assert {str(x["id"]) for x in rows} == {item_bill, item_topic}
        # Terms normalized: trimmed + lowercased.
        import json as _json
        topic_row = next(x for x in rows if x["item_type"] == "topic")
        assert _json.loads(topic_row["topic_terms"]) == ["school safety", "firearm"]
        emails = await conn.fetchval(
            "SELECT notify_emails FROM tenant_watch_settings WHERE tenant_key=$1", tenant
        )
        assert _json.loads(emails) == ["a@example.com"]
    finally:
        await conn.close()

    # Declarative full-set: a second PUT with only the topic drops the bill row.
    r2 = _put(
        endpoint_client, tenant,
        [{"id": item_topic, "watchlist_id": "wl-1", "item_type": "topic",
          "jurisdiction": "AR", "topic_terms": ["school safety"]}],
        svc,
    )
    assert r2.status_code == 200
    assert r2.json()["removed"] == 1

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        left = await conn.fetch(
            "SELECT id FROM tenant_watch_subscriptions WHERE tenant_key=$1", tenant
        )
        assert [str(x["id"]) for x in left] == [item_topic]
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_omitted_notify_preserves_recipients(endpoint_client, svc):
    """A re-sync that OMITS notify fields (None) must not zero out a tenant's
    recipients — else a blind daily sweep during a Clerk hiccup silently kills
    alert routing (the notifier retires zero-recipient events permanently)."""
    run = uuid.uuid4().hex[:8]
    tenant = f"tw_notify_{run}"
    item = str(uuid.uuid4())

    # First sync establishes the recipient list.
    r1 = endpoint_client.put(
        f"/api/tenants/{tenant}/watch-subscriptions",
        json={
            "items": [
                {"id": item, "item_type": "topic", "jurisdiction": "AR",
                 "topic_terms": ["water"]}
            ],
            "notify_clerk_user_ids": ["user_keep_me"],
        },
        headers=svc,
    )
    assert r1.status_code == 200

    # Second sync omits BOTH notify fields entirely (the Clerk-failed path).
    r2 = endpoint_client.put(
        f"/api/tenants/{tenant}/watch-subscriptions",
        json={
            "items": [
                {"id": item, "item_type": "topic", "jurisdiction": "AR",
                 "topic_terms": ["water"]}
            ]
        },
        headers=svc,
    )
    assert r2.status_code == 200

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        import json as _json
        kept = await conn.fetchval(
            "SELECT notify_clerk_user_ids FROM tenant_watch_settings WHERE tenant_key=$1",
            tenant,
        )
        assert _json.loads(kept) == ["user_keep_me"]  # preserved, not wiped
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_notify_cadence_and_event_types_persist_and_are_sticky(
    endpoint_client, svc
):
    """notify_cadence / notify_event_types follow the same "None = leave
    alone" convention as the recipient fields, so a sync that only ships items
    can't silently reset a tenant's narrowing (which would either widen their
    mail or, worse, retire events as zero-recipient)."""
    import json as _json

    run = uuid.uuid4().hex[:8]
    tenant = f"tw_cadence_{run}"
    item = {"id": str(uuid.uuid4()), "item_type": "topic", "jurisdiction": "AR",
            "topic_terms": ["water"]}

    r1 = endpoint_client.put(
        f"/api/tenants/{tenant}/watch-subscriptions",
        json={
            "items": [item],
            "notify_clerk_user_ids": ["user_a"],
            "notify_cadence": "daily",
            "notify_event_types": ["topic_match", "status_changed"],
        },
        headers=svc,
    )
    assert r1.status_code == 200

    # A later sync that mentions neither leaves both alone.
    r2 = endpoint_client.put(
        f"/api/tenants/{tenant}/watch-subscriptions",
        json={"items": [item], "notify_clerk_user_ids": ["user_a"]},
        headers=svc,
    )
    assert r2.status_code == 200

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        row = await conn.fetchrow(
            "SELECT notify_cadence, notify_event_types FROM tenant_watch_settings "
            "WHERE tenant_key=$1",
            tenant,
        )
        assert row["notify_cadence"] == "daily"
        assert _json.loads(row["notify_event_types"]) == [
            "status_changed", "topic_match"
        ]
    finally:
        await conn.close()

    # Bad values never land: unknown type is a 400, bad cadence a 422.
    assert endpoint_client.put(
        f"/api/tenants/{tenant}/watch-subscriptions",
        json={"items": [item], "notify_event_types": ["not_a_type"]},
        headers=svc,
    ).status_code == 400
    assert endpoint_client.put(
        f"/api/tenants/{tenant}/watch-subscriptions",
        json={"items": [item], "notify_cadence": "hourly"},
        headers=svc,
    ).status_code == 422

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        row = await conn.fetchrow(
            "SELECT notify_cadence, notify_event_types FROM tenant_watch_settings "
            "WHERE tenant_key=$1",
            tenant,
        )
        assert row["notify_cadence"] == "daily"
        assert _json.loads(row["notify_event_types"]) == [
            "status_changed", "topic_match"
        ]
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_first_sync_defaults_to_todays_behavior(endpoint_client, svc):
    """A tenant that never sets either axis reads back 'immediate' + NULL —
    i.e. exactly the delivery it had before this feature existed."""
    run = uuid.uuid4().hex[:8]
    tenant = f"tw_default_{run}"
    r = endpoint_client.put(
        f"/api/tenants/{tenant}/watch-subscriptions",
        json={"items": [], "notify_clerk_user_ids": ["user_a"]},
        headers=svc,
    )
    assert r.status_code == 200

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        row = await conn.fetchrow(
            "SELECT notify_cadence, notify_event_types FROM tenant_watch_settings "
            "WHERE tenant_key=$1",
            tenant,
        )
        assert row["notify_cadence"] == "immediate"
        assert row["notify_event_types"] is None
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_notify_event_types_explicit_null_resets_to_all_types(
    endpoint_client, svc
):
    """Absent means "leave alone"; explicit null RESETS to all types. Without
    the reset the allowlist would be write-once-narrow, with no request that
    ever widens a tenant back to today's default."""
    run = uuid.uuid4().hex[:8]
    tenant = f"tw_reset_{run}"
    item = {"id": str(uuid.uuid4()), "item_type": "topic", "jurisdiction": "AR",
            "topic_terms": ["water"]}

    endpoint_client.put(
        f"/api/tenants/{tenant}/watch-subscriptions",
        json={"items": [item], "notify_event_types": ["topic_match"]},
        headers=svc,
    )
    assert endpoint_client.put(
        f"/api/tenants/{tenant}/watch-subscriptions",
        json={"items": [item], "notify_event_types": None},
        headers=svc,
    ).status_code == 200

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        row = await conn.fetchrow(
            "SELECT notify_event_types IS NULL AS sql_null, "
            "       jsonb_typeof(notify_event_types) AS jtype "
            "FROM tenant_watch_settings WHERE tenant_key=$1",
            tenant,
        )
        # SQL NULL, not a JSONB 'null' scalar — the notifier's IS NULL
        # predicate would miss the latter and blackhole the tenant's mail.
        assert row["sql_null"] is True
        assert row["jtype"] is None
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_bad_event_type_rejected_before_the_destructive_item_sync(
    endpoint_client, svc
):
    """The item sync is a full-set DELETE. A bad allowlist must be rejected
    BEFORE it runs, not after — otherwise the tenant's subscriptions survive
    only because the session happens never to commit."""
    run = uuid.uuid4().hex[:8]
    tenant = f"tw_earlyval_{run}"
    keep = {"id": str(uuid.uuid4()), "item_type": "topic", "jurisdiction": "AR",
            "topic_terms": ["water"]}

    assert endpoint_client.put(
        f"/api/tenants/{tenant}/watch-subscriptions",
        json={"items": [keep]},
        headers=svc,
    ).status_code == 200

    # Same tenant, EMPTY item set (would delete everything) + a bad type.
    assert endpoint_client.put(
        f"/api/tenants/{tenant}/watch-subscriptions",
        json={"items": [], "notify_event_types": ["not_a_type"]},
        headers=svc,
    ).status_code == 400

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await conn.fetchval(
            "SELECT count(*) FROM tenant_watch_subscriptions WHERE tenant_key=$1",
            tenant,
        ) == 1
    finally:
        await conn.close()


# ── topic_match emitter ────────────────────────────────────────────────────


def test_overlong_topic_term_is_refused(endpoint_client, svc):
    r = _put(
        endpoint_client, f"tw_long_{uuid.uuid4().hex[:8]}",
        [{"id": str(uuid.uuid4()), "item_type": "topic", "topic_terms": ["x" * 301]}],
        svc,
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_longest_allowed_topic_term_still_matches(endpoint_client, svc, db):
    run = uuid.uuid4().hex[:8]
    # Punctuation doubles in the pattern, so this is the longest one a term makes.
    term = f"w{run}" + "." * 290 + "w"
    sub_id = str(uuid.uuid4())
    r = _put(
        endpoint_client, f"tw_max_{run}",
        [{"id": sub_id, "item_type": "topic", "jurisdiction": "AR", "topic_terms": [term]}],
        svc,
    )
    assert r.status_code == 200, r.text
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _backdate_subscription(conn, uuid.UUID(sub_id))
        await _seed_bill(conn, _measure(run, 3), f"An act on {term} rights")
    finally:
        await conn.close()
    assert await emit_topic_match_events(db) == 1
    await db.commit()


@pytest.mark.asyncio
async def test_stored_term_postgres_rejects_does_not_stop_other_alerts(endpoint_client, svc, db):
    """A term saved before the length limit costs the keyword alerts one pass, nothing else."""
    run = uuid.uuid4().hex[:8]
    topic_id, bill_sub_id = str(uuid.uuid4()), str(uuid.uuid4())
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        measure = _measure(run, 4)
        bill_id = await _seed_bill(conn, measure, f"An act {run}")
        for tenant, item in (
            (f"tw_bad_{run}", {"id": topic_id, "item_type": "topic", "topic_terms": ["water"]}),
            (f"tw_ok_{run}", {"id": bill_sub_id, "item_type": "bill", "jurisdiction": "AR",
                              "bill_id": measure, "session_code": "2025R"}),
        ):
            assert _put(endpoint_client, tenant, [item], svc).status_code == 200
            await _backdate_subscription(conn, uuid.UUID(item["id"]))
        await conn.execute(
            "UPDATE tenant_watch_subscriptions SET topic_terms = jsonb_build_array(repeat('x', 50000)) "
            "WHERE id = $1", uuid.UUID(topic_id),
        )
        await conn.execute("UPDATE bills SET disposition = 'enacted' WHERE id = $1", bill_id)
        await _seed_bill(conn, _measure(run, 5), "An act on something else")
        try:
            await emit_alert_events(db)
            events = await conn.fetch(
                "SELECT event_type FROM alert_events WHERE subscription_item_id = $1",
                uuid.UUID(bill_sub_id),
            )
        finally:
            await db.rollback()
            await conn.execute(
                "DELETE FROM tenant_watch_subscriptions WHERE id = $1", uuid.UUID(topic_id)
            )
    finally:
        await conn.close()
    assert "status_changed" in {e["event_type"] for e in events}


@pytest.mark.asyncio
async def test_topic_match_new_filings_only_and_idempotent(endpoint_client, svc, db):
    run = uuid.uuid4().hex[:8]
    tenant = f"tw_topic_{run}"
    term = f"aquifer {run}"  # unique per run so parallel data can't collide

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        # OLD bill — existed long before the subscription. Must NOT replay.
        await _seed_bill(
            conn, _measure(run, 2),
            f"An act about the {term} commission (old)", created_days_ago=30,
        )
    finally:
        await conn.close()

    sub_id = str(uuid.uuid4())
    r = _put(
        endpoint_client, tenant,
        [{"id": sub_id, "watchlist_id": "wl-t", "item_type": "topic",
          "jurisdiction": "AR", "topic_terms": [term]}],
        svc,
    )
    assert r.status_code == 200

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _backdate_subscription(conn, uuid.UUID(sub_id))
        # NEW bill — filed after the subscription. This is the one that fires.
        new_bill = await _seed_bill(
            conn, _measure(run, 3),
            f"An act to protect the {term} (new)",
        )
    finally:
        await conn.close()

    emitted = await emit_topic_match_events(db)
    await db.commit()
    assert emitted == 1
    # Idempotent: re-run emits nothing.
    assert await emit_topic_match_events(db) == 0
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT bill_id, payload, user_id, subscription_item_id "
            "FROM alert_events WHERE tenant_key=$1 AND event_type='topic_match'",
            tenant,
        )
        assert len(rows) == 1
        assert rows[0]["bill_id"] == new_bill  # the old bill never replayed
        assert rows[0]["user_id"] is None
        assert str(rows[0]["subscription_item_id"]) == sub_id
        import json as _json
        payload = _json.loads(rows[0]["payload"])
        assert payload["matched_terms"] == [term]
        assert payload["watchlist_id"] == "wl-t"
    finally:
        await conn.close()


# ── committee emitter ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_committee_subscription_agenda_posted(endpoint_client, svc, db):
    run = uuid.uuid4().hex[:8]
    tenant = f"tw_cmte_{run}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        cid = await _seed_committee_with_agenda(conn, run)
    finally:
        await conn.close()

    sub_id = str(uuid.uuid4())
    r = _put(
        endpoint_client, tenant,
        [{"id": sub_id, "watchlist_id": "wl-c", "item_type": "committee",
          "jurisdiction": "AR", "committee_id": str(cid)}],
        svc,
    )
    assert r.status_code == 200
    assert r.json()["accepted"] == 1

    emitted = await emit_tenant_committee_events(db)
    await db.commit()
    assert emitted == 1
    assert await emit_tenant_committee_events(db) == 0  # idempotent
    await db.commit()

    # The tenant alerts feed returns it, chipped with the watchlist id.
    feed = endpoint_client.get(f"/api/tenants/{tenant}/alerts", headers=svc)
    assert feed.status_code == 200
    events = feed.json()
    assert len(events) == 1
    assert events[0]["event_type"] == "agenda_posted"
    assert events[0]["watchlist_id"] == "wl-c"
    assert events[0]["subscription_item_id"] == sub_id
    assert events[0]["committee_name"].startswith("TW Test Committee")


# ── stage 4: bill subscriptions fire tenant-keyed events ──────────────────


@pytest.mark.asyncio
async def test_bill_subscription_amendments_no_backfill(endpoint_client, svc, db):
    """A bill subscription gets tenant-keyed amendment_filed events for NEW
    amendments only — the watcher_since gate blocks the pre-existing history
    (the HB1030 lesson, tenant edition)."""
    run = uuid.uuid4().hex[:8]
    tenant = f"tw_bill_{run}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill = await _seed_bill(conn, _measure(run, 4), f"Bill sub {run}")
        bill_number = (await conn.fetchrow(
            "SELECT bill_id FROM bills WHERE id=$1", bill
        ))["bill_id"]
        # OLD amendment — filed long before the subscription.
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, amendment_number, filed_date, status) "
            "VALUES ($1, $2, '1', now()::date - 60, 'filed') ON CONFLICT DO NOTHING",
            uuid.uuid4(), bill,
        )
    finally:
        await conn.close()

    sub_id = str(uuid.uuid4())
    r = _put(
        endpoint_client, tenant,
        [{"id": sub_id, "watchlist_id": "wl-b", "item_type": "bill",
          "jurisdiction": "AR", "bill_id": bill_number, "session_code": "2025R"}],
        svc,
    )
    assert r.status_code == 200 and r.json()["accepted"] == 1

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _backdate_subscription(conn, uuid.UUID(sub_id))
        # NEW amendment — filed after the subscription.
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, amendment_number, filed_date, status) "
            "VALUES ($1, $2, '2', now()::date, 'filed') ON CONFLICT DO NOTHING",
            uuid.uuid4(), bill,
        )
    finally:
        await conn.close()

    await emit_amendment_filed_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT payload->>'amendment_number' AS n, user_id FROM alert_events "
            "WHERE tenant_key=$1 AND event_type='amendment_filed' AND dispatched_at IS NULL", tenant,
        )
        # Only the NEW amendment; tenant-keyed (no user).
        assert [(r["n"], r["user_id"]) for r in rows] == [("2", None)]
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_dead_bill_subscription_status_baselined(endpoint_client, svc, db):
    """Subscribing to an already-dead bill baselines its disposition at
    registration — the status_changed emitter then stays quiet (no 'it died'
    email for a death the user already saw)."""
    run = uuid.uuid4().hex[:8]
    tenant = f"tw_dead_{run}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill = await _seed_bill(conn, _measure(run, 5), f"Dead bill {run}")
        await conn.execute(
            "UPDATE bills SET disposition='died_at_sine_die' WHERE id=$1", bill
        )
        bill_number = (await conn.fetchrow(
            "SELECT bill_id FROM bills WHERE id=$1", bill
        ))["bill_id"]
    finally:
        await conn.close()

    sub_id = str(uuid.uuid4())
    r = _put(
        endpoint_client, tenant,
        [{"id": sub_id, "item_type": "bill", "jurisdiction": "AR",
          "bill_id": bill_number, "session_code": "2025R"}],
        svc,
    )
    assert r.status_code == 200

    await emit_alert_events(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT payload->>'baseline' AS baseline, dispatched_at FROM alert_events "
            "WHERE tenant_key=$1 AND event_type='status_changed'", tenant,
        )
        # Exactly one row: the pre-dispatched registration baseline. The
        # emitter added nothing on top of it.
        assert len(rows) == 1
        assert rows[0]["baseline"] == "true"
        assert rows[0]["dispatched_at"] is not None
    finally:
        await conn.close()


# ── tenant alerts feed ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_alerts_feed_scoped_and_hides_baselines(endpoint_client, svc):
    run = uuid.uuid4().hex[:8]
    tenant = f"tw_feed_{run}"
    other = f"tw_feed_other_{run}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill = await _seed_bill(conn, _measure(run, 6), "Feed bill")
        for tk, baseline in ((tenant, False), (tenant, True), (other, False)):
            await conn.execute(
                "INSERT INTO alert_events (id, tenant_key, bill_id, event_type, payload) "
                "VALUES ($1, $2, $3, 'topic_match', $4::jsonb)",
                uuid.uuid4(), tk, bill,
                '{"baseline": true}' if baseline else '{"matched_terms": ["x"]}',
            )
    finally:
        await conn.close()

    r = endpoint_client.get(f"/api/tenants/{tenant}/alerts", headers=svc)
    assert r.status_code == 200
    events = r.json()
    # Only this tenant's non-baseline row.
    assert len(events) == 1
    assert events[0]["payload"] == {"matched_terms": ["x"]}


# ── backfill: tracked bills by clerk user ids ──────────────────────────────


def _post_tracked(client, clerk_user_ids, headers):
    return client.post(
        "/api/tenants/tracked-bills-by-users",
        json={"clerk_user_ids": clerk_user_ids},
        headers=headers,
    )


def test_tracked_bills_by_users_auth(endpoint_client, monkeypatch):
    monkeypatch.setattr(
        tenant_watch, "get_settings", lambda: types.SimpleNamespace(app_sync_token="")
    )
    assert _post_tracked(endpoint_client, ["user_x"], {"x-stateleg-service-token": "y"}).status_code == 503


@pytest.mark.asyncio
async def test_tracked_bills_by_users_groups_and_scopes(endpoint_client, svc):
    run = uuid.uuid4().hex[:8]
    clerk_a = f"user_a_{run}"
    clerk_b = f"user_b_{run}"
    clerk_absent = f"user_absent_{run}"  # exists, no tracked bills

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        ua = await _seed_user(conn, clerk_a)
        ub = await _seed_user(conn, clerk_b)
        await _seed_user(conn, clerk_absent)
        bill1 = await _seed_bill(conn, _measure(run, 7), "Backfill bill 1")
        bill2 = await _seed_bill(conn, _measure(run, 8), "Backfill bill 2")
        bill_ms = await _seed_bill(
            conn, _measure(run, 9), "Backfill MS bill", jurisdiction="MS"
        )
        await _seed_tracked_bill(conn, ua, bill1, tag="for")
        await _seed_tracked_bill(conn, ua, bill_ms, tag="monitor")
        await _seed_tracked_bill(conn, ub, bill2, tag="against")
    finally:
        await conn.close()

    r = _post_tracked(endpoint_client, [clerk_a, clerk_b, clerk_absent, ""], svc)
    assert r.status_code == 200
    by_user = r.json()["by_user"]

    # Only users WITH tracked bills appear; the empty user is omitted.
    assert set(by_user) == {clerk_a, clerk_b}
    assert len(by_user[clerk_a]) == 2
    assert len(by_user[clerk_b]) == 1

    # Every item carries jurisdiction (AR/MS) so the app re-resolves correctly.
    juris = {item["jurisdiction"] for item in by_user[clerk_a]}
    assert juris == {"AR", "MS"}
    b = by_user[clerk_b][0]
    assert b["session_code"] == "2025R"
    assert b["tag"] == "against"
    assert b["bill_id"].startswith("HB")


def test_tracked_bills_by_users_empty_input(endpoint_client, svc):
    r = _post_tracked(endpoint_client, [], svc)
    assert r.status_code == 200
    assert r.json() == {"by_user": {}}
