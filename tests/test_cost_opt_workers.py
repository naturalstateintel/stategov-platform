"""Tests for cost-optimization worker --once/--cron modes and zombie vote throttling."""
from __future__ import annotations

from unittest.mock import AsyncMock

from legtrack_platform.docket import alerts as docket_alerts
from legtrack_platform.docket import ingest as docket_ingest
from legtrack_platform.workers import (
    arkleg_ingester,
    arkleg_vote_ingester,
    legiscan_versions_ingester,
    ms_legiscan_ingester,
)


def test_should_repair_stale_incomplete_throttling(monkeypatch):
    monkeypatch.setattr(arkleg_vote_ingester, "_last_roster_fingerprint", None)
    monkeypatch.setattr(arkleg_vote_ingester, "_last_repair_monotonic", -float("inf"))
    assert arkleg_vote_ingester._should_repair_stale_incomplete("fp1", now_monotonic=100.0) is False

    monkeypatch.setattr(arkleg_vote_ingester, "_last_roster_fingerprint", "fp1")
    monkeypatch.setattr(arkleg_vote_ingester, "_last_repair_monotonic", 100.0)
    assert arkleg_vote_ingester._should_repair_stale_incomplete("fp1", now_monotonic=400.0, repair_interval=86400) is False
    assert arkleg_vote_ingester._should_repair_stale_incomplete("fp2", now_monotonic=400.0, repair_interval=86400) is True
    assert arkleg_vote_ingester._should_repair_stale_incomplete("fp1", now_monotonic=100.0 + 86400, repair_interval=86400) is True


async def test_vote_ingester_once_flag(monkeypatch):
    calls = []

    async def fake_poll(*, include_stale_incomplete=None):
        calls.append(include_stale_incomplete)

    monkeypatch.setattr(arkleg_vote_ingester, "poll_once", fake_poll)
    await arkleg_vote_ingester.main(["--once"])
    await arkleg_vote_ingester.main(["--once", "--repair-incomplete"])
    assert calls == [False, True]


async def test_discover_pending_binds_stale_incomplete_param():
    captured = {}

    class FakeResult:
        def mappings(self):
            return self

        def all(self):
            return []

    class FakeDB:
        async def execute(self, stmt, params=None):
            captured["sql"] = str(stmt)
            captured["params"] = params
            return FakeResult()

    out = await arkleg_vote_ingester._discover_pending(FakeDB(), include_stale_incomplete=False, recent_days=14)
    assert out == []
    assert captured["params"] == {"include_stale_incomplete": False, "recent_days": 14}
    assert "NOT :include_stale_incomplete" in captured["sql"]
    assert "make_interval(days => :recent_days)" in captured["sql"]


async def test_arkleg_ingester_once_flag(monkeypatch):
    calls = []

    async def fake_poll(*, full=True):
        calls.append(full)

    monkeypatch.setattr(arkleg_ingester, "poll_once", fake_poll)
    await arkleg_ingester.main(["--once"])
    await arkleg_ingester.main(["--once", "--fast"])
    assert calls == [True, False]


async def test_legiscan_ingester_once_flag(monkeypatch):
    poll = AsyncMock()
    monkeypatch.setattr(legiscan_versions_ingester, "poll_once", poll)
    monkeypatch.setattr(legiscan_versions_ingester, "configure_secure_logging", lambda **kw: None)
    await legiscan_versions_ingester.main(["--once"])
    assert poll.await_count == 1


async def test_ms_legiscan_ingester_once_flag(monkeypatch):
    poll = AsyncMock()
    monkeypatch.setattr(ms_legiscan_ingester, "poll_once", poll)
    monkeypatch.setattr(ms_legiscan_ingester, "configure_secure_logging", lambda **kw: None)
    await ms_legiscan_ingester.main(["--once"])
    assert poll.await_count == 1


async def test_docket_alerts_cron_records_next_due_at(monkeypatch):
    recorded = []

    async def fake_run_once(dry_run=False):
        return {"sent": 0}

    async def fake_record(job, **kw):
        recorded.append((job, kw))

    monkeypatch.setattr(docket_alerts, "run_once", fake_run_once)
    monkeypatch.setattr(docket_alerts.heartbeat, "record", fake_record)
    monkeypatch.setattr("sys.argv", ["alerts", "--cron"])
    await docket_alerts.main()
    assert len(recorded) == 1
    job, kw = recorded[0]
    assert job == docket_alerts.heartbeat.ALERTS
    assert kw["status"] == "ok"
    assert kw["next_due_at"] is not None
    assert kw["next_due_at"] > kw["finished_at"]


async def test_docket_ingest_cron_records_next_due_at(monkeypatch):
    recorded = []

    async def fake_run_once(*a, **kw):
        return {"steps_failed": 0}

    async def fake_record(job, **kw):
        recorded.append((job, kw))

    monkeypatch.setattr(docket_ingest, "run_once", fake_run_once)
    monkeypatch.setattr(docket_ingest.heartbeat, "record", fake_record)
    monkeypatch.setattr(docket_ingest.key_balance, "record", AsyncMock())
    monkeypatch.setattr("sys.argv", ["ingest", "--cron"])
    await docket_ingest.main()
    assert len(recorded) == 1
    job, kw = recorded[0]
    assert job == docket_ingest.heartbeat.INGESTER
    assert kw["status"] == "ok"
    assert kw["next_due_at"] is not None
    assert kw["next_due_at"] > kw["finished_at"]
