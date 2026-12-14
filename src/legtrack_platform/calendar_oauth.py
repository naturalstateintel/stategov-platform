"""One-click calendar connect: OAuth with Microsoft and Google (read overlay
and live write sync into a dedicated secondary "StateGov" calendar).

The reader's calendar comes in one of two ways: a pasted private ICS address
(api/calendar.py) or an OAuth connection made here. This module holds the
provider details, the signed state, the token calls, the read mapping to
`ExternalEvent`, and the write calls that create and keep a dedicated
secondary "StateGov" calendar up to date without ever editing or deleting the
reader's own events.

Outlook is Microsoft Graph on the `common` tenant, so work, school and
personal Microsoft accounts all work. Google is Calendar API v3 (primary
read-only via `calendar.events.owned.readonly`, plus secondary app-created
calendar write via `calendar.app.created`). Both use authorization code + PKCE.

Secrets: the refresh token and the cached access token are stored as Fernet
ciphertext under CALENDAR_TOKEN_KEY. The PKCE verifier rides inside the state,
which is the same Fernet: authenticated, so a changed state fails to open, and
encrypted, so the verifier never shows in a URL in the clear. No token, code
or state is ever logged or returned.

The callback saves nothing to the reader's account. Anyone can start a sign-in
and hand its URL to someone else (login CSRF), so the callback only parks the
tokens behind a short single-use ticket and sends it back to the app. The app
completes with its own session and the flow ID it kept from start; the
connection is saved only when that session is the one that started the flow.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import jwt
from cryptography.fernet import Fernet, InvalidToken

from .config import get_settings
from .ics import AR_TZ, MAX_EXTERNAL_EVENTS, ExternalEvent, undash

logger = logging.getLogger(__name__)

STATE_TTL_S = 600
# How long a parked sign-in waits for the app to complete it.
TICKET_TTL_S = 300
# Refresh this long before the provider's stated expiry.
EXPIRY_SKEW_S = 120
HTTP_TIMEOUT_S = 15.0
PAGE_SIZE = 250
MAX_PAGES = 8

# Short codes the callback puts in `cal=error&code=<code>` and the read path
# puts in `error`.
DENIED = "denied"
BAD_STATE = "bad_state"
EXPIRED = "expired"
NOT_CONFIGURED = "not_configured"
EXCHANGE_FAILED = "exchange_failed"
NO_CALENDAR_ACCESS = "no_calendar_access"
RECONNECT = "reconnect"
UNREACHABLE = "unreachable"
BAD_TICKET = "bad_ticket"

# Where the callback sends a reader who started in the phone apps: the apps'
# own deep link, so the app's WebView completes with its own session.
APP_RETURN = "stategovone://calendar"

# Google answers 403, not 429, when a quota runs out; those pass.
QUOTA_REASONS = frozenset(
    {"ratelimitexceeded", "userratelimitexceeded", "quotaexceeded", "dailylimitexceeded",
     "rate_limit_exceeded", "user_rate_limit_exceeded"}
)


@dataclass(frozen=True)
class Provider:
    name: str
    host: str
    authorize_url: str
    token_url: str
    # Narrow read-only scope (used when only overlaying the reader's calendar).
    scope: str
    # Push-only scope: creates and manages StateGov's dedicated secondary
    # "StateGov" calendar. For Google this is strictly non-sensitive
    # (`calendar.app.created`), avoiding the unverified sensitive-scope prompt.
    push_scope: str
    # Combined read + push scope.
    write_scope: str
    auth_params: tuple[tuple[str, str], ...]
    # The grant must include at least one of calendar_scope / write_calendar_scope.
    calendar_scope: str
    write_calendar_scope: str


PROVIDERS: dict[str, Provider] = {
    "outlook": Provider(
        name="outlook",
        host="outlook.office.com",
        authorize_url="https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        token_url="https://login.microsoftonline.com/common/oauth2/v2.0/token",
        scope="offline_access Calendars.Read User.Read openid email",
        push_scope="offline_access Calendars.ReadWrite User.Read openid email",
        write_scope="offline_access Calendars.ReadWrite User.Read openid email",
        auth_params=(("response_mode", "query"), ("prompt", "select_account")),
        calendar_scope="calendars.read",
        write_calendar_scope="calendars.readwrite",
    ),
    "google": Provider(
        name="google",
        host="calendar.google.com",
        authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
        token_url="https://oauth2.googleapis.com/token",
        scope="openid email https://www.googleapis.com/auth/calendar.events.owned.readonly",
        push_scope="openid email https://www.googleapis.com/auth/calendar.app.created",
        write_scope=(
            "openid email "
            "https://www.googleapis.com/auth/calendar.events.owned.readonly "
            "https://www.googleapis.com/auth/calendar.app.created"
        ),
        auth_params=(
            ("access_type", "offline"),
            ("prompt", "consent"),
            ("include_granted_scopes", "true"),
        ),
        calendar_scope="https://www.googleapis.com/auth/calendar.events.owned.readonly",
        write_calendar_scope="https://www.googleapis.com/auth/calendar.app.created",
    ),
}
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GRAPH_CALENDAR_VIEW = "https://graph.microsoft.com/v1.0/me/calendarView"
GRAPH_CALENDARS = "https://graph.microsoft.com/v1.0/me/calendars"
GOOGLE_EVENTS = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
GOOGLE_CALENDARS = "https://www.googleapis.com/calendar/v3/calendars"
SECONDARY_CALENDAR_NAME = "StateGov"


class OAuthError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class UnauthorizedError(Exception):
    """The provider refused the access token (401); refresh and try once more."""


class CalendarNotFoundError(Exception):
    """The secondary StateGov calendar was deleted by the user; recreate it."""


class EventNotFoundError(Exception):
    """A previously pushed event was deleted by the user; recreate it."""


# ---------------------------------------------------------------------------
# Configuration and encryption
# ---------------------------------------------------------------------------


def credentials(name: str) -> tuple[str, str] | None:
    s = get_settings()
    pair = {
        "outlook": (s.ms_calendar_client_id, s.ms_calendar_client_secret),
        "google": (s.google_calendar_client_id, s.google_calendar_client_secret),
    }.get(name)
    if not pair or not pair[0].strip() or not pair[1].strip():
        return None
    return pair[0].strip(), pair[1].strip()


@lru_cache(maxsize=4)
def _fernet_for(key: str) -> Fernet | None:
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        logger.warning("CALENDAR_TOKEN_KEY is set but is not a Fernet key")
        return None


def fernet() -> Fernet | None:
    key = get_settings().calendar_token_key.strip()
    return _fernet_for(key) if key else None


def configured() -> list[str]:
    """Providers whose start endpoint will work, in display order."""
    if fernet() is None:
        return []
    return [name for name in PROVIDERS if credentials(name) is not None]


def encrypt(value: str) -> str:
    f = fernet()
    if f is None:
        raise OAuthError(NOT_CONFIGURED)
    return f.encrypt(value.encode("utf-8")).decode("ascii")


def decrypt(value: str) -> str:
    f = fernet()
    if f is None:
        raise OAuthError(NOT_CONFIGURED)
    try:
        return f.decrypt(value.encode("ascii")).decode("utf-8")
    except InvalidToken:
        # The key was rotated: the stored token cannot be read, so the reader
        # has to connect again.
        raise OAuthError(RECONNECT) from None


def redirect_base() -> str:
    return get_settings().oauth_redirect_base.rstrip("/")


def redirect_uri(name: str) -> str:
    return f"{redirect_base()}/oauth/calendar/{name}/callback"


# ---------------------------------------------------------------------------
# State and PKCE
# ---------------------------------------------------------------------------


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def new_flow() -> tuple[str, str]:
    """(flow_id, its digest). The app keeps the flow ID; the state carries
    only the digest."""
    flow = secrets.token_urlsafe(24)
    return flow, digest(flow)


def new_ticket() -> tuple[str, str]:
    """(ticket, its digest). The ticket goes to the app; only the digest is
    stored."""
    ticket = secrets.token_urlsafe(24)
    return ticket, digest(ticket)


@dataclass(frozen=True)
class State:
    user_id: uuid.UUID
    verifier: str
    flow_hash: str
    app: bool
    want_push: bool = False
    push_scope: str = "tracked"
    org_id: str | None = None


def make_state(
    user_id: uuid.UUID,
    name: str,
    flow_hash: str = "",
    app: bool = False,
    now: float | None = None,
    *,
    want_push: bool = False,
    push_scope: str = "tracked",
    org_id: str | None = None,
) -> tuple[str, str]:
    """(state, code_challenge). The state carries the user, the provider, the
    PKCE verifier, the flow digest, push intent and where to return, encrypted
    and signed; it opens for STATE_TTL_S."""
    f = fernet()
    if f is None:
        raise OAuthError(NOT_CONFIGURED)
    verifier = secrets.token_urlsafe(64)
    data: dict[str, object] = {
        "k": "cal-oauth",
        "u": str(user_id),
        "p": name,
        "v": verifier,
        "f": flow_hash,
        "a": 1 if app else 0,
        "n": secrets.token_hex(8),
    }
    if want_push:
        data["w"] = 1
        data["s"] = "all" if push_scope == "all" else "tracked"
    if org_id:
        data["o"] = org_id
    payload = json.dumps(data, separators=(",", ":")).encode("utf-8")
    token = f.encrypt_at_time(payload, int(now if now is not None else time.time()))
    return token.decode("ascii"), _challenge(verifier)


def read_state(state: str, name: str, now: float | None = None) -> State:
    """The State inside a state string made by make_state for this provider.
    Raises OAuthError(BAD_STATE) when it was changed or is for another
    provider, OAuthError(EXPIRED) when it is older than STATE_TTL_S."""
    f = fernet()
    if f is None:
        raise OAuthError(NOT_CONFIGURED)
    try:
        raw = state.encode("ascii")
        payload = json.loads(f.decrypt(raw))
        issued = f.extract_timestamp(raw)
    except (InvalidToken, UnicodeEncodeError, ValueError):
        raise OAuthError(BAD_STATE) from None
    at = now if now is not None else time.time()
    if at - issued > STATE_TTL_S or issued - at > 60:
        raise OAuthError(EXPIRED)
    if not isinstance(payload, dict) or payload.get("k") != "cal-oauth" or payload.get("p") != name:
        raise OAuthError(BAD_STATE)
    try:
        raw_scope = payload.get("s")
        raw_org = payload.get("o")
        return State(
            user_id=uuid.UUID(str(payload["u"])),
            verifier=str(payload["v"]),
            flow_hash=str(payload["f"]),
            app=payload.get("a") == 1,
            want_push=payload.get("w") == 1,
            push_scope="all" if raw_scope == "all" else "tracked",
            org_id=str(raw_org) if isinstance(raw_org, str) and raw_org else None,
        )
    except (KeyError, ValueError):
        raise OAuthError(BAD_STATE) from None


def authorize_url(
    name: str,
    state: str,
    challenge: str,
    *,
    write: bool = False,
    mode: str | None = None,
) -> str:
    p = PROVIDERS[name]
    creds = credentials(name)
    if creds is None:
        raise OAuthError(NOT_CONFIGURED)
    effective_mode = mode or ("both" if write else "read")
    chosen_scope = (
        p.push_scope
        if effective_mode == "push"
        else p.write_scope
        if effective_mode == "both"
        else p.scope
    )
    params = {
        "client_id": creds[0],
        "response_type": "code",
        "redirect_uri": redirect_uri(name),
        "scope": chosen_scope,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        **dict(p.auth_params),
    }
    return f"{p.authorize_url}?{urlencode(params)}"


# ---------------------------------------------------------------------------
# Token calls
# ---------------------------------------------------------------------------


def _default_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=False)


# Tests swap this for a client on an httpx.MockTransport.
http_client: Callable[[], httpx.AsyncClient] = _default_client


@dataclass
class Tokens:
    access_token: str
    expires_at: datetime
    refresh_token: str | None
    email: str | None
    can_read: bool = True
    can_write: bool = False


def _email_from_id_token(id_token: str | None) -> str | None:
    # The ID token came straight from the provider's token endpoint over TLS,
    # so its signature need not be checked to read the address (OIDC Core
    # 3.1.3.7); it is shown to the reader, never used to decide access.
    if not id_token:
        return None
    try:
        claims = jwt.decode(id_token, options={"verify_signature": False})
    except jwt.PyJWTError:
        return None
    for key in ("email", "preferred_username", "upn"):
        v = claims.get(key)
        if isinstance(v, str) and "@" in v:
            return v.strip()[:320]
    return None


def _tokens(body: dict, now: datetime) -> Tokens:
    access = body.get("access_token")
    if not isinstance(access, str) or not access:
        raise OAuthError(EXCHANGE_FAILED)
    try:
        expires_in = int(body.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600
    refresh = body.get("refresh_token")
    return Tokens(
        access_token=access,
        expires_at=now + timedelta(seconds=max(60, expires_in)),
        refresh_token=refresh if isinstance(refresh, str) and refresh else None,
        email=_email_from_id_token(body.get("id_token")),
    )


async def _token_call(name: str, form: dict[str, str]) -> dict:
    p = PROVIDERS[name]
    creds = credentials(name)
    if creds is None:
        raise OAuthError(NOT_CONFIGURED)
    data = {"client_id": creds[0], "client_secret": creds[1], **form}
    try:
        async with http_client() as client:
            r = await client.post(p.token_url, data=data, headers={"Accept": "application/json"})
    except httpx.HTTPError:
        logger.info("calendar oauth: %s token endpoint unreachable", name)
        raise OAuthError(UNREACHABLE) from None
    try:
        body = r.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if r.status_code >= 400:
        err = str(body.get("error") or r.status_code)
        logger.info("calendar oauth: %s token call refused: %s", name, err[:64])
        if err == "invalid_grant":
            raise OAuthError(RECONNECT)
        raise OAuthError(UNREACHABLE if r.status_code >= 500 else EXCHANGE_FAILED)
    return body


def seal_tokens(tokens: Tokens) -> str:
    """Tokens as Fernet ciphertext, for a parked sign-in."""
    return encrypt(
        json.dumps(
            {
                "a": tokens.access_token,
                "x": tokens.expires_at.isoformat(),
                "r": tokens.refresh_token,
                "e": tokens.email,
                "rd": bool(tokens.can_read),
                "w": bool(tokens.can_write),
            }
        )
    )


def open_tokens(sealed: str) -> Tokens:
    raw = json.loads(decrypt(sealed))
    return Tokens(
        access_token=raw["a"],
        expires_at=datetime.fromisoformat(raw["x"]),
        refresh_token=raw["r"],
        email=raw["e"],
        can_read=bool(raw.get("rd", True)),
        can_write=bool(raw.get("w", False)),
    )


def _has_scope(granted: str, target: str) -> bool:
    return any(t == target or t.endswith("/" + target) for t in granted.lower().split())


async def exchange_code(
    name: str, code: str, verifier: str, *, want_write: bool = False
) -> Tokens:
    try:
        body = await _token_call(
            name,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri(name),
                "code_verifier": verifier,
            },
        )
    except OAuthError as exc:
        # A spent or bad code reads invalid_grant too; at the callback that is
        # a failed exchange, not a lost connection.
        raise OAuthError(EXCHANGE_FAILED if exc.code == RECONNECT else exc.code) from None
    granted = body.get("scope")
    p = PROVIDERS[name]
    can_read = True
    can_write = False
    if isinstance(granted, str):
        has_read = _has_scope(granted, p.calendar_scope)
        has_write = _has_scope(granted, p.write_calendar_scope)
        # Outlook Calendars.ReadWrite implies read access too; Google's
        # calendar.app.created is write-only on StateGov's secondary calendar.
        if not (has_read or has_write):
            logger.info("calendar oauth: %s grant has no calendar scope", name)
            raise OAuthError(NO_CALENDAR_ACCESS)
        can_write = has_write
        can_read = has_read or (name == "outlook" and has_write)
    else:
        can_write = want_write
    tokens = _tokens(body, datetime.now(UTC))
    tokens.can_read = can_read
    tokens.can_write = can_write
    if tokens.refresh_token is None:
        # Without a refresh token the connection dies within the hour.
        logger.info("calendar oauth: %s returned no refresh token", name)
        raise OAuthError(EXCHANGE_FAILED)
    return tokens


async def refresh(name: str, refresh_token: str, *, write: bool = False) -> Tokens:
    """New access token. Raises OAuthError(RECONNECT) on invalid_grant (the
    reader revoked access or the grant expired)."""
    form = {"grant_type": "refresh_token", "refresh_token": refresh_token}
    if name == "outlook":
        p = PROVIDERS[name]
        form["scope"] = p.write_scope if write else p.scope
    body = await _token_call(name, form)
    tokens = _tokens(body, datetime.now(UTC))
    granted = body.get("scope")
    if isinstance(granted, str):
        tokens.can_write = _has_scope(granted, PROVIDERS[name].write_calendar_scope)
    else:
        tokens.can_write = write
    return tokens


async def revoke(name: str, token: str) -> None:
    """Best effort: Google revokes the grant. Microsoft has no revoke endpoint
    for an app's refresh token; the reader removes the app from their account."""
    if name != "google":
        return
    try:
        async with http_client() as client:
            await client.post(GOOGLE_REVOKE_URL, data={"token": token}, timeout=5.0)
    except httpx.HTTPError:
        logger.info("calendar oauth: google revoke unreachable")


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


