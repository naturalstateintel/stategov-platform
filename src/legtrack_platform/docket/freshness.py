"""How fresh each body's data is, and when its next documents usually appear.

Every number here is measured from the body's own documents, never assumed:

- ``first_seen``: the gap between the meeting and the first time our checks saw
  the document. Only documents that appeared after the body's first check
  count, because everything found on that first pass was already sitting there.
  Minutes also need the meeting's agenda to have been seen on an earlier check.
- ``posted_date``: the "Posted" date the publisher prints next to an agenda.
- ``file_date``: the PDF's own creation date. A document cannot be posted
  before it exists, so for minutes this is a floor, and the text says
  "at least".

A lag needs at least ``MIN_SAMPLES`` meetings, from the latest ``MAX_SAMPLES``.
With fewer, it is None and the app says nothing.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from .models import LocalBody, LocalMeeting, LocalSourceDocument
from .parsing import CHICAGO

MIN_SAMPLES = 3
MAX_SAMPLES = 12
# A document first seen this long after the body's first check was not there
# on that first pass.
FIRST_PASS = timedelta(hours=1)
MAX_LAG_DAYS = 365


@dataclass
class Sample:
    meeting_date: date
    days: int
    basis: str


def _local_date(dt: datetime) -> date:
    return dt.astimezone(CHICAGO).date()


def _span(days: int) -> str:
    if days < 14:
        return "1 day" if days == 1 else f"{days} days"
    weeks = days // 7
    return f"{weeks} weeks"


def lag_text(kind: str, days: int, basis: str) -> str:
    if kind == "agenda":
        if days == 0:
            return "Agendas usually post the day of a meeting."
        return f"Agendas usually post about {_span(days)} before a meeting."
    if basis == "file_date":
        return f"Minutes usually take at least {_span(days)} to post after a meeting."
    if days == 0:
        return "Minutes usually post the day of a meeting."
    return f"Minutes usually post about {_span(days)} after a meeting."


def summarize(kind: str, samples: list[Sample]) -> dict | None:
    """The median lag from the best basis that has enough samples."""
    order = ("first_seen", "posted_date") if kind == "agenda" else ("first_seen", "file_date")
    for basis in order:
        picked = sorted(
            (s for s in samples if s.basis == basis), key=lambda s: s.meeting_date, reverse=True
        )[:MAX_SAMPLES]
        if len(picked) >= MIN_SAMPLES:
            days = int(statistics.median_low([s.days for s in picked]))
            return {
                "median_days": days,
                "samples": len(picked),
                "basis": basis,
                "text": lag_text(kind, days, basis),
            }
    return None


def minutes_samples(
    meeting_date: date,
    src: LocalSourceDocument,
    agenda: LocalSourceDocument | None,
    first_check: datetime,
) -> list[Sample]:
    out = []
    # first_seen counts only when an earlier check already had this meeting's
    # agenda and no minutes, so we were watching while the minutes were missing.
    watched = agenda is not None and agenda.created_at + FIRST_PASS < src.created_at
    if watched and src.created_at > first_check + FIRST_PASS:
        days = (_local_date(src.created_at) - meeting_date).days
        if 0 <= days <= MAX_LAG_DAYS:
            out.append(Sample(meeting_date, days, "first_seen"))
    if src.file_created_at:
        days = (_local_date(src.file_created_at) - meeting_date).days
        if 0 <= days <= MAX_LAG_DAYS:
            out.append(Sample(meeting_date, days, "file_date"))
    return out


def agenda_samples(
    meeting_date: date, src: LocalSourceDocument, first_check: datetime
) -> list[Sample]:
    out = []
    if src.created_at and src.created_at > first_check + FIRST_PASS:
        days = (meeting_date - _local_date(src.created_at)).days
        if 0 <= days <= 60:
            out.append(Sample(meeting_date, days, "first_seen"))
    if src.published_at:
        days = (meeting_date - _local_date(src.published_at)).days
        if 0 <= days <= 60:
            out.append(Sample(meeting_date, days, "posted_date"))
    return out


async def typical_lags(db: AsyncSession, body: LocalBody, today: date) -> dict:
    """{minutes, agenda, next_minutes, meetings_on_file, last_meeting_on} for one
    body, from its stored documents. A meeting is on file when we hold its agenda
    or minutes."""
    agenda = aliased(LocalSourceDocument)
    minutes = aliased(LocalSourceDocument)
    rows = (
        await db.execute(
            select(LocalMeeting, agenda, minutes)
            .outerjoin(agenda, agenda.id == LocalMeeting.agenda_source_id)
            .outerjoin(minutes, minutes.id == LocalMeeting.minutes_source_id)
            .where(LocalMeeting.body_id == body.id)
            .order_by(LocalMeeting.meeting_date)
        )
    ).all()
    on_file = [mt for mt, a, m in rows if a is not None or m is not None]
    held_on_file = [
        mt.meeting_date for mt in on_file if mt.meeting_date <= today and mt.status != "cancelled"
    ]
    counts = {
        "meetings_on_file": len(on_file),
        "last_meeting_on": max(held_on_file).isoformat() if held_on_file else None,
    }
    seen = [s.created_at for _, a, m in rows for s in (a, m) if s is not None and s.created_at]
    if not seen:
        return {"minutes": None, "agenda": None, "next_minutes": None, **counts}
    first_check = min(seen)
    m_samples: list[Sample] = []
    a_samples: list[Sample] = []
    for mt, a, m in rows:
        if m is not None:
            m_samples += minutes_samples(mt.meeting_date, m, a, first_check)
        if a is not None:
            a_samples += agenda_samples(mt.meeting_date, a, first_check)
    out = {
        "minutes": summarize("minutes", m_samples)
        if (body.coverage or {}).get("minutes")
        else None,
        "agenda": summarize("agenda", a_samples),
        "next_minutes": None,
        **counts,
    }
    # The next minutes in line: the first past meeting after the latest one
    # that has minutes, if it has none yet.
    lag = out["minutes"]
    if lag:
        held = [mt for mt, _, _ in rows if mt.meeting_date < today and mt.status != "cancelled"]
        with_minutes = [mt.meeting_date for mt in held if mt.minutes_source_id]
        after = [
            mt
            for mt in held
            if not mt.minutes_source_id
            and (not with_minutes or mt.meeting_date > max(with_minutes))
        ]
        if after:
            nxt = after[0]
            out["next_minutes"] = {
                "meeting_id": str(nxt.id),
                "meeting_date": nxt.meeting_date.isoformat(),
                "expected_on": (nxt.meeting_date + timedelta(days=lag["median_days"])).isoformat(),
            }
    return out
