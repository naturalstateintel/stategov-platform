"""Little Rock area collector steps: the city Board of Directors and the
Pulaski County Quorum Court. Wired into ingest.run_once as the
"little-rock-board" and "pulaski-qc" steps; the shared writers live in ingest.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy import select

from . import ingest
from .collectors import littlerock, pulaski
from .collectors.civicplus import ParsedItem
from .models import LocalBody, LocalSourceDocument
from .parsing import CHICAGO
from .store import fetch, get_with_retry, upsert_source

log = logging.getLogger("docket.ingest")

LR_PUBLISHER = "City of Little Rock"
LR_FROM_YEAR = int(os.environ.get("DOCKET_LR_FROM_YEAR", "2025"))
LR_DELAY_SECONDS = float(os.environ.get("DOCKET_LR_DELAY_SECONDS", "3"))
# Agendas are re-read while a meeting is this recent (late additions, deferrals).
LR_RECHECK_DAYS = 14
LR_CITY_HALL = "500 W. Markham St., Little Rock, AR 72201"
LR_TITLES = {
    "regular": "Board of Directors Meeting",
    "special": "Board of Directors Special Called Meeting",
    "reconvened": "Board of Directors Reconvened Meeting",
}

PULASKI_PUBLISHER = "Pulaski County"
PULASKI_QC_PAGE = "https://www.pulaskicounty.net/quorum-court"
PULASKI_ADMIN_BUILDING = "201 S. Broadway, Little Rock, AR"
PULASKI_FROM_YEAR = int(os.environ.get("DOCKET_PULASKI_FROM_YEAR", "2025"))
PULASKI_DELAY_SECONDS = float(os.environ.get("DOCKET_PULASKI_DELAY_SECONDS", "3"))
# Each new scan is OCRed (about a minute for a long set of minutes), so a run
# reads at most this many new or changed documents; the rest wait for the next run.
PULASKI_OCR_PER_RUN = int(os.environ.get("DOCKET_PULASKI_OCR_PER_RUN", "8"))
PULASKI_PAGE = 100
PULASKI_TITLES = {
    "regular": "Quorum Court Regular Meeting",
    "special": "Quorum Court Special Meeting",
    "organizational": "Quorum Court Organizational Meeting",
}


def meeting_key(d: date, kind: str) -> str:
    # A special meeting can fall on the same day as a regular one.
    return d.isoformat() if kind == "regular" else f"{d.isoformat()}-{kind}"


# ---------------------------------------------------------------------------
# Little Rock Board of Directors
# ---------------------------------------------------------------------------


async def run_little_rock(ctx: ingest.Ctx) -> None:
    body = ctx.bodies["little-rock-board"]
    roster = await ingest.get_doc(
        ctx,
        littlerock.ROSTER,
        kind="roster",
        title="Meet Your Board Members",
        publisher=LR_PUBLISHER,
        pdf=False,
    )
    directors = littlerock.parse_roster(roster.content.decode("utf-8", "replace"))
    if directors:
        people = list(directors)
        await asyncio.sleep(LR_DELAY_SECONDS)
        mayor_page = await ingest.get_doc(
            ctx,
            littlerock.MAYOR,
            kind="roster",
            title="Mayor's Office",
            publisher=LR_PUBLISHER,
            pdf=False,
        )
        mayor = littlerock.parse_mayor(mayor_page.content.decode("utf-8", "replace"))
        if mayor:
            people.append(
                {
                    "full_name": mayor,
                    "role": "Mayor",
                    "seat_kind": "mayor",
                    "seat_number": None,
                    "seat_label": "Mayor",
                    "source_id": mayor_page.source.id,
                }
            )
        await ingest.store_members(ctx, body, people, roster.source.id)
        # The mayor presides and votes only to break a tie; the board is ten seats.
        body.seat_count = len(directors)
        body.roster_source_id = roster.source.id
    await ctx.db.commit()

    await asyncio.sleep(LR_DELAY_SECONDS)
    content, _ = await fetch(ctx.client, littlerock.LISTING)
    listed = [
        m
        for m in littlerock.parse_listing(content.decode("utf-8", "replace"))
        if m.meeting_date.year >= LR_FROM_YEAR
    ]
    recheck_from = datetime.now(CHICAGO).date() - timedelta(days=LR_RECHECK_DAYS)
    for m in sorted(listed, key=lambda x: x.meeting_date):
        old = await ctx.db.scalar(
            select(LocalSourceDocument.id).where(LocalSourceDocument.url == m.url)
        )
        if old is not None and m.meeting_date < recheck_from:
            continue
        try:
            await asyncio.sleep(LR_DELAY_SECONDS)
            await store_little_rock_meeting(ctx, body, m)
            await ctx.db.commit()
        except Exception:
            await ctx.rollback()
            log.exception("Little Rock agenda %s failed", m.url)
            ctx.bump("errors")


async def store_little_rock_meeting(
    ctx: ingest.Ctx, body: LocalBody, m: littlerock.LrMeeting
) -> None:
    doc = await ingest.get_doc(
        ctx,
        m.url,
        kind="agenda",
        title=f"{m.title}, {m.meeting_date:%B} {m.meeting_date.day}, {m.meeting_date.year}",
        publisher=LR_PUBLISHER,
        pdf=False,
    )
    agenda, kind = littlerock.parse_agenda(doc.content)
    meeting_date = agenda.meeting_date or m.meeting_date
    location = None
    if agenda.location_text:
        location = await ingest.geocode_location(
            ctx, LR_CITY_HALL, "Board Chambers, City Hall", doc.source.id
        )
    meeting = await ingest.store_meeting(
        ctx,
        body,
        external_key=meeting_key(meeting_date, kind),
        title=LR_TITLES[kind],
        meeting_date=meeting_date,
        start=agenda.start_time,
        status=ingest._status_from_title(m.title),
        location=location,
        agenda_source_id=doc.source.id,
        minutes_source_id=None,
        video=None,
    )
    await ingest.store_items(ctx, meeting, agenda.items, doc.source.id)


# ---------------------------------------------------------------------------
# Pulaski County Quorum Court
# ---------------------------------------------------------------------------


@dataclass
class _QcMeeting:
    # Source ids are kept as values: a rollback expires the ORM rows.
    agenda: pulaski.QcDoc | None = None
    agenda_sid: uuid.UUID | None = None
    minutes: pulaski.QcDoc | None = None
    minutes_sid: uuid.UUID | None = None
    minutes_changed: bool = False


async def pulaski_entries(ctx: ingest.Ctx) -> list[pulaski.LfEntry]:
    """Full-court agendas and minutes from PULASKI_FROM_YEAR on, newest first."""
    await get_with_retry(ctx.client, f"{pulaski.PORTAL}/Welcome.aspx?repo={pulaski.REPO}")
    out: list[pulaski.LfEntry] = []
    for folder in (pulaski.AGENDAS_FOLDER, pulaski.MINUTES_FOLDER):
        start = 0
        while True:
            await asyncio.sleep(PULASKI_DELAY_SECONDS)
            resp = await ctx.client.post(
                f"{pulaski.PORTAL}/FolderListingService.aspx/GetFolderListing2",
                json={
                    "repoName": pulaski.REPO,
                    "folderId": folder,
                    "getNewListing": True,
                    "start": start,
                    "end": start + PULASKI_PAGE,
                    "sortColumn": "",
                    "sortAscending": True,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            page = pulaski.parse_listing(data, folder)
            recent = [e for e in page if (e.year or 0) >= PULASKI_FROM_YEAR]
            out += [e for e in recent if pulaski.is_court_meeting(e)]
            # The folder is listed roughly newest year first; stop at a page
            # with nothing recent in it.
            results = (data.get("data") or {}).get("results") or []
            if not recent or len(results) < PULASKI_PAGE:
                break
            start += PULASKI_PAGE
    return sorted(out, key=lambda e: (e.year or 0, e.created or e.modified), reverse=True)


async def pulaski_text(ctx: ingest.Ctx, e: pulaski.LfEntry, budget: list[int]) -> ingest.Doc | None:
    """The stored OCR text when the file has not changed since we read it,
    else a fresh download and OCR while this run's budget lasts."""
    url = pulaski.file_url(e.entry_id)
    old = (
        await ctx.db.execute(select(LocalSourceDocument).where(LocalSourceDocument.url == url))
    ).scalar_one_or_none()
    if old is not None and old.text and (e.modified is None or old.retrieved_at >= e.modified):
        return ingest.Doc(source=old, content=b"", changed=False, text=old.text)
    if budget[0] <= 0:
        ctx.bump("pulaski_deferred")
        return None
    budget[0] -= 1
    await asyncio.sleep(PULASKI_DELAY_SECONDS)
    folder = "Agenda" if e.folder == pulaski.AGENDAS_FOLDER else "Minutes"
    doc = await ingest.get_doc(
        ctx,
        url,
        kind="agenda" if e.folder == pulaski.AGENDAS_FOLDER else "minutes",
        title=f"{e.name.title()} {folder}",
        publisher=PULASKI_PUBLISHER,
        published_at=e.created,
        file_date=False,
    )
    await ctx.db.commit()
    return doc


