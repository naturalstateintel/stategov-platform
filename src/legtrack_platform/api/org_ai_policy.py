"""Service-token lookup of the AI controls that apply to a connector tenant."""

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from .. import org_ai_settings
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
) -> OrgAIPolicy:
    if tenant_key.startswith("org:") and not CLERK_ORG_ID.fullmatch(tenant_key.removeprefix("org:")):
        raise HTTPException(status_code=422, detail="invalid org tenant key")
    try:
        policy = await org_ai_settings.read_effective_settings(db, tenant_key)
    except org_ai_settings.DB_UNAVAILABLE_ERRORS as exc:
        raise HTTPException(
            status_code=503,
            detail="Organization AI policy unavailable",
            headers={"Cache-Control": "private, no-store"},
        ) from exc
    return OrgAIPolicy(tenant_key=tenant_key, **policy)
