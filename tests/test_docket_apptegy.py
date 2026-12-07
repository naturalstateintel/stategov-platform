"""School boards on Apptegy (Thrillshare): parsers, then the step end to end.

Fixtures (tests/fixtures/docket/apptegy_*) were fetched from the districts'
Thrillshare sites and content API in October 2026. Text fixtures are the
ingester's own reading of the posted PDFs: pdftotext for Armorel, Gosnell and
the Lake Hamilton agenda and 2025 minutes, tesseract OCR (ocr.ocr_pdf) for the
scanned Osceola and Manila documents and Lake Hamilton's 2026 minutes, OCR
slips included. The roster pages are excerpts holding the
page's text blocks as served; the folder listings are the API's JSON.
"""

from __future__ import annotations

import asyncio
import gzip
import json
from datetime import date, time
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.docket import ingest, store
from legtrack_platform.docket.collectors import apptegy
from legtrack_platform.docket.models import (
    LocalAgendaItem,
    LocalBody,
    LocalMeeting,
    LocalMember,
    LocalOutcome,
    LocalRollCallVote,
)

from .conftest import TEST_DB_URL

FIX = Path(__file__).parent / "fixtures" / "docket"
ARMOREL = ["Scott Jowers", "Jeff Hollingsead", "Jeff Hopper", "Eldon Carter", "Tammy Winstead"]
_LOCAL_TABLES = (
    "local_roll_call_votes, local_outcomes, local_agenda_items, local_meetings,"
    " local_members, local_zip_coverage, local_boundaries, local_bodies,"
    " local_jurisdictions, local_change_log, local_source_documents"
)


def _gz(name: str) -> str:
    return gzip.decompress((FIX / name).read_bytes()).decode()


def _items(parsed) -> list[tuple[str, str, str]]:
    return [(it.item_key, it.kind, it.title) for it in parsed.items]


# ---------------------------------------------------------------------------
# Folder listings
# ---------------------------------------------------------------------------


def test_folder_listing_gives_month_folders_and_pdfs():
    files, folders, pages = apptegy.parse_folder(
        json.loads(_gz("apptegy_armorel_minutes_2026-2027.json.gz"))
    )
    assert files == [] and pages == 1
    assert {f.name for f in folders} >= {"SEPTEMBER 2026", "August 2026", "JUNE 2027"}

    files, folders, pages = apptegy.parse_folder(
        json.loads(_gz("apptegy_armorel_minutes_september_2026.json.gz"))
    )
    assert folders == [] and pages == 1
    assert [f.name for f in files] == [
        "September 1, 2026 Special Board Meeting",
        "September 1, Regular Board Minutes",
    ]
    assert all(f.url.startswith("https://files-backend.assets.thrillshare.com/") for f in files)


def test_before_year_reads_long_and_short_school_years():
    assert apptegy.before_year("2023-2024 Board Minutes", 2025)
    assert apptegy.before_year("2023-24 Agendas", 2025)
    assert apptegy.before_year("School Board Minutes 08-15-2024", 2025)
    # 2024-25 runs into 2025, so it is kept.
    assert not apptegy.before_year("2024-2025", 2025)
    assert not apptegy.before_year("2024-25 Agendas", 2025)
    assert not apptegy.before_year("Past Years", 2025)
    assert not apptegy.before_year("MAY 2027", 2025)


# ---------------------------------------------------------------------------
# Armorel: text PDFs with named votes
# ---------------------------------------------------------------------------


