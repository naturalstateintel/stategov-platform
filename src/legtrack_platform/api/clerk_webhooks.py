"""Clerk webhooks: account and organization deletions purge their data (D22),
and membership and invitation changes go to the organization's audit log.

`user.created` starts the self-serve Free onboarding emails for a person
with a verified primary email and no organization (onboarding/self_serve.py).

Subscribe the endpoint to: user.created, user.deleted, organization.deleted,
organizationMembership.created / updated / deleted, and
organizationInvitation.created / accepted / revoked.

Every membership created or updated is written to org_member_roles with the
role the app reads (viewer for Clerk `org:member` with public_metadata.sg_role
= "viewer", as an accepted viewer invitation lands; editor or admin
otherwise), so a member's role is read from Postgres without asking Clerk on
each request. A webhook older than the stored row is ignored, so a late
delivery never undoes a change made in the app. The same holds for a
membership deleted: a deletion older than the stored row (the person was
removed and added back, and the removal arrived late) removes nothing. Nor does
a late created or updated bring a removed person back: the removal itself is in
the audit log, and a membership event from before it is ignored.

Clerk signs webhooks with svix. The endpoint verifies the signature with
CLERK_WEBHOOK_SECRET (secrets manager: project `stateleg-v2`) and refuses
anything older than five minutes. Unset secret means 503, so a missing
config reads as "off", never as "anyone may post".
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import attribution as attr_mod
from .. import lead_provisioning, mcp_revocations, org_audit
from ..account_purge import purge_clerk_org, purge_clerk_user, remove_org_member
from ..clerk_admin import ClerkError, ClerkNotConfiguredError
from ..config import get_settings
from ..db import get_session
from ..onboarding import self_serve
from ..org_roles import effective_role, forget_member, read_app_role
from ..team_roles import TEAM_LEADER_STORED
from ..watch_list_scope import lock_owner_groups

logger = logging.getLogger(__name__)

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["clerk-webhooks"])

TOLERANCE_S = 300
# Clerk reports the change, not who made it; the actor on these events is Clerk.
CLERK_ACTOR = "clerk"
MEMBERSHIP_EVENTS = {
    "organizationMembership.created": "member.added",
    "organizationMembership.updated": "member.role_changed",
    "organizationMembership.deleted": "member.removed",
}
INVITATION_EVENTS = {
    "organizationInvitation.created": "invitation.created",
    "organizationInvitation.accepted": "invitation.accepted",
    "organizationInvitation.revoked": "invitation.revoked",
}


def verified_primary_email(data: dict) -> str | None:
    """The user's primary email address, only when Clerk has verified it."""
    primary = data.get("primary_email_address_id")
    for entry in data.get("email_addresses") or []:
        if not isinstance(entry, dict) or entry.get("id") != primary:
            continue
        verification = entry.get("verification") or {}
        address = entry.get("email_address")
        if (
            isinstance(verification, dict)
            and verification.get("status") == "verified"
            and isinstance(address, str)
        ):
            return address
    return None


def _extract_user_attribution(data: dict) -> tuple[dict[str, str], str | None]:
    unsafe = data.get("unsafe_metadata") if isinstance(data.get("unsafe_metadata"), dict) else {}
    public = data.get("public_metadata") if isinstance(data.get("public_metadata"), dict) else {}
    raw_attr = public.get("attribution") or unsafe.get("attribution")
    raw_acq = public.get("sg_acquisition") or unsafe.get("sg_acquisition")
    return attr_mod.sanitize_attribution(raw_attr), attr_mod.sanitize_acquisition(raw_acq)


async def _user_created(db: AsyncSession, data: dict) -> dict:
    uid = data.get("id")
    if not isinstance(uid, str):
        return {"ok": True, "ignored": "user.created"}
    email = verified_primary_email(data)
    if not email:
        return {"ok": True, "onboarding": "unverified"}

    first_name = data.get("first_name") if isinstance(data.get("first_name"), str) else None
    last_name = data.get("last_name") if isinstance(data.get("last_name"), str) else None
    full_name = " ".join(p.strip() for p in (first_name or "", last_name or "") if p and p.strip()) or None
    memberships = data.get("organization_memberships") or []
    is_org_member = bool(memberships)
    org_label: str | None = None
    if isinstance(memberships, list) and memberships and isinstance(memberships[0], dict):
        org_obj = memberships[0].get("organization")
        if isinstance(org_obj, dict):
            org_label = org_obj.get("name") or org_obj.get("id")

    user_attr, sg_acq = _extract_user_attribution(data)
    attr_inserted = False
    if user_attr or sg_acq:
        attr_inserted, _ = await attr_mod.record_first_touch(
            db,
            uid,
            attribution=user_attr,
            sg_acquisition=sg_acq,
            captured_via="clerk_webhook",
        )

    settings = get_settings()
    enrollment = None
    onboarding_state = "organization_member" if is_org_member else "skipped"
    if not is_org_member:
        try:
            enrollment = await self_serve.enroll_free_user(db, uid, email, first_name=first_name)
        except self_serve.TierUnknownError:
            await db.rollback()
            # Clerk retries a non-2xx delivery; the plan may answer by then.
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="plan unavailable; retry"
            ) from None
        onboarding_state = "enrolled" if enrollment else "skipped"
    await db.commit()

    if attr_inserted:
        public_meta = data.get("public_metadata") if isinstance(data.get("public_metadata"), dict) else {}
        await attr_mod.sync_clerk_public_attribution(
            uid,
            attribution=user_attr,
            sg_acquisition=sg_acq,
            existing_public_metadata=public_meta,
        )

    if enrollment is not None and settings.self_serve_onboarding_emails_enabled:
        try:
            await self_serve.dispatch_self_serve_onboarding_outbox(
                db, settings, enrollment_id=enrollment, limit=1
            )
        except Exception as exc:
            # free_0 stays pending for the worker.
            await db.rollback()
            logger.warning("clerk webhook: immediate onboarding send failed (%s)", type(exc).__name__)

    try:
        await self_serve.send_signup_join_alert(
            db,
            settings,
            clerk_user_id=uid,
            email=email,
            full_name=full_name,
            is_org_member=is_org_member,
            org_label=org_label,
            welcome_status=onboarding_state,
            attribution=user_attr,
            sg_acquisition=sg_acq,
        )
    except Exception as exc:
        await db.rollback()
        logger.warning("clerk webhook: join alert failed (%s)", type(exc).__name__)

    logger.info(
        "clerk webhook: user.created %s onboarding=%s source=%s",
        uid,
        onboarding_state,
        attr_mod.summarize_source(user_attr, sg_acq),
    )
    return {"ok": True, "onboarding": onboarding_state}


