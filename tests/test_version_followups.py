"""Version text and summaries run apart from the LegiScan ingester
(workers/version_followups), without LEGISCAN_API_KEY, and never twice at
once (workers/followup_lock, a lease)."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from legtrack_platform.ai import bill_summary
from legtrack_platform.config import get_settings
from legtrack_platform.workers import bill_summaries, followup_lock
from legtrack_platform.workers import legiscan_versions_ingester as lvi
from legtrack_platform.workers import version_followups as vf
from legtrack_platform.workers import version_text_ingester as vti
from tests.conftest import TEST_DB_URL


@pytest.fixture
def settings_env(monkeypatch):
    def apply(**env: str) -> None:
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        get_settings.cache_clear()

    monkeypatch.setenv("LEGISCAN_API_KEY", "")
    monkeypatch.setenv("OPENROUTER_BILL_SUMMARIES_API_KEY", "")
    yield apply
    get_settings.cache_clear()


@pytest.fixture
def calls(monkeypatch) -> dict[str, int]:
    seen = {"text": 0, "summaries": 0, "legiscan": 0, "post_pass": 0}

    async def text_pass() -> None:
        seen["text"] += 1

    async def summaries() -> None:
        seen["summaries"] += 1
        await asyncio.Event().wait()

    async def post_pass(client) -> dict[str, int]:
        seen["post_pass"] += 1
        return {"processed": 0}

    monkeypatch.setattr(vf.version_text_ingester, "poll_once", text_pass)
    monkeypatch.setattr(vf.bill_summaries, "loop", summaries)
    monkeypatch.setattr(lvi, "drain_exclusive", post_pass)
    monkeypatch.setattr(lvi, "configure_secure_logging", lambda **kw: None)
    monkeypatch.setattr(vf, "configure_secure_logging", lambda **kw: None)
    return seen


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_followups_process_runs_text_and_summaries_without_legiscan_key(
    settings_env, calls
) -> None:
    settings_env(VERSION_FOLLOWUPS_ENABLED="1", OPENROUTER_BILL_SUMMARIES_API_KEY="k")
    assert not get_settings().legiscan_api_key
    task = asyncio.create_task(vf.run())
    await _settle()
    assert calls["text"] == 1
    assert calls["summaries"] == 1
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_text_loop_survives_a_failed_pass(monkeypatch) -> None:
    runs = 0

    async def flaky() -> None:
        nonlocal runs
        runs += 1
        if runs == 1:
            raise RuntimeError("boom")

    monkeypatch.setattr(vf.version_text_ingester, "poll_once", flaky)
    task = asyncio.create_task(vf.text_loop(interval_s=0))
    await _settle()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert runs >= 2


async def test_summaries_need_their_key(settings_env, calls) -> None:
    settings_env(VERSION_FOLLOWUPS_ENABLED="1")
    tasks = vf.start()
    assert [t.get_name() for t in tasks] == ["version-text"]
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_disabled_followups_process_exits_at_once(settings_env, calls) -> None:
    settings_env(VERSION_FOLLOWUPS_ENABLED="0", OPENROUTER_BILL_SUMMARIES_API_KEY="k")
    await asyncio.wait_for(vf.run(), timeout=1)
    assert calls == {"text": 0, "summaries": 0, "legiscan": 0, "post_pass": 0}


async def _run_legiscan_main(monkeypatch, calls) -> None:
    """lvi.main() with poll_once stubbed to stop the loop after one pass."""

    async def one_poll() -> None:
        calls["legiscan"] += 1
        await _settle()
        raise asyncio.CancelledError

    monkeypatch.setattr(lvi, "poll_once", one_poll)
    await asyncio.wait_for(lvi.main(), timeout=1)


async def test_legiscan_ingester_without_key_still_runs_text(
    settings_env, calls, monkeypatch
) -> None:
    settings_env(VERSION_FOLLOWUPS_ENABLED="1", OPENROUTER_BILL_SUMMARIES_API_KEY="k")
    await _run_legiscan_main(monkeypatch, calls)
    assert calls["legiscan"] == 1
    assert calls["text"] == 1
    assert calls["summaries"] == 1


async def test_legiscan_ingester_skips_followups_when_disabled(
    settings_env, calls, monkeypatch
) -> None:
    settings_env(VERSION_FOLLOWUPS_ENABLED="0", OPENROUTER_BILL_SUMMARIES_API_KEY="k")
    await _run_legiscan_main(monkeypatch, calls)
    assert calls["legiscan"] == 1
    assert calls["text"] == 0
    assert calls["summaries"] == 0


@pytest.mark.parametrize(("enabled", "post_passes"), [("1", 1), ("0", 0)])
async def test_legiscan_post_pass_follows_the_enable_flag(
    settings_env, calls, monkeypatch, enabled, post_passes
) -> None:
    settings_env(VERSION_FOLLOWUPS_ENABLED=enabled, LEGISCAN_API_KEY="test-not-a-key")

    async def sessions(client, key, state):
        return []

    monkeypatch.setattr(lvi, "_get_session_list", sessions)

    # One matched session with nothing to process, so the body reaches the
    # text post-pass without any LegiScan or database work.
    monkeypatch.setattr(lvi, "match_legiscan_session", lambda *a: 1)

    async def process(*a, **kw) -> int:
        return 0

    monkeypatch.setattr(lvi, "_process_session", process)
    monkeypatch.setattr(lvi, "drain_usage", _noop)

    class _Scope:
        async def __aenter__(self):
            return _OneSession()

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(lvi, "session_scope", lambda: _Scope())
    await lvi._poll_body("test-not-a-key", "AR")
    assert calls["post_pass"] == post_passes


async def _noop() -> None:
    return None


class _Rows:
    def all(self):
        return [("00000000-0000-0000-0000-000000000001", "2027R", 2027, "regular")]


class _OneSession:
    async def execute(self, *a, **kw):
        return _Rows()


# ---------------------------------------------------------------------------
# The shared lease (real worker_leases rows on the test database)
# ---------------------------------------------------------------------------

_NAMES = (followup_lock.TEXT_LEASE, followup_lock.SUMMARY_LEASE)


@pytest.fixture
async def lease_db(monkeypatch):
    """Lease statements commit on their own connections, like separate
    processes would; rows are removed afterwards."""
    eng = create_async_engine(TEST_DB_URL)

    @asynccontextmanager
    async def scope():
        async with AsyncSession(eng) as s, s.begin():
            yield s

    async def holder(name):
        async with scope() as s:
            return (
                await s.execute(
                    text("SELECT owner FROM worker_leases WHERE name = :n"), {"n": name}
                )
            ).scalar()

    async def clear():
        async with scope() as s:
            await s.execute(
                text("DELETE FROM worker_leases WHERE name = ANY(:n)"), {"n": list(_NAMES)}
            )

    await clear()
    monkeypatch.setattr(followup_lock, "session_scope", scope)
    yield holder
    await clear()
    await eng.dispose()


async def test_lease_admits_one_holder_at_a_time(lease_db) -> None:
    a = followup_lock.Lease(followup_lock.TEXT_LEASE)
    b = followup_lock.Lease(followup_lock.TEXT_LEASE)
    assert await a.acquire() is True
    assert await b.acquire() is False
    # A different job's lease is independent.
    summ = followup_lock.Lease(followup_lock.SUMMARY_LEASE)
    assert await summ.acquire() is True
    await summ.release()
    await a.release()
    assert await lease_db(followup_lock.TEXT_LEASE) is None
    assert await b.acquire() is True
    await b.release()


async def test_expired_lease_is_taken_over_and_the_old_holder_stops(lease_db) -> None:
    dead = followup_lock.Lease(followup_lock.TEXT_LEASE, ttl_s=1)
    assert await dead.acquire()
    live = followup_lock.Lease(followup_lock.TEXT_LEASE)
    assert await live.acquire() is False
    await asyncio.sleep(1.2)
    assert await live.acquire() is True
    assert await dead.renew() is False  # it hung past its TTL; it must stop
    with pytest.raises(followup_lock.LeaseLostError):
        await dead.check()
    await dead.release()  # not its lease any more: leaves the holder alone
    assert await lease_db(followup_lock.TEXT_LEASE) == live.owner
    await live.release()


async def test_renewal_that_cannot_reach_the_database_means_lost() -> None:
    class _Down:
        async def __aenter__(self):
            raise OSError("connection closed in the middle of operation")

        async def __aexit__(self, *a):
            return False

    lease = followup_lock.Lease(followup_lock.TEXT_LEASE, scope=_Down)
    lease.held = True
    assert await lease.renew() is False
    await lease.release()  # nothing to do, no error


async def test_lease_is_released_when_the_pass_is_cancelled(lease_db) -> None:
    entered = asyncio.Event()

    async def holder():
        async with followup_lock.exclusive(followup_lock.TEXT_LEASE) as lease:
            assert lease is not None
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(holder())
    await entered.wait()
    assert await lease_db(followup_lock.TEXT_LEASE) is not None
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert await lease_db(followup_lock.TEXT_LEASE) is None


async def test_lost_lease_stops_the_text_pass_but_keeps_finished_work(monkeypatch) -> None:
    stored: list[str] = []
    fetched: list[str] = []
    answers = iter([True, True, False, False])

    class _Lease:
        async def renew(self):
            return next(answers)

        async def owns(self, db):
            return True

    class _Scope:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *a):
            return False

    async def pending(db, limit):
        return [(f"v{i}", None, "", "", "", "") for i in range(4)]

    async def fetch(client, vid, *rest):
        fetched.append(vid)
        return {"id": vid, "extract_status": "ok", "object_key": None}

    async def upsert(db, rows):
        stored.extend(r["id"] for r in rows)

    monkeypatch.setattr(vti, "session_scope", lambda: _Scope())
    monkeypatch.setattr(vti, "_select_pending", pending)
    monkeypatch.setattr(vti, "_fetch_and_extract", fetch)
    monkeypatch.setattr(vti, "_upsert_texts", upsert)
    monkeypatch.setattr(vti, "FETCH_CONCURRENCY", 1)
    with pytest.raises(followup_lock.LeaseLostError):
        await vti.extract_pending_versions(None, lease=_Lease())
    assert fetched == ["v0", "v1"]
    assert stored == ["v0", "v1"]


async def test_two_text_runners_never_extract_at_once(lease_db, monkeypatch) -> None:
    """The LegiScan post-pass and the followups loop race: one drains, the
    other skips, and the skipper drains next time once the lease is free."""
    running = 0
    peak = 0
    batches = iter([{"processed": 1}, {"processed": 0}] * 4)

    async def extract(client, **kw):
        nonlocal running, peak
        assert kw["lease"].held
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.05)
        running -= 1
        return next(batches)

    monkeypatch.setattr(vti, "extract_pending_versions", extract)
    results = await asyncio.gather(vti.drain_exclusive(None), vti.drain_exclusive(None))
    assert sorted(results) == [False, True]
    assert peak == 1
    assert await vti.drain_exclusive(None) is True
    assert await lease_db(followup_lock.TEXT_LEASE) is None


async def test_summary_loop_skips_while_another_process_summarises(lease_db, monkeypatch) -> None:
    runs = 0

    async def run_pass(**kw):
        nonlocal runs
        runs += 1
        return {"ok": 0, "none": 0, "error": 0, "stopped": None}

    monkeypatch.setattr(bill_summaries, "run_pass", run_pass)
    other = followup_lock.Lease(followup_lock.SUMMARY_LEASE)
    assert await other.acquire()
    task = asyncio.create_task(bill_summaries.loop())
    await asyncio.sleep(0.2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await other.release()
    assert runs == 0


async def test_owns_holds_the_lease_and_is_false_after_takeover(lease_db) -> None:
    eng = create_async_engine(TEST_DB_URL)
    try:
        dead = followup_lock.Lease(followup_lock.TEXT_LEASE, ttl_s=1)
        assert await dead.acquire()
        async with AsyncSession(eng) as s, s.begin():
            assert await dead.owns(s) is True
        await asyncio.sleep(1.2)
        live = followup_lock.Lease(followup_lock.TEXT_LEASE)
        assert await live.acquire()
        async with AsyncSession(eng) as s, s.begin():
            assert await dead.owns(s) is False
        assert dead.held is False
        await live.release()
    finally:
        await eng.dispose()


async def test_lost_lease_before_writing_writes_nothing(monkeypatch) -> None:
    stored: list[str] = []

    class _Lease:
        async def renew(self):
            return True

        async def owns(self, db):
            return False  # a successor took over during the downloads

    class _Scope:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *a):
            return False

    async def pending(db, limit):
        return [("v0", None, "", "", "", "")]

    async def fetch(client, vid, *rest):
        return {"id": vid, "extract_status": "ok", "object_key": None}

    async def upsert(db, rows):
        stored.extend(r["id"] for r in rows)

    monkeypatch.setattr(vti, "session_scope", lambda: _Scope())
    monkeypatch.setattr(vti, "_select_pending", pending)
    monkeypatch.setattr(vti, "_fetch_and_extract", fetch)
    monkeypatch.setattr(vti, "_upsert_texts", upsert)
    with pytest.raises(followup_lock.LeaseLostError):
        await vti.extract_pending_versions(None, lease=_Lease())
    assert stored == []


async def test_lost_lease_before_saving_a_summary_writes_nothing() -> None:
    db = AsyncMock()

    async def not_ours(session):
        assert session is db
        return False

    out = bill_summary.Outcome("ok", [], [], 0.0)
    with pytest.raises(bill_summary.WriteRefusedError):
        await bill_summary._save(
            db,
            bill_id=uuid.uuid4(),
            version_id=uuid.uuid4(),
            sha="x",
            out=out,
            model="m",
            may_write=not_ours,
        )
    db.execute.assert_not_called()
    db.commit.assert_not_called()
    db.rollback.assert_awaited_once()


async def test_release_after_a_failed_renewal_still_frees_the_lease(lease_db) -> None:
    class _Down:
        async def __aenter__(self):
            raise OSError("connection reset")

        async def __aexit__(self, *a):
            return False

    lease = followup_lock.Lease(followup_lock.TEXT_LEASE, ttl_s=10)
    assert await lease.acquire()
    lease._renewed = None
    lease._scope = _Down  # a transient outage at renewal time
    assert await lease.renew() is False
    lease._scope = None  # the database is back by the time the pass exits
    await lease.release()
    assert await lease_db(followup_lock.TEXT_LEASE) is None


def test_owner_id_carries_a_full_uuid() -> None:
    owner = followup_lock.Lease(followup_lock.TEXT_LEASE).owner
    assert len(owner.rsplit(":", 1)[1]) == 32
