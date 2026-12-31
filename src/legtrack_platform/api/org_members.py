"""Organization member admin: who is in the organization, who is invited, and
everyone else its alerts and review links reach.

    POST   /api/org/lists/{list_id}/leads/provision    grant a member access or invite an address
    DELETE /api/org/lists/{list_id}/leads/{email}      cancel a pending assignment
    POST   /api/me/pending-invites/{org_id}/accept     join and claim assigned lists
    POST   /api/me/pending-invites/{org_id}/decline    discard assigned lists
    GET    /api/org/invitations                         pending invitations (admin)
    POST   /api/org/invitations                         invite an address (admin)
    POST   /api/org/invitations/{id}/revoke             revoke an invitation (admin)
    POST   /api/org/invitations/{id}/resend             revoke and re-send an invitation (admin)
    PATCH  /api/org/members/{user_id}/role              change a member's role (admin)
    DELETE /api/org/members/{user_id}                   remove a member (admin)
    POST   /api/org/members/{user_id}/signin-link       email a one-time sign-in link (admin)
    GET    /api/org/access-roster                       everyone touching the account (member)

Admin actions use the active organization. A personal workspace gets 403
org_required. Membership and invitations live in Clerk (clerk_admin.py); the
rest is read from the existing tables. No response is cached.

Guards:
- An organization keeps at least one admin: demoting or removing the last one
  is refused with 409 last_admin. The count comes from Clerk's member list,
  and the route refuses (503) when Clerk cannot give the whole list.
- An admin cannot change, remove or sign in as someone who outranks them (an
  owner).
- A sign-in link goes only to an active member of this organization (404
  otherwise), and never to a person who also belongs to another organization:
  the link signs into the whole account, and so into every organization on it.
  Prior personal accounts and people who claimed lead grants are ineligible.
  The link opens the member's personal workspace too, so it is emailed to
  their own verified address and never returned to the admin who asked. The
  token is never logged, stored or written to the audit log. The email goes
  through org_mail's send path with every gate on it; 409 when it was not sent.

Viewer. Clerk's custom roles need a paid add-on (production answers 402), so
a viewer is invited and stored in Clerk as the built-in `org:member` with
public_metadata `{"sg_role": "viewer"}`, and every role change made here is
also kept in org_member_roles. The roster reads a member as viewer when either
says so (org_roles.effective_role).

Every change writes one audit event in the same transaction as the local
cleanup, after Clerk accepted it. Clerk's webhook later logs the same change
with actor `clerk`.

The access roster shows the caller's organization only:
- members: Clerk's member list with each person's alert channels (their own
  account email switch, suppression, the workspace email list, per-list
  levels and the evening digest). Another member's channels are admin-only.
- invitations: pending invitations, for admins only ([] for anyone else).
- alert_recipients: addresses that are not members but get this workspace's
  alerts, from tenant_watch_settings.notify_emails and the people added to a
  list's amendment alerts (org_alert_routing), with what targets them.
- guest_reviewers: outside addresses holding at least one open review link
  sent from this workspace (review_recipients), with their open bill count
  and the state of their latest link.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import calendar_push as cal_push
from .. import clerk_admin, lead_provisioning, org_audit, rate_limits
from ..account_purge import remove_org_member
from ..auth import get_clerk_claims
from ..clerk_admin import ClerkError, ClerkNotConfiguredError
from ..config import get_settings
from ..db import get_session
from ..email_links import normalize_email
from ..org_mail import templates
from ..org_mail.send import Message, deliver
from ..org_mail.send import mode as mail_mode
from ..org_roles import (
    RANK,
    Workspace,
    clerk_org_members,
    clerk_org_name,
    forget_member,
    overlay_app_roles,
    read_app_role,
    workspace_for,
)
from ..team_roles import caller_bills, tier
from ..watch_list_scope import (
    allows,
    list_not_found,
    lock_owner_groups,
    scope_allowed,
    visible_lists,
)

logger = logging.getLogger(__name__)

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]

NO_STORE = {"Cache-Control": "private, no-store"}
LAST_ADMIN = "An organization must keep at least one admin."
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")
CLERK_ID = r"^[A-Za-z0-9_]{1,80}$"
ROSTER_MAX = 500


def _no_store(response: Response) -> None:
    response.headers.update(NO_STORE)


router = APIRouter(tags=["org-members"], dependencies=[Depends(_no_store)])

UserId = Annotated[str, Path(pattern=CLERK_ID)]
InvitationId = Annotated[str, Path(pattern=CLERK_ID)]


def _err(code: int, key: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=code, detail={"code": key, "message": message}, headers=NO_STORE
    )


async def _org(claims: Claims) -> Workspace:
    ws = await workspace_for(claims)
    if not ws.is_org:
        raise _err(403, "org_required", "Members belong to an organization.")
    return ws


async def _admin(claims: Claims) -> Workspace:
    ws = await _org(claims)
    ws.require("admin")
    return ws


Member = Annotated[Workspace, Depends(_org)]
Admin = Annotated[Workspace, Depends(_admin)]


def _clerk_http(e: Exception) -> HTTPException:
    """A Clerk failure as the app sees it: codes only, never Clerk's message."""
    if not isinstance(e, ClerkError):
        return _err(503, "clerk_not_configured", "Member management is not configured.")
    if e.status == 404:
        return _err(404, "not_found", "Clerk has no such record in this organization.")
    if e.status == 402:
        return HTTPException(
            status_code=422,
            detail={"code": "role_unavailable",
                    "message": "That role needs a Clerk feature this organization does not have.",
                    "clerk_codes": e.codes},
            headers=NO_STORE,
        )
    if e.status in (400, 409, 422):
        return HTTPException(
            status_code=422 if e.status != 409 else 409,
            detail={"code": "clerk_rejected", "message": "Clerk refused the change.",
                    "clerk_codes": e.codes},
            headers=NO_STORE,
        )
    return _err(502, "clerk_unavailable", "Clerk did not answer. Try again.")


