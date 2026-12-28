"""Service-token lookup of the AI controls that apply to a connector tenant."""

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from .. import org_ai_settings
from ..auth import active_org_id, recheck_restricted_org
from ..config import get_settings
from ..db import get_session
from .follows_service import CLERK_ORG_ID, MIN_SERVICE_TOKEN_CHARS

router = APIRouter(tags=["org-ai-policy"])


def require_policy_service(
    x_stategov_service_token: Annotated[str | None, Header()] = None,
) -> None:
    settings = get_settings()
    presented = (x_stategov_service_token or "").encode()
    for token in (
        settings.org_ai_policy_service_token,
        settings.follows_service_token,
        settings.entitlements_service_token,
    ):
        expected = token.strip()
        if len(expected) >= MIN_SERVICE_TOKEN_CHARS and hmac.compare_digest(
            presented, expected.encode()
        ):
            return
    raise HTTPException(status_code=401, detail="invalid service token")


class OrgAIPolicy(BaseModel):
    tenant_key: str
    ai_connectors_enabled: bool
    ai_summaries_enabled: bool


@router.get("/service/org-ai-policy/{tenant_key:path}", dependencies=[Depends(require_policy_service)])
async def get_org_ai_policy(
    tenant_key: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9:_-]+$")],
    db: Annotated[AsyncSession, Depends(get_session)],
    x_stategov_acting_user: Annotated[
        str | None, Header(pattern=r"^user_[A-Za-z0-9]{10,60}$")
    ] = None,
) -> OrgAIPolicy:
    """The tenant's AI controls, for one member when x-stategov-acting-user is sent.

    A member restricted from the organization (auth.recheck_restricted_org) gets
    ai_connectors_enabled false, so no AI app can reach the organization as them.
    """
    if tenant_key.startswith("org:") and not CLERK_ORG_ID.fullmatch(tenant_key.removeprefix("org:")):
        raise HTTPException(status_code=422, detail="invalid org tenant key")
    try:
        policy = await org_ai_settings.read_effective_settings(db, tenant_key)
        if x_stategov_acting_user and tenant_key.startswith("org:"):
            org = tenant_key.removeprefix("org:")
            claims = await recheck_restricted_org(db, {"sub": x_stategov_acting_user, "org_id": org})
            if active_org_id(claims) != org:
                policy = {**policy, "ai_connectors_enabled": False}
    except org_ai_settings.DB_UNAVAILABLE_ERRORS as exc:
        raise HTTPException(
            status_code=503,
            detail="Organization AI policy unavailable",
            headers={"Cache-Control": "private, no-store"},
        ) from exc
    return OrgAIPolicy(tenant_key=tenant_key, **policy)


class OrgRestriction(BaseModel):
    restricted: bool


@router.get(
    "/service/orgs/{org_id}/members/{user_id}/restriction",
    dependencies=[Depends(require_policy_service)],
)
async def get_org_restriction(
    org_id: Annotated[str, Path(pattern=r"^org_[A-Za-z0-9]{1,100}$")],
    user_id: Annotated[str, Path(pattern=r"^user_[A-Za-z0-9]{10,60}$")],
    db: Annotated[AsyncSession, Depends(get_session)],
    response: Response,
) -> OrgRestriction:
    """Whether org_restricted_users keeps this person out of the organization.

    For services with their own session check (the-clip-api). It does not say
    whether the person is a member: the caller has already checked that.
    """
    response.headers["Cache-Control"] = "private, no-store"
    try:
        claims = await recheck_restricted_org(db, {"sub": user_id, "org_id": org_id})
    except org_ai_settings.DB_UNAVAILABLE_ERRORS as exc:
        raise HTTPException(
            status_code=503,
            detail="Organization restriction unavailable",
            headers={"Cache-Control": "private, no-store"},
        ) from exc
    return OrgRestriction(restricted=active_org_id(claims) != org_id)
