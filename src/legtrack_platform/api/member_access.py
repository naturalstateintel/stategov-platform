"""What one member may read of an organization's records, for sibling services.

whip-api keeps an organization's notes, client stances and trackers in its own
database, but who is a viewer and which watch lists an admin gave them live
here (org_member_roles, org_member_list_scope, watch_list_viewer_grants). It
asks this route instead of copying the rules, so the policy in
watch_list_scope.py is the only one.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from .. import org_ai_settings, org_roles, watch_list_scope
from ..auth import active_org_id, recheck_restricted_org
from ..db import get_session
from ..team_roles import caller_bills
from .org_ai_policy import require_policy_service

router = APIRouter(tags=["member-access"])

NO_STORE = {"Cache-Control": "private, no-store"}


class MemberAccess(BaseModel):
    # org_restricted_users keeps this person out of the organization.
    restricted: bool
    # admin, editor or viewer. None: the membership could not be confirmed.
    role: str | None
    # An admin limited this viewer to `list_ids`; otherwise both lists are
    # empty and every record is readable.
    scoped: bool
    list_ids: list[str]
    # "2027R:HB1001" keys on those lists.
    bills: list[str]
    # Whether records that belong to a client and no list are readable.
    all_clients: bool


@router.get(
    "/service/orgs/{org_id}/members/{user_id}/access",
    dependencies=[Depends(require_policy_service)],
)
async def get_member_access(
    org_id: Annotated[str, Path(pattern=r"^org_[A-Za-z0-9]{1,100}$")],
    user_id: Annotated[str, Path(pattern=r"^user_[A-Za-z0-9]{10,60}$")],
    db: Annotated[AsyncSession, Depends(get_session)],
    response: Response,
) -> MemberAccess:
    response.headers.update(NO_STORE)

    def nothing(*, restricted: bool) -> MemberAccess:
        return MemberAccess(
            restricted=restricted, role=None, scoped=True, list_ids=[], bills=[], all_clients=False
        )

    try:
        claims = await recheck_restricted_org(db, {"sub": user_id, "org_id": org_id})
        if active_org_id(claims) != org_id:
            return nothing(restricted=True)
        role = await org_roles.fresh_member_role(db, org_id, user_id)
        if role is None:
            return nothing(restricted=False)
        ws = org_roles.Workspace(f"org:{org_id}", user_id, org_id, role, membership_verified=True)
        visible = await watch_list_scope.visible_lists(db, ws)
        bills = await caller_bills(db, ws)
    except org_ai_settings.DB_UNAVAILABLE_ERRORS as exc:
        raise HTTPException(503, "Member access unavailable", headers=NO_STORE) from exc
    return MemberAccess(
        restricted=False,
        role=role,
        scoped=visible is not None,
        list_ids=sorted(visible or ()),
        bills=sorted(bills or ()),
        all_clients=visible is None or watch_list_scope.SCOPED_READS_CLIENTS,
    )
