"""Diligent Community school boards (Hot Springs, Little Rock).

Kept out of ingest.py, which imports this lazily in run_once. One request
lists the meetings since DILIGENT_FROM_YEAR; each meeting then takes one
request for its document list (agenda and minutes HTML come inline) and at
most one more when the minutes are only a PDF or an HTML copy of one. Past
meetings already stored with minutes are not read again.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from datetime import date, datetime, timedelta

from .collectors import diligent
from .ingest import (
    Ctx,
    Doc,
    _status_from_title,
    geocode_location,
    get_doc,
    has_outcomes,
    members_by_key,
    relink_roll_calls,
    store_items,
    store_meeting,
    store_members,
    store_outcome,
    stored_with_minutes,
)
from .parsing import CHICAGO
from .store import fetch

log = logging.getLogger("docket.ingest")

DILIGENT_FROM_YEAR = int(os.environ.get("DOCKET_DILIGENT_FROM_YEAR", "2025"))
DILIGENT_DELAY_SECONDS = float(os.environ.get("DOCKET_DILIGENT_DELAY_SECONDS", "2"))
# Minutes are approved at the next regular meeting and can be corrected then,
# so recent meetings are read again for this long after they are held.
DILIGENT_RECHECK_DAYS = 60
DILIGENT_AHEAD_DAYS = 120


async def _minutes_doc(
    ctx: Ctx, site: diligent.Site, m: diligent.DiligentMeeting, docs: diligent.DiligentDocs
) -> tuple[Doc | None, diligent.ParsedMinutes | None]:
    if docs.minutes_id is None:
        return None, None
    url = diligent.document_url(site.base, docs.minutes_id)
    title = f"{m.title} minutes"
    if docs.minutes_pdf:
        await asyncio.sleep(DILIGENT_DELAY_SECONDS)
        doc = await get_doc(ctx, url, kind="minutes", title=title, publisher=site.publisher)
        return doc, diligent.parse_minutes_text(doc.text) if doc.text else None
    content = docs.minutes_html.encode() if docs.minutes_html else None
    if content is None:
        await asyncio.sleep(DILIGENT_DELAY_SECONDS)
    doc = await get_doc(
        ctx, url, kind="minutes", title=title, publisher=site.publisher, pdf=False, content=content
    )
    return doc, diligent.parse_minutes_html(doc.content.decode("utf-8", "replace"))


async def run_diligent(ctx: Ctx, slug: str) -> None:
    body = ctx.bodies[slug]
    site = diligent.SITES[slug]
    today = datetime.now(CHICAGO).date()
    content, _ = await fetch(
        ctx.client,
        diligent.meetings_url(
            site.base, date(DILIGENT_FROM_YEAR, 1, 1), today + timedelta(days=DILIGENT_AHEAD_DAYS)
        ),
    )
    meetings = [
        m
        for m in diligent.parse_meetings(json.loads(content))
        if m.meeting_type not in site.skip_types
    ]
    log.info("%s: %d Diligent meetings", slug, len(meetings))
    done = await stored_with_minutes(ctx, body)
    recheck_from = today - timedelta(days=DILIGENT_RECHECK_DAYS)
    places: dict[str, dict | None] = {}
    latest: tuple[date, list[str], uuid.UUID] | None = None
    for m in meetings:
        key = str(m.meeting_id)
        if key in done and m.meeting_date < recheck_from and not ctx.reparse_outcomes:
            continue
        try:
            await asyncio.sleep(DILIGENT_DELAY_SECONDS)
            raw, _ = await fetch(ctx.client, diligent.documents_url(site.base, m.meeting_id))
            docs = diligent.parse_documents(json.loads(raw))
            agenda_doc = None
            items = []
            if docs.agenda_html:
                agenda_doc = await get_doc(
                    ctx,
                    diligent.document_url(site.base, docs.agenda_id),
                    kind="agenda",
                    title=f"{m.title} agenda",
                    publisher=site.publisher,
                    pdf=False,
                    content=docs.agenda_html.encode(),
                )
                items = diligent.parse_agenda(docs.agenda_html)
            minutes_doc, minutes = await _minutes_doc(ctx, site, m, docs)
            item_src = agenda_doc.source.id if items else None
            if not items and minutes is not None and minutes.items:
                items, item_src = minutes.items, minutes_doc.source.id
            if m.location and m.location not in places:
                places[m.location] = await geocode_location(
                    ctx, m.location, None, agenda_doc.source.id if agenda_doc else None
                )
            status = _status_from_title(m.title) or ("held" if minutes_doc else None)
            meeting = await store_meeting(
                ctx,
                body,
                external_key=key,
                title=m.title,
                meeting_date=m.meeting_date,
                start=m.start_time,
                status=status,
                location=places.get(m.location) if m.location else None,
                agenda_source_id=agenda_doc.source.id if agenda_doc else None,
                minutes_source_id=minutes_doc.source.id if minutes_doc else None,
                video=None,
            )
            rows = await store_items(ctx, meeting, items, item_src) if items else {}
            if minutes is not None:
                people = minutes.present + minutes.absent
                if people and (latest is None or m.meeting_date > latest[0]):
                    latest = (m.meeting_date, people, minutes_doc.source.id)
                if (
                    ctx.reparse_outcomes
                    or minutes_doc.changed
                    or not await has_outcomes(ctx.db, meeting)
                ):
                    members = await members_by_key(ctx.db, body)
                    for item_key, oc in diligent.match_items(items, minutes).items():
                        if item_key in rows:
                            await store_outcome(
                                ctx,
                                rows[item_key],
                                oc,
                                source_kind="minutes",
                                source_id=minutes_doc.source.id,
                                decided_on=m.meeting_date,
                                members=members,
                            )
            await ctx.db.commit()
        except Exception:
            await ctx.rollback()
            log.exception("diligent %s %s failed", slug, m.meeting_id)
            ctx.bump("errors")
    await _members(ctx, body, site, latest)


async def _members(ctx: Ctx, body, site: diligent.Site, latest) -> None:
    """Little Rock lists its board with zones on a members page. Hot Springs'
    members page is out of date, so its board is whoever the latest minutes
    list as present or absent."""
    if site.roster_url:
        await asyncio.sleep(DILIGENT_DELAY_SECONDS)
        doc = await get_doc(
            ctx,
            site.roster_url,
            kind="roster",
            title=f"{body.name} members",
            publisher=site.publisher,
            pdf=False,
        )
        people = diligent.parse_roster(doc.content.decode("utf-8", "replace"), site.zones)
        source_id = doc.source.id
    elif latest is not None:
        people = [
            {
                "full_name": n,
                "role": None,
                "seat_kind": None,
                "seat_number": None,
                "seat_label": None,
            }
            for n in latest[1]
        ]
        source_id = latest[2]
    else:
        return
    if not people:
        log.warning("%s: no members found", body.slug)
        return
    await store_members(ctx, body, people, source_id)
    body.seat_count = len(people)
    body.roster_source_id = source_id
    await ctx.db.commit()
    await relink_roll_calls(ctx, body)