def test_armorel_agenda():
    a = apptegy.parse_agenda(_gz("apptegy_armorel_agenda_2026-09-01.txt.gz"))
    assert (a.meeting_date, a.start_time, a.title) == (
        date(2026, 9, 1),
        time(17, 30),
        "Board Meeting",
    )
    assert _items(a)[:4] == [
        ("agenda:1", "procedural", "Call the Meeting to Order"),
        ("agenda:2", "procedural", "Establishment of a Quorum"),
        (
            "agenda:3",
            "procedural",
            "Approval of the Minutes for the August 11, 2026, Regular Board Meeting",
        ),
        (
            "agenda:4",
            "action",
            "Approval of Expenditures for August 1, 2026, through August 31, 2026",
        ),
    ]
    budget = next(it for it in a.items if it.item_key == "agenda:6a")
    assert (budget.section, budget.kind, budget.title) == (
        "Information/Action Items",
        "action",
        "2026-2027 Budget",
    )
    assert next(it for it in a.items if it.item_key == "agenda:5a").kind == "info"

    hearing = apptegy.parse_agenda(_gz("apptegy_armorel_agenda_2026-09-01_expulsion.txt.gz"))
    assert (hearing.meeting_date, hearing.start_time, hearing.title) == (
        date(2026, 9, 1),
        time(17, 0),
        "Expulsion Hearing",
    )


def test_armorel_minutes_named_votes():
    m = apptegy.parse_minutes(_gz("apptegy_armorel_minutes_2026-09-01.txt.gz"), ARMOREL)
    assert (m.meeting_date, m.start_time, m.title) == (
        date(2026, 9, 1),
        time(17, 30),
        "Regular Board Meeting",
    )
    assert m.absent == ["Scott Jowers"]
    assert [it.title for it in m.items] == [
        "Accept the August 11, 2026, Regular Board Minutes",
        "Accept the expenditures for August 1, 2026, through August 31,2026",
        "Approve the 2026-2027 Annual Budget",
        "Approve the Fixed Asset List to retire",
        "Approve the purchase orders and budget for the softball team and cheerleaders",
        "Adjourn",
    ]
    assert [it.kind for it in m.items] == ["procedural", *["action"] * 4, "procedural"]
    budget = m.outcomes["minutes:3"]
    assert (budget.status, budget.label, budget.vote_kind) == ("passed", "Passed 4-0", "named")
    # "Yeas: Hollingsead, Hopper, Carter, Winstead" in full names from the roster.
    assert budget.roll == [
        ("Jeff Hollingsead", "yes"),
        ("Jeff Hopper", "yes"),
        ("Eldon Carter", "yes"),
        ("Tammy Winstead", "yes"),
    ]
    assert "Yeas:" in budget.as_written

    special = apptegy.parse_minutes(
        _gz("apptegy_armorel_minutes_2026-09-01_special.txt.gz"), ARMOREL
    )
    assert (special.start_time, special.title) == (time(17, 0), "Special Board Meeting")
    assert [it.title for it in special.items] == [
        "Accept the recommendation to expel the student for the remainder of the "
        "2026-2027 school year",
        "Adjourn",
    ]


def test_armorel_roster_gives_zones():
    people = apptegy.parse_roster(apptegy.page_text(_gz("apptegy_armorel_board.html.gz")))
    assert [(p.full_name, p.role, p.zone) for p in people] == [
        ("Scott Jowers", "President", "5"),
        ("Jeff Hollingsead", "Vice President", "4"),
        ("Jeff Hopper", "Secretary", "3"),
        ("Eldon Carter", None, "1"),
        ("Tammy Winstead", None, "2"),
    ]


def test_same_day_meetings_pair_by_start_time():
    ags = [
        apptegy.parse_agenda(_gz("apptegy_armorel_agenda_2026-09-01_expulsion.txt.gz")),
        apptegy.parse_agenda(_gz("apptegy_armorel_agenda_2026-09-01.txt.gz")),
    ]
    mins = [
        apptegy.parse_minutes(_gz("apptegy_armorel_minutes_2026-09-01.txt.gz"), ARMOREL),
        apptegy.parse_minutes(_gz("apptegy_armorel_minutes_2026-09-01_special.txt.gz"), ARMOREL),
    ]
    pairs = apptegy.pair_meetings(ags, mins)
    assert [(a.start_time, m.start_time) for a, m in pairs] == [
        (time(17, 0), time(17, 0)),
        (time(17, 30), time(17, 30)),
    ]
    assert [apptegy.meeting_key(a, m, 2) for a, m in pairs] == [
        "2026-09-01T17:00",
        "2026-09-01T17:30",
    ]
    # The same agenda posted twice is one meeting.
    assert len(apptegy.pair_meetings([ags[1], ags[1]], [])) == 1


