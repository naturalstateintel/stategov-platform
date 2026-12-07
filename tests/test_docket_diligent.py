"""Hot Springs and Little Rock school boards on Diligent Community.

Every fixture was fetched from the live portals (hssd. and
lrsd.community.diligentoneplatform.com) on 2026-10-20: the meetings listing,
the document lists of four meetings (their agendas, and Little Rock's minutes,
come inline), the HTML copies of two Hot Springs minutes and one Little Rock
minutes, and Little Rock's members page. diligent_hssd_minutes_10052.txt.gz is
pdftotext -layout output of the Aug 18, 2026 Hot Springs minutes PDF, which has
no HTML copy and carries the July minutes appended after its own.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import re
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.docket import ingest, ingest_diligent, store
from legtrack_platform.docket.collectors import diligent
from legtrack_platform.docket.models import (
    LocalAgendaItem,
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
HSSD_BOARD = ['Lonell "Dino" Lenox', "Linda White", "Cindy Rogers", "Barbara Ellis-Erby"]


def _gz(name: str) -> str:
    return gzip.decompress((FIX / name).read_bytes()).decode("utf-8")


def _docs(site: str, meeting_id: int) -> diligent.DiligentDocs:
    return diligent.parse_documents(json.loads(_gz(f"diligent_{site}_docs_{meeting_id}.json.gz")))


def _outcomes(items, minutes) -> dict[str, diligent.ParsedOutcome]:
    found = diligent.match_items(items, minutes)
    return {it.number: found[it.item_key] for it in items if it.item_key in found}


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------


def test_meetings_listing():
    meetings = diligent.parse_meetings(json.loads(_gz("diligent_hssd_meetings.json.gz")))
    assert len(meetings) == 31
    m = next(m for m in meetings if m.meeting_id == 105)
    assert m.title == "School Board - Jul 21 2026"
    assert m.meeting_type == "School Board"
    assert (m.start_time.hour, m.start_time.minute) == (17, 0)
    assert m.location == "400 Linwood Avenue, Hot Springs, Arkansas"
    assert meetings == sorted(meetings, key=lambda m: (m.meeting_date, m.meeting_id))


def test_documents_pick_agenda_and_minutes():
    # Hot Springs: the minutes PDF points at an HTML copy.
    docs = _docs("hssd", 105)
    assert (docs.agenda_id, docs.minutes_id, docs.minutes_pdf) == (9534, 9992, False)
    assert docs.agenda_html.startswith("<") and docs.minutes_html is None
    # No copy: the PDF itself.
    docs = _docs("hssd", 106)
    assert (docs.minutes_id, docs.minutes_pdf) == (10052, True)
    # Little Rock: minutes inline.
    docs = _docs("lrsd", 229)
    assert (docs.agenda_id, docs.minutes_id) == (28688, 29051)
    assert docs.minutes_html.startswith("<")


def test_hssd_agenda_outline():
    items = diligent.parse_agenda(_docs("hssd", 105).agenda_html)
    assert len(items) == 19
    by_number = {it.number: it for it in items}
    assert by_number["VI.B"].title == "Approval of Financial Report (Strategic Action 3)"
    assert by_number["VI.B"].section == "Items of Action"
    assert by_number["VI.B"].kind == "action"
    assert by_number["I"].kind == "procedural"
    assert by_number["VII"].title == "Informational"
    # A heading with items under it is not an item itself.
    assert "VI" not in by_number
    assert len({it.item_key for it in items}) == len(items)


def test_hssd_minutes_named_votes_with_an_absent_member():
    items = diligent.parse_agenda(_docs("hssd", 105).agenda_html)
    minutes = diligent.parse_minutes_html(_gz("diligent_hssd_doc_9992.html.gz"))
    assert minutes.present == HSSD_BOARD
    assert minutes.absent == ["Doug Jones"]
    got = _outcomes(items, minutes)
    assert set(got) == {f"VI.{c}" for c in "ABCDEFGHI"} | {"IX", "X"}
    oc = got["VI.B"]
    assert (oc.status, oc.label, oc.vote_kind, oc.yes, oc.no, oc.absent) == (
        "passed",
        "Passed 4-0",
        "named",
        4,
        0,
        1,
    )
    assert oc.roll == [(n, "yes") for n in HSSD_BOARD] + [("Doug Jones", "absent")]


def test_hssd_2025_minutes_number_items_differently():
    # May 2025 minutes number items "6.1", "6.2" where the agenda says "VI.A":
    # they still match by title, a recusal counts as abstaining, and a bare
    # "Passed" keeps the outcome without a count.
    items = diligent.parse_agenda(_docs("hssd", 82).agenda_html)
    got = _outcomes(items, diligent.parse_minutes_html(_gz("diligent_hssd_doc_8222.html.gz")))
    assert len(got) == 15
    recused = got["VI.J"]
    assert (recused.label, recused.yes, recused.no, recused.abstain) == ("Passed 3-0", 3, 0, 1)
    assert ("Debbie Ugbade", "abstain") in recused.roll
    bare = got["VI.H"]
    assert (bare.status, bare.label, bare.vote_kind, bare.roll) == ("passed", "Passed", None, [])


def test_hssd_minutes_pdf_text_stops_at_appended_minutes():
    items = diligent.parse_agenda(_docs("hssd", 106).agenda_html)
    minutes = diligent.parse_minutes_text(_gz("diligent_hssd_minutes_10052.txt.gz"))
    assert minutes.present == [*HSSD_BOARD, "Doug Jones"]
    assert minutes.titles["VI.A"].startswith("Approval of Minutes: July 21, 2026")
    got = _outcomes(items, minutes)
    # Ten motions, all 5-0; the appended July minutes (4-0) are not read.
    assert len(got) == 10
    assert {oc.label for oc in got.values()} == {"Passed 5-0"}
    assert all(oc.vote_kind == "named" and len(oc.roll) == 5 for oc in got.values())


def test_lrsd_minutes_split_vote_and_consent_items():
    docs = _docs("lrsd", 229)
    items = diligent.parse_agenda(docs.agenda_html)
    assert len(items) == 25
    assert {it.number for it in items if it.section == "Consent Agenda Items"} == {
        "5.1",
        "5.2",
        "5.3",
        "5.4",
        "5.5",
    }
    got = _outcomes(items, diligent.parse_minutes_html(docs.minutes_html))
    assert set(got) == {"5.1", "5.2", "5.3", "5.4", "5.5", "6.2", "6.4", "7.2"}
    split = got["6.4"]
    assert (split.status, split.label, split.vote_kind, split.yes, split.no) == (
        "passed",
        "Passed 5-2",
        "named",
        5,
        2,
    )
    assert sorted(n for n, p in split.roll if p == "no") == ["Anthony Nichols", "Osyrus Bolly"]


def test_lrsd_2025_minutes_for_and_against():
    # 2025 minutes print "FOR" and "AGAINST" without colons.
    items = diligent.parse_agenda(_docs("lrsd", 146).agenda_html)
    got = _outcomes(items, diligent.parse_minutes_html(_gz("diligent_lrsd_doc_24179.html.gz")))
    assert len(got) == 15
    close = got["9.1"]
    assert (close.label, close.vote_kind, close.yes, close.no) == ("Passed 5-4", "named", 5, 4)
    assert sorted(n for n, p in close.roll if p == "no") == [
        "Norma Johnson",
        "Osyrus Bolly",
        "Tony Rose",
        "Vicki Hatter",
    ]


def test_motion_text_shapes():
    unseconded = diligent.parse_motion(
        "I move to table the item. Moved by: Anna Strong The motion did not receive a second.",
        "6.1",
    )
    assert unseconded.outcome.status == "see_source"
    failed = diligent.parse_motion(
        "Motion to approve the contract. Moved by: Vicki Hatter Seconded by: Tony Rose "
        "FOR Vicki Hatter, Tony Rose AGAINST Anna Strong, Joyce Wesley, Michael Mason, "
        "Evelyn Callaway, Norma Johnson, Greg Adams, Osyrus Bolly Denied 2-7",
        "7.1",
    )
    assert (failed.outcome.status, failed.outcome.label, failed.outcome.vote_kind) == (
        "failed",
        "Failed 2-7",
        "named",
    )
    rules = diligent.parse_motion(
        "I move to suspend the rules. Moved by: Greg Adams; seconded by: Anna Strong Carried 7-0",
        "6.4",
    )
    assert rules.main is False


def test_lrsd_roster_zones():
    people = {
        p["full_name"]: p for p in diligent.parse_roster(_gz("diligent_lrsd_members.html.gz"), 7)
    }
    assert len(people) == 7
    assert people["Anna Strong"]["seat_kind"] == "school_zone"
    assert people["Anna Strong"]["seat_number"] == "5"
    assert people["Osyrus Bolly"]["seat_number"] == "2"
    # Zone 8 is not on the state's 7-zone map: kept as a label only.
    adams = people["Greg Adams"]
    assert (adams["seat_kind"], adams["seat_number"], adams["seat_label"]) == (None, None, "Zone 8")
    assert people["Eugene Krupitsky"]["seat_kind"] is None


# ---------------------------------------------------------------------------
# Ingest step
# ---------------------------------------------------------------------------


async def _no_sleep(_seconds: float) -> None:
    return None


async def _truncate() -> None:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.execute(text(f"truncate {_LOCAL_TABLES} cascade"))
    await engine.dispose()


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(ingest_diligent, "DILIGENT_DELAY_SECONDS", 0)
    monkeypatch.setattr(store, "_sleep", _no_sleep)
    # The PDF fixture is its pdftotext output.
    monkeypatch.setattr(ingest.ocr, "pdf_text", lambda content: content.decode())
    monkeypatch.setattr(ingest.ocr, "has_text_layer", lambda t: bool(t))
    monkeypatch.setattr(ingest.ocr, "pdf_created_at", lambda content: None)
    asyncio.run(_truncate())
    yield
    asyncio.run(_truncate())


def _portal(site: str, meeting_ids: set[int], seen: list[str]):
    """The site's portal, serving the fixtures for these meetings only."""
    rows = [
        r for r in json.loads(_gz(f"diligent_{site}_meetings.json.gz")) if r["Id"] in meeting_ids
    ]
    files = {
        "/portal/members.aspx": ("diligent_lrsd_members.html.gz", "text/html"),
        "/document/9992/": ("diligent_hssd_doc_9992.html.gz", "text/html"),
        "/document/10052/": ("diligent_hssd_minutes_10052.txt.gz", "application/pdf"),
        "/document/24179/": ("diligent_lrsd_doc_24179.html.gz", "text/html"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen.append(path)
        if path.endswith("/meetings"):
            return httpx.Response(200, json=rows)
        m = re.search(r"/meetings/(\d+)/meetingDocuments$", path)
        if m:
            return httpx.Response(200, content=_gz(f"diligent_{site}_docs_{m.group(1)}.json.gz"))
        if path in files:
            name, ctype = files[path]
            return httpx.Response(200, content=_gz(name), headers={"content-type": ctype})
        raise httpx.ConnectError("connection refused", request=request)

    return httpx.MockTransport(handler)


async def _run(step: str, site: str, meeting_ids: set[int], seen: list[str]) -> dict[str, int]:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with (
        async_sessionmaker(engine, expire_on_commit=False)() as session,
        httpx.AsyncClient(transport=_portal(site, meeting_ids, seen)) as client,
    ):
        bodies = await ingest.ensure_registry(session)
        ctx = ingest.Ctx(db=session, client=client, use_ocr=False, bodies=bodies)
        await ingest.checked(
            ctx, step, lambda: ingest_diligent.run_diligent(ctx, ingest.STEP_BODY[step])
        )
    await engine.dispose()
    return ctx.stats


async def _snapshot(slug: str) -> dict:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with async_sessionmaker(engine)() as session:
        from legtrack_platform.docket.models import LocalBody

        body = (await session.execute(select(LocalBody).where(LocalBody.slug == slug))).scalar_one()
        meetings = (
            (await session.execute(select(LocalMeeting).where(LocalMeeting.body_id == body.id)))
            .scalars()
            .all()
        )
        outcomes = (
            await session.execute(
                select(LocalMeeting.external_key, LocalAgendaItem.number, LocalOutcome)
                .join(LocalAgendaItem, LocalAgendaItem.meeting_id == LocalMeeting.id)
                .join(LocalOutcome, LocalOutcome.item_id == LocalAgendaItem.id)
                .where(LocalMeeting.body_id == body.id)
            )
        ).all()
        votes = (
            await session.execute(
                select(LocalMeeting.external_key, LocalAgendaItem.number, LocalRollCallVote)
                .join(LocalAgendaItem, LocalAgendaItem.meeting_id == LocalMeeting.id)
                .join(LocalRollCallVote, LocalRollCallVote.item_id == LocalAgendaItem.id)
                .where(LocalMeeting.body_id == body.id)
            )
        ).all()
        members = (
            (
                await session.execute(
                    select(LocalMember).where(
                        LocalMember.body_id == body.id, LocalMember.active.is_(True)
                    )
                )
            )
            .scalars()
            .all()
        )
    await engine.dispose()
    return {
        "body": body,
        "meetings": {m.external_key: m for m in meetings},
        "outcomes": {(k, n): oc for k, n, oc in outcomes},
        "votes": votes,
        "members": {m.full_name: m for m in members},
    }


def test_hssd_step_stores_meetings_votes_and_board(db):
    seen: list[str] = []
    asyncio.run(_run("hssd", "hssd", {105, 106}, seen))
    snap = asyncio.run(_snapshot("hssd-school-board"))

    assert set(snap["meetings"]) == {"105", "106"}
    july = snap["meetings"]["105"]
    assert july.status == "held" and july.minutes_source_id and july.agenda_source_id
    assert len([k for k in snap["outcomes"] if k[0] == "105"]) == 11
    assert len([k for k in snap["outcomes"] if k[0] == "106"]) == 10
    oc = snap["outcomes"][("105", "VI.B")]
    assert (oc.label, oc.vote_kind, oc.source_kind) == ("Passed 4-0", "named", "minutes")

    # The board is the latest minutes' attendance; every vote links to it.
    assert set(snap["members"]) == {*HSSD_BOARD, "Doug Jones"}
    assert snap["body"].seat_count == 5
    assert snap["votes"] and all(v.member_id for _, _, v in snap["votes"])
    absent = [
        v for k, n, v in snap["votes"] if (k, n) == ("105", "VI.B") and v.position == "absent"
    ]
    assert [v.name for v in absent] == ["Doug Jones"]
    assert snap["body"].check_status == "ok"


def test_lrsd_step_zones_and_rerun_skips_old_meetings(db, monkeypatch):
    seen: list[str] = []
    asyncio.run(_run("lrsd", "lrsd", {146, 229}, seen))
    snap = asyncio.run(_snapshot("lrsd-school-board"))

    assert set(snap["meetings"]) == {"146", "229"}
    split = snap["outcomes"][("229", "6.4")]
    assert (split.label, split.yes, split.no) == ("Passed 5-2", 5, 2)
    nichols = next(
        v for k, n, v in snap["votes"] if (k, n) == ("229", "6.4") and "Nichols" in v.name
    )
    assert nichols.position == "no"
    assert nichols.member_id == snap["members"]["Anthony Nichols"].id

    strong = snap["members"]["Anna Strong"]
    assert (strong.seat_kind, strong.seat_number) == ("school_zone", "5")
    assert snap["members"]["Greg Adams"].seat_kind is None
    assert snap["body"].seat_count == 7

    # Past meetings already stored with minutes are not read again.
    monkeypatch.setattr(ingest_diligent, "DILIGENT_RECHECK_DAYS", 0)
    seen.clear()
    asyncio.run(_run("lrsd", "lrsd", {146, 229}, seen))
    assert not [p for p in seen if "meetingDocuments" in p or "/document/" in p]
