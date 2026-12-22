"""GET /api/tenants/{tenant_key}/changes — a firm's change feed, read headlessly.

Private feeds require both the feed service credential and the person and
organization resolved by MCP. Authorize before counts, filters and pagination.
Unbound legacy credentials cannot read private feeds.

Reserved `sub:` keys (email-only subscribers, see email_subscribers.py) are
refused. Those people have no firm and nothing reads their feed headlessly.

The response says what the firm watches (counts by item type) so a reader can
tell "no watch list" apart from "nothing changed", then the events newest
first. `cursor` pages to OLDER events.
"""

from __future__ import annotations

import hmac
import re
from datetime import date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import org_roles
from ..auth import active_org_id, recheck_restricted_org
from ..config import get_settings
from ..cursor import decode_diff_cursor, encode_diff_cursor
from ..db import get_session
from ..email_subscribers import SUBSCRIBER_TENANT_PREFIX
from ..org_ai_settings import connector_denial
from ..watch_list_scope import visible_lists
from ..workers.notifier import SUBSCRIBABLE_EVENT_TYPES
from .diff_events import ALLOWED_EVENT_TYPES, _arkleg_bill_url

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["tenant-changes"])

KNOWN_EVENT_TYPES = frozenset(ALLOWED_EVENT_TYPES) | frozenset(SUBSCRIBABLE_EVENT_TYPES) | {
    "topic_match",
    "agenda_published",
    "agenda_revised",
    "recommended_for_study",
}

MAX_TENANT_KEY = 200


def require_feed_token(
    x_stateleg_feed_token: Annotated[str | None, Header()] = None,
) -> None:
    """Read-only feed gate. 503 when unconfigured so a missing env reads as
    'feature off', not 'bad credentials' (same convention as tenant_watch)."""
    expected = get_settings().tenant_feed_token
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="tenant change feed is not configured",
        )
    if not x_stateleg_feed_token or not hmac.compare_digest(
        x_stateleg_feed_token.encode(), expected.encode()
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="invalid feed token"
        )


FeedAuth = Annotated[None, Depends(require_feed_token)]


async def feed_lists(
    db: AsyncSession, owner: str, actor: str | None, org: str | None
) -> frozenset[str] | None:
    """Never treat a missing actor or failed membership lookup as unrestricted."""
    denied = HTTPException(403, "organization membership required")
    if not org or owner != f"org:{org}" or not re.fullmatch(r"org_[A-Za-z0-9]{1,100}", org):
        raise denied
    if not actor or not re.fullmatch(r"user_[A-Za-z0-9]{10,60}", actor):
        raise denied
    role = await org_roles.fresh_member_role(db, org, actor)
    if role is None:
        raise denied
    claims = await recheck_restricted_org(db, {"sub": actor, "org_id": org})
    if active_org_id(claims) != org:
        raise denied
    ws = org_roles.Workspace(owner, actor, org, role, membership_verified=True)
    return await visible_lists(db, ws)


class WatchingOut(BaseModel):
    bills: int
    committees: int
    topics: int
    hearings: int
    total: int


class ChangeBill(BaseModel):
    bill_id: str
    session_code: str | None
    jurisdiction: str | None
    title: str | None
    status: str | None
    disposition: str | None


class ChangeCommittee(BaseModel):
    id: UUID
    name: str | None
    chamber: str | None


class ChangeSourceLinks(BaseModel):
    arkleg_bill_url: str | None
    # The agenda PDF or meeting document the event is about, when the emitter
    # recorded one. Echoed from the payload, never composed.
    document_url: str | None
    platform_bill_api: str | None


class ChangeOut(BaseModel):
    id: UUID
    seq: int
    event_type: str
    bill: ChangeBill | None
    committee: ChangeCommittee | None
    watchlist_id: str | None
    payload: dict
    created_at: datetime
    source_links: ChangeSourceLinks


class TenantChangesOut(BaseModel):
    watching: WatchingOut
    events: list[ChangeOut]
    # Pass back as `cursor` for the next (older) page. Null when there is none.
    next_cursor: str | None
    has_more: bool


def _https_url(value: object) -> str | None:
    return value if isinstance(value, str) and value.startswith("https://") else None