# Clerk's refusals of an invitation, as an admin can act on them: (status, code, message).
# The invite body's email and role are checked here first, so a bad form value
# from Clerk means the role key is not set up in Clerk for this organization.
_INVITE_REFUSALS: tuple[tuple[frozenset[str], int, str, str], ...] = (
    (frozenset({"already_a_member_in_organization", "already_a_member"}),
     409, "already_member", "That person is already a member of this organization."),
    (frozenset({"duplicate_record", "organization_invitation_already_pending",
                "invitation_already_pending"}),
     409, "invitation_exists", "An invitation for that email is already pending."),
    (frozenset({"organization_domain_blocked", "organization_domain_mismatch",
                "organization_domain_restricted"}),
     422, "domain_blocked", "Clerk blocked that email domain for this organization."),
    (frozenset({"role_not_found", "organization_role_not_found", "form_param_value_invalid",
                "unsupported_features", "feature_not_enabled"}),
     422, "role_unavailable", "That role is not enabled in Clerk for this organization."),
)


def _invite_http(e: Exception) -> HTTPException:
    """An invitation Clerk refused, with a message the admin can act on."""
    if isinstance(e, ClerkError) and e.status in (400, 402, 403, 409, 422):
        codes = set(e.codes)
        for known, code, key, message in _INVITE_REFUSALS:
            if codes & known:
                return HTTPException(
                    status_code=code,
                    detail={"code": key, "message": message, "clerk_codes": e.codes},
                    headers=NO_STORE,
                )
    return _clerk_http(e)


async def _members(ws: Workspace, db: AsyncSession) -> list[dict]:
    """Clerk's whole member list, or 503: a guard cannot count a partial list."""
    if not get_settings().clerk_secret_key:
        raise _clerk_http(ClerkNotConfiguredError())
    members, known = await clerk_org_members(ws.org_id or "")
    if not known:
        raise _err(503, "clerk_unavailable", "Clerk did not return the whole member list.")
    return await overlay_app_roles(db, ws.org_id or "", members)


async def save_app_role(
    db: AsyncSession, org_id: str, user_id: str, email: str | None, role: str, by: str
) -> None:
    """Keep the app-level role (org_member_roles). Owner is never stored.
    'team_leader' is stored as asked; it reads as the viewer rank."""
    if role not in ("viewer", "editor", "admin", "team_leader"):
        return
    await db.execute(
        text(
            """
            INSERT INTO org_member_roles (org_id, user_id, email, role, updated_by, updated_at)
            VALUES (:o, :u, :e, :r, :by, now())
            ON CONFLICT (org_id, user_id) DO UPDATE
               SET role = EXCLUDED.role, email = coalesce(EXCLUDED.email, org_member_roles.email),
                   updated_by = EXCLUDED.updated_by, updated_at = now()
            """
        ),
        {"o": org_id, "u": user_id, "e": normalize_email(email) if email else None,
         "r": role, "by": by},
    )


def _find(members: list[dict], user_id: str) -> dict:
    for m in members:
        if m["user_id"] == user_id:
            return m
    raise _err(404, "not_member", "That person is not a member of this organization.")


def _not_outranked(ws: Workspace, target: dict) -> None:
    if RANK.get(target["role"], 0) > RANK[ws.role]:
        raise _err(403, "outranked", "That member's role is above yours.")


def _is_admin(role: str) -> bool:
    return RANK.get(role, 0) >= RANK["admin"]


def _last_admin() -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content={"code": "last_admin", "detail": LAST_ADMIN},
        headers=NO_STORE,
    )


