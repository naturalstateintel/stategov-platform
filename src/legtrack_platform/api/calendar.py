"""The reader's calendar: a private subscribe feed out, their own calendar in.

Out (StateGov into Outlook or Google). `POST /me/calendar/feed` mints a private
URL, `/api/calendar/<token>.ics`, that a calendar app subscribes to. It lists
the reader's "Mine" meetings: their own committees (from `users.legislator_id`),
committees they track or follow, hearings they follow, and meetings whose
agenda carries a bill they track or follow. Only a SHA-256 of the token is
stored, so the URL is shown once and rotating it kills the old one at once.

In (their calendar into StateGov), two ways, one calendar per reader:

- One click. `POST /me/calendar/oauth/{provider}/start` returns the Microsoft
  or Google sign-in URL and a flow ID the app keeps; the provider sends the
  reader back through the app's host to `GET /calendar/oauth/{provider}/callback`,
  which parks the tokens behind a single-use ticket and redirects to the app.
  `POST /me/calendar/oauth/complete` with the ticket and the flow ID, under the
  session that started the flow, saves the read-only connection
  (calendar_oauth.py). A provider without credentials in the environment is
  simply not offered.
- A pasted link. The reader pastes the private ICS address of their calendar;
  we fetch it through the SSRF guard in `safe_fetch.py`. That address is a
  secret capability URL: it is never logged, never returned in full and never
  put in an error.

Connecting by OAuth clears a pasted link, and saving a link removes an OAuth
connection. Either way `GET /me/calendar/external` returns the same event shape
for a date range so the app can overlay them.

The subscribe feed out needs no app registration: it is a plain URL.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import secrets
import time as monotime
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel
from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import calendar_oauth as oauth
from .. import calendar_push as push_sync
from .. import safe_fetch
from ..auth import CurrentUser, active_org_id
from ..config import get_settings
from ..db import get_session
from ..editorial_overlays import EditorialView, has_active, load_active, local_desk, merge_view
from ..ics import (
    AR_TZ,
    ExternalEvent,
    FeedEvent,
    NotACalendarError,
    expand_events,
    looks_like_calendar,
    measure_label,
    render_calendar,
    tidy_title,
)
from ..meeting_filters import real_meeting_clause
from ..models import (
    Bill,
    CalendarOAuthTicket,
    Committee,
    CommitteeAgenda,
    CommitteeMember,
    ScheduledMeeting,
    Session,
    TenantWatchSubscription,
    TrackedBill,
    TrackedCommittee,
    User,
    UserCalendarLink,
    UserCalendarOAuth,
)
from ..visibility import bill_visible
from ..watch_list_scope import left_organization
from ._jurisdiction import resolve_jurisdiction
from .hearings import HearingDocumentInfo, fetch_documents_by_meeting

logger = logging.getLogger(__name__)

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["calendar"])

FEED_PAST_DAYS = 14
FEED_AHEAD_DAYS = 60
FEED_MAX_EVENTS = 500
HEARING_URL = "https://app.stategov.io/#/hearing/{id}"
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,128}$")

EXTERNAL_MAX_URL = 2048
EXTERNAL_DEFAULT_BACK_DAYS = 1
EXTERNAL_DEFAULT_AHEAD_DAYS = 35
EXTERNAL_MAX_SPAN_DAYS = 62
NOT_A_CALENDAR = "not_a_calendar"

_NO_STORE = {"Cache-Control": "private, no-store"}
_SEQ_EPOCH = datetime(2025, 1, 1, tzinfo=UTC)
_ORG_ID_RE = re.compile(r"^org_[A-Za-z0-9]{1,100}$")


def _request_org_id(request: Request) -> str | None:
    claims = getattr(request.state, "claims", None)
    org = active_org_id(claims) if isinstance(claims, dict) else None
    return org if (org and _ORG_ID_RE.match(org)) else None


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


async def _link(db: AsyncSession, user_id: uuid.UUID) -> UserCalendarLink | None:
    return (
        await db.execute(select(UserCalendarLink).where(UserCalendarLink.user_id == user_id))
    ).scalar_one_or_none()


async def _ensure_link(db: AsyncSession, user_id: uuid.UUID) -> UserCalendarLink:
    await db.execute(
        pg_insert(UserCalendarLink)
        .values(user_id=user_id)
        .on_conflict_do_nothing(index_elements=["user_id"])
    )
    row = await _link(db, user_id)
    assert row is not None
    return row


# ---------------------------------------------------------------------------
# Subscribe feed: management
# ---------------------------------------------------------------------------


class FeedCreateIn(BaseModel):
    scope: Literal["tracked", "all"] = "tracked"


class FeedCreatedOut(BaseModel):
    url: str
    created_at: datetime
    scope: str = "tracked"


class FeedStatusOut(BaseModel):
    active: bool
    created_at: datetime | None
    scope: str = "tracked"


def feed_url(token: str) -> str:
    base = get_settings().api_public_base_url.rstrip("/")
    return f"{base}/api/calendar/{token}.ics"


@router.post(
    "/me/calendar/feed",
    response_model=FeedCreatedOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_feed(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    body: FeedCreateIn | None = None,
) -> JSONResponse:
    """Create, or rotate, the reader's private feed URL. Shown once."""
    token = secrets.token_urlsafe(32)
    scope = body.scope if body is not None else "tracked"
    row = await _ensure_link(db, user.id)
    row.feed_token_hash = token_hash(token)
    row.feed_created_at = _now()
    row.feed_org_id = _request_org_id(request)
    row.feed_scope = scope
    created = row.feed_created_at
    await db.commit()
    out = FeedCreatedOut(url=feed_url(token), created_at=created, scope=scope)
    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content=out.model_dump(mode="json"),
        headers=_NO_STORE,
    )


@router.get("/me/calendar/feed", response_model=FeedStatusOut)
async def feed_status(db: DbSession, user: CurrentUser) -> FeedStatusOut:
    row = await _link(db, user.id)
    active = bool(row and row.feed_token_hash)
    return FeedStatusOut(
        active=active,
        created_at=row.feed_created_at if active else None,
        scope=(row.feed_scope if (active and row and row.feed_scope) else "tracked"),
    )


