"""Buyer delivery regressions. All sends are intercepted; no production data."""

import datetime as dt
import json
import types
import uuid

import asyncpg
import pytest
from sqlalchemy import text

from legtrack_platform.workers import alert_events, notifier
from tests.conftest import TEST_DB_DSN
from tests.test_notifier_policy import _add_event, _create_user, _patch, _seed_bill


@pytest.mark.asyncio
async def test_direct_watch_baselines_existing_status_amendments_and_votes(db):
    token = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        user = await _create_user(conn, "baseline_" + token, email_enabled=True)
        bill = await _seed_bill(conn, "HB" + str(200000 + int(token, 16) % 100000))
        await conn.execute(
            "UPDATE bills SET disposition='enacted', last_action_date='2025-04-01' WHERE id=$1",
            bill,
        )
        await conn.execute(
            "INSERT INTO amendments(id,bill_id, amendment_number, chamber) VALUES (gen_random_uuid(),$1,'1','H')",
            bill,
        )
        await conn.execute(
            "INSERT INTO roll_call_votes(id,bill_id,chamber,arkleg_rcs) VALUES (gen_random_uuid(),$1,'H','99999')",
            bill,
        )
        await conn.execute("INSERT INTO tracked_bills(user_id,bill_id) VALUES ($1,$2)", user, bill)
        rows = await conn.fetch(
            "SELECT event_type, payload, dispatched_at FROM alert_events WHERE user_id=$1 AND bill_id=$2",
            user,
            bill,
        )
        assert {r["event_type"] for r in rows} == {
            "status_changed",
            "amendment_filed",
            "vote_recorded",
        }
        assert all(json.loads(r["payload"])["baseline"] and r["dispatched_at"] for r in rows)
        # A new fact after the direct watch still emits normally.
        await conn.execute(
            "INSERT INTO amendments(id,bill_id,amendment_number,chamber) VALUES (gen_random_uuid(),$1,'2','H')",
            bill,
        )
        await alert_events.emit_amendment_filed_events(db)
        await db.commit()
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM alert_events WHERE user_id=$1 AND bill_id=$2 AND dispatched_at IS NULL",
                user,
                bill,
            )
            == 1
        )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_direct_tenant_watch_baselines_unknown_date_amendment(db):
    token = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill = await _seed_bill(conn, "HB" + str(300000 + int(token, 16) % 100000))
        await conn.execute(
            "INSERT INTO amendments(id,bill_id,amendment_number,chamber) VALUES (gen_random_uuid(),$1,'1','S')",
            bill,
        )
        sub = await conn.fetchval(
            "INSERT INTO tenant_watch_subscriptions(id,tenant_key,watchlist_id,item_type,bill_id,jurisdiction) VALUES (gen_random_uuid(),$1,'watching','bill',$2,'AR') RETURNING id",
            "tenant_" + token,
            bill,
        )
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM alert_events WHERE subscription_item_id=$1 AND payload->>'baseline'='true' AND dispatched_at IS NOT NULL",
                sub,
            )
            == 1
        )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_fresh_outbox_does_not_make_2025_facts_news(db, monkeypatch):
    sends = _patch(monkeypatch)
    token = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        user = await _create_user(conn, "stale_" + token, email_enabled=True)
        bill = await _seed_bill(conn, "HB" + str(400000 + int(token, 16) % 100000))
        for event_type, field in [
            ("status_changed", "last_action_date"),
            ("amendment_filed", "filed_date"),
            ("vote_recorded", "vote_date"),
            ("topic_match", "introduced_date"),
        ]:
            await _add_event(
                conn, user, bill, event_type, dt.datetime.now(dt.UTC), {field: "2025-04-01"}
            )
    finally:
        await conn.close()
    await notifier.dispatch_pending_alerts(db)
    assert "stale_" + token + "@example.com" not in sends["to"]


@pytest.mark.asyncio
async def test_eight_changes_send_once_and_retry_does_not_replay(db, monkeypatch):
    sends = _patch(monkeypatch)
    token = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        user = await _create_user(conn, "digest_" + token, email_enabled=True)
        bill = await _seed_bill(conn, "HB" + str(500000 + int(token, 16) % 100000))
        for i in range(8):
            await _add_event(
                conn,
                user,
                bill,
                "amendment_filed",
                dt.datetime.now(dt.UTC),
                {"amendment_number": str(i + 1)},
            )
    finally:
        await conn.close()
    await notifier.dispatch_pending_alerts(db)
    await notifier.dispatch_pending_alerts(db)
    assert sends["to"].count("digest_" + token + "@example.com") == 1
    assert "8 changes" in sends["subjects"]