async def _audit(
    db: AsyncSession, ws: Workspace, action: str, object_type: str, object_id: str,
    detail: dict,
) -> None:
    await org_audit.record(
        db, ws.tenant_key, ws.user_id, action, role=ws.role,
        object_type=object_type, object_id=object_id, detail=detail,
    )


# ---------------------------------------------------------------------------
# Invitations
# ---------------------------------------------------------------------------


class LeadIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = normalize_email(v)
        if not _EMAIL_RE.match(v):
            raise ValueError("not an email address")
        return v


class InviteIn(LeadIn):
    # team_leader is the viewer rank (team_roles.py); Clerk holds it as viewer.
    role: Literal["admin", "editor", "member", "viewer", "team_leader"] = "editor"


@router.get("/org/invitations")
async def list_invitations(ws: Admin) -> dict:
    try:
        return {"invitations": await clerk_admin.clerk_org_invitations(ws.org_id or "")}
    except (ClerkNotConfiguredError, ClerkError) as e:
        raise _clerk_http(e) from e


_ROLE_LABEL = {"admin": "an admin", "editor": "an editor", "viewer": "a team leader"}


async def _send_invitation(
    db: AsyncSession, ws: Workspace, email: str, role: str
) -> tuple[dict, str]:
    """Invite `email` as `role` (a Clerk-side role: admin, editor or viewer).

    With ORG_MAIL_MEMBER_INVITES on and organization mail live, the invitation
    is StateGov's own email (templates.member_invite_email); otherwise, or when
    that email is not sent for any reason, it is Clerk's. Returns the
    invitation and who emailed it: "stategov" or "clerk". Clerk errors raise."""
    s = get_settings()
    org = ws.org_id or ""
    redirect = s.onboarding_invite_redirect_url
    if not (s.org_mail_member_invites and mail_mode() == "live"):
        return await clerk_admin.clerk_invite_org_member(org, email, role, ws.user_id, redirect), "clerk"
    inv, url = await clerk_admin.clerk_invite_org_member_quiet(org, email, role, ws.user_id, redirect)
    st = "no_link"
    if url:
        try:
            org_name = await clerk_org_name(org)
            members, _known = await clerk_org_members(org)
            me = next((m for m in members if m.get("user_id") == ws.user_id), None)
            admin_name = (me or {}).get("name")
            r = templates.member_invite_email(
                to=email, admin_name=admin_name, org_name=org_name,
                role_label=_ROLE_LABEL.get(role, "a member"), link=url,
            )
            st = await deliver(
                db,
                Message(
                    kind="member_invite",
                    dedupe_key=f"member_invite:{org}:{inv.get('id') or uuid.uuid4().hex}",
                    to=email,
                    subject=r.subject,
                    html=r.html,
                    text=r.text,
                    owner_key=ws.tenant_key,
                    org_id=org,
                    org_name=org_name,
                    meta={"invitation_id": inv.get("id"), "role": role, "by": ws.user_id},
                ),
            )
        except Exception:
            logger.exception("member invitation email failed; falling back to Clerk's")
            st = "failed"
    if st == "sent":
        return inv, "stategov"
    # Not sent (held, dry run, suppressed, failed): Clerk sends it instead.
    logger.info("member invitation not sent by StateGov (%s); Clerk sends it", st)
    if inv.get("id"):
        try:
            await clerk_admin.clerk_revoke_org_invitation(org, inv["id"], ws.user_id)
        except ClerkError as e:
            if e.status not in (400, 404, 409, 422):
                raise
    return await clerk_admin.clerk_invite_org_member(org, email, role, ws.user_id, redirect), "clerk"


@router.post("/org/lists/{list_id}/leads/provision")
async def provision_lead(list_id: str, body: LeadIn, ws: Admin, db: DbSession) -> dict:
    org, email = ws.org_id or "", body.email
    result = {"email": email, "list_id": list_id, "user_id": None, "name": None}
    if await lead_provisioning.restricted(db, org, email):
        return {**result, "status": "restricted_user"}
    if not await lead_provisioning.paid_org(org):
        return {**result, "status": "paid_org_required"}
    await lock_owner_groups(db, ws.tenant_key)
    if not await db.scalar(text(
        "SELECT 1 FROM tenant_watch_groups WHERE tenant_key = :tk AND watchlist_id = :lid"
    ), {"tk": ws.tenant_key, "lid": list_id}):
        raise list_not_found()
    try:
        outcome = await _provision_or_invite(db, ws, org, email, list_id, result)
    except (ClerkError, ClerkNotConfiguredError) as exc:
        error = _invite_http(exc)
        if error.detail["code"] == "invitation_exists":
            outcome = "already_invited"
        elif isinstance(exc, ClerkError) and set(exc.codes) & {
            "organization_max_memberships_exceeded", "organization_membership_limit_exceeded",
            "organization_max_allowed_memberships_exceeded",
        }:
            await db.rollback()
            return {**result, "status": "seat_limit_reached"}
        else:
            raise error from exc
    await db.commit()
    return {**result, "status": outcome}


