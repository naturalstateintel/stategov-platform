"""Little Rock Board of Directors: listing, agenda and roster parsers, and the
"little-rock-board" step against real littlerock.gov pages (fetched 2026-10-20).

The listing fixture is the live page with its rows cut down to three
2025-2026 agendas and one 2024 agenda, which the step must skip.
"""

from __future__ import annotations

import asyncio
import gzip
from datetime import date, datetime, time, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.docket import ingest, ingest_littlerock, store
from legtrack_platform.docket.collectors import littlerock
from legtrack_platform.docket.models import (
    LocalAgendaItem,
    LocalBody,
    LocalMeeting,
    LocalMember,
    LocalOutcome,
)
from legtrack_platform.docket.parsing import CHICAGO

from .conftest import TEST_DB_URL

FIX = Path(__file__).parent / "fixtures" / "docket"
_LOCAL_TABLES = (
    "local_roll_call_votes, local_outcomes, local_agenda_items, local_meetings,"
    " local_members, local_zip_coverage, local_boundaries, local_bodies,"
    " local_jurisdictions, local_change_log, local_source_documents"
)
AGENDAS = {
    date(2026, 10, 20): "littlerock_agenda_2026-10-20.htm.gz",
    date(2026, 4, 28): "littlerock_agenda_2026-04-28.htm.gz",
    date(2025, 4, 15): "littlerock_agenda_2025-04-15.htm.gz",
}


def _gz(name: str) -> bytes:
    return gzip.decompress((FIX / name).read_bytes())


def _agenda(day: date):
    return littlerock.parse_agenda(_gz(AGENDAS[day]))


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------


def test_listing_reads_dates_titles_and_escapes_spaces():
    listed = littlerock.parse_listing(_gz("littlerock_listing.html.gz").decode())
    by_day = {m.meeting_date: m for m in listed}
    assert set(by_day) == {*AGENDAS, date(2024, 12, 17)}
    special = by_day[date(2026, 4, 28)]
    assert special.title == "Little Rock City Board of Directors Special Called Meeting"
    # The page links this file with raw spaces in the path.
    assert " " not in special.url
    assert "AGENDA%20-%20WEB%20-%204-28-2026%20-%20Special%20Called%20Meeting" in special.url
    # Already-escaped links are not escaped twice.
    old = by_day[date(2025, 4, 15)].url
    assert "%2520" not in old and old.endswith("Agenda%20-%20April%2015,%202025.htm")


def test_regular_agenda_items_sections_and_kinds():
    agenda, kind = _agenda(date(2026, 10, 20))
    assert kind == "regular"
    assert (agenda.meeting_date, agenda.start_time) == (date(2026, 10, 20), time(18, 0))
    assert agenda.location_text == "Board Chambers"
    numbers = [it.number for it in agenda.items]
    assert numbers[:5] == ["M-1", "M-2", "M-3", "M-4", "1"]
    assert len(numbers) == len(set(numbers)) == 29
    by_num = {it.number: it for it in agenda.items}
    assert by_num["M-1"].section == "Additions"
    assert by_num["M-1"].title.startswith(
        "To authorize the City Manager to enter into a contract with Symetra Life"
    )
    assert by_num["1"].section == "Consent Items"
    assert by_num["14"].case_numbers == ["Z-5519-B"]
    assert by_num["21"].section == "Public Hearing Items"
    assert by_num["21"].kind == "public_hearing"
    assert by_num["25"].kind == "procedural"
    assert by_num["19"].title.startswith("To establish the 2026 Property Taxation Rate")
    assert "Staff recommends approval" in by_num["1"].text
    assert all(it.item_key == f"num:{it.number}" for it in agenda.items)
    assert [it.ordinal for it in agenda.items] == list(range(1, 30))


def test_special_and_older_agendas():
    special, kind = _agenda(date(2026, 4, 28))
    assert kind == "special"
    assert (special.meeting_date, special.start_time) == (date(2026, 4, 28), time(16, 0))
    assert len(special.items) == 1
    older, kind = _agenda(date(2025, 4, 15))
    assert kind == "regular"
    assert older.meeting_date == date(2025, 4, 15)
    sections = {it.section for it in older.items}
    assert {"Modifications", "Deferrals", "Consent Agenda"} <= sections
    m1 = next(it for it in older.items if it.number == "M-1")
    assert "Little Rock Port Authority" in m1.title


