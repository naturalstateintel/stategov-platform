"""Garland County collector steps: Hot Springs Board of Directors, Hot Springs
Planning Commission and Garland County Quorum Court.

All three post to a CivicPlus AgendaCenter. The board and the Quorum Court
post one packet per meeting holding the agenda and the draft minutes of the
meeting before, so each run reads every packet first and then stores each
meeting with its own agenda and the minutes found in a later packet. The
Planning Commission posts an agenda and, after the meeting, scanned minutes.

Packets run to 16 MB. A packet or minutes file for a meeting more than
SETTLED_DAYS past is read from the text already stored instead of downloaded
again, and every download waits GARLAND_DELAY_SECONDS first.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy import select

from .collectors import civicplus
from .collectors import garland as parse
from .ingest import (
    Ctx,
    Doc,
    _status_from_title,
    agenda_center_rows,
    geocode_location,
    get_doc,
    has_outcomes,
    members_by_key,
    relink_roll_calls,
    store_items,
    store_meeting,
    store_members,
    store_outcome,
    video_from_link,
)
from .models import LocalBody, LocalMeeting, LocalMember, LocalSourceDocument
from .parsing import CHICAGO, youtube_id
from .registry import GARLAND_PUBLISHER, HOT_SPRINGS_PUBLISHER

log = logging.getLogger("docket.garland")

HS_AGENDA_CENTER = "https://www.hotspringsar.gov/AgendaCenter"
HS_BOARD_CAT = 1
HS_PC_CAT = 2
HS_ROSTER = "https://www.hotspringsar.gov/223/Board-of-Directors"
GC_AGENDA_CENTER = "https://www.garlandcounty.org/AgendaCenter"
GC_QC_CAT = 2
GC_ROSTER = "https://www.garlandcounty.org/m/directory/department?did=37"
GARLAND_FROM_YEAR = int(os.environ.get("DOCKET_GARLAND_FROM_YEAR", "2025"))
GARLAND_DELAY_SECONDS = float(os.environ.get("DOCKET_GARLAND_DELAY_SECONDS", "3"))
# After this long a meeting's packet and minutes are not expected to change.
SETTLED_DAYS = 21
HS_SUFFIX = ", Hot Springs, AR"
# County items can sit anywhere in the county; without a city the geocoder
# leaves an address unpinned rather than guessing.
GC_SUFFIX = ", AR"


@dataclass
class _Packet:
    row: civicplus.AgendaRow
    doc: Doc
    agenda: parse.GcAgenda | None


@dataclass
class _Minutes:
    minutes: parse.GcMinutes
    source_id: uuid.UUID
    changed: bool
    posted_on: date


@dataclass
class _Run:
    """What one pass over a body's packets found, before anything is stored."""

    packets: list[_Packet] = field(default_factory=list)
    minutes: dict[date, list[_Minutes]] = field(default_factory=dict)


def _today() -> date:
    return datetime.now(CHICAGO).date()


async def read_doc(ctx: Ctx, url: str, *, settled: bool, **kw) -> Doc:
    """A settled document already stored with its text is read from the store;
    anything else is downloaded, after a pause."""
    if settled:
        src = (
            await ctx.db.execute(select(LocalSourceDocument).where(LocalSourceDocument.url == url))
        ).scalar_one_or_none()
        if src is not None and src.text:
            return Doc(source=src, content=b"", changed=False, text=src.text)
    await asyncio.sleep(GARLAND_DELAY_SECONDS)
    return await get_doc(ctx, url, **kw)


def _settled(d: date) -> bool:
    return d < _today() - timedelta(days=SETTLED_DAYS)


async def _location(
    ctx: Ctx, body: LocalBody, key: str, name: str | None, address: str | None, sid, suffix: str
) -> dict | None:
    """The meeting place; an address already geocoded for this meeting is kept."""
    if address:
        old = await ctx.db.scalar(
            select(LocalMeeting.location).where(
                LocalMeeting.body_id == body.id, LocalMeeting.external_key == key
            )
        )
        if old and old.get("address") == address and old.get("name") == name:
            return old
        return await geocode_location(ctx, address, name, sid, suffix)
    if name:
        return {
            "name": name,
            "address": None,
            "lat": None,
            "lng": None,
            "geocoded": False,
            "source_id": str(sid),
        }
    return None