async def _provision_or_invite(
    db: AsyncSession, ws: Workspace, org: str, email: str, list_id: str, result: dict,
) -> str:
    members = await lead_provisioning.roster(org)
    for member in members:
        if lead_provisioning.address(member.get("email")) != email:
            continue
        uid = member["user_id"]
        verified = lead_provisioning.verified_addresses(await clerk_admin.clerk_user(uid))
        if email not in verified:
            continue
        if await lead_provisioning.restricted(db, org, email, uid, verified=verified):
            return "restricted_user"
        await lead_provisioning.complete(
            db, org, email, uid, member["name"], {list_id: ws.user_id}, ws.user_id,
            viewer=member["role"] == "viewer", action="lead.already_member",
        )
        result.update(user_id=uid, name=member["name"])
        return "already_member"

    pending = await clerk_admin.clerk_org_invitations(org)
    existing = lead_provisioning.invitations_for(pending, email)
    info = await clerk_admin.clerk_organization(org)
    if not existing and lead_provisioning.full(info, members, pending):
        return "seat_limit_reached"
    if await lead_provisioning.restricted(db, org, email):
        return "restricted_user"
    if info.get("name"):
        await db.execute(text("""
            INSERT INTO org_profiles (tenant_key, name) VALUES (:tk, :name)
            ON CONFLICT (tenant_key) DO UPDATE SET name = excluded.name, updated_at = now()
            WHERE org_profiles.name IS DISTINCT FROM excluded.name
        """), {"tk": ws.tenant_key, "name": info["name"]})
    await lead_provisioning.queue(db, org, {email}, list_id, ws.user_id, explicit=True)
    if existing:
        return "already_invited"
    inv = await clerk_admin.clerk_invite_org_member(
        org, email, "team_leader", ws.user_id, "https://app.stategov.io/signin.html"
    )
    await _audit(db, ws, "invitation.created", "invitation", inv.get("id") or "",
                 {"list_id": list_id, "role": "team_leader", "emailed_by": "clerk"})
    return "invited"


@router.delete("/org/lists/{list_id}/leads/{email}")
async def cancel_lead(list_id: str, email: str, ws: Admin, db: DbSession) -> dict:
    org = ws.org_id or ""
    normalized = normalize_email(email)
    await lock_owner_groups(db, ws.tenant_key)
    deleted = await lead_provisioning.cancel(db, org, normalized, list_id)
    remaining = (
        await lead_provisioning.has_pending_grants(db, org, normalized)
        if deleted
        else True
    )
    await db.commit()
    if deleted and not remaining:
        await lead_provisioning.revoke_matching(
            org, normalized, ws.user_id, roles=lead_provisioning.TEAM_LEADER_STORED
        )
    return {"ok": True, "deleted": deleted}


@router.post("/me/pending-invites/{org_id}/accept")
async def accept_lead_invite(org_id: Annotated[str, Path(pattern=CLERK_ID)], claims: Claims, db: DbSession) -> dict:
    try:
        return await lead_provisioning.respond(db, org_id, claims, accept=True)
    except (ClerkNotConfiguredError, ClerkError) as exc:
        raise _clerk_http(exc) from exc


@router.post("/me/pending-invites/{org_id}/decline")
async def decline_lead_invite(org_id: Annotated[str, Path(pattern=CLERK_ID)], claims: Claims, db: DbSession) -> dict:
    try:
        return await lead_provisioning.respond(db, org_id, claims, accept=False)
    except (ClerkNotConfiguredError, ClerkError) as exc:
        raise _clerk_http(exc) from exc


@router.post("/org/invitations", status_code=status.HTTP_201_CREATED)
async def create_invitation(body: InviteIn, ws: Admin, db: DbSession) -> dict:
    role = {"member": "editor", "team_leader": "viewer"}.get(body.role, body.role)
    try:
        inv, by = await _send_invitation(db, ws, body.email, role)
    except (ClerkNotConfiguredError, ClerkError) as e:
        raise _invite_http(e) from e
    await _audit(db, ws, "invitation.created", "invitation", inv.get("id") or "",
                 {"email": body.email, "role": role, "emailed_by": by})
    await db.commit()
    return inv


INVITATION_GONE = "That invitation is already revoked or accepted."


def _revoke_http(e: Exception) -> HTTPException:
    """A revoke Clerk refused because the invitation is no longer pending, as the
    app can act on it: 404 invitation_not_found or 409 already_revoked, so the
    app drops the row instead of showing an opaque failure."""
    if isinstance(e, ClerkError):
        if e.status == 404:
            return _err(404, "invitation_not_found", INVITATION_GONE)
        if e.status in (400, 409, 422):
            return HTTPException(
                status_code=409,
                detail={"code": "already_revoked", "message": INVITATION_GONE,
                        "clerk_codes": e.codes},
                headers=NO_STORE,
            )
    return _clerk_http(e)


