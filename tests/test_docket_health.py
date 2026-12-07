"""The Square health endpoint and the one stale/dark definition (docs/docket-health.md)."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import delete, select

from legtrack_platform.api import docket_health
from legtrack_platform.docket import heartbeat, key_balance, ledger
from legtrack_platform.docket.heartbeat import LocalHeartbeat
from legtrack_platform.docket.ledger import BodyInputs, RecordsFeed, body_state
from legtrack_platform.docket.models import (
    LocalBody,
    LocalJurisdiction,
    LocalMeeting,
    LocalSourceDocument,
)

from .docket_golden import harness

NOW = datetime(2026, 10, 26, 18, 0, tzinfo=UTC)
TODAY = date(2026, 10, 26)


def _monthly(n: int, last: date = date(2026, 10, 13)) -> list[date]:
    return [last - timedelta(days=28 * i) for i in range(n)]


def _body(**kw) -> BodyInputs:
    base = dict(
        slug="b",
        level="city",
        kind="city_council",
        checked_at=NOW - timedelta(hours=3),
        check_status="ok",
        last_success_at=NOW - timedelta(hours=3),
        created_at=NOW - timedelta(days=200),
        last_new_doc_at=NOW - timedelta(days=5),
        meeting_dates=_monthly(6),
    )
    base.update(kw)
    return BodyInputs(**base)


# ---------------------------------------------------------------------------
# The definition
# ---------------------------------------------------------------------------


def test_interval_needs_three_meetings():
    assert ledger.meeting_interval_days([date(2026, 9, 1), date(2026, 10, 1)]) is None
    assert ledger.meeting_interval_days(_monthly(6)) == 28
    # Two meetings on one day count once.
    assert ledger.meeting_interval_days([*_monthly(3), date(2026, 10, 13)]) == 28


def test_window_is_floor_or_twice_the_interval():
    assert ledger.stale_window_days("school_board", None) == 60
    assert ledger.stale_window_days("quorum_court", None) == 90
    assert ledger.stale_window_days("city_council", 28) == 90
    assert ledger.stale_window_days("school_board", 28) == 60
    # A quarterly body is allowed two quarters.
    assert ledger.stale_window_days("city_council", 91) == 182


def test_never_checked_is_not_collected():
    s = body_state(_body(checked_at=None, check_status=None, last_success_at=None), NOW)
    assert s.state == "not_collected"
    assert s.window_days is None


def test_fresh_stale_and_dark_for_a_crawled_body():
    assert body_state(_body(), NOW).state == "fresh"
    school = dict(level="schools", kind="school_board")
    assert body_state(_body(**school, last_new_doc_at=NOW - timedelta(days=59)), NOW).state == (
        "fresh"
    )
    stale = body_state(_body(**school, last_new_doc_at=NOW - timedelta(days=61)), NOW)
    assert stale.state == "stale" and "61 days" in stale.reason
    # A city gets 90 days.
    assert body_state(_body(last_new_doc_at=NOW - timedelta(days=89)), NOW).state == "fresh"
    assert body_state(_body(last_new_doc_at=NOW - timedelta(days=91)), NOW).state == "stale"
    # Reachable but nothing on file.
    assert body_state(_body(last_new_doc_at=None), NOW).state == "stale"
    dark = body_state(
        _body(
            check_status="failed",
            checked_at=NOW - timedelta(hours=1),
            last_success_at=NOW - timedelta(days=8),
        ),
        NOW,
    )
    assert dark.state == "dark" and "8 days" in dark.reason
    # Dark wins over stale: unreachable for 7 days says more than "nothing new".
    assert (
        body_state(
            _body(
                last_success_at=NOW - timedelta(days=8), last_new_doc_at=NOW - timedelta(days=200)
            ),
            NOW,
        ).state
        == "dark"
    )


def test_partial_check_counts_as_reached():
    s = body_state(_body(check_status="partial"), NOW)
    assert s.state == "fresh"


def test_rows_from_before_the_column_use_check_status():
    ok = _body(last_success_at=None, check_status="ok", checked_at=NOW - timedelta(days=2))
    assert ledger.last_success(ok) == NOW - timedelta(days=2)
    assert body_state(ok, NOW).state == "fresh"
    failed = _body(last_success_at=None, check_status="failed")
    assert ledger.last_success(failed) is None
    # Never reached: dark once the body has existed for 7 days, checking before.
    assert body_state(failed, NOW).state == "dark"
    new = _body(last_success_at=None, check_status="failed", created_at=NOW - timedelta(days=2))
    assert body_state(new, NOW).state == "checking"


def test_records_fed_body_is_judged_on_coverage_not_arrival():
    # Critic 12: a monthly body served by a quarterly (Tier B) request. Its last
    # document arrived 100 days ago, which the crawl rule would call stale, but
    # the records cover through 60 days ago and the next request is not due yet.
    tier_b = RecordsFeed(cadence_days=91, covering_through=TODAY - timedelta(days=60))
    s = body_state(_body(kind="quorum_court", level="county", checked_at=None, records=tier_b), NOW)
    assert s.state == "fresh" and s.records == "fresh"
    old = RecordsFeed(cadence_days=91, covering_through=TODAY - timedelta(days=130))
    assert body_state(_body(checked_at=None, records=old), NOW).state == "stale"
    waiting = RecordsFeed(
        cadence_days=91,
        covering_through=TODAY - timedelta(days=130),
        last_request_sent_at=NOW - timedelta(days=1),
        response_due_on=TODAY + timedelta(days=2),
    )
    assert body_state(_body(checked_at=None, records=waiting), NOW).state == "fresh"
    overdue = RecordsFeed(
        cadence_days=30,
        covering_through=TODAY - timedelta(days=70),
        last_request_sent_at=NOW - timedelta(days=10),
        response_due_on=TODAY - timedelta(days=5),
    )
    s = body_state(_body(checked_at=None, records=overdue), NOW)
    assert s.state == "stale" and "was due" in s.reason
    answered = RecordsFeed(
        cadence_days=30,
        covering_through=TODAY - timedelta(days=20),
        last_request_sent_at=NOW - timedelta(days=10),
        response_due_on=TODAY - timedelta(days=5),
        last_response_at=NOW - timedelta(days=6),
    )
    assert body_state(_body(checked_at=None, records=answered), NOW).state == "fresh"


def test_on_demand_records_are_stale_only_while_overdue():
    tier_c = RecordsFeed(cadence_days=None, covering_through=None)
    assert body_state(_body(checked_at=None, records=tier_c), NOW).state == "fresh"
    overdue = RecordsFeed(
        cadence_days=None,
        covering_through=None,
        last_request_sent_at=NOW - timedelta(days=9),
        response_due_on=TODAY - timedelta(days=4),
    )
    assert body_state(_body(checked_at=None, records=overdue), NOW).state == "stale"


def test_any_fresh_feed_makes_the_body_fresh():
    # Pope pattern: the county site cannot be reached, the clerk's journals can.
    fresh_records = RecordsFeed(cadence_days=30, covering_through=TODAY - timedelta(days=20))
    unreachable = dict(check_status="failed", last_success_at=NOW - timedelta(days=30))
    assert body_state(_body(**unreachable, records=fresh_records), NOW).state == "fresh"
    assert body_state(_body(**unreachable), NOW).state == "dark"
    stale_records = RecordsFeed(cadence_days=30, covering_through=TODAY - timedelta(days=90))
    assert body_state(_body(**unreachable, records=stale_records), NOW).state == "dark"


def test_override_wins_only_while_it_lasts():
    dark = dict(check_status="failed", last_success_at=NOW - timedelta(days=30))
    o = {
        "state": "fresh",
        "reason": "Site moved; new source in review.",
        "expires_on": "2026-11-01",
    }
    s = body_state(_body(**dark, override=o), NOW)
    assert s.state == "fresh" and s.overridden and "2026-11-01" in s.reason
    expired = {**o, "expires_on": "2026-10-01"}
    assert body_state(_body(**dark, override=expired), NOW).state == "dark"
    no_reason = {**o, "reason": ""}
    assert body_state(_body(**dark, override=no_reason), NOW).state == "dark"
    bad_state = {**o, "state": "great"}
    assert body_state(_body(**dark, override=bad_state), NOW).state == "dark"


def test_alarms_need_a_share_and_two_bodies():
    fresh = [body_state(_body(slug=f"f{i}"), NOW) for i in range(9)]
    dark = body_state(_body(slug="d", last_success_at=NOW - timedelta(days=9)), NOW)
    t = ledger.tally([*fresh, dark])
    assert t["dark"] == 1 and t["dark_pct"] == 10.0
    assert not ledger.dark_alarm(t)
    t2 = ledger.tally([*fresh[:8], dark, dark])
    assert ledger.dark_alarm(t2)
    nc = body_state(_body(slug="n", checked_at=None), NOW)
    t3 = ledger.tally([*fresh, nc])
    assert t3["tracked"] == 9 and t3["not_collected"] == 1 and t3["stale_pct"] == 0.0


# ---------------------------------------------------------------------------
# Database: heartbeats and the endpoint, on a private database
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def health_db():
    dsn = asyncio.run(harness.create_database())
    try:
        harness.migrate(dsn)
        yield dsn
    finally:
        asyncio.run(harness.drop_database(dsn))


def _run(coro):
    return asyncio.run(coro)


async def _with_session(dsn, fn):
    engine, maker = harness.session_maker(dsn)
    try:
        async with maker() as db:
            return await fn(db)
    finally:
        await engine.dispose()


def test_heartbeat_upsert_counts_runs_and_keeps_last_success(health_db):
    t0 = NOW - timedelta(hours=7)

    async def go(db):
        await heartbeat.beat(
            db,
            "test-job",
            started_at=t0,
            finished_at=t0 + timedelta(minutes=9),
            status="ok",
            stats={"meetings": 3, "nested": {"x": 1}, "flag": True},
            next_due_at=t0 + timedelta(hours=6),
        )
        await db.commit()
        await heartbeat.beat(
            db,
            "test-job",
            started_at=NOW,
            finished_at=NOW,
            status="failed",
            note="boom",
        )
        await db.commit()
        return (
            await db.execute(select(LocalHeartbeat).where(LocalHeartbeat.job == "test-job"))
        ).scalar_one()

    hb = _run(_with_session(health_db, go))
    assert hb.runs_ok == 1 and hb.runs_failed == 1
    assert hb.last_status == "failed" and hb.last_note == "boom"
    assert hb.last_success_at == t0 + timedelta(minutes=9)
    assert hb.next_due_at is None
    # Only flat numbers are kept.
    assert hb.last_stats == {}


def test_heartbeat_never_breaks_the_caller(health_db):
    async def go(db):
        # A job name too long for the column is cut, not an error.
        assert await heartbeat.beat(db, "x" * 100, started_at=NOW, finished_at=NOW, status="ok")
        await db.commit()
        # A broken write (status longer than its column) is swallowed and the
        # session stays usable.
        assert not await heartbeat.beat(db, "y", started_at=NOW, finished_at=NOW, status="s" * 40)
        await db.execute(select(LocalHeartbeat))
        await db.rollback()
        return True

    assert _run(_with_session(health_db, go))


async def _seed(db) -> None:
    j = LocalJurisdiction(slug="health-town", level="city", name="Health Town")
    db.add(j)
    await db.flush()

    def body(slug, kind="city_council", level="city", **kw):
        b = LocalBody(
            slug=slug,
            jurisdiction_id=j.id,
            level=level,
            kind=kind,
            name=slug,
            short_name=slug,
            coverage={},
            typical_lags={},
            participation=[],
            **kw,
        )
        db.add(b)
        return b

    fresh = body(
        "hb-fresh",
        checked_at=NOW - timedelta(hours=2),
        check_status="ok",
        last_success_at=NOW - timedelta(hours=2),
    )
    stale = body(
        "hb-stale",
        kind="school_board",
        level="schools",
        checked_at=NOW - timedelta(hours=2),
        check_status="ok",
    )
    body(
        "hb-dark",
        checked_at=NOW - timedelta(hours=2),
        check_status="failed",
        last_success_at=NOW - timedelta(days=10),
    )
    body("hb-none")
    body("hb-house", kind="state_house", level="state")
    await db.flush()
    for b, age in ((fresh, 4), (stale, 75)):
        for i in range(4):
            d = TODAY - timedelta(days=age + 28 * i)
            doc = LocalSourceDocument(
                url=f"https://example.test/{b.slug}/{i}",
                kind="agenda",
                retrieved_at=NOW,
                created_at=datetime.combine(d, datetime.min.time(), UTC),
            )
            db.add(doc)
            await db.flush()
            db.add(
                LocalMeeting(
                    body_id=b.id,
                    external_key=str(i),
                    title_as_posted="Meeting",
                    meeting_date=d,
                    agenda_source_id=doc.id,
                )
            )
    db.add(
        LocalHeartbeat(
            job=heartbeat.INGESTER,
            last_started_at=NOW - timedelta(hours=1),
            last_finished_at=NOW - timedelta(minutes=50),
            last_success_at=NOW - timedelta(minutes=50),
            last_status="ok",
            last_stats={},
            next_due_at=NOW + timedelta(hours=5),
        )
    )
    db.add(
        LocalHeartbeat(
            job=heartbeat.ALERTS,
            last_started_at=NOW - timedelta(hours=5),
            last_finished_at=NOW - timedelta(hours=5),
            last_success_at=NOW - timedelta(hours=5),
            last_status="ok",
            last_stats={},
            next_due_at=NOW - timedelta(hours=4, minutes=45),
        )
    )
    db.add(
        LocalHeartbeat(
            job=heartbeat.STEP_PREFIX + "council",
            last_status="partial",
            last_success_at=NOW - timedelta(hours=1),
            last_stats={},
        )
    )
    await db.commit()


@pytest.fixture(scope="module")
def seeded(health_db):
    _run(_with_session(health_db, _seed))
    return health_db


def _get(dsn: str, monkeypatch, now: datetime = NOW) -> httpx.Response:
    from legtrack_platform.db import get_session
    from legtrack_platform.main import app

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(docket_health, "datetime", Frozen)

    async def go():
        engine, maker = harness.session_maker(dsn)

        async def _session():
            async with maker() as s:
                yield s

        app.dependency_overrides[get_session] = _session
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://health.test"
            ) as c:
                return await c.get("/api/docket/health")
        finally:
            app.dependency_overrides.pop(get_session, None)
            await engine.dispose()

    from legtrack_platform.api import docket as docket_api

    docket_api.reset_rate_limits()
    return asyncio.run(go())


GOOD = {
    "label": "x",
    "limit": 5,
    "usage": 0.89,
    "limit_remaining": 4.11,
    "usage_weekly": 0.2,
    "limit_reset": None,
}
# The ingester's default: 6-hour interval, stale after two.
STALE_AFTER = 12 * 3600


def _ingester_reads(dsn, monkeypatch, info, at=NOW - timedelta(hours=1), env=True):
    """What the docket-ingester does after a run: read the key, write the row.
    ``info`` is OpenRouter's answer, or an exception it raises."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    if env:
        monkeypatch.setenv("OPENROUTER_DOCKET_API_KEY", "sk-test-not-real")
    else:
        from legtrack_platform.config import get_settings

        s = get_settings()
        monkeypatch.delenv("OPENROUTER_DOCKET_API_KEY", raising=False)
        monkeypatch.setattr(s, "openrouter_docket_api_key", "")
        monkeypatch.setattr(s, "openrouter_api_key", "")
    calls = []

    async def fake(api_key):
        calls.append(api_key)
        if isinstance(info, Exception):
            raise info
        return info

    monkeypatch.setattr(key_balance, "fetch_key_info", fake)

    async def go(db):
        n = await key_balance.write(db, at, STALE_AFTER)
        await db.commit()
        return n

    assert _run(_with_session(dsn, go)) == 1
    return calls


