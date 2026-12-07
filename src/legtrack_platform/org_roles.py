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

A signed-in person with no active organization works in a personal workspace
(`user:<id>`) that only they can see, and holds the owner role there.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

import httpx
from fastapi import HTTPException, status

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
                    role = map_clerk_role(m.get("role"))
    except Exception:
        logger.exception("clerk role lookup failed")
        return None
    _ROLE_CACHE[(org_id, user_id)] = (role, time.monotonic())
    return role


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
            name = n.strip()[:200] if isinstance(n, str) and n.strip() else None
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
                            "role": map_clerk_role(m.get("role")) or "viewer",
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


def reset_caches() -> None:
    _ROLE_CACHE.clear()
    _NAME_CACHE.clear()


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


async def workspace_for(claims: dict) -> Workspace:
    """The caller's workspace: the token's active organization, else their own."""
    sub = claims["sub"]
    org = active_org_id(claims)
    if not org:
        return Workspace(tenant_key=f"user:{sub}", user_id=sub, org_id=None, role="owner")
    role = token_role(claims) or await clerk_member_role(org, sub)
    return Workspace(
        tenant_key=f"org:{org}", user_id=sub, org_id=org,
        role=role or "viewer", membership_verified=role is not None,
    )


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
        role = await clerk_member_role(org, sub, fresh=True)
        ws = Workspace(
            tenant_key=tenant_key, user_id=sub, org_id=org,
            role=role or "viewer", membership_verified=role is not None,
        )
    ws.require(need)
    return ws
