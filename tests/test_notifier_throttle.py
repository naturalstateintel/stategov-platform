"""Rate limiting applies per delivered digest, not per outbox event."""

import datetime as dt
import uuid

import asyncpg
import pytest

from legtrack_platform.workers import notifier
from tests.conftest import TEST_DB_DSN
from tests.test_notifier_policy import _add_event, _create_user, _patch, _seed_bill


@pytest.mark.asyncio
@pytest.mark.parametrize("addresses", [4, 2, 1])
async def test_throttle_between_recipient_digests(db, monkeypatch, addresses):
    sends = _patch(monkeypatch)
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(notifier.asyncio, "sleep", sleep)
    run = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill = await _seed_bill(conn, f"HB{800000 + int(run, 16) % 100000}")
        for i in range(addresses):
            user = await _create_user(conn, f"throttle_{run}_{i}", email_enabled=True)
            # Multiple changes for each person must still be one request.
            for n in (1, 2):
                await _add_event(
                    conn,
                    user,
                    bill,
                    "amendment_filed",
                    dt.datetime.now(dt.UTC),
                    {"amendment_number": str(n)},
                )
        missing = await _create_user(
            conn, f"throttle_missing_{run}", email_enabled=True, email=None
        )
        await _add_event(conn, missing, bill, "status_changed", dt.datetime.now(dt.UTC))
    finally:
        await conn.close()
    await notifier.dispatch_pending_alerts(db)
    assert len([to for to in sends["to"] if to.startswith(f"throttle_{run}_")]) == addresses
    assert len(sleeps) == addresses - 1
    assert all(seconds == notifier._RESEND_MIN_INTERVAL_S for seconds in sleeps)
    assert notifier._RESEND_MIN_INTERVAL_S >= 0.2