@router.post("/org/invitations/{invitation_id}/revoke")
async def revoke_invitation(invitation_id: InvitationId, ws: Admin, db: DbSession) -> dict:
    await lock_owner_groups(db, ws.tenant_key)
    try:
        inv = await clerk_admin.clerk_revoke_org_invitation(
            ws.org_id or "", invitation_id, ws.user_id
        )
    except (ClerkNotConfiguredError, ClerkError) as e:
        raise _revoke_http(e) from e
    if email := lead_provisioning.address(inv.get("email")):
        await lead_provisioning.cancel(db, ws.org_id or "", email)
    await _audit(db, ws, "invitation.revoked", "invitation", invitation_id,
                 {"email": inv.get("email"), "role": inv.get("role")})
    await db.commit()
    return {"ok": True, "id": invitation_id}


@router.post("/org/invitations/{invitation_id}/resend")
async def resend_invitation(invitation_id: InvitationId, ws: Admin, db: DbSession) -> dict:
    """Revoke a pending invitation and send a new one to the same address and role.

    Clerk refuses a second pending invitation for one address, so the old one
    is revoked first; one that is already revoked is fine. If Clerk then
    refuses the new one, the old one stays revoked and the refusal is returned.
    """
    org = ws.org_id or ""
    try:
        pending = await clerk_admin.clerk_org_invitations(org)
    except (ClerkNotConfiguredError, ClerkError) as e:
        raise _clerk_http(e) from e
    old = next((i for i in pending if i.get("id") == invitation_id), None)
    if old is None or not old.get("email"):
        raise _err(404, "invitation_not_found", INVITATION_GONE)
    role = old.get("role") or "viewer"
    if role not in clerk_admin.ASSIGNABLE:
        raise _err(422, "role_unavailable", "That invitation's role cannot be sent from here.")
    try:
        await clerk_admin.clerk_revoke_org_invitation(org, invitation_id, ws.user_id)
    except ClerkError as e:
        if e.status not in (400, 404, 409, 422):
            raise _clerk_http(e) from e
    except ClerkNotConfiguredError as e:
        raise _clerk_http(e) from e
    try:
        inv, by = await _send_invitation(db, ws, old["email"], role)
    except (ClerkNotConfiguredError, ClerkError) as e:
        raise _invite_http(e) from e
    await _audit(db, ws, "invitation.resent", "invitation", inv.get("id") or "",
                 {"email": old["email"], "role": role, "previous_id": invitation_id,
                  "emailed_by": by})
    await db.commit()
    return inv


# ---------------------------------------------------------------------------
# Members
# ---------------------------------------------------------------------------


class RoleIn(BaseModel):
    role: Literal["admin", "editor", "member", "viewer", "team_leader"]


@router.patch("/org/members/{user_id}/role", response_model=None)
async def change_role(
    user_id: UserId, body: RoleIn, ws: Admin, db: DbSession
) -> dict | JSONResponse:
    new = {"member": "editor", "team_leader": "viewer"}.get(body.role, body.role)
    # What org_member_roles keeps: the tier the admin picked.
    stored_as = "team_leader" if body.role == "team_leader" else new
    members = await _members(ws, db)
    target = _find(members, user_id)
    _not_outranked(ws, target)
    old = target["role"]
    if old == new:
        # Clerk already holds the role. A change whose Clerk write landed but
        # whose database commit failed leaves org_member_roles behind (an
        # editor row for someone Clerk marks viewer, read as editor), so the
        # retry still brings the stored role into step.
        stored = await read_app_role(db, ws.org_id or "", user_id)
        if new in ("viewer", "editor", "admin") and stored != stored_as:
            await save_app_role(db, ws.org_id or "", user_id, target.get("email"), stored_as, ws.user_id)
            forget_member(ws.org_id or "", user_id)
            await _audit(db, ws, "member.role_changed", "member", user_id,
                         {"from": stored, "to": stored_as, "reconciled": True})
            await db.commit()
        return target
    admins = sum(1 for m in members if _is_admin(m["role"]))
    if _is_admin(old) and not _is_admin(new) and admins <= 1:
        return _last_admin()
    try:
        updated = await clerk_admin.clerk_update_org_member_role(
            ws.org_id or "", user_id, new, was_viewer=old == "viewer"
        )
    except (ClerkNotConfiguredError, ClerkError) as e:
        raise _clerk_http(e) from e
    await save_app_role(db, ws.org_id or "", user_id, target.get("email"), stored_as, ws.user_id)
    forget_member(ws.org_id or "", user_id)
    await _audit(db, ws, "member.role_changed", "member", user_id, {"from": old, "to": stored_as})
    await db.commit()
    return {**target, **{k: v for k, v in updated.items() if v is not None}, "role": new}


