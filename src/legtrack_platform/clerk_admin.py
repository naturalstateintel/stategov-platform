"""Clerk Backend API calls an organization admin makes from inside StateGov.

Invite, list and revoke invitations; change a member's role; remove a member;
and mint a one-time sign-in token so a locked-out teammate can get back in.
api/org_members.py calls these; reads of the member list stay in org_roles.py.

Every call uses CLERK_SECRET_KEY against CLERK_API_URL. With no key the calls
raise ClerkNotConfiguredError, which the routes turn into 503. A Clerk refusal
raises ClerkError with Clerk's status and its error codes only: Clerk error
bodies can echo the address or name that was sent, so the message, the log and
the response never carry them. Neither the secret key nor a sign-in token is
ever logged.

Roles. The app's roles map onto Clerk role keys (see org_roles.py for the
reverse): admin is `org:admin` and editor is Clerk's built-in `org:member`.
Viewer is also `org:member`, marked with membership public_metadata
`{"sg_role": "viewer"}`: Clerk's custom roles (`org:viewer`) need a paid
add-on and production refuses them with 402, while membership and invitation
metadata are free on every plan. An invitation sent as viewer carries the same
metadata, and Clerk copies it onto the membership when it is accepted. Owner
is not assigned from the app: it is kept for billing and contract steps.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from .config import get_settings
from .org_roles import SG_ROLE_KEY, effective_role

logger = logging.getLogger(__name__)

TIMEOUT_S = 8.0
# The app roles an admin may give, and the Clerk key each one is stored as.
APP_TO_CLERK = {
    "admin": "org:admin",
    "editor": "org:member",
    "member": "org:member",
    "viewer": "org:member",
    "team_leader": "org:member",
}
ASSIGNABLE = ("admin", "editor", "member", "viewer")
SIGN_IN_TOKEN_TTL_S = 3600


class ClerkNotConfiguredError(Exception):
    """CLERK_SECRET_KEY is unset, so no Clerk admin call can be made."""


class ClerkError(Exception):
    """Clerk refused a call. Carries the HTTP status and Clerk's error codes, never the body."""

    def __init__(self, what: str, status: int, codes: list[str]):
        self.what = what
        self.status = status
        self.codes = codes
        super().__init__(f"Clerk {what} returned {status} {', '.join(codes)}".strip())


def clerk_role_for(role: str) -> str:
    """The Clerk role key for an app role (admin, editor/member, viewer)."""
    key = (role or "").strip().lower()
    if key not in APP_TO_CLERK:
        raise ValueError(f"role must be one of {', '.join(ASSIGNABLE)}")
    return APP_TO_CLERK[key]


def app_role(clerk_role: str | None, public_metadata: Any = None) -> str:
    return effective_role(clerk_role, public_metadata) or "viewer"


def role_metadata(role: str) -> dict[str, Any]:
    """The public_metadata that marks an app role on a Clerk membership or
    invitation. A null value removes the key (Clerk merges metadata)."""
    return {SG_ROLE_KEY: "viewer" if (role or "").strip().lower() == "viewer" else None}


def _iso_ms(v: Any) -> str | None:
    """Clerk timestamps are Unix milliseconds."""
    if isinstance(v, (int, float)) and v > 0:
        return datetime.fromtimestamp(v / 1000, tz=UTC).isoformat()
    return None


def _codes(r: httpx.Response) -> list[str]:
    out: list[str] = []
    with contextlib.suppress(Exception):
        out = [str(e.get("code") or "?") for e in (r.json().get("errors") or [])]
    return out


async def _call(
    method: str,
    path: str,
    what: str,
    *,
    params: Any = None,
    body: dict | None = None,
) -> Any:
    s = get_settings()
    if not s.clerk_secret_key:
        raise ClerkNotConfiguredError()
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
            r = await client.request(
                method,
                f"{s.clerk_api_url}/v1{path}",
                params=params,
                json=body,
                headers={"Authorization": f"Bearer {s.clerk_secret_key}"},
            )
    except httpx.HTTPError as e:
        logger.warning("clerk %s failed: %s", what, type(e).__name__)
        raise ClerkError(what, 502, [type(e).__name__]) from e
    if r.status_code >= 300:
        codes = _codes(r)
        logger.warning("clerk %s -> %d %s", what, r.status_code, ",".join(codes))
        raise ClerkError(what, r.status_code, codes)
    if r.status_code == 204 or not r.content:
        return {}
    try:
        return r.json()
    except ValueError:
        return {}


