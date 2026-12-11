"""Hot Bills: amendment_filed and agenda_amendment go out right away.

Three send paths read a Hot Bill:

- the notification router: a pinned bill (user_hot_bills) turns a digest
  amendment cell into immediate, per channel; off stays off, a locked cell
  keeps its cadence, every other bill and event type keeps its cadence;
- the legacy notifier: an account that takes amendments daily or weekly gets
  an amendment on a personally pinned bill in the immediate pass;
- organization mail: a top priority bill (org_bill_records.priority) sends its
  amendments right away to digest readers, and their digest does not repeat it.

Plus the alert copy: "filed (pending adoption)" until the chamber adopts it.
"""

from __future__ import annotations

import json
import types
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from legtrack_platform.org_mail import jobs
from legtrack_platform.workers import notification_router as nr
from legtrack_platform.workers import notifier
from tests import test_alert_channels_wave_c as wave_c
from tests.test_alert_channels_wave_c import _MADE, _bill, _q, _rows, _user
from tests.test_hot_bills_track import _bill_key, _event, _org, _pin
from tests.test_org_mail import _college, _db, _log, _run, _seed, _sql
from tests.test_org_mail import dry as dry

_clean_slate = wave_c._clean_slate
rdb = wave_c.rdb

DIGEST_RULE = {"cadence": "digest", "set_by": "user"}


async def _personal_policy(uid: uuid.UUID, rules: dict) -> None:
    await _q(
        "INSERT INTO user_alert_policies (user_id, tenant_key, rules) VALUES ($1, NULL, $2::jsonb)",
        uid,
        json.dumps(rules),
    )


async def _user_event(
    uid: uuid.UUID, bill: uuid.UUID, event_type: str, payload: dict | None = None
):
    rows = await _q(
        "INSERT INTO alert_events (user_id, bill_id, event_type, payload) "
        "VALUES ($1, $2, $3, $4::jsonb) RETURNING id",
        uid,
        bill,
        event_type,
        json.dumps(payload or {"amendment_number": "2", "chamber": "H"}),
    )
    _MADE["events"].append(rows[0]["id"])
    return rows[0]["id"]


# ---------------------------------------------------------------- the router


@pytest.mark.asyncio
@pytest.mark.usefixtures("router_window")
async def test_router_sends_hot_bill_amendments_right_away(rdb):
    uid, _clerk = await _user()
    await _personal_policy(
        uid,
        {
            "amendments": {"email": DIGEST_RULE, "push": DIGEST_RULE},
            "bill_moves": {"email": DIGEST_RULE},
        },
    )
    hot, cold = await _bill(), await _bill()
    # The app's key form, with a prefix and in lower case, still matches.
    await _pin(uid, None, f"bill:{(await _bill_key(hot)).lower()}")
    now = datetime.now(UTC)
    filed_hot = await _user_event(uid, hot, "amendment_filed")
    agenda_hot = await _user_event(uid, hot, "agenda_amendment")
    filed_cold = await _user_event(uid, cold, "amendment_filed")
    status_hot = await _user_event(uid, hot, "status_changed", {})
    await nr.route_pending_events(rdb, now)

    for eid in (filed_hot, agenda_hot):
        (email,) = await _rows([eid], "email")
        assert email["cadence"] == "immediate" and email["status"] == "pending"
        assert email["scheduled_for"] <= now + timedelta(seconds=61)
    (cold_email,) = await _rows([filed_cold], "email")
    assert cold_email["cadence"] == "digest"
    assert cold_email["scheduled_for"] > now + timedelta(minutes=5)
    # Only amendments jump the queue; a status change keeps the digest.
    (status_email,) = await _rows([status_hot], "email")
    assert status_email["cadence"] == "digest"


@pytest.mark.asyncio
@pytest.mark.usefixtures("router_window")
async def test_router_hot_bill_keeps_off_and_immediate(rdb):
    uid, _clerk = await _user()
    await _personal_policy(
        uid,
        {
            "amendments": {
                "email": {"cadence": "off", "set_by": "user"},
                "push": {"cadence": "immediate", "set_by": "user"},
            }
        },
    )
    hot = await _bill()
    await _pin(uid, None, await _bill_key(hot))
    eid = await _user_event(uid, hot, "amendment_filed")
    await nr.route_pending_events(rdb, datetime.now(UTC))
    assert await _rows([eid], "email") == []
    (push,) = await _rows([eid], "push")
    assert push["cadence"] == "immediate"


@pytest.mark.asyncio
@pytest.mark.usefixtures("router_window")
async def test_router_respects_an_org_locked_digest(rdb):
    uid, clerk = await _user()
    org = await _org(clerk, {"amendments": {"email": {"cadence": "digest", "locked": True}}})
    hot = await _bill()
    await _pin(uid, org, await _bill_key(hot))
    eid = await _event(org, hot, "amendment_filed", {"amendment_number": "1"})
    await nr.route_pending_events(rdb, datetime.now(UTC))
    (email,) = await _rows([eid], "email")
    assert email["cadence"] == "digest"


