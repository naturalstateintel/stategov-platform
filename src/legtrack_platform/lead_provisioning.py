"""Organization list assignments. Email is a lookup hint until Clerk verifies it."""

from __future__ import annotations

import logging

import httpx
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from . import clerk_admin, entitlements, org_audit, org_roles
from .auth import active_org_id
from .clerk_admin import ClerkError, ClerkNotConfiguredError
from .email_links import normalize_email
from .models import TenantWatchGroup
from .org_mail.recipients import EMAIL_RE
from .team_roles import TEAM_LEADER_STORED
from .watch_list_scope import lock_owner_groups

logger = logging.getLogger(__name__)


def address(value: object) -> str:
    email = normalize_email(value) if isinstance(value, str) else ""
    return email if len(email) <= 254 and EMAIL_RE.fullmatch(email) else ""


def verified_addresses(user: dict) -> set[str]:
    return {
        email
        for entry in user.get("email_addresses") or []
        if isinstance(entry, dict)
        and isinstance(entry.get("verification"), dict)
        and entry["verification"].get("status") == "verified"
        and (email := address(entry.get("email_address")))
    }


def name_of(user: dict) -> str | None:
    return " ".join(filter(None, (user.get("first_name"), user.get("last_name")))).strip() or None


async def paid_org(org: str) -> bool:
    # An unconfigured provider and an empty legacy record both default to
    # Enterprise for reads. Neither is evidence that new seats are paid.
    try:
        snapshot = await entitlements.lookup(org, None, fresh=True)
    except (TimeoutError, OSError):
        return False
    return bool(
        snapshot
        and snapshot.source not in (entitlements.SOURCE_DEFAULT, entitlements.SOURCE_UNAVAILABLE)
        and snapshot.plan != "free"
        and "team" in snapshot.allowed
        and (
            "team" in entitlements.PLANS.get(snapshot.plan, ())
            or "team" in snapshot.features
            or any("team" in entitlements.PRODUCTS.get(p, {p}) for p in snapshot.products)
        )
    )


async def restricted(
    db: AsyncSession,
    org: str,
    email: str,
    uid: str | None = None,
    *,
    verified: set[str] | None = None,
) -> bool:
    return bool(
        await db.scalar(
            text("""
                SELECT 1 FROM org_restricted_users r
                LEFT JOIN users u ON u.clerk_user_id = r.clerk_user_id
                WHERE r.clerk_org_id = :org AND (
                    r.clerk_user_id = :uid OR lower(btrim(r.email)) = ANY(:addresses)
                    OR lower(btrim(u.email)) = :email
                    OR lower(r.email) = (SELECT lower(email) FROM users WHERE clerk_user_id = :uid)
                ) LIMIT 1
            """),
            {"org": org, "uid": uid, "email": email, "addresses": sorted(verified or {email})},
        )
    )


def leads(state: object) -> list[dict]:
    info = state.get("list") if isinstance(state, dict) else None
    entries = info.get("leads") if isinstance(info, dict) else None
    return [p for p in entries if isinstance(p, dict)] if isinstance(entries, list) else []


async def queue(
    db: AsyncSession, org: str, emails: set[str], list_id: str, by: str, *, explicit: bool = False
) -> None:
    if not emails:
        return
    await db.execute(
        text("""
            INSERT INTO pending_watch_list_grants (org_id, email_lower, list_id, invited_by)
            SELECT :org, email, :lid, :by FROM unnest(CAST(:emails AS text[])) candidate(email)
            WHERE NOT EXISTS (
                SELECT 1 FROM org_restricted_users r
                LEFT JOIN users u ON u.clerk_user_id = r.clerk_user_id
                WHERE r.clerk_org_id = :org
                  AND (lower(btrim(r.email)) = candidate.email OR lower(btrim(u.email)) = candidate.email)
            ) AND (:explicit OR NOT EXISTS (
                SELECT 1 FROM pending_watch_list_grants p
                WHERE p.org_id = :org AND p.list_id = :lid
                  AND p.email_lower = candidate.email AND p.claimed_at IS NOT NULL
            ))
            ON CONFLICT (email_lower, org_id, list_id) WHERE claimed_at IS NULL
            DO UPDATE SET invited_by = excluded.invited_by, created_at = now()
            WHERE :explicit
        """),
        {"org": org, "emails": sorted(emails), "lid": list_id, "by": by, "explicit": explicit},
    )


async def cancel(db: AsyncSession, org: str, email: str, list_id: str | None = None) -> int:
    result = await db.execute(
        text("""
            DELETE FROM pending_watch_list_grants
            WHERE org_id = :org AND email_lower = :email AND claimed_at IS NULL
              AND (CAST(:lid AS text) IS NULL OR list_id = :lid)
        """),
        {"org": org, "email": email, "lid": list_id},
    )
    return result.rowcount


