"""Constant Contact for approved client reports: draft campaigns only.

An organization connects its own Constant Contact account once (OAuth 2.0
authorization code, through this server, so the browser never holds the client
secret or a token). After that anyone on staff can turn an approved report
into a draft email campaign in that account. A person then opens Constant
Contact, picks who gets it and sends it there. This service never sends,
schedules or test-sends anything, and never reads or writes contacts.

The send guard (`guard_request`) is the only way out to Constant Contact's API:
it allows a short list of read and draft calls and refuses everything else,
including every schedule, send and test path and any body that names a list,
segment or contact. Ported from the earlier app (earlier app
apps/api/src/constant-contact.ts), minus its allowlisted test sends.

Tokens are stored encrypted (AES-256-GCM, key CONSTANT_CONTACT_TOKEN_KEY, the
organization's owner key as associated data so a row cannot be moved to
another organization). They are never returned to the browser or logged.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import email_layout
from .config import Settings
from .report_docx import ReportDoc, blocks

CTCT_API = "https://api.cc.email/v3"
CTCT_AUTHORIZE = "https://authz.constantcontact.com/oauth2/default/v1/authorize"
CTCT_TOKEN = "https://authz.constantcontact.com/oauth2/default/v1/token"
CTCT_REVOKE = "https://authz.constantcontact.com/oauth2/default/v1/revoke"
# Sender addresses (account_read), draft campaigns (campaign_data), and a
# refresh token so the connection lasts (offline_access). No contact_data:
# nothing here reads contacts or lists.
CTCT_SCOPES = "account_read campaign_data offline_access"
STATE_TTL_S = 10 * 60
REFRESH_EARLY = timedelta(minutes=5)


class ConstantContactError(Exception):
    """An answer for the reader. `status` is the HTTP status to return."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class RoleError(ConstantContactError):
    """Constant Contact answered 403: the connected user's role lacks the privilege.

    A Campaign Creator can create drafts but cannot read sender addresses.
    """

    def __init__(self) -> None:
        super().__init__(
            403,
            "cc_role",
            "The connected Constant Contact user's role does not allow this. "
            "An Account Manager or Owner can.",
        )


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    client_id: str
    client_secret: str
    redirect_uri: str
    state_secret: str
    token_key: bytes
    return_url: str
    # Clerk org ids that may connect an account (CONSTANT_CONTACT_ORGS), as in the earlier app.
    orgs: frozenset[str] = frozenset()

    def allows(self, owner: str) -> bool:
        """True when the owner key `org:<clerk org id>` is on CONSTANT_CONTACT_ORGS."""
        return owner.startswith("org:") and owner[4:] in self.orgs


def config_from(settings: Settings) -> Config | None:
    """None unless every variable is set and sane; a partial setup never turns it on.

    CONSTANT_CONTACT_ORGS (comma-separated Clerk org ids) names the organizations
    that may connect, as the earlier app did; with none listed it stays off.
    """
    s = settings
    if not (
        s.constant_contact_client_id
        and s.constant_contact_client_secret
        and s.constant_contact_redirect_uri.startswith("https://")
        and len(s.constant_contact_state_secret) >= 32
        and s.constant_contact_return_url.startswith("https://")
    ):
        return None
    try:
        key = base64.b64decode(s.constant_contact_token_key, validate=True)
    except (ValueError, TypeError):
        return None
    if len(key) != 32:
        return None
    orgs = frozenset(
        o
        for o in (x.strip() for x in s.constant_contact_orgs.split(","))
        if re.fullmatch(r"org_[A-Za-z0-9]{10,60}", o)
    )
    if not orgs:
        return None
    return Config(
        client_id=s.constant_contact_client_id,
        client_secret=s.constant_contact_client_secret,
        redirect_uri=s.constant_contact_redirect_uri,
        state_secret=s.constant_contact_state_secret,
        token_key=key,
        return_url=s.constant_contact_return_url,
        orgs=orgs,
    )


# ---------------------------------------------------------------------------
# The guard
# ---------------------------------------------------------------------------