@pytest.mark.asyncio
async def test_failed_digest_reuses_immutable_body_and_idempotency_key(db, monkeypatch):
    _patch(monkeypatch)
    token = uuid.uuid4().hex[:8]
    attempts = []

    async def send(*args, **kwargs):
        attempts.append((args[3:7], kwargs.get("idempotency_key")))
        return len(attempts) > 1

    monkeypatch.setattr(notifier, "_send_via_resend", send)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        user = await _create_user(conn, "retry_" + token, email_enabled=True)
        bill = await _seed_bill(conn, "HB" + str(600000 + int(token, 16) % 100000))
        event = await _add_event(
            conn,
            user,
            bill,
            "status_changed",
            dt.datetime.now(dt.UTC),
            {"new_disposition": "enacted"},
        )
    finally:
        await conn.close()
    await notifier.dispatch_pending_alerts(db)
    await notifier.dispatch_pending_alerts(db)
    assert len(attempts) == 2
    assert attempts[0] == attempts[1]
    assert attempts[0][1].startswith("stategov-alerts/")
    assert await db.scalar(
        text("SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id=:id"), {"id": event}
    )


def test_clean_multipart_copy_and_session_link():
    row = types.SimpleNamespace(
        event_type="amendment_filed",
        payload={"amendment_number": "1", "chamber": "H"},
        bill_number="HB1001",
        session_code="2027R",
        title="AN ACT CONCERNING MEDICAID & HOUSING",
        status=None,
        last_action_date=None,
        chamber="H",
    )
    subject, html, plain = notifier._render_email(row, "admin@example.org")
    assert "HB1001" in subject and "Amendment 1 filed" in subject and "Medicaid" in subject
    for body in (html, plain):
        assert "bills/HB1001?session=2027R" in body
        assert "raw, from ArkLeg" not in body and "(none)" not in body
        assert "gavel." not in body and "—" not in body
    assert "&amp;" in html and "& HOUSING" not in html
    assert "Unsubscribe" in plain and "Unsubscribe" in html
    assert "https://app.stategov.io/lists" in html
    assert "Manage tracking: https://app.stategov.io/lists" in plain


def test_same_bill_number_across_sessions_stays_two_changes():
    rows = [
        types.SimpleNamespace(
            event_type="status_changed",
            payload={"new_disposition": "enacted"},
            bill_number="HB1001",
            session_code=session,
            title="Housing",
            status=None,
            last_action_date=None,
            chamber="H",
        )
        for session in ("2025R", "2027R")
    ]
    assert len(notifier._collapse_duplicates([notifier._digest_item(r) for r in rows])) == 2


