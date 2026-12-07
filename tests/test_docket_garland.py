"""Garland County collectors: Hot Springs Board of Directors, Hot Springs
Planning Commission and Garland County Quorum Court.

Fixtures are real: the text layer of the posted packets (pdftotext -layout,
as ocr.pdf_text reads them), the ingester's OCR text of scanned minutes and
agendas, and the AgendaCenter and roster pages, all saved 2026-10-20. The
store tests serve them through a mock transport with the PDF text reader
stubbed to hand the text back, so the runners run as in production.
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

from legtrack_platform.docket import garland, ingest, store
from legtrack_platform.docket.collectors import garland as parse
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
_LOCAL_TABLES = (
    "local_roll_call_votes, local_outcomes, local_agenda_items, local_meetings,"
    " local_members, local_zip_coverage, local_boundaries, local_bodies,"
    " local_jurisdictions, local_change_log, local_source_documents"
)


def _gz(name: str) -> str:
    return gzip.decompress((FIX / name).read_bytes()).decode()


# ---------------------------------------------------------------------------
# Hot Springs Board of Directors: parsers
# ---------------------------------------------------------------------------


def test_board_agenda_from_packet():
    a = parse.parse_board_agenda(_gz("hot_springs_packet_2026-10-20.txt.gz"))
    assert (a.meeting_date, a.start_time) == (date(2026, 10, 20), time(18, 0))
    assert a.location_name == "Board Chambers, City Hall"
    assert a.location_address is None
    # Only numbered business items; the lettered order of business is procedure.
    assert [i.item_key for i in a.items] == [
        "R-26-182",
        "R-26-183",
        "R-26-184",
        "R-26-185",
        "R-26-181",
        "R-26-186",
        "R-26-187",
        "O-26-39",
        "O-26-40",
        "O-26-41",
    ]
    sections = {i.item_key: i.section for i in a.items}
    assert sections["R-26-182"] == "Consent Agenda"
    assert sections["R-26-181"] == "Old Business"
    assert sections["O-26-41"] == "New Business"
    r187 = next(i for i in a.items if i.item_key == "R-26-187")
    # The title continues on the next line; the page range ("41 - 47") is dropped.
    assert r187.title.startswith(
        "Consider Resolution R-26-187 A Resolution Declaring A Certain Structure Located At 653"
    )
    assert not r187.title.startswith("41")
    assert r187.case_numbers == ["R-26-187"]


def test_board_agenda_2025_without_packet():
    a = parse.parse_board_agenda(_gz("hot_springs_agenda_2025-11-18.txt.gz"))
    assert a.meeting_date == date(2025, 11, 18)
    assert [i.item_key for i in a.items][:2] == ["R-25-206", "R-25-207"]
    assert a.items[-1].item_key == "O-25-47"
    assert a.items[-1].section == "New Business"


def test_board_draft_minutes_in_next_packet():
    (mins,) = parse.parse_board_minutes(_gz("hot_springs_packet_2026-10-20.txt.gz"))
    assert (mins.meeting_date, mins.start_time) == (date(2026, 10, 6), time(18, 0))
    oc = mins.outcomes

    # Consent items pass together on one voice vote with a count.
    c = oc["R-26-165"]
    assert (c.status, c.label, c.vote_kind, c.yes, c.no) == (
        "passed",
        "Passed on the consent agenda, 5-0",
        "tally",
        5,
        0,
    )
    assert c.as_written.startswith("Director Trusty made a motion, duly seconded by Director Webb")

    # A roll call names each vote. Three ayes is not a majority of the board.
    f = oc["O-26-38"]
    assert (f.status, f.label, f.vote_kind) == ("failed", "Failed 3-2", "named")
    assert f.roll == [
        ("Dobbs-Smith", "yes"),
        ("Webb", "yes"),
        ("Trusty", "yes"),
        ("Beard", "no"),
        ("McCabe", "no"),
    ]

    # A missing comma in the minutes ("Directors Beard Dobbs-Smith") still
    # gives five names, checked against the stated total.
    assert [n for n, _ in oc["O-26-37"].roll] == [
        "Beard",
        "Dobbs-Smith",
        "Webb",
        "Trusty",
        "McCabe",
    ]

    # Tabled to a named date: postponed, with the count of the tabling vote.
    t = oc["R-26-153"]
    assert (t.status, t.label, t.yes, t.no) == ("postponed", "Postponed, 4-1", 4, 1)
    assert "Motion to Table" in t.as_written
    assert oc["R-26-181"].status == "postponed"

    assert oc["R-26-167"].label == "Passed as amended 5-0"


def test_board_packet_with_two_sets_of_minutes():
    regular, special = parse.parse_board_minutes(_gz("hot_springs_packet_2026-10-06.txt.gz"))
    assert (regular.meeting_date, special.meeting_date) == (date(2026, 9, 15), date(2026, 9, 29))
    assert special.start_time == time(16, 0)
    # The special meeting held interviews only; nothing was decided.
    assert special.outcomes == {}
    assert regular.outcomes["O-26-34"].label == "Passed 7-0"
    assert len(regular.outcomes["O-26-34"].roll) == 7


def test_board_scanned_minutes_match_the_draft():
    """The approved minutes are scanned. OCR reads "1," and "2s" for item
    numbers, drops one, and reads O-26-34 as 0-26-34; the outcomes still match
    the draft printed in the next packet."""
    (ocr,) = parse.parse_board_minutes(_gz("hot_springs_minutes_2026-09-15_ocr.txt.gz"))
    (draft, _) = parse.parse_board_minutes(_gz("hot_springs_packet_2026-10-06.txt.gz"))
    assert set(ocr.outcomes) == set(draft.outcomes)
    for key, oc in draft.outcomes.items():
        got = ocr.outcomes[key]
        assert (got.status, got.label, got.roll) == (oc.status, oc.label, oc.roll), key


def test_board_roster():
    people = parse.parse_board_roster(_gz("hot_springs_board_roster.html.gz"))
    assert [(p.full_name, p.seat_kind, p.seat_number) for p in people] == [
        ("Pat McCabe", "mayor", None),
        ("Erin Holliday", "ward", "1"),
        ("Phyllis Beard", "ward", "2"),
        ("Marcia Dobbs-Smith", "ward", "3"),
        ("Dudley Webb, III", "ward", "4"),
        ("Karen Garcia", "ward", "5"),
        ("Steve Trusty", "ward", "6"),
    ]


# ---------------------------------------------------------------------------
# Hot Springs Planning Commission: parsers
# ---------------------------------------------------------------------------


def test_pc_agenda_scanned():
    a = parse.parse_pc_agenda(_gz("hot_springs_pc_agenda_2026-10-08_ocr.txt.gz"))
    assert a.meeting_date == date(2026, 10, 8)
    assert a.location_address == "133 Convention Boulevard"
    assert [i.item_key for i in a.items] == ["RZ-26-191", "RZ-26-194", "PS-26-146", "PS-26-144"]
    deferred = a.items[2]
    assert "deferred to the November 12th, 2026" in deferred.text
    assert "deferred" not in deferred.title


def test_pc_agenda_with_text_layer():
    a = parse.parse_pc_agenda(_gz("hot_springs_pc_agenda_2025-10-09.txt.gz"))
    assert [(i.item_key, i.section) for i in a.items] == [
        ("CU-25-142", "Consent Agenda"),
        ("RZ-25-139", "New Business"),
        ("RZ-25-141", "New Business"),
        ("PD-25-140", "New Business"),
    ]


def test_pc_minutes_named_votes():
    mins = parse.parse_pc_minutes(_gz("hot_springs_pc_minutes_2026-10-08_ocr.txt.gz"))
    assert mins.meeting_date == date(2026, 10, 8)
    rz = mins.outcomes["RZ-26-191"]
    assert (rz.status, rz.label, rz.vote_kind) == ("passed", "Approved 7-0", "named")
    names = [n for n, p in rz.roll if p == "yes"]
    assert "Ledante Walker" in names and "Wallace Stone" in names
    assert len(names) == 7
    # Deferred at the applicant's request: no motion, postponed.
    for key in ("PS-26-146", "PS-26-144"):
        assert mins.outcomes[key].status == "postponed"
        assert mins.outcomes[key].vote_kind is None


def test_pc_minutes_count_alternates_and_ocr_damaged_titles():
    # May 14, 2026 minutes as stored: "Alternate #3 Brock Baker" and "Alternate #1
    # Ashley Campbell" vote too. Counting only Commissioner and Chair titles read
    # this as 3-0.
    mins = parse.parse_pc_minutes(_gz("hot_springs_pc_minutes_2026-05-14.txt.gz"))
    pd = mins.outcomes["PD-26-101"]
    assert pd.label == "Approved 7-0"
    assert [n for n, p in pd.roll if p == "yes"] == [
        "Ledante Walker",
        "Bart Stafford",
        "Brock Baker",
        "Wallace Stone",
        "Bill Lemond",
        "Ashley Campbell",
        "Bill Vowell",
    ]
    # Oct 8, 2026 as stored: OCR turned "Commissioner" into "€@ommissioner".
    lists = parse._pc_vote_lists(
        "Ayes: Commissioner Ledante\\Walker,€@ommissioner Brian Gehrki, Commissioner Bart "
        "Stafford, Commissioner Brock Baker, Chair Wallace Stone, Vice Chair Bill Lemond,and "
        "Commissioner Bill Vowell"
    )
    assert len(lists["yes"]) == 7
    assert "Brian Gehrki" in lists["yes"]


def test_pc_minutes_cut_at_unnumbered_and_ocr_damaged_case_headers():
    # Jul 9, 2026 as stored: "SPA-26-149 - ..." and "MISC-26-151 - ..." have no item
    # number. Uncut, RZ-26-126 took the officer election's 6-0 vote. Its own motion
    # put it off to August 13 on a 4-2 vote.
    jul = parse.parse_pc_minutes(_gz("hot_springs_pc_minutes_2026-07-09.txt.gz"))
    rz = jul.outcomes["RZ-26-126"]
    assert (rz.status, rz.label) == ("postponed", "Postponed, 4-2")
    assert rz.as_written.startswith("Moved by Bill Lemond, seconded by Corey Scott, to defer")
    assert sorted(n for n, p in rz.roll if p == "no") == ["Bart Stafford", "Wallace Stone"]
    assert jul.outcomes["SPA-26-149"].label == "Approved 6-0"
    assert "nominations for Chair" in jul.outcomes["MISC-26-151"].as_written
    # Aug 13, 2026: "4 RZ-26-126 - ..." lost its period to OCR. A header that only
    # says the item was deferred gets that, not a neighbor's vote, and a sentence that
    # names a case ("PS-23-173 remain unchanged") does not start an item.
    aug = parse.parse_pc_minutes(_gz("hot_springs_pc_minutes_2026-08-13.txt.gz"))
    assert aug.outcomes["RZ-26-126"].label == "Failed 0-7"
    assert aug.outcomes["PS-26-146"].label == "Postponed"
    assert not aug.outcomes["PS-26-146"].roll
    assert aug.outcomes["OA-26-160"].label == "Approved 7-0"
    assert "PS-23-173" not in aug.outcomes
    # Dec 11, 2025: "f3. RZ-25-182 - ..." is item 3; RZ-25-178 keeps its own motion.
    dec = parse.parse_pc_minutes(_gz("hot_springs_pc_minutes_2025-12-11.txt.gz"))
    assert "seconded by Janice M. Davis" in dec.outcomes["RZ-25-178"].as_written
    assert "seconded by Corey Scott" in dec.outcomes["RZ-25-182"].as_written


def test_pc_minutes_consent_vote_after_the_last_item_covers_every_item():
    # Jun 11, 2026: the consent vote is printed after the third consent item. Item 1
    # mentions sidewalks that "are deferred until such time as each lot develops",
    # which is a plat condition, not a deferral of the item.
    mins = parse.parse_pc_minutes(_gz("hot_springs_pc_minutes_2026-06-11.txt.gz"))
    for key in ("PS-26-099", "PS-26-128", "SPA-26-127"):
        oc = mins.outcomes[key]
        assert oc.label == "Approved 6-0", key
        assert "approve the items on the consent agenda" in oc.as_written
    assert mins.outcomes["RZ-26-126"].label == "Postponed"
    assert mins.outcomes["OA-26-129"].label == "Approved 7-0"


# ---------------------------------------------------------------------------
# Garland County Quorum Court: parsers
# ---------------------------------------------------------------------------


def test_qc_agenda_from_packet():
    a = parse.parse_qc_agenda(_gz("garland_qc_packet_2026-10-12.txt.gz"))
    assert (a.meeting_date, a.start_time) == (date(2026, 10, 12), time(18, 0))
    assert a.location_name == "Garland County Armory Building"
    assert a.location_address == "210 Woodbine, Hot Springs, Arkansas"
    keys = [i.item_key for i in a.items]
    assert keys[:4] == ["R-26-18", "R-26-19", "R-26-20", "O-26-12"]
    assert keys[4:] == ["other-business:1", "other-business:2", "other-business:3"]
    r18 = a.items[0]
    assert r18.title.startswith("R-26-18 A RESOLUTION IN SUPPORT OF THE NAMING")
    assert r18.section == "Resolutions"
    assert a.items[5].kind == "info"


def test_qc_minutes_named_votes():
    (mins,) = parse.parse_qc_minutes(_gz("garland_qc_packet_2026-10-12.txt.gz"))
    assert mins.meeting_date == date(2026, 9, 14)
    assert set(mins.outcomes) == {"R-26-16", "R-26-17", "O-26-09", "O-26-10", "O-26-11"}
    oc = mins.outcomes["O-26-09"]
    assert (oc.status, oc.label, oc.vote_kind, oc.yes, oc.no, oc.absent) == (
        "passed",
        "Passed 12-0",
        "named",
        12,
        0,
        1,
    )
    assert ("Bailes", "absent") in oc.roll
    assert sum(1 for _, p in oc.roll if p == "yes") == 12


def test_qc_minutes_2025_voice_votes_and_adopted_wording():
    (mins,) = parse.parse_qc_minutes(_gz("garland_qc_packet_2025-08-11.txt.gz"))
    assert mins.meeting_date == date(2025, 7, 14)
    assert mins.outcomes["R-25-14"].vote_kind == "voice"
    assert mins.outcomes["R-25-14"].label == "Passed by voice vote"
    # "The ordinance was adopted." ends the vote; "McGrew Hunter" lacks a comma
    # and the stated total (12) splits it into two names.
    o = mins.outcomes["O-25-14"]
    assert (o.label, o.vote_kind) == ("Passed 12-1", "named")
    yes = [n for n, p in o.roll if p == "yes"]
    assert "McGrew" in yes and "Hunter" in yes and len(yes) == 12
    assert ("Myers", "no") in o.roll


def test_qc_roster():
    people = parse.parse_qc_roster(_gz("garland_qc_roster.html.gz"))
    assert len(people) == 13
    assert [p.seat_number for p in people] == [str(n) for n in range(1, 14)]
    assert {p.seat_kind for p in people} == {"jp_district"}
    assert people[0].full_name == "Micah Braughton"


# ---------------------------------------------------------------------------
# Store: the runners against a mock site
# ---------------------------------------------------------------------------

HS_ROWS = {"10202026-1317", "10062026-1308"}
QC_ROWS = {"10122026-787", "09142026-780"}
PC_ROWS = {"10082026-1309"}
FILES = {
    f"{garland.HS_AGENDA_CENTER}": "hot_springs_agenda_center.html.gz",
    f"{garland.GC_AGENDA_CENTER}": "garland_agenda_center.html.gz",
    garland.HS_ROSTER: "hot_springs_board_roster.html.gz",
    garland.GC_ROSTER: "garland_qc_roster.html.gz",
    f"{garland.HS_AGENDA_CENTER}/ViewFile/Agenda/_10202026-1317": (
        "hot_springs_packet_2026-10-20.txt.gz"
    ),
    f"{garland.HS_AGENDA_CENTER}/ViewFile/Agenda/_10062026-1308": (
        "hot_springs_packet_2026-10-06.txt.gz"
    ),
    f"{garland.GC_AGENDA_CENTER}/ViewFile/Agenda/_10122026-787": (
        "garland_qc_packet_2026-10-12.txt.gz"
    ),
    f"{garland.GC_AGENDA_CENTER}/ViewFile/Agenda/_09142026-780": (
        "garland_qc_packet_2026-09-14.txt.gz"
    ),
    f"{garland.HS_AGENDA_CENTER}/ViewFile/Agenda/_10082026-1309": (
        "hot_springs_pc_agenda_2026-10-08_ocr.txt.gz"
    ),
    f"{garland.HS_AGENDA_CENTER}/ViewFile/Minutes/_10082026-1309": (
        "hot_springs_pc_minutes_2026-10-08_ocr.txt.gz"
    ),
}


async def _no_sleep(_seconds: float) -> None:
    return None


async def _truncate() -> None:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.execute(text(f"truncate {_LOCAL_TABLES} cascade"))
    await engine.dispose()


@pytest.fixture
def site(monkeypatch):
    """The two county sites, YouTube's oEmbed and an offline geocoder."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        url = str(request.url)
        url = url if url in FILES else url.split("?")[0]
        if url == "https://www.youtube.com/oembed":
            return httpx.Response(200, json={"title": "Board of Directors Meeting"})
        if url in FILES:
            ctype = "text/html" if FILES[url].endswith(".html.gz") else "application/pdf"
            body = gzip.decompress((FIX / FILES[url]).read_bytes())
            return httpx.Response(200, content=body, headers={"content-type": ctype})
        return httpx.Response(503, text="offline in tests")

    real_rows = ingest.agenda_center_rows

    async def rows(ctx, cat, base, from_year):
        keep = {
            (garland.HS_AGENDA_CENTER, garland.HS_BOARD_CAT): HS_ROWS,
            (garland.HS_AGENDA_CENTER, garland.HS_PC_CAT): PC_ROWS,
            (garland.GC_AGENDA_CENTER, garland.GC_QC_CAT): QC_ROWS,
        }[(base, cat)]
        # The fixtures hold this year's page only, so no past-year POST is made.
        assert from_year == 2026
        return [r for r in await real_rows(ctx, cat, base, from_year) if r.file_key in keep]

    monkeypatch.setattr(garland, "agenda_center_rows", rows)
    monkeypatch.setattr(garland, "GARLAND_FROM_YEAR", 2026)
    monkeypatch.setattr(garland, "GARLAND_DELAY_SECONDS", 0)
    monkeypatch.setattr(store, "_sleep", _no_sleep)
    monkeypatch.setattr(ingest.ocr, "pdf_text", lambda content: content.decode())
    monkeypatch.setattr(ingest.ocr, "has_text_layer", lambda t: bool(t))
    asyncio.run(_truncate())
    yield httpx.MockTransport(handler), requests
    asyncio.run(_truncate())