@pytest.fixture
def key(seeded, monkeypatch):
    calls = _ingester_reads(seeded, monkeypatch, GOOD)
    # The web service holds no key and never asks OpenRouter.
    monkeypatch.delenv("OPENROUTER_DOCKET_API_KEY", raising=False)

    async def boom(api_key):
        raise AssertionError("health asked OpenRouter")

    monkeypatch.setattr(key_balance, "fetch_key_info", boom)
    return calls


def test_health_endpoint(seeded, monkeypatch, key):
    r = _get(seeded, monkeypatch)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    h = r.json()
    assert h["definition"] == ledger.DEFINITION
    b = h["bodies"]
    # State bodies are not counted; hb-none has no feed.
    assert (b["total"], b["tracked"], b["fresh"], b["stale"], b["dark"], b["not_collected"]) == (
        4,
        3,
        1,
        1,
        1,
        1,
    )
    by_slug = {x["slug"]: x for x in b["not_fresh"]}
    assert set(by_slug) == {"hb-stale", "hb-dark"}
    assert by_slug["hb-stale"]["window_days"] == 60 and by_slug["hb-stale"]["interval_days"] == 28
    assert by_slug["hb-dark"]["state"] == "dark"
    assert b["by_level"]["schools"]["stale"] == 1
    # One stale and one dark body: under the two-body alarm floor.
    assert h["checks"]["stale_ok"] and h["checks"]["dark_ok"]

    ing = h["heartbeat"]["ingester"]
    assert ing["present"] and ing["on_time"] and ing["late"] is False
    assert ing["success_age_seconds"] == 50 * 60
    alerts = h["heartbeat"]["alerts"]
    assert alerts["late"] is True and not alerts["on_time"]
    assert h["checks"] == {**h["checks"], "ingester_on_time": True, "alerts_on_time": False}
    assert h["steps"]["council"]["last_status"] == "partial"
    assert h["steps"]["council"]["on_time"] is True

    q = h["queue"]
    assert q["jobs_scheduled"] == 2 and q["jobs_due"] == 1
    assert q["oldest_due_age_seconds"] == (4 * 60 + 45) * 60

    k = h["keys"]["docket"]
    assert k["source"] == "docket-ingester"
    assert k["env"] == "OPENROUTER_DOCKET_API_KEY" and k["configured"]
    assert k["remaining_usd"] == 4.11 and k["limit_usd"] == 5 and k["low"] is False
    assert k["age_seconds"] == 3600 and k["stale_after_seconds"] == STALE_AFTER
    assert k["stale"] is False and k["ok"] is True
    assert h["checks"]["keys_ok"] and h["checks"]["keys_readable"]
    assert h["breakers"] is None and h["records"] is None
    # Nothing secret or personal in the answer.
    assert "sk-test-not-real" not in r.text and "label" not in k
    # The ingester asked OpenRouter once; health never did.
    assert key == ["sk-test-not-real"]


