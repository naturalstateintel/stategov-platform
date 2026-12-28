"""Organization roles, read from the verified Clerk session.

The organization is a Clerk organization, and its members' roles live in
Clerk. The API never takes a role from the request body or the URL: it reads
the role from the session token, or asks Clerk when the token carries none.

Four roles, lowest to highest:

    viewer   reads everything the organization shares
    editor   also writes: lists, positions, status, notes, reports, feedback
    admin    also changes report branding and deletes any list
    owner    the same as admin today; kept apart for billing and contract steps

Clerk role keys map onto them. Clerk's two built-in roles are `org:admin`
(admin) and `org:member` (editor). Custom roles named `org:owner`,
`org:editor` and `org:viewer` map to the role of the same name. Any other key
reads as viewer, so an unknown role can read but never write.

Viewers without Clerk custom roles. Clerk's custom roles need a paid add-on
(production answers 402 unsupported_features org:roles), so the app stores a
viewer as Clerk's built-in `org:member` with membership public_metadata
`{"sg_role": "viewer"}`, and in Postgres as org_member_roles.role = 'viewer'.
A member whose Clerk role reads as editor is a viewer when either says so
(`effective_role`). The override only ever lowers editor to viewer; it never
raises anyone.

A signed-in person with no active organization works in a personal workspace
(`user:<id>`) that only they can see, and holds the owner role there.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import HTTPException, status
from sqlalchemy import text

from .auth import active_org_id
from .config import get_settings

logger = logging.getLogger(__name__)

ROLES = ("viewer", "editor", "admin", "owner")
RANK = {r: i for i, r in enumerate(ROLES)}

_CLERK_ROLE = {
    "owner": "owner",
    "admin": "admin",
    "editor": "editor",
    "member": "editor",
    "basic_member": "editor",
    "viewer": "viewer",
    "guest": "viewer",
    "read_only": "viewer",
}

# (org, user) -> (role, fetched at). A removed member's next token carries no
# organization, so a short cache never keeps someone in who left.
_ROLE_CACHE: dict[tuple[str, str], tuple[str | None, float]] = {}
_NAME_CACHE: dict[str, tuple[str | None, float]] = {}
CACHE_S = 60.0
# 100 members a page; past this many pages the roster reads as incomplete.
MEMBER_PAGES_MAX = 100


def map_clerk_role(raw: str | None) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    key = raw.strip().lower()
    if key.startswith("org:"):
        key = key[4:]
    return _CLERK_ROLE.get(key, "viewer")


SG_ROLE_KEY = "sg_role"
_VIEWER_APP_ROLES = ("viewer", "team_leader", "outside_reviewer")


def metadata_role(public_metadata: Any) -> str | None:
    """The app role a Clerk membership or invitation carries in public_metadata."""
    # 'team_leader' and 'outside_reviewer' fail closed to the viewer rank (team_roles.py).
    if isinstance(public_metadata, dict) and public_metadata.get(SG_ROLE_KEY) in _VIEWER_APP_ROLES:
        return "viewer"
    return None


def effective_role(
    clerk_role: str | None, public_metadata: Any = None, app_role: str | None = None
) -> str | None:
    """The role a member holds in the app. Clerk's role, lowered from editor to
    viewer when the membership metadata or org_member_roles says viewer."""
    base = map_clerk_role(clerk_role)
    if base == "editor" and (
        metadata_role(public_metadata) == "viewer" or app_role in _VIEWER_APP_ROLES
    ):
        return "viewer"
    return base


# (org, user) -> (org_member_roles.role or None, fetched at). Short, because a
# demotion to viewer must reach every web process quickly.
_APP_ROLE_CACHE: dict[tuple[str, str], tuple[str | None, float]] = {}
APP_ROLE_CACHE_S = 30.0
AppRoleLookup = Callable[[str, str], Awaitable[str | None]]


async def _db_app_role(org_id: str, user_id: str) -> str | None:
    from .db import sessionmaker

    async with sessionmaker()() as db:
        return await read_app_role(db, org_id, user_id)


async def read_app_role(db: Any, org_id: str, user_id: str) -> str | None:
    return (
        await db.execute(
            text("SELECT role FROM org_member_roles WHERE org_id = :o AND user_id = :u"),
            {"o": org_id, "u": user_id},
        )
    ).scalar_one_or_none()


# Tests point this at the suite database (tests/conftest.py).
app_role_lookup: AppRoleLookup = _db_app_role


async def app_role(org_id: str, user_id: str) -> str | None:
    """org_member_roles.role for one member, cached briefly. A failed read is
    treated as viewer and not cached: an editor who cannot be checked can still
    read, and never writes on a guess."""
    hit = _APP_ROLE_CACHE.get((org_id, user_id))
    if hit and time.monotonic() - hit[1] < APP_ROLE_CACHE_S:
        return hit[0]
    try:
        role = await app_role_lookup(org_id, user_id)
    except Exception:
        logger.exception("org_member_roles lookup failed")
        return "viewer"
    _APP_ROLE_CACHE[(org_id, user_id)] = (role, time.monotonic())
    return role


async def overlay_app_roles(db: Any, org_id: str, members: list[dict]) -> list[dict]:
    """Clerk's member list with org_member_roles applied: an editor the app
    stores as viewer reads as viewer."""
    if not members:
        return members
    rows = (
        await db.execute(
            text("SELECT user_id, role FROM org_member_roles WHERE org_id = :o"),
            {"o": org_id},
        )
    ).all()
    stored = {u: r for u, r in rows}
    out = []
    for m in members:
        if m.get("role") == "editor" and stored.get(m.get("user_id")) in _VIEWER_APP_ROLES:
            m = {**m, "role": "viewer"}
        out.append(m)
    return out


def token_role(claims: dict) -> str | None:
    """The role on the token: `org_role` (session token v1) or `o.rol` (v2)."""
    raw = claims.get("org_role")
    if not raw:
        o = claims.get("o")
        if isinstance(o, dict):
            raw = o.get("rol")
    return map_clerk_role(raw)


async def clerk_member_role(org_id: str, user_id: str, *, fresh: bool = False) -> str | None:
    """Ask Clerk for one member's role. None when Clerk cannot say.

    `fresh` skips the cache and drops any cached role first, so a failed
    lookup leaves nothing stale behind."""
    if fresh:
        _ROLE_CACHE.pop((org_id, user_id), None)
    hit = _ROLE_CACHE.get((org_id, user_id))
    if hit and time.monotonic() - hit[1] < CACHE_S:
        return hit[0]
    s = get_settings()
    if not s.clerk_secret_key:
        return None
    role: str | None = None
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(
                f"{s.clerk_api_url}/v1/organizations/{org_id}/memberships",
                params={"user_id": user_id, "limit": 1},
                headers={"Authorization": f"Bearer {s.clerk_secret_key}"},
            )
        if r.status_code == 200:
            for m in r.json().get("data") or []:
                if (m.get("public_user_data") or {}).get("user_id") == user_id:
                    role = effective_role(m.get("role"), m.get("public_metadata"))
    except Exception:
        logger.exception("clerk role lookup failed")
        return None
    _ROLE_CACHE[(org_id, user_id)] = (role, time.monotonic())
    return role


async def fresh_member_role(db: Any, org_id: str, user_id: str) -> str | None:
    """Resolve an acting member without trusting cached Clerk or app permissions.

    The fresh Clerk response already includes membership metadata. Only an
    editor can be further limited by the application role in this transaction.
    """
    role = await clerk_member_role(org_id, user_id, fresh=True)
    if role != "editor":
        return role
    return effective_role(role, app_role=await read_app_role(db, org_id, user_id))


async def clerk_org_name(org_id: str) -> str | None:
    hit = _NAME_CACHE.get(org_id)
    if hit and time.monotonic() - hit[1] < 600:
        return hit[0]
    s = get_settings()
    if not s.clerk_secret_key:
        return None
    name: str | None = None
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(
                f"{s.clerk_api_url}/v1/organizations/{org_id}",
                headers={"Authorization": f"Bearer {s.clerk_secret_key}"},
            )
        if r.status_code == 200:
            n = r.json().get("name")
            if isinstance(n, str):
                cleaned = re.sub(r"[\r\n]+", " ", n).strip()
                name = cleaned[:200] if cleaned else None
    except Exception:
        logger.exception("clerk organization lookup failed")
        return None
    _NAME_CACHE[org_id] = (name, time.monotonic())
    return name


async def clerk_org_members(org_id: str) -> tuple[list[dict], bool]:
    """The organization's members as Clerk lists them: user_id, name, email, role.

    The bool is False when Clerk could not be asked or the list may be short:
    a failed page, a page cap reached with members left, or fewer rows read
    than Clerk's total_count."""
    s = get_settings()
    if not s.clerk_secret_key:
        return [], False
    out: list[dict] = []
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            offset = 0
            total: int | None = None
            for _ in range(MEMBER_PAGES_MAX):
                r = await client.get(
                    f"{s.clerk_api_url}/v1/organizations/{org_id}/memberships",
                    params={"limit": 100, "offset": offset},
                    headers={"Authorization": f"Bearer {s.clerk_secret_key}"},
                )
                if r.status_code != 200:
                    return out, False
                body = r.json()
                data = body.get("data") or []
                if isinstance(body.get("total_count"), int):
                    total = body["total_count"]
                for m in data:
                    u = m.get("public_user_data") or {}
                    uid = u.get("user_id")
                    if not isinstance(uid, str):
                        continue
                    name = (
                        " ".join(p for p in (u.get("first_name"), u.get("last_name")) if p) or None
                    )
                    out.append(
                        {
                            "user_id": uid,
                            "name": name,
                            "email": u.get("identifier"),
                            "role": effective_role(m.get("role"), m.get("public_metadata"))
                            or "viewer",
                        }
                    )
                offset += len(data)
                if len(data) < 100 or (total is not None and offset >= total):
                    break
            else:
                return out, False
    except Exception:
        logger.exception("clerk members lookup failed")
        return out, False
    if total is not None and offset < total:
        return out, False
    return out, True