async def _run(transport, step: str, runner) -> LocalBody:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with (
        async_sessionmaker(engine, expire_on_commit=False)() as db,
        httpx.AsyncClient(transport=transport) as client,
    ):
        bodies = await ingest.ensure_registry(db)
        ctx = ingest.Ctx(db=db, client=client, use_ocr=True, bodies=bodies)
        await ingest.checked(ctx, step, lambda: runner(ctx))
        body = bodies[ingest.STEP_BODY[step]]
        await db.refresh(body)
    await engine.dispose()
    return body


async def _snapshot(slug: str) -> dict:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with async_sessionmaker(engine)() as db:
        body = await db.scalar(select(LocalBody).where(LocalBody.slug == slug))
        meetings = {
            m.external_key: m
            for m in (await db.execute(select(LocalMeeting).where(LocalMeeting.body_id == body.id)))
            .scalars()
            .all()
        }
        items = (
            await db.execute(
                select(LocalMeeting.external_key, LocalAgendaItem)
                .join(LocalAgendaItem, LocalAgendaItem.meeting_id == LocalMeeting.id)
                .where(LocalMeeting.body_id == body.id)
            )
        ).all()
        outcomes = (
            await db.execute(
                select(LocalAgendaItem.item_key, LocalOutcome)
                .join(LocalOutcome, LocalOutcome.item_id == LocalAgendaItem.id)
                .join(LocalMeeting, LocalMeeting.id == LocalAgendaItem.meeting_id)
                .where(LocalMeeting.body_id == body.id)
            )
        ).all()
        votes = (
            await db.execute(
                select(LocalAgendaItem.item_key, LocalRollCallVote)
                .join(LocalRollCallVote, LocalRollCallVote.item_id == LocalAgendaItem.id)
                .join(LocalMeeting, LocalMeeting.id == LocalAgendaItem.meeting_id)
                .where(LocalMeeting.body_id == body.id)
            )
        ).all()
        members = (
            (await db.execute(select(LocalMember).where(LocalMember.body_id == body.id)))
            .scalars()
            .all()
        )
    await engine.dispose()
    by_meeting: dict[str, list[LocalAgendaItem]] = {}
    for key, item in items:
        by_meeting.setdefault(key, []).append(item)
    return {
        "meetings": meetings,
        "items": by_meeting,
        "outcomes": dict(outcomes),
        "votes": votes,
        "members": members,
    }