@pytest.mark.asyncio
@pytest.mark.usefixtures("router_window")
async def test_router_org_pin_counts_only_in_that_org(rdb):
    uid, clerk = await _user()
    org = await _org(clerk, {"amendments": {"email": {"cadence": "digest", "locked": False}}})
    pinned_here, pinned_personally = await _bill(), await _bill()
    await _pin(uid, org, await _bill_key(pinned_here))
    await _pin(uid, None, await _bill_key(pinned_personally))
    here = await _event(org, pinned_here, "amendment_filed", {"amendment_number": "1"})
    there = await _event(org, pinned_personally, "amendment_filed", {"amendment_number": "1"})
    await nr.route_pending_events(rdb, datetime.now(UTC))
    (a,) = await _rows([here], "email")
    (b,) = await _rows([there], "email")
    assert a["cadence"] == "immediate"
    assert b["cadence"] == "digest"


# ---------------------------------------------------------------- the legacy notifier


def _patch_send(monkeypatch):
    sent: list[str] = []

    async def fake_send(*a, **_k):
        sent.append(a[3])
        return True

    async def fake_sleep(_s):
        return None

    monkeypatch.setattr(notifier.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(notifier, "_send_via_resend", fake_send)
    monkeypatch.setattr(
        notifier,
        "get_settings",
        lambda: types.SimpleNamespace(
            resend_api_key="re_test",
            resend_from_email="noreply@example.org",
            resend_from_name="StateGov",
            alert_dispatch_floor_hours=48,
            email_link_secret="test-email-link-secret-do-not-ship",
            web_base_url="https://app.stategov.io",
        ),
    )
    return sent


async def _dispatched(eid) -> bool:
    (row,) = await _q("SELECT dispatched_at IS NOT NULL AS d FROM alert_events WHERE id = $1", eid)
    return row["d"]


@pytest.mark.asyncio
async def test_legacy_immediate_pass_sends_hot_bill_amendments(rdb, monkeypatch):
    sent = _patch_send(monkeypatch)
    daily = {"amendment_filed": "daily", "agenda_amendment": "weekly", "status_changed": "daily"}
    uid, clerk = await _user()
    await _q(
        "UPDATE users SET email_event_cadences = $2::jsonb WHERE id = $1", uid, json.dumps(daily)
    )
    off_uid, off_clerk = await _user()
    await _q(
        "UPDATE users SET email_event_cadences = $2::jsonb WHERE id = $1",
        off_uid,
        json.dumps({**daily, "amendment_filed": "off"}),
    )
    hot, cold = await _bill(), await _bill()
    await _pin(uid, None, f"bill:{await _bill_key(hot)}")
    await _pin(off_uid, None, await _bill_key(hot))
    filed_hot = await _user_event(uid, hot, "amendment_filed")
    agenda_hot = await _user_event(
        uid,
        hot,
        "agenda_amendment",
        {
            "amendment_number": "3",
            "chamber": "H",
            "meeting_date": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
        },
    )
    filed_cold = await _user_event(uid, cold, "amendment_filed")
    status_hot = await _user_event(uid, hot, "status_changed", {})
    off_hot = await _user_event(off_uid, hot, "amendment_filed")

    await notifier.dispatch_immediate_digests(rdb)
    await rdb.commit()

    assert sent.count(f"{clerk}@example.com") == 1  # one immediate email, both hot amendments
    assert f"{off_clerk}@example.com" not in sent
    assert await _dispatched(filed_hot) and await _dispatched(agenda_hot)
    assert not await _dispatched(filed_cold)
    assert not await _dispatched(status_hot)
    assert not await _dispatched(off_hot)


@pytest.mark.asyncio
async def test_legacy_org_pin_does_not_change_personal_alerts(rdb, monkeypatch):
    sent = _patch_send(monkeypatch)
    uid, clerk = await _user()
    await _q(
        "UPDATE users SET email_event_cadences = $2::jsonb WHERE id = $1",
        uid,
        json.dumps({"amendment_filed": "daily"}),
    )
    bill = await _bill()
    await _pin(uid, f"org:org_{uuid.uuid4().hex[:8]}", await _bill_key(bill))
    eid = await _user_event(uid, bill, "amendment_filed")
    await notifier.dispatch_immediate_digests(rdb)
    await rdb.commit()
    assert f"{clerk}@example.com" not in sent
    assert not await _dispatched(eid)


# ---------------------------------------------------------------- the alert copy


def _row(event_type: str, payload: dict):
    return types.SimpleNamespace(
        event_type=event_type,
        payload=payload,
        bill_number="HB1001",
        chamber="H",
        title="An act concerning campus housing",
        session_code="2025R",
    )


@pytest.mark.parametrize(
    ("status", "words"),
    [
        (None, "Amendment 2 filed (pending adoption)"),
        ("filed", "Amendment 2 filed (pending adoption)"),
        ("recommended", "Amendment 2 filed (pending adoption)"),
        ("adopted", "Amendment 2 adopted"),
        ("withdrawn", "Amendment 2 withdrawn"),
    ],
)
def test_amendment_copy_says_filed_or_adopted(status, words):
    payload = {"amendment_number": "2", "chamber": "H"}
    if status:
        payload["amendment_status"] = status
    subject, line, headline = notifier._bill_event_parts(
        _row("amendment_filed", payload), "amendment_filed"
    )
    assert headline == f"HB1001: {words}"
    assert subject.endswith(words)
    for part in (subject, line, headline):
        assert "\u2014" not in part and "\u2013" not in part


def test_agenda_amendment_copy_says_filed_or_adopted():
    when = (datetime.now(UTC) + timedelta(days=3)).isoformat()
    filed = notifier._bill_event_parts(
        _row("agenda_amendment", {"amendment_number": "4", "meeting_date": when}),
        "agenda_amendment",
    )
    assert filed[2] == "HB1001: Amendment 4 filed (pending adoption) ahead of the hearing"
    adopted = notifier._bill_event_parts(
        _row(
            "agenda_amendment",
            {"amendment_number": "4", "meeting_date": when, "amendment_status": "adopted"},
        ),
        "agenda_amendment",
    )
    assert adopted[2] == "HB1001: Amendment 4 adopted ahead of the hearing"


# ---------------------------------------------------------------- organization mail


async def _top(seed: dict) -> None:
    await _sql(
        "INSERT INTO org_bill_records (tenant_key, bill_ref, priority) VALUES ($1, $2, 'top')",
        f"user:{seed['clerk']}",
        seed["key"],
    )


@pytest.mark.asyncio
async def test_org_mail_top_priority_amendment_goes_right_away_to_digest_readers(dry):
    run = _run()
    seed = await _seed(run)
    await _top(seed)
    now = datetime(2027, 1, 20, 15, 0, tzinfo=UTC)
    college = _college(seed, now - timedelta(hours=1))
    engine, db = await _db()
    try:
        await jobs.amendment_alerts(db, now, college)
        await jobs.amendment_alerts(db, now + timedelta(minutes=10), college)
        # The next morning's digest: the lead already had it, so nothing more.
        await jobs.amendment_alerts(db, now + timedelta(hours=24), college)
    finally:
        await db.close()
        await engine.dispose()
    rows = await _log(seed["clerk"])
    assert sorted((r["kind"], r["to_email"]) for r in rows) == sorted(
        [("amend_now", seed["owner"]), ("amend_now", seed["lead"])]
    )
    lead = next(r for r in rows if r["to_email"] == seed["lead"])
    assert lead["items"] == [f"{seed['key']}|H1"]


@pytest.mark.asyncio
async def test_org_mail_ordinary_bill_stays_in_the_digest(dry):
    run = _run()
    seed = await _seed(run)
    await _sql(
        "INSERT INTO org_bill_records (tenant_key, bill_ref, priority) VALUES ($1, $2, 'high')",
        f"user:{seed['clerk']}",
        seed["key"],
    )
    now = datetime(2027, 1, 20, 15, 0, tzinfo=UTC)
    college = _college(seed, now - timedelta(hours=1))
    engine, db = await _db()
    try:
        await jobs.amendment_alerts(db, now, college)
        await jobs.amendment_alerts(db, now + timedelta(hours=24), college)
    finally:
        await db.close()
        await engine.dispose()
    rows = await _log(seed["clerk"])
    assert sorted((r["kind"], r["to_email"]) for r in rows) == sorted(
        [("amend_now", seed["owner"]), ("amend_digest", seed["lead"])]
    )


@pytest.mark.asyncio
async def test_org_mail_app_only_reader_gets_no_email_for_a_hot_bill(dry):
    run = _run()
    seed = await _seed(
        run,
        route={
            "def": "app",
            "people": {"me": "off"},
            "added": [{"id": "p1", "name": "Campus Lead", "email": f"lead-{run}@example.com"}],
        },
    )
    await _top(seed)
    now = datetime(2027, 1, 20, 15, 0, tzinfo=UTC)
    engine, db = await _db()
    try:
        await jobs.amendment_alerts(db, now, _college(seed, now - timedelta(hours=1)))
    finally:
        await db.close()
        await engine.dispose()
    assert await _log(seed["clerk"]) == []


def test_hot_bills_reads_top_priority_only():
    assert jobs.hot_bills({"a": "top", "b": "high", "c": "watch", "d": "top"}) == {"a", "d"}