@router.delete("/org/members/{user_id}", response_model=None)
async def remove_member(
    user_id: UserId, ws: Admin, db: DbSession, background_tasks: BackgroundTasks
) -> dict | JSONResponse:
    members = await _members(ws, db)
    target = _find(members, user_id)
    _not_outranked(ws, target)
    admins = sum(1 for m in members if _is_admin(m["role"]))
    if _is_admin(target["role"]) and admins <= 1:
        return _last_admin()
    try:
        await clerk_admin.clerk_remove_org_member(ws.org_id or "", user_id)
    except (ClerkNotConfiguredError, ClerkError) as e:
        raise _clerk_http(e) from e
    forget_member(ws.org_id or "", user_id)
    # The same cleanup Clerk's membership-deleted webhook runs; it is idempotent.
    lists = await remove_org_member(db, ws.org_id or "", user_id, address=target.get("email"))
    await _audit(db, ws, "member.removed", "member", user_id,
                 {"role": target["role"], **({"address_removed": lists} if lists else {})})
    await db.commit()
    background_tasks.add_task(cal_push.sync_clerk_user_if_enabled, user_id)
    return {"ok": True, "user_id": user_id}


def _signin_url(token: str) -> str:
    base = get_settings().org_member_signin_url
    return f"{base}{'&' if '?' in base else '?'}__clerk_ticket={quote(token, safe='')}"


@router.post("/org/members/{user_id}/signin-link")
async def signin_link(user_id: UserId, ws: Admin, db: DbSession) -> dict:
    members = await _members(ws, db)
    target = _find(members, user_id)
    _not_outranked(ws, target)
    forbidden = HTTPException(403, detail="preexisting_account_signin_link_forbidden", headers=NO_STORE)
    # If Clerk already lists the new member, wait for the accepting transaction
    # to publish its claim before deciding whether a ticket can be issued.
    await lock_owner_groups(db, ws.tenant_key)
    if await db.scalar(text(
        "SELECT 1 FROM pending_watch_list_grants WHERE claimed_user_id = :uid LIMIT 1"
    ), {"uid": user_id}):
        raise forbidden
    await db.commit()
    try:
        memberships = await clerk_admin.clerk_user_memberships(user_id)
        if memberships.keys() - {ws.org_id}:
            raise _err(
                409, "other_organizations",
                "This person also belongs to another organization, so a sign-in link "
                "from here is not allowed.",
            )
        user = await clerk_admin.clerk_user(user_id)
        created = user.get("created_at")
        joined = memberships.get(ws.org_id, {}).get("created_at")
        # Clerk timestamps are milliseconds. Missing evidence cannot authorize a ticket.
        if (type(created) is not int or type(joined) is not int
                or min(created, joined) <= 0 or joined - created > 600_000):
            raise forbidden
        email = lead_provisioning.address(target.get("email"))
        if not email or email not in lead_provisioning.verified_addresses(user):
            raise _err(409, "no_verified_email", "That person has no verified email address.")
        rate_limits.hit(("signin-link", f"{ws.org_id}:{user_id}"), 3600, 5)
        ttl = clerk_admin.SIGN_IN_TOKEN_TTL_S
        minted = await clerk_admin.clerk_create_sign_in_token(user_id, ttl)
    except (ClerkNotConfiguredError, ClerkError) as e:
        raise _clerk_http(e) from e
    org_name = await clerk_org_name(ws.org_id or "")
    admin = next((m for m in members if m["user_id"] == ws.user_id), None)
    r = templates.signin_link_email(
        to=email,
        first_name=(target.get("name") or "").split(" ")[0] or None,
        admin_name=(admin or {}).get("name"),
        org_name=org_name,
        link=_signin_url(minted["token"]),
        minutes=ttl // 60,
    )
    mail_status = await deliver(
        db,
        Message(
            kind="member_signin_link",
            dedupe_key=f"member_signin_link:{ws.org_id}:{user_id}:{uuid.uuid4().hex}",
            to=email,
            subject=r.subject,
            html=r.html,
            text=r.text,
            owner_key=ws.tenant_key,
            org_id=ws.org_id,
            org_name=org_name,
            meta={"user_id": user_id, "by": ws.user_id},
        ),
    )
    emailed = mail_status == "sent"
    await _audit(
        db, ws, "member.signin_link_sent", "member", user_id,
        {"emailed": emailed, "mail_status": mail_status, "expires_in_seconds": ttl,
         "sign_in_token_id": minted.get("id")},
    )
    await db.commit()
    if not emailed:
        raise _err(409, "signin_link_not_sent", "The sign-in link could not be emailed.")
    return {
        "ok": True,
        "user_id": user_id,
        "email": email,
        "expires_in_seconds": ttl,
        "emailed": True,
        "mail_status": mail_status,
    }


