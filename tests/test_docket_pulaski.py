"""Pulaski County Quorum Court: OCR text parsers and the "pulaski-qc" step.

The "PDFs" are the production OCR text (docket/ocr.py) of real scans from the
county's Laserfiche portal, fetched 2026-10-20, with the PDF text reader
stubbed to hand that text back. The folder listings are the portal's real
JSON cut down to those documents, one committee entry and one 2024 entry.
"""

from __future__ import annotations

import asyncio
import gzip
import json
from datetime import UTC, date, datetime, time
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.docket import ingest, ingest_littlerock, store
from legtrack_platform.docket.collectors import pulaski
from legtrack_platform.docket.models import (
    LocalAgendaItem,
    LocalBody,
    LocalMeeting,
    LocalMember,
    LocalOutcome,
    LocalRollCallVote,
    LocalSourceDocument,
)

from .conftest import TEST_DB_URL

FIX = Path(__file__).parent / "fixtures" / "docket"
_LOCAL_TABLES = (
    "local_roll_call_votes, local_outcomes, local_agenda_items, local_meetings,"
    " local_members, local_zip_coverage, local_boundaries, local_bodies,"
    " local_jurisdictions, local_change_log, local_source_documents"
)
DOCS = (60261, 60259, 58978, 42451, 59170, 58996, 42864, 19123, 41234)


def _gz(name: str) -> bytes:
    return gzip.decompress((FIX / name).read_bytes())


def _doc(entry_id: int) -> pulaski.QcDoc:
    return pulaski.parse_document(_gz(f"pulaski_{entry_id}.txt.gz").decode())


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------


def test_listing_keeps_full_court_documents():
    entries = pulaski.parse_listing(json.loads(_gz("pulaski_folder_35.json.gz")), 35)
    court = [e for e in entries if pulaski.is_court_meeting(e)]
    assert {e.entry_id for e in court if (e.year or 0) >= 2025} == {
        60259,
        58978,
        42451,
        59170,
        42864,
    }
    assert any(not pulaski.is_court_meeting(e) for e in entries)
    aug = next(e for e in entries if e.entry_id == 60259)
    assert (aug.kind, aug.year) == ("REGULAR MEETING", 2026)
    assert aug.modified == datetime(2026, 9, 29, 19, 28, 4, tzinfo=UTC)
    assert pulaski.file_url(60259) == (
        "https://portal.laserfiche.com/Portal/ElectronicFile.aspx?docid=60259&repo=r-67d81273"
    )


def test_roster_and_schedule():
    schedule, jps = pulaski.parse_roster(_gz("pulaski_quorum_court.html.gz").decode())
    assert schedule.startswith("The Pulaski County Quorum Court meets regularly on the second")
    assert [d for _, d in jps] == list(range(1, 16))
    assert dict((d, n) for n, d in jps)[10] == "Patricia Young-Baker"


def test_minutes_outcomes_and_named_votes():
    doc = _doc(60259)
    assert (doc.meeting_date, doc.start_time, doc.kind) == (
        date(2026, 8, 25),
        time(18, 0),
        "regular",
    )
    assert doc.location_text == "Pulaski County Administration Building, Room 410"
    assert doc.video_url == "https://pulaskicountyar.new.swagit.com/videos/399058"
    by = {qi.item.number: qi for qi in doc.items}
    assert len(by) == 9
    oc = by["26-I-57"].outcome
    assert (oc.status, oc.label, oc.vote_kind) == ("passed", "Passed 12-0", "named")
    assert (oc.yes, oc.no, oc.abstain, oc.absent) == (12, 0, 1, 1)
    assert ("Ward", "abstain") in oc.roll and ("Young-Baker", "absent") in oc.roll
    assert by["26-I-57"].item.sponsor == "Justice Curry"
    assert by["26-I-60"].outcome.label == "Passed as amended 9-4"
    assert (by["26-I-61"].outcome.status, by["26-I-61"].outcome.label) == ("failed", "Failed 0-10")
    assert by["26-I-64"].outcome.status == "withdrawn"
    assert (by["26-I-56"].outcome.status, by["26-I-56"].outcome.label) == (
        "see_source",
        "Read for the first time",
    )
    # An item taken up after suspending the rules keeps its own id.
    assert by["26-I-63"].item.section == "Resolutions"


