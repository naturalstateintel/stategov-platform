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

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .. import calendar_oauth as oauth
from .. import safe_fetch
from ..auth import CurrentUser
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


class FeedCreatedOut(BaseModel):
    url: str
    created_at: datetime


class FeedStatusOut(BaseModel):
    active: bool
    created_at: datetime | None


def feed_url(token: str) -> str:
    base = get_settings().api_public_base_url.rstrip("/")
    return f"{base}/api/calendar/{token}.ics"


@router.post(
    "/me/calendar/feed",
    response_model=FeedCreatedOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_feed(db: DbSession, user: CurrentUser) -> JSONResponse:
    """Create, or rotate, the reader's private feed URL. Shown once."""
    token = secrets.token_urlsafe(32)
    row = await _ensure_link(db, user.id)
    row.feed_token_hash = token_hash(token)
    row.feed_created_at = _now()
    created = row.feed_created_at
    await db.commit()
    body = FeedCreatedOut(url=feed_url(token), created_at=created)
    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content=body.model_dump(mode="json"),
        headers=_NO_STORE,
    )


@router.get("/me/calendar/feed", response_model=FeedStatusOut)
async def feed_status(db: DbSession, user: CurrentUser) -> FeedStatusOut:
    row = await _link(db, user.id)
    active = bool(row and row.feed_token_hash)
    return FeedStatusOut(active=active, created_at=row.feed_created_at if active else None)