async def _video(ctx: Ctx, body: LocalBody, key: str, url: str | None, publisher: str):
    """The YouTube link on the AgendaCenter row. A video already stored for the
    meeting is not looked up again."""
    if not url or not youtube_id(url):
        return None
    old = await ctx.db.scalar(
        select(LocalMeeting.video).where(
            LocalMeeting.body_id == body.id, LocalMeeting.external_key == key
        )
    )
    if old and old.get("video_id") == youtube_id(url):
        return None
    return await video_from_link(ctx, url, publisher)


async def _read_packets(
    ctx: Ctx, rows: list[civicplus.AgendaRow], publisher: str, agenda_parser, minutes_parser
) -> _Run:
    run = _Run()
    for row in rows:
        try:
            doc = await read_doc(
                ctx,
                row.agenda_url,
                settled=_settled(row.meeting_date),
                kind="agenda",
                title=row.agenda_title,
                publisher=publisher,
                published_at=row.posted_at,
            )
            await ctx.db.commit()
        except httpx.HTTPError:
            await ctx.rollback()
            log.exception("packet %s failed", row.agenda_url)
            ctx.bump("errors")
            continue
        text = doc.text or ""
        run.packets.append(_Packet(row, doc, agenda_parser(text) if text else None))
        for mins in minutes_parser(text):
            run.minutes.setdefault(mins.meeting_date, []).append(
                _Minutes(mins, doc.source.id, doc.changed, row.meeting_date)
            )
    return run


def _minutes_for(run: _Run, p: _Packet) -> _Minutes | None:
    """Minutes of this meeting printed in a later packet. When two sets share a
    date, the one with the agenda's start time; the earliest packet stands."""
    found = [m for m in run.minutes.get(p.row.meeting_date, []) if m.posted_on > p.row.meeting_date]
    if p.agenda and p.agenda.start_time:
        same = [m for m in found if m.minutes.start_time == p.agenda.start_time]
        found = same or found
    return min(found, key=lambda m: m.posted_on) if found else None


async def _store_packet_meeting(
    ctx: Ctx,
    body: LocalBody,
    p: _Packet,
    mins: _Minutes | None,
    *,
    title: str,
    publisher: str,
    suffix: str,
    members: dict[str, LocalMember],
) -> None:
    row, a = p.row, p.agenda
    key = row.file_key
    loc = await _location(
        ctx,
        body,
        key,
        a.location_name if a else None,
        a.location_address if a else None,
        p.doc.source.id,
        suffix,
    )
    video = await _video(ctx, body, key, row.media_url, publisher)
    status = _status_from_title(row.agenda_title) or ("held" if (mins or row.media_url) else None)
    meeting = await store_meeting(
        ctx,
        body,
        external_key=key,
        title=title,
        meeting_date=row.meeting_date,
        start=a.start_time if a else None,
        status=status,
        location=loc,
        agenda_source_id=p.doc.source.id,
        minutes_source_id=mins.source_id if mins else None,
        video=video,
    )
    if a is None:
        # An unreadable agenda leaves the items already stored as they are.
        log.warning("%s %s: no agenda found in %s", body.slug, key, row.agenda_url)
        ctx.notes.append(
            f"The agenda for {row.meeting_date:%B} {row.meeting_date.day} could not be read."
        )
        ctx.bump("errors")
        return
    rows = await store_items(ctx, meeting, a.items, p.doc.source.id, suffix=suffix)
    if mins is None:
        return
    if not (ctx.reparse_outcomes or mins.changed or not await has_outcomes(ctx.db, meeting)):
        return
    for item_key, oc in mins.minutes.outcomes.items():
        item = rows.get(item_key)
        if item is None:
            continue
        await store_outcome(
            ctx,
            item,
            oc,
            source_kind="minutes",
            source_id=mins.source_id,
            decided_on=mins.minutes.meeting_date,
            members=members,
        )


def _special(title: str) -> bool:
    return bool(re.search(r"\bspecial\b", title, re.I))


# ---------------------------------------------------------------------------
# Hot Springs Board of Directors
# ---------------------------------------------------------------------------