# ---------------------------------------------------------------------------
# The access roster
# ---------------------------------------------------------------------------


def _jlist(v: Any) -> list:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return []
    return v if isinstance(v, list) else []


async def _rows(db: AsyncSession, sql: str, params: dict) -> list[dict]:
    return [dict(r) for r in (await db.execute(text(sql), params)).mappings().all()]


async def _suppressed(db: AsyncSession, emails: set[str]) -> set[str]:
    if not emails:
        return set()
    rows = await db.execute(
        text("SELECT lower(email) FROM email_suppressions WHERE lower(email) = ANY(:e)"),
        {"e": sorted(emails)},
    )
    return {r[0] for r in rows}


async def _channels(
    db: AsyncSession, ws: Workspace, members: list[dict], settings: dict | None
) -> dict[str, dict]:
    ids = [m["user_id"] for m in members]
    users = {
        r["clerk_user_id"]: r
        for r in await _rows(
            db,
            "SELECT clerk_user_id, email, email_enabled FROM users WHERE clerk_user_id = ANY(:ids)",
            {"ids": ids},
        )
    }
    levels: dict[str, dict[str, str]] = {}
    for r in await _rows(
        db, "SELECT list_id, person_key, level FROM org_alert_levels WHERE tenant_key = :tk",
        {"tk": ws.tenant_key},
    ):
        levels.setdefault(r["person_key"], {})[r["list_id"]] = r["level"]
    digest = {
        r["clerk_user_id"]: bool(r["enabled"])
        for r in await _rows(
            db, "SELECT clerk_user_id, enabled FROM org_digest_prefs WHERE tenant_key = :tk",
            {"tk": ws.tenant_key},
        )
    }
    fanout = set(_jlist((settings or {}).get("notify_clerk_user_ids")))
    addr = {
        m["user_id"]: normalize_email((users.get(m["user_id"]) or {}).get("email") or m.get("email") or "")
        for m in members
    }
    suppressed = await _suppressed(db, {a for a in addr.values() if a})
    out: dict[str, dict] = {}
    for uid in ids:
        u = users.get(uid)
        enabled = bool(u["email_enabled"]) if u else None
        off = bool(addr[uid]) and addr[uid] in suppressed
        out[uid] = {
            "in_app": True,
            "email": bool(addr[uid]) and bool(enabled) and not off,
            "email_enabled": enabled,
            "email_suppressed": off,
            "workspace_email": uid in fanout,
            "evening_digest": digest.get(uid, False),
            "list_levels": levels.get(f"u:{uid}", {}),
        }
    return out


async def _alert_recipients(
    db: AsyncSession,
    ws: Workspace,
    settings: dict | None,
    member_emails: set[str],
    visible: frozenset[str] | None = None,
) -> list[dict]:
    """People outside the organization who get its alerts. For a viewer an
    admin scoped, only those on the viewer's lists, so another list's name and
    its outside people never show; the workspace-wide addresses follow the
    all-lists policy (watch_list_scope.SCOPED_READS_GENERAL)."""
    labels = {
        r["watchlist_id"]: r["watchlist_label"]
        for r in await _rows(
            db,
            "SELECT DISTINCT ON (watchlist_id) watchlist_id, watchlist_label "
            "FROM tenant_watch_subscriptions WHERE tenant_key = :tk AND watchlist_id IS NOT NULL "
            "ORDER BY watchlist_id, updated_at DESC",
            {"tk": ws.tenant_key},
        )
    }
    found: dict[str, dict] = {}

    def add(email: Any, name: str | None, target: dict) -> None:
        if not isinstance(email, str) or not _EMAIL_RE.match(normalize_email(email)):
            return
        key = normalize_email(email)
        if key in member_emails:
            return
        r = found.setdefault(key, {"email": key, "name": None, "targets": []})
        r["name"] = r["name"] or name
        r["targets"].append(target)

    if settings and scope_allowed(visible, None):
        for e in _jlist(settings.get("notify_emails")):
            add(e, None, {
                "source": "watch_settings", "list_id": None, "list_name": None,
                "level": settings.get("notify_cadence"),
            })
    levels: dict[tuple[str, str], str] = {
        (r["list_id"], r["person_key"]): r["level"]
        for r in await _rows(
            db, "SELECT list_id, person_key, level FROM org_alert_levels WHERE tenant_key = :tk",
            {"tk": ws.tenant_key},
        )
    }
    for r in await _rows(
        db,
        "SELECT list_id, default_level, added FROM org_alert_routing WHERE tenant_key = :tk "
        "ORDER BY list_id",
        {"tk": ws.tenant_key},
    ):
        if not allows(visible, r["list_id"]):
            continue
        for p in _jlist(r["added"]):
            if not isinstance(p, dict):
                continue
            add(p.get("email"), p.get("name"), {
                "source": "alert_routing", "list_id": r["list_id"],
                "list_name": labels.get(r["list_id"]),
                "level": levels.get((r["list_id"], str(p.get("id"))), r["default_level"]),
            })
    off = await _suppressed(db, set(found))
    return [{**r, "suppressed": r["email"] in off} for r in sorted(found.values(), key=lambda x: x["email"])]


