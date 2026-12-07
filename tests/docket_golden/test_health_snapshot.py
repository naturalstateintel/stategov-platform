"""The ledger on the frozen production snapshot (docs/docket-health.md).

Runs the one stale/dark definition over the real 2026-10-26 production rows,
at the moment the snapshot was taken, so a change to the rule shows up here as
a change in real bodies' states, not only in synthetic cases.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from legtrack_platform.api import docket_health
from legtrack_platform.docket import key_balance

from . import harness

# Bodies in the snapshot at 2026-10-26 23:46 UTC, by ledger state. Every
# collected body was checked about two to three hours earlier, so none is
# dark; the nine not collected have no collector yet (they show "Not collected
# yet" or "posts nothing online" in the app).
EXPECTED = {
    "total": 28,
    "tracked": 19,
    "fresh": 19,
    "stale": 0,
    "dark": 0,
    "checking": 0,
    "not_collected": 9,
}


@pytest.fixture(scope="module")
def snapshot_db():
    dsn = asyncio.run(harness.create_database())
    try:
        harness.migrate(dsn)
        asyncio.run(harness.restore(dsn))
        yield dsn
    finally:
        asyncio.run(harness.drop_database(dsn))


async def _health(dsn: str, later: timedelta = timedelta(0)) -> dict:
    engine, maker = harness.session_maker(dsn)
    try:
        async with maker() as db:
            return await docket_health.build_health(db, harness.frozen_now() + later)
    finally:
        await engine.dispose()


def test_ledger_on_the_frozen_snapshot(snapshot_db, monkeypatch):
    monkeypatch.setattr(key_balance, "KEY_ROLES", {})
    h = asyncio.run(_health(snapshot_db))
    b = h["bodies"]
    assert {k: b[k] for k in EXPECTED} == EXPECTED, b["not_fresh"]
    assert b["not_fresh"] == []
    assert h["checks"]["stale_ok"] and h["checks"]["dark_ok"]
    # The snapshot predates heartbeats: the ingester has none yet.
    assert h["heartbeat"]["ingester"]["present"] is False


def test_a_stopped_ingester_turns_every_collected_body_dark(snapshot_db, monkeypatch):
    """Ten days on with no check, every collected body is dark and the board alarms."""
    monkeypatch.setattr(key_balance, "KEY_ROLES", {})
    h = asyncio.run(_health(snapshot_db, timedelta(days=10)))
    b = h["bodies"]
    assert (b["dark"], b["fresh"], b["not_collected"]) == (19, 0, 9)
    assert h["checks"]["dark_ok"] is False
    reason = "No check of its sources has finished for 10 days."
    assert all(x["reason"] == reason for x in b["not_fresh"])