async def run_pulaski(ctx: ingest.Ctx) -> None:
    body = ctx.bodies["pulaski-quorum-court"]
    roster = await ingest.get_doc(
        ctx,
        PULASKI_QC_PAGE,
        kind="roster",
        title="Quorum Court",
        publisher=PULASKI_PUBLISHER,
        pdf=False,
    )
    schedule, jps = pulaski.parse_roster(roster.content.decode("utf-8", "replace"))
    if jps:
        await ingest.store_members(
            ctx,
            body,
            [
                {
                    "full_name": name,
                    "role": "Justice of the Peace",
                    "seat_kind": "jp_district",
                    "seat_number": str(district),
                    "seat_label": f"District {district}",
                }
                for name, district in jps
            ],
            roster.source.id,
        )
        body.seat_count = len(jps)
        body.roster_source_id = roster.source.id
    if schedule:
        body.schedule_text = schedule
    await ctx.db.commit()

    budget = [PULASKI_OCR_PER_RUN]
    meetings: dict[str, _QcMeeting] = {}
    for e in await pulaski_entries(ctx):
        try:
            doc = await pulaski_text(ctx, e, budget)
        except httpx.HTTPError:
            await ctx.rollback()
            log.exception("Pulaski document %s failed", e.entry_id)
            ctx.bump("errors")
            continue
        if doc is None or not doc.text:
            continue
        parsed = pulaski.parse_document(doc.text)
        if parsed is None:
            log.warning("Pulaski document %s: no meeting date in the text", e.entry_id)
            continue
        m = meetings.setdefault(meeting_key(parsed.meeting_date, parsed.kind), _QcMeeting())
        # Entries come newest first; a re-posted copy of the same meeting stands.
        if e.folder == pulaski.AGENDAS_FOLDER and m.agenda is None:
            m.agenda, m.agenda_sid = parsed, doc.source.id
        elif e.folder == pulaski.MINUTES_FOLDER and m.minutes is None:
            m.minutes, m.minutes_sid, m.minutes_changed = parsed, doc.source.id, doc.changed
    if ctx.stats.get("pulaski_deferred"):
        log.info("Pulaski: %d documents wait for the next run", ctx.stats["pulaski_deferred"])
    members = await ingest.members_by_key(ctx.db, body)
    for key, m in sorted(meetings.items()):
        try:
            await store_pulaski_meeting(ctx, body, key, m, members)
            await ctx.db.commit()
        except Exception:
            await ctx.rollback()
            log.exception("Pulaski meeting %s failed", key)
            ctx.bump("errors")
            members = await ingest.members_by_key(ctx.db, body)


