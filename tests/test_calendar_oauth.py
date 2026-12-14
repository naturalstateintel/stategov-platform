"""One-click calendar connect (calendar_oauth.py and the OAuth routes in
api/calendar.py).

Provider HTTP runs on an httpx.MockTransport (`prov` fixture), so nothing here
touches Microsoft or Google. Each test signs in as its own fresh user through
the fixtures in test_calendar_api.
"""

# ruff: noqa: F811  (pytest fixtures imported from test_calendar_api)
from __future__ import annotations

import base64
import hashlib
import logging
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Annotated
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.fernet import Fernet
from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from legtrack_platform import calendar_oauth as oauth
from legtrack_platform.api import calendar as calendar_api
from legtrack_platform.auth import get_or_create_user
from legtrack_platform.config import get_settings
from legtrack_platform.db import get_session
from legtrack_platform.log_redaction import AccessPathRedactionFilter
from legtrack_platform.main import app
from legtrack_platform.models import User

from .test_calendar_api import (  # noqa: F401  (fixtures)
    EXTERNAL,
    _fresh_cache,
    _new_user,
    _q,
    anon,
    api,
    net,
)

KEY = Fernet.generate_key().decode()
RANGE = {"from": "2026-11-09", "to": "2026-11-30"}


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("CALENDAR_TOKEN_KEY", KEY)
    monkeypatch.setenv("MS_CALENDAR_CLIENT_ID", "ms-client")
    monkeypatch.setenv("MS_CALENDAR_CLIENT_SECRET", "ms-secret")
    monkeypatch.setenv("GOOGLE_CALENDAR_CLIENT_ID", "g-client")
    monkeypatch.setenv("GOOGLE_CALENDAR_CLIENT_SECRET", "g-secret")
    monkeypatch.delenv("OAUTH_REDIRECT_BASE", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def unconfigured(monkeypatch):
    for name in (
        "CALENDAR_TOKEN_KEY",
        "MS_CALENDAR_CLIENT_ID",
        "MS_CALENDAR_CLIENT_SECRET",
        "GOOGLE_CALENDAR_CLIENT_ID",
        "GOOGLE_CALENDAR_CLIENT_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _id_token(email: str) -> str:
    return jwt.encode({"email": email, "sub": "x"}, "not-checked-by-the-api-0123456789abcdef", algorithm="HS256")


@pytest.fixture
def prov(monkeypatch):
    """Fake provider endpoints. `prov.routes[(method, url_without_query)]` is a
    function of the request returning an httpx.Response; `prov.calls` records
    (method, url, form-or-params)."""
    fake = SimpleNamespace(routes={}, calls=[])

    def handler(request: httpx.Request) -> httpx.Response:
        base = str(request.url.copy_with(query=None))
        form = parse_qs(request.content.decode()) if request.method == "POST" else dict(request.url.params)
        fake.calls.append((request.method, base, form, request))
        fn = fake.routes.get((request.method, base))
        if fn is None:
            return httpx.Response(404, json={"error": "no route"})
        return fn(request)

    monkeypatch.setattr(
        oauth, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    return fake


def _token_ok(email="reader@example.com", scope=None, refresh="refresh-1", access="access-1"):
    def fn(request):
        body = {
            "access_token": access,
            "expires_in": 3600,
            "token_type": "Bearer",
            "id_token": _id_token(email),
        }
        if refresh:
            body["refresh_token"] = refresh
        if scope:
            body["scope"] = scope
        return httpx.Response(200, json=body)

    return fn


def _start(api, provider, **body) -> dict:
    """The authorize URL's query, plus `flow`: the flow ID the app keeps."""
    r = api.post(f"/api/me/calendar/oauth/{provider}/start", json=body or None)
    assert r.status_code == 200, r.text
    q = parse_qs(urlsplit(r.json()["url"]).query)
    return {**{k: v[0] for k, v in q.items()}, "flow": r.json()["flow"]}


def _callback(anon, provider, **params):
    return anon.get(
        f"/api/calendar/oauth/{provider}/callback", params=params, follow_redirects=False
    )


def _back(r, base="https://app.stategov.io/#/calendar?") -> dict:
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    assert loc.startswith(base)
    return {k: v[0] for k, v in parse_qs(loc.split("?", 1)[1]).items()}


def _complete(api, ticket, flow):
    return api.post("/api/me/calendar/oauth/complete", json={"ticket": ticket, "flow": flow})


def _signed_in_as(user_id):
    """Switch the `api` client's session to another user (by id); the api
    fixture puts its own user back when the test ends."""

    async def _user_dep(s: Annotated[AsyncSession, Depends(get_session)]) -> User:
        return (await s.execute(select(User).where(User.id == user_id))).scalar_one()

    app.dependency_overrides[get_or_create_user] = _user_dep


def _park(api, anon, prov, provider="google", **token_kw) -> dict:
    """Start and come back from the provider: the ticket is parked, nothing
    saved. Returns the start query (with `flow`) and `ticket`."""
    token_url = oauth.PROVIDERS[provider].token_url
    prov.routes[("POST", token_url)] = _token_ok(**token_kw)
    q = _start(api, provider)
    back = _back(_callback(anon, provider, code="the-code", state=q["state"]))
    assert set(back) == {"connect", "cal", "provider", "ticket"}
    assert (back["connect"], back["cal"], back["provider"]) == ("1", "done", provider)
    return {**q, "ticket": back["ticket"]}


def _connect(api, anon, prov, provider="google", **token_kw):
    q = _park(api, anon, prov, provider, **token_kw)
    r = _complete(api, q["ticket"], q["flow"])
    assert r.status_code == 200, r.text
    assert r.json()["connected"] is True and r.json()["provider"] == provider
    assert r.headers["cache-control"] == "private, no-store"
    return q


# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------


def test_start_not_configured(api, unconfigured):
    for provider in ("outlook", "google"):
        r = api.post(f"/api/me/calendar/oauth/{provider}/start")
        assert r.status_code == 503
        assert r.json()["detail"]["code"] == "provider_not_configured"
    assert api.post("/api/me/calendar/oauth/yahoo/start").status_code == 404
    assert api.get("/api/me/calendar/external").json() == {"connected": False, "oauth": []}


def test_start_needs_the_token_key(api, unconfigured, monkeypatch):
    monkeypatch.setenv("GOOGLE_CALENDAR_CLIENT_ID", "g-client")
    monkeypatch.setenv("GOOGLE_CALENDAR_CLIENT_SECRET", "g-secret")
    get_settings.cache_clear()
    assert api.post("/api/me/calendar/oauth/google/start").status_code == 503
    monkeypatch.setenv("CALENDAR_TOKEN_KEY", KEY)
    get_settings.cache_clear()
    assert api.get("/api/me/calendar/external").json()["oauth"] == ["google"]
    assert api.post("/api/me/calendar/oauth/google/start").status_code == 200
    assert api.post("/api/me/calendar/oauth/outlook/start").status_code == 503


def test_start_configured(api, configured):
    assert api.get("/api/me/calendar/external").json() == {
        "connected": False,
        "oauth": ["outlook", "google"],
    }

    r = api.post("/api/me/calendar/oauth/google/start")
    assert r.headers["cache-control"] == "private, no-store"
    url = r.json()["url"]
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    g = _start(api, "google")
    assert g["client_id"] == "g-client"
    assert g["redirect_uri"] == "https://app.stategov.io/oauth/calendar/google/callback"
    assert g["response_type"] == "code"
    assert g["access_type"] == "offline" and g["prompt"] == "consent"
    assert g["scope"] == "openid email https://www.googleapis.com/auth/calendar.events.owned.readonly"
    assert g["code_challenge_method"] == "S256" and len(g["code_challenge"]) == 43
    assert "g-secret" not in url

    # The state opens for this reader and carries a verifier matching the
    # challenge and the digest of the flow ID, never the flow ID itself.
    st = oauth.read_state(g["state"], "google")
    assert st.user_id == api.user_id and st.app is False
    digest = base64.urlsafe_b64encode(hashlib.sha256(st.verifier.encode()).digest()).rstrip(b"=")
    assert digest.decode() == g["code_challenge"]
    assert st.verifier not in url
    assert st.flow_hash == hashlib.sha256(g["flow"].encode()).hexdigest()
    assert g["flow"] not in url and len(g["flow"]) >= 32

    m = _start(api, "outlook")
    assert m["client_id"] == "ms-client"
    assert m["redirect_uri"] == "https://app.stategov.io/oauth/calendar/outlook/callback"
    assert m["scope"] == "offline_access Calendars.Read User.Read openid email"
    assert m["response_mode"] == "query"
    assert m["code_challenge_method"] == "S256"
    r = api.post("/api/me/calendar/oauth/outlook/start")
    assert r.json()["url"].startswith(
        "https://login.microsoftonline.com/common/oauth2/v2.0/authorize?"
    )


# ---------------------------------------------------------------------------
# Callback
# ---------------------------------------------------------------------------


def test_callback_connects(api, anon, configured, prov):
    _q(
        "INSERT INTO user_calendar_links (user_id, external_url, external_saved_at) "
        "VALUES ($1, $2, now())",
        api.user_id, EXTERNAL,
    )
    q = _park(api, anon, prov, "google", scope="openid https://www.googleapis.com/auth/calendar.events.owned.readonly email")

    (_, url, form, _req), = [c for c in prov.calls if c[0] == "POST"]
    assert url == oauth.PROVIDERS["google"].token_url
    assert form["grant_type"] == ["authorization_code"]
    assert form["code"] == ["the-code"]
    assert form["client_id"] == ["g-client"] and form["client_secret"] == ["g-secret"]
    assert form["redirect_uri"] == ["https://app.stategov.io/oauth/calendar/google/callback"]
    verifier = form["code_verifier"][0]
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    assert digest.decode() == q["code_challenge"]

    # The callback by itself saves nothing to the account.
    assert not _q("SELECT 1 FROM user_calendar_oauth WHERE user_id=$1", api.user_id)
    (link,) = _q("SELECT external_url FROM user_calendar_links WHERE user_id=$1", api.user_id)
    assert link["external_url"] == EXTERNAL
    (parked,) = _q("SELECT * FROM calendar_oauth_tickets WHERE user_id=$1", api.user_id)
    assert parked["ticket_hash"] == hashlib.sha256(q["ticket"].encode()).hexdigest()
    assert parked["flow_hash"] == hashlib.sha256(q["flow"].encode()).hexdigest()
    assert "refresh-1" not in parked["tokens_enc"] and "access-1" not in parked["tokens_enc"]
    left = (parked["expires_at"] - datetime.now(UTC)).total_seconds()
    assert oauth.TICKET_TTL_S - 30 < left <= oauth.TICKET_TTL_S

    r = _complete(api, q["ticket"], q["flow"])
    assert r.status_code == 200, r.text
    assert r.json() == {
        "connected": True,
        "provider": "google",
        "account": "reader@example.com",
        "can_write": False,
        "push_enabled": False,
    }
    assert not _q("SELECT 1 FROM calendar_oauth_tickets WHERE user_id=$1", api.user_id)

    (row,) = _q("SELECT * FROM user_calendar_oauth WHERE user_id=$1", api.user_id)
    assert row["provider"] == "google"
    assert row["account_email"] == "reader@example.com"
    # Tokens are stored encrypted.
    assert "refresh-1" not in row["refresh_token_enc"]
    assert "access-1" not in row["access_token_enc"]
    assert oauth.decrypt(row["refresh_token_enc"]) == "refresh-1"
    assert row["last_error"] is None
    # OAuth replaced the pasted link.
    (link,) = _q("SELECT external_url FROM user_calendar_links WHERE user_id=$1", api.user_id)
    assert link["external_url"] is None


def test_ticket_is_single_use(api, anon, configured, prov):
    q = _park(api, anon, prov, "google")
    assert _complete(api, q["ticket"], q["flow"]).status_code == 200
    _q("DELETE FROM user_calendar_oauth WHERE user_id=$1", api.user_id)
    r = _complete(api, q["ticket"], q["flow"])
    assert r.status_code == 400 and r.json()["detail"]["code"] == "bad_ticket"
    assert not _q("SELECT 1 FROM user_calendar_oauth WHERE user_id=$1", api.user_id)
    r = _complete(api, "made-up", q["flow"])
    assert r.status_code == 400 and r.json()["detail"]["code"] == "bad_ticket"


def test_ticket_expires(api, anon, configured, prov):
    q = _park(api, anon, prov, "google")
    prov.routes[("POST", oauth.GOOGLE_REVOKE_URL)] = lambda r: httpx.Response(200)
    _q(
        "UPDATE calendar_oauth_tickets SET expires_at = now() - interval '1 second' WHERE user_id=$1",
        api.user_id,
    )
    r = _complete(api, q["ticket"], q["flow"])
    assert r.status_code == 400 and r.json()["detail"]["code"] == "expired"
    assert not _q("SELECT 1 FROM user_calendar_oauth WHERE user_id=$1", api.user_id)
    # Spent, and not revoked: revoking would also end any working connection.
    assert not _q("SELECT 1 FROM calendar_oauth_tickets WHERE user_id=$1", api.user_id)
    assert not [c for c in prov.calls if c[1] == oauth.GOOGLE_REVOKE_URL]


def test_expired_tickets_are_swept(api, anon, configured, prov):
    _park(api, anon, prov, "google")
    _q("UPDATE calendar_oauth_tickets SET expires_at = now() - interval '1 second' WHERE user_id=$1", api.user_id)
    _park(api, anon, prov, "google")
    assert len(_q("SELECT 1 FROM calendar_oauth_tickets WHERE user_id=$1", api.user_id)) == 1


def test_login_csrf_another_reader_cannot_complete(api, anon, configured, prov):
    """An attacker starts under their own account and sends the sign-in URL to
    a victim. The victim consents; the callback parks the victim's grant under
    the attacker's flow. Neither of them can complete it."""
    attacker, _ = _new_user()
    _signed_in_as(attacker)
    q = _park(api, anon, prov, "google")
    prov.routes[("POST", oauth.GOOGLE_REVOKE_URL)] = lambda r: httpx.Response(200)

    # The victim's app has the ticket from the redirect but is signed in as
    # the victim: refused, with or without the attacker's flow ID.
    victim, _ = _new_user()
    _signed_in_as(victim)
    r = _complete(api, q["ticket"], q["flow"])
    assert r.status_code == 400 and r.json()["detail"]["code"] == "bad_ticket"
    assert not _q("SELECT 1 FROM user_calendar_oauth WHERE user_id = ANY($1::uuid[])", [attacker, victim])
    assert not [c for c in prov.calls if c[1] == oauth.GOOGLE_REVOKE_URL]

    # The ticket was spent by that try; the attacker never saw it anyway, and
    # holding it later is no use.
    _signed_in_as(attacker)
    assert _complete(api, q["ticket"], q["flow"]).status_code == 400
    assert not _q("SELECT 1 FROM user_calendar_oauth WHERE user_id=$1", attacker)
    # Nothing the attacker can read reveals a ticket.
    got = api.get("/api/me/calendar/external").json()
    assert got == {"connected": False, "oauth": ["outlook", "google"]}


def test_complete_needs_the_flow_id(api, anon, configured, prov):
    q = _park(api, anon, prov, "google")
    r = api.post("/api/me/calendar/oauth/complete", json={"ticket": q["ticket"]})
    assert r.status_code == 422
    r = _complete(api, q["ticket"], "not-the-flow")
    assert r.status_code == 400 and r.json()["detail"]["code"] == "bad_ticket"
    assert not _q("SELECT 1 FROM user_calendar_oauth WHERE user_id=$1", api.user_id)
    # A wrong flow spends the ticket.
    assert _complete(api, q["ticket"], q["flow"]).status_code == 400


def test_complete_needs_a_session(anon, configured):
    r = anon.post("/api/me/calendar/oauth/complete", json={"ticket": "t", "flow": "f"})
    assert r.status_code == 401


def test_app_flow_returns_by_deep_link(api, anon, configured, prov):
    prov.routes[("POST", oauth.PROVIDERS["outlook"].token_url)] = _token_ok()
    q = _start(api, "outlook", client="app")
    assert oauth.read_state(q["state"], "outlook").app is True
    back = _back(_callback(anon, "outlook", code="c", state=q["state"]), "stategovone://calendar?")
    assert back["cal"] == "done" and back["ticket"]
    assert _complete(api, back["ticket"], q["flow"]).status_code == 200
    # Errors go back to the app too.
    q = _start(api, "outlook", client="app")
    r = _callback(anon, "outlook", error="access_denied", state=q["state"])
    assert _back(r, "stategovone://calendar?")["code"] == "denied"
    prov.routes[("POST", oauth.PROVIDERS["outlook"].token_url)] = lambda r: httpx.Response(400, json={"error": "invalid_grant"})
    back = _back(_callback(anon, "outlook", code="c", state=q["state"]), "stategovone://calendar?")
    assert back["code"] == "exchange_failed"


def test_callback_tampered_state(api, anon, configured, prov):
    q = _start(api, "google")
    s = q["state"]
    bad = s[:-6] + ("A" if s[-6] != "A" else "B") + s[-5:]
    assert _back(_callback(anon, "google", code="c", state=bad)) == {
        "connect": "1", "cal": "error", "code": "bad_state",
    }
    other = Fernet(Fernet.generate_key()).encrypt(b'{"k":"cal-oauth"}').decode()
    assert _back(_callback(anon, "google", code="c", state=other))["code"] == "bad_state"
    assert _back(_callback(anon, "google", code="c", state="nonsense"))["code"] == "bad_state"
    assert _back(_callback(anon, "google", state=s))["code"] == "bad_state"
    assert not prov.calls
    assert not _q("SELECT 1 FROM user_calendar_oauth WHERE user_id=$1", api.user_id)


def test_callback_expired_state(api, anon, configured, prov):
    state, _ = oauth.make_state(api.user_id, "google", now=time.time() - oauth.STATE_TTL_S - 5)
    assert _back(_callback(anon, "google", code="c", state=state))["code"] == "expired"
    assert not prov.calls


def test_callback_wrong_provider(api, anon, configured, prov):
    q = _start(api, "google")
    assert _back(_callback(anon, "outlook", code="c", state=q["state"]))["code"] == "bad_state"
    assert _back(_callback(anon, "yahoo", code="c", state=q["state"]))["code"] == "bad_state"
    assert not prov.calls


def test_callback_user_denied(api, anon, configured, prov):
    q = _start(api, "outlook")
    r = _callback(anon, "outlook", error="access_denied", error_description="no", state=q["state"])
    assert _back(r) == {"connect": "1", "cal": "error", "code": "denied"}
    assert r.headers["cache-control"] == "no-store"
    r = _callback(anon, "outlook", error="server_error", state=q["state"])
    assert _back(r)["code"] == "exchange_failed"
    assert not prov.calls


def test_callback_not_configured(api, anon, configured, prov, monkeypatch):
    q = _start(api, "google")
    monkeypatch.delenv("GOOGLE_CALENDAR_CLIENT_SECRET")
    get_settings.cache_clear()
    assert _back(_callback(anon, "google", code="c", state=q["state"]))["code"] == "not_configured"


def test_callback_exchange_failures(api, anon, configured, prov):
    url = oauth.PROVIDERS["google"].token_url
    q = _start(api, "google")
    prov.routes[("POST", url)] = lambda r: httpx.Response(400, json={"error": "invalid_grant"})
    assert _back(_callback(anon, "google", code="c", state=q["state"]))["code"] == "exchange_failed"
    # No refresh token: the connection would die in an hour.
    prov.routes[("POST", url)] = _token_ok(refresh=None)
    assert _back(_callback(anon, "google", code="c", state=q["state"]))["code"] == "exchange_failed"
    # The reader unticked calendar access on Google's consent screen.
    prov.routes[("POST", url)] = _token_ok(scope="openid email")
    assert _back(_callback(anon, "google", code="c", state=q["state"]))["code"] == "no_calendar_access"
    assert not _q("SELECT 1 FROM user_calendar_oauth WHERE user_id=$1", api.user_id)


def test_callback_query_is_redacted_from_access_logs():
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4", "GET", "/api/calendar/oauth/google/callback?code=SECRETCODE&state=SECRETSTATE", "1.1", 302),
        None,
    )
    AccessPathRedactionFilter().filter(record)
    line = record.getMessage()
    assert "SECRETCODE" not in line and "SECRETSTATE" not in line
    assert "/api/calendar/oauth/google/callback?<redacted>" in line


# ---------------------------------------------------------------------------
# Reading events
# ---------------------------------------------------------------------------

GOOGLE_PAGE_1 = {
    "items": [
        {
            "id": "a1",
            "iCalUID": "a1@google.com",
            "status": "confirmed",
            "summary": "Budget review\u2014draft",
            "location": "Room 3",
            "start": {"dateTime": "2026-11-10T09:00:00-06:00", "timeZone": "America/Chicago"},
            "end": {"dateTime": "2026-11-10T10:30:00-06:00", "timeZone": "America/Chicago"},
        },
        {
            # Written in New York: still reported in Arkansas time.
            "id": "a2",
            "iCalUID": "a2@google.com",
            "summary": "East coast call",
            "start": {"dateTime": "2026-11-11T15:00:00-05:00"},
            "end": {"dateTime": "2026-11-11T16:00:00-05:00"},
        },
        {"id": "gone", "status": "cancelled"},
    ],
    "nextPageToken": "p2",
}
GOOGLE_PAGE_2 = {
    "items": [
        {
            "id": "c3",
            "iCalUID": "c3@google.com",
            "summary": "Conference",
            "start": {"date": "2026-11-17"},
            "end": {"date": "2026-11-20"},
        },
        {
            "id": "d4",
            "iCalUID": "d4@google.com",
            "summary": "Day off",
            "start": {"date": "2026-11-26"},
            "end": {"date": "2026-11-27"},
        },
        {
            "id": "e5",
            "iCalUID": "e5@google.com",
            "start": {"dateTime": "2026-11-12T18:00:00Z"},
        },
    ]
}


def _google_events(request: httpx.Request) -> httpx.Response:
    assert request.headers["authorization"].startswith("Bearer ")
    page = GOOGLE_PAGE_2 if request.url.params.get("pageToken") == "p2" else GOOGLE_PAGE_1
    return httpx.Response(200, json=page)


def test_google_events_mapped(api, anon, configured, prov):
    _connect(api, anon, prov, "google")
    prov.routes[("GET", oauth.GOOGLE_EVENTS)] = _google_events

    r = api.get("/api/me/calendar/external", params=RANGE)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "private, no-store"
    got = r.json()
    for secret in ("refresh-1", "access-1", "g-secret"):
        assert secret not in r.text
    assert got["connected"] is True and got["error"] is None and got["fetched_at"]
    assert got["provider"] == "google"
    assert got["host"] == "calendar.google.com"
    assert got["account"] == "reader@example.com"
    assert got["oauth"] == ["outlook", "google"]

    by = {e["title"]: e for e in got["events"]}
    assert by["Budget review, draft"]["start"] == "2026-11-10T09:00:00-06:00"
    assert by["Budget review, draft"]["end"] == "2026-11-10T10:30:00-06:00"
    assert by["Budget review, draft"]["location"] == "Room 3"
    assert by["East coast call"]["start"] == "2026-11-11T14:00:00-06:00"
    assert by["Conference"] == {**by["Conference"], "start": "2026-11-17", "end": "2026-11-19", "all_day": True}
    assert by["Day off"]["start"] == by["Day off"]["end"] == "2026-11-26"
    assert by[None]["start"] == "2026-11-12T12:00:00-06:00" and by[None]["end"] is None
    assert len(got["events"]) == 5
    for e in got["events"]:
        assert set(e) == {"id", "title", "start", "end", "all_day", "location"}
    assert [e["start"][:10] for e in got["events"]] == sorted(e["start"][:10] for e in got["events"])

    gets = [c for c in prov.calls if c[0] == "GET"]
    assert len(gets) == 2
    params = gets[0][2]
    assert params["singleEvents"] == "true"
    assert params["timeMin"] == "2026-11-09T06:00:00Z"
    assert params["timeMax"] == "2026-12-01T06:00:00Z"

    # Cached: a second read in the same range makes no call.
    assert api.get("/api/me/calendar/external", params=RANGE).json()["events"] == got["events"]
    assert len([c for c in prov.calls if c[0] == "GET"]) == 2


GRAPH_PAGE_2 = "https://graph.microsoft.com/v1.0/me/calendarView?$skiptoken=abc"


def _graph_events(request: httpx.Request) -> httpx.Response:
    assert request.headers["prefer"] == 'outlook.timezone="UTC"'
    if "skiptoken" in str(request.url):
        return httpx.Response(200, json={"value": [
            {
                "id": "m3", "iCalUId": "m3uid", "subject": "Offsite", "isAllDay": True,
                "start": {"dateTime": "2026-11-18T00:00:00.0000000", "timeZone": "UTC"},
                "end": {"dateTime": "2026-11-20T00:00:00.0000000", "timeZone": "UTC"},
                "location": {"displayName": ""},
            },
        ]})
    return httpx.Response(200, json={
        "value": [
            {
                "id": "m1", "iCalUId": "m1uid", "subject": "Caucus", "isAllDay": False,
                "start": {"dateTime": "2026-11-10T15:00:00.0000000", "timeZone": "UTC"},
                "end": {"dateTime": "2026-11-10T16:00:00.0000000", "timeZone": "UTC"},
                "location": {"displayName": "Capitol 138"},
            },
            {
                "id": "m2", "iCalUId": "m2uid", "subject": "Cancelled thing", "isCancelled": True,
                "start": {"dateTime": "2026-11-10T17:00:00.0000000", "timeZone": "UTC"},
                "end": {"dateTime": "2026-11-10T18:00:00.0000000", "timeZone": "UTC"},
            },
        ],
        "@odata.nextLink": GRAPH_PAGE_2,
    })


def test_outlook_events_mapped(api, anon, configured, prov):
    _connect(api, anon, prov, "outlook", email="staff@house.example")
    prov.routes[("GET", oauth.GRAPH_CALENDAR_VIEW)] = _graph_events

    got = api.get("/api/me/calendar/external", params=RANGE).json()
    assert got["provider"] == "outlook" and got["host"] == "outlook.office.com"
    assert got["account"] == "staff@house.example"
    assert got["error"] is None
    assert [(e["title"], e["start"], e["end"], e["all_day"], e["location"]) for e in got["events"]] == [
        ("Caucus", "2026-11-10T09:00:00-06:00", "2026-11-10T10:00:00-06:00", False, "Capitol 138"),
        ("Offsite", "2026-11-18", "2026-11-19", True, None),
    ]
    first = next(c for c in prov.calls if c[0] == "GET")
    assert first[2]["startDateTime"] == "2026-11-09T06:00:00Z"
    assert first[2]["endDateTime"] == "2026-12-01T06:00:00Z"
    assert "isAllDay" in first[2]["$select"]


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        # Summer: Arkansas is UTC-5.
        (
            {"subject": "S", "start": {"dateTime": "2026-07-01T14:00:00.0000000", "timeZone": "UTC"},
             "end": {"dateTime": "2026-07-01T15:00:00.0000000", "timeZone": "UTC"}},
            ("2026-07-01T09:00:00-05:00", "2026-07-01T10:00:00-05:00", False),
        ),
        # A zone name other than UTC is honoured.
        (
            {"subject": "H", "start": {"dateTime": "2026-11-10T08:00:00.0000000", "timeZone": "Pacific/Honolulu"},
             "end": {"dateTime": "2026-11-10T09:00:00", "timeZone": "Pacific/Honolulu"}},
            ("2026-11-10T12:00:00-06:00", "2026-11-10T13:00:00-06:00", False),
        ),
        # Late evening UTC lands on the previous Arkansas day.
        (
            {"subject": "L", "start": {"dateTime": "2026-11-11T03:00:00.0000000", "timeZone": "UTC"},
             "end": {"dateTime": "2026-11-11T03:00:00.0000000", "timeZone": "UTC"}},
            ("2026-11-10T21:00:00-06:00", None, False),
        ),
        # One all-day day.
        (
            {"subject": "A", "isAllDay": True, "start": {"dateTime": "2026-11-26T00:00:00.0000000", "timeZone": "UTC"},
             "end": {"dateTime": "2026-11-27T00:00:00.0000000", "timeZone": "UTC"}},
            ("2026-11-26", "2026-11-26", True),
        ),
        # All-day, made east of UTC (UTC+2): Graph sends local midnight in UTC,
        # 22:00 the day before. The calendar date is still the 26th.
        (
            {"subject": "E", "isAllDay": True, "originalStartTimeZone": "W. Europe Standard Time",
             "start": {"dateTime": "2026-11-25T22:00:00.0000000", "timeZone": "UTC"},
             "end": {"dateTime": "2026-11-26T22:00:00.0000000", "timeZone": "UTC"}},
            ("2026-11-26", "2026-11-26", True),
        ),
        # Same, with an IANA zone name: read in that zone (Tokyo, UTC+9).
        (
            {"subject": "T", "isAllDay": True, "originalStartTimeZone": "Asia/Tokyo",
             "originalEndTimeZone": "Asia/Tokyo",
             "start": {"dateTime": "2026-11-25T15:00:00.0000000", "timeZone": "UTC"},
             "end": {"dateTime": "2026-11-27T15:00:00.0000000", "timeZone": "UTC"}},
            ("2026-11-26", "2026-11-27", True),
        ),
        # West of UTC (Arkansas, UTC-6): 06:00 UTC on the day itself.
        (
            {"subject": "W", "isAllDay": True, "originalStartTimeZone": "Central Standard Time",
             "start": {"dateTime": "2026-11-26T06:00:00.0000000", "timeZone": "UTC"},
             "end": {"dateTime": "2026-11-27T06:00:00.0000000", "timeZone": "UTC"}},
            ("2026-11-26", "2026-11-26", True),
        ),
    ],
)
def test_graph_mapping_cases(event, expected):
    e = oauth.map_graph_event({"id": "x", **event})
    assert (e.start, e.end, e.all_day) == expected


