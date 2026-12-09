"""One-tap mute of one bill's alerts, for the signed-in person.

    GET    /api/org/alert-mutes                 the bills I muted in this workspace
    PUT    /api/org/alert-mutes/{bill_ref}      mute one bill (idempotent)
    DELETE /api/org/alert-mutes/{bill_ref}      unmute it (idempotent)

The workspace is the session's: the active organization, else the personal
one. Anyone signed in may mute for themselves, any role. A mute is the
person's own and never changes what anyone else hears. Organization mail
honors it (org_mail/sources.alert_mutes): no amendment or agenda alert, no
evening digest line and no watch-list "new bill" email for that bill. Reports
still list the bill, and amendments stay on every list.

`bill_ref` is the app's key, `<session>:<bill>` ("2027R:HB1001"), with or
without a leading "bill:".
"""

from __future__ import annotations

import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import org_audit
from ..auth import get_clerk_claims
from ..db import get_session
from ..org_roles import Workspace, workspace_for

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]

router = APIRouter(tags=["alert-mutes"])

NO_STORE = {"Cache-Control": "private, no-store"}
_KEY = re.compile(r"^(\d{4}[A-Z][A-Z0-9]{0,3}):([A-Z]{1,4}\d{1,6})$")
MAX_MUTES = 500


def bill_key(ref: str) -> str:
    raw = (ref or "").strip()
    if raw.lower().startswith("bill:"):
        raw = raw[5:]
    key = raw.upper()
    if not _KEY.match(key):
        raise HTTPException(
            status_code=422,
            detail={"code": "bad_ref", "message": "That is not a bill reference."},
            headers=NO_STORE,
        )
    return key


async def _list(db: AsyncSession, tenant_key: str, user_id: str) -> list[str]:
    rows = await db.execute(
        text(
            "SELECT bill_key FROM org_bill_alert_mutes WHERE tenant_key = :tk AND user_id = :u "
            "ORDER BY created_at, bill_key"
        ),
        {"tk": tenant_key, "u": user_id},
    )
    return [r[0] for r in rows]


async def _workspace(claims: dict) -> Workspace:
    ws = await workspace_for(claims)
    if ws.is_org and not ws.membership_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "org_membership_required",
                "message": "Your membership in this organization could not be confirmed.",
            },
            headers=NO_STORE,
        )
    return ws


@router.get("/org/alert-mutes")
async def list_mutes(claims: Claims, db: DbSession, response: Response) -> dict:
    response.headers.update(NO_STORE)
    ws = await _workspace(claims)
    return {"workspace": ws.tenant_key, "muted": await _list(db, ws.tenant_key, ws.user_id)}


@router.put("/org/alert-mutes/{bill_ref}")
async def mute(bill_ref: str, claims: Claims, db: DbSession, response: Response) -> dict:
    response.headers.update(NO_STORE)
    key = bill_key(bill_ref)
    ws = await _workspace(claims)
    have = await _list(db, ws.tenant_key, ws.user_id)
    if key not in have and len(have) >= MAX_MUTES:
        raise HTTPException(
            status_code=409,
            detail={"code": "mute_cap", "message": f"You can mute up to {MAX_MUTES} bills."},
            headers=NO_STORE,
        )
    await db.execute(
        text(
            "INSERT INTO org_bill_alert_mutes (tenant_key, user_id, bill_key) VALUES (:tk, :u, :k) "
            "ON CONFLICT DO NOTHING"
        ),
        {"tk": ws.tenant_key, "u": ws.user_id, "k": key},
    )
    await org_audit.record(
        db, ws.tenant_key, ws.user_id, "alert.mute", role=ws.role, object_type="bill", object_id=key
    )
    await db.commit()
    return {"bill_ref": key, "muted": True}


@router.delete("/org/alert-mutes/{bill_ref}", status_code=status.HTTP_200_OK)
async def unmute(bill_ref: str, claims: Claims, db: DbSession, response: Response) -> dict:
    response.headers.update(NO_STORE)
    key = bill_key(bill_ref)
    ws = await _workspace(claims)
    await db.execute(
        text(
            "DELETE FROM org_bill_alert_mutes WHERE tenant_key = :tk AND user_id = :u AND bill_key = :k"
        ),
        {"tk": ws.tenant_key, "u": ws.user_id, "k": key},
    )
    await org_audit.record(
        db, ws.tenant_key, ws.user_id, "alert.unmute", role=ws.role, object_type="bill", object_id=key
    )
    await db.commit()
    return {"bill_ref": key, "muted": False}