def _keys(dsn, monkeypatch, info, **kw):
    _ingester_reads(dsn, monkeypatch, info, **kw)
    h = _get(dsn, monkeypatch).json()
    return h["keys"]["docket"], h["checks"]


def test_low_key_is_not_ok(seeded, monkeypatch):
    k, c = _keys(seeded, monkeypatch, {"limit": 5, "usage": 4.5, "limit_remaining": 0.5})
    assert k["low"] is True and k["error"] is None and not k["stale"]
    assert c["keys_ok"] is False and c["keys_readable"] is True
    # Under 10% of a big limit is low too.
    k, c = _keys(seeded, monkeypatch, {"limit": 100, "usage": 92, "limit_remaining": 8})
    assert k["low"] is True and c["keys_ok"] is False


def test_unreadable_key_is_never_ok(seeded, monkeypatch):
    k, c = _keys(seeded, monkeypatch, httpx.ConnectError("no route"))
    assert k["remaining_usd"] is None and k["low"] is None and k["error"]
    assert c["keys_ok"] is False and c["keys_readable"] is False


def test_key_without_a_limit_has_no_balance_and_is_not_ok(seeded, monkeypatch):
    k, c = _keys(seeded, monkeypatch, {"limit": None, "usage": 12.5, "limit_remaining": None})
    assert k["remaining_usd"] is None and k["low"] is None and k["usage_usd"] == 12.5
    assert "no limit" in k["error"]
    assert c["keys_ok"] is False and c["keys_readable"] is False