def test_present_counts_as_abstain_and_wrapped_sponsors():
    by = {qi.item.number: qi for qi in _doc(42451).items}
    oc = by["25-I-58"].outcome
    assert (oc.label, oc.yes, oc.no, oc.abstain) == ("Passed 14-0", 14, 0, 1)
    assert by["25-I-52"].item.sponsor.endswith("McCoy, Medlock, Stowers")


def test_agenda_items_and_amended_ids():
    doc = _doc(60261)
    assert doc.meeting_date == date(2026, 9, 22)
    assert [(qi.item.item_key, qi.item.number) for qi in doc.items] == [
        ("item:26-I-56", "26-I-56A"),
        ("item:26-I-65", "26-I-65"),
        ("item:26-I-66", "26-I-66A"),
    ]
    assert all(qi.outcome is None for qi in doc.items)


def test_merge_agenda_with_minutes():
    merged = pulaski.merge(_doc(58996), _doc(59170))
    assert [(qi.item.number, qi.outcome.label) for qi in merged] == [("26-I-20", "Passed 15-0")]
    org = pulaski.merge(_doc(19123), _doc(42864))
    assert [(qi.item.number, qi.outcome.label) for qi in org] == [("25-I-01", "Passed 15-0")]
    assert _doc(42864).kind == "organizational"


# ---------------------------------------------------------------------------
# Step
# ---------------------------------------------------------------------------


async def _no_sleep(_seconds: float) -> None:
    return None


async def _truncate() -> None:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.execute(text(f"truncate {_LOCAL_TABLES} cascade"))
    await engine.dispose()


@pytest.fixture
def county(monkeypatch):
    monkeypatch.setattr(ingest_littlerock, "PULASKI_DELAY_SECONDS", 0)
    monkeypatch.setattr(store, "_sleep", _no_sleep)
    monkeypatch.setattr(ingest.ocr, "pdf_text", lambda content: content.decode())
    monkeypatch.setattr(ingest.ocr, "has_text_layer", lambda t: bool(t))
    asyncio.run(_truncate())
    yield monkeypatch
    asyncio.run(_truncate())