# ---------------------------------------------------------------------------
# Gosnell, Osceola, Manila, Lake Hamilton
# ---------------------------------------------------------------------------


def test_gosnell_minutes_all_voted_in_favor():
    m = apptegy.parse_minutes(_gz("apptegy_gosnell_minutes_2025-09-24.txt.gz"))
    assert (m.meeting_date, m.title) == (date(2025, 9, 24), "Special Board Meeting")
    assert m.absent == ["Cody Mace", "Donnie Wright", "Mike Jacques"]
    assert len(m.items) == 12
    assert m.items[1].title == (
        "Approve Len Whitehead\u2019s recommendation to approve the 25/26 Budget and "
        "24/25 Financial Report"
    )
    assert m.items[-1].title == "Adjourn"
    oc = m.outcomes["minutes:2"]
    # No names: "all voted in favor" says nothing about who was there to vote.
    assert (oc.status, oc.label, oc.vote_kind, oc.roll) == (
        "passed",
        "Passed unanimously",
        "unanimous",
        [],
    )


def test_gosnell_and_osceola_rosters():
    gosnell = apptegy.parse_roster(apptegy.page_text(_gz("apptegy_gosnell_board.html.gz")))
    assert [(p.full_name, p.role) for p in gosnell] == [
        ("Lee Ketchum", "Vice President"),
        ("Donnie Wright", "President"),
        ("John Weiss", "Secretary"),
        ("Mike Jacques", None),
        ("Greg McGuirt", None),
        ("Marcy Mask", None),
        ("Doug Johnson", None),
    ]
    osceola = apptegy.parse_roster(apptegy.page_text(_gz("apptegy_osceola_board.html.gz")))
    assert [(p.full_name, p.role) for p in osceola][:3] == [
        ("Torian Bell", "President"),
        ("Jacqueline Baker", "Vice President"),
        ("Shateela Falls", "Secretary"),
    ]
    assert len(osceola) == 6 and not any(p.zone for p in osceola + gosnell)


def test_osceola_scanned_minutes_and_agenda():
    m = apptegy.parse_minutes(_gz("apptegy_osceola_minutes_2026-03-09.txt.gz"))
    assert (m.meeting_date, m.start_time, m.title) == (
        date(2026, 3, 9),
        time(18, 0),
        "Regular Board Meeting",
    )
    assert [it.title for it in m.items][:3] == [
        "Approve the minutes",
        "Approve the Financial Report",
        "Approve the list of bills",
    ]
    assert m.items[0].kind == "procedural"
    assert _items(m)[-1] == ("minutes:7", "procedural", "Adjourn")
    oc = m.outcomes["minutes:2"]
    assert (oc.status, oc.label, oc.vote_kind, oc.yes, oc.no) == (
        "passed",
        "Passed 5-0",
        "tally",
        5,
        0,
    )

    a = apptegy.parse_agenda(_gz("apptegy_osceola_agenda_2026-03-09.txt.gz"))
    assert (a.meeting_date, a.start_time) == (date(2026, 3, 9), time(18, 0))
    assert ("agenda:6a", "action", "Proposed Curriculum Director Position (Index)") in _items(a)
    assert _items(a)[-1] == ("agenda:8", "procedural", "Adjournment")


