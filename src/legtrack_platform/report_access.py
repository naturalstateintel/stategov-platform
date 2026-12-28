"""Who may take reports and committee notes out of an organization.

An organization can turn on `reports_admin_only` (org_ai_settings, off unless
an admin turns it on). While it is on, only admins and owners make, open,
export, email or share a report, or send a bill outside for review. Everyone
else keeps reading and writing notes, reviews and referrals on their lists.

Every route that lets a report or a note leave asks here, so the rule is one
rule. A personal workspace is never affected, except that a member signed in to
such an organization cannot schedule a report email from their own.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from . import org_ai_settings
from .auth import get_clerk_claims
from .db import get_session
from .org_roles import Workspace, workspace_for

CODE = "reports_admin_only"
# A saved report kept as a watch-list group; one can carry a weekly email schedule.
REPORT_GROUP = "sg1-rpt-"
MESSAGE = "Your organization keeps reports and outgoing email with its admins."
# Postgres undefined_column and undefined_table.
_NOT_MIGRATED = ("42703", "42P01")


async def admin_only(db: AsyncSession, tenant_key: str | None) -> bool:
    """Whether this workspace keeps reports with its admins.

    False when the column is not there yet: the mail service can restart on new
    code before the web service migrates, and nobody has turned it on by then.
    A savepoint keeps the failed read from aborting the caller's transaction.
    """
    if not (tenant_key or "").startswith("org:"):
        return False
    try:
        async with db.begin_nested():
            return (await org_ai_settings.read_settings(db, tenant_key))["reports_admin_only"]
    except ProgrammingError as exc:
        code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
        if code not in _NOT_MIGRATED:
            raise
        return False


async def restricted(db: AsyncSession, ws: Workspace) -> bool:
    """True when this member may not make or send reports."""
    return ws.is_org and not ws.can("admin") and await admin_only(db, ws.tenant_key)


def refusal(message: str = MESSAGE) -> HTTPException:
    return HTTPException(
        status_code=403,
        detail={"code": CODE, "message": message},
        headers={"Cache-Control": "private, no-store"},
    )


async def require(db: AsyncSession, ws: Workspace, message: str = MESSAGE) -> None:
    if await restricted(db, ws):
        raise refusal(message)


async def require_report_access(
    claims: Annotated[dict, Depends(get_clerk_claims)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Route dependency: 403 for a member the active organization's rule leaves out."""
    await require(db, await workspace_for(claims))