def _portal(seen: list[str]):
    files = {pulaski.file_url(i): _gz(f"pulaski_{i}.txt.gz") for i in DOCS}
    listings = {
        34: _gz("pulaski_folder_34.json.gz"),
        35: _gz("pulaski_folder_35.json.gz"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        if url == ingest_littlerock.PULASKI_QC_PAGE:
            return httpx.Response(200, content=_gz("pulaski_quorum_court.html.gz"))
        if url.endswith("Welcome.aspx?repo=r-67d81273"):
            return httpx.Response(200, content=b"<html></html>")
        if url.endswith("GetFolderListing2"):
            body = json.loads(request.content)
            if body["start"] > 0:
                return httpx.Response(200, json={"data": {"results": []}})
            return httpx.Response(200, content=listings[body["folderId"]])
        if url in files:
            return httpx.Response(
                200, content=files[url], headers={"content-type": "application/pdf"}
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


async def _run(seen: list[str]) -> tuple[dict[str, int], LocalBody]:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with (
        async_sessionmaker(engine, expire_on_commit=False)() as db,
        httpx.AsyncClient(transport=_portal(seen)) as client,
    ):
        bodies = await ingest.ensure_registry(db)
        ctx = ingest.Ctx(db=db, client=client, use_ocr=False, bodies=bodies)
        await ingest.checked(ctx, "pulaski-qc", lambda: ingest_littlerock.run_pulaski(ctx))
        body = bodies["pulaski-quorum-court"]
        await db.refresh(body)
    await engine.dispose()
    return ctx.stats, body


async def _snapshot() -> dict:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with async_sessionmaker(engine)() as db:
        meetings = {m.external_key: m for m in (await db.execute(select(LocalMeeting))).scalars()}
        items = (
            await db.execute(
                select(LocalMeeting.external_key, LocalAgendaItem).join(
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
        members = (await db.execute(select(LocalMember))).scalars().all()
        sources = {s.url: s for s in (await db.execute(select(LocalSourceDocument))).scalars()}
    await engine.dispose()
    return {
        "meetings": meetings,
        "items": items,
        "outcomes": {(k, i): o for k, i, o in outcomes},
        "votes": votes,
        "members": members,
        "sources": sources,
    }


def test_step_stores_meetings_outcomes_and_votes(county):
    county.setattr(ingest_littlerock, "PULASKI_OCR_PER_RUN", len(DOCS))
    stats, body = asyncio.run(_run([]))
    assert body.check_status == "ok", body.check_note
    assert body.seat_count == 15
    assert body.schedule_text.startswith("The Pulaski County Quorum Court meets regularly")
    assert stats["members_pulaski-quorum-court"] == 15
    assert "pulaski_deferred" not in stats
    snap = asyncio.run(_snapshot())

    assert set(snap["meetings"]) == {
        "2026-09-22",
        "2026-08-25",
        "2026-01-30",
        "2025-10-28",
        "2025-08-26",
        "2026-04-06-special",
        "2025-01-07-organizational",
    }
    aug = snap["meetings"]["2026-08-25"]
    assert aug.title_as_posted == "Quorum Court Regular Meeting"
    assert aug.status == "held"
    assert aug.agenda_source_id is None and aug.minutes_source_id is not None
    assert aug.location["name"] == "Pulaski County Administration Building, Room 410"
    assert aug.video["provider"] == "swagit"
    assert aug.video["url"] == "https://pulaskicountyar.new.swagit.com/videos/399058"
    assert aug.video["transcript_status"] == "unavailable"
    sept = snap["meetings"]["2026-09-22"]
    assert sept.status is None and sept.minutes_source_id is None
    org = snap["meetings"]["2025-01-07-organizational"]
    assert org.title_as_posted == "Quorum Court Organizational Meeting"
    assert org.agenda_source_id and org.minutes_source_id
    special = snap["meetings"]["2026-04-06-special"]
    assert special.title_as_posted == "Quorum Court Special Meeting"
    assert special.agenda_source_id and special.minutes_source_id

    src = snap["sources"][pulaski.file_url(60259)]
    assert (src.kind, src.publisher) == ("minutes", "Pulaski County")
    assert src.published_at == datetime(2026, 9, 29, 19, 27, 45, tzinfo=UTC)
    assert src.file_created_at is None

    # Every stored outcome is the parser's reading of the minutes.
    for entry_id in (60259, 42451, 58978):
        doc = _doc(entry_id)
        key = doc.meeting_date.isoformat()
        for qi in doc.items:
            got = snap["outcomes"].get((key, qi.item.item_key))
            if qi.outcome is None:
                assert got is None
                continue
            assert (got.status, got.label, got.yes, got.no, got.decided_on) == (
                qi.outcome.status,
                qi.outcome.label,
                qi.outcome.yes,
                qi.outcome.no,
                doc.meeting_date,
            )
            roll = sorted(
                (v.name, v.position)
                for k, i, v in snap["votes"]
                if (k, i) == (key, qi.item.item_key)
            )
            want = (
                sorted(qi.outcome.roll or []) if qi.outcome.status in ("passed", "failed") else []
            )
            assert roll == want
    # Agenda-only meetings have items and no outcomes.
    assert not any(k == "2026-09-22" for k, _ in snap["outcomes"])
    assert len([1 for k, _ in snap["items"] if k == "2026-09-22"]) == 3

    # Current justices link to the roster; a former justice keeps the name only.
    by_name = {v.name: v.member_id for _, _, v in snap["votes"]}
    assert by_name["Young-Baker"] is not None
    assert by_name["Stowers"] is None


def test_ocr_budget_defers_documents_to_the_next_run(county):
    county.setattr(ingest_littlerock, "PULASKI_OCR_PER_RUN", 4)
    seen: list[str] = []
    stats, body = asyncio.run(_run(seen))
    assert body.check_status == "ok"
    assert len([u for u in seen if "ElectronicFile" in u]) == 4
    assert stats["pulaski_deferred"] == 5
    seen.clear()
    stats, _ = asyncio.run(_run(seen))
    assert len([u for u in seen if "ElectronicFile" in u]) == 4
    seen.clear()
    asyncio.run(_run(seen))
    assert len([u for u in seen if "ElectronicFile" in u]) == 1
    seen.clear()
    # Everything is stored now; an unchanged listing downloads nothing.
    stats, _ = asyncio.run(_run(seen))
    assert not [u for u in seen if "ElectronicFile" in u]
    assert stats.get("pulaski_deferred", 0) == 0
    assert len(asyncio.run(_snapshot())["meetings"]) == 7
