"""GET /me/diff-events — agent-facing read stream of alert_events.

Per-user, Clerk-authed, opaque-cursor pagination, ascending by seq.
Embeds bill summary + source links on every event so the agent doesn't
have to round-trip back to /api/bills for context.
"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import CurrentUser
from ..cursor import decode_diff_cursor, encode_diff_cursor
from ..db import get_session
from ..workers.version_identity import biennium_session

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["me"])

ALLOWED_EVENT_TYPES = {
    "status_changed",
    "hearing_scheduled",
    "vote_recorded",
    "refile_detected",
    "agenda_posted",
    "action_added",
    "amendment_filed",
    "amendment_status_changed",
    "sponsor_changed",
    "version_added",
    "fiscal_impact_posted",
    "committee_referred",
    "agenda_changed",
    "agenda_amendment",
    "important_action",
}

ARKLEG_BILL_URL = (
    "https://www.arkleg.state.ar.us/Bills/Detail"
    "?id={bill_id}&ddBienniumSession={session_url}"
)


class BillSummary(BaseModel):
    bill_id: str
    session_code: str
    title: str | None
    status: str | None
    disposition: str
    tag: str | None


class SourceLinks(BaseModel):
    arkleg_bill_url: str | None
    platform_bill_api: str


class DiffEventOut(BaseModel):
    id: UUID
    seq: int
    event_type: str
    bill: BillSummary | None
    payload: dict
    created_at: datetime
    source_links: SourceLinks


class DiffEventsResponse(BaseModel):
    events: list[DiffEventOut]
    next_cursor: str
    has_more: bool


def _arkleg_bill_url(bill_number: str, session_code: str) -> str | None:
    session = biennium_session(session_code)
    if session is None:
        return None
    return ARKLEG_BILL_URL.format(bill_id=bill_number, session_url=session)


@router.get("/me/diff-events", response_model=DiffEventsResponse)
async def list_diff_events(
    db: DbSession,
    user: CurrentUser,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    types: str | None = Query(default=None),
    include_baseline: bool = Query(default=False),
    bill_id: str | None = Query(default=None, description="Filter to a specific bill (e.g., 'HB1001')"),
) -> DiffEventsResponse:
    try:
        since_seq = decode_diff_cursor(cursor)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    type_filter: list[str] | None = None
    if types:
        requested = [t.strip() for t in types.split(",") if t.strip()]
        invalid = [t for t in requested if t not in ALLOWED_EVENT_TYPES]
        if invalid:
            raise HTTPException(
                status_code=400, detail=f"invalid event_type(s): {invalid}"
            )
        type_filter = requested

    params: dict = {"uid": user.id, "lim": limit + 1}
    # A "teammate added a bill to a watch list" row is keyed to the person but
    # is the organization's news, shown only inside that organization
    # (GET /me/alerts checks membership and list scope). It is not part of
    # the person's own follow stream.
    where_parts = ["e.user_id = :uid", "e.event_type <> 'watchlist_bill_added'"]
    if since_seq is not None:
        where_parts.append("e.seq > :since_seq")
        params["since_seq"] = since_seq
    if not include_baseline:
        where_parts.append("coalesce(e.payload->>'baseline', 'false') != 'true'")
    if type_filter:
        where_parts.append("e.event_type = ANY(:types)")
        params["types"] = type_filter
    if bill_id:
        where_parts.append("UPPER(b.bill_id) = UPPER(:bill_id_filter)")
        params["bill_id_filter"] = bill_id

    where_sql = " AND ".join(where_parts)
    sql = text(
        f"""
        SELECT
            e.id, e.seq, e.event_type, e.payload, e.created_at,
            b.id AS bill_uuid, b.bill_id AS bill_number, b.title,
            b.status, b.disposition,
            s.code AS session_code,
            tb.tag AS tag
        FROM alert_events e
        LEFT JOIN bills b ON b.id = e.bill_id
        LEFT JOIN sessions s ON s.id = b.session_id
        LEFT JOIN tracked_bills tb
            ON tb.user_id = e.user_id AND tb.bill_id = e.bill_id
        WHERE ({where_sql}) AND (e.bill_id IS NULL OR NOT bill_is_hidden(e.bill_id))
        ORDER BY e.seq ASC
        LIMIT :lim
        """
    )

    rows = (await db.execute(sql, params)).all()
    has_more = len(rows) > limit
    rows = rows[:limit]

    events: list[DiffEventOut] = []
    last_seq: int | None = since_seq
    for r in rows:
        bill = None
        if r.bill_number is not None:
            bill = BillSummary(
                bill_id=r.bill_number,
                session_code=r.session_code,
                title=r.title,
                status=r.status,
                disposition=r.disposition,
                tag=r.tag,
            )
        arkleg_url = None
        if r.bill_number and r.session_code:
            arkleg_url = _arkleg_bill_url(r.bill_number, r.session_code)
        events.append(
            DiffEventOut(
                id=r.id,
                seq=r.seq,
                event_type=r.event_type,
                bill=bill,
                payload=r.payload,
                created_at=r.created_at,
                source_links=SourceLinks(
                    arkleg_bill_url=arkleg_url,
                    platform_bill_api=f"/api/bills/{r.bill_number}"
                    if r.bill_number
                    else "",
                ),
            )
        )
        last_seq = r.seq

    next_cursor = (
        encode_diff_cursor(last_seq) if last_seq is not None else (cursor or "")
    )
    return DiffEventsResponse(
        events=events, next_cursor=next_cursor, has_more=has_more
    )
