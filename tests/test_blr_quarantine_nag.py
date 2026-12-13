"""Operator nag for held BLR quarantine rows (workers/blr_quarantine_nag.py).

Synthetic sessions and bills only, created per test and removed after. Nothing
reaches Resend: the send is a fake that records its payload. Every pass is
narrowed to this test's bills (`only_bills`) so held rows from other tests in
the shared database never change the outcome.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from legtrack_platform.config import get_settings
from legtrack_platform.workers import blr_quarantine_nag as nag
from legtrack_platform.workers import org_mail
from tests.conftest import TEST_DB_URL

DASHES = re.compile("[\u2012\u2013\u2014\u2015\u2212]")
NOW = datetime(2031, 3, 4, 15, 0, tzinfo=UTC)


class FakePost:
    def __init__(self, ok: bool = True):
        self.ok = ok
        self.calls: list[tuple[dict[str, Any], str]] = []

    async def __call__(self, payload, idem, settings):
        self.calls.append((payload, idem))
        if self.ok:
            return True, f"re_fake_{len(self.calls)}", None
        return False, None, "resend 500: Bearer re_secret_value_123 failed"


def settings(**over):
    base = {
        "blr_quarantine_nag_enabled": True,
        "blr_quarantine_nag_to": "ops.a@example.org",
        "blr_quarantine_nag_interval_minutes": 20,
        "feedback_digest_to": "",
        "org_mail_kill": False,
        "resend_api_key": "re_test_not_real",
    }
    base.update(over)
    return get_settings().model_copy(update=base)


@pytest.fixture
async def conn():
    engine = create_async_engine(TEST_DB_URL, poolclass=NullPool)
    async with engine.connect() as c:
        yield c
        await c.rollback()
    await engine.dispose()


@pytest.fixture
async def held(conn):
    """One session, two bills, two held rows (one BLR-02 with a candidate, one BLR-07)."""
    run = uuid4().hex[:6]
    sid, b1, b2 = uuid4(), uuid4(), uuid4()
    code = f"N{run}"
    await conn.execute(
        text("INSERT INTO sessions (id, code, year, session_type, name) "
             "VALUES (:id, :c, 2031, 'regular', 'Nag test')"),
        {"id": sid, "c": code},
    )
    for bid, measure, n in ((b1, "HB1001", 1001), (b2, "SB22", 22)):
        await conn.execute(
            text("INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
                 "VALUES (:id, :s, :m, :ch, 'B', :n, 'Synthetic test bill')"),
            {"id": bid, "s": sid, "m": measure, "ch": measure[0], "n": n},
        )
    rows = [
        (b1, "BLR-02", "floor vote while still in committee", {
            "action_date": "2031-03-03T16:00:00+00:00", "chamber": "H",
            "action_description": "Read the third time and passed",
        }, ["HB1010"], NOW - timedelta(hours=3)),
        (b2, "BLR-07", "action dated in the future", {
            "action_date": "2031-04-01T16:00:00+00:00", "chamber": "S",
            "action_description": "Placed on calendar",
        }, [], NOW - timedelta(minutes=40)),
    ]
    qids = []
    for bid, rule, detail, suspect, cands, seen in rows:
        qid = uuid4()
        qids.append(qid)
        await conn.execute(
            text("INSERT INTO bill_action_quarantine (id, action_id, bill_id, rule, detail, status, "
                 "suspect_row, candidate_bills, first_seen_at) VALUES (:id, :a, :b, :r, :d, "
                 "'quarantined', CAST(:s AS jsonb), CAST(:c AS jsonb), :f)"),
            {"id": qid, "a": uuid4(), "b": bid, "r": rule, "d": detail,
             "s": json.dumps(suspect), "c": json.dumps(cands), "f": seen},
        )
    await conn.commit()
    try:
        yield {"code": code, "bills": [b1, b2], "qids": qids}
    finally:
        await conn.rollback()
        await conn.execute(text("DELETE FROM sessions WHERE id = :id"), {"id": sid})
        await conn.commit()


async def ledger(conn, qids) -> dict:
    rows = (
        await conn.execute(
            text("SELECT id, last_notified_at, notify_count FROM bill_action_quarantine "
                 "WHERE id = ANY(:ids)"),
            {"ids": qids},
        )
    ).mappings().all()
    await conn.commit()
    return {r["id"]: dict(r) for r in rows}


async def run(conn, held, s=None, now=NOW, post=None):
    return await nag.run_nag(conn, s or settings(), now, post=post, only_bills=held["bills"])


async def test_initial_send_lists_every_held_row_and_stamps(conn, held):
    post = FakePost()
    out = await run(conn, held, post=post)
    assert out["status"] == "sent" and out["held"] == 2
    assert len(post.calls) == 1
    payload, idem = post.calls[0]
    assert payload["to"] == ["ops.a@example.org"]
    assert payload["subject"].startswith("[Action needed] 2 BLR actions held in quarantine")
    assert idem.startswith("blr-nag:")
    for body in (payload["text"], payload["html"]):
        assert "BLR-02" in body and "BLR-07" in body
        assert f"{held['code']}:HB1001" in body and f"{held['code']}:SB22" in body
        assert "HB1010" in body
        assert "Read the third time and passed" in body
        assert "https://app.stategov.io/?go=/bills" in body
        assert f"?go=/bill/{held['code']}:HB1001" in body
        assert "3 h" in body
        assert not DASHES.search(body)
    assert not DASHES.search(payload["subject"])
    led = await ledger(conn, held["qids"])
    assert all(r["notify_count"] == 1 and r["last_notified_at"] == NOW for r in led.values())


async def test_no_repeat_inside_interval_then_repeat_after(conn, held):
    post = FakePost()
    await run(conn, held, post=post)
    out = await run(conn, held, now=NOW + timedelta(minutes=10), post=post)
    assert out == {"status": "not_due", "held": 2}
    assert len(post.calls) == 1
    out = await run(conn, held, now=NOW + timedelta(minutes=20), post=post)
    assert out["status"] == "sent"
    assert len(post.calls) == 2
    assert post.calls[0][1] != post.calls[1][1]
    led = await ledger(conn, held["qids"])
    assert all(r["notify_count"] == 2 for r in led.values())
    assert "Already sent 1 time" in post.calls[1][0]["text"]


async def test_new_held_row_is_sent_immediately(conn, held):
    post = FakePost()
    await run(conn, held, post=post)
    await conn.execute(
        text("UPDATE bill_action_quarantine SET last_notified_at = NULL, notify_count = 0 "
             "WHERE id = :id"),
        {"id": held["qids"][1]},
    )
    await conn.commit()
    out = await run(conn, held, now=NOW + timedelta(minutes=5), post=post)
    assert out["status"] == "sent" and out["held"] == 2


@pytest.mark.parametrize("resolved", ["approved", "suppressed", "reconciled"])
async def test_stops_once_resolved(conn, held, resolved):
    post = FakePost()
    await run(conn, held, post=post)
    await conn.execute(
        text("UPDATE bill_action_quarantine SET status = :s, resolved_at = now() WHERE id = :id"),
        {"s": resolved, "id": held["qids"][0]},
    )
    await conn.commit()
    out = await run(conn, held, now=NOW + timedelta(minutes=25), post=post)
    assert out["status"] == "sent" and out["held"] == 1
    assert "BLR-02" not in post.calls[1][0]["text"]
    await conn.execute(
        text("UPDATE bill_action_quarantine SET status = :s, resolved_at = now() WHERE id = :id"),
        {"s": resolved, "id": held["qids"][1]},
    )
    await conn.commit()
    out = await run(conn, held, now=NOW + timedelta(hours=2), post=post)
    assert out == {"status": "none_held", "held": 0}
    assert len(post.calls) == 2


async def test_failure_leaves_rows_unstamped_and_retries(conn, held, caplog):
    bad = FakePost(ok=False)
    out = await run(conn, held, post=bad)
    assert out["status"] == "failed"
    assert "re_secret_value_123" not in caplog.text
    led = await ledger(conn, held["qids"])
    assert all(r["notify_count"] == 0 and r["last_notified_at"] is None for r in led.values())
    good = FakePost()
    out = await run(conn, held, now=NOW + timedelta(minutes=1), post=good)
    assert out["status"] == "sent"


async def test_off_kill_and_no_recipient_send_nothing(conn, held):
    post = FakePost()
    assert await run(conn, held, s=settings(blr_quarantine_nag_enabled=False), post=post) == {}
    assert await run(conn, held, s=settings(org_mail_kill=True), post=post) == {}
    assert await run(conn, held, s=settings(blr_quarantine_nag_to=""), post=post) == {}
    assert post.calls == []
    led = await ledger(conn, held["qids"])
    assert all(r["notify_count"] == 0 for r in led.values())


async def test_falls_back_to_feedback_digest_to(conn, held):
    post = FakePost()
    s = settings(blr_quarantine_nag_to="", feedback_digest_to="ops.b@example.org, ops.c@example.org")
    out = await run(conn, held, s=s, post=post)
    assert out["status"] == "sent"
    assert post.calls[0][0]["to"] == ["ops.b@example.org", "ops.c@example.org"]


def test_defaults_and_helpers():
    s = get_settings()
    assert s.blr_quarantine_nag_enabled is False
    assert s.blr_quarantine_nag_to == ""
    assert s.blr_quarantine_nag_interval_minutes == 20
    assert s.blr_quarantine_nag_desk_url == "https://app.stategov.io/?go=/bills"
    assert nag.age(NOW - timedelta(minutes=5), NOW) == "5 min"
    assert nag.age(NOW - timedelta(hours=26, minutes=3), NOW) == "1 d 2 h"
    rows = [{"id": "a", "notify_count": 0}, {"id": "b", "notify_count": 0}]
    every = timedelta(minutes=20)
    k1 = nag.idempotency_key(rows, NOW, every)
    # A retry of the same unsent state in the same window keeps the key; the
    # next window or a sent one moves it on.
    assert k1 == nag.idempotency_key(list(reversed(rows)), NOW + timedelta(minutes=19), every)
    assert k1 != nag.idempotency_key(rows, NOW + timedelta(minutes=20), every)
    sent = [{**r, "notify_count": 1} for r in rows]
    assert k1 != nag.idempotency_key(sent, NOW + timedelta(minutes=5), every)
    # A run that starts a little early still repeats on the 20 minute cadence.
    last = [{"last_notified_at": NOW}]
    assert not nag.is_due(last, NOW + timedelta(minutes=10), every)
    assert nag.is_due(last, NOW + timedelta(minutes=19, seconds=30), every)


async def test_org_mail_pass_is_off_by_default_and_never_raises(monkeypatch):
    assert await org_mail.blr_quarantine_nag_pass() == {}

    async def boom(_settings):
        raise RuntimeError("down")

    monkeypatch.setattr(
        org_mail, "get_settings", lambda: settings()
    )
    monkeypatch.setattr(nag, "run_pass", boom)
    assert await org_mail.blr_quarantine_nag_pass() == {}


async def test_retry_in_the_same_window_after_a_failed_stamp_resends_the_same_email(conn, held):
    """Resend took the send but the stamp failed: the next pass in the same
    window sends the same payload under the same key (Resend answers with the
    first send); the next window gets a new key."""
    post = FakePost()
    await run(conn, held, post=post)
    await conn.execute(
        text("UPDATE bill_action_quarantine SET last_notified_at = NULL, notify_count = 0 "
             "WHERE id = ANY(:ids)"),
        {"ids": held["qids"]},
    )
    await conn.commit()
    await run(conn, held, now=NOW + timedelta(minutes=10), post=post)
    assert len(post.calls) == 2
    assert post.calls[0] == post.calls[1]
    await conn.execute(
        text("UPDATE bill_action_quarantine SET last_notified_at = NULL, notify_count = 0 "
             "WHERE id = ANY(:ids)"),
        {"ids": held["qids"]},
    )
    await conn.commit()
    await run(conn, held, now=NOW + timedelta(minutes=20), post=post)
    assert post.calls[2][1] != post.calls[0][1]


def test_more_held_than_listed_says_how_many_more():
    rows = [
        {"id": uuid4(), "rule": "BLR-02", "detail": "x", "suspect_row": {}, "candidate_bills": [],
         "first_seen_at": NOW - timedelta(minutes=30), "notify_count": 0, "session_code": "N1",
         "measure": f"HB{i}"}
        for i in range(3)
    ]
    r = nag.render(rows, NOW, settings(), total=250)
    assert r.subject.startswith("[Action needed] 250 BLR actions held")
    assert "(+247 more held, not listed." in r.text and "(+247 more held, not listed." in r.html
    plain = nag.render(rows, NOW, settings(), total=3)
    assert "more held" not in plain.text and "more held" not in plain.html


def test_bucket_is_the_repeat_window():
    every = timedelta(minutes=20)
    assert nag.bucket(NOW, every) == nag.bucket(NOW + timedelta(minutes=19, seconds=59), every)
    assert nag.bucket(NOW, every) + 1 == nag.bucket(NOW + timedelta(minutes=20), every)
    assert nag.bucket_start(NOW + timedelta(minutes=7), every) == NOW


async def test_a_pass_past_the_row_cap_counts_every_held_row(conn, held, monkeypatch):
    monkeypatch.setattr(nag, "MAX_ROWS", 1)
    post = FakePost()
    out = await run(conn, held, post=post)
    assert out["status"] == "sent" and out["held"] == 1
    payload = post.calls[0][0]
    assert payload["subject"].startswith("[Action needed] 2 BLR actions held")
    assert "(+1 more held, not listed." in payload["text"]
    assert "BLR-02" in payload["text"] and "BLR-07" not in payload["text"]