def test_manila_scanned_minutes_take_the_date_from_the_file_name():
    text = _gz("apptegy_manila_minutes_2026-08-17.txt.gz")
    # The scan reads "Augqust 17, 2026", and "Minutes of Previous Meeting
    # July 16, 2026" names an earlier meeting, so the text alone gives no date.
    assert apptegy.parse_minutes(text) is None
    on = apptegy.name_date("Minutes - August 17, 2026")
    m = apptegy.parse_minutes(text, None, on)
    assert (m.meeting_date, m.start_time, m.title) == (
        date(2026, 8, 17),
        time(18, 30),
        "Regular Board Meeting",
    )
    assert [it.title for it in m.items] == ["Accept the consent agenda", "Adjourn"]
    # "Motion passed 7/0."
    assert m.outcomes["minutes:1"].label == "Passed 7-0"

    # The memo date ("DATE: September 23, 2026") is not the meeting date.
    a = apptegy.parse_agenda(_gz("apptegy_manila_agenda_2026-09-30.txt.gz"))
    assert (a.meeting_date, a.start_time) == (date(2026, 9, 30), time(18, 30))
    assert [it.number for it in a.items][:3] == ["Ia", "Ib", "II"]
    assert ("agenda:6a", "action", "Hiring") in _items(a)
    assert _items(a)[-1] == ("agenda:8", "procedural", "Adjourn")


def test_name_date_reads_district_file_names():
    assert apptegy.name_date("School Board Minutes 07- 17- 2025") == date(2025, 7, 17)
    assert apptegy.name_date("8/17/26 Board Minutes") == date(2026, 8, 17)
    assert apptegy.name_date("Minutes-September 30, 2026") == date(2026, 9, 30)
    assert apptegy.name_date("Board Agenda 10-20-26") == date(2026, 10, 20)
    assert apptegy.name_date("Board Minutes") is None


def test_lake_hamilton_minutes_and_agenda():
    m = apptegy.parse_minutes(_gz("apptegy_lake_hamilton_minutes_2026-08-17.txt.gz"))
    # "Minutes from the regular meeting held July 20, 2026" is not this meeting.
    assert (m.meeting_date, m.start_time) == (date(2026, 8, 17), time(19, 0))
    assert len(m.items) == 5
    assert m.items[0].title.startswith("Approve the sale of six school buses")
    assert all(oc.label == "Passed 5-0" for oc in m.outcomes.values())

    a = apptegy.parse_agenda(_gz("apptegy_lake_hamilton_agenda_2026-10-20.txt.gz"))
    assert (a.meeting_date, a.start_time, a.title) == (
        date(2026, 10, 20),
        time(18, 15),
        "Regular Board Meeting",
    )
    assert (
        "agenda:9",
        "action",
        "Consider Appointment of School Board Member to Fill Vacancy",
    ) in _items(a)


def test_lake_hamilton_2025_minutes_motion_approved():
    # The 2025 minutes read "on the 20th day of January, 2025" and "Motion approved 5-0".
    text = _gz("apptegy_lake_hamilton_minutes_2025-01-20.txt.gz")
    m = apptegy.parse_minutes(text, None, apptegy.name_date("1/20/25 Board Minutes"))
    assert (m.meeting_date, m.start_time, m.title) == (
        date(2025, 1, 20),
        time(19, 0),
        "Regular Board Meeting",
    )
    assert _items(m)[:3] == [
        (
            "minutes:1",
            "procedural",
            "Accept the minutes from the meeting held on December 16, 2024",
        ),
        ("minutes:2", "action", "Approve the financial statement"),
        (
            "minutes:3",
            "action",
            "Approve the Estimated Budget of Expenditures for 2026-2027",
        ),
    ]
    assert len(m.items) == 6
    assert all(oc.label == "Passed 5-0" for oc in m.outcomes.values())


# ---------------------------------------------------------------------------
# The Armorel step end to end
# ---------------------------------------------------------------------------

AGENDA_ROOT, MINUTES_ROOT = 27458642, 28781889
SEPT_AGENDAS, SEPT_MINUTES = 27458688, 28781933
PDF_TEXT = {
    "33b5a9f4-ff93-4176-a967-c6eaa0bfffc9": "apptegy_armorel_agenda_2026-09-01_expulsion.txt.gz",
    "3da7b8f7-0398-42d1-8b09-566cbab397eb": "apptegy_armorel_agenda_2026-09-01.txt.gz",
}


async def _no_sleep(_seconds: float) -> None:
    return None


async def _truncate() -> None:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.execute(text(f"truncate {_LOCAL_TABLES} cascade"))
    await engine.dispose()