async def sync_app_role(
    db: AsyncSession, org: str, uid: str, data: dict
) -> None:
    """Keep org_member_roles in step with a membership Clerk reports: every
    member gets a row with their role (owner is stored as admin), unless the
    stored row is newer than the event."""
    role = effective_role(data.get("role"), data.get("public_metadata"))
    if role == "owner":
        role = "admin"
    meta = data.get("public_metadata")
    if role == "viewer" and isinstance(meta, dict) and meta.get("sg_role") == "team_leader":
        role = "team_leader"
    if role not in ("viewer", "editor", "admin", "team_leader"):
        return
    at = _event_at(data)
    sql = """
        INSERT INTO org_member_roles (org_id, user_id, email, role, updated_by, updated_at)
        VALUES (:o, :u, :e, :r, :by, to_timestamp(:at))
        ON CONFLICT (org_id, user_id) DO UPDATE
           -- Clerk reads a team leader as a viewer (the same rank); a viewer
           -- event never takes away the team-leader tier the app stored.
           SET role = CASE WHEN EXCLUDED.role = 'viewer' AND org_member_roles.role = 'team_leader'
                           THEN 'team_leader' ELSE EXCLUDED.role END,
               updated_by = EXCLUDED.updated_by,
               updated_at = EXCLUDED.updated_at,
               email = coalesce(EXCLUDED.email, org_member_roles.email)
         WHERE org_member_roles.updated_at < EXCLUDED.updated_at
    """
    email = (data.get("public_user_data") or {}).get("identifier")
    await db.execute(
        text(sql),
        {"o": org, "u": uid, "e": email.lower() if isinstance(email, str) else None,
         "r": role, "by": CLERK_ACTOR, "at": at},
    )
    forget_member(org, uid)


def _ms(stamp: object) -> float | None:
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0:
        return stamp / 1000
    return None


def _event_at(data: dict) -> float:
    """When Clerk last changed the membership, in epoch seconds (now when not given)."""
    return _ms(data.get("updated_at")) or time.time()


async def stale_removal(db: AsyncSession, org: str, uid: str, event: dict) -> bool:
    """True when org_member_roles holds a row newer than this deletion: the
    member was added back (or changed in the app) after Clerk removed them,
    and this delivery arrived late.

    The deletion's time is the event's `timestamp`, never the membership's
    updated_at (the last change before the removal, which a role change made
    in the app would outdate). An event with no timestamp is never stale."""
    at = _ms(event.get("timestamp"))
    if at is None:
        return False
    newer = (
        await db.execute(
            text(
                "SELECT 1 FROM org_member_roles WHERE org_id = :o AND user_id = :u "
                "AND updated_at > to_timestamp(:at)"
            ),
            {"o": org, "u": uid, "at": at},
        )
    ).first()
    return newer is not None


async def removed_since(db: AsyncSession, org: str, uid: str, data: dict) -> bool:
    """True when the person was removed from the organization after this
    membership event happened, so the event is a late delivery.

    A removal deletes the org_member_roles row, so its time is read from the
    audit log: the one Clerk gave (`removed_at`), else when it was recorded.
    An event with no time of its own is never late."""
    at = _ms(data.get("updated_at"))
    if at is None:
        return False
    return (
        await db.execute(
            text(
                """
                SELECT 1 FROM org_audit_events
                WHERE tenant_key = :tk AND action = 'member.removed' AND object_id = :uid
                  AND coalesce(to_timestamp((detail ->> 'removed_at')::float8), at)
                      > to_timestamp(:at)
                LIMIT 1
                """
            ),
            {"tk": f"org:{org}", "uid": uid, "at": at},
        )
    ).first() is not None


