"""Legislator social accounts: public read + operator review.

specs/legacy-feature-port.md section 3.

Public (apps read these; The Floor shows them on the paid tier):
  GET  /api/legislators/{id}/social     verified, active accounts only
  GET  /api/social/verified             every verified, active account in a state, with the seat
  GET  /api/social/status               last job run + this week's spend (ops check)

Operator (admin_auth.require_admin; the cluster-review "Social" screen):
  GET  /api/admin/social/whoami
  GET  /api/admin/social/queue          every account with evidence, counts, runs
  POST /api/admin/social/accounts/{id}/verdict   {"action": "verify"|"reject", "note"}
  POST /api/admin/social/accounts       {"legislator_id", "url", "note"}  add a checked handle
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..admin_auth import require_admin
from ..config import get_settings
from ..db import get_session
from ..social import store
from ..social.discovery import recognize

DbSession = Annotated[AsyncSession, Depends(get_session)]
AdminEmail = Annotated[str, Depends(require_admin)]

router = APIRouter(tags=["social"])
admin_router = APIRouter(prefix="/admin/social", tags=["social-admin"])


class SocialAccountOut(BaseModel):
    platform: str
    handle: str
    url: str
    account_type: str
    # "agent" = the AI check verified it with evidence; "human" = an operator did.
    verified_by: str | None
    verified_at: datetime | None


class LegislatorSocialOut(BaseModel):
    legislator_id: UUID
    accounts: list[SocialAccountOut]


@router.get("/legislators/{legislator_id}/social", response_model=LegislatorSocialOut)
async def legislator_social(legislator_id: UUID, db: DbSession) -> LegislatorSocialOut:
    exists = (
        await db.execute(text("SELECT 1 FROM legislators WHERE id = :id"), {"id": legislator_id})
    ).first()
    if exists is None:
        raise HTTPException(status_code=404, detail="Legislator not found")
    rows = await store.verified_for_legislator(db, legislator_id)
    return LegislatorSocialOut(
        legislator_id=legislator_id,
        accounts=[
            SocialAccountOut(
                platform=r["platform"],
                handle=r["handle"],
                url=r["url"],
                account_type=r["account_type"],
                verified_by=r["decided_by"],
                verified_at=r["decided_at"],
            )
            for r in rows
        ],
    )


class SeatAccountOut(SocialAccountOut):
    legislator_id: UUID
    full_name: str
    sponsor_name: str | None
    chamber: str | None
    district: str | None


class VerifiedSocialOut(BaseModel):
    jurisdiction: str
    accounts: list[SeatAccountOut]


@router.get("/social/verified", response_model=VerifiedSocialOut)
async def verified_social(
    db: DbSession,
    jurisdiction: str = "AR",
    platform: Literal["x", "instagram", "facebook", "tiktok"] | None = None,
) -> VerifiedSocialOut:
    """One read for an app that matches accounts to its own roster by seat."""
    jur = jurisdiction.upper()[:8]
    rows = await store.verified_for_jurisdiction(db, jur, platform)
    return VerifiedSocialOut(
        jurisdiction=jur,
        accounts=[
            SeatAccountOut(
                legislator_id=r["legislator_id"],
                full_name=r["full_name"],
                sponsor_name=r["sponsor_name"],
                chamber=r["chamber"],
                district=r["district"],
                platform=r["platform"],
                handle=r["handle"],
                url=r["url"],
                account_type=r["account_type"],
                verified_by=r["decided_by"],
                verified_at=r["decided_at"],
            )
            for r in rows
        ],
    )


@router.get("/social/status")
async def social_status(db: DbSession) -> dict[str, Any]:
    runs = await store.recent_runs(db, 1)
    last = runs[0] if runs else None
    settings = get_settings()
    return {
        "last_run": None
        if last is None
        else {
            "status": last["status"],
            "started_at": last["started_at"],
            "finished_at": last["finished_at"],
        },
        "week_spend_usd": float(await store.week_spend(db, datetime.now(UTC))),
        "weekly_budget_usd": settings.social_weekly_budget_usd,
    }


@admin_router.get("/whoami")
async def whoami(admin_email: AdminEmail) -> dict[str, str]:
    return {"email": admin_email}


@admin_router.get("/queue")
async def queue(db: DbSession, _admin: AdminEmail) -> dict[str, Any]:
    accounts = await store.review_queue(db)
    counts = {k: 0 for k in store.STATUSES}
    for a in accounts:
        counts[a["status"]] += 1
    settings = get_settings()
    return {
        "counts": counts,
        "accounts": accounts,
        "runs": await store.recent_runs(db, 10),
        "week_spend_usd": float(await store.week_spend(db, datetime.now(UTC))),
        "weekly_budget_usd": settings.social_weekly_budget_usd,
    }


class VerdictIn(BaseModel):
    action: Literal["verify", "reject"]
    note: str | None = Field(None, max_length=1000)


@admin_router.post("/accounts/{account_id}/verdict")
async def verdict(
    account_id: UUID, body: VerdictIn, db: DbSession, admin_email: AdminEmail
) -> dict[str, Any]:
    result = await store.record_human_verdict(
        db,
        account_id,
        status="verified" if body.action == "verify" else "rejected",
        reviewer=admin_email,
        note=(body.note or "").strip() or None,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="Account not found")
    await db.commit()
    return result


class ManualAccountIn(BaseModel):
    legislator_id: UUID
    url: str = Field(..., max_length=500)
    note: str | None = Field(None, max_length=1000)


@admin_router.post("/accounts")
async def add_account(body: ManualAccountIn, db: DbSession, admin_email: AdminEmail) -> dict[str, Any]:
    h = recognize(body.url)
    if h is None:
        raise HTTPException(status_code=422, detail="Not a profile URL for X, Instagram, Facebook or TikTok")
    exists = (
        await db.execute(text("SELECT 1 FROM legislators WHERE id = :id"), {"id": body.legislator_id})
    ).first()
    if exists is None:
        raise HTTPException(status_code=404, detail="Legislator not found")
    new_id = await store.add_manual_account(
        db,
        legislator_id=body.legislator_id,
        platform=h.platform,
        handle=h.handle,
        url=h.url,
        reviewer=admin_email,
        note=(body.note or "").strip() or None,
    )
    if new_id is None:
        raise HTTPException(
            status_code=409, detail="That handle is already on file; use verify or reject on it"
        )
    await db.commit()
    return {"id": str(new_id), "platform": h.platform, "handle": h.handle, "status": "verified"}
