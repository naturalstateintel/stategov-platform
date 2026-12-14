"""The reader's calendar API (api/calendar.py) and legislator_id on
preferences.

Each test signs in as its own fresh user, so the shared test database never
leaks state between tests. Seeding uses raw asyncpg; the external calendar
tests swap the SSRF guard's resolver and opener for fakes, so nothing here
touches the network.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from typing import Annotated

import asyncpg
import httpcore
import icalendar
import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from legtrack_platform import safe_fetch
from legtrack_platform.api import calendar
from legtrack_platform.auth import get_or_create_user
from legtrack_platform.db import get_session
from legtrack_platform.ics import AR_TZ
from legtrack_platform.log_redaction import AccessPathRedactionFilter
from legtrack_platform.main import app
from legtrack_platform.models import User

from .conftest import TEST_DB_DSN, TEST_DB_URL
from .test_ics import RECURRING


def _q(sql: str, *args):
    async def go():
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            return await conn.fetch(sql, *args)
        finally:
            await conn.close()

    return asyncio.run(go())


def _new_user() -> tuple[uuid.UUID, str]:
    uid = uuid.uuid4()
    clerk = f"user_cal_{uid.hex[:12]}"
    _q(
        "INSERT INTO users (id, clerk_user_id, email) VALUES ($1, $2, $3)",
        uid, clerk, f"{clerk}@example.com",
    )
    return uid, clerk


@pytest.fixture(autouse=True)
def _fresh_cache():
    calendar.clear_cache()
    yield
    calendar.clear_cache()


@pytest.fixture
def api():
    """A TestClient signed in as a brand new user. `api.user_id` and
    `api.clerk` name that user."""
    uid, clerk = _new_user()

    async def _session_dep():
        engine = create_async_engine(TEST_DB_URL, future=True)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as s:
                yield s
        finally:
            await engine.dispose()

    async def _user_dep(s: Annotated[AsyncSession, Depends(get_session)]) -> User:
        return (await s.execute(select(User).where(User.clerk_user_id == clerk))).scalar_one()

    app.dependency_overrides[get_session] = _session_dep
    app.dependency_overrides[get_or_create_user] = _user_dep
    client = TestClient(app)
    client.user_id = uid
    client.clerk = clerk
    try:
        yield client
    finally:
        app.dependency_overrides.pop(get_session, None)
        app.dependency_overrides.pop(get_or_create_user, None)


@pytest.fixture
def anon():
    """A TestClient with the test database but no signed-in user."""

    async def _session_dep():
        engine = create_async_engine(TEST_DB_URL, future=True)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as s:
                yield s
        finally:
            await engine.dispose()

    app.dependency_overrides[get_session] = _session_dep
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_session, None)


def _legislator(name: str = "Test Legislator", chamber: str = "H") -> uuid.UUID:
    lid = uuid.uuid4()
    _q(
        "INSERT INTO legislators (id, jurisdiction, arkleg_member_id, full_name, chamber) "
        "VALUES ($1, 'AR', $2, $3, $4)",
        lid, f"m{lid.hex[:10]}", f"{name} {lid.hex[:6]}", chamber,
    )
    return lid


# ---------------------------------------------------------------------------
# Preferences: legislator_id
# ---------------------------------------------------------------------------


def test_preferences_legislator_round_trip(api):
    lid = _legislator()
    assert api.get("/api/me/preferences").json()["legislator_id"] is None

    r = api.patch("/api/me/preferences", json={"legislator_id": str(lid)})
    assert r.status_code == 200, r.text
    assert r.json()["legislator_id"] == str(lid)
    assert api.get("/api/me/preferences").json()["legislator_id"] == str(lid)

    # Omitted means untouched.
    r = api.patch("/api/me/preferences", json={"email_enabled": True})
    assert r.status_code == 200, r.text
    assert r.json()["legislator_id"] == str(lid)

    # Explicit null clears.
    r = api.patch("/api/me/preferences", json={"legislator_id": None})
    assert r.status_code == 200, r.text
    assert r.json()["legislator_id"] is None


def test_preferences_unknown_legislator_is_422(api):
    r = api.patch("/api/me/preferences", json={"legislator_id": str(uuid.uuid4())})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "unknown_legislator"
    assert api.get("/api/me/preferences").json()["legislator_id"] is None


def test_preferences_bad_uuid_is_422(api):
    assert api.patch("/api/me/preferences", json={"legislator_id": "nope"}).status_code == 422


# ---------------------------------------------------------------------------
# Subscribe feed: token lifecycle
# ---------------------------------------------------------------------------


def _token(url: str) -> str:
    assert url.endswith(".ics")
    return url.rsplit("/", 1)[1][: -len(".ics")]


def test_feed_create_use_rotate_revoke(api, anon):
    assert api.get("/api/me/calendar/feed").json() == {
        "active": False,
        "created_at": None,
        "scope": "tracked",
    }

    r = api.post("/api/me/calendar/feed")
    assert r.status_code == 201, r.text
    body = r.json()
    assert set(body) == {"url", "created_at", "scope"}
    assert body["scope"] == "tracked"
    assert "/api/calendar/" in body["url"]
    assert r.headers["cache-control"] == "private, no-store"
    first = _token(body["url"])
    assert len(first) >= 43

    # Only the hash is stored.
    (row,) = _q("SELECT feed_token_hash FROM user_calendar_links WHERE user_id=$1", api.user_id)
    assert row["feed_token_hash"] == calendar.token_hash(first)
    assert first not in row["feed_token_hash"]

    status = api.get("/api/me/calendar/feed").json()
    assert status["active"] is True and status["created_at"]

    # The public route needs no sign-in.
    ok = anon.get(f"/api/calendar/{first}.ics")
    assert ok.status_code == 200
    assert ok.headers["content-type"] == "text/calendar; charset=utf-8"
    assert ok.headers["cache-control"] == "private, max-age=900"
    assert ok.text.startswith("BEGIN:VCALENDAR\r\n")

    # Rotating kills the old token at once.
    second = _token(api.post("/api/me/calendar/feed").json()["url"])
    assert second != first
    assert anon.get(f"/api/calendar/{first}.ics").status_code == 404
    assert anon.get(f"/api/calendar/{second}.ics").status_code == 200

    # Revoking kills it too.
    assert api.delete("/api/me/calendar/feed").status_code == 204
    gone = anon.get(f"/api/calendar/{second}.ics")
    assert gone.status_code == 404
    assert gone.headers["content-type"].startswith("text/plain")
    assert api.get("/api/me/calendar/feed").json() == {
        "active": False,
        "created_at": None,
        "scope": "tracked",
    }
    # Revoking twice is fine.
    assert api.delete("/api/me/calendar/feed").status_code == 204


def test_unknown_and_malformed_tokens_are_plain_404(anon):
    for token in ("x" * 43, "short", "a" * 200, "bad%20token%20value%20here"):
        r = anon.get(f"/api/calendar/{token}.ics")
        assert r.status_code == 404
        assert r.text == "Not found\n"


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/api/me/calendar/feed"),
        ("post", "/api/me/calendar/feed"),
        ("delete", "/api/me/calendar/feed"),
        ("get", "/api/me/calendar/external"),
        ("put", "/api/me/calendar/external"),
        ("delete", "/api/me/calendar/external"),
    ],
)
def test_me_calendar_needs_sign_in(anon, method, path):
    kwargs = {"json": {"url": "https://example.com/a.ics"}} if method == "put" else {}
    assert getattr(anon, method)(path, **kwargs).status_code == 401


# ---------------------------------------------------------------------------
# Subscribe feed: what is in it
# ---------------------------------------------------------------------------


def _at(days: int, hh: int, mm: int) -> datetime:
    day = datetime.now(AR_TZ).date() + timedelta(days=days)
    return datetime.combine(day, time(hh, mm), tzinfo=AR_TZ)


def _seed_world(user_id: uuid.UUID, clerk: str) -> dict:
    run = uuid.uuid4().hex[:8]
    sid = uuid.uuid4()
    _q(
        "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
        "VALUES ($1, $2, 2026, 'regular', 'Calendar Test', 'AR')",
        sid, f"CAL{run}",
    )
    lid = _legislator()
    _q("UPDATE users SET legislator_id=$1 WHERE id=$2", lid, user_id)

    def committee(name: str, chamber: str) -> uuid.UUID:
        cid = uuid.uuid4()
        _q(
            "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
            "VALUES ($1, $2, $3, $4, $5)",
            cid, sid, f"C{uuid.uuid4().hex[:10]}", name, chamber,
        )
        return cid

    mine = committee("JUDICIARY COMMITTEE - HOUSE", "H")
    phwl_h = committee("PUBLIC HEALTH, WELFARE AND LABOR COMMITTEE - HOUSE", "H")
    phwl_s = committee("PUBLIC HEALTH, WELFARE AND LABOR COMMITTEE - SENATE", "S")
    followed = committee("STATE AGENCIES COMMITTEE - SENATE", "S")
    agenda_c = committee("REVENUE AND TAXATION COMMITTEE - HOUSE", "H")
    unrelated = committee("AGRICULTURE COMMITTEE - SENATE", "S")
    for cid in (mine, phwl_h):
        _q(
            "INSERT INTO committee_members (id, committee_id, legislator_id, role) "
            "VALUES ($1, $2, $3, 'member')",
            uuid.uuid4(), cid, lid,
        )
    _q(
        "INSERT INTO tenant_watch_subscriptions "
        "(id, tenant_key, watchlist_id, item_type, jurisdiction, committee_id) "
        "VALUES ($1, $2, 'wl-cal', 'committee', 'AR', $3)",
        uuid.uuid4(), f"user:{clerk}", followed,
    )
    bill = uuid.uuid4()
    number = 100000 + int(run[:5], 16) % 800000
    _q(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, disposition) "
        "VALUES ($1, $2, $3, 'H', 'HB', $4, 'Calendar test bill', 'pending')",
        bill, sid, f"HB{number}", number,
    )
    _q("INSERT INTO tracked_bills (user_id, bill_id) VALUES ($1, $2)", user_id, bill)

    def meeting(cid, when, description, location=None, cancelled=False) -> uuid.UUID:
        mid = uuid.uuid4()
        _q(
            "INSERT INTO scheduled_meetings "
            "(id, arkleg_meeting_id, committee_id, meeting_date, description, location, is_cancelled) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7)",
            mid, f"CAL{uuid.uuid4().hex[:12]}", cid, when, description, location, cancelled,
        )
        return mid

    ids = {
        "mine": meeting(mine, _at(3, 10, 0), "JUDICIARY COMMITTEE - HOUSE", "Room 149"),
        "mine_untimed": meeting(mine, _at(4, 12, 37), "JUDICIARY COMMITTEE - HOUSE"),
        "mine_midnight": meeting(mine, _at(6, 0, 0), "JUDICIARY COMMITTEE - HOUSE"),
        "mine_cancelled": meeting(mine, _at(7, 9, 0), "JUDICIARY COMMITTEE - HOUSE", cancelled=True),
        "mine_old": meeting(mine, _at(-20, 10, 0), "JUDICIARY COMMITTEE - HOUSE"),
        "mine_far": meeting(mine, _at(75, 10, 0), "JUDICIARY COMMITTEE - HOUSE"),
        "joint": meeting(
            phwl_s, _at(5, 13, 30), "PUBLIC HEALTH, WELFARE AND LABOR COMMITTEE - SENATE AND HOUSE"
        ),
        "senate_only": meeting(phwl_s, _at(5, 9, 0), "PUBLIC HEALTH, WELFARE AND LABOR COMMITTEE - SENATE"),
        "followed": meeting(followed, _at(2, 15, 0), "STATE AGENCIES COMMITTEE - SENATE"),
        "agenda": meeting(agenda_c, _at(8, 9, 0), "REVENUE AND TAXATION COMMITTEE - HOUSE"),
        "unrelated": meeting(unrelated, _at(3, 10, 0), "AGRICULTURE COMMITTEE - SENATE"),
    }
    _q(
        "INSERT INTO committee_agendas (id, committee_id, meeting_date, bill_id, item_order, source) "
        "VALUES ($1, $2, $3, $4, 0, 'ftp')",
        uuid.uuid4(), agenda_c, _at(8, 9, 0), bill,
    )
    return {"ids": ids, "measure": f"HB {number}", "legislator": lid}


def _feed(api, anon) -> tuple[str, dict]:
    token = _token(api.post("/api/me/calendar/feed").json()["url"])
    r = anon.get(f"/api/calendar/{token}.ics")
    assert r.status_code == 200, r.text
    cal = icalendar.Calendar.from_ical(r.content)
    events = {str(ev["UID"]).split("@")[0]: ev for ev in cal.walk("VEVENT")}
    return r.text, events


def test_feed_contains_mine_and_nothing_else(api, anon):
    world = _seed_world(api.user_id, api.clerk)
    ids = {k: str(v) for k, v in world["ids"].items()}
    text, events = _feed(api, anon)

    for key in ("mine", "mine_untimed", "mine_midnight", "mine_cancelled", "joint", "followed", "agenda"):
        assert ids[key] in events, key
    for key in ("unrelated", "senate_only", "mine_old", "mine_far"):
        assert ids[key] not in events, key

    ev = events[ids["mine"]]
    assert str(ev["UID"]) == f"{ids['mine']}@stategov.io"
    assert str(ev["SUMMARY"]) == "Judiciary Committee, House"
    assert str(ev["LOCATION"]) == "Room 149"
    hearing = f"https://app.stategov.io/#/hearing/{ids['mine']}"
    assert str(ev["URL"]) == hearing
    assert str(ev["DESCRIPTION"]) == f"Your committee\n{hearing}"
    assert ev["DTSTART"].dt == _at(3, 10, 0)
    assert "DTEND" not in ev
    assert "DTSTAMP" in ev

    assert str(events[ids["followed"]]["DESCRIPTION"]).startswith("Following\n")
    assert str(events[ids["joint"]]["DESCRIPTION"]).startswith("Your committee\n")
    assert str(events[ids["agenda"]]["DESCRIPTION"]).startswith(f"{world['measure']} on agenda\n")

    for key, days in (("mine_untimed", 4), ("mine_midnight", 6)):
        untimed = events[ids[key]]
        assert untimed["DTSTART"].dt == _at(days, 0, 0).date()
        assert "Time not posted" in str(untimed["DESCRIPTION"])
        assert "DTEND" not in untimed

    cancelled = events[ids["mine_cancelled"]]
    assert str(cancelled["STATUS"]) == "CANCELLED"
    assert str(cancelled["SUMMARY"]).startswith("Cancelled: ")

    assert "DTEND" not in text
    assert chr(0x2014) not in text and chr(0x2013) not in text


def test_feed_without_legislator_has_only_follows(api, anon):
    world = _seed_world(api.user_id, api.clerk)
    _q("UPDATE users SET legislator_id=NULL WHERE id=$1", api.user_id)
    ids = {k: str(v) for k, v in world["ids"].items()}
    _, events = _feed(api, anon)
    assert ids["followed"] in events and ids["agenda"] in events
    assert ids["mine"] not in events and ids["joint"] not in events


def test_another_users_follows_do_not_leak(api, anon):
    other_id, other_clerk = _new_user()
    world = _seed_world(other_id, other_clerk)
    _, events = _feed(api, anon)
    assert not set(events) & {str(v) for v in world["ids"].values()}


def test_joint_seat_match_rules():
    seat = calendar._Seat(uuid.uuid4(), uuid.uuid4(), "H", calendar.committee_subject(
        "PUBLIC HEALTH, WELFARE AND LABOR COMMITTEE - HOUSE"
    ))
    joint = "PUBLIC HEALTH, WELFARE AND LABOR COMMITTEE - SENATE AND HOUSE"
    assert calendar.joint_seat_match(joint, "S", [seat])
    assert not calendar.joint_seat_match("PUBLIC HEALTH, WELFARE AND LABOR COMMITTEE - SENATE", "S", [seat])
    assert not calendar.joint_seat_match(joint, "H", [seat])  # same chamber: a direct match or none
    sub = calendar._Seat(uuid.uuid4(), uuid.uuid4(), "H", calendar.committee_subject(
        "SUBCOMMITTEE ON MEDICAID - PUBLIC HEALTH - HOUSE"
    ))
    assert not calendar.joint_seat_match(joint, "S", [sub])
    assert not calendar.joint_seat_match(None, "S", [seat])


def test_posted_time_rule():
    assert calendar.posted_time_known(_at(1, 10, 0))
    assert not calendar.posted_time_known(_at(1, 12, 37))
    assert not calendar.posted_time_known(_at(1, 0, 0))


def test_access_log_filter_redacts_the_token():
    token = "A" * 43
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1,
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", f"/api/calendar/{token}.ics", "1.1", 200),
        None,
    )
    AccessPathRedactionFilter().filter(record)
    line = record.getMessage()
    assert token not in line
    assert "/api/calendar/<redacted>.ics" in line


def test_access_log_filter_is_installed():
    assert any(
        isinstance(f, AccessPathRedactionFilter) for f in logging.getLogger("uvicorn.access").filters
    )


# ---------------------------------------------------------------------------
# The reader's own calendar
# ---------------------------------------------------------------------------

SECRET = "SECRETTOKEN987654"
EXTERNAL = f"https://outlook.office365.com/owa/calendar/abc123/{SECRET}/calendar.ics"
PUBLIC_IP = "52.96.0.1"


class _Resp:
    def __init__(self, status=200, headers=None, body=b""):
        self.status = status
        self.headers = [(k.encode(), v.encode()) for k, v in (headers or {}).items()]
        self._body = body

    async def aiter_bytes(self):
        if self._body:
            yield self._body


@pytest.fixture
def net(monkeypatch):
    """Fake DNS and HTTP for the SSRF guard. Set `net.routes[url]` to a
    response and `net.dns[host]` to addresses."""

    fake = SimpleNamespace(
        dns={"outlook.office365.com": [PUBLIC_IP]},
        routes={EXTERNAL: _Resp(body=RECURRING)},
        calls=[],
    )

    async def resolver(host):
        if host not in fake.dns:
            raise OSError("no such host")
        return fake.dns[host]

    @asynccontextmanager
    async def opener(target, headers):
        fake.calls.append(target)
        resp = fake.routes.get(target.url)
        if resp is None:
            raise httpcore.ConnectError("refused")
        yield resp

    monkeypatch.setattr(safe_fetch, "system_resolver", resolver)
    monkeypatch.setattr(safe_fetch, "pinned_opener", opener)
    return fake


def test_external_save_read_delete(api, net):
    assert api.get("/api/me/calendar/external").json() == {"connected": False, "oauth": []}

    r = api.put("/api/me/calendar/external", json={"url": EXTERNAL})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["connected"] is True
    assert body["host"] == "outlook.office365.com"
    assert body["hint"] == "...ar.ics"
    assert body["saved_at"]
    assert SECRET not in r.text
    assert r.headers["cache-control"] == "private, no-store"

    r = api.get("/api/me/calendar/external", params={"from": "2026-11-09", "to": "2026-11-30"})
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "private, no-store"
    assert SECRET not in r.text
    got = r.json()
    assert got["connected"] is True and got["error"] is None and got["fetched_at"]
    assert got["host"] == "outlook.office365.com"
    starts = [e["start"] for e in got["events"] if (e["title"] or "").startswith("Staff meeting")]
    assert starts == ["2026-11-10T09:00:00-06:00", "2026-11-24T14:00:00-06:00"]
    for e in got["events"]:
        assert set(e) == {"id", "title", "start", "end", "all_day", "location"}
    # The save primed the cache: one fetch so far.
    assert len(net.calls) == 1

    assert api.delete("/api/me/calendar/external").status_code == 204
    assert api.get("/api/me/calendar/external").json() == {"connected": False, "oauth": []}
    (row,) = _q("SELECT external_url FROM user_calendar_links WHERE user_id=$1", api.user_id)
    assert row["external_url"] is None


def test_external_webcal_is_rewritten(api, net):
    webcal = "webcal://" + EXTERNAL[len("https://"):]
    r = api.put("/api/me/calendar/external", json={"url": webcal})
    assert r.status_code == 200, r.text
    (row,) = _q("SELECT external_url FROM user_calendar_links WHERE user_id=$1", api.user_id)
    assert row["external_url"] == EXTERNAL


@pytest.mark.parametrize(
    "setup,url,code",
    [
        (None, "http://outlook.office365.com/a.ics", "not_https"),
        (None, "ftp://outlook.office365.com/a.ics", "not_https"),
        (None, "https://outlook.office365.com/" + "a" * 2100, "not_https"),
        (None, "https://169.254.169.254/latest/meta-data/" + SECRET, "blocked_address"),
        (None, "https://127.0.0.1/" + SECRET, "blocked_address"),
        ("private_dns", "https://intranet.example.com/" + SECRET, "blocked_address"),
        ("html", EXTERNAL, "not_a_calendar"),
        ("big", EXTERNAL, "too_large"),
        ("down", EXTERNAL, "unreachable"),
    ],
)
def test_external_save_rejections(api, net, setup, url, code):
    if setup == "private_dns":
        net.dns["intranet.example.com"] = ["10.0.0.9"]
    elif setup == "html":
        net.routes[EXTERNAL] = _Resp(body=b"<!doctype html><title>Sign in</title>")
    elif setup == "big":
        net.routes[EXTERNAL] = _Resp(headers={"Content-Length": str(5 * 1024 * 1024)}, body=b"x")
    elif setup == "down":
        net.routes[EXTERNAL] = _Resp(status=503)
    r = api.put("/api/me/calendar/external", json={"url": url})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == code
    assert SECRET not in r.text
    assert "outlook.office365.com" not in r.text
    assert api.get("/api/me/calendar/external").json() == {"connected": False, "oauth": []}


def test_external_fetch_failure_is_200_with_error(api, net):
    assert api.put("/api/me/calendar/external", json={"url": EXTERNAL}).status_code == 200
    calendar.clear_cache()
    net.routes.clear()
    r = api.get("/api/me/calendar/external")
    assert r.status_code == 200
    body = r.json()
    assert body["connected"] is True
    assert body["error"] == "unreachable"
    assert body["events"] == [] and body["fetched_at"] is None
    assert SECRET not in r.text


def test_external_range_rules(api, net):
    assert api.put("/api/me/calendar/external", json={"url": EXTERNAL}).status_code == 200
    too_long = api.get("/api/me/calendar/external", params={"from": "2026-11-01", "to": "2027-01-05"})
    assert too_long.status_code == 422
    assert too_long.json()["detail"]["code"] == "bad_range"
    backwards = api.get("/api/me/calendar/external", params={"from": "2026-11-10", "to": "2026-11-01"})
    assert backwards.status_code == 422
    ok = api.get("/api/me/calendar/external", params={"from": "2026-11-01", "to": "2027-01-02"})
    assert ok.status_code == 200


def test_external_url_never_logged(api, net, caplog):
    caplog.set_level(logging.DEBUG)
    net.routes[EXTERNAL] = _Resp(body=b"not a calendar")
    api.put("/api/me/calendar/external", json={"url": EXTERNAL})
    net.routes[EXTERNAL] = _Resp(body=RECURRING)
    api.put("/api/me/calendar/external", json={"url": EXTERNAL})
    calendar.clear_cache()
    net.routes.clear()
    api.get("/api/me/calendar/external")
    assert SECRET not in caplog.text