def verify_svix(secret: str, msg_id: str, timestamp: str, signatures: str, body: bytes) -> bool:
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs(time.time() - ts) > TOLERANCE_S:
        return False
    key = secret[len("whsec_"):] if secret.startswith("whsec_") else secret
    try:
        raw_key = base64.b64decode(key)
    except ValueError:
        return False
    signed = f"{msg_id}.{timestamp}.".encode() + body
    expected = base64.b64encode(hmac.new(raw_key, signed, hashlib.sha256).digest()).decode()
    for part in signatures.split():
        version, _, sig = part.partition(",")
        if version == "v1" and hmac.compare_digest(sig, expected):
            return True
    return False


@router.post("/clerk/webhooks")
async def clerk_webhook(
    request: Request,
    db: DbSession,
    svix_id: Annotated[str | None, Header()] = None,
    svix_timestamp: Annotated[str | None, Header()] = None,
    svix_signature: Annotated[str | None, Header()] = None,
) -> dict:
    secret = get_settings().clerk_webhook_secret
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="clerk webhooks are not configured",
        )
    body = await request.body()
    if not (svix_id and svix_timestamp and svix_signature) or not verify_svix(
        secret, svix_id, svix_timestamp, svix_signature, body
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="bad signature")
    try:
        event = json.loads(body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="invalid json") from e

    kind = event.get("type")
    data = event.get("data") or {}
    if kind == "user.created":
        return await _user_created(db, data)
    if kind == "user.deleted" and isinstance(data.get("id"), str):
        counts = await purge_clerk_user(db, data["id"])
        await db.commit()
        logger.info("clerk webhook: purged deleted account %s %s", data["id"], counts)
        return {"ok": True, **counts}
    if kind == "organization.deleted" and isinstance(data.get("id"), str):
        counts = await purge_clerk_org(db, data["id"])
        await org_audit.record(
            db, f"org:{data['id']}", CLERK_ACTOR, "org.deleted",
            detail={"rows": {k: v for k, v in counts.items() if v}},
        )
        await db.commit()
        logger.info("clerk webhook: purged deleted organization %s %s", data["id"], counts)
        return {"ok": True, "deleted": counts}
    if kind in MEMBERSHIP_EVENTS:
        org = (data.get("organization") or {}).get("id")
        uid = (data.get("public_user_data") or {}).get("user_id")
        if not (isinstance(org, str) and isinstance(uid, str)):
            return {"ok": True, "ignored": kind}
        detail: dict = {"role": data.get("role")}
        if kind == "organizationMembership.deleted":
            if await stale_removal(db, org, uid, event):
                # The newer membership keeps its role. Credentials from before the
                # removal still go: the cutoff is the event's own time.
                await mcp_revocations.enqueue(
                    db, org=org, user=uid, removed_at=_ms(event.get("timestamp"))
                )
                await db.commit()
                logger.info("clerk webhook: membership removal older than the stored role; ignored")
                return {"ok": True, "ignored": "stale"}
            address = (data.get("public_user_data") or {}).get("identifier")
            removed_at = _ms(event.get("timestamp"))
            lists = await remove_org_member(
                db, org, uid, removed_at=removed_at,
                address=address if isinstance(address, str) else None,
            )
            forget_member(org, uid)
            if lists:
                detail["address_removed"] = lists
            if removed_at is not None:
                detail["removed_at"] = removed_at
        elif await removed_since(db, org, uid, data):
            logger.info("clerk webhook: membership event older than the removal; ignored")
            return {"ok": True, "ignored": "stale"}
        else:
            created = kind == "organizationMembership.created"
            meta = data.get("public_metadata") or {}
            leader = (created and meta.get("sg_role") in TEAM_LEADER_STORED
                      and effective_role(data.get("role"), meta) == "viewer")
            if leader:
                await lock_owner_groups(db, f"org:{org}")
                previous = await read_app_role(db, org, uid)
            await sync_app_role(db, org, uid, data)
            if leader:
                try:
                    await lead_provisioning.claim_membership(
                        db, org, uid, data, new_viewer=previous not in TEAM_LEADER_STORED
                    )
                except (ClerkError, ClerkNotConfiguredError) as exc:
                    # Retain the empty scope while Clerk retries delivery.
                    await db.commit()
                    raise HTTPException(503, detail="Lead verification unavailable") from exc
        await org_audit.record(
            db, f"org:{org}", CLERK_ACTOR, MEMBERSHIP_EVENTS[kind], object_type="member",
            object_id=uid, detail=detail,
        )
        await db.commit()
        return {"ok": True}
    if kind in INVITATION_EVENTS:
        org = data.get("organization_id")
        if not isinstance(org, str):
            return {"ok": True, "ignored": kind}
        await org_audit.record(
            db, f"org:{org}", CLERK_ACTOR, INVITATION_EVENTS[kind], object_type="invitation",
            object_id=data.get("id"),
            detail={"email": data.get("email_address"), "role": data.get("role")},
        )
        await db.commit()
        return {"ok": True}
    return {"ok": True, "ignored": kind}
