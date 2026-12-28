"""The hold on texting an organization's people.

Organizations are promised notice before StateGov starts texting their members
(the privacy page), so every organization is held until SMS_ORG_HOLD_LIFTED
names it. While any organization a person belongs to is held, that person gets
no code and no alert, whatever plan they pay for themselves. Everything fails
closed: a setting that cannot be read lifts nothing, and a membership list that
cannot be read sends nothing.

Turning texts off (STOP, the opt-out route, removing the number) never asks.
"""

from __future__ import annotations

import logging
import re

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from . import entitlements
from .config import get_settings

logger = logging.getLogger(__name__)

_ORG_ID = re.compile(r"org_[A-Za-z0-9]+")


def _lifted() -> frozenset[str] | None:
    """SMS_ORG_HOLD_LIFTED as organization ids; None for every one; empty for none."""
    raw = get_settings().sms_org_hold_lifted.strip()
    if raw == "*":
        return None
    ids = [x.removeprefix("org:") for x in (part.strip() for part in raw.split(",")) if x]
    if not all(_ORG_ID.fullmatch(x) for x in ids):
        logger.error(
            "sms: SMS_ORG_HOLD_LIFTED holds an entry that is not an organization id; "
            "every organization stays held"
        )
        return frozenset()
    return frozenset(ids)


def org_held(org_id: str) -> bool:
    lifted = _lifted()
    return lifted is not None and org_id not in lifted


def workspace_held(tenant_key: str | None) -> bool:
    """Whether a delivery that belongs to this workspace is held.

    No key and `user:<id>` are a person's own. Any other key is an
    organization's, or an integration's and so treated as one.
    """
    if not tenant_key or tenant_key.startswith("user:"):
        return False
    return org_held(tenant_key.removeprefix("org:"))


async def clerk_orgs(clerk_user_id: str, *, fresh: bool = False) -> tuple[str, ...] | None:
    """The Clerk organizations this person is in; None when Clerk did not say.

    `user_org_ids` answers "none" without a Clerk key. Here that is unknown.
    """
    if not get_settings().clerk_secret_key:
        return None
    return await entitlements.user_org_ids(clerk_user_id, fresh=fresh)


async def person_held(
    db: AsyncSession, clerk_user_id: str | None, *, fresh: bool = False
) -> bool | None:
    """Whether any organization this person belongs to is held. None when unknown.

    Reads Clerk and our own role table, and either one can hold. `fresh` skips
    the cached Clerk answer.
    """
    if _lifted() is None:
        return False
    if not clerk_user_id:
        return None
    ours = (
        await db.execute(
            text("SELECT org_id FROM org_member_roles WHERE user_id = :u"), {"u": clerk_user_id}
        )
    ).scalars()
    if any(org_held(o) for o in ours):
        return True
    theirs = await clerk_orgs(clerk_user_id, fresh=fresh)
    if theirs is None:
        return None
    return any(org_held(o) for o in theirs)