def _event_key(uid: str, start_s: str) -> str:
    # The same key the ICS path uses (ics.expand_events).
    return hashlib.sha256(f"{uid}|{start_s}".encode()).hexdigest()[:20]


def _clean(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    return undash(s) or None


_FRACTION = re.compile(r"(\.\d+)")


def _parse_dt(value: str, tz_name: str | None) -> datetime | None:
    """An ISO date-time; Graph sends seven fractional digits and a separate
    zone name, Google an offset."""
    if not isinstance(value, str) or not value:
        return None
    text = _FRACTION.sub(lambda m: m.group(1)[:7], value.strip()).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        try:
            dt = datetime.fromisoformat(text[:19])
        except ValueError:
            return None
    if dt.tzinfo is None:
        tz = UTC
        if tz_name and tz_name.upper() != "UTC":
            try:
                tz = ZoneInfo(tz_name)
            except (ZoneInfoNotFoundError, ValueError):
                tz = UTC
        dt = dt.replace(tzinfo=tz)
    return dt


def _parse_day(value: object) -> date | None:
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _timed(uid: str, title, location, start: datetime, end: datetime | None) -> ExternalEvent:
    s_local = start.astimezone(AR_TZ)
    e_local = end.astimezone(AR_TZ) if end is not None else None
    if e_local is not None and e_local <= s_local:
        e_local = None
    start_s = s_local.isoformat()
    return ExternalEvent(
        id=_event_key(uid, start_s),
        title=_clean(title),
        start=start_s,
        end=e_local.isoformat() if e_local else None,
        all_day=False,
        location=_clean(location),
    )


def _all_day(uid: str, title, location, first: date, end_excl: date | None) -> ExternalEvent:
    # Both providers give an all-day end as the day after; report the last day.
    last = end_excl - timedelta(days=1) if end_excl is not None and end_excl > first else first
    start_s = first.isoformat()
    return ExternalEvent(
        id=_event_key(uid, start_s),
        title=_clean(title),
        start=start_s,
        end=last.isoformat(),
        all_day=True,
        location=_clean(location),
    )


def _graph_day(bound: dict, zone: object) -> date | None:
    """The calendar date of a Graph all-day bound. Graph sends it as the
    event's own midnight shifted into UTC (an event made at UTC+2 starts at
    22:00 the day before), so read it in the event's original zone when that
    is a zone name we know, else round to the nearest midnight, which is right
    for every offset from UTC-11 to UTC+12."""
    dt = _parse_dt(bound.get("dateTime"), bound.get("timeZone"))
    if dt is None:
        return None
    if isinstance(zone, str) and zone.upper() != "UTC":
        try:
            return dt.astimezone(ZoneInfo(zone)).date()
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return (dt + timedelta(hours=12)).date()


def map_graph_event(ev: dict) -> ExternalEvent | None:
    if not isinstance(ev, dict) or ev.get("isCancelled"):
        return None
    uid = str(ev.get("iCalUId") or ev.get("id") or "")
    start, end = ev.get("start") or {}, ev.get("end") or {}
    loc = (ev.get("location") or {}).get("displayName") if isinstance(ev.get("location"), dict) else None
    if ev.get("isAllDay"):
        first = _graph_day(start, ev.get("originalStartTimeZone"))
        if first is None:
            return None
        last = _graph_day(end, ev.get("originalEndTimeZone"))
        return _all_day(uid, ev.get("subject"), loc, first, last)
    s = _parse_dt(start.get("dateTime"), start.get("timeZone"))
    if s is None:
        return None
    return _timed(uid, ev.get("subject"), loc, s, _parse_dt(end.get("dateTime"), end.get("timeZone")))


def map_google_event(ev: dict) -> ExternalEvent | None:
    if not isinstance(ev, dict) or ev.get("status") == "cancelled":
        return None
    # Instances of one series share an iCalUID; the start keeps their keys apart.
    uid = str(ev.get("iCalUID") or ev.get("id") or "")
    start, end = ev.get("start") or {}, ev.get("end") or {}
    if start.get("date"):
        first = _parse_day(start.get("date"))
        if first is None:
            return None
        return _all_day(uid, ev.get("summary"), ev.get("location"), first, _parse_day(end.get("date")))
    s = _parse_dt(start.get("dateTime"), start.get("timeZone"))
    if s is None:
        return None
    return _timed(
        uid, ev.get("summary"), ev.get("location"), s, _parse_dt(end.get("dateTime"), end.get("timeZone"))
    )


def finish(events: list[ExternalEvent]) -> list[ExternalEvent]:
    seen: set[str] = set()
    out: list[ExternalEvent] = []
    for e in events:
        if e.id in seen:
            continue
        seen.add(e.id)
        out.append(e)
    out.sort(key=lambda x: (x.start[:10], not x.all_day, x.start))
    return out[:MAX_EXTERNAL_EVENTS]


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_quota(r: httpx.Response) -> bool:
    """A Google rate or quota refusal: error.errors[].reason or domain
    usageLimits, or error.details[].reason."""
    try:
        err = r.json().get("error")
    except (ValueError, AttributeError):
        return False
    if not isinstance(err, dict):
        return False
    items = [x for k in ("errors", "details") for x in (err.get(k) or []) if isinstance(x, dict)]
    return any(
        str(x.get("reason") or "").lower() in QUOTA_REASONS or x.get("domain") == "usageLimits"
        for x in items
    )


async def _get_json(client: httpx.AsyncClient, url: str, token: str, **kw) -> dict:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", **kw.pop("headers", {})}
    try:
        r = await client.get(url, headers=headers, **kw)
    except httpx.HTTPError:
        raise OAuthError(UNREACHABLE) from None
    if r.status_code == 401:
        raise UnauthorizedError
    if r.status_code in (400, 403):
        # A grant without calendar access, or an account with no mailbox. A
        # spent quota is a 403 too, and passes: the error cache retries it.
        quota = r.status_code == 403 and _is_quota(r)
        logger.info("calendar oauth: events read refused: %s%s", r.status_code, " (quota)" if quota else "")
        raise OAuthError(RECONNECT if r.status_code == 403 and not quota else UNREACHABLE)
    if r.status_code >= 300:
        raise OAuthError(UNREACHABLE)
    try:
        body = r.json()
    except ValueError:
        raise OAuthError(UNREACHABLE) from None
    return body if isinstance(body, dict) else {}


async def list_events(name: str, access_token: str, start: datetime, stop: datetime) -> list[ExternalEvent]:
    """Events overlapping [start, stop), mapped to the ICS path's shape.
    Raises UnauthorizedError on a refused token, OAuthError otherwise."""
    out: list[ExternalEvent] = []
    async with http_client() as client:
        if name == "outlook":
            url: str | None = GRAPH_CALENDAR_VIEW
            params: dict | None = {
                "startDateTime": _iso_z(start),
                "endDateTime": _iso_z(stop),
                "$select": "id,iCalUId,subject,start,end,isAllDay,isCancelled,location,"
                "originalStartTimeZone,originalEndTimeZone",
                "$orderby": "start/dateTime",
                "$top": str(PAGE_SIZE),
            }
            for _ in range(MAX_PAGES):
                body = await _get_json(
                    client, url, access_token, params=params,
                    headers={"Prefer": 'outlook.timezone="UTC"'},
                )
                for ev in body.get("value") or []:
                    m = map_graph_event(ev)
                    if m is not None:
                        out.append(m)
                url = body.get("@odata.nextLink")
                params = None  # the next link carries the query
                if not url or not url.startswith("https://graph.microsoft.com/"):
                    break
        elif name == "google":
            page: str | None = None
            for _ in range(MAX_PAGES):
                params = {
                    "singleEvents": "true",
                    "orderBy": "startTime",
                    "timeMin": _iso_z(start),
                    "timeMax": _iso_z(stop),
                    "maxResults": str(PAGE_SIZE),
                    "fields": "items(id,iCalUID,recurringEventId,status,summary,location,start,end),nextPageToken",
                }
                if page:
                    params["pageToken"] = page
                body = await _get_json(client, GOOGLE_EVENTS, access_token, params=params)
                for ev in body.get("items") or []:
                    m = map_google_event(ev)
                    if m is not None:
                        out.append(m)
                page = body.get("nextPageToken")
                if not page:
                    break
        else:
            raise OAuthError(NOT_CONFIGURED)
    return finish(out)


# ---------------------------------------------------------------------------
# Push sync (write to a dedicated secondary "StateGov" calendar)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PushEvent:
    """One StateGov meeting rendered for push into Outlook or Google."""

    meeting_id: uuid.UUID
    uid: str
    summary: str
    # Aware datetime for a posted clock time, or local Arkansas date when untimed.
    start: datetime | date
    duration_minutes: int = 60
    location: str | None = None
    description: str = ""
    url: str | None = None
    cancelled: bool = False

    def content_hash(self) -> str:
        """Deterministic SHA-256 of every synced field so unchanged meetings
        never trigger provider API writes."""
        start_val = (
            self.start.astimezone(AR_TZ).isoformat()
            if isinstance(self.start, datetime)
            else self.start.isoformat()
        )
        raw = json.dumps(
            {
                "s": undash(self.summary),
                "t": start_val,
                "d": self.duration_minutes if isinstance(self.start, datetime) else 0,
                "l": undash(self.location or ""),
                "b": undash(self.description),
                "u": self.url or "",
                "c": self.cancelled,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _provider_url_quote(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


async def _write_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    token: str,
    *,
    json_body: dict | None = None,
    params: dict | None = None,
    not_found_exc: type[Exception] | None = None,
    conflict_exc: type[Exception] | None = None,
) -> dict:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if json_body is not None:
        headers["Content-Type"] = "application/json"
    try:
        r = await client.request(method, url, headers=headers, json=json_body, params=params)
    except httpx.HTTPError:
        raise OAuthError(UNREACHABLE) from None
    if r.status_code == 401:
        raise UnauthorizedError
    if r.status_code == 409 and conflict_exc is not None:
        raise conflict_exc
    if r.status_code in (404, 410):
        if not_found_exc is not None:
            raise not_found_exc
        return {}
    if r.status_code == 429 or r.status_code >= 500:
        raise OAuthError(UNREACHABLE)
    if r.status_code in (400, 403):
        quota = r.status_code == 403 and _is_quota(r)
        logger.info(
            "calendar oauth: write %s refused: %s%s",
            method,
            r.status_code,
            " (quota)" if quota else "",
        )
        raise OAuthError(RECONNECT if r.status_code == 403 and not quota else UNREACHABLE)
    if r.status_code >= 300:
        raise OAuthError(UNREACHABLE)
    if r.status_code == 204 or not r.content:
        return {}
    try:
        body = r.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _graph_event_body(ev: PushEvent) -> dict:
    summary = undash(ev.summary)
    desc = undash(ev.description)
    body: dict[str, object] = {
        "subject": summary,
        "body": {"contentType": "text", "content": desc},
        "showAs": "free" if (ev.cancelled or not isinstance(ev.start, datetime)) else "busy",
        "isReminderOn": not ev.cancelled,
        "transactionId": f"stategov-{ev.meeting_id}",
    }
    if ev.location:
        body["location"] = {"displayName": undash(ev.location)}
    else:
        body["location"] = {"displayName": ""}
    if isinstance(ev.start, datetime):
        s_local = ev.start.astimezone(AR_TZ)
        e_local = s_local + timedelta(minutes=max(15, ev.duration_minutes))
        body["isAllDay"] = False
        body["start"] = {
            "dateTime": s_local.strftime("%Y-%m-%dT%H:%M:%S"),
            "timeZone": "America/Chicago",
        }
        body["end"] = {
            "dateTime": e_local.strftime("%Y-%m-%dT%H:%M:%S"),
            "timeZone": "America/Chicago",
        }
    else:
        next_day = ev.start + timedelta(days=1)
        body["isAllDay"] = True
        body["start"] = {
            "dateTime": f"{ev.start.isoformat()}T00:00:00",
            "timeZone": "America/Chicago",
        }
        body["end"] = {
            "dateTime": f"{next_day.isoformat()}T00:00:00",
            "timeZone": "America/Chicago",
        }
    return body


def _google_event_id(meeting_id: uuid.UUID) -> str:
    """Deterministic Google Calendar v3 event ID (lowercase base32hex `[a-v0-9]`,
    34 chars) so duplicate/retried POSTs return 409 instead of creating orphans."""
    return f"sg{meeting_id.hex}"


def _google_event_body(ev: PushEvent, *, include_id: bool = False) -> dict:
    summary = undash(ev.summary)
    desc = undash(ev.description)
    body: dict[str, object] = {
        "summary": summary,
        "description": desc,
        "location": undash(ev.location or ""),
        "transparency": (
            "transparent"
            if (ev.cancelled or not isinstance(ev.start, datetime))
            else "opaque"
        ),
        "extendedProperties": {
            "private": {"stategov_meeting_id": str(ev.meeting_id)},
        },
    }
    if include_id:
        body["id"] = _google_event_id(ev.meeting_id)
    if ev.url:
        body["source"] = {"title": "StateGov", "url": ev.url}
    if isinstance(ev.start, datetime):
        s_local = ev.start.astimezone(AR_TZ)
        e_local = s_local + timedelta(minutes=max(15, ev.duration_minutes))
        body["start"] = {"dateTime": s_local.isoformat(), "timeZone": "America/Chicago"}
        body["end"] = {"dateTime": e_local.isoformat(), "timeZone": "America/Chicago"}
    else:
        next_day = ev.start + timedelta(days=1)
        body["start"] = {"date": ev.start.isoformat()}
        body["end"] = {"date": next_day.isoformat()}
    return body


async def ensure_secondary_calendar(
    name: str,
    access_token: str,
    existing_id: str | None = None,
    *,
    calendar_name: str = SECONDARY_CALENDAR_NAME,
) -> str:
    """Return the provider ID of the reader's dedicated secondary "StateGov"
    calendar, verifying `existing_id` or creating it if missing."""
    async with http_client() as client:
        if name == "outlook":
            if existing_id:
                try:
                    await _write_request(
                        client,
                        "GET",
                        f"{GRAPH_CALENDARS}/{_provider_url_quote(existing_id)}",
                        access_token,
                        params={"$select": "id,name"},
                        not_found_exc=CalendarNotFoundError,
                    )
                    return existing_id
                except CalendarNotFoundError:
                    pass
            # Reuse an existing secondary calendar with our name if one exists
            # (e.g. after reconnect) so we never spawn duplicate "StateGov" calendars.
            listing = await _write_request(
                client,
                "GET",
                GRAPH_CALENDARS,
                access_token,
                params={"$select": "id,name,isDefaultCalendar", "$top": "50"},
            )
            for cal in listing.get("value") or []:
                if (
                    isinstance(cal, dict)
                    and not cal.get("isDefaultCalendar")
                    and str(cal.get("name") or "").strip().lower() == calendar_name.lower()
                    and cal.get("id")
                ):
                    return str(cal["id"])
            created = await _write_request(
                client,
                "POST",
                GRAPH_CALENDARS,
                access_token,
                json_body={"name": calendar_name},
            )
            cal_id = created.get("id")
            if not isinstance(cal_id, str) or not cal_id:
                raise OAuthError(UNREACHABLE)
            return cal_id

        if name == "google":
            if existing_id:
                try:
                    await _write_request(
                        client,
                        "GET",
                        f"{GOOGLE_CALENDARS}/{_provider_url_quote(existing_id)}",
                        access_token,
                        not_found_exc=CalendarNotFoundError,
                    )
                    return existing_id
                except CalendarNotFoundError:
                    pass
            created = await _write_request(
                client,
                "POST",
                GOOGLE_CALENDARS,
                access_token,
                json_body={
                    "summary": calendar_name,
                    "description": "Legislative hearings and agendas synced by StateGov.",
                    "timeZone": "America/Chicago",
                },
            )
            cal_id = created.get("id")
            if not isinstance(cal_id, str) or not cal_id:
                raise OAuthError(UNREACHABLE)
            return cal_id

        raise OAuthError(NOT_CONFIGURED)


async def upsert_event(
    name: str,
    access_token: str,
    calendar_id: str,
    external_event_id: str | None,
    ev: PushEvent,
) -> str:
    """Create or patch one event inside the dedicated secondary calendar.
    Returns the provider's event ID."""
    qcal = _provider_url_quote(calendar_id)
    async with http_client() as client:
        if name == "outlook":
            payload = _graph_event_body(ev)
            if external_event_id:
                # Graph does not allow changing transactionId on PATCH.
                patch_payload = {k: v for k, v in payload.items() if k != "transactionId"}
                try:
                    updated = await _write_request(
                        client,
                        "PATCH",
                        f"{GRAPH_CALENDARS}/{qcal}/events/{_provider_url_quote(external_event_id)}",
                        access_token,
                        json_body=patch_payload,
                        not_found_exc=EventNotFoundError,
                    )
                    return str(updated.get("id") or external_event_id)
                except EventNotFoundError:
                    pass
            created = await _write_request(
                client,
                "POST",
                f"{GRAPH_CALENDARS}/{qcal}/events",
                access_token,
                json_body=payload,
                not_found_exc=CalendarNotFoundError,
            )
            ev_id = created.get("id")
            if not isinstance(ev_id, str) or not ev_id:
                raise OAuthError(UNREACHABLE)
            return ev_id

        if name == "google":
            payload = _google_event_body(ev)
            if external_event_id:
                try:
                    updated = await _write_request(
                        client,
                        "PATCH",
                        f"{GOOGLE_CALENDARS}/{qcal}/events/{_provider_url_quote(external_event_id)}",
                        access_token,
                        json_body=payload,
                        not_found_exc=EventNotFoundError,
                    )
                    return str(updated.get("id") or external_event_id)
                except EventNotFoundError:
                    pass
            det_id = _google_event_id(ev.meeting_id)
            create_payload = _google_event_body(ev, include_id=True)
            try:
                created = await _write_request(
                    client,
                    "POST",
                    f"{GOOGLE_CALENDARS}/{qcal}/events",
                    access_token,
                    json_body=create_payload,
                    not_found_exc=CalendarNotFoundError,
                    conflict_exc=EventNotFoundError,
                )
            except EventNotFoundError:
                # 409: deterministic event ID already exists (retry or prior
                # interrupted sync) — patch it in place instead of duplicating.
                updated = await _write_request(
                    client,
                    "PATCH",
                    f"{GOOGLE_CALENDARS}/{qcal}/events/{_provider_url_quote(det_id)}",
                    access_token,
                    json_body=payload,
                    not_found_exc=CalendarNotFoundError,
                )
                return str(updated.get("id") or det_id)
            ev_id = created.get("id")
            if not isinstance(ev_id, str) or not ev_id:
                raise OAuthError(UNREACHABLE)
            return ev_id

        raise OAuthError(NOT_CONFIGURED)


async def delete_event(
    name: str,
    access_token: str,
    calendar_id: str,
    external_event_id: str,
) -> None:
    """Delete one event from the dedicated secondary calendar (idempotent on 404/410)."""
    qcal = _provider_url_quote(calendar_id)
    qev = _provider_url_quote(external_event_id)
    async with http_client() as client:
        if name == "outlook":
            await _write_request(
                client,
                "DELETE",
                f"{GRAPH_CALENDARS}/{qcal}/events/{qev}",
                access_token,
            )
            return
        if name == "google":
            await _write_request(
                client,
                "DELETE",
                f"{GOOGLE_CALENDARS}/{qcal}/events/{qev}",
                access_token,
            )
            return
        raise OAuthError(NOT_CONFIGURED)


async def delete_secondary_calendar(
    name: str,
    access_token: str,
    calendar_id: str,
) -> None:
    """Delete StateGov's secondary calendar on disconnect (idempotent on 404/410)."""
    qcal = _provider_url_quote(calendar_id)
    async with http_client() as client:
        if name == "outlook":
            await _write_request(
                client,
                "DELETE",
                f"{GRAPH_CALENDARS}/{qcal}",
                access_token,
            )
            return
        if name == "google":
            await _write_request(
                client,
                "DELETE",
                f"{GOOGLE_CALENDARS}/{qcal}",
                access_token,
            )
            return
        raise OAuthError(NOT_CONFIGURED)