_ID = r"[A-Za-z0-9-]{1,64}"
_ALLOWED: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GET", re.compile(r"^/account/emails$")),
    ("POST", re.compile(r"^/emails$")),
)
_BLOCKED = re.compile(
    r"schedule|send|tests|/contacts\b|contact_lists|activities|segments|import|bulk", re.I
)
# Keys that would point a campaign at real people. Refused anywhere in a body.
_AUDIENCE_KEYS = frozenset(
    {"contact_list_ids", "segment_ids", "contact_ids", "list_ids", "contacts", "segments"}
)


def _audience_key(value: Any) -> str | None:
    if isinstance(value, list):
        for v in value:
            k = _audience_key(v)
            if k:
                return k
    elif isinstance(value, dict):
        for k, v in value.items():
            if k in _AUDIENCE_KEYS:
                return k
            inner = _audience_key(v)
            if inner:
                return inner
    return None


def guard_request(method: str, path: str, body: Any = None) -> None:
    """Raises unless the call is one of the allowed read or draft operations.

    Paths are relative to CTCT_API. Every API call goes through this first,
    so nothing reaches Constant Contact without passing it.
    """
    bare = path.split("?", 1)[0]
    m = method.upper()
    if _BLOCKED.search(bare) or not any(m == am and ap.match(bare) for am, ap in _ALLOWED):
        raise ConstantContactError(403, "cc_blocked", f"Blocked Constant Contact call: {m} {bare}")
    key = _audience_key(body)
    if key:
        raise ConstantContactError(
            403, "cc_blocked", f"Blocked Constant Contact call: {key} is never sent"
        )


# ---------------------------------------------------------------------------
# Token encryption
# ---------------------------------------------------------------------------


def seal(config: Config, owner: str, value: str) -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(config.token_key).encrypt(nonce, value.encode(), owner.encode())


def unseal(config: Config, owner: str, sealed: bytes) -> str:
    data = bytes(sealed)
    return AESGCM(config.token_key).decrypt(data[:12], data[12:], owner.encode()).decode()


# ---------------------------------------------------------------------------
# OAuth
# ---------------------------------------------------------------------------


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sign(config: Config, payload: str) -> str:
    return _b64(hmac.new(config.state_secret.encode(), payload.encode(), hashlib.sha256).digest())


def connect_state(config: Config, owner: str, user: str, now: float | None = None) -> str:
    """A signed, expiring state that binds the callback to the org and person who started it."""
    exp = int((now if now is not None else time.time()) + STATE_TTL_S)
    payload = _b64(
        json.dumps({"o": owner, "u": user, "e": exp, "n": secrets.token_urlsafe(9)}).encode()
    )
    return f"{payload}.{_sign(config, payload)}"


def read_state(config: Config, state: Any, now: float | None = None) -> tuple[str, str, int]:
    """The org, the person and when the state was issued (unix seconds)."""
    bad = ConstantContactError(400, "cc_state", "Invalid connection request. Start again.")
    if not isinstance(state, str) or state.count(".") != 1:
        raise bad
    payload, mac = state.split(".")
    if not hmac.compare_digest(_sign(config, payload), mac):
        raise bad
    try:
        v = json.loads(_unb64(payload))
    except ValueError:
        raise bad from None
    if not (
        isinstance(v.get("o"), str) and isinstance(v.get("u"), str) and isinstance(v.get("e"), int)
    ):
        raise bad
    if v["e"] < (now if now is not None else time.time()):
        raise ConstantContactError(400, "cc_state", "This connection link expired. Start again.")
    return v["o"], v["u"], v["e"] - STATE_TTL_S


def authorize_url(config: Config, state: str) -> str:
    q = urlencode(
        {
            "client_id": config.client_id,
            "redirect_uri": config.redirect_uri,
            "response_type": "code",
            "scope": CTCT_SCOPES,
            "state": state,
        }
    )
    return f"{CTCT_AUTHORIZE}?{q}"


@dataclass
class Tokens:
    access_token: str
    refresh_token: str
    expires_at: datetime