@pytest.mark.asyncio
async def test_keyword_import_is_not_a_new_filing(db):
    token = uuid.uuid4().hex[:8]
    term = "housing" + token
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sub = uuid.uuid4()
        await conn.execute(
            "INSERT INTO tenant_watch_subscriptions(id,tenant_key,watchlist_id,item_type,jurisdiction,topic_terms,created_at) VALUES ($1,$2,'watching','topic','AR',$3::jsonb,now()-interval '1 day')",
            sub,
            "keyword_" + token,
            json.dumps([term]),
        )
        expected = None
        for i, (age, disposition, is_test) in enumerate(
            [
                (0, "pending", False),
                (700, "pending", False),
                (0, "enacted", False),
                (0, "pending", True),
            ]
        ):
            bill = await _seed_bill(
                conn, "HB" + str(1000000 + int(token, 16) % 100000 + i * 100000)
            )
            await conn.execute(
                "UPDATE bills SET title=$2, introduced_date=CURRENT_DATE-$3::int, disposition=$4 WHERE id=$1",
                bill,
                ("TEST BILL " if is_test else "An act concerning ") + term,
                age,
                disposition,
            )
            if i == 0:
                expected = bill
        await alert_events.emit_topic_match_events(db)
        await db.commit()
        actual = await conn.fetch(
            "SELECT bill_id FROM alert_events WHERE subscription_item_id=$1", sub
        )
        assert [r["bill_id"] for r in actual] == [expected]
        await alert_events.emit_topic_match_events(db)
        await db.commit()
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM alert_events WHERE subscription_item_id=$1", sub
            )
            == 1
        )
    finally:
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cadence", ["immediate", "daily"])
async def test_partial_tenant_failure_never_repeats_success(db, monkeypatch, cadence):
    from tests.test_digest_drain import _create_tenant, _add_tenant_event

    _patch(monkeypatch)
    token = uuid.uuid4().hex[:8]
    good = f"a_{token}@example.com"
    bad = f"b_{token}@example.com"
    attempts = []

    async def send(*args, **kwargs):
        to = args[3]
        attempts.append(to)
        return to != bad or attempts.count(bad) > 1

    monkeypatch.setattr(notifier, "_send_via_resend", send)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        tenant = "partial_" + token
        await _create_tenant(conn, tenant, emails=[good, bad], cadence=cadence)
        bill = await _seed_bill(conn, "HB" + str(1500000 + int(token, 16) % 100000))
        await _add_tenant_event(
            conn,
            tenant,
            bill,
            "status_changed",
            dt.datetime.now(dt.UTC),
            {"new_disposition": "enacted"},
        )
    finally:
        await conn.close()
    await notifier.dispatch_pending_alerts(db)
    await notifier.dispatch_pending_alerts(db)
    assert attempts.count(good) == 1
    assert attempts.count(bad) == 2


def test_date_only_filing_stays_on_arkansas_calendar_day():
    assert notifier._format_ct(notifier._parse_ts("2027-01-08")).startswith("Jan 8, 2027")


def test_retired_hosts_map_to_app():
    from legtrack_platform.config import Settings

    for retired in ("https://gavel.stategov.io", "https://floor.stategov.io/"):
        assert Settings(web_base_url=retired).web_base_url == "https://app.stategov.io"


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["opt_out", "expired"])
async def test_pending_batch_cannot_bypass_optout_or_idempotency_expiry(db, monkeypatch, stop):
    _patch(monkeypatch)
    token = uuid.uuid4().hex[:8]
    calls = []

    async def fail(*args, **kwargs):
        calls.append(args[3])
        return False

    monkeypatch.setattr(notifier, "_send_via_resend", fail)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        user = await _create_user(conn, "stop_" + token, email_enabled=True)
        bill = await _seed_bill(conn, "HB" + str(1700000 + int(token, 16) % 100000))
        await _add_event(conn, user, bill, "status_changed", dt.datetime.now(dt.UTC))
        await notifier.dispatch_pending_alerts(db)
        if stop == "opt_out":
            await conn.execute("UPDATE users SET email_enabled=false WHERE id=$1", user)
        else:
            await conn.execute(
                "UPDATE alert_email_batches SET created_at=now()-interval '25 hours' WHERE recipient=$1",
                "stop_" + token + "@example.com",
            )
        await notifier.dispatch_pending_alerts(db)
        assert calls.count("stop_" + token + "@example.com") == 1
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_deployment_fence_leaves_historical_outbox_untouched(db, monkeypatch):
    sends = _patch(monkeypatch)
    token = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        user = await _create_user(conn, "fence_" + token, email_enabled=True)
        bill = await _seed_bill(conn, "HB" + str(1900000 + int(token, 16) % 100000))
        old = await _add_event(
            conn, user, bill, "status_changed", dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)
        )
        await conn.execute("UPDATE alert_email_policy SET started_at=clock_timestamp() WHERE id=1")
        fresh = await _add_event(
            conn, user, bill, "amendment_filed", dt.datetime.now(dt.UTC), {"amendment_number": "1"}
        )
        await notifier.dispatch_pending_alerts(db)
        assert (
            await conn.fetchval("SELECT dispatched_at FROM alert_events WHERE id=$1", old) is None
        )
        assert (
            await conn.fetchval("SELECT dispatched_at FROM alert_events WHERE id=$1", fresh)
            is not None
        )
        assert sends["to"].count("fence_" + token + "@example.com") == 1
    finally:
        await conn.execute("UPDATE alert_email_policy SET started_at='2000-01-01' WHERE id=1")
        await conn.close()


