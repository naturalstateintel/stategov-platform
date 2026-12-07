"""Plain-language summaries: dirty-flag selection, a commit every 50 items,
and separate OpenRouter keys per lane (production, backfill, extract).

OpenRouter is answered by httpx.MockTransport; no model is called.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.config import Settings
from legtrack_platform.docket import ingest, summarize
from legtrack_platform.docket.models import LocalAgendaItem, LocalMeeting

from .conftest import TEST_DB_URL

_TABLES = (
    "local_roll_call_votes, local_outcomes, local_agenda_items, local_meetings,"
    " local_members, local_zip_coverage, local_boundaries, local_bodies,"
    " local_jurisdictions, local_change_log, local_source_documents"
)


@dataclass
class FakeSettings:
    production: str = ""
    backfill: str = ""
    docket_summary_model: str = "writer"
    docket_verify_model: str = ""

    def docket_key(self, lane: str) -> str:
        return {"production": self.production, "backfill": self.backfill}.get(lane, "")


class OpenRouter:
    """Answers every call with one status and records the key each call used."""

    def __init__(self, status: int) -> None:
        self.status = status
        self.keys: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "openrouter.ai"
        self.keys.append(request.headers["authorization"].removeprefix("Bearer "))
        return httpx.Response(self.status, json={"error": {"message": "no"}})


def _text(i: int) -> str:
    return (
        f"An ordinance to amend chapter {i} of the municipal code concerning parking"
        f" on Main Street between {i}th Avenue and the river, and for other purposes."
    )


@pytest.fixture
async def seeded():
    engine = create_async_engine(TEST_DB_URL, future=True)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as db:
        await db.execute(text(f"truncate {_TABLES} cascade"))
        await db.commit()
        bodies = await ingest.ensure_registry(db)
        body = next(iter(bodies.values()))
        today = date.today()
        long_ago = datetime.now(UTC) - timedelta(days=200)
        meetings = {}
        # "old" items have sat in the database since their meeting; "late" items
        # just arrived for a meeting two months back (a Pope journal, a records
        # batch, late minutes).
        for key, day, n, thin, created in (
            ("recent", today + timedelta(days=3), 120, False, None),
            ("old", today - timedelta(days=200), 10, False, long_ago),
            ("thin", today + timedelta(days=10), 3, True, None),
            ("late", today - timedelta(days=60), 5, False, None),
        ):
            m = LocalMeeting(
                body_id=body.id, external_key=f"lanes-{key}", title_as_posted=key, meeting_date=day
            )
            db.add(m)
            await db.flush()
            meetings[key] = m.id
            for i in range(n):
                db.add(
                    LocalAgendaItem(
                        meeting_id=m.id,
                        item_key=f"{key}-{i}",
                        ordinal=i,
                        kind="action",
                        title_as_posted=f"Approve item {i}" if thin else f"Ordinance {key} {i}",
                        text_as_posted=None if thin else _text(i),
                        **({"created_at": created} if created else {}),
                    )
                )
        await db.commit()
    yield sm, meetings
    async with sm() as db:
        await db.execute(text(f"truncate {_TABLES} cascade"))
        await db.commit()
    await engine.dispose()


async def _run(sm, monkeypatch, settings: FakeSettings, web: OpenRouter, **kw) -> dict:
    monkeypatch.setattr(ingest, "get_settings", lambda: settings)
    async with sm() as db, httpx.AsyncClient(transport=httpx.MockTransport(web)) as client:
        ctx = ingest.Ctx(
            db=db, client=client, use_ocr=False, bodies=await ingest.ensure_registry(db)
        )
        commits = 0
        real_commit = db.commit

        async def counted():
            nonlocal commits
            commits += 1
            await real_commit()

        db.commit = counted
        await ingest.run_summaries(ctx, **kw)
        ctx.stats["commits"] = commits
        return ctx.stats


async def _items(sm, meeting_id) -> list[LocalAgendaItem]:
    async with sm() as db:
        return list(
            (
                await db.execute(
                    select(LocalAgendaItem)
                    .where(LocalAgendaItem.meeting_id == meeting_id)
                    .order_by(LocalAgendaItem.ordinal)
                )
            ).scalars()
        )


def test_lane_keys_never_borrow_the_production_key():
    s = Settings(openrouter_api_key="shared", _env_file=None)
    assert s.docket_key("production") == "shared"
    assert s.docket_key("backfill") == "" and s.docket_key("extract") == ""
    s = Settings(
        openrouter_api_key="shared",
        openrouter_docket_api_key="docket",
        openrouter_docket_backfill_api_key="old",
        openrouter_docket_extract_api_key="extract",
        _env_file=None,
    )
    assert [s.docket_key(x) for x in ("production", "backfill", "extract")] == [
        "docket",
        "old",
        "extract",
    ]
    with pytest.raises(ValueError):
        s.docket_key("other")


def test_changing_a_plain_input_marks_the_item_dirty():
    r = LocalAgendaItem(kind="action", title_as_posted="A", text_as_posted="x")
    r.plain_dirty = False
    r.title_as_posted = "A"
    assert r.plain_dirty is False
    r.title_as_posted = "B"
    assert r.plain_dirty is True
    r.plain_dirty = False
    r.plain_title = "Something plain"  # an output, not an input
    assert r.plain_dirty is False
    r.money = [{"as_written": "$5"}]
    assert r.plain_dirty is True


async def test_a_refused_key_stops_calls_and_old_items_wait_for_their_own_key(seeded, monkeypatch):
    sm, meetings = seeded
    web = OpenRouter(401)
    stats = await _run(sm, monkeypatch, FakeSettings(production="prod"), web)
    # Today a dead key costs one failed call per item (305 a run). Now: at most
    # the calls already in flight when the first 401 came back.
    assert 1 <= len(web.keys) <= 4
    assert set(web.keys) == {"prod"}
    assert stats["plain_production_key_refused"] == 1
    assert stats["plain_batches"] == 1
    # Items that have sat in the database since an old meeting are the backfill
    # lane; with no backfill key nothing is called for them and they keep their
    # posted titles. The late arrivals are production work.
    assert stats["plain_backfill_no_key"] == 10
    for r in await _items(sm, meetings["old"]):
        assert r.plain_method != "ai_from_source"
        assert r.plain_title in (None, r.title_as_posted)
        assert r.plain_dirty  # read again once a key is set
    # Thin items need no model: final, so clean.
    assert all(not r.plain_dirty for r in await _items(sm, meetings["thin"]))


async def test_backfill_uses_only_the_backfill_key(seeded, monkeypatch):
    sm, _ = seeded
    web = OpenRouter(500)
    stats = await _run(sm, monkeypatch, FakeSettings(backfill="old-key"), web)
    assert web.keys == ["old-key"] * 10
    assert stats["plain_production_no_key"] == 125
    web = OpenRouter(500)
    stats = await _run(
        sm,
        monkeypatch,
        FakeSettings(production="prod", backfill="old-key"),
        web,
        rewrite_titles=True,
    )
    # A title-rules rewrite is a backfill job even for recent meetings.
    assert set(web.keys) == {"old-key"}


async def test_commits_every_fifty_items_and_failed_items_wait(seeded, monkeypatch):
    sm, meetings = seeded
    web = OpenRouter(500)
    stats = await _run(sm, monkeypatch, FakeSettings(production="prod"), web)
    assert len(web.keys) == 125
    assert stats["plain_batches"] == 3  # 50, 50, 25
    assert stats["commits"] == 4  # one per batch, one at the end
    recent = await _items(sm, meetings["recent"])
    assert all(r.plain_checked_at is not None and r.plain_dirty for r in recent)
    assert all(r.plain_title == r.title_as_posted for r in recent)
    # A failed item is not asked again for SUMMARY_RETRY_HOURS.
    web = OpenRouter(500)
    await _run(sm, monkeypatch, FakeSettings(production="prod"), web)
    assert web.keys == []


async def test_only_dirty_meetings_and_a_rotating_sample_are_read(seeded, monkeypatch):
    sm, meetings = seeded
    monkeypatch.setattr(ingest, "SUMMARY_RECHECK_MEETINGS", 0)
    web = OpenRouter(500)
    first = await _run(sm, monkeypatch, FakeSettings(), web)
    assert first["plain_items_read"] == 138
    second = await _run(sm, monkeypatch, FakeSettings(), web)
    # The thin meeting is clean now; the others wait for a key, and nothing can
    # change for them until one is set, so they are not read again.
    assert second["plain_items_read"] == 0
    # A changed posted title brings its meeting back.
    async with sm() as db:
        r = (
            (
                await db.execute(
                    select(LocalAgendaItem).where(LocalAgendaItem.meeting_id == meetings["thin"])
                )
            )
            .scalars()
            .first()
        )
        r.title_as_posted = "Approve item 0, amended"
        await db.commit()
    third = await _run(sm, monkeypatch, FakeSettings(), web)
    assert third["plain_items_read"] == 3
    # With the sample on, meetings with nothing to do (clean, or only waiting
    # for a key) are re-read oldest check first, one meeting here.
    monkeypatch.setattr(ingest, "SUMMARY_RECHECK_MEETINGS", 1)
    fourth = await _run(sm, monkeypatch, FakeSettings(), web)
    assert fourth["plain_items_read"] in (3, 5, 10, 120)
    everything = await _run(sm, monkeypatch, FakeSettings(), web, recheck_all=True)
    assert everything["plain_items_read"] == 138
    assert web.keys == []
    # Setting a key brings its waiting items back on the next run.
    monkeypatch.setattr(ingest, "SUMMARY_RECHECK_MEETINGS", 0)
    keyed = await _run(sm, monkeypatch, FakeSettings(backfill="old-key"), web)
    assert keyed["plain_items_read"] == 10
    assert web.keys == ["old-key"] * 10


async def test_a_late_item_of_an_old_meeting_uses_the_production_key(seeded, monkeypatch):
    """A Pope journal item reaches us for a meeting 60 days old: the production
    key writes it, as it did before lanes existed."""
    sm, meetings = seeded
    web = OpenRouter(500)
    stats = await _run(sm, monkeypatch, FakeSettings(production="prod"), web)
    assert web.keys == ["prod"] * 125  # 120 recent + 5 late
    assert stats["plain_backfill_no_key"] == 10
    late = await _items(sm, meetings["late"])
    assert all(r.plain_checked_at is not None for r in late)
    # A --backfill run (a bulk history load) never uses the production key.
    web = OpenRouter(500)
    stats = await _run(sm, monkeypatch, FakeSettings(production="prod"), web, backfill=True)
    assert web.keys == []
    # The late-arrival limit keeps a bulk load that forgot --backfill from
    # draining the production key in one run.
    monkeypatch.setattr(ingest, "SUMMARY_RETRY_HOURS", 0)
    monkeypatch.setattr(ingest, "SUMMARY_LATE_LIMIT", 2)
    web = OpenRouter(500)
    await _run(sm, monkeypatch, FakeSettings(production="prod"), web)
    assert len(web.keys) == 122


async def _write_ai_title(sm, meeting_id) -> LocalAgendaItem:
    """Give the first item of a meeting a checked AI title, then change its
    posted text the way a re-read agenda would."""
    async with sm() as db:
        r = (
            (
                await db.execute(
                    select(LocalAgendaItem)
                    .where(LocalAgendaItem.meeting_id == meeting_id)
                    .order_by(LocalAgendaItem.ordinal)
                )
            )
            .scalars()
            .first()
        )
        r.plain_title, r.plain_summary = "Parking rules for Main Street", "Changes parking."
        r.plain_method, r.plain_model = "ai_from_source", "writer"
        r.plain_input_sha = "x" * 64
        r.plain_source_sha = summarize.source_sha(r.title_as_posted, r.text_as_posted)
        r.plain_dirty, r.plain_checked_at = False, datetime.now(UTC)
        await db.commit()
        r.text_as_posted = _text(999)  # the posted text changed
        await db.commit()
        return r


async def test_a_changed_old_item_is_production_work(seeded, monkeypatch):
    sm, meetings = seeded
    changed = await _write_ai_title(sm, meetings["old"])
    web = OpenRouter(500)
    stats = await _run(sm, monkeypatch, FakeSettings(production="prod"), web)
    # The other 9 old items have sat in the database: backfill. The changed one
    # is new work for the production key.
    assert stats["plain_backfill_no_key"] == 9
    assert len(web.keys) == 126
    items = {r.id: r for r in await _items(sm, meetings["old"])}
    assert items[changed.id].plain_method != "ai_from_source"


async def test_a_stale_ai_title_is_withdrawn_when_its_lane_has_no_key(seeded, monkeypatch):
    sm, meetings = seeded
    changed = await _write_ai_title(sm, meetings["old"])
    web = OpenRouter(500)
    stats = await _run(sm, monkeypatch, FakeSettings(), web)
    assert web.keys == []
    assert stats["plain_withdrawn_stale"] == 1
    r = {x.id: x for x in await _items(sm, meetings["old"])}[changed.id]
    # The AI title no longer matches the posted text, so the posted title shows.
    assert r.plain_method in ("as_posted", "derived")
    assert r.plain_title != "Parking rules for Main Street"
    assert r.plain_summary is None
    assert r.plain_dirty  # rewritten once a key is set


async def test_a_thousand_items_waiting_for_a_key_are_not_read_every_run(seeded, monkeypatch):
    sm, _ = seeded
    monkeypatch.setattr(ingest, "SUMMARY_RECHECK_MEETINGS", 0)
    long_ago = datetime.now(UTC) - timedelta(days=400)
    async with sm() as db:
        body_id = (await db.execute(select(LocalMeeting.body_id).limit(1))).scalar_one()
        for k in range(20):
            m = LocalMeeting(
                body_id=body_id,
                external_key=f"history-{k}",
                title_as_posted="history",
                meeting_date=date.today() - timedelta(days=400 + k),
            )
            db.add(m)
            await db.flush()
            for i in range(50):
                db.add(
                    LocalAgendaItem(
                        meeting_id=m.id,
                        item_key=f"h{k}-{i}",
                        ordinal=i,
                        kind="action",
                        title_as_posted=f"Ordinance history {k} {i}",
                        text_as_posted=_text(i),
                        created_at=long_ago,
                    )
                )
        await db.commit()
    web = OpenRouter(500)
    first = await _run(sm, monkeypatch, FakeSettings(production="prod"), web)
    assert first["plain_items_read"] == 1138
    assert first["plain_backfill_no_key"] == 1010
    second = await _run(sm, monkeypatch, FakeSettings(production="prod"), web)
    # Only the production meetings come back (their failed calls wait to retry);
    # the 1,010 backfill items are not read again until a backfill key is set.
    assert second["plain_items_read"] == 125
    assert "plain_backfill_no_key" not in second