def test_google_mapping_dst_and_utc():
    e = oauth.map_google_event({"id": "x", "start": {"dateTime": "2026-03-08T08:30:00Z"}, "end": {"dateTime": "2026-03-08T09:30:00Z"}})
    assert (e.start, e.end) == ("2026-03-08T03:30:00-05:00", "2026-03-08T04:30:00-05:00")
    e = oauth.map_google_event({"id": "y", "start": {"dateTime": "2026-03-08T07:30:00Z"}})
    assert e.start == "2026-03-08T01:30:00-06:00"
    assert oauth.map_google_event({"id": "z", "status": "cancelled"}) is None
    assert oauth.map_google_event({"id": "z", "start": {}}) is None


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------


def _expire_access(user_id):
    _q(
        "UPDATE user_calendar_oauth SET access_expires_at = now() - interval '1 minute' WHERE user_id=$1",
        user_id,
    )


def test_refresh_when_expired(api, anon, configured, prov):
    _connect(api, anon, prov, "outlook")
    _expire_access(api.user_id)
    prov.routes[("POST", oauth.PROVIDERS["outlook"].token_url)] = _token_ok(refresh="refresh-2", access="access-2")
    seen = []

    def events(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={"value": []})

    prov.routes[("GET", oauth.GRAPH_CALENDAR_VIEW)] = events
    got = api.get("/api/me/calendar/external", params=RANGE).json()
    assert got["error"] is None and got["events"] == []
    assert seen == ["Bearer access-2"]
    refresh_call = [c for c in prov.calls if c[0] == "POST"][-1]
    assert refresh_call[2]["grant_type"] == ["refresh_token"]
    assert refresh_call[2]["refresh_token"] == ["refresh-1"]
    (row,) = _q("SELECT * FROM user_calendar_oauth WHERE user_id=$1", api.user_id)
    # Microsoft rotated the refresh token; the new one is kept.
    assert oauth.decrypt(row["refresh_token_enc"]) == "refresh-2"
    assert oauth.decrypt(row["access_token_enc"]) == "access-2"
    assert row["access_expires_at"] > datetime.now(UTC) + timedelta(minutes=50)


