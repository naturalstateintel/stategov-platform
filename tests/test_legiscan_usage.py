"""LegiScan shared-budget usage counter + 80% alarm (workers/legiscan_usage).

DB tests use the `db` fixture (no commit — rows roll back on close), so the
month row never bleeds between tests. Email paths are stubbed; nothing here
can send real mail or hit LegiScan.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import legtrack_platform.workers.legiscan_usage as lu

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://postgres:postgres@localhost:5433/legtrack_test",
)


@pytest.fixture(autouse=True)
def _reset_pending():
    lu._pending_calls = 0
    yield
    lu._pending_calls = 0


async def test_drain_noop_when_nothing_pending(db: AsyncSession) -> None:
    assert await lu.drain_usage(db) is None


async def test_count_and_drain_upserts_month_total(db: AsyncSession) -> None:
    lu.count_call()
    lu.count_call(2)
    assert await lu.drain_usage(db) == 3
    assert lu._pending_calls == 0
    # Second drain accumulates onto the same month row (ON CONFLICT path).
    lu.count_call(4)
    assert await lu.drain_usage(db) == 7


async def test_drain_requeues_count_on_db_failure() -> None:
    class _BoomDB:
        async def execute(self, *a, **k):
            raise RuntimeError("boom")

    lu.count_call(5)
    assert await lu.drain_usage(_BoomDB()) is None  # swallowed, never raises
    assert lu._pending_calls == 5  # re-queued for the next drain


async def test_alarm_emails_exactly_once_on_threshold_crossing(
    db: AsyncSession, monkeypatch
) -> None:
    sent: list[int] = []

    async def _fake_email(total: int) -> None:
        sent.append(total)

    monkeypatch.setattr(lu, "_send_alarm_email", _fake_email)

    # Just below the threshold → no email.
    lu.count_call(lu.ALARM_THRESHOLD - 1)
    await lu.drain_usage(db)
    assert sent == []

    # The crossing drain → exactly one email.
    lu.count_call(2)
    assert await lu.drain_usage(db) == lu.ALARM_THRESHOLD + 1
    assert sent == [lu.ALARM_THRESHOLD + 1]

    # Already over → keeps logging at ERROR but never re-emails.
    lu.count_call(1)
    await lu.drain_usage(db)
    assert len(sent) == 1


async def test_send_alarm_email_logs_only_when_resend_unconfigured(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        lu, "get_settings", lambda: SimpleNamespace(resend_api_key="")
    )
    await lu._send_alarm_email(lu.ALARM_THRESHOLD)  # must not raise


async def test_send_alarm_email_targets_ops_address(monkeypatch) -> None:
    sent: dict = {}

    async def _fake_send(api_key, from_addr, from_name, to, subject, html, text_body):
        sent.update(to=to, subject=subject)
        return True

    monkeypatch.setattr(lu, "_send_via_resend", _fake_send)
    monkeypatch.setattr(
        lu,
        "get_settings",
        lambda: SimpleNamespace(
            resend_api_key="key",
            resend_from_email="alerts@example.com",
            resend_from_name="StateLeg",
            ops_alert_email="ops@example.com",
            legiscan_monthly_quota=30_000,
            legiscan_budget_alarm_percent=80,
        ),
    )
    await lu._send_alarm_email(24_001)
    assert sent["to"] == "ops@example.com"
    assert "24,001" in sent["subject"]


async def test_legiscan_get_counts_every_http_attempt(monkeypatch) -> None:
    """The single chokepoint all LegiScan calls flow through must spend the
    counter — a dropped count means the shared-budget alarm flies blind."""
    import legtrack_platform.workers.legiscan_versions_ingester as ing

    counted: list[int] = []
    monkeypatch.setattr(ing, "count_call", lambda: counted.append(1))

    class _Resp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"status": "OK", "sessions": []}

    class _Client:
        async def get(self, url, params=None, timeout=None):
            return _Resp()

    data = await ing._legiscan_get(_Client(), "k", "getSessionList", state="MS")
    assert data["status"] == "OK"
    assert counted == [1]


async def test_legiscan_get_counts_timed_out_attempts_too(monkeypatch) -> None:
    """Counting is per HTTP ATTEMPT, deliberately conservative: a timed-out
    request may still have been served + billed by LegiScan. Moving count_call
    after the response (or out of the retry loop) must fail this test."""
    import legtrack_platform.workers.legiscan_versions_ingester as ing

    counted: list[int] = []
    monkeypatch.setattr(ing, "count_call", lambda: counted.append(1))

    async def _no_sleep(_secs):
        return None

    monkeypatch.setattr(ing.asyncio, "sleep", _no_sleep)  # skip retry backoff

    class _Resp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"status": "OK"}

    class _Client:
        calls = 0

        async def get(self, url, params=None, timeout=None):
            type(self).calls += 1
            if type(self).calls == 1:
                raise httpx.TimeoutException("slow")
            return _Resp()

    data = await ing._legiscan_get(_Client(), "k", "getBill", id=1)
    assert data["status"] == "OK"
    assert counted == [1, 1]  # the timed-out attempt was still counted


async def test_drain_usage_opens_own_session_when_none_passed(monkeypatch) -> None:
    """The db=None branch (session_scope + commit) is the ONLY one production
    uses — and drain_usage swallows exceptions by design, so a regression here
    would be invisible beyond a log line. Pin it against the test DB."""
    import legtrack_platform.db as dbmod

    engine = create_async_engine(TEST_DB_URL, future=True)
    try:
        monkeypatch.setattr(
            dbmod, "_sessionmaker", async_sessionmaker(engine, expire_on_commit=False)
        )
        lu.count_call(2)
        try:
            assert await lu.drain_usage() == 2  # real session_scope, real commit
            assert lu._pending_calls == 0
        finally:
            # The commit was real — remove the month row so the exact-total
            # assertions elsewhere in this file stay deterministic.
            async with engine.begin() as conn:
                await conn.execute(sa_text("DELETE FROM legiscan_api_usage"))
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "module,body_attr,mode",
    [
        ("legtrack_platform.workers.legiscan_versions_ingester", "_poll_body", None),
        (
            "legtrack_platform.workers.ms_legiscan_ingester",
            "_poll_body",
            "masterlist",
        ),
        (
            "legtrack_platform.workers.ms_legiscan_ingester",
            "_dataset_poll_body",
            "dataset",
        ),
    ],
)
async def test_poll_once_drains_even_when_poll_body_raises(
    module: str, body_attr: str, mode: str | None, monkeypatch
) -> None:
    """Every LegiScan poll path must flush the shared-budget counter in a
    finally — a mid-poll crash that loses counts means the 80% alarm flies
    blind. Deleting any try/finally must fail this test."""
    import importlib

    ing = importlib.import_module(module)

    monkeypatch.setattr(
        ing,
        "get_settings",
        lambda: SimpleNamespace(
            legiscan_api_key="k",
            ms_ingest_enabled=True,
            ms_ingest_mode=mode,
            ms_dataset_year_floor=2025,
        ),
    )

    async def _boom(*a, **k):
        raise RuntimeError("mid-poll crash")

    monkeypatch.setattr(ing, body_attr, _boom)

    drained: list[bool] = []

    async def _fake_drain(db=None):
        drained.append(True)
        return None

    monkeypatch.setattr(ing, "drain_usage", _fake_drain)

    with pytest.raises(RuntimeError, match="mid-poll crash"):
        await ing.poll_once()
    assert drained == [True]
