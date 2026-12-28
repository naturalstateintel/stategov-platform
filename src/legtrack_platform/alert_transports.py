"""Provider seams for text and push alerts (docs/specs/unified-alert-control.md, Wave 3).

Everything that talks to Twilio or a push provider lives here, behind small
callables the API (api/alert_channels.py) and the router's adapters
(workers/notification_router.py) take as arguments, so tests plug in fakes and
nothing in the suite leaves the process.

- `normalize_us_phone`: the one phone format the product accepts, US E.164
  (`+1` and ten NANP digits).
- `send_sms`: Twilio's Messages API when TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN
  and TWILIO_FROM_NUMBER are all set; otherwise a dry run that sends nothing
  and says so. It refuses any number SMS_SEND_TO does not allow, whoever calls.
- `twilio_signature` / `valid_twilio_signature`: the X-Twilio-Signature check
  (HMAC-SHA1 over the URL and the sorted form parameters, base64).
- `ExpoPushTransport`: Expo's push API, which needs no key. Each message gets
  one `PushResult`; Expo's `DeviceNotRegistered` marks the token invalid, so
  the adapter deactivates that device. APNs, FCM and Web Push tokens have no
  transport yet and come back as an error the adapter retries.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

import httpx

from .config import get_settings

logger = logging.getLogger(__name__)

# ── Phone numbers ─────────────────────────────────────────────────────────

# NANP: area code and exchange each start 2-9.
_US_E164 = re.compile(r"^\+1[2-9]\d{2}[2-9]\d{6}$")
_PHONE_PUNCTUATION = re.compile(r"[\s\-().]")


def normalize_us_phone(raw: object) -> str | None:
    """`raw` as `+1XXXXXXXXXX`, or None when it is not a valid US number.

    Spaces, dashes, dots and parentheses are dropped; a bare ten-digit number
    or one starting `1` gets its `+1`. Anything else (letters, extensions,
    other country codes) is refused rather than guessed at.
    """
    if not isinstance(raw, str) or len(raw) > 32:
        return None
    s = _PHONE_PUNCTUATION.sub("", raw.strip())
    if re.fullmatch(r"\d{10}", s):
        s = "+1" + s
    elif re.fullmatch(r"1\d{10}", s):
        s = "+" + s
    return s if _US_E164.match(s) else None


def mask_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    digits = re.sub(r"\D", "", phone)
    return f"***-***-{digits[-4:]}" if len(digits) >= 4 else "***"


def mask_token(token: str | None) -> str:
    """A push token shown back to its owner: enough to tell devices apart, never usable."""
    if not token:
        return ""
    tail = token[-6:] if len(token) > 12 else ""
    return f"…{tail}" if tail else "…"


# ── SMS ───────────────────────────────────────────────────────────────────

TWILIO_API = "https://api.twilio.com/2010-04-01"
# Twilio refuses a number that texted STOP to this sender with error 21610.
TWILIO_UNSUBSCRIBED = 21610


@dataclass(frozen=True)
class SmsResult:
    ok: bool
    provider_id: str | None = None
    error: str | None = None
    dry_run: bool = False
    # The carrier or Twilio says this number has opted out (21610).
    opted_out: bool = False
    # Twilio may have accepted the text before the connection or its server
    # failed. Sending again could text the person twice, so nobody retries it.
    uncertain: bool = False


SmsSender = Callable[[str, str], Awaitable[SmsResult]]


def twilio_configured() -> bool:
    s = get_settings()
    return bool(s.twilio_account_sid and s.twilio_auth_token and s.twilio_from_number)


def _send_to() -> frozenset[str] | None:
    """SMS_SEND_TO as a set of numbers; None for everyone; empty for nobody."""
    raw = get_settings().sms_send_to.strip()
    if raw == "*":
        return None
    entries = [x for x in (part.strip() for part in raw.split(",")) if x]
    phones = [normalize_us_phone(x) for x in entries]
    if any(p is None for p in phones):
        logger.error("sms: SMS_SEND_TO holds an entry that is not a US number; texting nobody")
        return frozenset()
    return frozenset(p for p in phones if p)


def sms_live() -> bool:
    """Texts can leave at all: Twilio is configured and SMS_SEND_TO names someone."""
    allowed = _send_to()
    return twilio_configured() and (allowed is None or bool(allowed))


def sms_open_to_all() -> bool:
    """SMS_SEND_TO is `*`."""
    return _send_to() is None


def sms_allowed(phone: str) -> bool:
    """SMS_SEND_TO lets StateGov text this number."""
    allowed = _send_to()
    return allowed is None or phone in allowed


async def send_sms(to: str, body: str) -> SmsResult:
    """Send one text through Twilio, or a dry run when Twilio is not configured.

    The body is never logged: it may carry a verification code.
    """
    s = get_settings()
    if not sms_allowed(to):
        logger.warning("sms: SMS_SEND_TO does not allow %s; not sent", mask_phone(to))
        return SmsResult(ok=False, error="not_allowlisted")
    if not twilio_configured():
        logger.info("sms: Twilio not configured; dry run to %s", mask_phone(to))
        return SmsResult(ok=True, dry_run=True)
    url = f"{TWILIO_API}/Accounts/{s.twilio_account_sid}/Messages.json"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                url,
                data={"To": to, "From": s.twilio_from_number, "Body": body},
                auth=(s.twilio_account_sid, s.twilio_auth_token),
            )
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
        # The request never left, so trying again cannot send it twice.
        logger.warning("sms: could not reach Twilio: %s", type(exc).__name__)
        return SmsResult(ok=False, error="transport_error")
    except httpx.HTTPError as exc:
        logger.warning("sms: Twilio did not answer: %s", type(exc).__name__)
        return SmsResult(ok=False, error="send_uncertain", uncertain=True)
    if resp.status_code >= 500:
        logger.warning("sms: Twilio answered %s", resp.status_code)
        return SmsResult(ok=False, error="send_uncertain", uncertain=True)
    if resp.status_code in (200, 201):
        return SmsResult(ok=True, provider_id=(resp.json() or {}).get("sid"))
    try:
        detail = resp.json() or {}
    except ValueError:
        detail = {}
    code = detail.get("code")
    logger.warning("sms: Twilio refused a message (%s, code %s)", resp.status_code, code)
    return SmsResult(
        ok=False,
        error=f"twilio_{code or resp.status_code}",
        opted_out=code == TWILIO_UNSUBSCRIBED,
    )


def twilio_signature(auth_token: str, url: str, params: Iterable[tuple[str, str]]) -> str:
    """X-Twilio-Signature for a form POST: base64(HMAC-SHA1(url + sorted key+value pairs))."""
    payload = url + "".join(k + v for k, v in sorted(params))
    digest = hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def valid_twilio_signature(
    auth_token: str, url: str, params: Iterable[tuple[str, str]], signature: str | None
) -> bool:
    if not signature:
        return False
    expected = twilio_signature(auth_token, url, params)
    return hmac.compare_digest(expected, signature)


# ── Push ──────────────────────────────────────────────────────────────────

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
EXPO_BATCH = 100
_EXPO_TOKEN = re.compile(r"^Expo(?:nent)?PushToken\[[A-Za-z0-9_\-:.]{8,160}\]$")


@dataclass(frozen=True)
class PushMessage:
    device_id: object
    platform: str
    token: str
    title: str
    body: str
    url: str | None = None


@dataclass(frozen=True)
class PushResult:
    ok: bool
    provider_id: str | None = None
    error: str | None = None
    # The provider says the token is gone (uninstalled, expired, revoked).
    invalid_token: bool = False


PushTransport = Callable[[list[PushMessage]], Awaitable[list[PushResult]]]


def is_expo_token(token: str) -> bool:
    return bool(_EXPO_TOKEN.match(token or ""))


class ExpoPushTransport:
    """Expo's push service, which fronts APNs and FCM for the StateGov app."""

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client

    async def __call__(self, messages: list[PushMessage]) -> list[PushResult]:
        results: list[PushResult | None] = [None] * len(messages)
        expo = [(i, m) for i, m in enumerate(messages) if is_expo_token(m.token)]
        for i, m in enumerate(messages):
            if not is_expo_token(m.token):
                results[i] = PushResult(ok=False, error=f"no_transport:{m.platform}")
        client = self._client or httpx.AsyncClient(timeout=15.0)
        try:
            for start in range(0, len(expo), EXPO_BATCH):
                chunk = expo[start : start + EXPO_BATCH]
                body = [
                    {
                        "to": m.token,
                        "title": m.title,
                        "body": m.body,
                        "sound": "default",
                        **({"data": {"url": m.url}} if m.url else {}),
                    }
                    for _i, m in chunk
                ]
                try:
                    resp = await client.post(
                        EXPO_PUSH_URL,
                        json=body,
                        headers={"Accept": "application/json"},
                    )
                    resp.raise_for_status()
                    tickets = resp.json().get("data") or []
                except (httpx.HTTPError, ValueError) as exc:
                    logger.warning("push: Expo request failed: %s", type(exc).__name__)
                    tickets = []
                for n, (i, _m) in enumerate(chunk):
                    ticket = tickets[n] if n < len(tickets) and isinstance(tickets[n], dict) else None
                    results[i] = expo_result(ticket)
        finally:
            if self._client is None:
                await client.aclose()
        return [r or PushResult(ok=False, error="no_result") for r in results]


def expo_result(ticket: dict | None) -> PushResult:
    """One Expo ticket (or receipt) as a PushResult."""
    if ticket is None:
        return PushResult(ok=False, error="no_ticket")
    if ticket.get("status") == "ok":
        return PushResult(ok=True, provider_id=ticket.get("id"))
    code = (ticket.get("details") or {}).get("error") or "error"
    # Only DeviceNotRegistered is about the token. InvalidCredentials and the
    # rest are about our setup or the message, and must not drop a device.
    return PushResult(
        ok=False, error=f"expo:{code}", invalid_token=code == "DeviceNotRegistered"
    )