def invitation_out(inv: dict) -> dict:
    """An invitation as the app shows it. Clerk's `url` carries an invitation
    ticket and is left out."""
    return {
        "id": inv.get("id"),
        "email": inv.get("email_address"),
        "role": app_role(inv.get("role"), inv.get("public_metadata")),
        "clerk_role": inv.get("role"),
        "status": inv.get("status"),
        "created_at": _iso_ms(inv.get("created_at")),
        "expires_at": _iso_ms(inv.get("expires_at")),
    }


def membership_out(m: dict) -> dict:
    u = m.get("public_user_data") or {}
    name = " ".join(p for p in (u.get("first_name"), u.get("last_name")) if p) or None
    return {
        "user_id": u.get("user_id"),
        "name": name,
        "email": u.get("identifier"),
        "role": app_role(m.get("role"), m.get("public_metadata")),
    }


async def clerk_org_invitations(org_id: str) -> list[dict]:
    """The organization's pending invitations, every page."""
    out: list[dict] = []
    offset = 0
    for _ in range(50):
        page = await _call(
            "GET",
            f"/organizations/{org_id}/invitations",
            "list invitations",
            params={"status": "pending", "limit": 100, "offset": offset},
        )
        data = page.get("data") if isinstance(page, dict) else page
        if not isinstance(data, list):
            raise ClerkError("list invitations", 502, ["invalid_page"])
        out.extend(invitation_out(i) for i in data)
        offset += len(data)
        total = page.get("total_count") if isinstance(page, dict) else None
        if isinstance(total, int) and offset >= total:
            return out
        if len(data) < 100 and total is None:
            return out
        if not data:
            break
    raise ClerkError("list invitations", 502, ["incomplete_invitations"])


def _invitation_body(
    email: str, role: str, inviter_user_id: str, redirect_url: str | None
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "email_address": email,
        "role": clerk_role_for(role),
        "inviter_user_id": inviter_user_id,
    }
    if role in ("viewer", "team_leader"):
        body["public_metadata"] = {SG_ROLE_KEY: role}
    if redirect_url:
        body["redirect_url"] = redirect_url
    return body


async def clerk_invite_org_member(
    org_id: str, email: str, role: str, inviter_user_id: str, redirect_url: str | None
) -> dict:
    """Invite one address. Clerk emails the invitation itself."""
    body = _invitation_body(email, role, inviter_user_id, redirect_url)
    inv = await _call("POST", f"/organizations/{org_id}/invitations", "create invitation", body=body)
    return invitation_out(inv)


async def clerk_invite_org_member_quiet(
    org_id: str, email: str, role: str, inviter_user_id: str, redirect_url: str | None
) -> tuple[dict, str | None]:
    """Invite one address with Clerk's own email turned off. Returns the
    invitation as the app shows it and Clerk's invitation link (it carries a
    ticket: never logged, stored or returned to the app), for StateGov to send."""
    body = {**_invitation_body(email, role, inviter_user_id, redirect_url), "notify": False}
    inv = await _call("POST", f"/organizations/{org_id}/invitations", "create invitation", body=body)
    url = inv.get("url") if isinstance(inv, dict) else None
    return invitation_out(inv), url if isinstance(url, str) and url.startswith("https://") else None


async def clerk_revoke_org_invitation(
    org_id: str, invitation_id: str, requesting_user_id: str
) -> dict:
    inv = await _call(
        "POST",
        f"/organizations/{org_id}/invitations/{invitation_id}/revoke",
        "revoke invitation",
        body={"requesting_user_id": requesting_user_id},
    )
    return invitation_out(inv)


async def clerk_set_member_metadata(org_id: str, user_id: str, public_metadata: dict) -> dict:
    """Merge public_metadata into one membership (a null value removes a key)."""
    return await _call(
        "PATCH",
        f"/organizations/{org_id}/memberships/{user_id}/metadata",
        "update membership metadata",
        body={"public_metadata": public_metadata},
    )