def test_refused_token_refreshes_once(api, anon, configured, prov):
    _connect(api, anon, prov, "google")
    prov.routes[("POST", oauth.PROVIDERS["google"].token_url)] = _token_ok(refresh=None, access="access-2")
    seen = []

    def events(request):
        seen.append(request.headers["authorization"])
        if request.headers["authorization"] == "Bearer access-1":
            return httpx.Response(401, json={"error": {"code": 401}})
        return httpx.Response(200, json={"items": []})

    prov.routes[("GET", oauth.GOOGLE_EVENTS)] = events
    got = api.get("/api/me/calendar/external", params=RANGE).json()
    assert got["error"] is None
    assert seen == ["Bearer access-1", "Bearer access-2"]
    (row,) = _q("SELECT refresh_token_enc FROM user_calendar_oauth WHERE user_id=$1", api.user_id)
    # Google sent no new refresh token; the old one stays.
    assert oauth.decrypt(row["refresh_token_enc"]) == "refresh-1"


def test_invalid_grant_flags_reconnect(api, anon, configured, prov):
    _connect(api, anon, prov, "google")
    _expire_access(api.user_id)
    prov.routes[("POST", oauth.PROVIDERS["google"].token_url)] = lambda r: httpx.Response(
        400, json={"error": "invalid_grant", "error_description": "Token has been expired or revoked."}
    )
    before = len(prov.calls)
    got = api.get("/api/me/calendar/external", params=RANGE).json()
    assert got["connected"] is True
    assert got["error"] == "reconnect"
    assert got["provider"] == "google" and got["events"] == []
    (row,) = _q("SELECT last_error, last_error_at FROM user_calendar_oauth WHERE user_id=$1", api.user_id)
    assert row["last_error"] == "reconnect" and row["last_error_at"] is not None
    assert len(prov.calls) == before + 1

    # Flagged: no more calls until the reader connects again.
    assert api.get("/api/me/calendar/external", params=RANGE).json()["error"] == "reconnect"
    assert len(prov.calls) == before + 1

    # Connecting again clears the flag.
    _connect(api, anon, prov, "google")
    prov.routes[("GET", oauth.GOOGLE_EVENTS)] = lambda r: httpx.Response(200, json={"items": []})
    assert api.get("/api/me/calendar/external", params=RANGE).json()["error"] is None