def test_board_store(site):
    transport, requests = site
    body = asyncio.run(_run(transport, "hot-springs-board", garland.run_board))
    assert body.check_status == "ok", body.check_note
    assert body.seat_count == 7
    snap = asyncio.run(_snapshot("hot-springs-board"))

    members = {m.full_name: m for m in snap["members"]}
    assert members["Steve Trusty"].seat_kind == "ward"
    assert members["Steve Trusty"].seat_number == "6"
    assert members["Pat McCabe"].seat_kind == "mayor"

    held = snap["meetings"]["10062026-1308"]
    assert held.title_as_posted == "Board of Directors Meeting"
    assert held.status == "held"
    assert held.video["video_id"] == "ScpOJe2weQs"
    assert held.minutes_source_id is not None
    assert held.location["name"] == "Board Chambers, City Hall"
    assert len(snap["items"]["10062026-1308"]) == 22

    upcoming = snap["meetings"]["10202026-1317"]
    assert upcoming.minutes_source_id is None
    assert len(snap["items"]["10202026-1317"]) == 10

    oc = snap["outcomes"]
    assert (oc["O-26-38"].status, oc["O-26-38"].label) == ("failed", "Failed 3-2")
    assert oc["O-26-38"].decided_on == date(2026, 10, 6)
    assert oc["R-26-153"].status == "postponed"
    assert oc["R-26-165"].vote_kind == "tally"
    # The 2026-10-20 agenda's items are not decided yet.
    assert "R-26-182" not in oc

    o38 = [v for k, v in snap["votes"] if k == "O-26-38"]
    assert {(v.name, v.position) for v in o38} == {
        ("Dobbs-Smith", "yes"),
        ("Webb", "yes"),
        ("Trusty", "yes"),
        ("Beard", "no"),
        ("McCabe", "no"),
    }
    # Every name in the minutes is a member on the roster.
    assert all(v.member_id is not None for _, v in snap["votes"])
    # Tabling votes are not a position on the item.
    assert not [v for k, v in snap["votes"] if k == "R-26-153"]

    # Item addresses are completed with Hot Springs, not Russellville.
    geocoded = [
        r.url.params["address"] for r in requests if r.url.host == "geocoding.geo.census.gov"
    ]
    assert any(q.endswith(", Hot Springs, AR") for q in geocoded)
    assert not any("Russellville" in q for q in geocoded)


