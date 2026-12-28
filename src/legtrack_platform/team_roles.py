"""The three team tiers on top of the organization roles (org_roles.py).

    admin             Clerk admin or owner: everything, including the team page
    team_leader       the viewer rank. Reads the lists an admin gave them (all
                      lists when not scoped), and on the bills of those lists
                      marks up bills and amendments, writes notes, records
                      reviews (also offline ones), sends outside review links
                      and sets "Done marking up". May decide a goal match and save a dated
                      report on an explicitly granted list only. List editing
                      still requires an editor.
    outside_reviewer  no account: a review link (api/reviews.py) to read one bill
                      and comment. Listed read-only on the admin's team page
                      (api/org_members.py, guest_reviewers).

Editors (Clerk's built-in org:member) keep every power they had.

A team leader is stored the way a viewer always was: Clerk's built-in
`org:member` with public_metadata.sg_role, and org_member_roles.role. Both
'viewer' (every row written before the tiers) and 'team_leader' read as team
leader, so no stored row changes meaning.
"""

from __future__ import annotations

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .org_roles import Workspace
from .watch_list_scope import visible_lists

# org_member_roles.role values that mean team leader.
TEAM_LEADER_STORED = ("viewer", "team_leader")
TIERS = ("admin", "editor", "team_leader")


def tier(role: str | None) -> str:
    """The team tier of an org_roles role."""
    if role in ("admin", "owner"):
        return "admin"
    if role == "editor":
        return "editor"
    return "team_leader"


def _refuse(code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"code": code, "message": message},
        headers={"Cache-Control": "private, no-store"},
    )


async def bills_on_lists(
    db: AsyncSession, tenant_key: str, list_ids: frozenset[str]
) -> set[str]:
    """Every bill key ('2027R:HB1001', uppercased, no 'bill:' prefix) present on
    any of `list_ids`, in the app's saved copy or as a bill follow."""
    if not list_ids:
        return set()
    rows = await db.execute(
        text(
            """
            SELECT DISTINCT upper(regexp_replace(b.ref, '^bill:', '', 'i'))
            FROM tenant_watch_groups g,
                 jsonb_array_elements_text(
                     CASE WHEN jsonb_typeof(g.app_state -> 'list' -> 'bills') = 'array'
                          THEN g.app_state -> 'list' -> 'bills' ELSE '[]'::jsonb END
                 ) AS b(ref)
            WHERE g.tenant_key = :tk AND g.watchlist_id = ANY(:l)
            UNION
            SELECT DISTINCT upper(se.code || ':' || b.bill_id)
            FROM tenant_watch_subscriptions s
            JOIN bills b ON b.id = s.bill_id
            JOIN sessions se ON se.id = b.session_id
            WHERE s.tenant_key = :tk AND coalesce(s.watchlist_id, 'default') = ANY(:l)
            """
        ),
        {"tk": tenant_key, "l": sorted(list_ids)},
    )
    return {r[0] for r in rows if r[0]}


async def caller_bills(db: AsyncSession, ws: Workspace) -> set[str] | None:
    """The bills on the caller's own lists, or None when they read every bill's
    organization records (everyone but a viewer an admin scoped)."""
    visible = await visible_lists(db, ws)
    return None if visible is None else await bills_on_lists(db, ws.tenant_key, visible)


async def bill_on_lists(
    db: AsyncSession, tenant_key: str, list_ids: frozenset[str], bill_key: str
) -> bool:
    """Whether bill `bill_key` ('2027R:HB1001', any case, 'bill:' optional) is on
    any of the lists, in the app's saved copy or as a bill follow."""
    if not list_ids:
        return False
    row = (
        await db.execute(
            text(
                """
                SELECT EXISTS (
                    SELECT 1 FROM tenant_watch_groups g,
                         jsonb_array_elements_text(
                             CASE WHEN jsonb_typeof(g.app_state -> 'list' -> 'bills') = 'array'
                                  THEN g.app_state -> 'list' -> 'bills' ELSE '[]'::jsonb END
                         ) AS b(ref)
                    WHERE g.tenant_key = :tk AND g.watchlist_id = ANY(:l)
                      AND upper(regexp_replace(b.ref, '^bill:', '', 'i'))
                          = upper(regexp_replace(:k, '^bill:', '', 'i'))
                ) OR EXISTS (
                    SELECT 1 FROM tenant_watch_subscriptions s
                    JOIN bills b ON b.id = s.bill_id
                    JOIN sessions se ON se.id = b.session_id
                    WHERE s.tenant_key = :tk AND coalesce(s.watchlist_id, 'default') = ANY(:l)
                      AND upper(se.code || ':' || b.bill_id)
                          = upper(regexp_replace(:k, '^bill:', '', 'i'))
                )
                """
            ),
            {"tk": tenant_key, "l": sorted(list_ids), "k": bill_key},
        )
    ).scalar()
    return bool(row)


async def require_markup(db: AsyncSession, ws: Workspace, bill_key: str | None) -> None:
    """Editors and admins mark up any bill. A team leader marks up only bills on
    the lists an admin gave them (every bill when not scoped). A session whose
    membership Clerk could not confirm marks up nothing."""
    if ws.can("editor"):
        return
    if ws.is_org and not ws.membership_verified:
        raise _refuse("role", "Your membership in this organization could not be confirmed.")
    visible = await visible_lists(db, ws)
    if visible is None:
        return
    if bill_key and await bill_on_lists(db, ws.tenant_key, visible, bill_key):
        return
    raise _refuse(
        "out_of_scope", "This bill is not on a watch list you were given, so you cannot mark it up."
    )