async def _guest_reviewers(db: AsyncSession, ws: Workspace, member_emails: set[str]) -> list[dict]:
    """People with an open review link. A scoped viewer sees those asked about a
    bill on their lists, counted over those bills only."""
    bills = await caller_bills(db, ws)
    rows = await _rows(
        db,
        """
        WITH rr AS (
            SELECT lower(rr.email) AS email, rr.name, rr.created_at, r.bill_id,
                   (rr.status = 'active' AND rr.expires_at > now()) AS open,
                   CASE WHEN rr.status = 'revoked' THEN 'revoked'
                        WHEN rr.expires_at <= now() THEN 'expired'
                        WHEN EXISTS (SELECT 1 FROM review_comments c WHERE c.recipient_id = rr.id)
                             THEN 'answered'
                        WHEN rr.opened_at IS NOT NULL THEN 'opened'
                        ELSE 'sent' END AS state
            FROM review_recipients rr JOIN review_requests r ON r.id = rr.request_id
            JOIN bills b ON b.id = r.bill_id JOIN sessions s ON s.id = b.session_id
            WHERE r.sender_tenant_key = :tk
              AND (CAST(:bills AS text[]) IS NULL
                   OR upper(s.code || ':' || b.bill_id) = ANY(CAST(:bills AS text[])))
        )
        SELECT email,
               (array_agg(name ORDER BY created_at DESC) FILTER (WHERE name IS NOT NULL))[1] AS name,
               count(DISTINCT bill_id) FILTER (WHERE open) AS active_bills,
               (array_agg(state ORDER BY created_at DESC))[1] AS latest_status,
               max(created_at) AS last_sent_at
        FROM rr
        GROUP BY email
        HAVING bool_or(open)
        ORDER BY max(created_at) DESC
        LIMIT :n
        """,
        {
            "tk": ws.tenant_key, "n": ROSTER_MAX,
            "bills": None if bills is None else sorted(bills),
        },
    )
    return [
        {
            **r,
            "bill_count": r["active_bills"],
            "last_sent_at": r["last_sent_at"].isoformat(),
            # The third team tier: no account, a review link, read-only here.
            "tier": "outside_reviewer",
        }
        for r in rows
        if r["email"] not in member_emails
    ]


@router.get("/org/access-roster")
async def access_roster(ws: Member, db: DbSession) -> dict:
    is_admin = ws.can("admin")
    members, known = await clerk_org_members(ws.org_id or "")
    members = await overlay_app_roles(db, ws.org_id or "", members)
    settings = (
        await db.execute(
            text(
                "SELECT notify_emails, notify_clerk_user_ids, notify_cadence "
                "FROM tenant_watch_settings WHERE tenant_key = :tk"
            ),
            {"tk": ws.tenant_key},
        )
    ).mappings().first()
    settings = dict(settings) if settings else None
    channels = await _channels(db, ws, members, settings)
    visible = await visible_lists(db, ws)
    if visible is not None and ws.user_id in channels:
        mine = channels[ws.user_id]
        mine["list_levels"] = {
            k: v for k, v in mine["list_levels"].items() if allows(visible, k)
        }
    active = await clerk_admin.clerk_users_last_active([m["user_id"] for m in members])
    member_emails = {normalize_email(m["email"]) for m in members if m.get("email")}
    out_members = [
        {
            **m,
            "tier": tier(m.get("role")),
            "last_active_at": active.get(m["user_id"]),
            "alert_channels": channels[m["user_id"]]
            if is_admin or m["user_id"] == ws.user_id
            else None,
        }
        for m in members
    ]
    invitations: list[dict] = []
    invitations_known = True
    if is_admin:
        try:
            invitations = await clerk_admin.clerk_org_invitations(ws.org_id or "")
        except (ClerkNotConfiguredError, ClerkError):
            invitations_known = False
    return {
        "is_admin": is_admin,
        "members": out_members,
        "members_known": known,
        "invitations": invitations,
        "invitations_known": invitations_known,
        "alert_recipients": await _alert_recipients(db, ws, settings, member_emails, visible),
        "guest_reviewers": await _guest_reviewers(db, ws, member_emails),
    }
