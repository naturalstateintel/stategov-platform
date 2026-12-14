"""The StateGov MCP acting for one signed-in person on their own follows and alerts.

A person connects their AI app (Claude, ChatGPT, Grok) to the StateGov MCP by
signing in with Clerk on the MCP's consent page. From then on the MCP holds the
person's Clerk user id on its own server-resolved credential, but it never
holds a Clerk session token for them, so it cannot call `/follows` or
`/me/alert-policy` the way an app does.

This is the second way in, the same one whip-api and clip-api already give the
MCP ("Service actor", the-clip-api DEVIATIONS.md 2026-10-29):

- `x-stategov-service-token`: a shared secret (`FOLLOWS_SERVICE_TOKEN`,
  environment secrets `stateleg-v2`; the MCP holds the same value as
  `STATELEG_FOLLOWS_SERVICE_TOKEN`). Shorter than 32 characters or unset means
  this path is off and every route here answers 401.
- `x-stategov-acting-user`: the Clerk user id the MCP resolved from its own
  credential, never from anything the AI app sent.
- `x-stategov-acting-org`: optional organization whose connector policy (and, for
  `/api/service/alert-policy`, active Clerk membership and org alert locks)
  applies.

What the path reaches is deliberately small, and it is the person's OWN
follows (`user:<id>`, the same rows `/follows?scope=user` serves) and their
OWN alert policy (`/api/service/alert-policy`, the same shape as
`/me/alert-policy`): read/replace/delete a follow group, update one personal
group's alert setting (preserving existing campus filters when omitted), and
read/patch their own unified alert policy. It never reaches a firm's shared
follows (`scope=org`) or org-wide alert defaults/locks.
"""

from __future__ import annotations

import hmac
import re
from typing import Annotated

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Request,
    Response,
    status,
)
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import org_ai_settings, org_roles
from ..auth import active_org_id, recheck_restricted_org, request_user
from ..config import get_settings
from ..models import TenantWatchGroupAlerts
from ..org_roles import Workspace
from .alert_policy import NO_STORE, PolicyPatchIn, read_user_policy, update_user_policy
from .follows import (
    DbSession,
    FollowsOut,
    GroupAlertsIn,
    GroupAlertsOut,
    GroupIn,
    GroupWriteOut,
    _check_group_id,
    delete_group,
    get_follows,
    put_group,
    put_group_alerts,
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


async def _service_workspace(
    request: Request,
    db: AsyncSession,
    claims: dict,
    acting_org: str | None,
) -> Workspace:
    """Resolve and verify the acting workspace for service alert routes.

    Without `x-stategov-acting-org`, returns the personal workspace (`user:<id>`).
    With `x-stategov-acting-org`, fails closed (403) unless the acting user is
    an active, unrestricted member of that Clerk organization.
    """
    user_id = claims["sub"]
    if acting_org is None:
        return Workspace(tenant_key=f"user:{user_id}", user_id=user_id, org_id=None, role="owner")
    org = acting_org.removeprefix("org:")
    user = await request_user(request, db, user_id)
    checked = await recheck_restricted_org(db, {"sub": user_id, "org_id": org}, user)
    if active_org_id(checked) != org:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "org_membership_required",
                "message": "This user cannot access alert settings for that organization.",
            },
            headers=NO_STORE,
        )
    role = await org_roles.clerk_member_role(org, user_id)
    if role is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "org_membership_required",
                "message": "This user is not an active member of that organization.",
            },
            headers=NO_STORE,
        )
    role = await org_roles.lower_to_viewer(org, user_id, role) or "viewer"
    return Workspace(
        tenant_key=f"org:{org}",
        user_id=user_id,
        org_id=org,
        role=role,
        membership_verified=True,
    )


@router.get("/service/follows", response_model=FollowsOut)
async def service_get_follows(
    claims: ActingUser, db: DbSession, denial: OrgDenial
) -> FollowsOut | JSONResponse:
    if denial is not None:
        return denial
    return await get_follows(claims, db, scope="user")


@router.put("/service/follows/groups/{group_id}", response_model=GroupWriteOut)
async def service_put_group(
    group_id: str,
    body: GroupIn,
    claims: ActingUser,
    db: DbSession,
    denial: OrgDenial,
    background_tasks: BackgroundTasks,
) -> GroupWriteOut | JSONResponse:
    if denial is not None:
        return denial
    return await put_group(group_id, body, claims, db, background_tasks, scope="user")


@router.delete("/service/follows/groups/{group_id}", response_model=GroupWriteOut)
async def service_delete_group(
    group_id: str,
    claims: ActingUser,
    db: DbSession,
    denial: OrgDenial,
    background_tasks: BackgroundTasks,
) -> GroupWriteOut | JSONResponse:
    if denial is not None:
        return denial
    return await delete_group(group_id, claims, db, background_tasks, scope="user")


@router.put("/service/follows/groups/{group_id}/alerts", response_model=GroupAlertsOut)
async def service_put_group_alerts(
    group_id: str,
    body: GroupAlertsIn,
    request: Request,
    response: Response,
    claims: ActingUser,
    db: DbSession,
    denial: OrgDenial,
    x_stategov_acting_org: Annotated[str | None, Header()] = None,
) -> GroupAlertsOut | JSONResponse:
    """Update one personal watch list's alert setting (`user:<sub>` only).

    Preserves existing campus filters when `campuses` is omitted and `mode != 'off'`.
    """
    if denial is not None:
        return denial
    response.headers.update(NO_STORE)
    _check_group_id(group_id)
    if x_stategov_acting_org is not None:
        await _service_workspace(request, db, claims, x_stategov_acting_org)
    effective_body = body
    if body.mode != "off" and "campuses" not in body.model_fields_set:
        owner = f"user:{claims['sub']}"
        existing = (
            await db.execute(
                select(TenantWatchGroupAlerts).where(
                    TenantWatchGroupAlerts.tenant_key == owner,
                    TenantWatchGroupAlerts.watchlist_id == group_id,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            effective_body = body.model_copy(
                update={
                    "campuses": list(existing.campuses or []),
                    "excluded": (
                        list(body.excluded)
                        if "excluded" in body.model_fields_set
                        else list(existing.excluded or [])
                    ),
                }
            )
    return await put_group_alerts(group_id, effective_body, claims, db, scope="user")


@router.get("/service/alert-policy", response_model=None)
async def service_get_alert_policy(
    request: Request,
    response: Response,
    claims: ActingUser,
    db: DbSession,
    denial: OrgDenial,
    x_stategov_acting_org: Annotated[str | None, Header()] = None,
) -> dict | JSONResponse:
    if denial is not None:
        return denial
    ws = await _service_workspace(request, db, claims, x_stategov_acting_org)
    return await read_user_policy(request, response, db, ws)


@router.patch("/service/alert-policy", response_model=None)
async def service_patch_alert_policy(
    body: PolicyPatchIn,
    request: Request,
    response: Response,
    claims: ActingUser,
    db: DbSession,
    denial: OrgDenial,
    x_stategov_acting_org: Annotated[str | None, Header()] = None,
) -> dict | JSONResponse:
    if denial is not None:
        return denial
    ws = await _service_workspace(request, db, claims, x_stategov_acting_org)
    return await update_user_policy(body, request, response, db, ws)
