"""Billing tells the core that a self-serve plan is active (W96A).

    POST /api/internal/onboarding/events

The entitlements service (D20) calls this after a Pro checkout or when an
Enterprise workspace is ready. Authenticated with a Bearer token:
ONBOARDING_INTERNAL_TOKEN, or ENTITLEMENTS_SERVICE_TOKEN when that is unset
(the precedence stategov-entitlements uses). Both unset means 503, so a
missing config reads as "off", never as "anyone may post".

The event id makes the call idempotent: a replay or a renewal never restarts
onboarding (see onboarding/self_serve.py). The day-0 email is attempted once
right away when sending is on; any failure leaves it pending for the worker
and never fails the acknowledgement.
"""

from __future__ import annotations

import hmac
import html
import logging
import re
from datetime import UTC
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..db import get_session
from ..onboarding import self_serve

logger = logging.getLogger(__name__)

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(prefix="/internal/onboarding", tags=["internal-onboarding"])

CLERK_USER_ID = re.compile(r"^user_[A-Za-z0-9]{10,60}$")
CLERK_ORG_ID = re.compile(r"^org_[A-Za-z0-9]{10,60}$")
# Deliberately plain: one @, a dotted domain, no spaces or angle brackets.
EMAIL = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")


def require_service_token(authorization: Annotated[str | None, Header()] = None) -> None:
    settings = get_settings()
    token = (
        settings.onboarding_internal_token or settings.entitlements_service_token or ""
    ).strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="internal onboarding events are not configured",
        )
    scheme, _, supplied = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        supplied.strip().encode(), token.encode()
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="unauthorized")


class OnboardingEvent(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    event_id: str = Field(min_length=1, max_length=200)
    kind: Literal["pro_activated", "enterprise_activated"]
    clerk_user_id: str
    email: str = Field(max_length=320)
    org_id: str | None = None
    workspace_invite_url: str | None = Field(default=None, max_length=2000)

    @field_validator("clerk_user_id")
    @classmethod
    def _user(cls, v: str) -> str:
        if not CLERK_USER_ID.match(v):
            raise ValueError("clerk_user_id is not a Clerk user id")
        return v

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        if not EMAIL.match(v):
            raise ValueError("email is not a valid address")
        return v.lower()

    @field_validator("org_id")
    @classmethod
    def _org(cls, v: str | None) -> str | None:
        if v is not None and not CLERK_ORG_ID.match(v):
            raise ValueError("org_id is not a Clerk organization id")
        return v

    @field_validator("workspace_invite_url")
    @classmethod
    def _invite(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return self_serve.validate_url(v, get_settings())

    @model_validator(mode="after")
    def _enterprise_needs_org(self):
        if self.kind == "enterprise_activated" and not self.org_id:
            raise ValueError("org_id is required for enterprise_activated")
        return self


@router.post("/events", dependencies=[Depends(require_service_token)])
async def onboarding_event(body: OnboardingEvent, db: DbSession) -> dict:
    if body.kind == "pro_activated":
        enrollment = await self_serve.record_pro_activation(
            db, event_id=body.event_id, clerk_user_id=body.clerk_user_id, email=body.email
        )
    else:
        assert body.org_id is not None
        enrollment = await self_serve.record_enterprise_activation(
            db,
            event_id=body.event_id,
            clerk_user_id=body.clerk_user_id,
            email=body.email,
            org_id=body.org_id,
            workspace_invite_url=body.workspace_invite_url
            or self_serve.DEFAULT_WORKSPACE_INVITE_URL,
        )
    await db.commit()
    logger.info(
        "internal onboarding: %s for %s (%s)",
        body.kind, body.clerk_user_id, "enrolled" if enrollment else "replay",
    )

    settings = get_settings()
    dispatched: dict[str, int] = {}
    if enrollment is not None and settings.self_serve_onboarding_emails_enabled:
        try:
            dispatched = await self_serve.dispatch_self_serve_onboarding_outbox(
                db, settings, enrollment_id=enrollment, limit=1
            )
        except Exception as exc:
            # The send stays pending for the worker; the event is acknowledged.
            await db.rollback()
            logger.warning("internal onboarding: immediate send failed (%s)", type(exc).__name__)
    return {
        "ok": True,
        "enrolled": enrollment is not None,
        "enrollment_id": str(enrollment) if enrollment else None,
        "dispatched": dispatched,
    }


class PaymentLinkNotice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount_cents: int = Field(ge=0, strict=True)
    currency: str = Field(pattern=r"^[a-z]{3}$")
    plan: Literal["pro", "session_pass_2027", "full_year", "war_room", "watch", "unknown"]
    outcome: Literal["pending", "unclaimed", "ambiguous", "already_paid", "inactive", "granted"]
    paid_at: AwareDatetime
    stripe_checkout_session_id: str = Field(pattern=r"^cs_[a-zA-Z0-9_]{2,255}$")


@router.post("/payment-link-alerts", dependencies=[Depends(require_service_token)])
async def payment_link_alert(
    notice: PaymentLinkNotice,
    idempotency_key: Annotated[UUID, Header()],
) -> dict[str, bool]:
    """Billing keeps the receipt queued until the private signup mailer accepts it."""
    settings = get_settings()
    target = self_serve.normalize_email(settings.signup_join_alert_to or "")
    if not (
        settings.signup_join_alert_enabled
        and settings.self_serve_onboarding_emails_enabled
        and settings.resend_api_key
        and target
        and EMAIL.fullmatch(target)
        and self_serve._allowlisted(settings, target)
    ):
        raise HTTPException(503, "Internal mail is unavailable")
    amount = notice.amount_cents
    display = (
        f"USD {amount // 100}.{amount % 100:02d}"
        if notice.currency == "usd"
        else f"{amount} minor units ({notice.currency.upper()})"
    )
    lines = [
        f"Amount: {display}",
        f"Plan: {notice.plan}",
        f"Outcome: {notice.outcome}",
        f"Time: {notice.paid_at.astimezone(UTC).isoformat()}",
        f"Stripe session: {notice.stripe_checkout_session_id}",
    ]
    try:
        await self_serve.ResendMailer(settings).send(
            to=target,
            subject=f"StateGov payment link · {notice.outcome}",
            text_body="\n".join(lines),
            html="<p>" + "<br>".join(map(html.escape, lines)) + "</p>",
            idempotency_key=f"payment-link-{idempotency_key}",
            headers={},
        )
    except self_serve.SendError:
        raise HTTPException(503, "Retry internal mail delivery") from None
    return {"accepted": True}
