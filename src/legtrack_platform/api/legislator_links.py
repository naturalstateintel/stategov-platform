"""Admin-verified Clerk user -> legislator links (W106J-E).

Service route (for `the-clip-api` W106B):
    GET    /api/service/legislator-link/{clerk_user_id}

Admin routes (`admin_auth.require_admin`):
    GET    /api/admin/legislator-links/{clerk_user_id}
    PUT    /api/admin/legislator-links/{clerk_user_id}
    DELETE /api/admin/legislator-links/{clerk_user_id}

Security invariant: ONLY rows written to `legislator_links` by an operator
admin return a non-null `verified_at`. Self-declared `users.legislator_id`
from `PATCH /api/me/preferences` is never read here and can never produce a
verified timestamp.
"""

from __future__ import annotations

import hmac
import re
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..admin_auth import require_admin
from ..config import get_settings
from ..db import get_session

DbSession = Annotated[AsyncSession, Depends(get_session)]
AdminEmail = Annotated[str, Depends(require_admin)]

router = APIRouter(tags=["legislator-links"])

MIN_SERVICE_TOKEN_CHARS = 32
CLERK_USER_ID_RE = re.compile(r"^user_[A-Za-z0-9_]{1,64}$")
NO_STORE = {"Cache-Control": "private, no-store"}


def _check_clerk_user_id(clerk_user_id: str) -> str:
    uid = clerk_user_id.strip()
    if not CLERK_USER_ID_RE.fullmatch(uid):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="clerk_user_id must be a valid Clerk user id",
            headers=NO_STORE,
        )
    return uid


def require_platform_service_token(
    x_stategov_service_token: Annotated[str | None, Header()] = None,
) -> None:
    """Authenticate server-to-server callers with PLATFORM_SERVICE_TOKEN.

    Fails closed: unset or < 32 char server config answers 503; missing, short,
    or mismatched header answers 401 using constant-time comparison.
    """
    expected = (get_settings().platform_service_token or "").strip()
    if len(expected) < MIN_SERVICE_TOKEN_CHARS:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="legislator-link service is not configured",
            headers=NO_STORE,
        )
    presented = (x_stategov_service_token or "").strip()
    if not hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid service token",
            headers=NO_STORE,
        )


class LegislatorLinkServiceOut(BaseModel):
    legislator_id: str | None
    verified_at: str | None


class LegislatorLinkPutIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    legislator_id: UUID
    note: str | None = Field(default=None, max_length=1000)


class LegislatorLinkAdminOut(BaseModel):
    clerk_user_id: str
    legislator_id: str
    verified_at: str
    verified_by: str
    note: str | None


class LegislatorLinkDeleteOut(BaseModel):
    clerk_user_id: str
    deleted: bool


@router.get(
    "/service/legislator-link/{clerk_user_id}",
    response_model=LegislatorLinkServiceOut,
    dependencies=[Depends(require_platform_service_token)],
)
async def get_service_legislator_link(
    clerk_user_id: str,
    response: Response,
    db: DbSession,
) -> LegislatorLinkServiceOut:
    """Return the admin-verified legislator link for a Clerk user, or nulls."""
    response.headers.update(NO_STORE)
    uid = _check_clerk_user_id(clerk_user_id)
    row = (
        await db.execute(
            text(
                "SELECT legislator_id, verified_at FROM legislator_links "
                "WHERE clerk_user_id = :uid"
            ),
            {"uid": uid},
        )
    ).first()
    if row is None:
        return LegislatorLinkServiceOut(legislator_id=None, verified_at=None)
    return LegislatorLinkServiceOut(
        legislator_id=str(row.legislator_id),
        verified_at=row.verified_at.isoformat(),
    )


@router.get(
    "/admin/legislator-links/{clerk_user_id}",
    response_model=LegislatorLinkAdminOut,
)
async def get_admin_legislator_link(
    clerk_user_id: str,
    response: Response,
    db: DbSession,
    _admin: AdminEmail,
) -> LegislatorLinkAdminOut:
    response.headers.update(NO_STORE)
    uid = _check_clerk_user_id(clerk_user_id)
    row = (
        await db.execute(
            text(
                "SELECT clerk_user_id, legislator_id, verified_at, verified_by, note "
                "FROM legislator_links WHERE clerk_user_id = :uid"
            ),
            {"uid": uid},
        )
    ).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Legislator link not found",
            headers=NO_STORE,
        )
    return LegislatorLinkAdminOut(
        clerk_user_id=row.clerk_user_id,
        legislator_id=str(row.legislator_id),
        verified_at=row.verified_at.isoformat(),
        verified_by=row.verified_by,
        note=row.note,
    )


@router.put(
    "/admin/legislator-links/{clerk_user_id}",
    response_model=LegislatorLinkAdminOut,
)
async def put_admin_legislator_link(
    clerk_user_id: str,
    body: LegislatorLinkPutIn,
    response: Response,
    db: DbSession,
    admin_email: AdminEmail,
) -> LegislatorLinkAdminOut:
    """Create or update an admin-verified Clerk user -> legislator link."""
    response.headers.update(NO_STORE)
    uid = _check_clerk_user_id(clerk_user_id)
    exists = (
        await db.execute(
            text("SELECT 1 FROM legislators WHERE id = :id"),
            {"id": body.legislator_id},
        )
    ).first()
    if exists is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Legislator not found",
            headers=NO_STORE,
        )
    note = (body.note or "").strip() or None
    row = (
        await db.execute(
            text(
                """
                INSERT INTO legislator_links
                    (clerk_user_id, legislator_id, verified_at, verified_by, note)
                VALUES (:uid, :lid, now(), :by, :note)
                ON CONFLICT (clerk_user_id) DO UPDATE SET
                    legislator_id = EXCLUDED.legislator_id,
                    verified_at = now(),
                    verified_by = EXCLUDED.verified_by,
                    note = EXCLUDED.note,
                    updated_at = now()
                RETURNING clerk_user_id, legislator_id, verified_at, verified_by, note
                """
            ),
            {"uid": uid, "lid": body.legislator_id, "by": admin_email, "note": note},
        )
    ).one()
    await db.commit()
    return LegislatorLinkAdminOut(
        clerk_user_id=row.clerk_user_id,
        legislator_id=str(row.legislator_id),
        verified_at=row.verified_at.isoformat(),
        verified_by=row.verified_by,
        note=row.note,
    )


@router.delete(
    "/admin/legislator-links/{clerk_user_id}",
    response_model=LegislatorLinkDeleteOut,
)
async def delete_admin_legislator_link(
    clerk_user_id: str,
    response: Response,
    db: DbSession,
    _admin: AdminEmail,
) -> LegislatorLinkDeleteOut:
    """Revoke an admin-verified legislator link."""
    response.headers.update(NO_STORE)
    uid = _check_clerk_user_id(clerk_user_id)
    result = await db.execute(
        text("DELETE FROM legislator_links WHERE clerk_user_id = :uid"),
        {"uid": uid},
    )
    await db.commit()
    return LegislatorLinkDeleteOut(
        clerk_user_id=uid,
        deleted=bool(result.rowcount),
    )