def _listing(name: str | None) -> bytes:
    if name is None:
        return json.dumps({"documents": [], "items": [], "meta": {"folders": []}}).encode()
    return _gz(name).encode()


def _site(*, pdfs: bool, roster: bool = True) -> tuple[httpx.MockTransport, list[str]]:
    """The Thrillshare API and file host. Month folders other than September
    are empty; with pdfs=False every file download is refused, and with
    roster=False the district page answers 403."""
    listings = {
        AGENDA_ROOT: "apptegy_armorel_agendas_2026-2027.json.gz",
        SEPT_AGENDAS: "apptegy_armorel_agendas_september_2026.json.gz",
        MINUTES_ROOT: "apptegy_armorel_minutes_2026-2027.json.gz",
        SEPT_MINUTES: "apptegy_armorel_minutes_september_2026.json.gz",
    }
    minutes = json.loads(_gz("apptegy_armorel_minutes_september_2026.json.gz"))["documents"]
    texts = dict(PDF_TEXT)
    for d, fixture in zip(
        sorted(minutes, key=lambda d: d["file_name"]),
        [
            "apptegy_armorel_minutes_2026-09-01_special.txt.gz",
            "apptegy_armorel_minutes_2026-09-01.txt.gz",
        ],
        strict=True,
    ):
        texts[d["url"].split("/")[-2]] = fixture
    downloads: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == apptegy.BOARDS["armorel-school-board"].roster_url:
            if not roster:
                return httpx.Response(403, text="Forbidden")
            return httpx.Response(
                200,
                content=_gz("apptegy_armorel_board.html.gz"),
                headers={"content-type": "text/html"},
            )
        if request.url.host == "thrillshare-cmsv2.services.thrillshare.com":
            folder = int(request.url.params["folder_id"])
            return httpx.Response(
                200,
                content=_listing(listings.get(folder)),
                headers={"content-type": "application/json"},
            )
        if pdfs and request.url.host == "files-backend.assets.thrillshare.com":
            downloads.append(url)
            body = _gz(texts[request.url.path.split("/")[-2]]).encode()
            return httpx.Response(200, content=body, headers={"content-type": "application/pdf"})
        raise httpx.ConnectError("connection refused", request=request)

    return httpx.MockTransport(handler), downloads


@pytest.fixture
def armorel(monkeypatch):
    monkeypatch.setitem(
        apptegy.BOARDS,
        "armorel-school-board",
        apptegy.Board(
            section=34139,
            publisher="Armorel School District",
            agenda_folders=(AGENDA_ROOT,),
            minutes_folders=(MINUTES_ROOT,),
            roster_url="https://armorelar.sites.thrillshare.com/page/board-of-education",
        ),
    )
    monkeypatch.setattr(ingest, "APPTEGY_DELAY_SECONDS", 0)
    monkeypatch.setattr(store, "_sleep", _no_sleep)
    monkeypatch.setattr(ingest.ocr, "pdf_text", lambda content: content.decode())
    monkeypatch.setattr(ingest.ocr, "has_text_layer", lambda t: bool(t))
    asyncio.run(_truncate())
    yield
    asyncio.run(_truncate())


async def _run(*, pdfs: bool, roster: bool = True) -> tuple[dict[str, int], LocalBody, list[str]]:
    transport, downloads = _site(pdfs=pdfs, roster=roster)
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with (
        async_sessionmaker(engine, expire_on_commit=False)() as db,
        httpx.AsyncClient(transport=transport) as client,
    ):
        bodies = await ingest.ensure_registry(db)
        ctx = ingest.Ctx(db=db, client=client, use_ocr=False, bodies=bodies)
        await ingest.checked(
            ctx, "armorel", lambda: ingest.run_apptegy(ctx, "armorel-school-board")
        )
        body = bodies["armorel-school-board"]
        await db.refresh(body)
    await engine.dispose()
    return ctx.stats, body, downloads


