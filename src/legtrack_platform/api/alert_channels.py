"""Text and push channels for unified alerts (docs/specs/unified-alert-control.md, Wave 3).

Routes (signed in unless noted; responses carry `Cache-Control: private, no-store`):

    POST   /me/sms/start                 send a 6-digit code to a US number
    POST   /me/sms/verify                check the code; verifies and opts the number in
    POST   /me/sms/opt-out               stop texts now
    PATCH  /me/sms/preferences           text every bill alert, or only Hot Bills
    DELETE /me/sms                       forget the number and its consent
    GET    /me/push-devices              this account's active push devices (tokens masked)
    POST   /me/push-devices              register or refresh a device (idempotent)
    DELETE /me/push-devices/{device_id}  remove one of this account's devices
    POST   /webhooks/twilio/sms          inbound texts from Twilio (no session; signed)

Consent rules (TCPA): an account is texted only with a verified number
(`verified_at`), an explicit opt-in (`opted_in_at`, set by a correct code or
START) and no opt-out (`opted_out_at`, set by STOP, by the opt-out route, or by
Twilio refusing the number). Those rules beat any organization lock: the
resolver (alert_policy.channel_block) and the SMS adapter both read them.

Codes: six digits from `secrets`, stored only as a SHA-256 hash salted with
the account and number, valid ten minutes, five tries. A new code for the same
number can be asked for after a short cooldown. The code is never in a
response or a log. When texting is off (no Twilio settings, or SMS_SEND_TO does
not allow the number) no code is issued and the route answers 503
sms_unavailable, so nobody waits for a text that never left. A member of an
organization still on the texting hold (sms_org_hold.py) gets the same answer.

Every code and every alert text counts toward the account's daily SMS cap
(SMS_DAILY_CAP, per Central day), so a script cannot run up a texting bill.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal
from urllib.parse import parse_qsl
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..alert_transports import (
    mask_phone,
    mask_token,
    normalize_us_phone,
    send_sms,
    sms_allowed,
    sms_live,
    valid_twilio_signature,
)
from ..auth import active_org_id, get_member_claims, request_user
from ..config import get_settings
from ..db import get_session
from ..entitlements import has_feature
from ..sms_org_hold import person_held, workspace_held

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_member_claims)]

router = APIRouter(tags=["alert-channels"])

NO_STORE = {"Cache-Control": "private, no-store"}
CENTRAL = ZoneInfo("America/Chicago")

OTP_TTL = timedelta(minutes=10)
OTP_MAX_ATTEMPTS = 5
OTP_RESEND_COOLDOWN = timedelta(seconds=30)
MAX_DEVICES = 20
MAX_TOKEN_LEN = 4096
MAX_WEBHOOK_BYTES = 64 * 1024

# Carrier-standard keywords (CTIA). Matched against the whole trimmed body.
# REVOKE and OPTOUT joined Twilio's own list in 2025 (FCC revocation rule).
STOP_WORDS = frozenset(
    {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "REVOKE", "OPTOUT"}
)
START_WORDS = frozenset({"START", "UNSTOP"})
HELP_WORDS = frozenset({"HELP", "INFO"})
HELP_REPLY = (
    "StateGov alerts from Natural State Intelligence. Email contact@example.org for help. "
    "Msg frequency varies. Msg & data rates may apply. Reply STOP to opt out."
)
OPT_IN_CONFIRMATION = (
    "StateGov: text alerts are on for this number. Msg frequency varies. "
    "Msg & data rates may apply. Reply HELP for help, STOP to opt out."
)
EMPTY_TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response></Response>'

# The sender the routes use; tests swap it for a fake.
sms_sender = send_sms


def _err(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"code": code, "message": message, **extra},
        headers=NO_STORE,
    )


def _no_store(response: Response) -> None:
    response.headers.update(NO_STORE)


async def _require_sms_plan(claims: dict) -> None:
    """403 unless the caller's plan includes text alerts (alerts_sms).

    Only the routes that start or widen texting check it. Opt-out, removing the
    number and the carrier webhook stay open on every plan, so anyone can always
    stop texts (TCPA), including after a downgrade.
    """
    if not await has_feature(active_org_id(claims), claims.get("sub"), "alerts_sms"):
        raise _err(
            403,
            "feature_not_entitled",
            "Text alerts are part of Pro. Upgrade to turn them on.",
            feature="alerts_sms",
        )


async def _require_no_org_hold(db: AsyncSession, claims: dict) -> None:
    """503 while an organization this person belongs to is held, or when that is unknown."""
    org_id = active_org_id(claims)
    if (org_id and workspace_held(f"org:{org_id}")) or (
        await person_held(db, claims.get("sub"), fresh=True) is not False
    ):
        raise _err(503, "sms_unavailable", "Text alerts are not available yet.")


def central_day(now: datetime) -> date:
    return now.astimezone(CENTRAL).date()


def code_hash(user_id: uuid.UUID, phone: str, code: str) -> str:
    return hashlib.sha256(f"{user_id}:{phone}:{code}".encode()).hexdigest()


# ── Shared with the SMS adapter ───────────────────────────────────────────


async def claim_sms_slot(db: AsyncSession, user_id: uuid.UUID, now: datetime) -> bool:
    """Count one text against the account's daily cap. False when the cap is reached.

    One statement, so two senders cannot both take the last slot. The caller
    commits. An account with no user_sms_channels row has no slot to take.
    """
    day = central_day(now)
    row = (
        await db.execute(
            text(
                """
                UPDATE user_sms_channels
                SET daily_sms_count = CASE WHEN daily_sms_date = :day
                                           THEN daily_sms_count + 1 ELSE 1 END,
                    daily_sms_date = :day
                WHERE user_id = :uid
                  AND (daily_sms_date IS DISTINCT FROM :day OR daily_sms_count < :cap)
                RETURNING daily_sms_count
                """
            ),
            {"uid": user_id, "day": day, "cap": get_settings().sms_daily_cap},
        )
    ).first()
    return row is not None


async def record_carrier_opt_out(db: AsyncSession, phone: str) -> int:
    """Opt every account on `phone` out now. Returns the rows changed. Caller commits."""
    result = await db.execute(
        text(
            "UPDATE user_sms_channels SET opted_out_at = now(), "
            "verification_code_hash = NULL, verification_expires_at = NULL "
            "WHERE phone_e164 = :p AND opted_out_at IS NULL"
        ),
        {"p": phone},
    )
    return result.rowcount or 0


# ── SMS state ─────────────────────────────────────────────────────────────

_SMS_COLUMNS = (
    "user_id, phone_e164, verified_at, opted_in_at, opted_out_at, verification_code_hash, "
    "verification_expires_at, verification_attempts, daily_sms_count, daily_sms_date, "
    "hot_bills_only"
)


async def _sms_row(db: AsyncSession, user_id: uuid.UUID, *, for_update: bool = False) -> Any:
    return (
        (
            await db.execute(
                text(
                    f"SELECT {_SMS_COLUMNS} FROM user_sms_channels WHERE user_id = :uid"
                    + (" FOR UPDATE" if for_update else "")
                ),
                {"uid": user_id},
            )
        )
        .mappings()
        .first()
    )


def sms_state(row: Any, now: datetime | None = None) -> dict:
    """The SMS channel as the account sees it. Never the code or the full number."""
    now = now or datetime.now(UTC)
    hot_only = True if row is None else bool(row.get("hot_bills_only", True))
    if row is None or not row["phone_e164"]:
        return {
            "phone_masked": None,
            "verified": False,
            "opted_in": False,
            "opted_out": bool(row and row["opted_out_at"]),
            "deliverable": False,
            "pending_verification": False,
            "verification_expires_at": None,
            "attempts_remaining": 0,
            "hot_bills_only": hot_only,
        }
    opted_out = row["opted_out_at"] is not None
    verified = row["verified_at"] is not None
    opted_in = row["opted_in_at"] is not None and not opted_out
    expires = row["verification_expires_at"]
    pending = bool(row["verification_code_hash"]) and expires is not None and expires > now
    return {
        "phone_masked": mask_phone(row["phone_e164"]),
        "verified": verified,
        "opted_in": opted_in,
        "opted_out": opted_out,
        "deliverable": verified and opted_in,
        "pending_verification": pending,
        "verification_expires_at": expires.isoformat() if pending else None,
        "attempts_remaining": max(0, OTP_MAX_ATTEMPTS - row["verification_attempts"])
        if pending
        else 0,
        "hot_bills_only": hot_only,
    }


# ── /me/sms ───────────────────────────────────────────────────────────────


class PhoneIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phone: str = Field(max_length=32)


class SmsPreferencesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hot_bills_only: bool


class CodeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(max_length=16)


@router.post("/me/sms/start")
async def start_sms_verification(
    body: PhoneIn, request: Request, response: Response, db: DbSession, claims: Claims
) -> dict:
    _no_store(response)
    await _require_sms_plan(claims)
    phone = normalize_us_phone(body.phone)
    if phone is None:
        raise _err(422, "invalid_phone", "Enter a US mobile number, like +1 501 555 0123.")
    if not sms_live() or not sms_allowed(phone):
        raise _err(503, "sms_unavailable", "Text alerts are not available yet.")
    await _require_no_org_hold(db, claims)
    user = await request_user(request, db, claims["sub"])
    now = datetime.now(UTC)
    await db.execute(
        text("INSERT INTO user_sms_channels (user_id) VALUES (:uid) ON CONFLICT DO NOTHING"),
        {"uid": user.id},
    )
    row = await _sms_row(db, user.id, for_update=True)
    issued = (
        row["verification_expires_at"] - OTP_TTL
        if row["verification_code_hash"] and row["verification_expires_at"]
        else None
    )
    if issued is not None and row["phone_e164"] == phone and now < issued + OTP_RESEND_COOLDOWN:
        await db.rollback()
        wait = int((issued + OTP_RESEND_COOLDOWN - now).total_seconds()) + 1
        raise _err(429, "verification_cooldown", "A code was just sent.", retry_after=wait)
    if not await claim_sms_slot(db, user.id, now):
        await db.rollback()
        raise _err(429, "sms_daily_cap", "Too many texts today. Try again tomorrow.")
    code = f"{secrets.randbelow(10**6):06d}"
    changing = row["phone_e164"] != phone
    await db.execute(
        text(
            """
            UPDATE user_sms_channels SET
                phone_e164 = :p,
                verified_at = CASE WHEN :changing THEN NULL ELSE verified_at END,
                opted_in_at = CASE WHEN :changing THEN NULL ELSE opted_in_at END,
                opted_out_at = CASE WHEN :changing THEN NULL ELSE opted_out_at END,
                verification_code_hash = :h,
                verification_expires_at = :exp,
                verification_attempts = 0
            WHERE user_id = :uid
            """
        ),
        {
            "uid": user.id,
            "p": phone,
            "changing": changing,
            "h": code_hash(user.id, phone, code),
            "exp": now + OTP_TTL,
        },
    )
    # Stored before the text goes, so a code that arrives can always be checked.
    await db.commit()
    minutes = int(OTP_TTL.total_seconds() // 60)
    result = await sms_sender(
        phone,
        f"StateGov code: {code}. It expires in {minutes} minutes. Reply STOP to opt out.",
    )
    if result.opted_out:
        await record_carrier_opt_out(db, phone)
        await db.commit()
        raise _err(
            409,
            "sms_opted_out_at_carrier",
            "This number replied STOP. Text START to our number, then try again.",
        )
    if not result.ok:
        raise _err(502, "sms_send_failed", "The text could not be sent. Try again shortly.")
    return {
        **sms_state(await _sms_row(db, user.id), now),
        "sent": True,
        "delivery": "twilio",
    }


@router.post("/me/sms/verify")
async def verify_sms(
    body: CodeIn, request: Request, response: Response, db: DbSession, claims: Claims
) -> dict:
    _no_store(response)
    await _require_sms_plan(claims)
    await _require_no_org_hold(db, claims)
    candidate = body.code.strip()
    if not re.fullmatch(r"\d{6}", candidate):
        raise _err(422, "invalid_code", "Enter the 6-digit code.")
    user = await request_user(request, db, claims["sub"])
    now = datetime.now(UTC)
    row = await _sms_row(db, user.id, for_update=True)
    if row is None or not row["verification_code_hash"] or not row["phone_e164"]:
        await db.rollback()
        raise _err(409, "no_pending_verification", "Ask for a new code first.")
    if row["verification_attempts"] >= OTP_MAX_ATTEMPTS:
        await db.rollback()
        raise _err(429, "too_many_attempts", "Too many tries. Ask for a new code.")
    if row["verification_expires_at"] is None or row["verification_expires_at"] <= now:
        await db.rollback()
        raise _err(422, "code_expired", "That code has expired. Ask for a new one.")
    expected = row["verification_code_hash"]
    if not hmac.compare_digest(code_hash(user.id, row["phone_e164"], candidate), expected):
        attempts = row["verification_attempts"] + 1
        await db.execute(
            text("UPDATE user_sms_channels SET verification_attempts = :n WHERE user_id = :uid"),
            {"n": attempts, "uid": user.id},
        )
        await db.commit()
        remaining = max(0, OTP_MAX_ATTEMPTS - attempts)
        if remaining == 0:
            raise _err(429, "too_many_attempts", "Too many tries. Ask for a new code.")
        raise _err(
            422, "invalid_code", "That code is not right.", attempts_remaining=remaining
        )
    await db.execute(
        text(
            """
            UPDATE user_sms_channels SET
                verified_at = :now, opted_in_at = :now, opted_out_at = NULL,
                verification_code_hash = NULL, verification_expires_at = NULL,
                verification_attempts = 0
            WHERE user_id = :uid
            """
        ),
        {"now": now, "uid": user.id},
    )
    # The carriers ask for a confirmation when someone joins a recurring program.
    # The opt-in stands whether or not this text goes.
    confirm = sms_allowed(row["phone_e164"]) and await claim_sms_slot(db, user.id, now)
    await db.commit()
    if confirm:
        result = await sms_sender(row["phone_e164"], OPT_IN_CONFIRMATION)
        if result.opted_out:
            await record_carrier_opt_out(db, row["phone_e164"])
            await db.commit()
    return sms_state(await _sms_row(db, user.id), now)


@router.post("/me/sms/opt-out")
async def opt_out_sms(
    request: Request, response: Response, db: DbSession, claims: Claims
) -> dict:
    """Stop texts at once. Always succeeds, with or without a number on file."""
    _no_store(response)
    user = await request_user(request, db, claims["sub"])
    await db.execute(
        text(
            "UPDATE user_sms_channels SET opted_out_at = coalesce(opted_out_at, now()), "
            "verification_code_hash = NULL, verification_expires_at = NULL "
            "WHERE user_id = :uid"
        ),
        {"uid": user.id},
    )
    await db.commit()
    return sms_state(await _sms_row(db, user.id))


@router.patch("/me/sms/preferences")
async def patch_sms_preferences(
    body: SmsPreferencesIn, request: Request, response: Response, db: DbSession, claims: Claims
) -> dict:
    """`hot_bills_only` TRUE (the default) texts bill alerts only for pinned Hot
    Bills; FALSE texts every bill alert the alert policy allows. Saved with or
    without a number on file, so it holds when a number is added later."""
    _no_store(response)
    await _require_sms_plan(claims)
    user = await request_user(request, db, claims["sub"])
    await db.execute(
        text(
            "INSERT INTO user_sms_channels (user_id, hot_bills_only) VALUES (:uid, :hot) "
            "ON CONFLICT (user_id) DO UPDATE SET hot_bills_only = EXCLUDED.hot_bills_only"
        ),
        {"uid": user.id, "hot": body.hot_bills_only},
    )
    await db.commit()
    return sms_state(await _sms_row(db, user.id))


@router.delete("/me/sms")
async def delete_sms(request: Request, response: Response, db: DbSession, claims: Claims) -> dict:
    """Forget the number and its consent. The day's text count stays, so the
    cap cannot be reset by removing and re-adding a number."""
    _no_store(response)
    user = await request_user(request, db, claims["sub"])
    await db.execute(
        text(
            """
            UPDATE user_sms_channels SET
                phone_e164 = NULL, verified_at = NULL, opted_in_at = NULL, opted_out_at = NULL,
                verification_code_hash = NULL, verification_expires_at = NULL,
                verification_attempts = 0
            WHERE user_id = :uid
            """
        ),
        {"uid": user.id},
    )
    await db.commit()
    return sms_state(None)


# ── Inbound Twilio webhook ────────────────────────────────────────────────


def _keyword(body: str) -> str:
    return re.sub(r"[^A-Z]", "", (body or "").strip().upper())


def _public_url(request: Request) -> str:
    """The URL Twilio signed: the proxy's scheme and host, this path and query."""
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    query = f"?{request.url.query}" if request.url.query else ""
    return f"{proto}://{host.split(',')[0].strip()}{request.url.path}{query}"