async def board_roster(ctx: Ctx, body: LocalBody) -> None:
    doc = await get_doc(
        ctx,
        HS_ROSTER,
        kind="roster",
        title="Board of Directors",
        publisher=HOT_SPRINGS_PUBLISHER,
        pdf=False,
    )
    people = parse.parse_board_roster(doc.content.decode("utf-8", "replace"))
    if not people:
        ctx.notes.append("The Board of Directors page did not list the directors.")
        ctx.bump("errors")
        return
    await store_members(ctx, body, [vars(m) for m in people], doc.source.id)
    # The mayor is elected at large and votes as a member of the board.
    body.seat_count = len(people)
    body.roster_source_id = doc.source.id
    await ctx.db.commit()


async def run_board(ctx: Ctx) -> None:
    body = ctx.bodies["hot-springs-board"]
    await board_roster(ctx, body)
    rows = await agenda_center_rows(
        ctx, HS_BOARD_CAT, base=HS_AGENDA_CENTER, from_year=GARLAND_FROM_YEAR
    )
    log.info("hot-springs-board: %d AgendaCenter rows", len(rows))
    run = await _read_packets(
        ctx, rows, HOT_SPRINGS_PUBLISHER, parse.parse_board_agenda, parse.parse_board_minutes
    )
    members = await members_by_key(ctx.db, body)
    for p in run.packets:
        try:
            mins = _minutes_for(run, p)
            if mins is None:
                mins = await _scanned_board_minutes(ctx, body, p)
            await _store_packet_meeting(
                ctx,
                body,
                p,
                mins,
                title=(
                    "Board of Directors Special Meeting"
                    if _special(p.row.agenda_title)
                    else "Board of Directors Meeting"
                ),
                publisher=HOT_SPRINGS_PUBLISHER,
                suffix=HS_SUFFIX,
                members=members,
            )
            await ctx.db.commit()
        except Exception:
            await ctx.rollback()
            log.exception("hot-springs-board %s failed", p.row.file_key)
            ctx.bump("errors")
            members = await members_by_key(ctx.db, body)
    await relink_roll_calls(ctx, body)


async def _scanned_board_minutes(ctx: Ctx, body: LocalBody, p: _Packet) -> _Minutes | None:
    """Approved minutes posted on the AgendaCenter row (scanned), for meetings
    whose draft minutes are in no packet (2025, when the city posted agendas
    alone)."""
    row = p.row
    if not row.minutes_url or row.meeting_date >= _today() or not ctx.use_ocr:
        return None
    try:
        doc = await read_doc(
            ctx,
            row.minutes_url,
            settled=True,
            kind="minutes",
            title=(
                f"Board of Directors Minutes {row.meeting_date:%B} {row.meeting_date.day},"
                f" {row.meeting_date.year}"
            ),
            publisher=HOT_SPRINGS_PUBLISHER,
            file_date=False,
        )
    except httpx.HTTPError:
        log.exception("board minutes %s failed", row.minutes_url)
        ctx.bump("errors")
        return None
    found = [
        m for m in parse.parse_board_minutes(doc.text or "") if m.meeting_date == row.meeting_date
    ]
    if not found:
        return None
    return _Minutes(found[0], doc.source.id, doc.changed, row.meeting_date)


# ---------------------------------------------------------------------------
# Garland County Quorum Court
# ---------------------------------------------------------------------------


async def qc_roster(ctx: Ctx, body: LocalBody) -> None:
    doc = await get_doc(
        ctx,
        GC_ROSTER,
        kind="roster",
        title="Quorum Court",
        publisher=GARLAND_PUBLISHER,
        pdf=False,
    )
    people = parse.parse_qc_roster(doc.content.decode("utf-8", "replace"))
    if not people:
        ctx.notes.append("The county directory did not list the justices of the peace.")
        ctx.bump("errors")
        return
    await store_members(ctx, body, [vars(m) for m in people], doc.source.id)
    body.seat_count = len(people)
    body.roster_source_id = doc.source.id
    await ctx.db.commit()