def test_provider_outage_is_unreachable(api, anon, configured, prov):
    _connect(api, anon, prov, "google")
    prov.routes[("GET", oauth.GOOGLE_EVENTS)] = lambda r: httpx.Response(503)
    got = api.get("/api/me/calendar/external", params=RANGE).json()
    assert got["connected"] is True and got["error"] == "unreachable"
    (row,) = _q("SELECT last_error FROM user_calendar_oauth WHERE user_id=$1", api.user_id)
    assert row["last_error"] is None


@pytest.mark.parametrize(
    "error",
    [
        {"errors": [{"domain": "usageLimits", "reason": "rateLimitExceeded"}], "code": 403},
        {"errors": [{"domain": "usageLimits", "reason": "userRateLimitExceeded"}], "code": 403},
        {"code": 403, "status": "PERMISSION_DENIED",
         "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "RATE_LIMIT_EXCEEDED"}]},
    ],
)
def test_google_quota_403_passes(api, anon, configured, prov, error):
    _connect(api, anon, prov, "google")
    prov.routes[("GET", oauth.GOOGLE_EVENTS)] = lambda r: httpx.Response(403, json={"error": error})
    got = api.get("/api/me/calendar/external", params=RANGE).json()
    assert got["connected"] is True and got["error"] == "unreachable"
    (row,) = _q("SELECT last_error FROM user_calendar_oauth WHERE user_id=$1", api.user_id)
    assert row["last_error"] is None

    # The error cache holds it briefly; after that the read tries again.
    prov.routes[("GET", oauth.GOOGLE_EVENTS)] = lambda r: httpx.Response(200, json={"items": []})
    assert api.get("/api/me/calendar/external", params=RANGE).json()["error"] == "unreachable"
    calendar_api.clear_cache()
    assert api.get("/api/me/calendar/external", params=RANGE).json()["error"] is None


def test_other_403_needs_reconnect(api, anon, configured, prov):
    _connect(api, anon, prov, "google")
    prov.routes[("GET", oauth.GOOGLE_EVENTS)] = lambda r: httpx.Response(
        403, json={"error": {"errors": [{"domain": "global", "reason": "insufficientPermissions"}], "code": 403}}
    )
    assert api.get("/api/me/calendar/external", params=RANGE).json()["error"] == "reconnect"
    (row,) = _q("SELECT last_error FROM user_calendar_oauth WHERE user_id=$1", api.user_id)
    assert row["last_error"] == "reconnect"


# ---------------------------------------------------------------------------
# One calendar per reader; disconnect
# ---------------------------------------------------------------------------


def test_delete_removes_and_revokes(api, anon, configured, prov):
    _connect(api, anon, prov, "google")
    prov.routes[("POST", oauth.GOOGLE_REVOKE_URL)] = lambda r: httpx.Response(200)
    assert api.delete("/api/me/calendar/external").status_code == 204
    revokes = [c for c in prov.calls if c[1] == oauth.GOOGLE_REVOKE_URL]
    assert len(revokes) == 1 and revokes[0][2]["token"] == ["refresh-1"]
    assert not _q("SELECT 1 FROM user_calendar_oauth WHERE user_id=$1", api.user_id)
    assert api.get("/api/me/calendar/external").json() == {
        "connected": False,
        "oauth": ["outlook", "google"],
    }


def test_delete_survives_revoke_failure(api, anon, configured, prov):
    _connect(api, anon, prov, "google")

    def boom(request):
        raise httpx.ConnectError("down")

    prov.routes[("POST", oauth.GOOGLE_REVOKE_URL)] = boom
    assert api.delete("/api/me/calendar/external").status_code == 204
    assert not _q("SELECT 1 FROM user_calendar_oauth WHERE user_id=$1", api.user_id)


def test_outlook_delete_makes_no_revoke_call(api, anon, configured, prov):
    _connect(api, anon, prov, "outlook")
    before = len(prov.calls)
    assert api.delete("/api/me/calendar/external").status_code == 204
    assert len(prov.calls) == before


def test_pasting_a_link_replaces_oauth(api, anon, configured, prov, net):
    _connect(api, anon, prov, "outlook")
    r = api.put("/api/me/calendar/external", json={"url": EXTERNAL})
    assert r.status_code == 200, r.text
    assert r.json()["provider"] is None
    assert not _q("SELECT 1 FROM user_calendar_oauth WHERE user_id=$1", api.user_id)
    got = api.get("/api/me/calendar/external", params=RANGE).json()
    assert got["provider"] is None and got["host"] == "outlook.office365.com"
    assert got["oauth"] == ["outlook", "google"]
    assert got["error"] is None and got["events"]


def test_connecting_second_provider_keeps_both_and_single_delete_isolates(
    api, anon, configured, prov
):
    _connect(api, anon, prov, "google", email="user@google.example")
    _connect(api, anon, prov, "outlook", email="user@outlook.example")
    rows = _q(
        "SELECT id, provider, account_email FROM user_calendar_oauth WHERE user_id=$1 ORDER BY provider",
        api.user_id,
    )
    assert [(r["provider"], r["account_email"]) for r in rows] == [
        ("google", "user@google.example"),
        ("outlook", "user@outlook.example"),
    ]

    # Reconnecting the same provider+email updates in place (no duplicate row).
    _connect(api, anon, prov, "outlook", email="user@outlook.example")
    rows_after = _q(
        "SELECT id, provider, account_email FROM user_calendar_oauth WHERE user_id=$1 ORDER BY provider",
        api.user_id,
    )
    assert len(rows_after) == 2

    # Disconnecting one specific calendar leaves the other intact and revokes only that one.
    google_id = next(r["id"] for r in rows_after if r["provider"] == "google")
    prov.routes[("POST", oauth.GOOGLE_REVOKE_URL)] = lambda r: httpx.Response(200)
    assert api.delete(f"/api/me/calendar/oauth/{google_id}").status_code == 204
    assert [c for c in prov.calls if c[1] == oauth.GOOGLE_REVOKE_URL]
    remaining = _q(
        "SELECT provider, account_email FROM user_calendar_oauth WHERE user_id=$1",
        api.user_id,
    )
    assert [(r["provider"], r["account_email"]) for r in remaining] == [
        ("outlook", "user@outlook.example"),
    ]
