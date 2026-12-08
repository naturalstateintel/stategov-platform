"""Whether a workspace sends reviewer reminders (workers/review_reminders.py).

    GET /api/org/review-reminders   any member: {"enabled": bool}
    PUT /api/org/review-reminders   admin (or a personal workspace's owner): {"enabled": bool}

On by default: a workspace with no row in org_review_reminder_prefs gets the
reminders once REVIEW_REMINDERS_ENABLED is on.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import org_audit
from ..auth import get_clerk_claims
from ..db import get_session
from ..org_roles import Workspace, workspace_for

router = APIRouter(tags=["review-reminders"])
DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]


async def _ws(claims: Claims) -> Workspace:
    return await workspace_for(claims)


WS = Annotated[Workspace, Depends(_ws)]


class PrefIn(BaseModel):
    enabled: bool


async def enabled_for(db: AsyncSession, tenant_key: str) -> bool:
    value = (
        await db.execute(
            text(
                "SELECT review_reminders_enabled FROM org_review_reminder_prefs "
                "WHERE tenant_key = :tk"
            ),
            {"tk": tenant_key},
        )
    ).scalar()
    return True if value is None else bool(value)


@router.get("/org/review-reminders")
async def get_pref(ws: WS, db: DbSession) -> dict:
    return {"enabled": await enabled_for(db, ws.tenant_key)}


@router.put("/org/review-reminders")
async def put_pref(body: PrefIn, ws: WS, db: DbSession) -> dict:
    ws.require("admin")
    await db.execute(
        text(
            """
            INSERT INTO org_review_reminder_prefs (tenant_key, review_reminders_enabled, updated_by)
            VALUES (:tk, :on, :by)
            ON CONFLICT (tenant_key) DO UPDATE
               SET review_reminders_enabled = EXCLUDED.review_reminders_enabled,
                   updated_by = EXCLUDED.updated_by, updated_at = now()
            """
        ),
        {"tk": ws.tenant_key, "on": body.enabled, "by": ws.user_id},
    )
    await org_audit.record(
        db,
        ws.tenant_key,
        ws.user_id,
        "review_reminders.set",
        role=ws.role,
        object_type="review_reminders",
        detail={"enabled": body.enabled},
    )
    await db.commit()
    return {"enabled": body.enabled}