async def has_pending_grants(db: AsyncSession, org: str, email: str) -> bool:
    return bool(
        await db.scalar(
            text("""
                SELECT 1 FROM pending_watch_list_grants
                WHERE org_id = :org AND email_lower = :email AND claimed_at IS NULL
                LIMIT 1
            """),
            {"org": org, "email": email},
        )
    )


async def list_saved(
    db: AsyncSession, org: str, list_id: str, by: str, admin: bool, before: object, after: object
) -> None:
    if not admin:
        if leads(before) != leads(after):
            raise HTTPException(403, detail="Only an administrator can change list leads.")
        return
    saved = {address(p.get("email")) for p in leads(after)} - {""}
    await db.execute(
        text("""
            DELETE FROM pending_watch_list_grants
            WHERE org_id = :org AND list_id = :list AND claimed_at IS NULL
              AND NOT (email_lower = ANY(:saved))
        """),
        {"org": org, "list": list_id, "saved": sorted(saved)},
    )
    emails = {address(p.get("email")) for p in leads(after) if not p.get("uid")} - {""}
    if not emails or not await paid_org(org):
        return
    members, complete_roster = await org_roles.clerk_org_members(org)
    if not complete_roster:
        return
    emails -= {address(m.get("email")) for m in members}
    await queue(db, org, emails, list_id, by)


def session_email(claims: dict) -> str:
    """Only a verified address carried by the signed session can reveal invitations."""
    if claims.get("email_verified") is not True:
        return ""
    return address(claims.get("email") or claims.get("email_address"))


async def pending_invites(db: AsyncSession, claims: dict) -> list[dict]:
    uid = claims["sub"]
    active = active_org_id(claims)
    jwt_email = session_email(claims)
    if jwt_email:
        emails = [jwt_email]
    else:
        # Explicit email claim without email_verified=True is rejected fail-closed.
        if claims.get("email") or claims.get("email_address") or claims.get("email_verified") is False:
            return []
        # Fast indexed check: skip Clerk completely when no unclaimed grants exist
        # for any organization outside the caller's active workspace and memberships.
        has_unclaimed = await db.scalar(
            text("""
                SELECT 1 FROM pending_watch_list_grants p
                WHERE p.claimed_at IS NULL
                  AND p.org_id IS DISTINCT FROM :active
                  AND NOT EXISTS (
                    SELECT 1 FROM org_member_roles m WHERE m.org_id = p.org_id AND m.user_id = :uid
                  )
                LIMIT 1
            """),
            {"active": active, "uid": uid},
        )
        if not has_unclaimed:
            return []
        # Standard Clerk session JWTs omit email claims, and brand-new users may not
        # have a local users row yet (or may have been invited via a secondary
        # verified Clerk email). Resolve verified addresses directly from Clerk.
        try:
            user = await clerk_admin.clerk_user(uid)
        except (ClerkError, ClerkNotConfiguredError, httpx.HTTPError, TimeoutError, OSError):
            logger.warning("Could not read Clerk user while checking pending invites")
            return []
        verified = verified_addresses(user)
        if not verified:
            return []
        emails = sorted(verified)

    rows = (
        await db.execute(
            text("""
                SELECT DISTINCT p.org_id, coalesce(profile.name, t.name) AS org_name, p.list_id,
                       coalesce(nullif(g.label, ''), nullif(g.app_state #>> '{list,name}', ''),
                                p.list_id) AS list_name
                FROM pending_watch_list_grants p
                JOIN tenant_watch_groups g
                  ON g.tenant_key = 'org:' || p.org_id AND g.watchlist_id = p.list_id
                LEFT JOIN org_profiles profile ON profile.tenant_key = g.tenant_key
                LEFT JOIN tenants t ON t.clerk_org_id = p.org_id
                WHERE p.email_lower = ANY(:emails) AND p.claimed_at IS NULL
                  AND p.org_id IS DISTINCT FROM :active
                  AND NOT EXISTS (
                    SELECT 1 FROM org_member_roles m WHERE m.org_id = p.org_id AND m.user_id = :uid
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM org_restricted_users r
                    LEFT JOIN users u ON u.clerk_user_id = r.clerk_user_id
                    WHERE r.clerk_org_id = p.org_id
                      AND (r.clerk_user_id = :uid
                           OR lower(btrim(r.email)) = ANY(:emails)
                           OR lower(btrim(u.email)) = ANY(:emails)
                           OR lower(btrim(r.email)) = (
                               SELECT lower(btrim(email)) FROM users WHERE clerk_user_id = :uid
                           ))
                  )
                ORDER BY p.org_id, p.list_id
            """),
            {"emails": emails, "uid": uid, "active": active},
        )
    ).all()
    if not rows:
        return []

    grouped = {}
    for org, name, lid, label in rows:
        invite = grouped.setdefault(
            org, {"org_id": org, "org_name": name, "role": "team_leader", "lists": []}
        )
        invite["lists"].append({"id": lid, "name": label})
    return list(grouped.values())