@pytest.mark.parametrize(
    "event_type,payloads",
    [
        (
            "vote_recorded",
            [
                {"vote_id": "first", "yeas": 71, "nays": 18},
                {"vote_id": "second", "yeas": 71, "nays": 18},
            ],
        ),
        (
            "amendment_filed",
            [{"amendment_number": "1", "chamber": "H"}, {"amendment_number": "1", "chamber": "S"}],
        ),
    ],
)
def test_distinct_votes_and_chamber_amendments_do_not_collapse(event_type, payloads):
    rows = [
        types.SimpleNamespace(
            event_type=event_type,
            payload=p,
            bill_number="HB1001",
            session_code="2027R",
            title="Housing",
            status=None,
            last_action_date=None,
            chamber="H",
        )
        for p in payloads
    ]
    assert len(notifier._collapse_duplicates([notifier._digest_item(r) for r in rows])) == 2


@pytest.mark.asyncio
async def test_untracking_cancels_pending_delivery_without_rewriting_outbox(db, monkeypatch):
    _patch(monkeypatch)
    token = uuid.uuid4().hex[:8]
    calls = []

    async def fail(*args, **kwargs):
        calls.append(args[3])
        return False

    monkeypatch.setattr(notifier, "_send_via_resend", fail)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        user = await _create_user(conn, "untrack_" + token, email_enabled=True)
        bill = await _seed_bill(conn, "HB" + str(2000000 + int(token, 16) % 100000))
        await conn.execute("INSERT INTO tracked_bills(user_id,bill_id) VALUES ($1,$2)", user, bill)
        event = await _add_event(conn, user, bill, "status_changed", dt.datetime.now(dt.UTC))
        await notifier.dispatch_pending_alerts(db)
        await conn.execute("DELETE FROM tracked_bills WHERE user_id=$1 AND bill_id=$2", user, bill)
        await notifier.dispatch_pending_alerts(db)
        assert calls.count("untrack_" + token + "@example.com") == 1
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM alert_email_cancellations WHERE event_id=$1", event
            )
            == 1
        )
        assert (
            await conn.fetchval("SELECT dispatched_at FROM alert_events WHERE id=$1", event) is None
        )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_provider_request_keeps_multipart_brand_and_idempotency(monkeypatch):
    import httpx

    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"id": "sample-provider-id"})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs),
    )
    settings = types.SimpleNamespace(
        resend_api_key="unit-test-key",
        resend_from_email="noreply@stateleg.com",
        resend_from_name="StateLeg",
    )
    assert await notifier._send_alert_email(
        settings,
        "admin@example.org",
        "Review sample",
        "<p>Sample</p>",
        "Sample",
        idempotency_key="stategov-alerts/test-batch",
    )
    request = requests[0]
    assert request.headers["Idempotency-Key"] == "stategov-alerts/test-batch"
    payload = json.loads(request.content)
    assert payload["to"] == ["admin@example.org"]
    assert payload["from"] == "StateGov <noreply@stateleg.com>"
    assert payload["html"] == "<p>Sample</p>" and payload["text"] == "Sample"
    assert payload["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"


@pytest.mark.asyncio
async def test_changing_keyword_watch_cancels_old_matches_and_resets_start(db):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        token = uuid.uuid4().hex[:8]
        sub = uuid.uuid4()
        await conn.execute(
            "INSERT INTO tenant_watch_subscriptions(id,tenant_key,watchlist_id,item_type,jurisdiction,topic_terms,created_at) VALUES ($1,$2,'watching','topic','AR','[\"housing\"]',now()-interval '30 days')",
            sub,
            "edit_" + token,
        )
        bill = await _seed_bill(conn, "HB" + str(2100000 + int(token, 16) % 100000))
        event = await conn.fetchval(
            "INSERT INTO alert_events(tenant_key,subscription_item_id,bill_id,event_type,payload) VALUES ($1,$2,$3,'topic_match','{}') RETURNING id",
            "edit_" + token,
            sub,
            bill,
        )
        await conn.execute(
            "UPDATE tenant_watch_subscriptions SET topic_terms='[\"medicaid\"]' WHERE id=$1", sub
        )
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM alert_email_cancellations WHERE event_id=$1", event
            )
            == 1
        )
        assert await conn.fetchval(
            "SELECT created_at > now()-interval '1 minute' FROM tenant_watch_subscriptions WHERE id=$1",
            sub,
        )
    finally:
        await conn.close()