def test_stale_balance_is_not_ok(seeded, monkeypatch):
    """A good balance read more than two intervals ago means the ingester
    stopped reading it: the alarm must not trust it."""
    k, c = _keys(seeded, monkeypatch, GOOD, at=NOW - timedelta(seconds=STALE_AFTER + 60))
    assert k["remaining_usd"] == 4.11 and k["low"] is False and k["stale"] is True
    assert c["keys_ok"] is False and c["keys_readable"] is False
    k, c = _keys(seeded, monkeypatch, GOOD, at=NOW - timedelta(seconds=STALE_AFTER - 60))
    assert k["stale"] is False and c["keys_ok"] is True


def test_no_key_on_the_ingester(seeded, monkeypatch):
    k, c = _keys(seeded, monkeypatch, AssertionError("called without a key"), env=False)
    assert k["configured"] is False and k["env"] is None and k["remaining_usd"] is None
    assert k["error"] and c["keys_ok"] is False


def test_no_balance_row_is_not_ok(seeded, monkeypatch):
    async def wipe(db):
        await db.execute(delete(key_balance.LocalKeyBalance))
        await db.commit()

    _run(_with_session(seeded, wipe))
    h = _get(seeded, monkeypatch).json()
    k = h["keys"]["docket"]
    assert k["checked_at"] is None and k["stale"] is True and k["error"]
    assert h["checks"]["keys_ok"] is False and h["checks"]["keys_readable"] is False


