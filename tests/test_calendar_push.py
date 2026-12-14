"""Live push calendar sync (StateGov -> Outlook & Google) and org-watchlist
scoping + tenant isolation tests.

All provider HTTP calls run through httpx.MockTransport so nothing hits live
Microsoft Graph or Google Calendar APIs.
"""

# ruff: noqa: F811  (pytest fixtures imported from test_calendar_api / test_calendar_oauth)
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta
from typing import Annotated
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import Depends, Request
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from legtrack_platform import account_purge
from legtrack_platform import calendar_oauth as oauth
from legtrack_platform.auth import get_or_create_user
from legtrack_platform.db import get_session
from legtrack_platform.ics import AR_TZ
from legtrack_platform.main import app
from legtrack_platform.models import User

from .conftest import TEST_DB_URL
from .test_calendar_api import _fresh_cache, _new_user, _q, anon, api  # noqa: F401
from .test_calendar_oauth import (  # noqa: F401
    _back,
    _callback,
    _id_token,
    configured,
    prov,
)


def _seed_meeting(
    *,
    title: str = "HOUSE EDUCATION COMMITTEE",
    location: str = "Room 138, Capitol",
    days_ahead: int = 3,
    hour: int = 10,
    cancelled: bool = False,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Seed a session, committee, and scheduled meeting. Returns (session_id, committee_id, meeting_id)."""
    sid = uuid.uuid4()
    cid = uuid.uuid4()
    mid = uuid.uuid4()
    code = f"T{sid.hex[:6].upper()}"
    when = (
        datetime.now(AR_TZ).replace(hour=hour, minute=0, second=0, microsecond=0)
        + timedelta(days=days_ahead)
    )
    _q(
        "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) VALUES ($1, $2, 2027, 'regular', $3, 'AR')",
        sid,
        code,
        f"Test {code}",
    )
    _q(
        "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) VALUES ($1, $2, $3, $4, 'H')",
        cid,
        sid,
        f"C{cid.hex[:6]}",
        title,
    )
    _q(
        """
        INSERT INTO scheduled_meetings
            (id, arkleg_meeting_id, jurisdiction, committee_id, meeting_date, location, description, is_legislative, is_cancelled)
        VALUES ($1, $2, 'AR', $3, $4, $5, $6, true, $7)
        """,
        mid,
        f"PUSH{mid.hex[:12]}",
        cid,
        when,
        location,
        title,
        cancelled,
    )
    return sid, cid, mid


def _seed_bill_on_agenda(
    session_id: uuid.UUID,
    committee_id: uuid.UUID,
    meeting_id: uuid.UUID,
    measure: str = "SB6",
) -> uuid.UUID:
    bid = uuid.uuid4()
    (m_row,) = _q("SELECT meeting_date FROM scheduled_meetings WHERE id = $1", meeting_id)
    btype = "".join(ch for ch in measure if ch.isalpha()).upper() or "SB"
    bnum = int("".join(ch for ch in measure if ch.isdigit()) or "6")
    chamber = "H" if btype.startswith("H") else "S"
    _q(
        """
        INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, disposition)
        VALUES ($1, $2, $3, $4, $5, $6, 'Higher Education Funding', 'pending')
        """,
        bid,
        session_id,
        measure,
        chamber,
        btype,
        bnum,
    )
    _q(
        """
        INSERT INTO committee_agendas (id, committee_id, bill_id, meeting_date, item_order, is_deferred, source)
        VALUES ($1, $2, $3, $4, 1, false, 'ftp')
        """,
        uuid.uuid4(),
        committee_id,
        bid,
        m_row["meeting_date"],
    )
    return bid


class FakeCalendarServer:
    """In-memory mock of Microsoft Graph and Google Calendar write endpoints."""

    def __init__(self, provider: str):
        self.provider = provider
        self.calendars: dict[str, dict] = {}
        self.events: dict[str, dict[str, dict]] = {}  # cal_id -> {ev_id -> body}
        self.ops: list[tuple[str, str]] = []
        self._seq = 0
        self.fail_next_calendar_404 = False
        self.fail_next_event_404 = False
        self.fail_next_401 = False
        self.token_calls: list[dict] = []

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        method = request.method

        # Google revoke endpoint
        if url == oauth.GOOGLE_REVOKE_URL:
            self.ops.append((method, "revoke"))
            return httpx.Response(200)

        # Token endpoint
        if url == oauth.PROVIDERS[self.provider].token_url:
            form = parse_qs(request.content.decode())
            self.token_calls.append(form)
            scope = oauth.PROVIDERS[self.provider].write_scope
            return httpx.Response(
                200,
                json={
                    "access_token": f"tok-{len(self.token_calls)}",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                    "refresh_token": f"ref-{len(self.token_calls)}",
                    "scope": scope,
                    "id_token": _id_token("esther@asusystem.edu"),
                },
            )

        if self.fail_next_401:
            self.fail_next_401 = False
            return httpx.Response(401, json={"error": "unauthorized"})

        base = (
            oauth.GRAPH_CALENDARS
            if self.provider == "outlook"
            else oauth.GOOGLE_CALENDARS
        )
        assert url.startswith(base), f"Unexpected write/read URL outside secondary calendars: {url}"
        tail = url[len(base) :]
        body = json.loads(request.content.decode()) if request.content else {}

        # List or create secondary calendar
        if tail == "":
            self.ops.append((method, "calendars"))
            if method == "GET":
                return httpx.Response(200, json={"value": list(self.calendars.values())})
            if method == "POST":
                cid = self._next_id("cal")
                entry = {"id": cid, **body, "isDefaultCalendar": False}
                self.calendars[cid] = entry
                self.events[cid] = {}
                return httpx.Response(201, json=entry)

        parts = [p for p in tail.split("/") if p]
        cal_id = parts[0]

        if self.fail_next_calendar_404:
            self.fail_next_calendar_404 = False
            self.calendars.pop(cal_id, None)
            self.events.pop(cal_id, None)
            return httpx.Response(404, json={"error": "not_found"})

        # Single calendar GET / DELETE
        if len(parts) == 1:
            self.ops.append((method, f"cal:{cal_id}"))
            if cal_id not in self.calendars:
                return httpx.Response(404, json={"error": "not_found"})
            if method == "GET":
                return httpx.Response(200, json=self.calendars[cal_id])
            if method == "DELETE":
                self.calendars.pop(cal_id, None)
                self.events.pop(cal_id, None)
                return httpx.Response(204)

        # Events collection POST
        if len(parts) == 2 and parts[1] == "events":
            self.ops.append((method, f"events:{cal_id}"))
            if cal_id not in self.calendars:
                return httpx.Response(404, json={"error": "calendar_not_found"})
            if method == "POST":
                req_id = body.get("id") if self.provider == "google" else None
                eid = str(req_id) if req_id else self._next_id("ev")
                if eid in self.events[cal_id]:
                    return httpx.Response(409, json={"error": "already_exists"})
                self.events[cal_id][eid] = {**body, "id": eid}
                return httpx.Response(201, json=self.events[cal_id][eid])

        # Single event PATCH / DELETE
        if len(parts) == 3 and parts[1] == "events":
            ev_id = parts[2]
            self.ops.append((method, f"event:{cal_id}:{ev_id}"))
            if cal_id not in self.calendars:
                return httpx.Response(404, json={"error": "calendar_not_found"})
            if self.fail_next_event_404:
                self.fail_next_event_404 = False
                self.events[cal_id].pop(ev_id, None)
                return httpx.Response(404, json={"error": "event_not_found"})
            if ev_id not in self.events[cal_id]:
                return httpx.Response(404, json={"error": "event_not_found"})
            if method == "PATCH":
                self.events[cal_id][ev_id].update(body)
                return httpx.Response(200, json=self.events[cal_id][ev_id])
            if method == "DELETE":
                self.events[cal_id].pop(ev_id, None)
                return httpx.Response(204)

        return httpx.Response(404, json={"error": f"unhandled {method} {url}"})


def _make_org_client(org_id: str | None) -> tuple[TestClient, uuid.UUID, str]:
    uid, clerk = _new_user()

    async def _session_dep():
        engine = create_async_engine(TEST_DB_URL, future=True)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as s:
                yield s
        finally:
            await engine.dispose()

    async def _user_dep(
        request: Request, s: Annotated[AsyncSession, Depends(get_session)]
    ) -> User:
        if org_id:
            request.state.claims = {"sub": clerk, "org_id": org_id}
        else:
            request.state.claims = {"sub": clerk}
        return (await s.execute(select(User).where(User.clerk_user_id == clerk))).scalar_one()

    app.dependency_overrides[get_session] = _session_dep
    app.dependency_overrides[get_or_create_user] = _user_dep
    client = TestClient(app)
    return client, uid, clerk


def _connect_push(
    client: TestClient,
    anon_client: TestClient,
    provider: str,
    *,
    scope: str = "tracked",
) -> dict:
    start = client.post(
        f"/api/me/calendar/oauth/{provider}/start",
        json={"mode": "both", "scope": scope},
    )
    assert start.status_code == 200, start.text
    url = start.json()["url"]
    flow = start.json()["flow"]
    q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert q["scope"] == oauth.PROVIDERS[provider].write_scope

    cb = _callback(anon_client, provider, code="auth-code-1", state=q["state"])
    ret = _back(cb)
    assert ret["cal"] == "done" and ret["push"] == "1"

    done = client.post(
        "/api/me/calendar/oauth/complete",
        json={"ticket": ret["ticket"], "flow": flow},
    )
    assert done.status_code == 200, done.text
    return done.json()


@pytest.mark.parametrize("provider", ["outlook", "google"])
def test_push_lifecycle_quiet_patch_delete_and_disconnect(
    configured, monkeypatch, api, anon, provider
):
    server = FakeCalendarServer(provider)
    monkeypatch.setattr(
        oauth,
        "http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(server.handler)),
    )

    sid, cid, mid = _seed_meeting(title="SENATE EDUCATION COMMITTEE", location="Room 207")
    bid = _seed_bill_on_agenda(sid, cid, mid, "SB6")
    _q(
        "INSERT INTO tracked_bills (user_id, bill_id, tag) VALUES ($1, $2, 'monitor')",
        api.user_id,
        bid,
    )

    # 1. Connect with write scope -> creates dedicated "StateGov" secondary calendar and pushes SB 6 hearing.
    done = _connect_push(api, anon, provider)
    assert done["can_write"] is True
    assert done["push_enabled"] is True
    assert done["sync"]["synced"] is True
    assert done["sync"]["created"] == 1
    assert done["sync"]["updated"] == 0
    assert done["sync"]["deleted"] == 0

    assert len(server.calendars) == 1
    cal_id = next(iter(server.calendars))
    assert len(server.events[cal_id]) == 1
    ev = next(iter(server.events[cal_id].values()))
    title_key = "subject" if provider == "outlook" else "summary"
    assert ev[title_key] == "Senate Education Committee"

    # 2. Quiet when nothing changed: second sync makes ZERO event POST/PATCH/DELETE calls.
    server.ops.clear()
    r = api.post("/api/me/calendar/push/sync")
    assert r.status_code == 200, r.text
    assert r.json()["sync"]["unchanged"] == 1
    assert r.json()["sync"]["created"] == 0
    assert r.json()["sync"]["updated"] == 0
    assert not any(op[0] in ("POST", "PATCH", "DELETE") for op in server.ops)

    # 3. Room + cancellation change in DB -> PATCHes existing remote event in place.
    _q(
        "UPDATE scheduled_meetings SET location = 'Room 171, MAC', is_cancelled = true, updated_at = now() WHERE id = $1",
        mid,
    )
    server.ops.clear()
    r = api.post("/api/me/calendar/push/sync")
    assert r.status_code == 200, r.text
    assert r.json()["sync"]["updated"] == 1
    assert any(op[0] == "PATCH" for op in server.ops)
    ev = next(iter(server.events[cal_id].values()))
    assert ev[title_key].startswith("Cancelled: ")
    if provider == "outlook":
        assert ev["location"]["displayName"] == "Room 171, MAC"
        assert ev["showAs"] == "free"
    else:
        assert ev["location"] == "Room 171, MAC"
        assert ev["transparency"] == "transparent"

    # 4. Unfollowing the bill -> DELETEs remote event cleanly.
    _q("DELETE FROM tracked_bills WHERE user_id = $1 AND bill_id = $2", api.user_id, bid)
    r = api.post("/api/me/calendar/push/sync")
    assert r.status_code == 200, r.text
    assert r.json()["sync"]["deleted"] == 1
    assert len(server.events[cal_id]) == 0

    # 5. Disconnect -> deletes the dedicated "StateGov" secondary calendar and DB tracking rows.
    del_r = api.delete("/api/me/calendar/external")
    assert del_r.status_code == 204
    assert len(server.calendars) == 0
    assert not _q("SELECT 1 FROM user_calendar_push_events WHERE user_id = $1", api.user_id)


def test_push_self_heals_deleted_calendar_and_preserves_outlook_write_scope_on_refresh(
    configured, monkeypatch, api, anon
):
    server = FakeCalendarServer("outlook")
    monkeypatch.setattr(
        oauth,
        "http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(server.handler)),
    )

    sid, cid, mid = _seed_meeting(title="JOINT BUDGET COMMITTEE")
    bid = _seed_bill_on_agenda(sid, cid, mid, "HB1001")
    _q(
        "INSERT INTO tracked_bills (user_id, bill_id, tag) VALUES ($1, $2, 'for')",
        api.user_id,
        bid,
    )

    done = _connect_push(api, anon, "outlook")
    old_cal_id = done["sync"]["calendar_id"]
    assert old_cal_id in server.calendars

    # Simulate user deleting the secondary "StateGov" calendar in Outlook + an expired token (401).
    server.fail_next_401 = True
    server.fail_next_calendar_404 = True
    r = api.post("/api/me/calendar/push/sync")
    assert r.status_code == 200, r.text
    assert r.json()["sync"]["synced"] is True
    new_cal_id = r.json()["sync"]["calendar_id"]
    assert new_cal_id != old_cal_id
    assert len(server.events[new_cal_id]) == 1

    # Verify the refresh token call preserved Calendars.ReadWrite (never downgraded to Calendars.Read).
    refresh_calls = [c for c in server.token_calls if c.get("grant_type") == ["refresh_token"]]
    assert refresh_calls
    assert "Calendars.ReadWrite" in refresh_calls[-1]["scope"][0]


def test_push_toggle_scope_and_read_only_guard(configured, monkeypatch, api, anon):
    server = FakeCalendarServer("google")
    monkeypatch.setattr(
        oauth,
        "http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(server.handler)),
    )
    _seed_meeting(title="UNTRACKED COMMITTEE")

    done = _connect_push(api, anon, "google", scope="tracked")
    assert done["sync"]["total"] == 0

    # Switch scope to "all" -> now pushes the untracked committee too.
    r = api.put("/api/me/calendar/push", json={"scope": "all"})
    assert r.status_code == 200, r.text
    assert r.json()["scope"] == "all"
    assert r.json()["sync"]["created"] >= 1

    # Pause push -> clears remote events without disconnecting OAuth.
    r = api.put("/api/me/calendar/push", json={"enabled": False})
    assert r.status_code == 200, r.text
    assert r.json()["enabled"] is False
    assert not _q("SELECT 1 FROM user_calendar_push_events WHERE user_id = $1", api.user_id)

    # Read-only row refuses enabling push.
    _q("UPDATE user_calendar_oauth SET can_write = false WHERE user_id = $1", api.user_id)
    bad = api.put("/api/me/calendar/push", json={"enabled": True})
    assert bad.status_code == 400
    assert bad.json()["detail"]["code"] == "write_access_required"


def test_google_push_only_mode_uses_non_sensitive_scope_without_primary_read(
    configured, monkeypatch, api, anon
):
    server = FakeCalendarServer("google")

    def push_only_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url.copy_with(query=None)) == oauth.PROVIDERS["google"].token_url:
            return httpx.Response(
                200,
                json={
                    "access_token": "tok-push-only",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                    "refresh_token": "ref-push-only",
                    "scope": oauth.PROVIDERS["google"].push_scope,
                    "id_token": _id_token("esther@asusystem.edu"),
                },
            )
        return server.handler(request)

    monkeypatch.setattr(
        oauth,
        "http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(push_only_handler)),
    )
    start = api.post(
        "/api/me/calendar/oauth/google/start",
        json={"mode": "push", "scope": "tracked"},
    )
    assert start.status_code == 200, start.text
    q = {k: v[0] for k, v in parse_qs(urlsplit(start.json()["url"]).query).items()}
    assert q["scope"] == "openid email https://www.googleapis.com/auth/calendar.app.created"
    assert "readonly" not in q["scope"]

    cb = _callback(anon, "google", code="code-1", state=q["state"])
    ret = _back(cb)
    done = api.post(
        "/api/me/calendar/oauth/complete",
        json={"ticket": ret["ticket"], "flow": start.json()["flow"]},
    )
    assert done.status_code == 200, done.text
    assert done.json()["can_write"] is True
    assert done.json()["push_enabled"] is True

    # Overlay read (/me/calendar/external) stays cleanly disconnected without touching Google primary.
    ext = api.get("/api/me/calendar/external", params={"from": "2026-12-14", "to": "2026-12-20"})
    assert ext.status_code == 200
    assert ext.json()["connected"] is False

    # Push status shows live sync active.
    st = api.get("/api/me/calendar/push").json()
    assert st["connected"] is True and st["enabled"] is True and st["can_write"] is True


def test_recap_queued_hearings_included_in_tracked_push_and_counts(
    configured, monkeypatch, api, anon
):
    """Hearings a reader tapped 'Get recap' on (`hearing_coverage`) count under
    Tracked by hearing key OR by (meeting_date, committee_name), and GET
    /me/calendar/push exposes live tracked_count & all_count."""
    server = FakeCalendarServer("google")
    monkeypatch.setattr(
        oauth,
        "http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(server.handler)),
    )
    tag = uuid.uuid4().hex[:6].upper()
    _seed_meeting(
        title=f"JUDICIARY COMMITTEE - SENATE AND HOUSE {tag}", days_ahead=2
    )
    _, _, mid_name = _seed_meeting(
        title=f"ALC - GAME & FISH/STATE POLICE {tag}", days_ahead=2, hour=15
    )
    _seed_meeting(title=f"UNWATCHED COMMITTEE {tag}", days_ahead=3)

    (m_row,) = _q("SELECT meeting_date FROM scheduled_meetings WHERE id = $1", mid_name)
    m_day = m_row["meeting_date"].astimezone(AR_TZ).date()

    # 1. Reversed-word-order committee name ("Senate Judiciary" -> "Judiciary Committee, Senate and House")
    #    with a mismatched foreign UUID (like staging bundle vs staging DB) AND org-scoped tenant_key
    #    while push_org_id is NULL!
    _q(
        """
        INSERT INTO hearing_coverage (tenant_key, user_id, hearing_key, committee_name, meeting_date)
        VALUES ($1, $2, $3, $4, $6),
               ($7, $2, 'sliq-12345', $5, $6)
        """,
        f"user:{api.clerk}",
        api.clerk,
        str(uuid.uuid4()),
        f"Senate Judiciary {tag}",
        f"Game & Fish/state Police {tag}",
        m_day,
        f"org:org_other{tag.lower()}",
    )

    # Preview counts before connecting reflect both queued recaps!
    pre = api.get("/api/me/calendar/push").json()
    assert pre["tracked_count"] == 2
    assert pre["all_count"] >= 3

    done = _connect_push(api, anon, "google", scope="tracked")
    assert done["sync"]["created"] == 2
    cal_id = done["sync"]["calendar_id"]
    descs = [ev["description"] for ev in server.events[cal_id].values()]
    assert all("Recap queued" in d for d in descs)

    # Feed (.ics) also includes both queued recaps.
    feed = api.post("/api/me/calendar/feed").json()
    tok = feed["url"].rsplit("/", 1)[1][: -len(".ics")]
    ics_text = anon.get(f"/api/calendar/{tok}.ics").text
    assert "Judiciary Committee\\, Senate and House" in ics_text
    assert "Recap queued" in ics_text


def test_org_watchlists_included_in_feed_and_push_with_strict_viewer_isolation(
    configured, monkeypatch, anon
):
    """ASU-style org watchlist sync:
    - Normal org member gets hearings carrying bills from org:<org_id> watchlists
      in BOTH the .ics feed and Outlook/Google live push.
    - Scoped viewer ONLY sees lists granted in watch_list_viewer_grants.
    - Restricted user sees ZERO org watchlist hearings.
    - Removing a member from the org clears feed_org_id and push_org_id.
    """
    org_id = f"org_test{uuid.uuid4().hex[:8]}"
    org_key = f"org:{org_id}"

    sid1, cid1, mid1 = _seed_meeting(title="HIGHER ED HEARING", days_ahead=4)
    bid1 = _seed_bill_on_agenda(sid1, cid1, mid1, "SB6")
    sid2, cid2, mid2 = _seed_meeting(title="CLIENT CONFIDENTIAL HEARING", days_ahead=5)
    bid2 = _seed_bill_on_agenda(sid2, cid2, mid2, "HB999")

    _q(
        """
        INSERT INTO tenant_watch_subscriptions
            (id, tenant_key, item_type, jurisdiction, bill_id, watchlist_id, watchlist_label)
        VALUES ($1, $2, 'bill', 'AR', $3, 'list-asu', 'ASU Priorities'),
               ($4, $2, 'bill', 'AR', $5, 'list-other', 'Other Client')
        """,
        uuid.uuid4(),
        org_key,
        bid1,
        uuid.uuid4(),
        bid2,
    )

    # 1. Normal org member sees BOTH org lists in ICS feed (with LAST-MODIFIED + SEQUENCE) and push sync.
    client, uid, clerk = _make_org_client(org_id)
    try:
        feed = client.post("/api/me/calendar/feed").json()
        token = feed["url"].rsplit("/", 1)[1][: -len(".ics")]
        ics_resp = anon.get(f"/api/calendar/{token}.ics")
        assert ics_resp.status_code == 200
        assert "Higher Ed Hearing" in ics_resp.text
        assert "Client Confidential Hearing" in ics_resp.text
        assert "LAST-MODIFIED:" in ics_resp.text
        assert "SEQUENCE:" in ics_resp.text

        server = FakeCalendarServer("outlook")
        monkeypatch.setattr(
            oauth,
            "http_client",
            lambda: httpx.AsyncClient(transport=httpx.MockTransport(server.handler)),
        )
        done = _connect_push(client, anon, "outlook")
        assert done["sync"]["created"] == 2

        # 2. Scope this user to ONLY 'list-asu' -> 'list-other' disappears from feed AND gets deleted from Outlook!
        _q(
            "INSERT INTO org_member_list_scope (org_id, user_id, scoped) VALUES ($1, $2, true)",
            org_id,
            clerk,
        )
        _q(
            "INSERT INTO watch_list_viewer_grants (org_id, list_id, user_id, granted_by) VALUES ($1, 'list-asu', $2, 'admin')",
            org_id,
            clerk,
        )
        ics_scoped = anon.get(f"/api/calendar/{token}.ics").text
        assert "Higher Ed Hearing" in ics_scoped
        assert "Client Confidential Hearing" not in ics_scoped

        sync_scoped = client.post("/api/me/calendar/push/sync").json()
        assert sync_scoped["sync"]["deleted"] == 1
        assert sync_scoped["sync"]["total"] == 1

        # 3. Restricting the user cuts off ALL org watchlists (fail closed).
        _q(
            "INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id, email) VALUES ($1, $2, $3)",
            org_id,
            clerk,
            f"{clerk}@example.com",
        )
        ics_restricted = anon.get(f"/api/calendar/{token}.ics").text
        assert "Higher Ed Hearing" not in ics_restricted

        # 4. Removing the member from the org clears feed_org_id and push_org_id.
        async def _remove():
            engine = create_async_engine(TEST_DB_URL, future=True)
            factory = async_sessionmaker(engine, expire_on_commit=False)
            try:
                async with factory() as s:
                    await account_purge.remove_org_member(s, org_id, clerk)
                    await s.commit()
            finally:
                await engine.dispose()

        asyncio.run(_remove())
        (link_row,) = _q("SELECT feed_org_id FROM user_calendar_links WHERE user_id = $1", uid)
        (oauth_row,) = _q("SELECT push_org_id FROM user_calendar_oauth WHERE user_id = $1", uid)
        assert link_row["feed_org_id"] is None
        assert oauth_row["push_org_id"] is None
    finally:
        app.dependency_overrides.pop(get_session, None)
        app.dependency_overrides.pop(get_or_create_user, None)


def test_multi_calendar_outlook_and_google_simultaneous_push_and_cap(
    configured, monkeypatch, api, anon
):
    """Connecting both Outlook and Google keeps both active, pushes hearings to
    both dedicated StateGov calendars, updates/deletes on both, isolates
    disconnecting one, and enforces MAX_OAUTH_CONNECTIONS (5)."""
    outlook_srv = FakeCalendarServer("outlook")
    google_srv = FakeCalendarServer("google")
    next_email = {"value": "user@outlook.example"}

    def router_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        if url == oauth.PROVIDERS["outlook"].token_url:
            resp = outlook_srv.handler(request)
            data = resp.json()
            data["id_token"] = _id_token(next_email["value"])
            return httpx.Response(200, json=data)
        if url == oauth.PROVIDERS["google"].token_url:
            resp = google_srv.handler(request)
            data = resp.json()
            data["id_token"] = _id_token(next_email["value"])
            return httpx.Response(200, json=data)
        if url.startswith(oauth.GRAPH_CALENDARS):
            return outlook_srv.handler(request)
        return google_srv.handler(request)

    monkeypatch.setattr(
        oauth,
        "http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(router_handler)),
    )

    sid, cid, mid = _seed_meeting(title="SENATE JUDICIARY COMMITTEE", location="Room 171")
    bid = _seed_bill_on_agenda(sid, cid, mid, "SB42")
    _q(
        "INSERT INTO tracked_bills (user_id, bill_id, tag) VALUES ($1, $2, 'monitor')",
        api.user_id,
        bid,
    )

    # 1. Connect Outlook first, then Google second -> both stay connected and both get the hearing.
    next_email["value"] = "user@outlook.example"
    d_out = _connect_push(api, anon, "outlook")
    assert d_out["sync"]["created"] == 1

    next_email["value"] = "user@gmail.example"
    d_goo = _connect_push(api, anon, "google")
    assert d_goo["sync"]["created"] == 1

    st = api.get("/api/me/calendar/push").json()
    assert st["connected"] is True and st["enabled"] is True
    assert st["max_connections"] == 5
    assert len(st["connections"]) == 2
    by_prov = {c["provider"]: c for c in st["connections"]}
    assert set(by_prov) == {"outlook", "google"}
    assert by_prov["outlook"]["account"] == "user@outlook.example"
    assert by_prov["google"]["account"] == "user@gmail.example"
    assert by_prov["outlook"]["event_count"] == 1
    assert by_prov["google"]["event_count"] == 1

    out_cal = by_prov["outlook"]["calendar_id"]
    goo_cal = by_prov["google"]["calendar_id"]
    assert len(outlook_srv.events[out_cal]) == 1
    assert len(google_srv.events[goo_cal]) == 1

    # 2. Updating the meeting + syncing reconciles BOTH calendars.
    _q(
        "UPDATE scheduled_meetings SET location = 'Room 207, MAC', updated_at = now() WHERE id = $1",
        mid,
    )
    res = api.post("/api/me/calendar/push/sync")
    assert res.status_code == 200, res.text
    assert res.json()["sync"]["updated"] == 2
    assert next(iter(outlook_srv.events[out_cal].values()))["location"]["displayName"] == "Room 207, MAC"
    assert next(iter(google_srv.events[goo_cal].values()))["location"] == "Room 207, MAC"

    # 3. Pausing only Outlook leaves Google active and untouched.
    out_id = by_prov["outlook"]["id"]
    pause = api.put("/api/me/calendar/push", json={"connection_id": out_id, "enabled": False})
    assert pause.status_code == 200, pause.text
    p_by = {c["provider"]: c for c in pause.json()["connections"]}
    assert p_by["outlook"]["enabled"] is False
    assert p_by["google"]["enabled"] is True
    assert len(outlook_srv.events[out_cal]) == 0
    assert len(google_srv.events[goo_cal]) == 1

    # 4. Removing Outlook deletes Outlook's StateGov calendar while Google stays intact.
    rm = api.delete(f"/api/me/calendar/oauth/{out_id}")
    assert rm.status_code == 204
    assert out_cal not in outlook_srv.calendars
    assert goo_cal in google_srv.calendars
    after_rm = api.get("/api/me/calendar/push").json()
    assert len(after_rm["connections"]) == 1
    assert after_rm["connections"][0]["provider"] == "google"

    # 5. Connecting up to 5 calendars works; a 6th distinct account is rejected with max_calendars_reached.
    for idx in range(2, 6):
        next_email["value"] = f"acct{idx}@outlook.example"
        _connect_push(api, anon, "outlook")
    assert len(api.get("/api/me/calendar/push").json()["connections"]) == 5

    next_email["value"] = "sixth@google.example"
    start = api.post("/api/me/calendar/oauth/google/start", json={"mode": "push", "scope": "tracked"})
    q = {k: v[0] for k, v in parse_qs(urlsplit(start.json()["url"]).query).items()}
    cb = _callback(anon, "google", code="auth-code-6", state=q["state"])
    ret = _back(cb)
    over = api.post(
        "/api/me/calendar/oauth/complete",
        json={"ticket": ret["ticket"], "flow": start.json()["flow"]},
    )
    assert over.status_code == 400
    assert over.json()["detail"]["code"] == "max_calendars_reached"


def test_recap_watchlist_overlap_removal_never_deletes_tracked_event(
    configured, monkeypatch, api, anon
):
    """Removing 'Get recap' on a meeting still covered by a tracked bill must
    PATCH (not DELETE) the event on both calendars; untracking the bill while
    recap is still queued must keep the event."""
    outlook_srv = FakeCalendarServer("outlook")
    google_srv = FakeCalendarServer("google")

    def router_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        if url == oauth.PROVIDERS["outlook"].token_url or url.startswith(oauth.GRAPH_CALENDARS):
            return outlook_srv.handler(request)
        return google_srv.handler(request)

    monkeypatch.setattr(
        oauth,
        "http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(router_handler)),
    )

    sid, cid, mid = _seed_meeting(title="SENATE EDUCATION COMMITTEE", location="Room 207")
    bid = _seed_bill_on_agenda(sid, cid, mid, "SB77")
    _q(
        "INSERT INTO tracked_bills (user_id, bill_id, tag) VALUES ($1, $2, 'monitor')",
        api.user_id,
        bid,
    )
    (m_row,) = _q("SELECT meeting_date FROM scheduled_meetings WHERE id = $1", mid)
    m_day = m_row["meeting_date"].astimezone(AR_TZ).date()

    # Queue recap on the SAME meeting that is already tracked via SB 77.
    _q(
        """
        INSERT INTO hearing_coverage (tenant_key, user_id, hearing_key, committee_name, meeting_date)
        VALUES ($1, $2, $3, 'Senate Education Committee', $4)
        """,
        f"user:{api.clerk}",
        api.clerk,
        str(mid),
        m_day,
    )

    _connect_push(api, anon, "outlook")
    _connect_push(api, anon, "google")
    out_cal = next(iter(outlook_srv.calendars))
    goo_cal = next(iter(google_srv.calendars))
    assert "Recap queued" in next(iter(google_srv.events[goo_cal].values()))["description"]
    assert "SB 77 on agenda" in next(iter(google_srv.events[goo_cal].values()))["description"]

    # 1. Remove recap -> both calendars PATCH description without deleting the event.
    _q("DELETE FROM hearing_coverage WHERE user_id = $1 AND hearing_key = $2", api.clerk, str(mid))
    outlook_srv.ops.clear()
    google_srv.ops.clear()
    r = api.post("/api/me/calendar/push/sync")
    assert r.status_code == 200, r.text
    assert r.json()["sync"]["updated"] == 2
    assert r.json()["sync"]["deleted"] == 0
    assert len(outlook_srv.events[out_cal]) == 1
    assert len(google_srv.events[goo_cal]) == 1
    assert "Recap queued" not in next(iter(google_srv.events[goo_cal].values()))["description"]
    assert "SB 77 on agenda" in next(iter(google_srv.events[goo_cal].values()))["description"]

    # 2. Re-queue recap, then untrack SB 77 -> event stays on BOTH calendars with 'Recap queued'.
    _q(
        """
        INSERT INTO hearing_coverage (tenant_key, user_id, hearing_key, committee_name, meeting_date)
        VALUES ($1, $2, $3, 'Senate Education Committee', $4)
        """,
        f"user:{api.clerk}",
        api.clerk,
        str(mid),
        m_day,
    )
    api.post("/api/me/calendar/push/sync")
    _q("DELETE FROM tracked_bills WHERE user_id = $1 AND bill_id = $2", api.user_id, bid)
    r2 = api.post("/api/me/calendar/push/sync")
    assert r2.status_code == 200, r2.text
    assert r2.json()["sync"]["deleted"] == 0
    assert len(outlook_srv.events[out_cal]) == 1
    assert len(google_srv.events[goo_cal]) == 1
    assert "Recap queued" in next(iter(google_srv.events[goo_cal].values()))["description"]
    assert "SB 77 on agenda" not in next(iter(google_srv.events[goo_cal].values()))["description"]


def test_recap_matching_precision_no_sibling_leak_and_alc_tax_null_date(
    configured, monkeypatch, api, anon
):
    """Exact-first token resolution prevents sibling committee cross-matches
    (Review vs Highway Commission Review; Joint Budget vs JBC-Claims), handles
    ALC / Revenue & Tax / joint meeting forms, and skips NULL meeting_date."""
    server = FakeCalendarServer("google")
    monkeypatch.setattr(
        oauth,
        "http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(server.handler)),
    )
    _, _, mid_rev = _seed_meeting(title="ALC - REVIEW SUBCOMMITTEE", days_ahead=24, hour=10)
    _, _, mid_hwy = _seed_meeting(
        title="ALC - HIGHWAY COMMISSION REVIEW AND ADVISORY SUBCOMMITTEE",
        days_ahead=24,
        hour=15,
    )
    _, _, mid_jbc = _seed_meeting(title="JOINT BUDGET COMMITTEE", days_ahead=25, hour=9)
    _, _, mid_clm = _seed_meeting(title="JBC - CLAIMS SUBCOMMITTEE", days_ahead=25, hour=13)
    _, _, mid_alc = _seed_meeting(title="ARKANSAS LEGISLATIVE COUNCIL", days_ahead=26, hour=10)
    _, _, mid_tax = _seed_meeting(title="SENATE REVENUE AND TAXATION COMMITTEE", days_ahead=27, hour=10)
    _, _, mid_jud = _seed_meeting(title="JUDICIARY COMMITTEE - SENATE AND HOUSE", days_ahead=28, hour=10)
    _, _, mid_null = _seed_meeting(title="SENATE JUDICIARY", days_ahead=29, hour=10)
    seeded_ids = [mid_rev, mid_hwy, mid_jbc, mid_clm, mid_alc, mid_tax, mid_jud, mid_null]
    try:
        def _day_of(mid):
            return _q("SELECT meeting_date FROM scheduled_meetings WHERE id = $1", mid)[0]["meeting_date"].astimezone(AR_TZ).date()

        # Insert foreign-key recaps using frontend display strings + a NULL-date row.
        entries = [
            ("Review", _day_of(mid_rev)),
            ("Joint Budget", _day_of(mid_jbc)),
            ("Arkansas Legislative Council (ALC)", _day_of(mid_alc)),
            ("Senate Revenue & Tax", _day_of(mid_tax)),
            ("Judiciary, joint meeting", _day_of(mid_jud)),
            ("Senate Judiciary", None),  # NULL date must NOT wildcard-match day 29!
        ]
        for idx, (cname, mday) in enumerate(entries):
            _q(
                """
                INSERT INTO hearing_coverage (tenant_key, user_id, hearing_key, committee_name, meeting_date)
                VALUES ($1, $2, $3, $4, $5)
                """,
                f"user:{api.clerk}",
                api.clerk,
                f"foreign-{idx}-{uuid.uuid4().hex[:6]}",
                cname,
                mday,
            )

        done = _connect_push(api, anon, "google", scope="tracked")
        cal_id = done["sync"]["calendar_id"]
        summaries = sorted(ev["summary"] for ev in server.events[cal_id].values())
        assert len(summaries) == 5, f"Expected exactly 5 non-sibling matches, got: {summaries}"
        assert not any("Highway Commission" in s for s in summaries)
        assert not any("Claims" in s for s in summaries)
        assert any("Arkansas Legislative Council" in s for s in summaries)
        assert any("Revenue and Taxation" in s for s in summaries)
        assert any("Judiciary" in s for s in summaries)
    finally:
        for mid in seeded_ids:
            _q("DELETE FROM scheduled_meetings WHERE id = $1", mid)


def test_pasting_ics_preserves_push_calendars_and_mid_sync_recreate_repopulates_all(
    configured, monkeypatch, api, anon
):
    """Pasting an .ics link (and disconnecting with ?link_only=1) never wipes
    active push calendars; mid-sync CalendarNotFoundError restarts and pushes
    earlier unchanged meetings too."""
    from legtrack_platform import safe_fetch

    server = FakeCalendarServer("google")
    monkeypatch.setattr(
        oauth,
        "http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(server.handler)),
    )
    ics_body = (
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
        b"BEGIN:VEVENT\r\nUID:e1@test\r\nDTSTART:20261215T150000Z\r\n"
        b"DTEND:20261215T160000Z\r\nSUMMARY:Personal Lunch\r\nEND:VEVENT\r\n"
        b"END:VCALENDAR\r\n"
    )
    monkeypatch.setattr(safe_fetch, "check_url", lambda u: None)

    async def _fake_fetch(u: str) -> bytes:
        return ics_body

    monkeypatch.setattr(safe_fetch, "fetch", _fake_fetch)

    sid1, cid1, mid1 = _seed_meeting(title="FIRST TRACKED COMMITTEE", days_ahead=3, hour=9)
    bid1 = _seed_bill_on_agenda(sid1, cid1, mid1, "HB101")
    sid2, cid2, mid2 = _seed_meeting(title="SECOND TRACKED COMMITTEE", days_ahead=3, hour=14)
    bid2 = _seed_bill_on_agenda(sid2, cid2, mid2, "HB102")
    _q(
        "INSERT INTO tracked_bills (user_id, bill_id, tag) VALUES ($1, $2, 'monitor'), ($1, $3, 'monitor')",
        api.user_id,
        bid1,
        bid2,
    )

    done = _connect_push(api, anon, "google", scope="tracked")
    assert done["sync"]["created"] == 2
    cal_id = done["sync"]["calendar_id"]

    # 1. Paste an .ics link -> Google push connection survives untouched!
    put_ext = api.put("/api/me/calendar/external", json={"url": "https://calendar.example.test/me.ics"})
    assert put_ext.status_code == 200, put_ext.text
    st = api.get("/api/me/calendar/push").json()
    assert st["connected"] is True and st["enabled"] is True and len(st["connections"]) == 1

    # Disconnect with ?link_only=1 -> clears pasted link, keeps push calendar!
    del_link = api.delete("/api/me/calendar/external?link_only=1")
    assert del_link.status_code == 204
    assert len(api.get("/api/me/calendar/push").json()["connections"]) == 1

    # 2. Change ONLY meeting #2 while deleting the remote calendar mid-sync
    #    (so meeting #1 hits the unchanged skip before meeting #2 raises 404).
    _q(
        "UPDATE scheduled_meetings SET location = 'Room 999', updated_at = now() WHERE id = $1",
        mid2,
    )
    orig_handler = server.handler
    tripped = {"done": False}

    def mid_sync_404_handler(request: httpx.Request) -> httpx.Response:
        if (
            not tripped["done"]
            and request.method == "PATCH"
            and "/events/" in str(request.url)
        ):
            tripped["done"] = True
            server.calendars.pop(cal_id, None)
            server.events.pop(cal_id, None)
            return httpx.Response(404, json={"error": "calendar_not_found"})
        return orig_handler(request)

    monkeypatch.setattr(
        oauth,
        "http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(mid_sync_404_handler)),
    )
    res = api.post("/api/me/calendar/push/sync")
    assert res.status_code == 200, res.text
    new_cal = res.json()["sync"]["calendar_id"]
    assert new_cal != cal_id
    # BOTH meeting #1 and meeting #2 must exist on the recreated calendar!
    assert len(server.events[new_cal]) == 2


def test_concurrent_google_sync_creates_single_calendar_and_no_duplicates(
    configured, monkeypatch, api, anon
):
    """Two overlapping sync_connection calls on one Google connection must be
    serialized by the advisory lock and produce exactly 1 calendar and 1 event."""
    from legtrack_platform import calendar_push as push_sync

    server = FakeCalendarServer("google")
    orig_handler = server.handler

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            await asyncio.sleep(0.05)
        return orig_handler(request)

    monkeypatch.setattr(
        oauth,
        "http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(slow_handler)),
    )

    sid, cid, mid = _seed_meeting(title="CONCURRENT TEST COMMITTEE", days_ahead=3)
    bid = _seed_bill_on_agenda(sid, cid, mid, "SB505")
    _q(
        "INSERT INTO tracked_bills (user_id, bill_id, tag) VALUES ($1, $2, 'monitor')",
        api.user_id,
        bid,
    )

    # Seed an enabled Google connection with no calendar yet so both races try to create it.
    _connect_push(api, anon, "google", scope="tracked")
    conn_id = uuid.UUID(api.get("/api/me/calendar/push").json()["connections"][0]["id"])
    # Reset remote + DB calendar state to simulate simultaneous first syncs.
    server.calendars.clear()
    server.events.clear()
    _q("DELETE FROM user_calendar_push_events WHERE connection_id = $1", conn_id)
    _q("UPDATE user_calendar_oauth SET push_calendar_id = NULL WHERE id = $1", conn_id)

    async def _race():
        engine = create_async_engine(TEST_DB_URL, future=True)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async def _one():
                async with factory() as s:
                    return await push_sync.sync_connection(s, conn_id)

            return await asyncio.gather(_one(), _one())
        finally:
            await engine.dispose()

    r1, r2 = asyncio.run(_race())
    assert r1.synced and r2.synced
    assert len(server.calendars) == 1
    cal_id = next(iter(server.calendars))
    assert len(server.events[cal_id]) == 1