def forget_member(org_id: str, user_id: str) -> None:
    """Drop one member's cached role after it changed or they left."""
    _ROLE_CACHE.pop((org_id, user_id), None)
    _APP_ROLE_CACHE.pop((org_id, user_id), None)
    _MARKER_CACHE.pop((org_id, user_id), None)


def reset_caches() -> None:
    _ROLE_CACHE.clear()
    _NAME_CACHE.clear()
    _APP_ROLE_CACHE.clear()
    _MARKER_CACHE.clear()


@dataclass(frozen=True)
class Workspace:
    """Whose workspace a request reads and writes, and with what role."""

    tenant_key: str
    user_id: str
    org_id: str | None
    role: str
    membership_verified: bool = False

    @property
    def is_org(self) -> bool:
        return self.org_id is not None

    def can(self, need: str) -> bool:
        return RANK[self.role] >= RANK[need]

    def require(self, need: str) -> None:
        if not self.can(need):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "role",
                    "message": f"Your role in this organization ({self.role}) cannot make this change.",
                    "role": self.role,
                    "needs": need,
                },
            )


# The workspace workspace_for resolved for the request being handled. Each
# request runs in its own context, so this never crosses requests; outside a
# request (the workers) it stays None. Read by code that shapes a response
# without being handed the workspace (watch_list_scope.caller_visible_lists).
_REQUEST_WS: ContextVar[Workspace | None] = ContextVar("org_request_workspace", default=None)