def test_ingester_writes_the_balance_after_every_run(monkeypatch):
    """The ingester writes the balance before each run and after it, even a
    failed one, and the row goes stale after two intervals."""
    from legtrack_platform.docket import ingest

    monkeypatch.setenv("DOCKET_INGEST_INTERVAL_HOURS", "6")
    monkeypatch.setattr("sys.argv", ["ingest"])
    writes = []

    async def run_once(*a, **kw):
        raise RuntimeError("collector down")

    async def beat(*a, **kw):
        return True

    async def record(now, stale_after_seconds):
        writes.append(stale_after_seconds)
        return 1

    monkeypatch.setattr(ingest, "run_once", run_once)
    monkeypatch.setattr(ingest.heartbeat, "record", beat)
    monkeypatch.setattr(key_balance, "record", record)
    with pytest.raises(RuntimeError):
        asyncio.run(ingest.main())
    assert writes == [12 * 3600, 12 * 3600]


def test_missing_ingester_heartbeat_is_not_on_time(health_db, monkeypatch):
    async def wipe(db):
        hb = await db.get(LocalHeartbeat, heartbeat.INGESTER)
        if hb:
            await db.delete(hb)
            await db.commit()

    _run(_with_session(health_db, wipe))
    h = _get(health_db, monkeypatch).json()
    assert h["heartbeat"]["ingester"]["present"] is False
    assert h["checks"]["ingester_on_time"] is False