async def assignments(db: AsyncSession, org: str, emails: set[str]) -> dict[str, dict[str, str]]:
    rows = await db.execute(
        text("""
            SELECT p.email_lower, p.list_id, p.invited_by FROM pending_watch_list_grants p
            JOIN tenant_watch_groups g
              ON g.tenant_key = 'org:' || p.org_id AND g.watchlist_id = p.list_id
            WHERE p.org_id = :org AND p.email_lower = ANY(:emails) AND p.claimed_at IS NULL
            ORDER BY p.email_lower, p.list_id FOR UPDATE OF p
        """),
        {"org": org, "emails": sorted(emails)},
    )
    result = {}
    for email, lid, by in rows:
        result.setdefault(email, {})[lid] = by
    return result


async def notice_leads(db: AsyncSession, org: str, lid: str, addresses: set[str]) -> set[str]:
    assigned = set(
        await db.scalars(
            text("""
            SELECT email_lower FROM pending_watch_list_grants
            WHERE org_id = :org AND list_id = :lid AND email_lower = ANY(:emails)
              AND claimed_at IS NULL
        """),
            {"emails": sorted(addresses), "org": org, "lid": lid},
        )
    )
    return assigned if assigned and await paid_org(org) else set()


async def scope_new_viewer(db: AsyncSession, org: str, uid: str, by: str) -> None:
    await db.execute(
        text("""
            INSERT INTO org_member_list_scope (org_id, user_id, scoped, updated_by)
            VALUES (:org, :uid, true, :by) ON CONFLICT DO NOTHING
        """),
        {"org": org, "uid": uid, "by": by},
    )


async def complete(
    db: AsyncSession,
    org: str,
    email: str,
    uid: str,
    name: str | None,
    lists: dict[str, str | None],
    actor: str,
    *,
    viewer: bool,
    action: str,
    new_member: bool = False,
) -> None:
    """Finish a verified assignment under the organization's list lock."""
    params = {"org": org, "uid": uid, "email": email, "by": actor}
    rows = [{**params, "lid": lid, "by": by or actor} for lid, by in lists.items()]
    if viewer:
        viewer = bool(
            await db.scalar(
                text("""
                    INSERT INTO org_member_roles (org_id, user_id, email, role, updated_by)
                    VALUES (:org, :uid, :email, 'team_leader', :by)
                    ON CONFLICT (org_id, user_id) DO UPDATE SET
                        role = 'team_leader', email = excluded.email, updated_by = :by, updated_at = greatest(org_member_roles.updated_at, now())
                    WHERE :new_member OR org_member_roles.role IN ('viewer', 'team_leader')
                    RETURNING true
                """),
                {**params, "new_member": new_member},
            )
        )
    if viewer:
        org_roles.forget_member(org, uid)
        if new_member:
            await scope_new_viewer(db, org, uid, actor)
    await db.execute(
        text("""
            INSERT INTO watch_list_viewer_grants (org_id, user_id, list_id, granted_by)
            VALUES (:org, :uid, :lid, :by) ON CONFLICT DO NOTHING
        """),
        rows,
    )
    for lid in lists:
        group = await db.get(TenantWatchGroup, (f"org:{org}", lid), with_for_update=True)
        # An older client may have saved an opaque document here. Never
        # discard it to create a lead array.
        state = group.app_state if group.app_state is not None else {}
        if not isinstance(state, dict):
            continue
        info = state.get("list", {})
        if not isinstance(info, dict):
            continue
        entries = info.get("leads", [])
        if not isinstance(entries, list):
            continue
        entries = list(entries)
        found = False
        for i, lead in enumerate(entries):
            if isinstance(lead, dict) and address(lead.get("email")) == email:
                entries[i] = {**lead, "uid": uid, "name": name or lead.get("name") or email}
                found = True
        if not found:
            entries.append({"email": email, "uid": uid, "name": name or email})
        group.app_state = {**state, "list": {**info, "leads": entries}}
        group.updated_at = text("now()")
    await db.execute(
        text("""
            UPDATE pending_watch_list_grants SET claimed_at = now(), claimed_user_id = :uid
            WHERE org_id = :org AND email_lower = :email AND list_id = :lid AND claimed_at IS NULL
        """),
        rows,
    )
    await org_audit.record(
        db,
        f"org:{org}",
        actor,
        action,
        object_type="member",
        object_id=uid,
        detail={"lists": sorted(lists), "team_leader": viewer},
    )


