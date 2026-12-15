"""Live hearings API: what is in session right now, for every app.

`GET /api/live/hearings` separates verified live Arkansas hearings from pending ones, each
with the current agenda item, the live stream and its scheduled meeting.
When nothing is live, `next` names what is scheduled. `source_ok` false
means the live read failed: callers treat that as unknown, never as
"nothing live". specs/legacy-feature-port.md section 1.

Answers come from the reader's cache (stale-while-revalidate, see
`live_hearings.LiveReader`). `as_of` is when the oldest SLIQ read behind the
answer was made; no read older than a minute is served, so stale data turns
into `source_ok` false rather than an old answer passed off as current.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import live_activity, live_hearings
from ..db import get_session
from ..models import Committee, ScheduledMeeting, Session
from ..visibility import all_hidden_refs
from .hearings import CommitteeInfo, _committee_info

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["live"])

# Meetings more than this far ahead are not polled yet.
_POLL_AHEAD = timedelta(hours=2)


class LiveItem(BaseModel):
    text: str
    label: str
    bill: str | None
    start_time: str


class AgendaEntry(BaseModel):
    label: str
    bill: str | None
    start_time: str | None


class LiveStream(BaseModel):
    hls_url: str | None
    page_url: str


class LiveHearing(BaseModel):
    scheduled_meeting_id: UUID | None
    arkleg_meeting_id: str | None
    arkleg_hearing_slug: str | None
    meeting_date: datetime | None
    committee: CommitteeInfo | None
    description: str | None
    location: str | None
    chamber: str | None
    title: str
    status: str
    provider_status: str
    activity: live_activity.Decision
    current_item: LiveItem | None
    agenda: list[AgendaEntry]
    stream: LiveStream
    sliq_content_id: str


class UpcomingMeeting(BaseModel):
    scheduled_meeting_id: UUID
    arkleg_meeting_id: str
    meeting_date: datetime
    committee: CommitteeInfo | None
    description: str | None
    location: str | None


class LiveHearingsOut(BaseModel):
    as_of: datetime
    source_ok: bool
    live: list[LiveHearing]
    pending: list[LiveHearing]
    unavailable_ids: list[UUID]
    ended_ids: list[UUID]
    next: list[UpcomingMeeting]


def _chamber(committee: Committee | None, *texts: str | None) -> str | None:
    """Joint when the meeting names both chambers (a House and Senate
    committee sitting together is filed under one chamber's committee),
    else the committee's chamber, else the one chamber the title names."""
    words = " ".join(t for t in texts if t).upper()
    house, senate = "HOUSE" in words, "SENATE" in words
    if "JOINT" in words or (house and senate):
        return "J"
    if committee is not None and committee.chamber in ("H", "S", "J"):
        return committee.chamber
    if house != senate:
        return "H" if house else "S"
    return None


def _hidden_by_session(refs: list[str]) -> dict[str, set[str]]:
    """'2027R:SB1' refs as {'2027R': {'SB1'}}."""
    out: dict[str, set[str]] = {}
    for ref in refs:
        code, _, measure = ref.partition(":")
        if measure:
            out.setdefault(code.upper(), set()).add(measure.upper())
    return out


def _without_hidden(current: dict | None, agenda: list[dict], hidden: set[str]):
    """The live item and agenda with an operator-hidden bill left out. A hidden
    bill under discussion reads as no current item, never its measure number."""
    if not hidden:
        return current, agenda

    def is_hidden(item) -> bool:
        bill = (item or {}).get("bill")
        return bool(bill) and str(bill).replace(" ", "").upper() in hidden

    return (
        None if is_hidden(current) else current,
        [i for i in agenda if not is_hidden(i)],
    )


@router.get("/live/hearings", response_model=LiveHearingsOut)
async def list_live_hearings(db: DbSession) -> LiveHearingsOut:
    now = datetime.now(live_hearings.AR_TZ)
    day = now.date()
    local_date = func.date(func.timezone("America/Chicago", ScheduledMeeting.meeting_date))
    rows = (
        await db.execute(
            select(ScheduledMeeting, Committee, Session.code)
            .outerjoin(Committee, Committee.id == ScheduledMeeting.committee_id)
            .outerjoin(Session, Session.id == Committee.session_id)
            .where(ScheduledMeeting.jurisdiction == "AR", local_date == day)
        )
    ).all()
    by_mid = {m.arkleg_meeting_id: (m, c) for m, c, _code in rows}
    session_by_mid = {m.arkleg_meeting_id: code for m, _c, code in rows}
    hidden = _hidden_by_session(await all_hidden_refs(db))
    latest_session = (
        await db.scalar(
            select(Session.code)
            .where(Session.jurisdiction == "AR")
            .order_by(Session.year.desc(), Session.start_date.desc().nulls_last())
            .limit(1)
        )
        if hidden
        else None
    )
    skip = {
        mid
        for mid, (m, _c) in by_mid.items()
        if m.is_cancelled or not m.is_legislative or m.meeting_date > now + _POLL_AHEAD
    }
    read, ok, read_at = await live_hearings.reader.snapshot(day, skip)
    now = datetime.now(live_hearings.AR_TZ)
    as_of = now if read_at is None else now - timedelta(seconds=time.monotonic() - read_at)

    live: list[LiveHearing] = []
    pending: list[LiveHearing] = []
    available = {link.sliq_content_id for link, item in read if item["status"] != "unknown"}
    unavailable = [by_mid[link.arkleg_meeting_id][0].id for link in live_hearings.reader.links
                   if link.arkleg_meeting_id in by_mid and link.arkleg_meeting_id not in skip
                   and link.sliq_content_id not in available]
    ended = [by_mid[link.arkleg_meeting_id][0].id for link, item in read
             if item["status"] == "ended" and link.arkleg_meeting_id in by_mid]
    observations = (await live_activity.observations()
                    if any(item["status"] == "live" for _, item in read) else {})
    for link, parsed in read:
        if parsed["status"] != "live":
            continue
        m, c = by_mid.get(link.arkleg_meeting_id, (None, None))
        hidden_here = hidden.get(
            (session_by_mid.get(link.arkleg_meeting_id) or latest_session or "").upper(), set()
        )
        current_item, agenda = _without_hidden(
            parsed["current_item"], parsed["agenda"], hidden_here
        )
        if live_hearings.is_non_official(parsed["title"]) or live_hearings.is_non_official(
            m.description if m else None
        ):
            continue
        decision = live_activity.decide(observations.get(link.sliq_content_id), current_item, now)
        target = live if decision.status == "live" else pending
        target.append(
            LiveHearing(
                scheduled_meeting_id=m.id if m else None,
                arkleg_meeting_id=link.arkleg_meeting_id,
                arkleg_hearing_slug=m.arkleg_hearing_slug if m else None,
                meeting_date=m.meeting_date if m else None,
                committee=_committee_info(c),
                description=m.description if m else None,
                location=(m.location if m else None) or parsed["location"] or None,
                chamber=_chamber(c, m.description if m else None, parsed["title"]),
                title=parsed["title"] or (m.description if m and m.description else ""),
                status=decision.status,
                provider_status=parsed["status"],
                activity=decision,
                current_item=current_item,
                agenda=agenda,
                stream=LiveStream(
                    hls_url=live_hearings.reader.stream_url(link.sliq_content_id),
                    page_url=link.page_url,
                ),
                sliq_content_id=link.sliq_content_id,
            )
        )
    live.sort(key=lambda h: (h.meeting_date is None, h.meeting_date or now))

    upcoming = (
        await db.execute(
            select(ScheduledMeeting, Committee)
            .outerjoin(Committee, Committee.id == ScheduledMeeting.committee_id)
            .where(
                ScheduledMeeting.jurisdiction == "AR",
                ScheduledMeeting.meeting_date > now,
                ScheduledMeeting.is_legislative.is_(True),
                ScheduledMeeting.is_cancelled.is_(False),
            )
            .order_by(ScheduledMeeting.meeting_date)
            .limit(3)
        )
    ).all()
    return LiveHearingsOut(
        as_of=as_of,
        source_ok=ok,
        live=live,
        pending=pending,
        unavailable_ids=unavailable,
        ended_ids=ended,
        next=[
            UpcomingMeeting(
                scheduled_meeting_id=m.id,
                arkleg_meeting_id=m.arkleg_meeting_id,
                meeting_date=m.meeting_date,
                committee=_committee_info(c),
                description=m.description,
                location=m.location,
            )
            for m, c in upcoming
        ],
    )