@router.delete("/me/calendar/feed", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_feed(db: DbSession, user: CurrentUser) -> Response:
    row = await _link(db, user.id)
    if row is not None:
        row.feed_token_hash = None
        row.feed_created_at = None
        row.feed_org_id = None
        await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Mine: the meetings that matter to one reader
# ---------------------------------------------------------------------------


def posted_time_known(meeting_date: datetime) -> bool:
    """False when ArkLeg posted no clock time for the meeting.

    The FTP feed has no "time not posted" flag. ArkLeg stores a placeholder
    time instead: 12:37 PM Arkansas time for a meeting whose time is a note
    ("All Day", "Meeting Cancelled", "upon adjournment"), which arkleg's own
    calendar shows as that note, and midnight for a date-only row. Neither is a
    real start, so both read as not posted.
    """
    local = meeting_date.astimezone(AR_TZ)
    return (local.hour, local.minute) not in {(0, 0), (12, 37)}


_PUNCT = re.compile(r"[^a-z0-9 ]+")


def _norm(text: str) -> str:
    s = text.lower().replace("&", " and ")
    s = _PUNCT.sub(" ", s)
    s = re.sub(r"\bcommittee\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def committee_subject(name: str) -> str:
    """'PUBLIC HEALTH, WELFARE AND LABOR COMMITTEE - HOUSE' ->
    'public health welfare and labor'. Only a trailing chamber is dropped, so a
    subcommittee keeps its full name and never reads as its parent."""
    stripped = re.sub(r"\s*-\s*(HOUSE|SENATE)\s*$", "", name.strip(), flags=re.I)
    return _norm(stripped)


@dataclass
class _Seat:
    committee_id: uuid.UUID
    session_id: uuid.UUID
    chamber: str | None
    subject: str


def joint_seat_match(
    description: str | None, meeting_chamber: str | None, seats: list[_Seat]
) -> bool:
    """A joint meeting held under the other chamber's committee code.

    ArkLeg files a joint House and Senate meeting under one chamber's code
    ("PUBLIC HEALTH, WELFARE AND LABOR COMMITTEE - SENATE AND HOUSE" sits under
    the Senate committee). It counts for a member of the other chamber's
    committee only when the posted title names both chambers and carries that
    committee's full subject.
    """
    if not description:
        return False
    upper = description.upper()
    if not ("HOUSE" in upper and "SENATE" in upper):
        return False
    padded = f" {_norm(description)} "
    for seat in seats:
        if seat.chamber not in ("H", "S") or seat.chamber == meeting_chamber:
            continue
        if ("HOUSE" if seat.chamber == "H" else "SENATE") not in upper:
            continue
        if len(seat.subject) >= 6 and f" {seat.subject} " in padded:
            return True
    return False


@dataclass
class MineMeeting:
    meeting: ScheduledMeeting
    committee: Committee | None
    reasons: list[str] = field(default_factory=list)
    editorial: EditorialView | None = None
    documents: list[HearingDocumentInfo] = field(default_factory=list)


async def _org_watch_subscriptions(
    db: AsyncSession, user: User, org_id: str | None
) -> list[tuple[uuid.UUID | None, uuid.UUID | None, uuid.UUID | None]]:
    """Shared org watchlist subscriptions this user is authorized to see.

    Respects `org_restricted_users` (fail closed), `org_member_list_scope`,
    and `watch_list_viewer_grants` so scoped viewers only ever receive
    hearings for lists explicitly granted to them.
    """
    if not org_id or not _ORG_ID_RE.match(org_id):
        return []
    if user.email:
        restricted_stmt = text(
            "SELECT 1 FROM org_restricted_users r "
            "WHERE r.clerk_org_id = :org AND ("
            "  r.clerk_user_id = :uid OR lower(r.email) = lower(:email)"
            ") LIMIT 1"
        )
        restricted_params = {"org": org_id, "uid": user.clerk_user_id, "email": user.email}
    else:
        restricted_stmt = text(
            "SELECT 1 FROM org_restricted_users r "
            "WHERE r.clerk_org_id = :org AND r.clerk_user_id = :uid LIMIT 1"
        )
        restricted_params = {"org": org_id, "uid": user.clerk_user_id}
    restricted = (await db.execute(restricted_stmt, restricted_params)).first()
    if restricted is not None:
        return []
    # Removing a member deletes their list limit, and no limit reads as every list.
    if await left_organization(db, org_id, user.clerk_user_id):
        return []
    is_scoped = bool(
        (
            await db.execute(
                text(
                    "SELECT scoped FROM org_member_list_scope "
                    "WHERE org_id = :org AND user_id = :uid LIMIT 1"
                ),
                {"org": org_id, "uid": user.clerk_user_id},
            )
        ).scalar_one_or_none()
    )
    org_key = f"org:{org_id}"
    stmt = select(
        TenantWatchSubscription.committee_id,
        TenantWatchSubscription.scheduled_meeting_id,
        TenantWatchSubscription.bill_id,
    ).where(TenantWatchSubscription.tenant_key == org_key)
    if is_scoped:
        granted = list(
            (
                await db.execute(
                    text(
                        "SELECT list_id FROM watch_list_viewer_grants "
                        "WHERE org_id = :org AND user_id = :uid"
                    ),
                    {"org": org_id, "uid": user.clerk_user_id},
                )
            ).scalars()
        )
        if not granted:
            return []
        stmt = stmt.where(TenantWatchSubscription.watchlist_id.in_(granted))
    return list((await db.execute(stmt)).all())


_COV_STOPWORDS = frozenset(
    {
        "and",
        "of",
        "the",
        "committee",
        "subcommittee",
        "alc",
        "lja",
        "arkansas",
        "legislative",
        "council",
        "joint",
        "study",
        "oversight",
        "meeting",
        "meetings",
        "on",
        "for",
    }
)

_COV_SYNONYMS = {
    "taxation": "tax",
    "jbc": "budget",
}


def _cov_tokens(text_val: str) -> set[str]:
    words = _norm(text_val).split()
    if not words:
        return set()
    toks = {
        _COV_SYNONYMS.get(w, w)
        for w in words
        if w and w not in _COV_STOPWORDS
    }
    if not toks and (
        "alc" in words
        or {"arkansas", "legislative", "council"}.issubset(words)
        or {"legislative", "council"}.issubset(words)
    ):
        return {"alc"}
    return toks


async def _user_covered_hearings(
    db: AsyncSession, user: User, org_id: str | None
) -> list[tuple[str | None, date | None, set[str]]]:
    """Hearings this reader tapped 'Get recap' on (`hearing_coverage`).

    Strictly per-user (`user_id == user.clerk_user_id`). Reads across the
    reader's personal workspace and any non-restricted org workspace so queued
    recaps always sync even if the reader toggled 'Get recap' from a different
    workspace than the one active during OAuth connect.
    """
    out: list[tuple[str | None, date | None, set[str]]] = []
    if user.email:
        restricted_orgs = set(
            (
                await db.execute(
                    text(
                        "SELECT clerk_org_id FROM org_restricted_users "
                        "WHERE clerk_user_id = :uid OR lower(email) = lower(:email)"
                    ),
                    {"uid": user.clerk_user_id, "email": user.email},
                )
            ).scalars()
        )
    else:
        restricted_orgs = set(
            (
                await db.execute(
                    text(
                        "SELECT clerk_org_id FROM org_restricted_users "
                        "WHERE clerk_user_id = :uid"
                    ),
                    {"uid": user.clerk_user_id},
                )
            ).scalars()
        )
    rows = (
        await db.execute(
            text(
                "SELECT tenant_key, hearing_key, committee_name, meeting_date "
                "FROM hearing_coverage "
                "WHERE user_id = :uid"
            ),
            {"uid": user.clerk_user_id},
        )
    ).all()
    for tk, hk, cname, mdate in rows:
        if isinstance(tk, str) and tk.startswith("org:") and tk[4:] in restricted_orgs:
            continue
        key = str(hk).strip().lower() if hk else None
        toks = _cov_tokens(cname or "") if mdate is not None else set()
        if key or toks:
            out.append((key, mdate, toks))
    return out


def _resolve_covered_meeting_ids(
    rows: list,
    covered_rows: list[tuple[str | None, date | None, set[str]]],
) -> set[uuid.UUID]:
    """Resolve `hearing_coverage` rows to `ScheduledMeeting.id` values.

    For each coverage row, exact key match (`id`, `arkleg_meeting_id`,
    `arkleg_hearing_slug`) wins and stops further fallback (so a morning
    hearing never leaks onto an afternoon session of the same committee).
    Name-based fallback only runs when the key did not match, requires a
    non-null `meeting_date`, prefers exact normalized token-set equality on
    that day, and only accepts a subset match when strictly one meeting on
    that day qualifies.
    """
    matched: set[uuid.UUID] = set()
    if not covered_rows:
        return matched
    by_key: dict[str, set[uuid.UUID]] = {}
    by_day: dict[date, list[tuple[uuid.UUID, set[str]]]] = {}
    for m, c, _ in rows:
        for cand in (str(m.id), m.arkleg_meeting_id, m.arkleg_hearing_slug):
            if cand:
                by_key.setdefault(cand.strip().lower(), set()).add(m.id)
        m_day = m.meeting_date.astimezone(AR_TZ).date()
        hay = _cov_tokens(f"{m.description or ''} {c.name if c else ''}")
        if hay:
            by_day.setdefault(m_day, []).append((m.id, hay))
    for cov_key, cov_day, cov_toks in covered_rows:
        if cov_key and cov_key in by_key:
            matched.update(by_key[cov_key])
            continue
        if cov_day is None or not cov_toks:
            continue
        cands = by_day.get(cov_day)
        if not cands:
            continue
        exact = [mid for mid, hay in cands if hay == cov_toks]
        if exact:
            matched.update(exact)
            continue
        subset = [mid for mid, hay in cands if cov_toks.issubset(hay)]
        if len(subset) == 1:
            matched.add(subset[0])
    return matched


async def mine_meetings(
    db: AsyncSession,
    user: User,
    now: datetime | None = None,
    *,
    org_id: str | None = None,
    scope: str = "tracked",
    past_days: int = FEED_PAST_DAYS,
    ahead_days: int = FEED_AHEAD_DAYS,
) -> list[MineMeeting]:
    """The reader's meetings from `past_days` back to `ahead_days` ahead.

    Includes personal follows, personal legislator seats, and authorized
    organization watchlists when `org_id` is bound. When `scope == "all"`,
    every legislative meeting in the window is included (still tagged with
    reasons wherever it matches tracked committees or bills).
    """
    now = now or _now()
    start = now - timedelta(days=past_days)
    stop = now + timedelta(days=ahead_days)
    owner = f"user:{user.clerk_user_id}"

    desk = local_desk()
    rows = (
        await db.execute(
            select(ScheduledMeeting, Committee, has_active(desk))
            .outerjoin(Committee, ScheduledMeeting.committee_id == Committee.id)
            .where(ScheduledMeeting.meeting_date >= start, ScheduledMeeting.meeting_date < stop, real_meeting_clause(ScheduledMeeting))
            .order_by(ScheduledMeeting.meeting_date, ScheduledMeeting.id)
        )
    ).all()
    if not rows:
        return []

    # (i) the reader's own seats.
    seats: list[_Seat] = []
    if user.legislator_id is not None:
        for cid, sid, chamber, name in (
            await db.execute(
                select(Committee.id, Committee.session_id, Committee.chamber, Committee.name)
                .join(CommitteeMember, CommitteeMember.committee_id == Committee.id)
                .where(CommitteeMember.legislator_id == user.legislator_id)
            )
        ).all():
            seats.append(_Seat(cid, sid, chamber, committee_subject(name)))
    seat_ids = {s.committee_id for s in seats}
    seats_by_session: dict[uuid.UUID, list[_Seat]] = {}
    for s in seats:
        seats_by_session.setdefault(s.session_id, []).append(s)

    # (ii) committees tracked or followed (personal + authorized org watchlists),
    # matched by row and by ArkLeg code within the same state.
    followed_committee_ids = set(
        (
            await db.execute(
                select(TrackedCommittee.committee_id).where(TrackedCommittee.user_id == user.id)
            )
        ).scalars()
    )
    followed_meeting_ids: set[uuid.UUID] = set()
    followed_bill_ids = set(
        (await db.execute(select(TrackedBill.bill_id).where(TrackedBill.user_id == user.id))).scalars()
    )
    personal_subs = (
        await db.execute(
            select(
                TenantWatchSubscription.committee_id,
                TenantWatchSubscription.scheduled_meeting_id,
                TenantWatchSubscription.bill_id,
            ).where(TenantWatchSubscription.tenant_key == owner)
        )
    ).all()
    org_subs = await _org_watch_subscriptions(db, user, org_id)
    covered_rows = await _user_covered_hearings(db, user, org_id)
    for cid, mid, bid in (*personal_subs, *org_subs):
        if cid is not None:
            followed_committee_ids.add(cid)
        if mid is not None:
            followed_meeting_ids.add(mid)
        if bid is not None:
            followed_bill_ids.add(bid)
    followed_codes: set[tuple[str, str]] = set()
    if followed_committee_ids:
        for code, juris in (
            await db.execute(
                select(Committee.arkleg_committee_id, Session.jurisdiction)
                .join(Session, Session.id == Committee.session_id)
                .where(Committee.id.in_(followed_committee_ids))
            )
        ).all():
            if code:
                followed_codes.add((juris, code))

    # (iii) tracked or followed bills on a meeting's agenda, joined by
    # committee and Arkansas calendar date (the same join the hearings API
    # uses, on the local date).
    # Resolve flags per meeting: a bill may be deferred at one hearing and
    # remain on the agenda of another hearing on the same day.
    agenda = {}
    targets = [m.id for m, _, _ in rows]
    populated = rows[0][2]
    if followed_bill_ids:
        query = (
            select(CommitteeAgenda, Bill.bill_id)
            .join(Bill, Bill.id == CommitteeAgenda.bill_id)
            .where(CommitteeAgenda.bill_id.in_(followed_bill_ids), bill_visible(Bill.id),
                   CommitteeAgenda.meeting_date >= start - timedelta(days=1),
                   CommitteeAgenda.meeting_date < stop + timedelta(days=1))
            .order_by(CommitteeAgenda.item_order)
        )
        if not populated:
            query = query.where(CommitteeAgenda.is_deferred.is_(False))
        for item, measure in await db.execute(query):
            key = (item.committee_id, item.meeting_date.astimezone(AR_TZ).date())
            agenda.setdefault(key, []).append((item, measure_label(measure)))
            targets.extend((item.id, item.bill_id))
    active = await load_active(db, desk, targets) if populated else {}
    covered_meeting_ids = _resolve_covered_meeting_ids(rows, covered_rows)
    include_all = scope == "all"
    out: list[MineMeeting] = []
    for m, c, _ in rows:
        reasons: list[str] = []
        if c is not None and (
            c.id in seat_ids
            or joint_seat_match(m.description, c.chamber, seats_by_session.get(c.session_id, []))
        ):
            reasons.append("Your committee")
        if m.id in followed_meeting_ids or (
            c is not None
            and (
                c.id in followed_committee_ids
                or (c.arkleg_committee_id and (m.jurisdiction, c.arkleg_committee_id) in followed_codes)
            )
        ):
            reasons.append("Following")
        if m.id in covered_meeting_ids:
            reasons.append("Recap queued")
        if m.committee_id is not None:
            for item, label in agenda.get((m.committee_id, m.meeting_date.astimezone(AR_TZ).date()), []):
                overlays = [r for r in (*active.get((m.jurisdiction, "bill", item.bill_id), ()),
                                        *active.get((m.jurisdiction, "agenda_item", item.id), ()))
                            if "is_deferred" in r["payload"]]
                flag = merge_view(EditorialView(is_deferred=item.is_deferred), overlays, meeting_id=m.id)
                if not flag.is_deferred:
                    reason = f"{label} on agenda"
                    if flag.editorial_overlay:
                        source = flag.editorial_overlay
                        reason += (f" · Desk update · {source.operator_name} · {source.updated_at.isoformat()}"
                                   f" · Official record: deferred={source.official_value}")
                    if reason not in reasons:
                        reasons.append(reason)
        if reasons or include_all:
            projected = None
            if overlays := active.get((m.jurisdiction, "meeting", m.id)):
                projected = merge_view(EditorialView(description=m.description, is_cancelled=m.is_cancelled),
                                       overlays, caption="description")
            out.append(MineMeeting(meeting=m, committee=c, reasons=reasons, editorial=projected))
    if out:
        docs_by_meeting = await fetch_documents_by_meeting(db, [item.meeting.id for item in out])
        for item in out:
            item.documents = docs_by_meeting.get(item.meeting.id, [])
    return out


def _render_meeting_parts(item: MineMeeting, now: datetime) -> dict:
    m, c = item.meeting, item.committee
    projected = item.editorial or m
    title = tidy_title(projected.description or (c.name if c else "") or "") or "Meeting"
    known = posted_time_known(m.meeting_date)
    link = HEARING_URL.format(id=m.id)
    lines = list(item.reasons)
    timestamps: list[datetime] = [m.updated_at or now]
    if item.editorial:
        for source in item.editorial.editorial_overlays:
            timestamps.append(source.updated_at)
            lines.append(f"Desk update · {source.operator_name} · {source.updated_at.isoformat()}")
            lines.append(f"{source.field}: {source.value}")
            if source.official_value is not None:
                lines.append(f"Official record: {source.official_value}")
    if not known:
        lines.append("Time not posted")
    if item.documents:
        lines.append(f"Exhibits ({len(item.documents)}):")
        for doc in item.documents[:10]:
            lines.append(f"- {doc.label}: {doc.url}")
        if len(item.documents) > 10:
            lines.append(f"+{len(item.documents) - 10} more exhibits on StateGov")
    lines.append(link)
    modified = max(t.astimezone(UTC) for t in timestamps)
    return {
        "uid": f"{m.id}@stategov.io",
        "summary": f"Cancelled: {title}" if projected.is_cancelled else title,
        "modified": modified,
        "start": m.meeting_date if known else m.meeting_date.astimezone(AR_TZ).date(),
        "location": m.location,
        "description": "\n".join(lines),
        "url": link,
        "cancelled": bool(projected.is_cancelled),
    }


def feed_events(mine: list[MineMeeting], now: datetime) -> list[FeedEvent]:
    events: list[FeedEvent] = []
    for item in mine[:FEED_MAX_EVENTS]:
        p = _render_meeting_parts(item, now)
        seq = max(0, int((p["modified"] - _SEQ_EPOCH).total_seconds() // 60))
        events.append(
            FeedEvent(
                uid=p["uid"],
                summary=p["summary"],
                dtstamp=p["modified"],
                start=p["start"],
                end=None,  # the record has no end time; never invent one
                location=p["location"],
                description=p["description"],
                url=p["url"],
                cancelled=p["cancelled"],
                last_modified=p["modified"],
                sequence=seq,
            )
        )
    return events


def push_events(mine: list[MineMeeting], now: datetime) -> list[oauth.PushEvent]:
    events: list[oauth.PushEvent] = []
    for item in mine[:FEED_MAX_EVENTS]:
        p = _render_meeting_parts(item, now)
        events.append(
            oauth.PushEvent(
                meeting_id=item.meeting.id,
                uid=p["uid"],
                summary=p["summary"],
                start=p["start"],
                duration_minutes=60,
                location=p["location"],
                description=p["description"],
                url=p["url"],
                cancelled=p["cancelled"],
            )
        )
    return events


# ---------------------------------------------------------------------------
# Subscribe feed: the public .ics (no Clerk; the token is the credential)
# ---------------------------------------------------------------------------


def _not_found() -> Response:
    return Response(
        status_code=status.HTTP_404_NOT_FOUND,
        content="Not found\n",
        media_type="text/plain",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/calendar/meetings")
async def list_calendar_meetings(
    db: DbSession,
    from_: Annotated[date | None, Query(alias="from")] = None,
    to: date | None = None,
    jurisdiction: Annotated[
        str | None,
        Query(description="Two-letter state scope (default 'AR'; 'ALL' spans states)."),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> dict:
    """Legislative calendar meetings in [from, to] (Arkansas days), each with
    its exhibits (`document_count` and `documents`) batch-loaded in one query."""
    today = datetime.now(AR_TZ).date()
    first = from_ or today - timedelta(days=EXTERNAL_DEFAULT_BACK_DAYS)
    last = to or today + timedelta(days=EXTERNAL_DEFAULT_AHEAD_DAYS)
    if last < first or (last - first).days > EXTERNAL_MAX_SPAN_DAYS:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "bad_range",
                "message": f"Choose a range of at most {EXTERNAL_MAX_SPAN_DAYS} days.",
            },
        )
    local_day = func.date(func.timezone("America/Chicago", ScheduledMeeting.meeting_date))
    stmt = (
        select(ScheduledMeeting, Committee)
        .outerjoin(Committee, ScheduledMeeting.committee_id == Committee.id)
        .where(
            local_day >= first,
            local_day <= last,
            real_meeting_clause(ScheduledMeeting),
        )
        .order_by(ScheduledMeeting.meeting_date.asc(), ScheduledMeeting.id.asc())
        .limit(limit)
    )
    juris = resolve_jurisdiction(jurisdiction)
    if juris is not None:
        stmt = stmt.where(ScheduledMeeting.jurisdiction == juris)
    rows = (await db.execute(stmt)).all()
    docs_by_meeting = await fetch_documents_by_meeting(db, [m.id for m, _ in rows])
    items = [
        _calendar_meeting_json(m, c, docs_by_meeting.get(m.id, []))
        for m, c in rows
    ]
    return {"from": first.isoformat(), "to": last.isoformat(), "meetings": items}


@router.get("/me/calendar/meetings")
async def read_my_calendar_meetings(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    from_: Annotated[date | None, Query(alias="from")] = None,
    to: date | None = None,
) -> JSONResponse:
    """The signed-in reader's Mine meetings as JSON, including exhibit counts
    and direct document links."""
    mine = await mine_meetings(db, user, org_id=_request_org_id(request))
    if from_ is not None or to is not None:
        filtered: list[MineMeeting] = []
        for item in mine:
            day = item.meeting.meeting_date.astimezone(AR_TZ).date()
            if from_ is not None and day < from_:
                continue
            if to is not None and day > to:
                continue
            filtered.append(item)
        mine = filtered
    payload = [
        _calendar_meeting_json(
            item.meeting, item.committee, item.documents, reasons=item.reasons
        )
        for item in mine[:FEED_MAX_EVENTS]
    ]
    return JSONResponse(content={"meetings": payload}, headers=_NO_STORE)


def _calendar_meeting_json(
    m: ScheduledMeeting,
    c: Committee | None,
    docs: list[HearingDocumentInfo],
    *,
    reasons: list[str] | None = None,
) -> dict:
    title = tidy_title(m.description or (c.name if c else "") or "") or "Meeting"
    out = {
        "id": str(m.id),
        "arkleg_meeting_id": m.arkleg_meeting_id,
        "arkleg_hearing_slug": m.arkleg_hearing_slug,
        "jurisdiction": m.jurisdiction,
        "title": title,
        "meeting_date": m.meeting_date.isoformat(),
        "time_known": posted_time_known(m.meeting_date),
        "location": m.location,
        "description": m.description,
        "is_legislative": m.is_legislative,
        "is_cancelled": m.is_cancelled,
        "committee": (
            {
                "id": str(c.id),
                "name": c.name,
                "chamber": c.chamber,
                "arkleg_committee_id": c.arkleg_committee_id,
            }
            if c is not None
            else None
        ),
        "agenda_pdf_url": m.agenda_pdf_url,
        "has_agenda": bool(m.agenda_pdf_url) or bool(m.agenda_text),
        "document_count": len(docs),
        "documents": [d.model_dump(mode="json") for d in docs],
    }
    if reasons is not None:
        out["reasons"] = list(reasons)
    return out


@router.api_route("/calendar/{token}.ics", methods=["GET", "HEAD"], include_in_schema=False)
async def public_feed(token: str, db: DbSession) -> Response:
    """The reader's Mine meetings as iCalendar. Unknown and revoked tokens get
    the same plain 404. The path is redacted from access logs
    (log_redaction.install_access_log_redaction)."""
    if not _TOKEN_RE.match(token):
        return _not_found()
    pair = (
        await db.execute(
            select(User, UserCalendarLink)
            .join(UserCalendarLink, UserCalendarLink.user_id == User.id)
            .where(UserCalendarLink.feed_token_hash == token_hash(token))
        )
    ).first()
    if pair is None:
        return _not_found()
    row, link = pair
    now = _now()
    body = render_calendar(
        feed_events(
            await mine_meetings(
                db,
                row,
                now,
                org_id=link.feed_org_id,
                scope=link.feed_scope or "tracked",
            ),
            now,
        )
    )
    return Response(
        content=body,
        media_type="text/calendar; charset=utf-8",
        headers={
            "Cache-Control": "private, max-age=900",
            "X-Robots-Tag": "noindex",
            "Referrer-Policy": "no-referrer",
        },
    )


# ---------------------------------------------------------------------------
# The reader's own calendar, overlaid in the app
# ---------------------------------------------------------------------------


class ExternalIn(BaseModel):
    # No pydantic constraints: a validation error would echo the value back.
    url: str


def _fail(code: str) -> HTTPException:
    messages = {
        safe_fetch.NOT_HTTPS: "Use the calendar's https address.",
        safe_fetch.BLOCKED_ADDRESS: "That address is not allowed.",
        safe_fetch.UNREACHABLE: "That calendar could not be reached.",
        safe_fetch.TOO_LARGE: "That calendar is too large.",
        NOT_A_CALENDAR: "That address is not a calendar.",
    }
    return HTTPException(
        status_code=422, detail={"code": code, "message": messages.get(code, "Not saved.")}
    )


def normalize_external_url(raw: str) -> str:
    """https URL for a pasted address (webcal rewritten), or FetchError."""
    url = raw.strip()
    if not url or len(url) > EXTERNAL_MAX_URL or any(ch.isspace() for ch in url):
        raise safe_fetch.FetchError(safe_fetch.NOT_HTTPS)
    lower = url.lower()
    for prefix in ("webcals://", "webcal://"):
        if lower.startswith(prefix):
            url = "https://" + url[len(prefix):]
            break
    safe_fetch.check_url(url)
    return url


def url_host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def url_hint(url: str) -> str:
    path = urlsplit(url).path or ""
    return "..." + path[-6:] if path else ""


@dataclass
class _Cached:
    at: float
    fetched_at: datetime
    body: bytes | None
    error: str | None


_CACHE: dict[tuple[uuid.UUID, str], _Cached] = {}
CACHE_TTL_S = 300.0
CACHE_ERROR_TTL_S = 60.0
CACHE_MAX_ENTRIES = 512


def _cache_key(user_id: uuid.UUID, url: str) -> tuple[uuid.UUID, str]:
    return (user_id, hashlib.sha256(url.encode("utf-8")).hexdigest())


def clear_cache(user_id: uuid.UUID | None = None) -> None:
    if user_id is None:
        _CACHE.clear()
        return
    for key in [k for k in _CACHE if k[0] == user_id]:
        _CACHE.pop(key, None)


def _cache_put(key: tuple[uuid.UUID, str], entry: _Cached) -> None:
    if len(_CACHE) >= CACHE_MAX_ENTRIES and key not in _CACHE:
        oldest = min(_CACHE, key=lambda k: _CACHE[k].at)
        _CACHE.pop(oldest, None)
    _CACHE[key] = entry


async def _fetch_calendar(url: str) -> bytes:
    body = await safe_fetch.fetch(url)
    if not looks_like_calendar(body):
        raise safe_fetch.FetchError(NOT_A_CALENDAR)
    return body


async def _cached_fetch(user_id: uuid.UUID, url: str) -> _Cached:
    key = _cache_key(user_id, url)
    hit = _CACHE.get(key)
    if hit is not None:
        ttl = CACHE_TTL_S if hit.error is None else CACHE_ERROR_TTL_S
        if monotime.monotonic() - hit.at < ttl:
            return hit
    try:
        entry = _Cached(monotime.monotonic(), _now(), await _fetch_calendar(url), None)
    except safe_fetch.FetchError as exc:
        logger.info("calendar import fetch failed: %s", exc.code)
        entry = _Cached(monotime.monotonic(), _now(), None, exc.code)
    _cache_put(key, entry)
    return entry


MAX_OAUTH_CONNECTIONS = 5


async def _oauth_rows(db: AsyncSession, user_id: uuid.UUID) -> list[UserCalendarOAuth]:
    return list(
        (
            await db.execute(
                select(UserCalendarOAuth)
                .where(UserCalendarOAuth.user_id == user_id)
                .order_by(UserCalendarOAuth.connected_at.asc(), UserCalendarOAuth.id.asc())
            )
        ).scalars()
    )


async def _oauth_row_by_id(
    db: AsyncSession, user_id: uuid.UUID, connection_id: uuid.UUID
) -> UserCalendarOAuth | None:
    return (
        await db.execute(
            select(UserCalendarOAuth).where(
                UserCalendarOAuth.id == connection_id,
                UserCalendarOAuth.user_id == user_id,
            )
        )
    ).scalar_one_or_none()


async def _drop_oauth_row(db: AsyncSession, row: UserCalendarOAuth) -> None:
    """Delete one OAuth connection, remove its secondary StateGov calendar
    best-effort, and for Google revoke the grant (best effort). Caller commits."""
    await push_sync.clear_user_push_calendar(db, row, delete_calendar=True)
    provider, enc = row.provider, row.refresh_token_enc
    await db.execute(delete(UserCalendarOAuth).where(UserCalendarOAuth.id == row.id))
    with contextlib.suppress(oauth.OAuthError):
        await oauth.revoke(provider, oauth.decrypt(enc))


async def _drop_oauth(
    db: AsyncSession, user_id: uuid.UUID, *, read_only_only: bool = False
) -> None:
    """Delete OAuth connections for a reader. When `read_only_only=True`,
    preserves active live-push calendars (so pasting an .ics overlay link never
    destroys Outlook/Google push sync). Caller commits."""
    rows = await _oauth_rows(db, user_id)
    for row in rows:
        if read_only_only and row.push_enabled and row.can_write:
            continue
        await _drop_oauth_row(db, row)


@router.put("/me/calendar/external")
async def save_external(body: ExternalIn, db: DbSession, user: CurrentUser) -> JSONResponse:
    """Save the reader's calendar address after one guarded fetch proves it
    is an iCalendar. Errors are 422 with a detail code and never echo it.
    A saved link replaces read-only OAuth overlay connections without wiping
    active live-push calendars."""
    try:
        url = normalize_external_url(body.url)
        fetched = await _fetch_calendar(url)
    except safe_fetch.FetchError as exc:
        logger.info("calendar import save refused: %s", exc.code)
        raise _fail(exc.code) from None
    row = await _ensure_link(db, user.id)
    row.external_url = url
    row.external_saved_at = _now()
    saved_at = row.external_saved_at
    await _drop_oauth(db, user.id, read_only_only=True)
    await db.commit()
    clear_cache(user.id)
    _cache_put(_cache_key(user.id, url), _Cached(monotime.monotonic(), _now(), fetched, None))
    return JSONResponse(
        content={
            "connected": True,
            "provider": None,
            "host": url_host(url),
            "hint": url_hint(url),
            "saved_at": saved_at.isoformat(),
        },
        headers=_NO_STORE,
    )


@router.delete("/me/calendar/external", status_code=status.HTTP_204_NO_CONTENT)
async def delete_external(
    db: DbSession,
    user: CurrentUser,
    connection_id: Annotated[uuid.UUID | None, Query(alias="id")] = None,
    link_only: bool = False,
) -> Response:
    if connection_id is not None:
        target = await _oauth_row_by_id(db, user.id, connection_id)
        if target is not None:
            await _drop_oauth_row(db, target)
            await db.commit()
            clear_cache(user.id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    row = await _link(db, user.id)
    if row is not None and row.external_url is not None:
        row.external_url = None
        row.external_saved_at = None
    if not link_only:
        await _drop_oauth(db, user.id)
    await db.commit()
    clear_cache(user.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/me/calendar/oauth/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_oauth_connection(
    connection_id: uuid.UUID, db: DbSession, user: CurrentUser
) -> Response:
    """Disconnect one specific OAuth calendar without affecting others."""
    target = await _oauth_row_by_id(db, user.id, connection_id)
    if target is not None:
        await _drop_oauth_row(db, target)
        await db.commit()
        clear_cache(user.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _event_json(e: ExternalEvent) -> dict:
    return {
        "id": e.id,
        "title": e.title,
        "start": e.start,
        "end": e.end,
        "all_day": e.all_day,
        "location": e.location,
    }


async def _oauth_access_token(db: AsyncSession, row: UserCalendarOAuth, force: bool = False) -> str:
    """A live access token for the connection, refreshed and stored when it
    has expired (or when `force`). Raises oauth.OAuthError."""
    return await push_sync.get_access_token(db, row, force=force)


async def _oauth_events(
    db: AsyncSession, row: UserCalendarOAuth, first: date, last: date
) -> list[ExternalEvent]:
    start = datetime.combine(first, datetime.min.time(), tzinfo=AR_TZ)
    stop = datetime.combine(last + timedelta(days=1), datetime.min.time(), tzinfo=AR_TZ)
    token = await _oauth_access_token(db, row)
    try:
        return await oauth.list_events(row.provider, token, start, stop)
    except oauth.UnauthorizedError:
        token = await _oauth_access_token(db, row, force=True)
        try:
            return await oauth.list_events(row.provider, token, start, stop)
        except oauth.UnauthorizedError:
            raise oauth.OAuthError(oauth.RECONNECT) from None


async def _read_oauth(
    db: AsyncSession, user_id: uuid.UUID, row: UserCalendarOAuth, first: date, last: date
) -> dict:
    out: dict = {
        "connected": True,
        "provider": row.provider,
        "host": oauth.PROVIDERS[row.provider].host if row.provider in oauth.PROVIDERS else "",
        "account": row.account_email,
        "hint": "",
        "fetched_at": None,
        "events": [],
        "error": None,
        "oauth": oauth.configured(),
        "can_write": bool(row.can_write),
        "push_enabled": bool(row.push_enabled),
        "push_scope": row.push_scope or "tracked",
        "last_pushed_at": row.last_pushed_at.isoformat() if row.last_pushed_at else None,
        "last_push_error": row.last_push_error,
        "last_push_count": row.last_push_count,
    }
    if row.last_error == oauth.RECONNECT:
        # The grant is gone; only connecting again fixes it.
        out["error"] = oauth.RECONNECT
        return out
    key = _cache_key(user_id, f"oauth:{row.id}:{row.provider}:{first.isoformat()}:{last.isoformat()}")
    hit = _CACHE.get(key)
    if hit is not None:
        ttl = CACHE_TTL_S if hit.error is None else CACHE_ERROR_TTL_S
        if monotime.monotonic() - hit.at < ttl:
            if hit.error is not None or hit.body is None:
                out["error"] = hit.error or safe_fetch.UNREACHABLE
            else:
                out["fetched_at"] = hit.fetched_at.isoformat()
                out["events"] = json.loads(hit.body)
            return out
    if row.provider not in oauth.configured():
        out["error"] = safe_fetch.UNREACHABLE
        return out
    try:
        events = [_event_json(e) for e in await _oauth_events(db, row, first, last)]
    except oauth.OAuthError as exc:
        code = exc.code if exc.code == oauth.RECONNECT else safe_fetch.UNREACHABLE
        logger.info("calendar oauth read failed: %s", exc.code)
        if code == oauth.RECONNECT:
            row.last_error = code
            row.last_error_at = _now()
            row.access_token_enc = None
            row.access_expires_at = None
            await db.commit()
        else:
            _cache_put(key, _Cached(monotime.monotonic(), _now(), None, code))
        out["error"] = code
        return out
    fetched = _now()
    _cache_put(key, _Cached(monotime.monotonic(), fetched, json.dumps(events).encode("utf-8"), None))
    out["fetched_at"] = fetched.isoformat()
    out["events"] = events
    return out


@router.get("/me/calendar/external")
async def read_external(
    db: DbSession,
    user: CurrentUser,
    from_: Annotated[date | None, Query(alias="from")] = None,
    to: date | None = None,
) -> JSONResponse:
    """The reader's own calendar events in [from, to] (Arkansas days).
    `oauth` lists the providers the app may offer a one-click connect for."""
    today = datetime.now(AR_TZ).date()
    first = from_ or today - timedelta(days=EXTERNAL_DEFAULT_BACK_DAYS)
    last = to or today + timedelta(days=EXTERNAL_DEFAULT_AHEAD_DAYS)
    if last < first or (last - first).days > EXTERNAL_MAX_SPAN_DAYS:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "bad_range",
                "message": f"Choose a range of at most {EXTERNAL_MAX_SPAN_DAYS} days.",
            },
        )
    all_conns = await _oauth_rows(db, user.id)
    readable = [c for c in all_conns if c.can_read]
    if readable:
        if len(readable) == 1:
            single = await _read_oauth(db, user.id, readable[0], first, last)
            single["connections"] = [
                {
                    "id": str(readable[0].id),
                    "provider": readable[0].provider,
                    "account": readable[0].account_email,
                    "error": single.get("error"),
                }
            ]
            return JSONResponse(content=single, headers=_NO_STORE)
        parts = [await _read_oauth(db, user.id, c, first, last) for c in readable]
        merged: list[dict] = []
        seen_ids: set[str] = set()
        for part in parts:
            for ev in part.get("events") or []:
                ev_id = str(ev.get("id") or "")
                if ev_id and ev_id in seen_ids:
                    continue
                if ev_id:
                    seen_ids.add(ev_id)
                merged.append(ev)
        merged.sort(key=lambda x: (str(x.get("start") or "")[:10], not x.get("all_day"), str(x.get("start") or "")))
        primary = parts[0]
        first_err = next((p["error"] for p in parts if p.get("error")), None)
        latest_fetched = max((p["fetched_at"] for p in parts if p.get("fetched_at")), default=None)
        return JSONResponse(
            content={
                **primary,
                "fetched_at": latest_fetched,
                "events": merged[:1000],
                "error": first_err,
                "connections": [
                    {
                        "id": str(c.id),
                        "provider": c.provider,
                        "account": c.account_email,
                        "error": p.get("error"),
                    }
                    for c, p in zip(readable, parts, strict=True)
                ],
            },
            headers=_NO_STORE,
        )
    row = await _link(db, user.id)
    if row is None or not row.external_url:
        return JSONResponse(
            content={"connected": False, "oauth": oauth.configured()}, headers=_NO_STORE
        )
    url = row.external_url
    out: dict = {
        "connected": True,
        "provider": None,
        "host": url_host(url),
        "hint": url_hint(url),
        "fetched_at": None,
        "events": [],
        "error": None,
        "oauth": oauth.configured(),
    }
    got = await _cached_fetch(user.id, url)
    if got.error is not None or got.body is None:
        out["error"] = got.error or safe_fetch.UNREACHABLE
        return JSONResponse(content=out, headers=_NO_STORE)
    try:
        # Parsing and expanding a large calendar is CPU work; keep it off the loop.
        events = await asyncio.to_thread(expand_events, got.body, first, last)
    except NotACalendarError:
        out["error"] = NOT_A_CALENDAR
        return JSONResponse(content=out, headers=_NO_STORE)
    out["fetched_at"] = got.fetched_at.isoformat()
    out["events"] = [_event_json(e) for e in events]
    return JSONResponse(content=out, headers=_NO_STORE)


# ---------------------------------------------------------------------------
# One-click connect (OAuth)
# ---------------------------------------------------------------------------


def _oauth_unavailable(provider: str) -> HTTPException | None:
    if provider not in oauth.PROVIDERS:
        return HTTPException(
            status_code=404, detail={"code": "unknown_provider", "message": "Not found."}
        )
    if provider not in oauth.configured():
        return HTTPException(
            status_code=503,
            detail={"code": "provider_not_configured", "message": "Not available yet."},
        )
    return None


class OAuthStartIn(BaseModel):
    # "app": the phone apps, which get the reader back by their deep link.
    client: Literal["web", "app"] = "web"
    # "read": narrow read-only overlay; "push" / "both": also request write
    # permission for a dedicated secondary "StateGov" calendar.
    mode: Literal["read", "push", "both"] = "read"
    scope: Literal["tracked", "all"] = "tracked"


class OAuthCompleteIn(BaseModel):
    ticket: str
    flow: str


class PushSettingsIn(BaseModel):
    connection_id: uuid.UUID | None = None
    enabled: bool | None = None
    scope: Literal["tracked", "all"] | None = None


class PushSyncIn(BaseModel):
    connection_id: uuid.UUID | None = None


def _connection_json(row: UserCalendarOAuth) -> dict:
    return {
        "id": str(row.id),
        "provider": row.provider,
        "account": row.account_email,
        "can_read": bool(row.can_read),
        "can_write": bool(row.can_write),
        "enabled": bool(row.push_enabled and row.can_write),
        "scope": row.push_scope or "tracked",
        "calendar_id": row.push_calendar_id,
        "last_pushed_at": row.last_pushed_at.isoformat() if row.last_pushed_at else None,
        "last_push_error": row.last_push_error or (
            oauth.RECONNECT if row.last_error == oauth.RECONNECT else None
        ),
        "event_count": row.last_push_count or 0,
    }


def _push_status_json(rows: list[UserCalendarOAuth]) -> dict:
    providers = oauth.configured()
    conns = [_connection_json(r) for r in rows]
    # Primary summary row prefers an enabled write-capable connection, else first row.
    primary = next((r for r in rows if r.push_enabled and r.can_write), None) or (
        rows[0] if rows else None
    )
    if primary is None:
        return {
            "connected": False,
            "provider": None,
            "account": None,
            "can_write": False,
            "enabled": False,
            "scope": "tracked",
            "calendar_id": None,
            "last_pushed_at": None,
            "last_push_error": None,
            "event_count": 0,
            "connections": [],
            "max_connections": MAX_OAUTH_CONNECTIONS,
            "oauth": providers,
        }
    any_enabled = any(r.push_enabled and r.can_write for r in rows)
    any_write = any(r.can_write for r in rows)
    any_err = next((c["last_push_error"] for c in conns if c["last_push_error"]), None)
    return {
        "connected": True,
        "provider": primary.provider,
        "account": primary.account_email,
        "can_write": any_write,
        "enabled": any_enabled,
        "scope": primary.push_scope or "tracked",
        "calendar_id": primary.push_calendar_id,
        "last_pushed_at": primary.last_pushed_at.isoformat() if primary.last_pushed_at else None,
        "last_push_error": any_err,
        "event_count": primary.last_push_count or 0,
        "connections": conns,
        "max_connections": MAX_OAUTH_CONNECTIONS,
        "oauth": providers,
    }


async def _push_scope_counts(
    db: AsyncSession, user: User, org_id: str | None
) -> tuple[int, int]:
    """(tracked_count, all_count) in the live push sync window, in one pass."""
    items = await mine_meetings(
        db,
        user,
        org_id=org_id,
        scope="all",
        past_days=push_sync.PUSH_PAST_DAYS,
        ahead_days=push_sync.PUSH_AHEAD_DAYS,
    )
    all_n = min(len(items), push_sync.PUSH_MAX_EVENTS)
    tracked_n = min(sum(1 for it in items if it.reasons), push_sync.PUSH_MAX_EVENTS)
    return tracked_n, all_n


def _best_org(request: Request, rows: list[UserCalendarOAuth]) -> str | None:
    return _request_org_id(request) or next((r.push_org_id for r in rows if r.push_org_id), None)


@router.get("/me/calendar/push")
async def read_push_status(
    request: Request, db: DbSession, user: CurrentUser
) -> JSONResponse:
    """Status of the reader's live StateGov -> Outlook/Google push calendars."""
    rows = await _oauth_rows(db, user.id)
    tracked_n, all_n = await _push_scope_counts(db, user, _best_org(request, rows))
    out = _push_status_json(rows)
    out["tracked_count"] = tracked_n
    out["all_count"] = all_n
    return JSONResponse(content=out, headers=_NO_STORE)


@router.put("/me/calendar/push")
async def update_push_settings(
    request: Request,
    body: PushSettingsIn,
    db: DbSession,
    user: CurrentUser,
) -> JSONResponse:
    """Toggle live push sync or change scope (`tracked` vs `all`) for one
    connection (by `connection_id`) or all connected calendars."""
    if body.connection_id is not None:
        one = await _oauth_row_by_id(db, user.id, body.connection_id)
        targets = [one] if one is not None else []
    else:
        targets = await _oauth_rows(db, user.id)
    if not targets:
        raise HTTPException(
            status_code=400,
            detail={"code": "not_connected", "message": "Connect Outlook or Google first."},
        )
    if body.enabled is True and not any(r.can_write for r in targets):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "write_access_required",
                "message": "Reconnect to allow StateGov to update its calendar.",
            },
        )
    org_id = _request_org_id(request)
    changed = False
    for row in targets:
        row_changed = False
        if org_id is not None and row.push_org_id != org_id:
            row.push_org_id = org_id
            row_changed = True
        if body.scope is not None and body.scope != row.push_scope:
            row.push_scope = body.scope
            row_changed = True
        if body.enabled is not None and row.can_write and body.enabled != row.push_enabled:
            row.push_enabled = body.enabled
            row_changed = True
            if not body.enabled:
                await push_sync.clear_user_push_calendar(db, row, delete_calendar=False)
                row.last_push_error = None
        if row_changed:
            row.updated_at = _now()
            changed = True
    if changed:
        await db.commit()
    sync_out = None
    if any(r.push_enabled and r.can_write for r in targets):
        sync_out = (
            await push_sync.sync_user_calendar(
                db, user.id, connection_id=body.connection_id
            )
        ).to_dict()
    rows = await _oauth_rows(db, user.id)
    out = _push_status_json(rows)
    tracked_n, all_n = await _push_scope_counts(db, user, _best_org(request, rows))
    out["tracked_count"] = tracked_n
    out["all_count"] = all_n
    if sync_out is not None:
        out["sync"] = sync_out
    return JSONResponse(content=out, headers=_NO_STORE)


@router.post("/me/calendar/push/sync")
async def trigger_push_sync(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    body: PushSyncIn | None = None,
) -> JSONResponse:
    """Immediately reconcile one or all of the reader's StateGov calendars."""
    conn_id = body.connection_id if body is not None else None
    if conn_id is not None:
        one = await _oauth_row_by_id(db, user.id, conn_id)
        targets = [one] if one is not None else []
    else:
        targets = await _oauth_rows(db, user.id)
    active = [r for r in targets if r.push_enabled and r.can_write]
    if not active:
        raise HTTPException(
            status_code=400,
            detail={"code": "push_not_enabled", "message": "Live calendar sync is not active."},
        )
    org_id = _request_org_id(request)
    if org_id is not None:
        updated_org = False
        for row in active:
            if row.push_org_id != org_id:
                row.push_org_id = org_id
                row.updated_at = _now()
                updated_org = True
        if updated_org:
            await db.commit()
    result = await push_sync.sync_user_calendar(db, user.id, connection_id=conn_id)
    rows = await _oauth_rows(db, user.id)
    out = _push_status_json(rows)
    tracked_n, all_n = await _push_scope_counts(db, user, _best_org(request, rows))
    out["tracked_count"] = tracked_n
    out["all_count"] = all_n
    out["sync"] = result.to_dict()
    return JSONResponse(content=out, headers=_NO_STORE)


@router.post("/me/calendar/oauth/{provider}/start")
async def oauth_start(
    request: Request,
    provider: str,
    user: CurrentUser,
    body: OAuthStartIn | None = None,
) -> JSONResponse:
    """The provider's sign-in URL for this reader, and the flow ID the app
    keeps on the device until it completes. The state inside the URL is bound
    to the reader and the flow and opens for ten minutes."""
    err = _oauth_unavailable(provider)
    if err is not None:
        raise err
    flow, flow_hash = oauth.new_flow()
    app = body is not None and body.client == "app"
    want_push = body is not None and body.mode in ("push", "both")
    scope = body.scope if body is not None else "tracked"
    org_id = _request_org_id(request)
    state, challenge = oauth.make_state(
        user.id,
        provider,
        flow_hash,
        app,
        want_push=want_push,
        push_scope=scope,
        org_id=org_id,
    )
    mode = body.mode if body is not None else "read"
    return JSONResponse(
        content={
            "url": oauth.authorize_url(provider, state, challenge, mode=mode),
            "flow": flow,
        },
        headers=_NO_STORE,
    )


def _back_to_app(params: dict[str, str], app: bool = False) -> RedirectResponse:
    query = "&".join(f"{k}={v}" for k, v in {"connect": "1", **params}.items())
    base = oauth.APP_RETURN if app else f"{oauth.redirect_base()}/#/calendar"
    return RedirectResponse(
        f"{base}?{query}",
        status_code=status.HTTP_302_FOUND,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


_SHORT_CODE = re.compile(r"^[a-z_]{1,32}$")


@router.get("/calendar/oauth/{provider}/callback", include_in_schema=False)
async def oauth_callback(
    provider: str,
    db: DbSession,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    """Where the provider sends the reader back. Public, and it saves nothing
    to any account: whoever started the flow may not be whoever signed in at
    the provider (login CSRF). It parks the tokens behind a single-use ticket
    and sends that ticket to the app, which completes with its own session.
    Always a 302 to the app's calendar, never an error page; the query string
    is redacted from access logs (log_redaction)."""
    app = False
    want_push = False

    def fail(reason: str) -> RedirectResponse:
        logger.info("calendar oauth callback failed: %s", reason)
        safe = reason if _SHORT_CODE.match(reason) else oauth.EXCHANGE_FAILED
        params = {"cal": "error", "code": safe}
        if want_push:
            params["push"] = "1"
        return _back_to_app(params, app)

    if provider not in oauth.PROVIDERS:
        return fail(oauth.BAD_STATE)
    if state:
        # Only to send an error back to the apps when they started the flow.
        with contextlib.suppress(oauth.OAuthError):
            parsed = oauth.read_state(state, provider)
            app = parsed.app
            want_push = parsed.want_push
    if provider not in oauth.configured():
        return fail(oauth.NOT_CONFIGURED)
    if error:
        return fail(oauth.DENIED if error == "access_denied" else oauth.EXCHANGE_FAILED)
    if not code or not state:
        return fail(oauth.BAD_STATE)
    try:
        st = oauth.read_state(state, provider)
        want_push = st.want_push
    except oauth.OAuthError as exc:
        return fail(exc.code)
    if (await db.execute(select(User.id).where(User.id == st.user_id))).scalar_one_or_none() is None:
        return fail(oauth.BAD_STATE)
    try:
        tokens = await oauth.exchange_code(
            provider, code, st.verifier, want_write=st.want_push
        )
    except oauth.OAuthError as exc:
        return fail(exc.code)

    now = _now()
    ticket, ticket_hash = oauth.new_ticket()
    await db.execute(delete(CalendarOAuthTicket).where(CalendarOAuthTicket.expires_at < now))
    db.add(
        CalendarOAuthTicket(
            ticket_hash=ticket_hash,
            user_id=st.user_id,
            provider=provider,
            flow_hash=st.flow_hash,
            tokens_enc=oauth.seal_tokens(tokens),
            want_push=st.want_push,
            push_scope=st.push_scope,
            org_id=st.org_id,
            expires_at=now + timedelta(seconds=oauth.TICKET_TTL_S),
        )
    )
    await db.commit()
    params = {"cal": "done", "provider": provider, "ticket": ticket}
    if st.want_push:
        params["push"] = "1"
    return _back_to_app(params, app)


@router.post("/me/calendar/oauth/complete")
async def oauth_complete(
    request: Request,
    body: OAuthCompleteIn,
    db: DbSession,
    user: CurrentUser,
) -> JSONResponse:
    """Save the connection a callback parked. The ticket is spent on the first
    try, right or wrong. It must be unexpired, must belong to this reader (the
    one who started the flow) and must come with the flow ID that start gave
    this reader's app. Errors are 400 with code bad_ticket or expired."""

    def refuse(code: str, why: str) -> HTTPException:
        logger.info("calendar oauth complete refused: %s", why)
        return HTTPException(status_code=400, detail={"code": code, "message": "Try again."})

    parked = (
        await db.execute(
            delete(CalendarOAuthTicket)
            .where(CalendarOAuthTicket.ticket_hash == oauth.digest(body.ticket))
            .returning(CalendarOAuthTicket)
        )
    ).scalar_one_or_none()
    await db.commit()
    if parked is None:
        raise refuse(oauth.BAD_TICKET, "unknown or spent")
    try:
        tokens = oauth.open_tokens(parked.tokens_enc)
    except oauth.OAuthError:
        raise refuse(oauth.BAD_TICKET, "unreadable") from None
    why = (
        "another reader" if parked.user_id != user.id
        else "wrong flow" if not secrets.compare_digest(parked.flow_hash, oauth.digest(body.flow))
        else "expired" if parked.expires_at <= _now()
        else "not configured" if parked.provider not in oauth.configured()
        else None
    )
    if why is not None:
        # Drop the parked tokens without revoking: Google revocation ends every
        # token for that account and app, including a working connection the
        # reader already has. Only an explicit disconnect revokes.
        code = {"expired": oauth.EXPIRED, "not configured": oauth.NOT_CONFIGURED}.get(why)
        raise refuse(code or oauth.BAD_TICKET, why)
    enable_push = bool(parked.want_push and tokens.can_write)
    org_id = _request_org_id(request) or parked.org_id
    saved = await _save_oauth(
        db,
        user.id,
        parked.provider,
        tokens,
        enable_push=enable_push,
        push_scope=parked.push_scope or "tracked",
        org_id=org_id,
    )
    effective_push = bool(saved.push_enabled and saved.can_write)
    sync_out = None
    if effective_push:
        sync_out = (
            await push_sync.sync_user_calendar(db, user.id, connection_id=saved.id)
        ).to_dict()
    content: dict = {
        "connected": True,
        "provider": parked.provider,
        "account": tokens.email,
        "can_write": bool(saved.can_write),
        "push_enabled": effective_push,
    }
    if sync_out is not None:
        content["sync"] = sync_out
    return JSONResponse(content=content, headers=_NO_STORE)


async def _save_oauth(
    db: AsyncSession,
    user_id: uuid.UUID,
    provider: str,
    tokens: oauth.Tokens,
    *,
    enable_push: bool = False,
    push_scope: str = "tracked",
    org_id: str | None = None,
) -> UserCalendarOAuth:
    """Store or update one OAuth calendar connection for the reader.

    Reconnecting the same (provider, account_email) updates that row in place;
    connecting a different provider or account adds another calendar (up to
    MAX_OAUTH_CONNECTIONS) so a reader can sync Outlook and Google together.
    """
    now = _now()
    existing_rows = await _oauth_rows(db, user_id)
    email_key = tokens.email.lower() if tokens.email else None
    matched = next(
        (
            r
            for r in existing_rows
            if r.provider == provider
            and (
                (email_key is not None and (r.account_email or "").lower() == email_key)
                or (email_key is None and r.account_email is None)
            )
        ),
        None,
    )
    if matched is None and len(existing_rows) >= MAX_OAUTH_CONNECTIONS:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "max_calendars_reached",
                "message": f"You can connect up to {MAX_OAUTH_CONNECTIONS} calendars.",
            },
        )
    if matched is not None:
        if matched.can_write and matched.push_calendar_id and not tokens.can_write:
            # Narrower re-consent lost write access: tear down the remote
            # secondary calendar with the old write token before overwriting.
            await push_sync.clear_user_push_calendar(db, matched, delete_calendar=True)
        matched.account_email = tokens.email
        if tokens.refresh_token:
            matched.refresh_token_enc = oauth.encrypt(tokens.refresh_token)
        matched.access_token_enc = oauth.encrypt(tokens.access_token)
        matched.access_expires_at = tokens.expires_at
        matched.connected_at = now
        matched.last_error = None
        matched.last_error_at = None
        matched.can_read = bool(tokens.can_read)
        matched.can_write = bool(tokens.can_write)
        matched.push_enabled = bool(
            enable_push or (matched.push_enabled and tokens.can_write)
        )
        if enable_push:
            matched.push_scope = push_scope
        if org_id is not None:
            matched.push_org_id = org_id
        matched.last_push_error = None
        matched.updated_at = now
        saved = matched
    else:
        saved = UserCalendarOAuth(
            id=uuid.uuid4(),
            user_id=user_id,
            provider=provider,
            account_email=tokens.email,
            refresh_token_enc=oauth.encrypt(tokens.refresh_token or ""),
            access_token_enc=oauth.encrypt(tokens.access_token),
            access_expires_at=tokens.expires_at,
            connected_at=now,
            last_error=None,
            last_error_at=None,
            can_read=bool(tokens.can_read),
            can_write=bool(tokens.can_write),
            push_enabled=bool(enable_push),
            push_calendar_id=None,
            push_org_id=org_id,
            push_scope=push_scope,
            last_push_error=None,
            updated_at=now,
        )
        db.add(saved)
    if saved.can_read:
        link = await _link(db, user_id)
        if link is not None and link.external_url is not None:
            link.external_url = None
            link.external_saved_at = None
    try:
        await db.commit()
    except IntegrityError:
        # Concurrent complete for the same (user, provider, email): roll back
        # and update the winning row cleanly instead of returning 500.
        await db.rollback()
        existing_rows = await _oauth_rows(db, user_id)
        winner = next(
            (
                r
                for r in existing_rows
                if r.provider == provider
                and email_key is not None
                and (r.account_email or "").lower() == email_key
            ),
            None,
        )
        if winner is None:
            raise
        if tokens.refresh_token:
            winner.refresh_token_enc = oauth.encrypt(tokens.refresh_token)
        winner.access_token_enc = oauth.encrypt(tokens.access_token)
        winner.access_expires_at = tokens.expires_at
        winner.can_read = bool(tokens.can_read)
        winner.can_write = bool(tokens.can_write)
        winner.push_enabled = bool(enable_push or (winner.push_enabled and tokens.can_write))
        winner.updated_at = now
        await db.commit()
        saved = winner
    clear_cache(user_id)
    return saved