def request_workspace() -> Workspace | None:
    return _REQUEST_WS.get()


async def workspace_for(claims: dict) -> Workspace:
    """The caller's workspace: the token's active organization, else their own."""
    sub = claims["sub"]
    org = active_org_id(claims)
    if not org:
        ws = Workspace(tenant_key=f"user:{sub}", user_id=sub, org_id=None, role="owner")
        _REQUEST_WS.set(ws)
        return ws
    role = token_role(claims) or await clerk_member_role(org, sub)
    role = await lower_to_viewer(org, sub, role)
    ws = Workspace(
        tenant_key=f"org:{org}", user_id=sub, org_id=org,
        role=role or "viewer", membership_verified=role is not None,
    )
    _REQUEST_WS.set(ws)
    return ws


async def lower_to_viewer(org: str, sub: str, role: str | None) -> str | None:
    """An editor the app stores as viewer works as viewer. The token never
    carries membership metadata, so a member with no org_member_roles row (a
    viewer whose invitation was just accepted) is checked against Clerk's
    membership, which carries public_metadata.sg_role. If Clerk cannot say,
    the member works as viewer until it can (clerk_viewer_marker). If Clerk says
    they left, they hold no role, although their token still names one until it
    expires: removing a member deletes their stored role and list limits, so
    the token alone would make a limited viewer an editor."""
    if role != "editor":
        return role
    stored = await app_role(org, sub)
    if stored in _VIEWER_APP_ROLES:
        return "viewer"
    if stored is None:
        marked = await clerk_viewer_marker(org, sub)
        if marked is None:
            return None
        if marked:
            return "viewer"
    return role