async def run_quorum_court(ctx: Ctx) -> None:
    body = ctx.bodies["garland-quorum-court"]
    await qc_roster(ctx, body)
    rows = await agenda_center_rows(
        ctx, GC_QC_CAT, base=GC_AGENDA_CENTER, from_year=GARLAND_FROM_YEAR
    )
    log.info("garland-quorum-court: %d AgendaCenter rows", len(rows))
    run = await _read_packets(
        ctx, rows, GARLAND_PUBLISHER, parse.parse_qc_agenda, parse.parse_qc_minutes
    )
    members = await members_by_key(ctx.db, body)
    for p in run.packets:
        try:
            await _store_packet_meeting(
                ctx,
                body,
                p,
                _minutes_for(run, p),
                title=(
                    "Special Quorum Court Meeting"
                    if _special(p.row.agenda_title)
                    else "Quorum Court Meeting"
                ),
                publisher=GARLAND_PUBLISHER,
                suffix=GC_SUFFIX,
                members=members,
            )
            await ctx.db.commit()
        except Exception:
            await ctx.rollback()
            log.exception("garland-quorum-court %s failed", p.row.file_key)
            ctx.bump("errors")
            members = await members_by_key(ctx.db, body)
    await relink_roll_calls(ctx, body)


# ---------------------------------------------------------------------------
# Hot Springs Planning Commission
# ---------------------------------------------------------------------------


async def run_pc(ctx: Ctx) -> None:
    body = ctx.bodies["hot-springs-planning-commission"]
    rows = await agenda_center_rows(
        ctx, HS_PC_CAT, base=HS_AGENDA_CENTER, from_year=GARLAND_FROM_YEAR
    )
    log.info("hot-springs-planning-commission: %d AgendaCenter rows", len(rows))
    for row in rows:
        try:
            await _store_pc_meeting(ctx, body, row)
            await ctx.db.commit()
        except Exception:
            await ctx.rollback()
            log.exception("hot-springs-planning-commission %s failed", row.file_key)
            ctx.bump("errors")


async def _store_pc_meeting(ctx: Ctx, body: LocalBody, row: civicplus.AgendaRow) -> None:
    settled = _settled(row.meeting_date)
    agenda_doc = await read_doc(
        ctx,
        row.agenda_url,
        settled=settled,
        kind="agenda",
        title=row.agenda_title,
        publisher=HOT_SPRINGS_PUBLISHER,
        published_at=row.posted_at,
    )
    a = parse.parse_pc_agenda(agenda_doc.text or "")
    mins_doc = None
    if row.minutes_url and row.meeting_date < _today() and ctx.use_ocr:
        mins_doc = await read_doc(
            ctx,
            row.minutes_url,
            settled=settled,
            kind="minutes",
            title=(
                f"Planning Commission Minutes {row.meeting_date:%B} {row.meeting_date.day},"
                f" {row.meeting_date.year}"
            ),
            publisher=HOT_SPRINGS_PUBLISHER,
            file_date=False,
        )
    mins = parse.parse_pc_minutes(mins_doc.text) if mins_doc and mins_doc.text else None
    if mins is not None and mins.meeting_date != row.meeting_date:
        log.warning("PC minutes %s are dated %s", row.minutes_url, mins.meeting_date)
        mins = None
    key = row.file_key
    loc = await _location(
        ctx,
        body,
        key,
        a.location_name if a else None,
        a.location_address if a else None,
        agenda_doc.source.id,
        HS_SUFFIX,
    )
    meeting = await store_meeting(
        ctx,
        body,
        external_key=key,
        title="Planning Commission Meeting",
        meeting_date=row.meeting_date,
        start=a.start_time if a else None,
        status=_status_from_title(row.agenda_title) or ("held" if mins else None),
        location=loc,
        agenda_source_id=agenda_doc.source.id,
        minutes_source_id=mins_doc.source.id if mins else None,
        video=None,
    )
    if a is None:
        if agenda_doc.text or ctx.use_ocr:
            ctx.notes.append(
                f"The agenda for {row.meeting_date:%B} {row.meeting_date.day} could not be read."
            )
            ctx.bump("errors")
        return
    items = await store_items(ctx, meeting, a.items, agenda_doc.source.id, suffix=HS_SUFFIX)
    if mins is None:
        return
    if not (ctx.reparse_outcomes or mins_doc.changed or not await has_outcomes(ctx.db, meeting)):
        return
    for item_key, oc in mins.outcomes.items():
        item = items.get(item_key)
        if item is None:
            continue
        await store_outcome(
            ctx,
            item,
            oc,
            source_kind="minutes",
            source_id=mins_doc.source.id,
            decided_on=mins.meeting_date,
            members={},
        )