async def roster(org: str) -> list[dict]:
    members, complete = await org_roles.clerk_org_members(org)
    if not complete:
        raise ClerkError("list members", 502, ["incomplete_roster"])
    return members


def full(org: dict, members: list, pending: list) -> bool:
    cap = org.get("max_allowed_memberships")
    if type(cap) is not int or cap < 0:
        raise ClerkError("organization seat limit", 502, ["invalid_limit"])
    return cap > 0 and len(members) + len(pending) >= cap


def invitations_for(pending: list[dict], email: str) -> list[dict]:
    return [inv for inv in pending if address(inv.get("email")) == email]


async def revoke_matching(
    org: str,
    email: str,
    by: str,
    pending: list[dict] | None = None,
    *,
    roles: tuple[str, ...] | None = None,
) -> int:
    try:
        if pending is None:
            pending = await clerk_admin.clerk_org_invitations(org)
    except (ClerkError, ClerkNotConfiguredError, httpx.HTTPError, TimeoutError, OSError):
        logger.warning("Could not list pending lead invitations for revocation")
        return 0
    revoked = 0
    for invite in invitations_for(pending, email):
        if roles is not None and invite.get("role") not in roles:
            continue
        invite_id = invite.get("id")
        if not invite_id:
            continue
        try:
            await clerk_admin.clerk_revoke_org_invitation(org, invite_id, by)
            revoked += 1
        except ClerkError as exc:
            if exc.status in (400, 404, 409, 422):
                continue
            logger.warning("Could not revoke redundant lead invitation")
        except (ClerkNotConfiguredError, httpx.HTTPError, TimeoutError, OSError):
            logger.warning("Could not revoke redundant lead invitation")
    return revoked


async def respond(db: AsyncSession, org: str, claims: dict, *, accept: bool) -> dict:
    uid = claims["sub"]
    user = await clerk_admin.clerk_user(uid)
    verified = verified_addresses(user)
    if not verified:
        raise HTTPException(403, detail="unverified_email")
    await lock_owner_groups(db, f"org:{org}")
    matches = await assignments(db, org, verified)
    if not matches:
        raise HTTPException(404, detail="no_pending_invite")
    email = session_email(claims)
    if email not in matches:
        email = next(iter(matches))
    lists = matches[email]
    inviter = next(iter(lists.values()))
    if not accept:
        await cancel(db, org, email)
        await db.commit()
        await revoke_matching(org, email, inviter)
        return {"status": "declined", "org_id": org}

    if not await paid_org(org):
        raise HTTPException(403, detail="paid_org_required")
    if await restricted(db, org, email, uid, verified=verified):
        raise HTTPException(403, detail="restricted_user")
    members = await roster(org)
    member = next((m for m in members if m["user_id"] == uid), None)
    info = await clerk_admin.clerk_organization(org)
    pending = None
    if not member:
        pending = await clerk_admin.clerk_org_invitations(org)
        # The invitation being redeemed already reserves this seat.
        others = [i for i in pending if address(i.get("email")) != email]
        if full(info, members, others):
            raise HTTPException(409, detail="seat_limit_reached")
    await complete(
        db,
        org,
        email,
        uid,
        name_of(user),
        lists,
        uid,
        viewer=not member or member["role"] in TEAM_LEADER_STORED,
        action="lead.accepted",
        new_member=member is None,
    )
    await db.flush()
    if not member:
        try:
            await clerk_admin.clerk_add_leader(org, uid)
        except (ClerkError, ClerkNotConfiguredError):
            await db.rollback()
            raise
    await db.commit()
    await revoke_matching(org, email, inviter, pending)
    return {
        "status": "accepted",
        "org_id": org,
        "org_name": info.get("name"),
        "role": "team_leader",
        "lists": sorted(lists),
        "refresh_session": True,
    }


async def claim_membership(
    db: AsyncSession, org: str, uid: str, data: dict, *, new_viewer: bool
) -> None:
    email = address((data.get("public_user_data") or {}).get("identifier"))
    if await org_roles.read_app_role(db, org, uid) not in TEAM_LEADER_STORED:
        return
    lists = (await assignments(db, org, {email})).get(email) if email else None
    # Even if the grant was cancelled, a fresh lead invitation must never
    # give read-all access. Replays preserve existing viewer permissions.
    if new_viewer and (lists or data["public_metadata"].get("sg_role") == "team_leader"):
        await scope_new_viewer(db, org, uid, "clerk")
    if not lists or await restricted(db, org, email, uid) or not await paid_org(org):
        return
    user = await clerk_admin.clerk_user(uid)
    verified = verified_addresses(user)
    if email in verified and not await restricted(db, org, email, uid, verified=verified):
        await complete(
            db,
            org,
            email,
            uid,
            name_of(user),
            lists,
            "clerk",
            viewer=True,
            action="lead.invitation_claimed",
        )