@router.delete("/me/calendar/feed", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_feed(db: DbSession, user: CurrentUser) -> Response:
    row = await _link(db, user.id)
    if row is not None:
        row.feed_token_hash = None
        row.feed_created_at = None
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


async def mine_meetings(
    db: AsyncSession, user: User, now: datetime | None = None
) -> list[MineMeeting]:
    """The reader's Mine meetings from 14 days back to 60 days ahead."""
    now = now or _now()
    start = now - timedelta(days=FEED_PAST_DAYS)
    stop = now + timedelta(days=FEED_AHEAD_DAYS)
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

    # (ii) committees tracked or followed, matched by row and by ArkLeg code
    # within the same state (a committee keeps its code across sessions).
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
    for cid, mid, bid in (
        await db.execute(
            select(
                TenantWatchSubscription.committee_id,
                TenantWatchSubscription.scheduled_meeting_id,
                TenantWatchSubscription.bill_id,
            ).where(TenantWatchSubscription.tenant_key == owner)
        )
    ).all():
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
        if reasons:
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


def feed_events(mine: list[MineMeeting], now: datetime) -> list[FeedEvent]:
    events: list[FeedEvent] = []
    for item in mine[:FEED_MAX_EVENTS]:
        m, c = item.meeting, item.committee
        projected = item.editorial or m
        title = tidy_title(projected.description or (c.name if c else "") or "") or "Meeting"
        known = posted_time_known(m.meeting_date)
        link = HEARING_URL.format(id=m.id)
        lines = list(item.reasons)
        if item.editorial:
            for source in item.editorial.editorial_overlays:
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
        events.append(
            FeedEvent(
                uid=f"{m.id}@stategov.io",
                summary=f"Cancelled: {title}" if projected.is_cancelled else title,
                dtstamp=m.updated_at or now,
                start=m.meeting_date if known else m.meeting_date.astimezone(AR_TZ).date(),
                end=None,  # the record has no end time; never invent one
                location=m.location,
                description="\n".join(lines),
                url=link,
                cancelled=projected.is_cancelled,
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
    db: DbSession,
    user: CurrentUser,
    from_: Annotated[date | None, Query(alias="from")] = None,
    to: date | None = None,
) -> JSONResponse:
    """The signed-in reader's Mine meetings as JSON, including exhibit counts
    and direct document links."""
    mine = await mine_meetings(db, user)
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
    row = (
        await db.execute(
            select(User)
            .join(UserCalendarLink, UserCalendarLink.user_id == User.id)
            .where(UserCalendarLink.feed_token_hash == token_hash(token))
        )
    ).scalar_one_or_none()
    if row is None:
        return _not_found()
    now = _now()
    body = render_calendar(feed_events(await mine_meetings(db, row, now), now))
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


async def _oauth_row(db: AsyncSession, user_id: uuid.UUID) -> UserCalendarOAuth | None:
    return (
        await db.execute(select(UserCalendarOAuth).where(UserCalendarOAuth.user_id == user_id))
    ).scalar_one_or_none()


async def _drop_oauth(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Delete the reader's OAuth connection and, for Google, revoke the grant
    (best effort). The caller commits."""
    row = await _oauth_row(db, user_id)
    if row is None:
        return
    provider, enc = row.provider, row.refresh_token_enc
    await db.execute(delete(UserCalendarOAuth).where(UserCalendarOAuth.user_id == user_id))
    with contextlib.suppress(oauth.OAuthError):
        await oauth.revoke(provider, oauth.decrypt(enc))


@router.put("/me/calendar/external")
async def save_external(body: ExternalIn, db: DbSession, user: CurrentUser) -> JSONResponse:
    """Save the reader's calendar address after one guarded fetch proves it
    is an iCalendar. Errors are 422 with a detail code and never echo it.
    A saved link replaces an OAuth connection."""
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
    await _drop_oauth(db, user.id)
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
async def delete_external(db: DbSession, user: CurrentUser) -> Response:
    row = await _link(db, user.id)
    if row is not None and row.external_url is not None:
        row.external_url = None
        row.external_saved_at = None
    await _drop_oauth(db, user.id)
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
    now = _now()
    if (
        not force
        and row.access_token_enc
        and row.access_expires_at is not None
        and row.access_expires_at - timedelta(seconds=oauth.EXPIRY_SKEW_S) > now
    ):
        return oauth.decrypt(row.access_token_enc)
    tokens = await oauth.refresh(row.provider, oauth.decrypt(row.refresh_token_enc))
    row.access_token_enc = oauth.encrypt(tokens.access_token)
    row.access_expires_at = tokens.expires_at
    if tokens.refresh_token:
        # Microsoft rotates the refresh token on every use.
        row.refresh_token_enc = oauth.encrypt(tokens.refresh_token)
    row.last_error = None
    row.last_error_at = None
    await db.commit()
    return tokens.access_token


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
    }
    if row.last_error == oauth.RECONNECT:
        # The grant is gone; only connecting again fixes it.
        out["error"] = oauth.RECONNECT
        return out
    key = _cache_key(user_id, f"oauth:{row.provider}:{first.isoformat()}:{last.isoformat()}")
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
    connection = await _oauth_row(db, user.id)
    if connection is not None:
        return JSONResponse(
            content=await _read_oauth(db, user.id, connection, first, last), headers=_NO_STORE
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


class OAuthCompleteIn(BaseModel):
    ticket: str
    flow: str


@router.post("/me/calendar/oauth/{provider}/start")
async def oauth_start(
    provider: str, user: CurrentUser, body: OAuthStartIn | None = None
) -> JSONResponse:
    """The provider's sign-in URL for this reader, and the flow ID the app
    keeps on the device until it completes. The state inside the URL is bound
    to the reader and the flow and opens for ten minutes."""
    err = _oauth_unavailable(provider)
    if err is not None:
        raise err
    flow, flow_hash = oauth.new_flow()
    app = body is not None and body.client == "app"
    state, challenge = oauth.make_state(user.id, provider, flow_hash, app)
    return JSONResponse(
        content={"url": oauth.authorize_url(provider, state, challenge), "flow": flow},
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

    def fail(reason: str) -> RedirectResponse:
        logger.info("calendar oauth callback failed: %s", reason)
        safe = reason if _SHORT_CODE.match(reason) else oauth.EXCHANGE_FAILED
        return _back_to_app({"cal": "error", "code": safe}, app)

    if provider not in oauth.PROVIDERS:
        return fail(oauth.BAD_STATE)
    if state:
        # Only to send an error back to the apps when they started the flow.
        with contextlib.suppress(oauth.OAuthError):
            app = oauth.read_state(state, provider).app
    if provider not in oauth.configured():
        return fail(oauth.NOT_CONFIGURED)
    if error:
        return fail(oauth.DENIED if error == "access_denied" else oauth.EXCHANGE_FAILED)
    if not code or not state:
        return fail(oauth.BAD_STATE)
    try:
        st = oauth.read_state(state, provider)
    except oauth.OAuthError as exc:
        return fail(exc.code)
    if (await db.execute(select(User.id).where(User.id == st.user_id))).scalar_one_or_none() is None:
        return fail(oauth.BAD_STATE)
    try:
        tokens = await oauth.exchange_code(provider, code, st.verifier)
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
            expires_at=now + timedelta(seconds=oauth.TICKET_TTL_S),
        )
    )
    await db.commit()
    return _back_to_app({"cal": "done", "provider": provider, "ticket": ticket}, app)


@router.post("/me/calendar/oauth/complete")
async def oauth_complete(body: OAuthCompleteIn, db: DbSession, user: CurrentUser) -> JSONResponse:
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
    await _save_oauth(db, user.id, parked.provider, tokens)
    return JSONResponse(
        content={"connected": True, "provider": parked.provider, "account": tokens.email},
        headers=_NO_STORE,
    )


async def _save_oauth(
    db: AsyncSession, user_id: uuid.UUID, provider: str, tokens: oauth.Tokens
) -> None:
    """Store the reader's connection, replacing any other calendar."""
    now = _now()
    existing = await _oauth_row(db, user_id)
    if existing is not None and existing.provider != provider:
        # Switching providers: let go of the old grant first.
        await _drop_oauth(db, user_id)
    values = {
        "provider": provider,
        "account_email": tokens.email,
        "refresh_token_enc": oauth.encrypt(tokens.refresh_token or ""),
        "access_token_enc": oauth.encrypt(tokens.access_token),
        "access_expires_at": tokens.expires_at,
        "connected_at": now,
        "last_error": None,
        "last_error_at": None,
        "updated_at": now,
    }
    await db.execute(
        pg_insert(UserCalendarOAuth)
        .values(user_id=user_id, **values)
        .on_conflict_do_update(index_elements=["user_id"], set_=values)
    )
    link = await _link(db, user_id)
    if link is not None and link.external_url is not None:
        link.external_url = None
        link.external_saved_at = None
    await db.commit()
    clear_cache(user_id)
