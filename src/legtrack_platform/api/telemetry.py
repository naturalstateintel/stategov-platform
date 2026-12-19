"""Product usage: the app's event batches in, the operator's analytics out.

`POST /telemetry/batch` takes what a signed-in person's browser saw them do and
keeps the little of it usage_analytics.py allows. Staff are not counted: an
operator's batch is answered and dropped. `/admin/analytics/*` is the
operator's read, behind the same gate as every other admin surface
(admin_auth.require_admin).
"""

from __future__ import annotations

import logging
import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import admin_auth, entitlements, rate_limits, usage_analytics
from ..auth import DbSession, get_member_claims
from ..org_roles import Workspace
from .org_workspace import MemberWorkspace

logger = logging.getLogger(__name__)

router = APIRouter(tags=["telemetry"])
admin_router = APIRouter(prefix="/admin/analytics", tags=["analytics-admin"])

# The whole request, enforced before parsing (main.py, BodySizeLimitMiddleware).
TELEMETRY_PATH = "/api/telemetry/"
TELEMETRY_BODY_LIMIT_BYTES = 32 * 1024
BATCHES_PER_MINUTE = 60

AdminEmail = Annotated[str, Depends(admin_auth.require_admin)]
Tier = Literal["all", "free", "pro", "enterprise"]
Viewport = Literal["all", "desktop", "tablet", "mobile"]
Days = Annotated[int, Query(ge=1, le=usage_analytics.RETENTION_DAYS)]
OrgId = Annotated[str | None, Query(max_length=64)]
_ORG_ID_RE = re.compile(r"^[A-Za-z0-9_]+$")


def _normalize_org_id(org_id: str | None) -> str | None:
    if org_id is None or org_id == "":
        return None
    if not _ORG_ID_RE.fullmatch(org_id):
        raise HTTPException(status_code=422, detail="invalid org_id")
    return org_id


class EventIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    event_type: Literal["page_view", "page_leave", "click", "rage_click", "scroll"] = Field(
        validation_alias=AliasChoices("type", "event_type")
    )
    # Whatever the browser calls the page and the control. Both are cut down to
    # a route template and a fixed key before anything is stored.
    route: str = Field(min_length=1, max_length=512)
    component: str | None = Field(default=None, max_length=512)
    dwell_ms: float | None = Field(default=None, allow_inf_nan=False)
    scroll_pct: int | None = None
    x_pct: float | None = Field(default=None, allow_inf_nan=False)
    y_pct: float | None = Field(default=None, allow_inf_nan=False)


class BatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    viewport: Literal["mobile", "tablet", "desktop"]
    events: list[EventIn] = Field(min_length=1, max_length=50)


async def _is_operator(db: AsyncSession, claims: dict, user_id: str) -> bool:
    """Staff, by the session's role or the admin allowlist (admin_auth)."""
    meta = claims.get("public_metadata")
    if isinstance(meta, dict) and meta.get("role") == "operator":
        return True
    email = claims.get("email")
    if not isinstance(email, str) or not email:
        email = (
            await db.execute(
                text("SELECT email FROM users WHERE clerk_user_id = :uid"), {"uid": user_id}
            )
        ).scalar_one_or_none()
    return await admin_auth.is_admin_user(user_id, email)


async def _tier(ws: Workspace) -> str:
    if ws.is_org and ws.membership_verified:
        return usage_analytics.tier_for(is_org=True, allowed=frozenset())
    try:
        snapshot = await entitlements.lookup(None, ws.user_id)
    except Exception:
        logger.warning("telemetry: plan lookup failed; counted as free", exc_info=True)
        snapshot = None
    return usage_analytics.tier_for(
        is_org=False, allowed=snapshot.allowed if snapshot else frozenset()
    )


@router.post("/telemetry/batch")
async def ingest_batch(
    body: BatchIn,
    ws: MemberWorkspace,
    db: DbSession,
    claims: Annotated[dict, Depends(get_member_claims)],
) -> dict:
    rate_limits.hit(("telemetry", ws.user_id), 60, BATCHES_PER_MINUTE)
    if await _is_operator(db, claims, ws.user_id):
        return {"ok": True, "accepted": 0, "skipped": "operator"}
    rows = [
        row
        for row in (usage_analytics.clean_event(**e.model_dump()) for e in body.events)
        if row is not None
    ]
    accepted = await usage_analytics.record_events(
        db,
        user_hash=usage_analytics.user_hash(ws.user_id),
        org_id=ws.org_id if ws.membership_verified else None,
        tier=await _tier(ws),
        session_id=body.session_id,
        viewport=body.viewport,
        rows=rows,
    )
    await db.commit()
    return {"ok": True, "accepted": accepted}


@admin_router.get("/summary")
async def analytics_summary(
    _: AdminEmail,
    db: DbSession,
    days: Days = 30,
    tier: Tier = "all",
    org_id: OrgId = None,
    viewport: Viewport = "all",
) -> dict:
    return await usage_analytics.summary(
        db, days=days, tier=tier, viewport=viewport, org_id=_normalize_org_id(org_id)
    )


@admin_router.get("/heatmap")
async def analytics_heatmap(
    _: AdminEmail,
    db: DbSession,
    route: Annotated[str, Query(min_length=1, max_length=64)],
    days: Days = 30,
    tier: Tier = "all",
    org_id: OrgId = None,
    viewport: Viewport = "all",
) -> dict:
    if route not in usage_analytics.HEATMAP_ROUTES:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "unknown_route",
                "message": "route must be a tracked route template.",
                "routes": list(usage_analytics.HEATMAP_ROUTES),
            },
        )
    return await usage_analytics.heatmap(
        db, route=route, days=days, tier=tier, viewport=viewport, org_id=_normalize_org_id(org_id)
    )