async def pulaski_video(ctx: ingest.Ctx, url: str, title: str) -> tuple[dict, uuid.UUID]:
    """The court's Swagit recording. No transcript: video.py reads YouTube only."""
    src = await upsert_source(
        ctx.db, url=url, kind="video", title=title, publisher=PULASKI_PUBLISHER
    )
    video = {
        "provider": "swagit",
        "url": url,
        "video_id": url.rsplit("/", 1)[-1],
        "title_as_posted": title,
        "published_at": None,
        "transcript_status": "unavailable",
        "recap": None,
    }
    return video, src.id


async def store_pulaski_meeting(
    ctx: ingest.Ctx, body: LocalBody, key: str, m: _QcMeeting, members
) -> None:
    a, mins = m.agenda, m.minutes
    first = a or mins
    first_sid = m.agenda_sid or m.minutes_sid
    title = PULASKI_TITLES.get(first.kind, PULASKI_TITLES["regular"])
    loc = await ingest.geocode_location(
        ctx,
        PULASKI_ADMIN_BUILDING,
        first.location_text or "County Administration Building",
        first_sid,
    )
    video_url = (mins.video_url if mins else None) or (a.video_url if a else None)
    video = None
    if video_url:
        video = await pulaski_video(
            ctx,
            video_url,
            f"{title}, {first.meeting_date:%B} {first.meeting_date.day}, "
            f"{first.meeting_date.year}",
        )
    meeting = await ingest.store_meeting(
        ctx,
        body,
        external_key=key,
        title=title,
        meeting_date=first.meeting_date,
        start=first.start_time or (mins.start_time if mins else None),
        status="held" if mins else None,
        location=loc,
        agenda_source_id=m.agenda_sid,
        minutes_source_id=m.minutes_sid,
        video=video,
    )
    merged = pulaski.merge(a, mins)
    agenda_keys = {qi.item.item_key for qi in a.items} if a else set()
    items: list[ParsedItem] = [qi.item for qi in merged]
    rows = await ingest.store_items(
        ctx,
        meeting,
        items,
        m.agenda_sid or m.minutes_sid,
        item_sources={it.item_key: m.minutes_sid for it in items if it.item_key not in agenda_keys},
    )
    if mins is None:
        return
    if not (
        ctx.reparse_outcomes or m.minutes_changed or not await ingest.has_outcomes(ctx.db, meeting)
    ):
        return
    for qi in merged:
        row = rows.get(qi.item.item_key)
        if row is None or qi.outcome is None:
            continue
        await ingest.store_outcome(
            ctx,
            row,
            qi.outcome,
            source_kind="minutes",
            source_id=m.minutes_sid,
            decided_on=mins.meeting_date,
            members=members,
        )