async def _token_request(config: Config, form: dict[str, str], http: httpx.AsyncClient) -> Tokens:
    basic = base64.b64encode(f"{config.client_id}:{config.client_secret}".encode()).decode()
    try:
        r = await http.post(
            CTCT_TOKEN,
            data=form,
            headers={"authorization": f"Basic {basic}", "accept": "application/json"},
            timeout=15.0,
        )
    except httpx.HTTPError:
        raise ConstantContactError(
            503, "cc_unavailable", "Constant Contact did not answer. Try again."
        ) from None
    if r.status_code != 200:
        raise ConstantContactError(
            409, "cc_reconnect", "Constant Contact did not accept the connection. Connect again."
        )
    try:
        v = r.json()
    except ValueError:
        v = None
    if not isinstance(v, dict):
        raise ConstantContactError(
            502, "cc_bad_token", "Constant Contact returned no usable token."
        )
    if not isinstance(v.get("access_token"), str) or not isinstance(v.get("refresh_token"), str):
        raise ConstantContactError(
            502, "cc_bad_token", "Constant Contact returned no usable token."
        )
    ttl = v.get("expires_in")
    ttl = ttl if isinstance(ttl, int) and ttl > 0 else 3600
    return Tokens(v["access_token"], v["refresh_token"], datetime.now(UTC) + timedelta(seconds=ttl))


async def exchange_code(config: Config, code: str, http: httpx.AsyncClient) -> Tokens:
    return await _token_request(
        config,
        {"grant_type": "authorization_code", "code": code, "redirect_uri": config.redirect_uri},
        http,
    )


async def refresh(config: Config, refresh_token: str, http: httpx.AsyncClient) -> Tokens:
    return await _token_request(
        config, {"grant_type": "refresh_token", "refresh_token": refresh_token}, http
    )


async def revoke(config: Config, refresh_token: str, http: httpx.AsyncClient) -> None:
    """Best effort: ask Constant Contact to end the grant. A failure leaves it to expire."""
    basic = base64.b64encode(f"{config.client_id}:{config.client_secret}".encode()).decode()
    with contextlib.suppress(httpx.HTTPError):
        await http.post(
            CTCT_REVOKE,
            data={"token": refresh_token, "token_type_hint": "refresh_token"},
            headers={"authorization": f"Basic {basic}"},
            timeout=10.0,
        )


# ---------------------------------------------------------------------------
# The API client (guarded)
# ---------------------------------------------------------------------------


async def call(
    http: httpx.AsyncClient, access_token: str, method: str, path: str, body: Any = None
) -> Any:
    guard_request(method, path, body)
    try:
        r = await http.request(
            method,
            f"{CTCT_API}{path}",
            headers={"authorization": f"Bearer {access_token}", "accept": "application/json"},
            **({"json": body} if body is not None else {}),
            timeout=20.0,
        )
    except httpx.HTTPError:
        raise ConstantContactError(
            503, "cc_unavailable", "Constant Contact did not answer. Nothing was made."
        ) from None
    if r.status_code == 401:
        raise ConstantContactError(
            409, "cc_reconnect", "Constant Contact access ended. Connect again."
        )
    if r.status_code == 403:
        raise RoleError()
    if r.status_code == 429:
        raise ConstantContactError(
            429, "cc_rate", "Constant Contact is busy. Try again in a minute."
        )
    if r.status_code >= 400:
        raise ConstantContactError(
            502, "cc_refused", f"Constant Contact refused the request ({r.status_code})."
        )
    if r.status_code == 204:
        return None
    try:
        return r.json()
    except ValueError:
        raise ConstantContactError(
            502, "cc_refused", "Constant Contact sent an answer that could not be read."
        ) from None


async def senders(http: httpx.AsyncClient, access_token: str) -> list[str] | None:
    """Confirmed sender addresses, or None when the connected role cannot read them."""
    try:
        v = await call(http, access_token, "GET", "/account/emails?confirm_status=CONFIRMED")
    except RoleError:
        return None
    return [
        e["email_address"]
        for e in (v or [])
        if isinstance(e, dict)
        and e.get("confirm_status") == "CONFIRMED"
        and isinstance(e.get("email_address"), str)
    ]


