"""Scoped watch-list viewers: which of the organization's lists a viewer reads.

    GET /api/org/members/{user_id}/watch-lists   an admin, or the member themselves
    PUT /api/org/members/{user_id}/watch-lists   admin: {scoped, list_ids}

Always the session's active organization; a personal workspace gets 403
org_required. `scoped` false (the default, and what a member with no row
reads as) means every list. Scoping only narrows what a viewer reads; editors
and admins always read every list. See watch_list_scope.py for where it is
enforced.

A PUT replaces the member's granted lists with `list_ids` and sets `scoped`.
Every id must be one of the organization's watch lists (422 unknown_lists
otherwise). The grants are kept when scoped is false, so an admin can prepare
a scope before turning it on. Each change writes one audit event.
"""

from __future__ import annotations

import re
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import calendar_push as cal_push
from .. import org_audit
from ..auth import get_clerk_claims
from ..db import get_session
from ..org_roles import Workspace, clerk_org_members, overlay_app_roles, workspace_for
from ..watch_list_scope import NO_STORE, read_scope

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]

CLERK_ID = r"^[A-Za-z0-9_]{1,80}$"
LIST_ID = r"^[A-Za-z0-9_.:-]{1,160}$"
MAX_LISTS = 200


def _no_store(response: Response) -> None:
    response.headers.update(NO_STORE)


router = APIRouter(tags=["watch-list-scope"], dependencies=[Depends(_no_store)])

UserId = Annotated[str, Path(pattern=CLERK_ID)]


def _err(code: int, key: str, message: str, **extra: object) -> HTTPException:
    return HTTPException(
        status_code=code, detail={"code": key, "message": message, **extra}, headers=NO_STORE
    )


async def _org(claims: Claims) -> Workspace:
    ws = await workspace_for(claims)
    if not ws.is_org:
        raise _err(403, "org_required", "Watch-list access belongs to an organization.")
    return ws


Member = Annotated[Workspace, Depends(_org)]


class ScopeIn(BaseModel):
    scoped: bool
    list_ids: list[str] = Field(default_factory=list, max_length=MAX_LISTS)

    @field_validator("list_ids")
    @classmethod
    def _ids(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for raw in v:
            s = (raw or "").strip()
            if not re.match(LIST_ID, s):
                raise ValueError("not a watch list id")
            if s not in out:
                out.append(s)
        return out


async def org_list_ids(db: AsyncSession, tenant_key: str) -> set[str]:
    """Every watch list id the organization has: groups with their own fields,
    groups with follows (no group reads as "default") and routed lists."""
    rows = (
        await db.execute(
            text(
                """
                SELECT watchlist_id FROM tenant_watch_groups WHERE tenant_key = :tk
                UNION
                SELECT coalesce(watchlist_id, 'default') FROM tenant_watch_subscriptions
                 WHERE tenant_key = :tk
                UNION
                SELECT list_id FROM org_alert_routing WHERE tenant_key = :tk
                """
            ),
            {"tk": tenant_key},
        )
    ).scalars().all()
    return set(rows)


async def _target_role(db: AsyncSession, ws: Workspace, user_id: str) -> str | None:
    """The member's role as the roster reads it. None when Clerk cannot list
    the members (the scope is still saved: rows for a non-member grant nothing).
    404 when Clerk lists them all and the person is not among them."""
    members, known = await clerk_org_members(ws.org_id or "")
    if not known:
        return None
    members = await overlay_app_roles(db, ws.org_id or "", members)
    for m in members:
        if m["user_id"] == user_id:
            return m["role"]
    raise _err(404, "not_member", "That person is not a member of this organization.")


def _out(user_id: str, scoped: bool, list_ids: list[str], role: str | None) -> dict:
    return {
        "user_id": user_id,
        "scoped": scoped,
        "list_ids": list_ids,
        "role": role,
        # Scoping narrows only what a viewer reads.
        "applies": role == "viewer" if role else None,
    }


@router.get("/org/members/{user_id}/watch-lists")
async def get_member_lists(user_id: UserId, ws: Member, db: DbSession) -> dict:
    if user_id != ws.user_id:
        ws.require("admin")
    scoped, grants = await read_scope(db, ws.org_id or "", user_id)
    role = ws.role if user_id == ws.user_id else await _target_role(db, ws, user_id)
    return _out(user_id, scoped, grants, role)


@router.put("/org/members/{user_id}/watch-lists")
async def put_member_lists(
    user_id: UserId,
    body: ScopeIn,
    ws: Member,
    db: DbSession,
    background_tasks: BackgroundTasks,
) -> dict:
    ws.require("admin")
    org = ws.org_id or ""
    role = await _target_role(db, ws, user_id)
    known = await org_list_ids(db, ws.tenant_key)
    unknown = [i for i in body.list_ids if i not in known]
    if unknown:
        raise _err(422, "unknown_lists", "Some of those watch lists do not exist.",
                   list_ids=unknown)
    before_scoped, before = await read_scope(db, org, user_id)
    await db.execute(
        text(
            """
            INSERT INTO org_member_list_scope (org_id, user_id, scoped, updated_by, updated_at)
            VALUES (:o, :u, :s, :by, now())
            ON CONFLICT (org_id, user_id) DO UPDATE
               SET scoped = EXCLUDED.scoped, updated_by = EXCLUDED.updated_by, updated_at = now()
            """
        ),
        {"o": org, "u": user_id, "s": body.scoped, "by": ws.user_id},
    )
    await db.execute(
        text(
            "DELETE FROM watch_list_viewer_grants WHERE org_id = :o AND user_id = :u "
            "AND NOT (list_id = ANY(:ids))"
        ),
        {"o": org, "u": user_id, "ids": body.list_ids},
    )
    if body.list_ids:
        await db.execute(
            text(
                """
                INSERT INTO watch_list_viewer_grants (org_id, user_id, list_id, granted_by)
                SELECT :o, :u, unnest(CAST(:ids AS text[])), :by
                ON CONFLICT (org_id, user_id, list_id) DO NOTHING
                """
            ),
            {"o": org, "u": user_id, "ids": body.list_ids, "by": ws.user_id},
        )
    await org_audit.record(
        db, ws.tenant_key, ws.user_id, "member.watch_lists_scoped", role=ws.role,
        object_type="member", object_id=user_id,
        detail={
            "scoped": {"from": before_scoped, "to": body.scoped},
            "added": sorted(set(body.list_ids) - set(before)),
            "removed": sorted(set(before) - set(body.list_ids)),
        },
    )
    await db.commit()
    background_tasks.add_task(cal_push.sync_clerk_user_if_enabled, user_id)
    return _out(user_id, body.scoped, sorted(body.list_ids), role)
