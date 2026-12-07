"""The Square's job queue (statewide WS4): cadence, planning, claims, buckets,
leases, retries and the flag. The replay of every collector through the queue
is in test_docket_jobs_replay.py."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.api.docket_health import jobs_queue_view
from legtrack_platform.docket import (
    cadence,
    geo_spine,
    heartbeat,
    ingest,
    jobs,
    key_balance,
    ledger,
    polite,
    store,
)
from legtrack_platform.docket.models import (
    LocalBody,
    LocalBodySource,
    LocalJob,
    LocalMeeting,
    LocalSourceCheck,
)
from legtrack_platform.docket.parsing import CHICAGO

from .conftest import TEST_DB_URL

_TRUNCATE = (
    "local_jobs, local_source_checks, local_roll_call_votes, local_outcomes,"
    " local_agenda_items, local_meetings, local_members, local_zip_coverage,"
    " local_boundaries, local_bodies, local_jurisdictions, local_change_log,"
    " local_source_documents, local_photo_copies, local_heartbeats"
)


def _maker():
    engine = create_async_engine(TEST_DB_URL, future=True, pool_size=24, max_overflow=8)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _truncate() -> None:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.execute(text(f"truncate {_TRUNCATE} cascade"))
    await engine.dispose()


@pytest.fixture
def clean_db(monkeypatch):
    async def no_spine(db):
        return {"skipped": True}

    async def no_balance(*a, **kw):
        return 0

    monkeypatch.setattr(geo_spine, "ensure_loaded", no_spine)
    monkeypatch.setattr(jobs.key_balance, "write", no_balance)
    asyncio.run(_truncate())
    yield
    asyncio.run(_truncate())


def _utc(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


def _ct(*args) -> datetime:
    return datetime(*args, tzinfo=CHICAGO)


# ---------------------------------------------------------------------------
# Cadence
# ---------------------------------------------------------------------------


def test_next_slot_is_the_next_central_slot():
    assert cadence.next_slot(_ct(2026, 10, 27, 7, 0)) == _ct(2026, 10, 27, 8, 0)
    assert cadence.next_slot(_ct(2026, 10, 27, 12, 0)) == _ct(2026, 10, 27, 12, 0)
    assert cadence.next_slot(_ct(2026, 10, 27, 12, 1)) == _ct(2026, 10, 27, 17, 0)
    assert cadence.next_slot(_ct(2026, 10, 27, 17, 30)) == _ct(2026, 10, 28, 8, 0)


def test_never_checked_is_due_now():
    now = _utc(2026, 10, 27, 15)
    # A body with no stored meeting counts as settled, but a first check is due now.
    assert cadence.next_check(None, now, cadence.BodyFacts(), {"agenda"}) == (now, "settled")
    recent = cadence.BodyFacts(last_meeting=date(2026, 10, 20))
    assert cadence.next_check(None, now, recent, {"agenda"}) == (now, "discovery")
    assert cadence.next_check(None, now, cadence.BodyFacts(), {"minutes"})[0] == now


def test_cadence_table():
    now = _ct(2026, 10, 27, 9, 0)
    last = _ct(2026, 10, 27, 8, 5)
    today = now.date()
    soon = cadence.BodyFacts(next_meeting=today + timedelta(days=3))
    # Upcoming meeting: the next slot at least two hours after the last check.
    assert cadence.next_check(last, now, soon, {"agenda"}) == (
        _ct(2026, 10, 27, 12, 0),
        "upcoming_meeting",
    )
    # More than 7 days out: daily discovery.
    later = cadence.BodyFacts(next_meeting=today + timedelta(days=12))
    assert cadence.next_check(last, now, later, {"agenda"}) == (
        last + timedelta(days=1),
        "discovery",
    )
    # Minutes only, a meeting 20 days ago without minutes: every 2 days.
    waiting = cadence.BodyFacts(last_meeting=today - timedelta(days=20), awaiting_minutes=True)
    assert cadence.next_check(last, now, waiting, {"minutes"}) == (
        last + timedelta(days=2),
        "minutes_watch",
    )
    # Settled: no meeting in 180 days and none posted, a day short of dark.
    quiet = cadence.BodyFacts(last_meeting=today - timedelta(days=400))
    assert cadence.next_check(last, now, quiet, {"agenda", "minutes"}) == (
        last + timedelta(days=6),
        "settled",
    )
    assert cadence.SETTLED_EVERY < ledger.DARK_AFTER
    # Platform folders: weekly.
    assert cadence.next_check(last, now, soon, {"agenda"}, platform_folders=True) == (
        last + timedelta(days=7),
        "platform_folders",
    )


def test_failure_classes():
    req = httpx.Request("GET", "https://example.org/")
    assert jobs.failure_class(None) is None
    assert jobs.failure_class(httpx.ConnectError("x", request=req)) == "unreachable"
    assert jobs.failure_class(httpx.ReadTimeout("x", request=req)) == "timeout"
    for code, cls in ((404, "http_4xx"), (503, "http_5xx")):
        resp = httpx.Response(code, request=req)
        exc = httpx.HTTPStatusError("x", request=req, response=resp)
        assert jobs.failure_class(exc) == cls
    assert jobs.failure_class(polite.Paused("paused by the operator")) == "paused"
    assert jobs.failure_class(ValueError("x")) == "error"


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


async def _registry(maker) -> dict[str, LocalBody]:
    async with maker() as db:
        bodies = await ingest.ensure_registry(db)
        await db.commit()
        return bodies


async def _open_jobs(maker) -> dict[str, LocalJob]:
    async with maker() as db:
        rows = (
            (await db.execute(select(LocalJob).where(LocalJob.status.in_(jobs.OPEN))))
            .scalars()
            .all()
        )
        return {j.key: j for j in rows}


def test_a_restart_starts_no_crawl(clean_db):
    """Bodies checked an hour ago and a serial run an hour ago: planning queues
    every key for later, and a second process (a deploy) plans the same."""

    async def go():
        engine, maker = _maker()
        now = jobs.utcnow()
        await _registry(maker)
        async with maker() as db:
            await db.execute(update(LocalBody).values(checked_at=now - timedelta(hours=1)))
            await heartbeat.beat(
                db,
                heartbeat.INGESTER,
                started_at=now - timedelta(hours=2),
                finished_at=now - timedelta(hours=1),
                status="ok",
            )
            await db.commit()
        q = jobs.Queue(maker, use_ocr=False, summaries=True)
        await q.tick(now)
        first = await _open_jobs(maker)
        assert set(first) == {jobs.check_key(s) for s in ingest.STEP_BODY} | {
            jobs.check_key("boundaries"),
            jobs.check_key("photos"),
            jobs.SUMMARIES_KEY,
        }
        assert not await q.busy(now)
        assert min(j.due_at for j in first.values()) > now
        # The summaries come six hours after the serial run, not after a deploy.
        assert first[jobs.SUMMARIES_KEY].due_at == now + timedelta(hours=5)
        assert first[jobs.SUMMARIES_KEY].buckets == [jobs.EXCLUSIVE]

        # A deploy: a new process, a later clock, its own heartbeat.
        later = now + timedelta(minutes=3)
        q2 = jobs.Queue(maker, use_ocr=False, summaries=True, name="deploy-2")
        await q2.beat(later)
        await q2.tick(later)
        second = await _open_jobs(maker)
        assert {k: j.due_at for k, j in second.items()} == {k: j.due_at for k, j in first.items()}
        assert {j.id for j in second.values()} == {j.id for j in first.values()}
        assert not await q2.busy(later)

        # Sources carry the step's due time, class and bucket.
        async with maker() as db:
            sources = (
                (
                    await db.execute(
                        select(LocalBodySource).where(LocalBodySource.collector == "armorel")
                    )
                )
                .scalars()
                .all()
            )
        assert sources
        armorel = second[jobs.check_key("armorel")]
        for s in sources:
            assert s.next_check_due == armorel.due_at
            assert s.cadence_class == armorel.cadence_class
        assert {s.politeness_bucket for s in sources} - {None} <= set(armorel.buckets)
        await engine.dispose()

    asyncio.run(go())


def test_never_checked_bodies_are_due_now_and_planning_only_moves_earlier(clean_db):
    async def go():
        engine, maker = _maker()
        now = jobs.utcnow()
        bodies = await _registry(maker)
        async with maker() as db:
            await db.execute(update(LocalBody).values(checked_at=now - timedelta(hours=1)))
            await db.commit()
        q = jobs.Queue(maker, use_ocr=False, summaries=False)
        await q.tick(now)
        lrsd = (await _open_jobs(maker))[jobs.check_key("lrsd")]
        assert lrsd.due_at > now
        # The body was never checked: due now.
        async with maker() as db:
            await db.execute(
                update(LocalBody)
                .where(LocalBody.slug == ingest.STEP_BODY["lrsd"])
                .values(checked_at=None)
            )
            await db.commit()
        await q.tick(now)
        moved = (await _open_jobs(maker))[jobs.check_key("lrsd")]
        assert moved.id == lrsd.id and moved.due_at == now
        # A later check time never pushes the queued job back.
        async with maker() as db:
            await db.execute(
                update(LocalBody)
                .where(LocalBody.slug == ingest.STEP_BODY["lrsd"])
                .values(checked_at=now)
            )
            await db.commit()
        await q.tick(now)
        assert (await _open_jobs(maker))[jobs.check_key("lrsd")].due_at == now
        assert bodies
        await engine.dispose()

    asyncio.run(go())


# ---------------------------------------------------------------------------
# Claims, buckets, leases
# ---------------------------------------------------------------------------


async def _add_jobs(maker, specs: list[tuple[str, list[str]]], *, kind="check_source", **kw):
    """Queue one job per (key, buckets), due a minute ago."""
    now = jobs.utcnow()
    async with maker() as db:
        for key, buckets in specs:
            db.add(
                LocalJob(
                    kind=kind,
                    key=key,
                    buckets=buckets,
                    payload={"buckets": buckets},
                    status=kw.get("status", "queued"),
                    due_at=now - timedelta(minutes=1),
                    attempts=kw.get("attempts", 0),
                    max_attempts=3,
                    locked_by=kw.get("locked_by"),
                    lease_until=kw.get("lease_until"),
                )
            )
        await db.commit()


class Probe:
    """A fake check: records which jobs ran, and how many held each bucket at once."""

    def __init__(self, seconds: float = 0.01) -> None:
        self.seconds = seconds
        self.ran: list[str] = []
        self.holding: dict[str, int] = {}
        self.max_holding: dict[str, int] = {}
        self.running = 0
        self.max_running = 0

    async def __call__(self, job: jobs.Job) -> jobs.Result:
        started = jobs.utcnow()
        buckets = job.payload.get("buckets", [])
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        for b in buckets:
            self.holding[b] = self.holding.get(b, 0) + 1
            self.max_holding[b] = max(self.max_holding.get(b, 0), self.holding[b])
        try:
            await asyncio.sleep(self.seconds)
        finally:
            for b in buckets:
                self.holding[b] -= 1
            self.running -= 1
        self.ran.append(job.key)
        return jobs.Result("ok", started, jobs.utcnow(), step=job.step)


def test_no_job_runs_twice_and_no_bucket_holds_two_jobs(clean_db):
    """Two processes (separate pools) with eight workers each: every job runs
    once, no bucket ever holds two jobs, and different buckets run at once."""

    async def go():
        engines, queues = [], []
        probe = Probe()
        for n in range(2):
            engine, maker = _maker()
            engines.append(engine)
            q = jobs.Queue(maker, use_ocr=False, summaries=False, name=f"proc-{n}")
            q.handlers["check_source"] = probe
            queues.append(q)
        specs = [(f"t:{i}", [f"b{i % 6}"]) for i in range(30)]
        specs += [(f"multi:{i}", ["b0", f"b{i + 1}"]) for i in range(3)]
        await _add_jobs(queues[0].sessions, specs)
        await asyncio.gather(*(q.drain(8, plan=False) for q in queues))
        assert sorted(probe.ran) == sorted(k for k, _ in specs)
        assert max(probe.max_holding.values()) == 1, probe.max_holding
        assert probe.max_running > 1
        async with queues[0].sessions() as db:
            statuses = (await db.execute(select(LocalJob.status))).scalars().all()
            checks = await db.scalar(select(func.count()).select_from(LocalSourceCheck))
        assert set(statuses) == {"done"}
        assert checks == len(specs)
        for e in engines:
            await e.dispose()

    asyncio.run(go())


def test_one_request_per_host_across_jobs(clean_db):
    """Jobs in different buckets that reach the same host (a video page, the
    geocoder) still send it one request at a time: all workers share one
    crawler client."""

    async def go():
        engine, maker = _maker()
        in_flight: dict[str, int] = {}
        max_in_flight: dict[str, int] = {}

        async def handler(request: httpx.Request) -> httpx.Response:
            host = request.url.host
            in_flight[host] = in_flight.get(host, 0) + 1
            max_in_flight[host] = max(max_in_flight.get(host, 0), in_flight[host])
            try:
                await asyncio.sleep(0.005)
                return httpx.Response(200, text="ok")
            finally:
                in_flight[host] -= 1

        config = polite.PoliteConfig(interval=0.0, rules={})

        async def no_wait(_s: float = 0) -> None:
            await asyncio.sleep(0)

        async with store.crawler_client(
            httpx.MockTransport(handler),
            config=config,
            hosts=polite.MemoryHostStore(),
            cache=None,
            sleep=no_wait,
        ) as client:
            q = jobs.Queue(maker, client, use_ocr=False, summaries=False, config=config)

            async def fetch(job: jobs.Job) -> jobs.Result:
                started = jobs.utcnow()
                own = f"https://{job.key.split(':')[1]}.example.org/page"
                for _ in range(4):
                    await client.get(own)
                    await client.get("https://shared.example.org/video")
                return jobs.Result("ok", started, jobs.utcnow())

            q.handlers["check_source"] = fetch
            await _add_jobs(maker, [(f"t:h{i}", [f"h{i}"]) for i in range(6)])
            await q.drain(6, plan=False)
        assert max_in_flight["shared.example.org"] == 1
        assert all(v == 1 for v in max_in_flight.values()), max_in_flight
        # The per-host lanes did run side by side.
        assert len(max_in_flight) == 7
        await engine.dispose()

    asyncio.run(go())


def test_summaries_run_alone(clean_db):
    async def go():
        engine, maker = _maker()
        probe = Probe(seconds=0.02)
        running_with_summary: list[int] = []

        async def summarize(job: jobs.Job) -> jobs.Result:
            running_with_summary.append(probe.running)
            res = await probe(job)
            res.check = False
            return res

        q = jobs.Queue(maker, use_ocr=False, summaries=False)
        q.handlers["check_source"] = probe
        q.handlers["summarize_batch"] = summarize
        await _add_jobs(maker, [(f"t:{i}", [f"b{i}"]) for i in range(8)])
        await _add_jobs(maker, [(jobs.SUMMARIES_KEY, [jobs.EXCLUSIVE])], kind="summarize_batch")
        # While the summary is due no check starts; it runs once nothing else runs.
        first = await q.claim("w:0")
        assert first is not None and first.key == jobs.SUMMARIES_KEY
        assert await q.claim("w:1") is None
        await q.run_job(first, "w:0")
        await q.drain(8, plan=False)
        assert running_with_summary == [0]
        assert len(probe.ran) == 9
        async with maker() as db:
            checks = await db.scalar(select(func.count()).select_from(LocalSourceCheck))
        assert checks == 8  # the summary is not a source check
        await engine.dispose()

    asyncio.run(go())


def test_expired_leases_are_handed_back_then_failed(clean_db):
    async def go():
        engine, maker = _maker()
        past = jobs.utcnow() - timedelta(minutes=1)
        await _add_jobs(
            maker,
            [("t:dead", ["a"])],
            status="running",
            attempts=1,
            locked_by="gone:1",
            lease_until=past,
        )
        await _add_jobs(
            maker,
            [("t:last", ["b"])],
            status="running",
            attempts=3,
            locked_by="gone:2",
            lease_until=past,
        )
        await _add_jobs(
            maker,
            [("t:alive", ["c"])],
            status="running",
            attempts=1,
            locked_by="other:1",
            lease_until=jobs.utcnow() + timedelta(minutes=10),
        )
        q = jobs.Queue(maker, use_ocr=False, summaries=False)
        await q.tick()
        open_jobs = await _open_jobs(maker)
        assert open_jobs["t:dead"].status == "queued"
        assert open_jobs["t:dead"].locked_by is None
        assert "t:last" not in open_jobs
        assert open_jobs["t:alive"].status == "running"
        async with maker() as db:
            last = await db.scalar(select(LocalJob).where(LocalJob.key == "t:last"))
        assert last.status == "failed" and "lease expired" in last.last_error
        await engine.dispose()

    asyncio.run(go())


def test_a_clean_stop_hands_back_only_this_process_jobs(clean_db):
    async def go():
        engine, maker = _maker()
        lease = jobs.utcnow() + timedelta(minutes=10)
        q = jobs.Queue(maker, use_ocr=False, summaries=False, name="me")
        await _add_jobs(
            maker,
            [("t:mine", ["a"])],
            status="running",
            attempts=1,
            locked_by="me:3",
            lease_until=lease,
        )
        await _add_jobs(
            maker,
            [("t:theirs", ["b"])],
            status="running",
            attempts=1,
            locked_by="meow:1",
            lease_until=lease,
        )
        assert await q.release() == 1
        open_jobs = await _open_jobs(maker)
        assert open_jobs["t:mine"].status == "queued"
        assert open_jobs["t:mine"].attempts == 0
        assert open_jobs["t:theirs"].status == "running"
        await engine.dispose()

    asyncio.run(go())


def test_a_passing_failure_is_retried_with_backoff(clean_db):
    async def go():
        engine, maker = _maker()
        q = jobs.Queue(maker, use_ocr=False, summaries=False)
        req = httpx.Request("GET", "https://example.org/")
        failures = {
            "t:down": httpx.ConnectError("refused", request=req),
            "t:gone": httpx.HTTPStatusError(
                "404", request=req, response=httpx.Response(404, request=req)
            ),
        }

        async def fail(job: jobs.Job) -> jobs.Result:
            now = jobs.utcnow()
            tally = polite.Tally()
            return jobs.Result(
                "failed", now, now, failure=failures[job.key], note="down", tally=tally
            )

        q.handlers["check_source"] = fail
        await _add_jobs(maker, [("t:down", ["a"]), ("t:gone", ["b"])])
        before = jobs.utcnow()
        await q.drain(2, plan=False)
        open_jobs = await _open_jobs(maker)
        down = open_jobs["t:down"]
        assert down.status == "queued" and down.attempts == 1
        assert down.due_at >= before + jobs.BACKOFF[0]
        assert "t:gone" not in open_jobs  # a 4xx waits for the next scheduled check
        async with maker() as db:
            rows = {
                r.failure_class: r for r in (await db.execute(select(LocalSourceCheck))).scalars()
            }
        assert set(rows) == {"unreachable", "http_4xx"}
        assert rows["http_4xx"].http_status == 404
        assert all(r.outcome == "failed" for r in rows.values())
        await engine.dispose()

    asyncio.run(go())


def test_a_crashing_handler_is_retried_then_failed(clean_db):
    async def go():
        engine, maker = _maker()
        q = jobs.Queue(maker, use_ocr=False, summaries=False)

        async def boom(job: jobs.Job) -> jobs.Result:
            raise RuntimeError("bug")

        q.handlers["check_source"] = boom
        await _add_jobs(maker, [("t:bug", ["a"])])
        job = await q.claim("me:0")
        assert await q.run_job(job, "me:0") == "queued"
        async with maker() as db:
            await db.execute(
                update(LocalJob)
                .where(LocalJob.key == "t:bug")
                .values(due_at=jobs.utcnow() - timedelta(seconds=1), attempts=2)
            )
            await db.commit()
        job = await q.claim("me:0")
        assert job.attempts == 3
        assert await q.run_job(job, "me:0") == "failed"
        async with maker() as db:
            row = await db.scalar(select(LocalJob).where(LocalJob.key == "t:bug"))
        assert row.status == "failed" and "RuntimeError: bug" in row.last_error
        await engine.dispose()

    asyncio.run(go())


# ---------------------------------------------------------------------------
# The flag, the health view, the status command
# ---------------------------------------------------------------------------


def test_flag_on_runs_the_queue(monkeypatch):
    calls = []

    async def serve(**kw):
        calls.append(kw)

    async def run_once(*a, **kw):
        raise AssertionError("the serial loop ran")

    monkeypatch.setenv(jobs.FLAG, "1")
    monkeypatch.setattr("sys.argv", ["ingest", "--loop", "--no-ocr"])
    monkeypatch.setattr(jobs, "serve", serve)
    monkeypatch.setattr(ingest, "run_once", run_once)
    asyncio.run(ingest.main())
    assert calls == [{"use_ocr": False, "summaries": True}]


def test_flag_off_runs_the_serial_loop(monkeypatch):
    ran = []

    async def serve(**kw):
        raise AssertionError("the queue ran")

    async def run_once(*a, **kw):
        ran.append(kw)
        raise RuntimeError("stop the loop")

    async def beat(*a, **kw):
        return True

    async def record(now, stale_after_seconds):
        return 1

    monkeypatch.delenv(jobs.FLAG, raising=False)
    monkeypatch.setattr("sys.argv", ["ingest", "--loop"])
    monkeypatch.setattr(jobs, "serve", serve)
    monkeypatch.setattr(ingest, "run_once", run_once)
    monkeypatch.setattr(ingest.heartbeat, "record", beat)
    monkeypatch.setattr(key_balance, "record", record)
    with pytest.raises(RuntimeError):
        asyncio.run(ingest.main())
    assert len(ran) == 1


def test_queue_view_and_status(clean_db):
    async def go():
        engine, maker = _maker()
        now = jobs.utcnow()
        async with maker() as db:
            assert await jobs_queue_view(db, now) is None
        await _add_jobs(maker, [("t:a", ["a"]), ("t:b", ["b"])])
        await _add_jobs(
            maker,
            [("t:c", ["c"])],
            status="running",
            attempts=1,
            locked_by="x:1",
            lease_until=now + timedelta(minutes=5),
        )
        async with maker() as db:
            view = await jobs_queue_view(db, now)
        assert view["jobs_scheduled"] == 2 and view["jobs_due"] == 2
        assert view["jobs_running"] == 1
        assert 50 <= view["oldest_due_age_seconds"] <= 120
        lines = await jobs.status(maker)
        assert len(lines) == 4
        assert lines[-1] == "queued=2 running=1"
        assert any("t:a" in line and "due now" in line for line in lines)
        await engine.dispose()

    asyncio.run(go())


def test_body_facts(clean_db):
    async def go():
        engine, maker = _maker()
        bodies = await _registry(maker)
        body = bodies[ingest.STEP_BODY["lrsd"]]
        today = date(2026, 10, 27)
        async with maker() as db:
            for key, day in (("m1", today + timedelta(days=2)), ("m0", today - timedelta(days=20))):
                db.add(
                    LocalMeeting(
                        body_id=body.id,
                        external_key=key,
                        title_as_posted="Meeting",
                        meeting_date=day,
                    )
                )
            await db.commit()
            facts = await jobs.body_facts(db, today)
        assert facts[body.id] == cadence.BodyFacts(
            next_meeting=today + timedelta(days=2),
            last_meeting=today - timedelta(days=20),
            awaiting_minutes=True,
        )
        await engine.dispose()

    asyncio.run(go())