def test_checked_step_records_last_success_and_a_step_heartbeat(health_db, monkeypatch):
    """ingest.checked writes the body's last success and an ingest:<step> beat."""
    from legtrack_platform.docket import ingest

    async def go(db):
        j = LocalJurisdiction(slug="chk-town", level="city", name="Chk")
        db.add(j)
        await db.flush()
        b = LocalBody(
            slug="chk-council",
            jurisdiction_id=j.id,
            level="city",
            kind="city_council",
            name="c",
            short_name="c",
            coverage={},
            typical_lags={},
            participation=[],
        )
        db.add(b)
        await db.commit()

        class Ctx:
            def __init__(self):
                self.db = db
                self.bodies = {"chk-council": b}
                self.stats = {}
                self.changed = False
                self.notes = []

            def bump(self, k, n=1):
                self.stats[k] = self.stats.get(k, 0) + n

            async def rollback(self):
                await db.rollback()

        monkeypatch.setitem(ingest.STEP_BODY, "chk", "chk-council")
        ctx = Ctx()

        async def ok():
            return None

        await ingest.checked(ctx, "chk", ok)
        first = b.last_success_at

        async def fail():
            raise RuntimeError("down")

        await ingest.checked(ctx, "chk", fail)
        await db.refresh(b)
        hb = await db.get(LocalHeartbeat, "ingest:chk")
        await db.refresh(hb)
        return first, b, hb

    first, b, hb = _run(_with_session(health_db, go))
    assert first is not None
    assert b.check_status == "failed" and b.last_success_at == first
    assert hb.runs_ok == 1 and hb.runs_failed == 1 and hb.last_success_at == first


def test_body_ids_do_not_leak(seeded, monkeypatch, key):
    """Aggregate only: no ids, devices, addresses or follow data."""
    text = _get(seeded, monkeypatch).text
    for word in ("device", "token", "address", "follow"):
        assert word not in text.lower()
    assert not any(len(w) == 36 and w.count("-") == 4 for w in text.replace('"', " ").split())
