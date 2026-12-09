"""Committee votes and motion outcomes (B-08): storage and the read shape.

The media module extracts committee actions from hearing transcripts and gates
them against the cited segments (`legtrack_media.ai_content.committee_actions`).
This module stores a hearing's gated actions and serves them in the shape the
StateGov app reads as `committee_actions` (F-123):

    {"hearing_id", "bill_id", "committee_name", "date", "motion_type",
     "outcome", "vote_type", "yeas", "nays", "named_nays", "start_ms",
     "cited_segs"}

`save_committee_actions` replaces a hearing's actions as a set, so a re-run
never duplicates rows. It re-checks the field rules as a second line of
defense: an action without citations, with an unknown motion type, or with a
malformed bill number is refused; bad counts and names are cleared rather than
stored.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import date
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import (
    COMMITTEE_MOTION_TYPES,
    COMMITTEE_OUTCOMES,
    COMMITTEE_VOTE_TYPES,
    Bill,
    Committee,
    CommitteeAction,
    ScheduledMeeting,
    Session,
)
from .visibility import bill_number_visible

AR_TZ = ZoneInfo("America/Chicago")
MAX_ACTIONS_PER_HEARING = 60
MAX_VOTES = 60
MAX_NAMED_NAYS = 20
MAX_CITES = 12
_BILL_RE = re.compile(r"^\s*(HB|SB|HR|SR|HCR|SCR|HJR|SJR|HMR|SMR)\s*\.?\s*0*(\d{1,5})\s*$", re.I)


class CommitteeVoteActionInfo(BaseModel):
    """One committee action, the StateGov F-123 `committee_actions` item."""

    hearing_id: UUID
    bill_id: str
    committee_name: str | None
    date: date | None
    motion_type: str
    outcome: str
    vote_type: str | None
    yeas: int | None
    nays: int | None
    named_nays: list[str] = Field(default_factory=list)
    start_ms: int | None
    cited_segs: list[int] = Field(default_factory=list)


def committee_action_info(row: CommitteeAction) -> CommitteeVoteActionInfo:
    return CommitteeVoteActionInfo(
        hearing_id=row.hearing_id,
        bill_id=row.bill_id,
        committee_name=row.committee_name,
        date=row.action_date,
        motion_type=row.motion_type,
        outcome=row.outcome,
        vote_type=row.vote_type,
        yeas=row.yeas,
        nays=row.nays,
        named_nays=list(row.named_nays or []),
        start_ms=row.start_ms,
        cited_segs=list(row.cited_segs or []),
    )


def _whole(v: object) -> int | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v:
        return None
    return int(v)


def normalize_bill_id(raw: object) -> str | None:
    m = _BILL_RE.match(str(raw or ""))
    return f"{m.group(1).upper()}{m.group(2)}" if m else None


def _parse_date(v: object) -> date | None:
    if isinstance(v, date):
        return v
    if isinstance(v, str):
        try:
            return date.fromisoformat(v.strip()[:10])
        except ValueError:
            return None
    return None


def clean_action(item: Mapping[str, Any]) -> dict | None:
    """The storable fields of one gated action, or None when it must not be
    stored at all."""
    bill_id = normalize_bill_id(item.get("bill_id"))
    motion = item.get("motion_type")
    if bill_id is None or motion not in COMMITTEE_MOTION_TYPES:
        return None
    raw_cites = item.get("cited_segs")
    if not isinstance(raw_cites, list) or not raw_cites or len(raw_cites) > MAX_CITES:
        return None
    cites = [_whole(c) for c in raw_cites]
    if any(c is None or not 0 <= c < 2**31 for c in cites):
        return None
    outcome = item.get("outcome") if item.get("outcome") in COMMITTEE_OUTCOMES else "other"
    vote_type = item.get("vote_type") if item.get("vote_type") in COMMITTEE_VOTE_TYPES else None
    yeas, nays = _whole(item.get("yeas")), _whole(item.get("nays"))
    if any(n is not None and not 0 <= n <= MAX_VOTES for n in (yeas, nays)):
        yeas = nays = None
    names_raw = item.get("named_nays")
    names: list[str] = []
    if isinstance(names_raw, list):
        for n in names_raw:
            if isinstance(n, str) and n.strip() and n.strip() not in names:
                names.append(" ".join(n.split()))
    names = names[:MAX_NAMED_NAYS]
    start = _whole(item.get("start_ms"))
    session_code = item.get("session_code")
    committee_name = item.get("committee_name")
    return {
        "bill_id": bill_id,
        "session_code": session_code.strip() if isinstance(session_code, str) and session_code.strip() else None,
        "committee_name": committee_name.strip() if isinstance(committee_name, str) and committee_name.strip() else None,
        "action_date": _parse_date(item.get("date")),
        "motion_type": motion,
        "outcome": outcome,
        "vote_type": vote_type,
        "yeas": yeas,
        "nays": nays,
        "named_nays": names,
        "start_ms": start if start is not None and start >= 0 else None,
        "cited_segs": sorted(set(cites)),  # type: ignore[arg-type]
    }


async def _resolve_session_code(
    db: AsyncSession, jurisdiction: str, bill_id: str, on: date
) -> str | None:
    """The session of the bill heard on `on`: the latest session in the
    meeting's state that has this bill and had started by then. None when no
    such bill is on record, so the action never lands on another session's
    bill page."""
    rows = (
        await db.execute(
            select(Session.code, Session.start_date, Session.year)
            .join(Bill, Bill.session_id == Session.id)
            .where(Bill.bill_id == bill_id, Session.jurisdiction == jurisdiction)
        )
    ).all()
    started = [
        r for r in rows
        if (r.start_date is not None and r.start_date <= on) or (r.start_date is None and r.year <= on.year)
    ]
    if not started:
        return None
    best = max(started, key=lambda r: (r.start_date or date(r.year, 1, 1), r.year))
    return best.code


async def save_committee_actions(
    db: AsyncSession,
    hearing_id: UUID | str,
    actions: Iterable[Mapping[str, Any]],
    *,
    commit: bool = True,
) -> list[CommitteeAction]:
    """Replace the committee actions of one hearing (a `scheduled_meetings`
    row) with `actions`, atomically.

    The meeting row is locked for the swap, so two runs for the same hearing
    never interleave and a re-run never duplicates rows. A failure rolls the
    swap back and the prior actions stay. Committee name, date and session
    default from the meeting when an action leaves them out. Raises
    LookupError when the hearing does not exist.
    """
    hid = hearing_id if isinstance(hearing_id, UUID) else UUID(str(hearing_id))
    cleaned = [c for c in (clean_action(a) for a in actions) if c is not None]
    cleaned = cleaned[:MAX_ACTIONS_PER_HEARING]

    async with db.begin_nested():
        row = (
            await db.execute(
                select(ScheduledMeeting, Committee.name)
                .outerjoin(Committee, ScheduledMeeting.committee_id == Committee.id)
                .where(ScheduledMeeting.id == hid)
                .with_for_update(of=ScheduledMeeting)
            )
        ).first()
        if row is None:
            raise LookupError(f"hearing {hid} not found")
        meeting, committee_name = row
        meeting_day = meeting.meeting_date.astimezone(AR_TZ).date()

        await db.execute(delete(CommitteeAction).where(CommitteeAction.hearing_id == hid))
        session_cache: dict[str, str | None] = {}
        saved: list[CommitteeAction] = []
        seen: set[tuple] = set()
        for c in cleaned:
            key = (c["bill_id"], c["motion_type"], tuple(c["cited_segs"]))
            if key in seen:
                continue
            seen.add(key)
            if c["session_code"] is None:
                if c["bill_id"] not in session_cache:
                    session_cache[c["bill_id"]] = await _resolve_session_code(
                        db, meeting.jurisdiction, c["bill_id"], meeting_day
                    )
                c["session_code"] = session_cache[c["bill_id"]]
            obj = CommitteeAction(
                hearing_id=hid,
                **{**c, "committee_name": c["committee_name"] or committee_name,
                   "action_date": c["action_date"] or meeting_day},
            )
            db.add(obj)
            saved.append(obj)
        await db.flush()
    if commit:
        await db.commit()
    return saved


async def committee_actions_for_bill(
    db: AsyncSession, bill_id: str, session_code: str, jurisdiction: str
) -> list[CommitteeVoteActionInfo]:
    rows = (
        await db.execute(
            select(CommitteeAction)
            .join(ScheduledMeeting, ScheduledMeeting.id == CommitteeAction.hearing_id)
            .where(
                CommitteeAction.bill_id == bill_id,
                CommitteeAction.session_code == session_code,
                ScheduledMeeting.jurisdiction == jurisdiction,
            )
            .order_by(
                CommitteeAction.action_date.nullslast(),
                CommitteeAction.start_ms.nullslast(),
                CommitteeAction.created_at,
            )
        )
    ).scalars().all()
    return [committee_action_info(r) for r in rows]


async def committee_actions_for_hearing(
    db: AsyncSession, hearing_id: UUID
) -> list[CommitteeVoteActionInfo]:
    rows = (
        await db.execute(
            select(CommitteeAction)
            .where(
                CommitteeAction.hearing_id == hearing_id,
                bill_number_visible(CommitteeAction.session_code, CommitteeAction.bill_id),
            )
            .order_by(CommitteeAction.start_ms.nullslast(), CommitteeAction.created_at)
        )
    ).scalars().all()
    return [committee_action_info(r) for r in rows]
