"""Which of an organization's watch lists a viewer may read.

An admin can scope a viewer to some of the organization's watch lists
(api/watch_list_scope.py). Two tables hold it:

- org_member_list_scope: one row per member an admin scoped. `scoped` is
  false by default, and no row reads the same as false: the member sees every
  list. Every viewer who existed before scoping was added keeps every list
  until an admin turns scoping on for them.
- watch_list_viewer_grants: the lists a scoped member may read.

Scoping applies to viewers only. Editors and admins write lists, so they
always read every list, whatever rows an admin left for them.

Enforced on every read a viewer reaches: follows, the workspace (routing,
levels, notes and saved reports tied to a list), alert-level writes, client
reports, the access roster, the radar, and organization mail (sources.people_of,
the evening digest and its preview, report previews through
caller_visible_lists).

A list id here is the follow group id (tenant_watch_subscriptions.watchlist_id,
tenant_watch_groups.watchlist_id); follows with no group read as "default".
"""

from __future__ import annotations

from collections.abc import Iterable

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .org_roles import Workspace, request_workspace

NO_STORE = {"Cache-Control": "private, no-store"}


async def lock_owner_groups(db: AsyncSession, owner: str) -> None:
    """Make writes that can add a group to `owner` take turns.

    Two writers at 199 groups would both count room for one more; holding
    this lock from the count to the commit keeps the owner at 200 at most.
    Released when the transaction ends.
    """
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"watch_groups:{owner}"}
    )


async def read_scope(db: AsyncSession, org_id: str, user_id: str) -> tuple[bool, list[str]]:
    """(scoped, granted list ids) as stored, whatever the member's role."""
    scoped = (
        await db.execute(
            text("SELECT scoped FROM org_member_list_scope WHERE org_id = :o AND user_id = :u"),
            {"o": org_id, "u": user_id},
        )
    ).scalar_one_or_none()
    grants = (
        await db.execute(
            text(
                "SELECT list_id FROM watch_list_viewer_grants "
                "WHERE org_id = :o AND user_id = :u ORDER BY list_id"
            ),
            {"o": org_id, "u": user_id},
        )
    ).scalars().all()
    return bool(scoped), list(grants)


async def visible_lists(db: AsyncSession, ws: Workspace) -> frozenset[str] | None:
    """The list ids this caller may read in their organization, or None for every list."""
    if not ws.is_org or ws.role != "viewer":
        return None
    scoped, grants = await read_scope(db, ws.org_id or "", ws.user_id)
    return frozenset(grants) if scoped else None


async def require_assignment(db: AsyncSession, ws: Workspace, list_id: str) -> None:
    """Read-all defaults, notification addresses and inactive grants confer no write rights."""
    granted = await visible_lists(db, ws)
    if (not ws.is_org or not ws.membership_verified or ws.role != "viewer"
            or not granted or list_id not in granted):
        raise HTTPException(status_code=403, detail="This list is not assigned to you.")


async def scoped_viewers(
    db: AsyncSession, org_id: str, members: Iterable[dict]
) -> dict[str, frozenset[str]]:
    """user id -> granted list ids, for each member on `members` (a roster with
    roles, org_member_roles applied) who is a viewer an admin scoped. Members
    missing from the result read every list."""
    viewers = {str(m.get("user_id")) for m in members if m.get("role") == "viewer"}
    if not viewers:
        return {}
    rows = (
        await db.execute(
            text(
                """
                SELECT s.user_id, coalesce(array_agg(g.list_id) FILTER (WHERE g.list_id IS NOT NULL),
                                           '{}') AS lists
                  FROM org_member_list_scope s
                  LEFT JOIN watch_list_viewer_grants g
                    ON g.org_id = s.org_id AND g.user_id = s.user_id
                 WHERE s.org_id = :o AND s.scoped AND s.user_id = ANY(:u)
                 GROUP BY s.user_id
                """
            ),
            {"o": org_id, "u": sorted(viewers)},
        )
    ).all()
    return {u: frozenset(lists or ()) for u, lists in rows}


async def caller_visible_lists(db: AsyncSession, owner_key: str) -> frozenset[str] | None:
    """The lists the person behind this request may read in `owner_key`, or None
    for every list (and outside a request, where no person is reading).

    For code that builds what a route returns without being handed the
    caller's workspace (org_mail previews): the request's workspace is the one
    org_roles.workspace_for resolved last in this request."""
    ws = request_workspace()
    if ws is None or ws.tenant_key != owner_key:
        return None
    return await visible_lists(db, ws)


def list_not_found() -> HTTPException:
    return HTTPException(
        status_code=404,
        detail={"code": "list_not_found", "message": "That watch list does not exist."},
        headers=NO_STORE,
    )


def allows(visible: frozenset[str] | None, list_id: str | None) -> bool:
    return visible is None or (list_id or "default") in visible


# Report and note scopes that name no watch list: every bill, or one client.
GENERAL_SCOPES = frozenset({"", "all"})
CLIENT_PREFIX = "client:"


def scope_allowed(visible: frozenset[str] | None, scope: str | None) -> bool:
    """Whether a record tied to a report scope (org_reports.scope_key,
    org_bill_notes.scope, a saved report's doc.scope) is readable. A general
    or client scope always is; a list scope only when the list is visible. An
    unknown scope (a deleted list) is not, for a scoped viewer."""
    if visible is None or scope is None or scope in GENERAL_SCOPES:
        return True
    return scope.startswith(CLIENT_PREFIX) or scope in visible


async def require_list_visible(db: AsyncSession, ws: Workspace, list_id: str) -> None:
    """404 for a list a scoped viewer was not given: the same answer as a list
    that does not exist, so the id of another list is never confirmed."""
    if not allows(await visible_lists(db, ws), list_id):
        raise list_not_found()