async def clerk_update_org_member_role(
    org_id: str, user_id: str, role: str, *, was_viewer: bool = False
) -> dict:
    """Set one member's role. To viewer, the metadata is set before the role
    drops to `org:member`, so the member never reads as editor in between. Away
    from viewer (`was_viewer`), the role is set first and the marker cleared
    after it, so a failure in between leaves them a viewer, never an editor by
    accident."""
    key = clerk_role_for(role)
    viewer = role == "viewer"
    if viewer:
        await clerk_set_member_metadata(org_id, user_id, role_metadata(role))
    m = await _call(
        "PATCH",
        f"/organizations/{org_id}/memberships/{user_id}",
        "update membership",
        body={"role": key},
    )
    if was_viewer and not viewer:
        m = await clerk_set_member_metadata(org_id, user_id, role_metadata(role)) or m
    out = membership_out(m)
    out["user_id"] = out["user_id"] or user_id
    if out["role"] == "editor" and viewer:
        out["role"] = "viewer"
    return out


async def clerk_remove_org_member(org_id: str, user_id: str) -> None:
    await _call("DELETE", f"/organizations/{org_id}/memberships/{user_id}", "delete membership")


async def clerk_user_memberships(user_id: str) -> dict[str, dict]:
    """Every organization the person belongs to, from Clerk."""
    out: dict[str, dict] = {}
    offset = 0
    for _ in range(20):
        page = await _call(
            "GET",
            f"/users/{user_id}/organization_memberships",
            "list user memberships",
            params={"limit": 100, "offset": offset},
        )
        data = page.get("data", []) if isinstance(page, dict) else (page or [])
        for m in data:
            oid = (m.get("organization") or {}).get("id")
            if isinstance(oid, str):
                out[oid] = m
        offset += len(data)
        total = page.get("total_count") if isinstance(page, dict) else None
        if (total is None and len(data) < 100) or (isinstance(total, int) and offset >= total):
            return out
        if not data:
            break
    raise ClerkError("list user memberships", 502, ["incomplete_memberships"])


async def clerk_create_sign_in_token(
    user_id: str, expires_in_seconds: int = SIGN_IN_TOKEN_TTL_S
) -> dict:
    """A one-time sign-in token for the person. {"id", "token"}; the caller
    must never log or store `token`."""
    t = await _call(
        "POST",
        "/sign_in_tokens",
        "create sign-in token",
        body={"user_id": user_id, "expires_in_seconds": expires_in_seconds},
    )
    token = t.get("token") if isinstance(t, dict) else None
    if not isinstance(token, str) or not token:
        raise ClerkError("create sign-in token", 502, ["no_token"])
    return {"id": t.get("id"), "token": token}


async def clerk_users_last_active(user_ids: list[str]) -> dict[str, str | None]:
    """{user id: last active (ISO)} for up to 100 people a call. Best effort:
    an unconfigured or failing Clerk yields an empty map."""
    out: dict[str, str | None] = {}
    for i in range(0, len(user_ids), 100):
        chunk = user_ids[i : i + 100]
        try:
            users = await _call(
                "GET",
                "/users",
                "list users",
                params=[("user_id", u) for u in chunk] + [("limit", "100")],
            )
        except (ClerkNotConfiguredError, ClerkError):
            return out
        for u in users if isinstance(users, list) else (users.get("data") or []):
            if isinstance(u, dict) and isinstance(u.get("id"), str):
                out[u["id"]] = _iso_ms(u.get("last_active_at"))
    return out


async def clerk_user(user_id: str) -> dict:
    user = await _call("GET", f"/users/{user_id}", "read user")
    if not isinstance(user, dict) or user.get("id") != user_id:
        raise ClerkError("read user", 502, ["invalid_user"])
    return user


async def clerk_organization(org_id: str) -> dict:
    org = await _call("GET", f"/organizations/{org_id}", "read organization")
    if not isinstance(org, dict) or org.get("id") != org_id:
        raise ClerkError("read organization", 502, ["invalid_organization"])
    return org


async def clerk_add_leader(org_id: str, user_id: str) -> None:
    await _call(
        "POST", f"/organizations/{org_id}/memberships", "attach team leader",
        body={"user_id": user_id, "role": "org:member",
              "public_metadata": {SG_ROLE_KEY: "team_leader"}},
    )


async def clerk_update_user_public_metadata(user_id: str, public_metadata: dict[str, Any]) -> dict:
    user = await _call(
        "PATCH",
        f"/users/{user_id}/metadata",
        "update user metadata",
        body={"public_metadata": public_metadata},
    )
    if not isinstance(user, dict) or user.get("id") != user_id:
        raise ClerkError("update user metadata", 502, ["invalid_user"])
    return user