def _twiml(message: str | None = None) -> Response:
    content = EMPTY_TWIML
    if message:
        content = EMPTY_TWIML.replace(
            "<Response>", f"<Response><Message>{escape(message)}</Message>"
        )
    return Response(content=content, media_type="application/xml", headers=NO_STORE)


@router.post("/webhooks/twilio/sms")
async def twilio_inbound_sms(request: Request, db: DbSession) -> Response:
    """STOP (and its synonyms) opts the sending number out of every account at
    once; START or UNSTOP opts it back in. Anything else is ignored. Twilio
    sends its own carrier-required reply, so ours is an empty TwiML document.
    HELP gets our help text, unless Twilio says it already replied
    (`OptOutType`, sent when Advanced Opt-Out is on).
    """
    raw = await request.body()
    if len(raw) > MAX_WEBHOOK_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large")
    params = parse_qsl(raw.decode("utf-8", "replace"), keep_blank_values=True)
    settings = get_settings()
    if not settings.twilio_auth_token:
        raise HTTPException(
            status_code=503,
            detail="Twilio webhook not configured",
        )
    url = settings.twilio_webhook_url or _public_url(request)
    if not valid_twilio_signature(
        settings.twilio_auth_token, url, params, request.headers.get("x-twilio-signature")
    ):
        raise HTTPException(status_code=403, detail="Invalid signature")
    form = dict(params)
    phone = normalize_us_phone(form.get("From", ""))
    keyword = _keyword(form.get("Body", ""))
    if phone and keyword in STOP_WORDS:
        await record_carrier_opt_out(db, phone)
        await db.commit()
    elif phone and keyword in START_WORDS:
        await db.execute(
            text(
                "UPDATE user_sms_channels SET opted_out_at = NULL, "
                "opted_in_at = CASE WHEN verified_at IS NOT NULL THEN now() ELSE opted_in_at END "
                "WHERE phone_e164 = :p"
            ),
            {"p": phone},
        )
        await db.commit()
    elif phone and keyword in HELP_WORDS and not form.get("OptOutType"):
        return _twiml(HELP_REPLY)
    return _twiml()


