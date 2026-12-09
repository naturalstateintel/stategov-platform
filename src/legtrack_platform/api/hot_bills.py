"""Hot Bills: the bills a person pins for text alerts (stategov-one `SG.store.hotBills`).

Routes (signed in; responses carry `Cache-Control: private, no-store`):

    GET    /me/hot-bills              my pins in the active workspace, and the SMS gate
    PUT    /me/hot-bills/{bill_ref}   pin a bill (idempotent)
    DELETE /me/hot-bills/{bill_ref}   unpin a bill

Pins are scoped like alert policies: the active organization's workspace
(`org:<id>`) when the token names one, else the person's own (tenant_key NULL).
A pin in one organization is not a pin in another, or in the personal
workspace.

`bill_ref` is the app's bill key, `<session>:<bill>` (for example
`2027R:HB1001`), optionally prefixed `bill:`. The notification router matches
it against each alert's bill to decide whether a bill alert may be texted
(user_sms_channels.hot_bills_only, toggled by PATCH /me/sms/preferences).

A workspace holds at most MAX_HOT_BILLS pins; one more is 422 `hot_bills_cap`.
"""

from __future__ import annotations

import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import get_member_claims, request_user
from ..db import get_session
from ..org_roles import workspace_for
from ..visibility import hidden_refs

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_member_claims)]

router = APIRouter(tags=["hot-bills"])

NO_STORE = {"Cache-Control": "private, no-store"}
MAX_HOT_BILLS = 50
_REF = re.compile(r"^[A-Za-z0-9_.:|-]{1,120}$")


def _err(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(
        status_code=status, detail={"code": code, "message": message, **extra}, headers=NO_STORE
    )


def _check_ref(value: str) -> str:
    ref = (value or "").strip()
    if not _REF.match(ref):
        raise _err(422, "invalid_bill_ref", "That is not a bill reference.")
    return ref


def _out(row: Any) -> dict:
    return {"bill_ref": row["bill_ref"], "created_at": row["created_at"].isoformat()}


async def _scope(request: Request, db: AsyncSession, claims: dict) -> tuple[Any, str | None]:
    ws = await workspace_for(claims)
    user = await request_user(request, db, claims["sub"])
    return user.id, (ws.tenant_key if ws.is_org else None)


_SCOPED = "user_id = :uid AND COALESCE(tenant_key, '') = COALESCE(CAST(:tk AS text), '')"


@router.get("/me/hot-bills")
async def list_hot_bills(
    request: Request, response: Response, db: DbSession, claims: Claims
) -> dict:
    response.headers.update(NO_STORE)
    uid, tk = await _scope(request, db, claims)
    rows = (
        (
            await db.execute(
                text(
                    f"SELECT bill_ref, created_at FROM user_hot_bills WHERE {_SCOPED} "
                    "ORDER BY created_at, bill_ref"
                ),
                {"uid": uid, "tk": tk},
            )
        )
        .mappings()
        .all()
    )
    hot_only = await db.scalar(
        text("SELECT hot_bills_only FROM user_sms_channels WHERE user_id = :uid"), {"uid": uid}
    )
    hidden = await hidden_refs(db, [r["bill_ref"] for r in rows])
    return {
        "hot_bills": [_out(r) for r in rows if r["bill_ref"] not in hidden],
        "hot_bills_only": True if hot_only is None else bool(hot_only),
        "max": MAX_HOT_BILLS,
    }


@router.put("/me/hot-bills/{bill_ref}")
async def pin_hot_bill(
    bill_ref: str, request: Request, response: Response, db: DbSession, claims: Claims
) -> dict:
    response.headers.update(NO_STORE)
    ref = _check_ref(bill_ref)
    uid, tk = await _scope(request, db, claims)
    # One writer per workspace at a time, so two pins cannot both take the last slot.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"user_hot_bills:{uid}:{tk or ''}"},
    )
    existing = (
        (
            await db.execute(
                text(
                    f"SELECT bill_ref, created_at FROM user_hot_bills WHERE {_SCOPED} "
                    "AND bill_ref = :ref"
                ),
                {"uid": uid, "tk": tk, "ref": ref},
            )
        )
        .mappings()
        .first()
    )
    if existing is not None:
        await db.rollback()
        response.status_code = 200
        return _out(existing)
    count = await db.scalar(
        text(f"SELECT count(*) FROM user_hot_bills WHERE {_SCOPED}"), {"uid": uid, "tk": tk}
    )
    if count >= MAX_HOT_BILLS:
        await db.rollback()
        raise _err(
            422,
            "hot_bills_cap",
            f"Unpin a bill first (limit {MAX_HOT_BILLS}).",
            max=MAX_HOT_BILLS,
        )
    row = (
        (
            await db.execute(
                text(
                    "INSERT INTO user_hot_bills (user_id, tenant_key, bill_ref) "
                    "VALUES (:uid, :tk, :ref) RETURNING bill_ref, created_at"
                ),
                {"uid": uid, "tk": tk, "ref": ref},
            )
        )
        .mappings()
        .one()
    )
    await db.commit()
    response.status_code = 201
    return _out(row)


@router.delete("/me/hot-bills/{bill_ref}", status_code=204)
async def unpin_hot_bill(
    bill_ref: str, request: Request, db: DbSession, claims: Claims
) -> Response:
    """Idempotent: unpinning a bill that is not pinned is still 204."""
    ref = _check_ref(bill_ref)
    uid, tk = await _scope(request, db, claims)
    await db.execute(
        text(f"DELETE FROM user_hot_bills WHERE {_SCOPED} AND bill_ref = :ref"),
        {"uid": uid, "tk": tk, "ref": ref},
    )
    await db.commit()
    return Response(status_code=204, headers=NO_STORE)