def test_quorum_court_store(site):
    transport, _ = site
    body = asyncio.run(_run(transport, "garland-qc", garland.run_quorum_court))
    assert body.check_status == "ok", body.check_note
    assert body.seat_count == 13
    snap = asyncio.run(_snapshot("garland-quorum-court"))

    sept = snap["meetings"]["09142026-780"]
    assert sept.title_as_posted == "Quorum Court Meeting"
    assert sept.status == "held"
    assert sept.location["address"] == "210 Woodbine, Hot Springs, Arkansas"
    assert snap["meetings"]["10122026-787"].minutes_source_id is None

    oc = snap["outcomes"]
    assert set(oc) == {"R-26-16", "R-26-17", "O-26-09", "O-26-10", "O-26-11"}
    assert oc["O-26-10"].label == "Passed 12-0"
    votes = [v for k, v in snap["votes"] if k == "O-26-10"]
    assert len(votes) == 13
    assert all(v.member_id is not None for v in votes)
    absent = [v.name for v in votes if v.position == "absent"]
    assert absent == ["Bailes"]
    by_name = {m.name_key: m for m in snap["members"]}
    assert by_name["bailes"].seat_number == "5"


def test_planning_commission_store(site):
    transport, _ = site
    body = asyncio.run(_run(transport, "hot-springs-pc", garland.run_pc))
    assert body.check_status == "ok", body.check_note
    snap = asyncio.run(_snapshot("hot-springs-planning-commission"))
    m = snap["meetings"]["10082026-1309"]
    assert m.status == "held"
    assert m.location["address"] == "133 Convention Boulevard"
    assert len(snap["items"]["10082026-1309"]) == 4
    oc = snap["outcomes"]
    assert oc["RZ-26-191"].label == "Approved 7-0"
    assert oc["PS-26-146"].status == "postponed"
    assert len([v for k, v in snap["votes"] if k == "RZ-26-191"]) == 7


