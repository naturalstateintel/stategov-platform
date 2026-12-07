"""Blytheville and Osceola city councils (Mississippi County).

Parser tests read real documents saved from each city's site on 2026-10-20
(tests/fixtures/docket/blytheville_* and osceola_*). Packet and agenda PDFs are
stored as their extracted text, which the store tests serve in place of the
PDF with the PDF text reader patched to decode it. The two .docx files are the
real Word files.
"""

from __future__ import annotations

import asyncio
import gzip
from datetime import date, time
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.docket import ingest, mscouncils, store
from legtrack_platform.docket.collectors import blytheville, osceola
from legtrack_platform.docket.models import (
    LocalAgendaItem,
    LocalBody,
    LocalMeeting,
    LocalMember,
    LocalOutcome,
    LocalSourceDocument,
)

from .conftest import TEST_DB_URL

FIX = Path(__file__).parent / "fixtures" / "docket"
_LOCAL_TABLES = (
    "local_roll_call_votes, local_outcomes, local_agenda_items, local_meetings,"
    " local_members, local_zip_coverage, local_boundaries, local_bodies,"
    " local_jurisdictions, local_change_log, local_source_documents"
)

BLY_DOCS = (
    "https://cityofblytheville.gov/storage/cms/theme-modules/blythville_agenda-items/documents"
)
BLY_FILES = "https://cityofblytheville.gov/assets/blythville/images/assets/files/agendas"
OSC_UPLOADS = "https://osceolaar.org/wp-content/uploads/2026/02"


def _gz(name: str) -> bytes:
    return gzip.decompress((FIX / name).read_bytes())


def _text(name: str) -> str:
    return _gz(name).decode()


# ---------------------------------------------------------------------------
# Blytheville parsers
# ---------------------------------------------------------------------------


def test_blytheville_list_keeps_council_rows_from_2025():
    rows = blytheville.parse_list(_text("blytheville_agendas_minutes.html.gz"), 2025)
    # The finance committee row and the 2024 council row are left out.
    assert len(rows) == 5
    by_url = {r.url: r for r in rows}
    docx = by_url[f"{BLY_DOCS}/tCdRkMqWDnpgWiQtjAmQlnQIrDYeC567DojgQ6ny.docx"]
    assert (docx.row_date, docx.posted, docx.is_minutes) == (
        date(2026, 10, 20),
        date(2026, 10, 16),
        False,
    )
    mins = by_url[f"{BLY_FILES}/_12162025-271.pdf"]
    assert (mins.title, mins.row_date, mins.is_minutes) == (
        "Reg CC Meeting Minutes 12/16/2025",
        date(2025, 12, 16),
        True,
    )


def test_blytheville_roster_gives_two_aldermen_per_ward():
    people = blytheville.parse_roster(_text("blytheville_city_council.html.gz"))
    assert [(p.full_name, p.seat_number, p.position) for p in people] == [
        ("Linda Moore", "1", "1"),
        ("Jacquin Benson, Jr.", "1", "2"),
        ("Barbara McAdoo", "2", "1"),
        ("Matt Perrin", "2", "2"),
        ("Ray Jones", "3", "1"),
        ("Shirley Marshall", "3", "2"),
    ]


def test_blytheville_pdf_agenda():
    a = blytheville.parse_agenda(_text("blytheville_agenda_2025-12-16.txt.gz"))
    assert (a.meeting_date, a.start_time, a.special) == (date(2025, 12, 16), time(17), False)
    assert (a.title, a.location) == ("Regular City Council Meeting", "Ritz Civic Center")
    assert [i.item_key for i in a.items] == [
        "minutes",
        "financial-reports",
        *[f"item-{n}" for n in range(1, 7)],
    ]
    assert [i.section for i in a.items[2:4]] == ["Old Business", "Old Business"]
    assert a.items[4].section == "New Business"
    assert a.items[7].title == (
        "RESOLUTION: THE ADOPTION OF A BUDGET FOR THE CITY OF BLYTHEVILLE FOR 2026"
    )


