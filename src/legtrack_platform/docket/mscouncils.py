"""Collectors for two Mississippi County city councils: Blytheville and Osceola.

The parsers live in ``collectors/blytheville.py`` and ``collectors/osceola.py``;
this module fetches, groups documents by meeting and stores them with the
helpers in ``ingest.py``. Each meeting is written in its own transaction.

Both cities post files under new names when they change them, so a document
whose text we already hold is not downloaded again.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from urllib.parse import urljoin

import httpx
from sqlalchemy import select

from . import ocr
from .collectors import blytheville, osceola
from .collectors.civicplus import ParsedItem
from .ingest import (
    Ctx,
    Doc,
    fetch,
    geocode_location,
    get_doc,
    has_outcomes,
    members_by_key,
    store_items,
    store_meeting,
    store_members,
    store_outcome,
)
from .models import LocalBody, LocalMember, LocalSourceDocument
from .parsing import local_dt

log = logging.getLogger("docket.mscouncils")

MSCO_FROM_YEAR = int(os.environ.get("DOCKET_MSCO_FROM_YEAR", "2025"))
MSCO_DELAY_SECONDS = float(os.environ.get("DOCKET_MSCO_DELAY_SECONDS", "3"))

BLY_BASE = "https://cityofblytheville.gov"
BLY_LIST = f"{BLY_BASE}/government/agendas-minutes"
BLY_ROSTER = f"{BLY_BASE}/government/city-council"
BLY_PUBLISHER = "City of Blytheville"
BLY_SUFFIX = ", Blytheville, AR"

OSC_BASE = "https://osceolaar.org"
OSC_PUBLISHER = "City of Osceola"
OSC_SUFFIX = ", Osceola, AR"
# A packet's agenda and the previous meeting's minutes are in its first pages;
# the rest is reports and exhibits.
OSC_MAX_PAGES = 40


@dataclass
class _Meeting:
    # Source ids are kept as values: a rollback expires the ORM rows.
    agenda: blytheville.BlyAgenda | osceola.OscAgenda | None = None
    agenda_sid: uuid.UUID | None = None
    agenda_rank: tuple = ()
    minutes: blytheville.BlyMinutes | osceola.OscMinutes | None = None
    minutes_sid: uuid.UUID | None = None
    minutes_changed: bool = False


@contextlib.contextmanager
def _city(ctx: Ctx, suffix: str) -> Iterator[None]:
    """Geocode addresses without a city in this city, not Russellville."""
    old = ctx.city_suffix
    ctx.city_suffix = suffix
    try:
        yield
    finally:
        ctx.city_suffix = old


async def _stored(ctx: Ctx, url: str) -> Doc | None:
    old = (
        await ctx.db.execute(select(LocalSourceDocument).where(LocalSourceDocument.url == url))
    ).scalar_one_or_none()
    if old is not None and old.text:
        return Doc(source=old, content=b"", changed=False, text=old.text)
    return None


# ---------------------------------------------------------------------------
# Blytheville
# ---------------------------------------------------------------------------


def _docx(content: bytes) -> tuple[str | None, str | None]:
    return blytheville.docx_text(content), "docx"


async def run_blytheville(ctx: Ctx) -> None:
    body = ctx.bodies["blytheville-city-council"]
    with _city(ctx, BLY_SUFFIX):
        await _blytheville_roster(ctx, body)
        await asyncio.sleep(MSCO_DELAY_SECONDS)
        content, _ = await fetch(ctx.client, BLY_LIST)
        rows = blytheville.parse_list(content.decode("utf-8", "replace"), MSCO_FROM_YEAR)
        meetings: dict[str, _Meeting] = {}
        for row in sorted(rows, key=lambda r: (r.row_date or date.min, r.posted or date.min)):
            try:
                doc = await _blytheville_doc(ctx, row)
            except httpx.HTTPError:
                await ctx.rollback()
                log.exception("Blytheville document %s failed", row.url)
                ctx.bump("errors")
                continue
            if not doc.text:
                continue
            if row.is_minutes:
                mins = blytheville.parse_minutes(doc.text)
                if mins is None:
                    ctx.bump("unparsed")
                    continue
                m = meetings.setdefault(
                    blytheville.meeting_key(mins.meeting_date, mins.special), _Meeting()
                )
                if m.minutes is None:
                    m.minutes, m.minutes_sid, m.minutes_changed = mins, doc.source.id, doc.changed
                continue
            agenda = blytheville.parse_agenda(doc.text)
            if agenda is None:
                ctx.bump("unparsed")
                continue
            m = meetings.setdefault(
                blytheville.meeting_key(agenda.meeting_date, agenda.special), _Meeting()
            )
            # An amended agenda replaces the first one; otherwise the latest posted stands.
            rank = ("amended" in row.title.lower(), row.posted or date.min)
            if m.agenda is None or rank >= m.agenda_rank:
                m.agenda, m.agenda_sid, m.agenda_rank = agenda, doc.source.id, rank
        log.info("Blytheville: %d meetings", len(meetings))
        await _store_all(ctx, body, meetings, lambda a, b: blytheville.match_minutes(a, b))


async def _blytheville_roster(ctx: Ctx, body: LocalBody) -> None:
    roster = await get_doc(
        ctx,
        BLY_ROSTER,
        kind="roster",
        title="Blytheville City Council",
        publisher=BLY_PUBLISHER,
        pdf=False,
    )
    people = blytheville.parse_roster(roster.content.decode("utf-8", "replace"))
    if people:
        await store_members(
            ctx,
            body,
            [
                {
                    "full_name": p.full_name,
                    "role": "Council Member",
                    "seat_kind": "ward",
                    "seat_number": p.seat_number,
                    "seat_label": f"Ward {p.seat_number}, Position {p.position}",
                }
                for p in people
            ],
            roster.source.id,
        )
        body.seat_count = len(people)
        body.roster_source_id = roster.source.id
    await ctx.db.commit()


async def _blytheville_doc(ctx: Ctx, row: blytheville.ListRow) -> Doc:
    url = urljoin(BLY_LIST, row.url)
    doc = await _stored(ctx, url)
    if doc is not None:
        return doc
    await asyncio.sleep(MSCO_DELAY_SECONDS)
    is_docx = url.lower().split("?")[0].endswith(".docx")
    doc = await get_doc(
        ctx,
        url,
        kind="minutes" if row.is_minutes else "agenda",
        title=row.title,
        publisher=BLY_PUBLISHER,
        published_at=local_dt(row.posted, time(0)) if row.posted else None,
        pdf=not is_docx,
        read_text=_docx if is_docx else None,
    )
    await ctx.db.commit()
    return doc


# ---------------------------------------------------------------------------
# Osceola
# ---------------------------------------------------------------------------


def _packet_text(use_ocr: bool) -> Callable[[bytes], tuple[str | None, str | None]]:
    def read(content: bytes) -> tuple[str | None, str | None]:
        text = ocr.pdf_text(content, last_page=OSC_MAX_PAGES)
        if ocr.has_text_layer(text):
            return text, "pdf_text"
        if use_ocr and ocr.ocr_available():
            return ocr.ocr_pdf_until(content, osceola.read_enough, OSC_MAX_PAGES), "ocr"
        return None, None

    return read


def osceola_pages(today: date) -> list[str]:
    return [f"{OSC_BASE}/{y}-public-documents" for y in range(MSCO_FROM_YEAR, today.year + 1)]


async def run_osceola(ctx: Ctx) -> None:
    body = ctx.bodies["osceola-city-council"]
    with _city(ctx, OSC_SUFFIX):
        links: list[osceola.PacketLink] = []
        for page in osceola_pages(datetime.now().date()):
            await asyncio.sleep(MSCO_DELAY_SECONDS)
            try:
                content, _ = await fetch(ctx.client, page)
            except httpx.HTTPStatusError as exc:
                # Next year's page does not exist until the city makes it.
                if exc.response.status_code == 404:
                    continue
                raise
            seen = {x.url for x in links}
            links += [
                x
                for x in osceola.parse_links(content.decode("utf-8", "replace"))
                if x.url not in seen
            ]
        meetings: dict[str, _Meeting] = {}
        for link in links:
            try:
                doc = await _osceola_packet(ctx, link)
            except httpx.HTTPError:
                await ctx.rollback()
                log.exception("Osceola packet %s failed", link.url)
                ctx.bump("errors")
                continue
            if not doc.text:
                continue
            agenda, minutes = osceola.parse_packet(doc.text)
            if agenda is not None:
                m = meetings.setdefault(
                    blytheville.meeting_key(agenda.meeting_date, agenda.special), _Meeting()
                )
                if m.agenda is None:
                    m.agenda, m.agenda_sid = agenda, doc.source.id
            for mins in minutes:
                m = meetings.setdefault(
                    blytheville.meeting_key(mins.meeting_date, mins.special), _Meeting()
                )
                # A later packet sometimes reprints the same minutes; the first one stands.
                if m.minutes is None:
                    m.minutes, m.minutes_sid, m.minutes_changed = mins, doc.source.id, doc.changed
        log.info("Osceola: %d meetings in packets", len(meetings))
        await _store_all(ctx, body, meetings, osceola.match)


async def _osceola_packet(ctx: Ctx, link: osceola.PacketLink) -> Doc:
    doc = await _stored(ctx, link.url)
    if doc is not None:
        return doc
    await asyncio.sleep(MSCO_DELAY_SECONDS)
    doc = await get_doc(
        ctx,
        link.url,
        kind="agenda_packet",
        title=link.label,
        publisher=OSC_PUBLISHER,
        read_text=_packet_text(ctx.use_ocr),
    )
    await ctx.db.commit()
    return doc


# ---------------------------------------------------------------------------
# Storing (both cities)
# ---------------------------------------------------------------------------


Matcher = Callable[[list[ParsedItem], list[ParsedItem]], dict[str, str]]


async def _store_all(
    ctx: Ctx, body: LocalBody, meetings: dict[str, _Meeting], matcher: Matcher
) -> None:
    members = await members_by_key(ctx.db, body)
    for key, m in sorted(meetings.items()):
        if m.agenda is None and m.minutes is None:
            continue
        date_of = (m.agenda or m.minutes).meeting_date
        if date_of.year < MSCO_FROM_YEAR:
            continue
        try:
            await store_council_meeting(ctx, body, key, m, members, matcher)
            await ctx.db.commit()
        except Exception:
            await ctx.rollback()
            log.exception("%s meeting %s failed", body.slug, key)
            ctx.bump("errors")
            members = await members_by_key(ctx.db, body)


async def _location(ctx: Ctx, m: _Meeting) -> dict | None:
    a = m.agenda
    sid = m.agenda_sid or m.minutes_sid
    if isinstance(a, osceola.OscAgenda) and a.location_address:
        return await geocode_location(ctx, a.location_address, osceola.LOCATION_NAME, sid)
    if isinstance(a, blytheville.BlyAgenda) and a.location:
        # A building name only ("Ritz Civic Center"); no address is printed.
        return {
            "name": a.location,
            "address": None,
            "lat": None,
            "lng": None,
            "geocoded": False,
            "source_id": str(sid),
        }
    return None


async def store_council_meeting(
    ctx: Ctx,
    body: LocalBody,
    key: str,
    m: _Meeting,
    members: dict[str, LocalMember],
    matcher: Matcher,
) -> None:
    a, mins = m.agenda, m.minutes
    special = a.special if a else mins.special
    meeting = await store_meeting(
        ctx,
        body,
        external_key=key,
        title=a.title
        if a
        else ("Special City Council Meeting" if special else "Regular City Council Meeting"),
        meeting_date=a.meeting_date if a else mins.meeting_date,
        start=a.start_time if a else mins.start_time,
        status="held" if mins else None,
        location=await _location(ctx, m),
        agenda_source_id=m.agenda_sid,
        minutes_source_id=m.minutes_sid,
        video=None,
    )
    agenda_items = list(a.items) if a else []
    matched: dict[str, str] = {}
    extra: list[ParsedItem] = []
    if mins:
        matched = matcher(agenda_items, mins.items) if a else {}
        # Decisions the agenda did not list, or every minutes item when no
        # agenda was posted.
        extra = [
            replace(it, ordinal=len(agenda_items) + n + 1)
            for n, it in enumerate(
                x for x in mins.items if x.item_key not in matched and (x.kind == "action" or not a)
            )
        ]
    rows = await store_items(
        ctx,
        meeting,
        agenda_items + extra,
        m.agenda_sid,
        item_sources={it.item_key: m.minutes_sid for it in extra},
    )
    if mins is None:
        return
    if not (ctx.reparse_outcomes or m.minutes_changed or not await has_outcomes(ctx.db, meeting)):
        return
    for mkey, oc in mins.outcomes.items():
        row = rows.get(matched.get(mkey, mkey))
        if row is None:
            continue
        await store_outcome(
            ctx,
            row,
            oc,
            source_kind="minutes",
            source_id=m.minutes_sid,
            decided_on=mins.meeting_date,
            members=members,
        )