async def _snapshot() -> dict:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with async_sessionmaker(engine)() as db:
        meetings = {
            m.external_key: m for m in (await db.execute(select(LocalMeeting))).scalars().all()
        }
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
                select(LocalAgendaItem.item_key, LocalRollCallVote).join(
                    LocalRollCallVote, LocalRollCallVote.item_id == LocalAgendaItem.id
                )
            )
        ).all()
        members = (await db.execute(select(LocalMember))).scalars().all()
    await engine.dispose()
    return {
        "meetings": meetings,
        "items": {(k, it.item_key): it for k, it in items},
        "outcomes": {(k, i): oc for k, i, oc in outcomes},
        "votes": votes,
        "members": members,
    }


def test_armorel_step_end_to_end(armorel):
    stats, body, downloads = asyncio.run(_run(pdfs=True))
    assert len(downloads) == 4
    assert body.check_status == "ok"
    assert body.seat_count == 5 and body.roster_source_id is not None
    snap = asyncio.run(_snapshot())

    zones = {m.full_name: (m.seat_kind, m.seat_number, m.seat_label) for m in snap["members"]}
    assert zones["Scott Jowers"] == ("school_zone", "5", "Zone 5")
    assert zones["Eldon Carter"] == ("school_zone", "1", "Zone 1")

    # Two meetings on one day, keyed by start time.
    assert set(snap["meetings"]) == {"2026-09-01T17:00", "2026-09-01T17:30"}
    hearing = snap["meetings"]["2026-09-01T17:00"]
    regular = snap["meetings"]["2026-09-01T17:30"]
    assert hearing.title_as_posted == "Expulsion Hearing"
    # The agenda says "Board Meeting"; the minutes say it was the regular one.
    assert regular.title_as_posted == "Regular Board Meeting"
    assert regular.status == hearing.status == "held"
    assert regular.agenda_source_id and regular.minutes_source_id

    # Minutes decisions land on the agenda items they answer.
    budget = snap["outcomes"][("2026-09-01T17:30", "agenda:6a")]
    assert (budget.label, budget.vote_kind, budget.yes, budget.no) == ("Passed 4-0", "named", 4, 0)
    assert budget.source_kind == "minutes" and budget.decided_on == date(2026, 9, 1)
    expenditures = snap["outcomes"][("2026-09-01T17:30", "agenda:4")]
    assert expenditures.label == "Passed 4-0"
    # Motions the agenda did not list are added from the minutes.
    extra = snap["items"][("2026-09-01T17:30", "minutes:4")]
    assert extra.title_as_posted == "Approve the Fixed Asset List to retire"
    assert extra.source_id == regular.minutes_source_id

    roll = sorted(
        (v.name, v.position, v.member_id is not None)
        for key, v in snap["votes"]
        if key == "agenda:6a"
    )
    assert roll == [
        ("Eldon Carter", "yes", True),
        ("Jeff Hollingsead", "yes", True),
        ("Jeff Hopper", "yes", True),
        ("Tammy Winstead", "yes", True),
    ]
    assert stats["members_armorel-school-board"] == 5


def test_armorel_rerun_reads_stored_text(armorel):
    asyncio.run(_run(pdfs=True))
    before = asyncio.run(_snapshot())
    # The second run must not need the files again.
    _, body, downloads = asyncio.run(_run(pdfs=False))
    assert downloads == []
    assert body.check_status == "ok"
    after = asyncio.run(_snapshot())
    assert set(after["items"]) == set(before["items"])
    assert {k: o.label for k, o in after["outcomes"].items()} == {
        k: o.label for k, o in before["outcomes"].items()
    }


def test_armorel_refused_roster_still_reads_documents(armorel):
    asyncio.run(_run(pdfs=True))
    # A later run where the district page refuses us keeps the members already
    # read, so the minutes still give named votes.
    _, body, _ = asyncio.run(_run(pdfs=True, roster=False))
    assert body.check_status == "partial"
    assert body.check_note == "The board member page could not be read."
    snap = asyncio.run(_snapshot())
    assert set(snap["meetings"]) == {"2026-09-01T17:00", "2026-09-01T17:30"}
    assert snap["outcomes"][("2026-09-01T17:30", "agenda:6a")].label == "Passed 4-0"
    assert len(snap["members"]) == 5