def test_blytheville_docx_agenda():
    raw = blytheville.docx_text(_gz("blytheville_agenda_2026-10-20.docx.gz"))
    assert "October 20, 2026" in raw
    a = blytheville.parse_agenda(raw)
    assert (a.meeting_date, a.start_time) == (date(2026, 10, 20), time(17))
    assert len(a.items) == 12
    assert a.items[-1].title == (
        "RESOLUTION: VACATING A CONDEMNATION OF PROPERTY WITHIN THE CITY OF BLYTHEVILLE"
    )


def test_blytheville_minutes_give_counts_and_the_tie_break():
    m = blytheville.parse_minutes(_text("blytheville_minutes_2025-12-16.txt.gz"))
    assert m.meeting_date == date(2025, 12, 16)
    assert m.absent == []
    assert [i.item_key for i in m.items] == [
        "minutes",
        "financial-reports",
        "ordinance-2090",
        "ordinance-2091",
        "ordinance-2092",
        "resolution-64",
        "resolution-65",
        "resolution-66",
        "resolution-67",
    ]
    tie = m.outcomes["ordinance-2090"]
    assert (tie.status, tie.label, tie.vote_kind, tie.yes, tie.no) == (
        "passed",
        "Passed on the Mayor's tie-breaking vote",
        "tally",
        3,
        3,
    )
    assert tie.as_written.startswith("Perrin made the motion, seconded by McAdoo-Brothers")
    # Counts only: no member's position is recorded.
    assert all(not oc.roll for oc in m.outcomes.values())
    plain = m.outcomes["resolution-64"]
    assert (plain.label, plain.yes, plain.no) == ("Passed", 6, 0)


def test_blytheville_docx_minutes_name_the_absent_member_and_a_reading():
    m = blytheville.parse_minutes(
        blytheville.docx_text(_gz("blytheville_minutes_2026-08-18.docx.gz"))
    )
    assert m.meeting_date == date(2026, 8, 18)
    assert m.absent == ["Jacquin Benson, Jr."]
    reading = m.outcomes["ordinance-unnumbered-1"]
    assert (reading.status, reading.label, reading.yes, reading.no, reading.absent) == (
        "see_source",
        "Read for the second time",
        3,
        2,
        1,
    )
    assert m.outcomes["ordinance-2116"].label == "Passed"


def test_blytheville_minutes_match_the_agenda():
    a = blytheville.parse_agenda(_text("blytheville_agenda_2025-12-16.txt.gz"))
    m = blytheville.parse_minutes(_text("blytheville_minutes_2025-12-16.txt.gz"))
    assert blytheville.match_minutes(a.items, m.items) == {
        "minutes": "minutes",
        "financial-reports": "financial-reports",
        "ordinance-2090": "item-1",
        "ordinance-2091": "item-2",
        "ordinance-2092": "item-3",
        "resolution-64": "item-4",
        "resolution-65": "item-5",
        "resolution-66": "item-6",
    }


# ---------------------------------------------------------------------------
# Osceola parsers
# ---------------------------------------------------------------------------


def test_osceola_links_skip_download_buttons():
    links = osceola.parse_links(_text("osceola_2026_public_documents.html.gz"))
    assert [(x.url.rsplit("/", 1)[1], x.label) for x in links] == [
        ("08_2026-Council-Packet-1.pdf", "08_2026 Council Packet"),
        ("08_2026-Public-Hearing.pdf", "08_2026 Public Hearing"),
        ("09_2026.pdf", "09_2026"),
        ("oct.pdf", "oct"),
    ]


def test_osceola_packet_agenda_and_prior_minutes():
    agenda, minutes = osceola.parse_packet(_text("osceola_packet_2026-08.txt.gz"))
    assert (agenda.meeting_date, agenda.start_time, agenda.special) == (
        date(2026, 8, 17),
        time(17),
        False,
    )
    assert agenda.location_address == osceola.LOCATION_ADDRESS
    assert [(i.item_key, i.kind) for i in agenda.items[:3]] == [
        ("public-hearing", "public_hearing"),
        ("minutes", "procedural"),
        ("item-A", "action"),
    ]
    b = agenda.items[3]
    assert (b.title, b.sponsor) == ("Ordinance: Alcohol by the drink", "David Burnett")
    assert agenda.items[-1].kind == "info"

    [m] = minutes
    assert (m.meeting_date, m.absent, m.adjourned) == (date(2026, 7, 20), ["Tyler Dunegan"], True)
    talk = m.outcomes["ordinance-unnumbered-1"]
    assert (talk.status, talk.label) == ("see_source", "Discussed, no vote")
    ok = m.outcomes["resolution-2026-30"]
    assert (ok.status, ok.label, ok.vote_kind, ok.yes, ok.no) == (
        "passed",
        "Passed unanimously",
        "unanimous",
        None,
        None,
    )
    assert ok.as_written.startswith("Motion was made by Sandra Brand and seconded by Joe Guy")