def test_canon_names_keeps_a_name_with_no_letters():
    # An OCR fragment like "-" matches nothing, not even itself.
    assert parse._canon_names([["-"], ["Ledante Walker", "Ledante Walkerg", "Ledante Walker"]]) == {
        "-": "-",
        "Ledante Walker": "Ledante Walker",
        "Ledante Walkerg": "Ledante Walker",
    }


def test_rollback_keeps_bodies_readable(site):
    """A failed meeting rolls back; the next meeting and the next step still read
    their body rows."""
    transport, _ = site

    async def go() -> list[str]:
        engine = create_async_engine(TEST_DB_URL, future=True)
        async with (
            async_sessionmaker(engine, expire_on_commit=False)() as db,
            httpx.AsyncClient(transport=transport) as client,
        ):
            bodies = await ingest.ensure_registry(db)
            ctx = ingest.Ctx(db=db, client=client, use_ocr=True, bodies=bodies)
            await ctx.rollback()
            # Lazy loads raise under asyncio, so an expired row would fail here.
            ids = [str(b.id) for b in bodies.values()]
        await engine.dispose()
        return ids

    assert all(asyncio.run(go()))


def test_pc_vote_list_drops_a_run_on_paragraph():
    text = (
        "Ayes: Commissioner Walker, Commissioner Smith Nays: None Absent: Commissioner Lee"
        " and the commission then heard the next item on the agenda about the rezoning"
    )
    lists = parse._pc_vote_lists(text)
    assert lists["yes"] == ["Walker", "Smith"]
    assert lists["absent"] == []
