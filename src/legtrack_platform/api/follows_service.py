"""The StateGov MCP acting for one signed-in person on their own follows.

A person connects their AI app (Claude, ChatGPT, Grok) to the StateGov MCP by
signing in with Clerk on the MCP's consent page. From then on the MCP holds the
person's Clerk user id on its own server-resolved credential, but it never
holds a Clerk session token for them, so it cannot call `/follows` the way an
app does.

This is the second way in, the same one whip-api and clip-api already give the
MCP ("Service actor", the-clip-api DEVIATIONS.md 2026-10-29):

- `x-stategov-service-token`: a shared secret (`FOLLOWS_SERVICE_TOKEN`,
  environment secrets `stateleg-v2`; the MCP holds the same value as
  `STATELEG_FOLLOWS_SERVICE_TOKEN`). Shorter than 32 characters or unset means
  this path is off and every route here answers 401.
- `x-stategov-acting-user`: the Clerk user id the MCP resolved from its own
  credential, never from anything the AI app sent.
- `x-stategov-acting-org`: optional organization whose connector policy applies.

What the path reaches is deliberately small, and it is the person's OWN
follows only (owner `user:<id>`, the same rows `/follows?scope=user` serves):
read them all, replace one group, delete one group. It never reaches a firm's
shared follows (`scope=org`), alert settings or delivery settings. Each route
calls the matching `/follows` route function, so a group written here is
exactly a group written by StateGov One or The Floor, field for field.
"""

from __future__ import annotations

import hmac
import re
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.responses import JSONResponse

from .. import org_ai_settings
from ..config import get_settings
from .follows import (
    DbSession,
    FollowsOut,
    GroupIn,
    GroupWriteOut,
    delete_group,
    get_follows,
    put_group,
)

router = APIRouter(tags=["follows-service"])

MIN_SERVICE_TOKEN_CHARS = 32
CLERK_ORG_ID = re.compile(r"org_[A-Za-z0-9]{1,100}")
CLERK_USER_ID = re.compile(r"^user_[A-Za-z0-9]{10,60}$")


def _expected_token() -> str:
    token = (get_settings().follows_service_token or "").strip()
    return token if len(token) >= MIN_SERVICE_TOKEN_CHARS else ""


def require_acting_user(
    x_stategov_service_token: Annotated[str | None, Header()] = None,
    x_stategov_acting_user: Annotated[str | None, Header()] = None,
) -> dict:
    """Claims for the person the MCP acts for. Fails closed, names nothing secret."""
    expected = _expected_token()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="service actor path is not configured",
        )
    presented = x_stategov_service_token or ""
    if not presented or not hmac.compare_digest(presented.encode(), expected.encode()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid service token"
        )
    user = (x_stategov_acting_user or "").strip()
    if not CLERK_USER_ID.match(user):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="x-stategov-acting-user must be a Clerk user id",
        )
    # No org claim on purpose: only the person's own follows.
    return {"sub": user}


ActingUser = Annotated[dict, Depends(require_acting_user)]


async def acting_org_denial(
    _claims: ActingUser,
    db: DbSession,
    x_stategov_acting_org: Annotated[str | None, Header()] = None,
) -> JSONResponse | None:
    if x_stategov_acting_org is None:
        return None
    org = x_stategov_acting_org.removeprefix("org:")
    if not CLERK_ORG_ID.fullmatch(org):
        raise HTTPException(status_code=422, detail="x-stategov-acting-org must be a Clerk org id")
    return await org_ai_settings.connector_denial(db, f"org:{org}")


OrgDenial = Annotated[JSONResponse | None, Depends(acting_org_denial)]


@router.get("/service/follows", response_model=FollowsOut)
async def service_get_follows(
    claims: ActingUser, db: DbSession, denial: OrgDenial
) -> FollowsOut | JSONResponse:
    if denial is not None:
        return denial
    return await get_follows(claims, db, scope="user")


@router.put("/service/follows/groups/{group_id}", response_model=GroupWriteOut)
async def service_put_group(
    group_id: str, body: GroupIn, claims: ActingUser, db: DbSession, denial: OrgDenial
) -> GroupWriteOut | JSONResponse:
    if denial is not None:
        return denial
    return await put_group(group_id, body, claims, db, scope="user")


@router.delete("/service/follows/groups/{group_id}", response_model=GroupWriteOut)
async def service_delete_group(
    group_id: str, claims: ActingUser, db: DbSession, denial: OrgDenial
) -> GroupWriteOut | JSONResponse:
    if denial is not None:
        return denial
    return await delete_group(group_id, claims, db, scope="user")