def test_osceola_ocr_minutes_tie_break_and_tabling():
    agenda, [m] = osceola.parse_packet(_text("osceola_packet_2026-10.txt.gz"))
    assert agenda.meeting_date == date(2026, 10, 19)
    assert len(agenda.items) == 11
    assert m.meeting_date == date(2026, 9, 21)
    assert m.absent == ["Linda Watson", "Tyler Dunegan"]
    tie = m.outcomes["resolution-2026-39"]
    assert (tie.label, tie.vote_kind) == ("Passed on the Mayor's tie-breaking vote", "voice")
    assert m.outcomes["ordinance-unnumbered-1"].status == "postponed"

    sept, _ = osceola.parse_packet(_text("osceola_packet_2026-09.txt.gz"))
    assert osceola.match(sept.items, m.items) == {
        "ordinance-unnumbered-1": "item-C",
        "resolution-2026-37": "item-D",
        "resolution-2026-38": "item-E",
        "resolution-2026-39": "item-F",
        "resolution-2026-41": "item-G",
    }


def test_osceola_agenda_year_typo_is_corrected():
    # The January 2026 packet heads its agenda "January 20, 2025".
    agenda, [m] = osceola.parse_packet(_text("osceola_packet_2026-01.txt.gz"))
    assert agenda.meeting_date == date(2026, 1, 20)
    assert m.meeting_date == date(2025, 12, 15)
    # An ordinance number given inside a resolution's paragraph keeps its kind.
    assert m.items[5].item_key == "ordinance-2025-07"
    assert m.items[5].title == "Ordinance 2025-07"


def test_osceola_read_enough_waits_for_every_minutes_set():
    assert osceola.read_enough(_text("osceola_packet_2026-08.txt.gz"))
    # This agenda approves two meetings' minutes; the text stops after one.
    assert not osceola.read_enough(_text("osceola_packet_2026-04.txt.gz"))
    assert not osceola.read_enough(_text("osceola_public_hearing_2026-08.txt.gz"))


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


async def _no_sleep(_seconds: float) -> None:
    return None


async def _truncate() -> None:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.execute(text(f"truncate {_LOCAL_TABLES} cascade"))
    await engine.dispose()


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(mscouncils, "MSCO_DELAY_SECONDS", 0)
    monkeypatch.setattr(store, "_sleep", _no_sleep)
    monkeypatch.setattr(ingest.ocr, "pdf_text", lambda content, last_page=None: content.decode())
    asyncio.run(_truncate())
    yield
    asyncio.run(_truncate())


BLY_SITE = {
    mscouncils.BLY_ROSTER: ("blytheville_city_council.html.gz", "text/html"),
    mscouncils.BLY_LIST: ("blytheville_agendas_minutes.html.gz", "text/html"),
    f"{BLY_FILES}/_12162025-266.pdf": ("blytheville_agenda_2025-12-16.txt.gz", "application/pdf"),
    f"{BLY_FILES}/_12162025-271.pdf": (
        "blytheville_minutes_2025-12-16.txt.gz",
        "application/pdf",
    ),
    f"{BLY_DOCS}/kAPeI9audj9Yk64Ih9qENROrM9JgQSMmWK6fwcX3.pdf": (
        "blytheville_agenda_2026-09-14.txt.gz",
        "application/pdf",
    ),
    f"{BLY_DOCS}/tCdRkMqWDnpgWiQtjAmQlnQIrDYeC567DojgQ6ny.docx": (
        "blytheville_agenda_2026-10-20.docx.gz",
        "application/octet-stream",
    ),
    f"{BLY_DOCS}/YiZQJvsj3dEoS9WUfRROBRaX8dqsWOIQGNOVjsRv.docx": (
        "blytheville_minutes_2026-08-18.docx.gz",
        "application/octet-stream",
    ),
}