@router.get("/tenants/{tenant_key}/changes", response_model=TenantChangesOut)
async def list_tenant_changes(
    tenant_key: str,
    db: DbSession,
    _auth: FeedAuth,
    response: Response,
    x_stategov_acting_user: Annotated[str | None, Header()] = None,
    x_stategov_acting_org: Annotated[str | None, Header()] = None,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    types: str | None = Query(default=None),
    bill_id: str | None = Query(default=None, max_length=32),
    since: Annotated[date | None, Query()] = None,
) -> TenantChangesOut | Response:
    if not tenant_key or len(tenant_key) > MAX_TENANT_KEY:
        raise HTTPException(status_code=400, detail="invalid tenant key")
    if tenant_key.startswith(SUBSCRIBER_TENANT_PREFIX):
        raise HTTPException(status_code=404, detail="no firm feed for this key")

    denial = await connector_denial(db, tenant_key)
    if denial is not None:
        return denial

    response.headers["Cache-Control"] = "private, no-store"
    visible = await feed_lists(db, tenant_key, x_stategov_acting_user, x_stategov_acting_org)
    scope_sql = ""
    scope_params = {}
    if visible is not None:
        scope_sql = "AND coalesce(watchlist_id, 'default') = ANY(:allowed) "
        scope_params["allowed"] = list(visible)
    try:
        before_seq = decode_diff_cursor(cursor)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    type_filter: list[str] | None = None
    if types:
        requested = [t.strip() for t in types.split(",") if t.strip()]
        invalid = sorted(t for t in requested if t not in KNOWN_EVENT_TYPES)
        if invalid:
            raise HTTPException(
                status_code=400, detail=f"invalid event_type(s): {invalid}"
            )
        type_filter = requested

    counts = {
        row.item_type: row.n
        for row in (
            await db.execute(
                text(
                    "SELECT item_type, count(*) AS n FROM tenant_watch_subscriptions "
                    "WHERE tenant_key = :tk AND (bill_id IS NULL OR NOT bill_is_hidden(bill_id)) "
                    + scope_sql + "GROUP BY item_type"
                ),
                {"tk": tenant_key, **scope_params},
            )
        ).all()
    }
    watching = WatchingOut(
        bills=counts.get("bill", 0),
        committees=counts.get("committee", 0),
        topics=counts.get("topic", 0),
        hearings=counts.get("hearing", 0),
        total=sum(counts.values()),
    )

    params: dict = {"tk": tenant_key, "lim": limit + 1}
    where_parts = [
        "e.tenant_key = :tk",
        "coalesce(e.payload->>'baseline', 'false') != 'true'",
    ]
    if visible is not None:
        # Authorize through a current subscription owned by this organization.
        # A stale payload cannot assign an orphan or a moved event to a viewer.
        where_parts.extend([
            "tws.tenant_key = :tk",
            "coalesce(tws.watchlist_id, 'default') = ANY(:allowed)",
            "(e.payload->>'watchlist_id' IS NULL OR "
            "e.payload->>'watchlist_id' = coalesce(tws.watchlist_id, 'default'))",
        ])
        params.update(scope_params)
    if before_seq is not None:
        where_parts.append("e.seq < :before_seq")
        params["before_seq"] = before_seq
    if since is not None:
        where_parts.append("e.created_at >= :since")
        params["since"] = since
    if type_filter:
        where_parts.append("e.event_type = ANY(:types)")
        params["types"] = type_filter
    if bill_id:
        where_parts.append("UPPER(b.bill_id) = UPPER(:bill_id_filter)")
        params["bill_id_filter"] = bill_id.replace(" ", "")

    rows = (
        await db.execute(
            text(
                f"""
                SELECT
                    e.id, e.seq, e.event_type, e.payload, e.created_at,
                    b.bill_id AS bill_number, b.title, b.status, b.disposition,
                    s.code AS session_code, s.jurisdiction,
                    e.committee_id, c.name AS committee_name,
                    c.chamber AS committee_chamber,
                    tws.watchlist_id
                FROM alert_events e
                LEFT JOIN bills b       ON b.id = e.bill_id
                LEFT JOIN sessions s    ON s.id = b.session_id
                LEFT JOIN committees c  ON c.id = e.committee_id
                LEFT JOIN tenant_watch_subscriptions tws
                       ON tws.id = e.subscription_item_id
                WHERE {" AND ".join([*where_parts, "(e.bill_id IS NULL OR NOT bill_is_hidden(e.bill_id))"])}
                ORDER BY e.seq DESC
                LIMIT :lim
                """
            ),
            params,
        )
    ).all()
    has_more = len(rows) > limit
    rows = rows[:limit]

    events: list[ChangeOut] = []
    for r in rows:
        payload = r.payload if isinstance(r.payload, dict) else {}
        if visible is not None:
            # Free-form metadata can reference other clients. Return typed fields only.
            payload = {}
        bill = None
        arkleg_url = None
        if r.bill_number is not None:
            bill = ChangeBill(
                bill_id=r.bill_number,
                session_code=r.session_code,
                jurisdiction=r.jurisdiction,
                title=r.title,
                status=r.status,
                disposition=r.disposition,
            )
            if r.session_code and r.jurisdiction == "AR":
                arkleg_url = _arkleg_bill_url(r.bill_number, r.session_code)
        committee = None
        if r.committee_id is not None:
            committee = ChangeCommittee(
                id=r.committee_id, name=r.committee_name, chamber=r.committee_chamber
            )
        watchlist = r.watchlist_id or payload.get("watchlist_id")
        events.append(
            ChangeOut(
                id=r.id,
                seq=r.seq,
                event_type=r.event_type,
                bill=bill,
                committee=committee,
                watchlist_id=watchlist if isinstance(watchlist, str) else None,
                payload=payload,
                created_at=r.created_at,
                source_links=ChangeSourceLinks(
                    arkleg_bill_url=arkleg_url,
                    document_url=_https_url(payload.get("document_url"))
                    or _https_url(payload.get("agenda_pdf_url")),
                    platform_bill_api=f"/api/bills/{r.bill_number}"
                    if r.bill_number
                    else None,
                ),
            )
        )

    next_cursor = encode_diff_cursor(rows[-1].seq) if has_more and rows else None
    return TenantChangesOut(
        watching=watching, events=events, next_cursor=next_cursor, has_more=has_more
    )
