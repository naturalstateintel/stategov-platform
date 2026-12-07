"""Pope County journals step: manifest in, meetings, items, outcomes and named
roll calls out.

The "PDFs" here are the ingester's own OCR text of three real journals
(tests/fixtures/docket/pope_journal_*.txt.gz) with the PDF text reader
stubbed to hand that text back, so the manifest, checksum, storage and
relink paths run exactly as they do in production without tesseract.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
from datetime import date, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.docket import ingest, store
from legtrack_platform.docket.collectors import pope, pope_journal
from legtrack_platform.docket.models import (
    LocalAgendaItem,
    LocalBody,
    LocalMeeting,
    LocalOutcome,
    LocalRollCallVote,
    LocalSourceDocument,
)
from legtrack_platform.docket.parsing import CHICAGO

from .conftest import TEST_DB_URL

FIX = Path(__file__).parent / "fixtures" / "docket"
PUBLIC = "https://stategov.io/docket/sources/pope-quorum-court"
_LOCAL_TABLES = (
    "local_roll_call_votes, local_outcomes, local_agenda_items, local_meetings,"
    " local_members, local_zip_coverage, local_boundaries, local_bodies,"
    " local_jurisdictions, local_change_log, local_source_documents"
)
# (fixture day, manifest kind, published file name)
JOURNALS = [
    ("2026-01-08-original", "regular", "2026-01-08-journal-original.pdf"),
    ("2026-01-08", "regular", "2026-01-08-journal.pdf"),
    ("2026-07-23", "special", "2026-07-23-journal.pdf"),
    ("2026-09-10", "regular", "2026-09-10-journal.pdf"),
]


async def _no_sleep(_seconds: float) -> None:
    return None


def _gz(name: str) -> bytes:
    return gzip.decompress((FIX / name).read_bytes())


async def _truncate() -> None:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.execute(text(f"truncate {_LOCAL_TABLES} cascade"))
    await engine.dispose()


@pytest.fixture
def journals(tmp_path, monkeypatch):
    """A manifest and its files in tmp_path, laid out like the public folder."""
    entries = []
    for day, kind, name in JOURNALS:
        content = _gz(f"pope_journal_{day}.txt.gz")
        (tmp_path / name).write_bytes(content)
        entry = {
            "meeting_date": day[:10],
            "meeting_kind": kind,
            "url": f"{PUBLIC}/{name}",
            "sha256": hashlib.sha256(content).hexdigest(),
            "received_on": "2026-10-19",
            "provided_by": "Pope County Clerk",
        }
        if day.endswith("original"):
            entry["superseded_by"] = f"{PUBLIC}/2026-01-08-journal.pdf"
        entries.append(entry)
    # A file that does not match its published checksum is never read.
    (tmp_path / "2026-08-06-journal.pdf").write_bytes(_gz("pope_journal_2026-08-06.txt.gz"))
    entries.append(
        {
            "meeting_date": "2026-08-06",
            "meeting_kind": "regular",
            "url": f"{PUBLIC}/2026-08-06-journal.pdf",
            "sha256": "0" * 64,
            "received_on": "2026-10-19",
            "provided_by": "Pope County Clerk",
        }
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"journals": entries}))
    monkeypatch.setattr(ingest, "POPE_JOURNALS_MANIFEST", f"file://{manifest}")
    monkeypatch.setattr(ingest, "POPE_JOURNALS_FETCH_BASE", str(tmp_path))
    monkeypatch.setattr(ingest, "POPE_DELAY_SECONDS", 0)
    monkeypatch.setattr(store, "_sleep", _no_sleep)
    monkeypatch.setattr(ingest.ocr, "pdf_text", lambda content: content.decode())
    monkeypatch.setattr(ingest.ocr, "has_text_layer", lambda t: bool(t))
    asyncio.run(_truncate())
    yield tmp_path
    asyncio.run(_truncate())


def _county(roster: bool):
    """The county site: refusing every request, or serving only the roster."""
    html = _gz("pope_jp_roster.html.gz")

    def handler(request: httpx.Request) -> httpx.Response:
        if roster and str(request.url) == ingest.POPE_ROSTER:
            return httpx.Response(200, content=html, headers={"content-type": "text/html"})
        raise httpx.ConnectError("connection refused", request=request)

    return httpx.MockTransport(handler)


async def _run(*, roster: bool) -> tuple[dict[str, int], LocalBody]:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with (
        async_sessionmaker(engine, expire_on_commit=False)() as db,
        httpx.AsyncClient(transport=_county(roster)) as client,
    ):
        bodies = await ingest.ensure_registry(db)
        ctx = ingest.Ctx(db=db, client=client, use_ocr=False, bodies=bodies)
        await ingest.checked(ctx, "pope", lambda: ingest.run_pope(ctx))
        body = bodies["pope-quorum-court"]
        await db.refresh(body)
    await engine.dispose()
    return ctx.stats, body


async def _snapshot() -> dict:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with async_sessionmaker(engine)() as db:
        meetings = {
            m.external_key: m for m in (await db.execute(select(LocalMeeting))).scalars().all()
        }
        items = (
            await db.execute(
                select(LocalMeeting.external_key, LocalAgendaItem.item_key, LocalAgendaItem).join(
                    LocalAgendaItem, LocalAgendaItem.meeting_id == LocalMeeting.id
                )
            )
        ).all()
        outcomes = (
            await db.execute(
                select(LocalMeeting.external_key, LocalAgendaItem.item_key, LocalOutcome)
                .join(LocalAgendaItem, LocalAgendaItem.meeting_id == LocalMeeting.id)
                .join(LocalOutcome, LocalOutcome.item_id == LocalAgendaItem.id)
            )
        ).all()
        votes = (
            await db.execute(
                select(LocalMeeting.external_key, LocalAgendaItem.item_key, LocalRollCallVote)
                .join(LocalAgendaItem, LocalAgendaItem.meeting_id == LocalMeeting.id)
                .join(LocalRollCallVote, LocalRollCallVote.item_id == LocalAgendaItem.id)
            )
        ).all()
        sources = {s.url: s for s in (await db.execute(select(LocalSourceDocument))).scalars()}
    await engine.dispose()
    return {
        "meetings": meetings,
        "items": {(k, i): row for k, i, row in items},
        "outcomes": {(k, i): row for k, i, row in outcomes},
        "votes": votes,
        "sources": sources,
    }


def _expected(day: str) -> pope_journal.ParsedJournal:
    return pope_journal.parse_journal(_gz(f"pope_journal_{day}.txt.gz").decode())


def test_journals_load_from_the_manifest_with_the_county_site_down(journals):
    stats, body = asyncio.run(_run(roster=False))
    assert stats["journals_read"] == 3
    snap = asyncio.run(_snapshot())

    # One meeting per journal; the superseded original and the bad file are skipped.
    assert set(snap["meetings"]) == {
        "journal:2026-01-08",
        "journal:2026-07-23:special",
        "journal:2026-09-10",
    }
    assert f"{PUBLIC}/2026-01-08-journal-original.pdf" not in snap["sources"]
    assert f"{PUBLIC}/2026-08-06-journal.pdf" not in snap["sources"]
    special = snap["meetings"]["journal:2026-07-23:special"]
    assert special.title_as_posted == "Special Called Quorum Court Meeting"
    assert all(m.status == "held" for m in snap["meetings"].values())

    src = snap["sources"][f"{PUBLIC}/2026-09-10-journal.pdf"]
    assert (src.kind, src.publisher) == ("minutes", "Pope County Clerk")
    assert src.title == "Journal of Proceedings, Quorum Court Meeting, September 10, 2026"
    assert src.published_at.date() == date(2026, 10, 19)
    assert src.file_created_at is None
    assert snap["meetings"]["journal:2026-09-10"].minutes_source_id == src.id

    # Every item, outcome and vote is the parser's reading of the journal.
    for day, key in (
        ("2026-01-08", "journal:2026-01-08"),
        ("2026-07-23", "journal:2026-07-23:special"),
        ("2026-09-10", "journal:2026-09-10"),
    ):
        want = _expected(day)
        got_items = {i for k, i in snap["items"] if k == key}
        assert got_items == {j.item.item_key for j in want.items}
        for j in want.items:
            oc = snap["outcomes"].get((key, j.item.item_key))
            if j.outcome is None:
                assert oc is None
                continue
            assert (oc.status, oc.label, oc.yes, oc.no) == (
                j.outcome.status,
                j.outcome.label,
                j.outcome.yes,
                j.outcome.no,
            )
            assert oc.source_kind == "minutes"
            assert oc.decided_on == want.meeting_date
            roll = sorted(
                (v.name, v.position)
                for k, i, v in snap["votes"]
                if (k, i) == (key, j.item.item_key)
            )
            assert roll == sorted(j.outcome.roll)

    one = snap["outcomes"][("journal:2026-09-10", "journal:item-1")]
    assert (one.label, one.vote_kind, one.absent) == ("Passed 12-0", "named", 1)
    # No roster yet: names are stored, member ids wait for it.
    assert snap["votes"]
    assert all(v.member_id is None for _, _, v in snap["votes"])

    assert body.check_status == "partial"
    assert "did not match its published checksum" in body.check_note
    assert "www.popecountyar.gov could not be reached." in body.check_note
    assert "Upcoming meetings and agendas were not checked." in body.check_note


def test_rerun_skips_unchanged_journals_and_links_the_roster(journals):
    asyncio.run(_run(roster=False))
    # The second run must not need the files again.
    for _, _, name in JOURNALS:
        (journals / name).unlink()
    stats, _ = asyncio.run(_run(roster=True))
    assert stats.get("journals_read", 0) == 0
    assert stats["journals_unchanged"] == 3
    assert stats["members_pope-quorum-court"] == 13

    snap = asyncio.run(_snapshot())
    votes = [v for _, _, v in snap["votes"]]
    assert votes and all(v.member_id for v in votes)
    # The county roster spells it "Phillip"; the journal's "Philip" still links.
    assert any(v.name.endswith("Haney") for v in votes)


def test_county_listing_takes_over_a_journal_meeting(journals):
    asyncio.run(_run(roster=False))

    async def merge() -> None:
        engine = create_async_engine(TEST_DB_URL, future=True)
        async with (
            async_sessionmaker(engine, expire_on_commit=False)() as db,
            httpx.AsyncClient(transport=_county(False)) as client,
        ):
            bodies = await ingest.ensure_registry(db)
            ctx = ingest.Ctx(db=db, client=client, use_ocr=False, bodies=bodies)
            entry = pope.PopeCalendarEntry(
                calendar_id=4321,
                meeting_date=date(2026, 9, 10),
                title="QUORUM COURT MEETING",
                start_time=None,
                agenda_urls=[],
            )
            await ingest.store_pope_meeting(
                ctx,
                bodies["pope-quorum-court"],
                entry,
                "https://www.popecountyar.gov/calendar/4321",
                "<html></html>",
                [],
            )
        await engine.dispose()

    before = asyncio.run(_snapshot())
    asyncio.run(merge())
    snap = asyncio.run(_snapshot())
    assert "journal:2026-09-10" not in snap["meetings"]
    m = snap["meetings"]["4321"]
    assert (m.status, m.title_as_posted) == ("held", "QUORUM COURT MEETING")
    assert m.minutes_source_id == before["meetings"]["journal:2026-09-10"].minutes_source_id
    assert {i for k, i in snap["items"] if k == "4321"} == {
        i for k, i in before["items"] if k == "journal:2026-09-10"
    }

    # A later journal run finds the merged meeting instead of making another.
    asyncio.run(_run(roster=False))
    snap = asyncio.run(_snapshot())
    assert "journal:2026-09-10" not in snap["meetings"]


def test_item_endpoint_serves_a_journal_vote(journals, endpoint_client):
    asyncio.run(_run(roster=True))

    async def item_id() -> str:
        engine = create_async_engine(TEST_DB_URL, future=True)
        async with async_sessionmaker(engine)() as db:
            got = await db.scalar(
                select(LocalAgendaItem.id)
                .join(LocalMeeting, LocalMeeting.id == LocalAgendaItem.meeting_id)
                .where(
                    LocalAgendaItem.item_key == "journal:item-1",
                    LocalMeeting.external_key == "journal:2026-07-23:special",
                )
            )
            n = await db.scalar(select(func.count()).select_from(LocalRollCallVote))
        await engine.dispose()
        assert n
        return str(got)

    r = endpoint_client.get(f"/api/docket/items/{asyncio.run(item_id())}")
    assert r.status_code == 200
    d = r.json()
    assert d["outcome"]["status"] == "passed"
    assert (d["outcome"]["yes"], d["outcome"]["no"]) == (12, 0)
    assert d["outcome"]["source_url"] == f"{PUBLIC}/2026-07-23-journal.pdf"
    roll = d["roll_call"]["votes"]
    assert len(roll) == 13
    assert [v["name"] for v in roll if v["position"] == "abstain"] == ["David Ivy"]
    assert all(v["member_id"] for v in roll)


# The county's /meetings-agendas page as served on 2026-10-27: it still carries
# the October 1, 2026 meeting after the /calendar listing dropped it. The agenda
# "PDF" (show_image id 1854) is stood in by another real Pope agenda's text.
OCT_AGENDA = "https://www.popecountyar.gov/plugins/show_image.php?id=1854"


def _county_page(seen: list[str]):
    roster = _gz("pope_jp_roster.html.gz")
    page = _gz("pope_meetings_agendas.html.gz")
    agenda = (FIX / "pope_agenda_a1853.txt").read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        html = {"content-type": "text/html"}
        if url == ingest.POPE_ROSTER:
            return httpx.Response(200, content=roster, headers=html)
        if url == ingest.POPE_CALENDAR:
            return httpx.Response(200, content=b"<html><body></body></html>", headers=html)
        if url == ingest.POPE_MEETINGS_AGENDAS:
            return httpx.Response(200, content=page, headers=html)
        if url == OCT_AGENDA:
            return httpx.Response(200, content=agenda, headers={"content-type": "application/pdf"})
        raise httpx.ConnectError("connection refused", request=request)

    return httpx.MockTransport(handler)


async def _run_page(seen: list[str]) -> None:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with (
        async_sessionmaker(engine, expire_on_commit=False)() as db,
        httpx.AsyncClient(transport=_county_page(seen)) as client,
    ):
        bodies = await ingest.ensure_registry(db)
        ctx = ingest.Ctx(db=db, client=client, use_ocr=False, bodies=bodies)
        await ingest.checked(ctx, "pope", lambda: ingest.run_pope(ctx))
    await engine.dispose()


def test_meetings_agendas_page_parses_the_october_meeting():
    posts = pope.parse_meetings_agendas(
        _gz("pope_meetings_agendas.html.gz").decode(), ingest.POPE_BASE
    )
    # The special-meeting slot has no date and the committee, workshop and
    # budget-hearing sections are not quorum court meetings.
    assert [(p.meeting_date, p.title, p.agenda_urls) for p in posts] == [
        (date(2026, 10, 1), "QUORUM COURT MEETING OCTOBER 1 2026 @ 5:30 PM", [OCT_AGENDA])
    ]
    assert posts[0].start_time.isoformat() == "17:30:00"


def test_meeting_missed_by_the_listing_comes_from_the_meetings_page(journals):
    seen: list[str] = []
    asyncio.run(_run_page(seen))
    snap = asyncio.run(_snapshot())
    m = snap["meetings"]["agenda:2026-10-01"]
    assert m.meeting_date == date(2026, 10, 1)
    assert m.title_as_posted == "QUORUM COURT MEETING OCTOBER 1 2026 @ 5:30 PM"
    assert m.time_known and m.starts_at == datetime(2026, 10, 1, 17, 30, tzinfo=CHICAGO)
    assert m.agenda_source_id == snap["sources"][OCT_AGENDA].id
    assert {i for k, i in snap["items"] if k == "agenda:2026-10-01"}
    assert seen.count(OCT_AGENDA) == 1

    # A later run finds the row and reads neither the agenda nor a duplicate.
    seen.clear()
    asyncio.run(_run_page(seen))
    again = asyncio.run(_snapshot())
    assert ingest.POPE_MEETINGS_AGENDAS in seen and OCT_AGENDA not in seen
    assert [k for k, v in again["meetings"].items() if v.meeting_date == date(2026, 10, 1)] == [
        "agenda:2026-10-01"
    ]

    # Its journal, when the clerk sends it, lands on the same row.
    async def journal_target() -> str | None:
        engine = create_async_engine(TEST_DB_URL, future=True)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            bodies = await ingest.ensure_registry(db)
            ctx = ingest.Ctx(db=db, client=None, use_ocr=False, bodies=bodies)
            m = await ingest.pope_meeting_for(
                ctx, bodies["pope-quorum-court"], date(2026, 10, 1), "regular", None
            )
            key = m.external_key if m else None
        await engine.dispose()
        return key

    assert asyncio.run(journal_target()) == "agenda:2026-10-01"


def test_calendar_entry_takes_over_a_meetings_page_meeting(journals):
    asyncio.run(_run_page([]))
    before = asyncio.run(_snapshot())

    async def merge() -> None:
        engine = create_async_engine(TEST_DB_URL, future=True)
        async with (
            async_sessionmaker(engine, expire_on_commit=False)() as db,
            httpx.AsyncClient(transport=_county(False)) as client,
        ):
            bodies = await ingest.ensure_registry(db)
            ctx = ingest.Ctx(db=db, client=client, use_ocr=False, bodies=bodies)
            entry = pope.PopeCalendarEntry(
                calendar_id=4400,
                meeting_date=date(2026, 10, 1),
                title="QUORUM COURT MEETING 5:30 PM",
                start_time=None,
                agenda_urls=[],
            )
            await ingest.store_pope_meeting(
                ctx,
                bodies["pope-quorum-court"],
                entry,
                "https://www.popecountyar.gov/calendar-view?id=4400",
                "<html></html>",
                [],
            )
        await engine.dispose()

    asyncio.run(merge())
    snap = asyncio.run(_snapshot())
    assert "agenda:2026-10-01" not in snap["meetings"]
    assert snap["meetings"]["4400"].id == before["meetings"]["agenda:2026-10-01"].id
    assert {i for k, i in snap["items"] if k == "4400"} == {
        i for k, i in before["items"] if k == "agenda:2026-10-01"
    }

    # The meetings page still lists it; the calendar row is the record now.
    asyncio.run(_run_page([]))
    after = asyncio.run(_snapshot())
    assert [k for k, v in after["meetings"].items() if v.meeting_date == date(2026, 10, 1)] == [
        "4400"
    ]
