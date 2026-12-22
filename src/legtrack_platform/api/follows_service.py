"""The StateGov MCP acting for one signed-in person on follows, watch lists and alerts.

A person connects their AI app (Claude, ChatGPT, Grok) to the StateGov MCP by
signing in with Clerk on the MCP's consent page. From then on the MCP holds the
person's Clerk user id (and active Clerk org id, when connected to an org) on
its own server-resolved credential, but it never holds a Clerk session token
for them, so it cannot call `/follows` or `/me/alert-policy` the way an app
does.

This is the second way in, the same one whip-api and clip-api already give the
MCP ("Service actor", the-clip-api DEVIATIONS.md 2026-10-29):

- `x-stategov-service-token`: a shared secret (`FOLLOWS_SERVICE_TOKEN`,
  environment secrets `stateleg-v2`; the MCP holds the same value as
  `STATELEG_FOLLOWS_SERVICE_TOKEN`). Shorter than 32 characters or unset means
  this path is off and every route here answers 401.
- `x-stategov-acting-user`: the Clerk user id the MCP resolved from its own
  credential, never from anything the AI app sent.
- `x-stategov-acting-org`: optional organization whose connector policy (SG-59),
  active Clerk membership, role, viewer list-scoping, and org alert locks apply.

`scope="user"` (the default) reaches the person's OWN follows and private watch
lists (`user:<id>`). `scope="org"` reaches the active organization's shared Team
watch lists (`org:<id>`), failing closed (403) unless `x-stategov-acting-org`
names a Clerk organization the acting user actively belongs to:
- Reads filter through `visible_lists()` so scoped viewers see only granted lists.
- Writes (`PUT`/`DELETE` groups and group alerts) require `editor` or higher
  (`org_roles`), plus maker/delete-guard checks on deletes.
- Org AI connector blocks (`org_ai_settings`) refuse both scopes with 403.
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
    AlertUpdateIn,
    DbSession,
    FollowsOut,
    GroupAlertsOut,
    GroupIn,
    GroupWriteOut,
    Scope,
    _check_group_id,
    delete_group,
    get_follows,
    put_group,
    put_group_alerts,
    read_org_follows,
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
    # Personal claims only; org claims are constructed only after _service_workspace verifies membership.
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
    """Resolve and verify the acting workspace for service routes.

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
                "message": "This user cannot access that organization.",
            },
            headers=NO_STORE,
        )
    role = await org_roles.fresh_member_role(db, org, user_id)
    if role is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "org_membership_required",
                "message": "This user is not an active member of that organization.",
            },
            headers=NO_STORE,
        )
    return Workspace(
        tenant_key=f"org:{org}",
        user_id=user_id,
        org_id=org,
        role=role,
        membership_verified=True,
    )


def _org_claims(ws: Workspace) -> dict:
    """Claims for an already-verified organization workspace, for `follows.py` handlers."""
    return {
        "sub": ws.user_id,
        "org_id": ws.org_id,
        "org_role": f"org:{ws.role}",
    }


async def _resolve_follows_scope(
    request: Request,
    db: AsyncSession,
    claims: dict,
    acting_org: str | None,
    scope: Scope,
    *,
    require_editor: bool = False,
) -> tuple[dict, Workspace | None]:
    """Verify the target scope for `/api/service/follows*` routes.

    `scope="user"` stays on the acting user's personal `user:<sub>` rows.
    `scope="org"` requires `x-stategov-acting-org` and fails closed (403)
    unless the acting user is an active, unrestricted member of that Clerk
    organization. When `require_editor=True`, viewers are refused (403 `role`).
    """
    if scope == "user":
        return claims, None
    if acting_org is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "org_membership_required",
                "message": "Organization watch lists require an active organization.",
            },
            headers=NO_STORE,
        )
    ws = await _service_workspace(request, db, claims, acting_org)
    if require_editor:
        ws.require("editor")
    return _org_claims(ws), ws


@router.get("/service/follows", response_model=FollowsOut)
async def service_get_follows(
    request: Request,
    response: Response,
    claims: ActingUser,
    db: DbSession,
    denial: OrgDenial,
    scope: Scope = "user",
    x_stategov_acting_org: Annotated[str | None, Header()] = None,
) -> FollowsOut | JSONResponse:
    if denial is not None:
        return denial
    effective_claims, ws = await _resolve_follows_scope(
        request, db, claims, x_stategov_acting_org, scope
    )
    if ws is not None:
        response.headers.update(NO_STORE)
        # Keep the verified role for this read instead of resolving it again.
        return await read_org_follows(db, ws)
    return await get_follows(effective_claims, db, scope="user")


@router.put("/service/follows/groups/{group_id}", response_model=GroupWriteOut)
async def service_put_group(
    group_id: str,
    body: GroupIn,
    request: Request,
    response: Response,
    claims: ActingUser,
    db: DbSession,
    denial: OrgDenial,
    background_tasks: BackgroundTasks,
    scope: Scope = "user",
    x_stategov_acting_org: Annotated[str | None, Header()] = None,
) -> GroupWriteOut | JSONResponse:
    if denial is not None:
        return denial
    effective_claims, _ws = await _resolve_follows_scope(
        request, db, claims, x_stategov_acting_org, scope, require_editor=True
    )
    if scope == "org":
        response.headers.update(NO_STORE)
    return await put_group(group_id, body, effective_claims, db, background_tasks, scope=scope)


@router.delete("/service/follows/groups/{group_id}", response_model=GroupWriteOut)
async def service_delete_group(
    group_id: str,
    request: Request,
    response: Response,
    claims: ActingUser,
    db: DbSession,
    denial: OrgDenial,
    background_tasks: BackgroundTasks,
    scope: Scope = "user",
    x_stategov_acting_org: Annotated[str | None, Header()] = None,
) -> GroupWriteOut | JSONResponse:
    if denial is not None:
        return denial
    effective_claims, _ws = await _resolve_follows_scope(
        request, db, claims, x_stategov_acting_org, scope, require_editor=True
    )
    if scope == "org":
        response.headers.update(NO_STORE)
    return await delete_group(group_id, effective_claims, db, background_tasks, scope=scope)


@router.put("/service/follows/groups/{group_id}/alerts", response_model=GroupAlertsOut)
async def service_put_group_alerts(
    group_id: str,
    body: AlertUpdateIn,
    request: Request,
    response: Response,
    claims: ActingUser,
    db: DbSession,
    denial: OrgDenial,
    scope: Scope = "user",
    x_stategov_acting_org: Annotated[str | None, Header()] = None,
) -> GroupAlertsOut | JSONResponse:
    """Update one watch list's alert setting (`user:<sub>` or verified `org:<id>`).

    Preserves existing campus filters when `campuses` is omitted and `mode != 'off'`.
    """
    if denial is not None:
        return denial
    response.headers.update(NO_STORE)
    _check_group_id(group_id)
    if scope == "org":
        effective_claims, ws = await _resolve_follows_scope(
            request, db, claims, x_stategov_acting_org, scope, require_editor=True
        )
        assert ws is not None and ws.org_id is not None
        owner = f"org:{ws.org_id}"
    else:
        if x_stategov_acting_org is not None:
            await _service_workspace(request, db, claims, x_stategov_acting_org)
        effective_claims = claims
        owner = f"user:{claims['sub']}"
    effective_body = body
    if body.mode != "off" and "campuses" not in body.model_fields_set:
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
    return await put_group_alerts(group_id, effective_body, effective_claims, db, scope=scope)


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