def test_roster_and_mayor():
    people = littlerock.parse_roster(_gz("littlerock_members.html.gz").decode())
    assert [(p["seat_kind"], p["seat_number"]) for p in people] == [
        *[("ward", str(n)) for n in range(1, 8)],
        *[("at_large", str(n)) for n in range(8, 11)],
    ]
    by_seat = {p["seat_label"]: p for p in people}
    assert by_seat["Ward 1"]["full_name"] == "Virgil Miller Jr."
    assert (by_seat["Ward 7"]["full_name"], by_seat["Ward 7"]["role"]) == (
        "B.J. (Brenda) Wyrick",
        "Vice Mayor",
    )
    assert by_seat["Position 10"]["full_name"] == "Joan Adcock"
    assert littlerock.parse_mayor(_gz("littlerock_mayor.html.gz").decode()) == "Frank Scott, Jr."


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
def city(monkeypatch):
    monkeypatch.setattr(ingest_littlerock, "LR_DELAY_SECONDS", 0)
    monkeypatch.setattr(store, "_sleep", _no_sleep)
    asyncio.run(_truncate())
    yield
    asyncio.run(_truncate())


def _site(seen: list[str]):
    listed = littlerock.parse_listing(_gz("littlerock_listing.html.gz").decode())
    pages = {
        littlerock.LISTING: _gz("littlerock_listing.html.gz"),
        littlerock.ROSTER: _gz("littlerock_members.html.gz"),
        littlerock.MAYOR: _gz("littlerock_mayor.html.gz"),
        **{m.url: _gz(AGENDAS[m.meeting_date]) for m in listed if m.meeting_date in AGENDAS},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        if url in pages:
            return httpx.Response(200, content=pages[url], headers={"content-type": "text/html"})
        # The census geocoder and anything else: unavailable.
        return httpx.Response(404)

    return httpx.MockTransport(handler)


async def _run(seen: list[str]) -> tuple[dict[str, int], LocalBody]:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with (
        async_sessionmaker(engine, expire_on_commit=False)() as db,
        httpx.AsyncClient(transport=_site(seen)) as client,
    ):
        bodies = await ingest.ensure_registry(db)
        ctx = ingest.Ctx(db=db, client=client, use_ocr=False, bodies=bodies)
        await ingest.checked(
            ctx, "little-rock-board", lambda: ingest_littlerock.run_little_rock(ctx)
        )
        body = bodies["little-rock-board"]
        await db.refresh(body)
    await engine.dispose()
    return ctx.stats, body


async def _rows():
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
        members = (await db.execute(select(LocalMember))).scalars().all()
        outcomes = (await db.execute(select(LocalOutcome))).scalars().all()
    await engine.dispose()
    return meetings, items, members, outcomes


def test_step_stores_meetings_items_and_roster(city):
    seen: list[str] = []
    stats, body = asyncio.run(_run(seen))
    assert body.check_status == "ok", body.check_note
    assert body.seat_count == 10
    assert stats["members_little-rock-board"] == 11
    meetings, items, members, outcomes = asyncio.run(_rows())

    assert set(meetings) == {"2026-10-20", "2026-04-28-special", "2025-04-15"}
    oct20 = meetings["2026-10-20"]
    assert oct20.title_as_posted == "Board of Directors Meeting"
    assert oct20.time_known and oct20.starts_at.astimezone(CHICAGO).hour == 18
    assert oct20.location["name"] == "Board Chambers, City Hall"
    assert oct20.location["address"].startswith("500 W. Markham St.")
    assert meetings["2026-04-28-special"].title_as_posted == (
        "Board of Directors Special Called Meeting"
    )
    assert meetings["2026-04-28-special"].location is None
    for key, day in (("2026-10-20", date(2026, 10, 20)), ("2025-04-15", date(2025, 4, 15))):
        want = [it.item_key for it in _agenda(day)[0].items]
        assert sorted(i.item_key for k, i in items if k == key) == sorted(want)
    # No minutes are published, so nothing is decided here.
    assert outcomes == []

    seats = {(m.seat_kind, m.seat_number): m for m in members}
    assert seats[("mayor", None)].full_name == "Frank Scott, Jr."
    assert seats[("ward", "7")].role == "Vice Mayor"
    assert seats[("at_large", "9")].full_name == "Antwan Phillips"
    assert not any("12-17-2024" in u for u in seen)


def test_rerun_rereads_only_recent_agendas(city):
    asyncio.run(_run([]))
    seen: list[str] = []
    asyncio.run(_run(seen))
    agendas = [u for u in seen if u.endswith(".htm")]
    # Stored agendas older than the recheck window are not fetched again.
    assert not any("4-28-2026" in u or "4-15-2025" in u for u in agendas)
    recheck_from = datetime.now(CHICAGO).date() - timedelta(days=ingest_littlerock.LR_RECHECK_DAYS)
    assert any("10-20-2026" in u for u in agendas) == (date(2026, 10, 20) >= recheck_from)