async def create_draft(
    http: httpx.AsyncClient,
    access_token: str,
    *,
    name: str,
    subject: str,
    from_name: str,
    from_email: str,
    body_html: str,
    head_html: str = "",
) -> tuple[str, str]:
    """A custom-code email campaign with no recipients. Returns (campaign id, activity id)."""
    # Constant Contact asks for its tracking tag inside <body>.
    head = f"<head>{head_html}</head>" if head_html else ""
    doc = f"<html>{head}<body>[[trackingImage]]{body_html}</body></html>"
    v = await call(
        http,
        access_token,
        "POST",
        "/emails",
        {
            "name": name[:80],
            "email_campaign_activities": [
                {
                    "format_type": 5,
                    "from_name": from_name[:100],
                    "from_email": from_email,
                    "reply_to_email": from_email,
                    "subject": subject[:200],
                    "html_content": doc,
                }
            ],
        },
    )
    campaign = (v or {}).get("campaign_id")
    activity = next(
        (
            a.get("campaign_activity_id")
            for a in (v or {}).get("campaign_activities") or []
            if a.get("role") == "primary_email"
        ),
        None,
    )
    if not isinstance(campaign, str) or not isinstance(activity, str):
        raise ConstantContactError(502, "cc_no_draft", "Constant Contact did not return the draft.")
    return campaign, activity


# ---------------------------------------------------------------------------
# The email body
# ---------------------------------------------------------------------------

_URL_LINE = re.compile(r"^https://\S+$")
_SANS = "Helvetica, Arial, sans-serif"
_SERIF = "Georgia, 'Times New Roman', serif"


def report_email_html(doc: ReportDoc, layout: dict | None = None) -> str:
    """The approved report as an email body: inline styles, no scripts.

    One 640 px column, or, when the organization has an email layout
    (email_layout.py), the report inside that frame in the layout's own type.
    """

    def line(s: str) -> str:
        e = html.escape(s, quote=True)
        return (
            f'<a href="{e}" style="color:#1f1d1a;text-decoration:underline">{e}</a>'
            if _URL_LINE.match(s.strip())
            else e
        )

    out: list[str] = []
    if layout:
        link = layout["color"]
        for b in blocks(doc):
            text = "<br>".join(line(x) for x in b.text.split("\n")).replace(
                "color:#1f1d1a;text-decoration:underline", f"color:{link};text-decoration:underline"
            )
            if b.kind == "title":
                out.append(
                    f'<h1 style="font-family:{email_layout.FONT};color:#111111;font-size:26px;font-weight:bold;line-height:32px;margin:0">{text}</h1>'
                )
            elif b.kind == "subtitle":
                out.append(
                    f'<p style="font-family:{email_layout.BODY_FONT};color:#444444;font-size:15px;line-height:21px;margin:6px 0 0">{text}</p>'
                )
            elif b.kind == "heading":
                out.append(
                    f'<h2 style="font-family:{email_layout.FONT};color:#111111;font-size:18px;font-weight:bold;line-height:24px;margin:24px 0 6px;padding-top:14px;border-top:1px solid #e3e3e3">{text}</h2>'
                )
            else:
                out.append(
                    f'<p style="font-family:{email_layout.BODY_FONT};color:#222222;font-size:15px;line-height:23px;margin:0 0 12px">{text}</p>'
                )
        return email_layout.frame(layout, "".join(out))
    for b in blocks(doc):
        text = "<br>".join(line(x) for x in b.text.split("\n"))
        if b.kind == "title":
            out.append(
                f'<h1 style="font-family:{_SERIF};font-size:28px;line-height:34px;font-weight:normal;color:#1f1d1a;margin:0 0 8px">{text}</h1>'
            )
        elif b.kind == "subtitle":
            out.append(
                f'<p style="font-family:{_SANS};font-size:13px;line-height:19px;color:#5c574f;margin:0 0 24px">{text}</p>'
            )
        elif b.kind == "heading":
            out.append(
                f'<h2 style="font-family:{_SANS};font-size:13px;line-height:18px;letter-spacing:0.06em;text-transform:uppercase;color:#5c574f;font-weight:bold;margin:28px 0 10px;padding-top:12px;border-top:1px solid #d9d4ca">{text}</h2>'
            )
        else:
            out.append(
                f'<p style="font-family:{_SERIF};font-size:16px;line-height:25px;color:#1f1d1a;margin:0 0 14px">{text}</p>'
            )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr><td align="center">'
        '<table role="presentation" width="640" cellpadding="0" cellspacing="0" border="0" style="max-width:640px;width:100%">'
        f'<tr><td style="padding:24px">{"".join(out)}</td></tr></table></td></tr></table>'
    )
