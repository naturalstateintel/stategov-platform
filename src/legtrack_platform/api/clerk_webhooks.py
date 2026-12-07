"""Clerk webhooks: account and organization deletions purge their data (D22),
and membership and invitation changes go to the organization's audit log.

`user.created` starts the self-serve Free onboarding emails for a person
with a verified primary email and no organization (onboarding/self_serve.py).

Subscribe the endpoint to: user.created, user.deleted, organization.deleted,
organizationMembership.created / updated / deleted, and
organizationInvitation.created / accepted / revoked.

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
from sqlalchemy.ext.asyncio import AsyncSession

from .. import org_audit
from ..account_purge import purge_clerk_org, purge_clerk_user, remove_org_member
from ..config import get_settings
from ..db import get_session
from ..onboarding import self_serve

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


async def _user_created(db: AsyncSession, data: dict) -> dict:
    uid = data.get("id")
    if not isinstance(uid, str):
        return {"ok": True, "ignored": "user.created"}
    email = verified_primary_email(data)
    if not email:
        return {"ok": True, "onboarding": "unverified"}
    if data.get("organization_memberships"):
        return {"ok": True, "onboarding": "organization_member"}
    try:
        enrollment = await self_serve.enroll_free_user(db, uid, email)
    except self_serve.TierUnknownError:
        await db.rollback()
        # Clerk retries a non-2xx delivery; the plan may answer by then.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="plan unavailable; retry"
        ) from None
    await db.commit()
    settings = get_settings()
    if enrollment is not None and settings.self_serve_onboarding_emails_enabled:
        try:
            await self_serve.dispatch_self_serve_onboarding_outbox(
                db, settings, enrollment_id=enrollment, limit=1
            )
        except Exception as exc:
            # free_0 stays pending for the worker.
            await db.rollback()
            logger.warning("clerk webhook: immediate onboarding send failed (%s)", type(exc).__name__)
    logger.info("clerk webhook: user.created %s onboarding=%s", uid, bool(enrollment))
    return {"ok": True, "onboarding": "enrolled" if enrollment else "skipped"}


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
        if kind == "organizationMembership.deleted":
            await remove_org_member(db, org, uid)
        await org_audit.record(
            db, f"org:{org}", CLERK_ACTOR, MEMBERSHIP_EVENTS[kind], object_type="member",
            object_id=uid, detail={"role": data.get("role")},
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