OSC_SITE = {
    f"{mscouncils.OSC_BASE}/2026-public-documents": (
        "osceola_2026_public_documents.html.gz",
        "text/html",
    ),
    f"{OSC_UPLOADS}/08_2026-Council-Packet-1.pdf": (
        "osceola_packet_2026-08.txt.gz",
        "application/pdf",
    ),
    f"{OSC_UPLOADS}/08_2026-Public-Hearing.pdf": (
        "osceola_public_hearing_2026-08.txt.gz",
        "application/pdf",
    ),
    f"{OSC_UPLOADS}/09_2026.pdf": ("osceola_packet_2026-09.txt.gz", "application/pdf"),
    f"{OSC_UPLOADS}/oct.pdf": ("osceola_packet_2026-10.txt.gz", "application/pdf"),
}


def _site(pages: dict[str, tuple[str, str]], hits: list[str]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url in pages:
            hits.append(url)
            name, ctype = pages[url]
            return httpx.Response(200, content=_gz(name), headers={"content-type": ctype})
        # The geocoder and any page the city has not made yet.
        if "geocod" in url:
            return httpx.Response(503, text="offline in tests")
        return httpx.Response(404, text="not found")

    return httpx.MockTransport(handler)


async def _run(step: str, pages: dict, hits: list[str]) -> tuple[dict[str, int], LocalBody]:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with (
        async_sessionmaker(engine, expire_on_commit=False)() as db,
        httpx.AsyncClient(transport=_site(pages, hits)) as client,
    ):
        bodies = await ingest.ensure_registry(db)
        ctx = ingest.Ctx(db=db, client=client, use_ocr=False, bodies=bodies)
        run = (
            mscouncils.run_blytheville if step == "blytheville-council" else mscouncils.run_osceola
        )
        await ingest.checked(ctx, step, lambda: run(ctx))
        body = bodies[ingest.STEP_BODY[step]]
        await db.refresh(body)
    await engine.dispose()
    return ctx.stats, body


async def _snapshot(slug: str) -> dict:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with async_sessionmaker(engine)() as db:
        body_id = (
            await db.execute(select(LocalBody.id).where(LocalBody.slug == slug))
        ).scalar_one()
        meetings = {
            m.external_key: m
            for m in (
                await db.execute(select(LocalMeeting).where(LocalMeeting.body_id == body_id))
            ).scalars()
        }
        items = (
            await db.execute(
                select(LocalMeeting.external_key, LocalAgendaItem)
                .join(LocalAgendaItem, LocalAgendaItem.meeting_id == LocalMeeting.id)
                .where(LocalMeeting.body_id == body_id)
            )
        ).all()
        outcomes = (
            await db.execute(
                select(LocalMeeting.external_key, LocalAgendaItem.item_key, LocalOutcome)
                .join(LocalAgendaItem, LocalAgendaItem.meeting_id == LocalMeeting.id)
                .join(LocalOutcome, LocalOutcome.item_id == LocalAgendaItem.id)
                .where(LocalMeeting.body_id == body_id)
            )
        ).all()
        members = (
            (await db.execute(select(LocalMember).where(LocalMember.body_id == body_id)))
            .scalars()
            .all()
        )
        sources = {s.url: s for s in (await db.execute(select(LocalSourceDocument))).scalars()}
    await engine.dispose()
    return {
        "meetings": meetings,
        "items": {(k, i.item_key): i for k, i in items},
        "outcomes": {(k, i): row for k, i, row in outcomes},
        "members": members,
        "sources": sources,
    }


def test_blytheville_stores_agendas_minutes_and_the_ward_roster(quiet):
    hits: list[str] = []
    _, body = asyncio.run(_run("blytheville-council", BLY_SITE, hits))
    assert body.check_status == "ok"
    snap = asyncio.run(_snapshot("blytheville-city-council"))

    assert sorted((m.full_name, m.seat_kind, m.seat_number) for m in snap["members"]) == sorted(
        [
            ("Linda Moore", "ward", "1"),
            ("Jacquin Benson, Jr.", "ward", "1"),
            ("Barbara McAdoo", "ward", "2"),
            ("Matt Perrin", "ward", "2"),
            ("Ray Jones", "ward", "3"),
            ("Shirley Marshall", "ward", "3"),
        ]
    )
    assert body.seat_count == 6

    assert set(snap["meetings"]) == {"2025-12-16", "2026-08-18", "2026-09-14", "2026-10-20"}
    dec = snap["meetings"]["2025-12-16"]
    assert dec.status == "held"
    assert dec.location["name"] == "Ritz Civic Center"
    assert dec.agenda_source_id == snap["sources"][f"{BLY_FILES}/_12162025-266.pdf"].id
    assert dec.minutes_source_id == snap["sources"][f"{BLY_FILES}/_12162025-271.pdf"].id
    assert snap["meetings"]["2026-10-20"].status != "held"

    # The minutes' resolution 67 was not on the agenda; it is stored after it.
    dec_items = sorted(
        (i.ordinal, key) for (k, key), i in snap["items"].items() if k == "2025-12-16"
    )
    assert [key for _, key in dec_items][-1] == "resolution-67"
    tie = snap["outcomes"][("2025-12-16", "item-1")]
    assert (tie.label, tie.yes, tie.no, tie.source_kind, tie.decided_on) == (
        "Passed on the Mayor's tie-breaking vote",
        3,
        3,
        "minutes",
        date(2025, 12, 16),
    )
    assert snap["outcomes"][("2025-12-16", "resolution-67")].label == "Passed"

    # Minutes without a posted agenda still give a meeting with its decisions.
    aug = snap["meetings"]["2026-08-18"]
    assert (aug.status, aug.title_as_posted) == ("held", "Regular City Council Meeting")
    assert snap["outcomes"][("2026-08-18", "ordinance-2116")].yes == 5

    docx = snap["sources"][f"{BLY_DOCS}/tCdRkMqWDnpgWiQtjAmQlnQIrDYeC567DojgQ6ny.docx"]
    assert (docx.kind, docx.publisher, docx.text_method) == (
        "agenda",
        "City of Blytheville",
        "docx",
    )
    assert "October 20, 2026" in docx.text

    # A second run reads the stored text instead of downloading each file again.
    hits.clear()
    asyncio.run(_run("blytheville-council", BLY_SITE, hits))
    assert sorted(hits) == sorted([mscouncils.BLY_ROSTER, mscouncils.BLY_LIST])
    assert set(asyncio.run(_snapshot("blytheville-city-council"))["outcomes"]) == set(
        snap["outcomes"]
    )


def test_osceola_stores_packets_with_outcomes_from_the_next_packet(quiet):
    hits: list[str] = []
    # The 2025 page answers 404 here; the run goes on without it.
    _, body = asyncio.run(_run("osceola-council", OSC_SITE, hits))
    assert body.check_status == "ok"
    snap = asyncio.run(_snapshot("osceola-city-council"))

    assert set(snap["meetings"]) == {"2026-07-20", "2026-08-17", "2026-09-21", "2026-10-19"}
    sept = snap["meetings"]["2026-09-21"]
    assert sept.status == "held"
    assert sept.location["address"].startswith("303 W. Hale Avenue")
    assert sept.agenda_source_id == snap["sources"][f"{OSC_UPLOADS}/09_2026.pdf"].id
    assert sept.minutes_source_id == snap["sources"][f"{OSC_UPLOADS}/oct.pdf"].id

    tie = snap["outcomes"][("2026-09-21", "item-F")]
    assert (tie.label, tie.vote_kind, tie.yes, tie.no) == (
        "Passed on the Mayor's tie-breaking vote",
        "voice",
        None,
        None,
    )
    assert snap["outcomes"][("2026-09-21", "item-C")].status == "postponed"

    # The latest meeting's minutes are not posted until next month's packet.
    oct_ = snap["meetings"]["2026-10-19"]
    assert oct_.status != "held"
    assert not [k for k in snap["outcomes"] if k[0] == "2026-10-19"]
    assert snap["items"][("2026-10-19", "item-B")].sponsor_as_written == "Mayor"

    # July has minutes only (its packet is not among these), so its items come from them.
    assert snap["outcomes"][("2026-07-20", "resolution-2026-30")].label == "Passed unanimously"
    assert not snap["members"]

    packet = snap["sources"][f"{OSC_UPLOADS}/08_2026-Council-Packet-1.pdf"]
    assert (packet.kind, packet.publisher, packet.text_method) == (
        "agenda_packet",
        "City of Osceola",
        "pdf_text",
    )