# ── /me/push-devices ──────────────────────────────────────────────────────


class DeviceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: Literal["ios", "android", "web"]
    token: str = Field(min_length=8, max_length=MAX_TOKEN_LEN)
    label: str | None = Field(default=None, max_length=80)


def _device_out(row: Any) -> dict:
    return {
        "id": str(row["id"]),
        "platform": row["platform"],
        "label": row["label"],
        "token_masked": mask_token(row["token"]),
        "active": row["active"],
        "created_at": row["created_at"].isoformat(),
        "updated_at": row["updated_at"].isoformat(),
    }


@router.get("/me/push-devices")
async def list_push_devices(
    request: Request, response: Response, db: DbSession, claims: Claims
) -> dict:
    _no_store(response)
    user = await request_user(request, db, claims["sub"])
    rows = (
        (
            await db.execute(
                text(
                    "SELECT id, platform, label, token, active, created_at, updated_at "
                    "FROM notification_devices WHERE user_id = :uid AND active "
                    "ORDER BY created_at, id"
                ),
                {"uid": user.id},
            )
        )
        .mappings()
        .all()
    )
    return {"devices": [_device_out(r) for r in rows], "count": len(rows)}


@router.post("/me/push-devices")
async def register_push_device(
    body: DeviceIn, request: Request, response: Response, db: DbSession, claims: Claims
) -> dict:
    _no_store(response)
    token = body.token.strip()
    if len(token) < 8 or any(c.isspace() or ord(c) < 32 for c in token):
        raise _err(422, "invalid_token", "That is not a push token.")
    label = (body.label or "").strip() or None
    user = await request_user(request, db, claims["sub"])
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"notification_devices:{user.id}"},
    )
    others = (
        await db.execute(
            text(
                "SELECT count(*) FROM notification_devices "
                "WHERE user_id = :uid AND active AND token <> :t"
            ),
            {"uid": user.id, "t": token},
        )
    ).scalar_one()
    if others >= MAX_DEVICES:
        await db.rollback()
        raise _err(409, "too_many_devices", f"Remove a device first (limit {MAX_DEVICES}).")
    # A token belongs to the account that registered it last: a phone handed
    # to someone else, or signed into another account, stops getting the
    # first account's alerts.
    await db.execute(
        text(
            "UPDATE notification_devices SET active = FALSE, invalidated_at = now(), "
            "updated_at = now() WHERE token = :t AND user_id <> :uid AND active"
        ),
        {"t": token, "uid": user.id},
    )
    row = (
        (
            await db.execute(
                text(
                    """
                    INSERT INTO notification_devices (user_id, platform, token, label)
                    VALUES (:uid, :platform, :t, :label)
                    ON CONFLICT (user_id, token) DO UPDATE SET
                        platform = EXCLUDED.platform,
                        label = coalesce(EXCLUDED.label, notification_devices.label),
                        active = TRUE,
                        invalidated_at = NULL,
                        updated_at = now()
                    RETURNING id, platform, label, token, active, created_at, updated_at,
                              (xmax = 0) AS inserted
                    """
                ),
                {"uid": user.id, "platform": body.platform, "t": token, "label": label},
            )
        )
        .mappings()
        .one()
    )
    await db.commit()
    response.status_code = 201 if row["inserted"] else 200
    return _device_out(row)


@router.delete("/me/push-devices/{device_id}", status_code=204)
async def delete_push_device(
    device_id: uuid.UUID, request: Request, db: DbSession, claims: Claims
) -> Response:
    user = await request_user(request, db, claims["sub"])
    result = await db.execute(
        text("DELETE FROM notification_devices WHERE id = :id AND user_id = :uid"),
        {"id": device_id, "uid": user.id},
    )
    await db.commit()
    if not result.rowcount:
        raise _err(404, "device_not_found", "No device of yours has that id.")
    return Response(status_code=204, headers=NO_STORE)