async def _clerk_membership(org_id: str, user_id: str) -> tuple[bool, dict | None]:
    """(answered, membership). (True, None) only when Clerk answered with no
    membership; (False, None) when it could not be asked, or answered about
    someone else, which says nothing about this person."""
    s = get_settings()
    if not s.clerk_secret_key:
        logger.warning("clerk membership unavailable (no key)")
        return False, None
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(
                f"{s.clerk_api_url}/v1/organizations/{org_id}/memberships",
                params={"user_id": user_id, "limit": 1},
                headers={"Authorization": f"Bearer {s.clerk_secret_key}"},
            )
        if r.status_code != 200:
            logger.warning("clerk membership lookup answered %s", r.status_code)
            return False, None
        found = r.json()["data"]
        for m in found:
            if (m.get("public_user_data") or {}).get("user_id") == user_id:
                return True, m
        if found:
            logger.error("clerk membership lookup ignored the user_id filter")
            return False, None
    except Exception:
        logger.exception("clerk membership lookup failed")
        return False, None
    return True, None


async def has_left(org_id: str, user_id: str) -> bool:
    """True only when Clerk, asked now, no longer lists this person."""
    answered, membership = await _clerk_membership(org_id, user_id)
    return answered and membership is None


_MARKER_CACHE: dict[tuple[str, str], tuple[bool, float]] = {}


async def clerk_viewer_marker(org_id: str, user_id: str) -> bool | None:
    """True when Clerk's membership carries public_metadata.sg_role = "viewer",
    None when Clerk no longer lists the person.

    Only asked for a member with no org_member_roles row. When Clerk cannot be
    asked (no key, an error answer, a failed request) it fails closed, the
    same way app_role does: True, so the member reads but never writes on a
    guess. Neither that nor a missing membership is cached, so the next request
    asks again."""
    hit = _MARKER_CACHE.get((org_id, user_id))
    if hit and time.monotonic() - hit[1] < CACHE_S:
        return hit[0]
    answered, membership = await _clerk_membership(org_id, user_id)
    if not answered:
        return True
    if membership is None:
        return None
    marked = metadata_role(membership.get("public_metadata")) == "viewer"
    _MARKER_CACHE[(org_id, user_id)] = (marked, time.monotonic())
    return marked


async def require_org_role(claims: dict, need: str) -> Workspace:
    """For routes that take scope=org: the caller's role must reach `need`."""
    ws = await workspace_for(claims)
    if ws.is_org:
        ws.require(need)
    return ws


async def require_tenant_role(claims: dict, tenant_key: str | None, need: str) -> Workspace:
    """The caller's role in the workspace that owns a record must reach `need`.

    For records an organization owns (`org:<id>`), the role is read for that
    organization whatever the session's active organization is, so switching to
    a personal workspace never lifts a viewer to writer. Outside the active
    organization no fresh token role applies, so the role is read live from
    Clerk, never from the cache. A record in a personal
    workspace (`user:<id>`) belongs to its sender, who holds owner there."""
    sub = claims["sub"]
    if not tenant_key or not tenant_key.startswith("org:"):
        return Workspace(tenant_key=tenant_key or f"user:{sub}", user_id=sub, org_id=None, role="owner")
    org = tenant_key[4:]
    if active_org_id(claims) == org:
        ws = await workspace_for(claims)
    else:
        role = await lower_to_viewer(org, sub, await clerk_member_role(org, sub, fresh=True))
        ws = Workspace(
            tenant_key=tenant_key, user_id=sub, org_id=org,
            role=role or "viewer", membership_verified=role is not None,
        )
    ws.require(need)
    return ws
