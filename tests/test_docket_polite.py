"""The polite fetch layer (docket/polite.py) and the geocode cache.

Every test answers from httpx.MockTransport: no request leaves the machine.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.docket import geocache, ingest, polite, store
from legtrack_platform.docket.geocode import GeocodeMatch

from .conftest import TEST_DB_URL

DOCKET = Path(ingest.__file__).resolve().parent
T0 = datetime(2026, 10, 27, 12, 0, tzinfo=UTC)


class Clock:
    """A wall clock the test moves by hand."""

    def __init__(self, at: datetime = T0) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at

    def advance(self, **kw) -> None:
        self.at += timedelta(**kw)


class Web:
    """A fake web: ``pages`` maps a URL (or a path) to a response factory.
    Records every request it receives."""

    def __init__(self, pages=None, robots: str | int = 404) -> None:
        self.pages = pages or {}
        self.robots = robots
        self.seen: list[httpx.Request] = []

    def count(self, path: str | None = None) -> int:
        return sum(1 for r in self.seen if path is None or r.url.path == path)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        await asyncio.sleep(0)
        if request.url.path == "/robots.txt":
            if isinstance(self.robots, int):
                return httpx.Response(self.robots)
            return httpx.Response(200, text=self.robots)
        page = self.pages.get(str(request.url)) or self.pages.get(request.url.path)
        if page is None:
            return httpx.Response(404, text="not here")
        return page(request) if callable(page) else page


async def _no_wait(seconds: float) -> None:
    """Stands in for asyncio.sleep where a test does not measure spacing
    (robots.txt here asks for a 30 second crawl delay)."""
    await asyncio.sleep(0)


def _transport(web: Web, clock: Clock | None = None, **cfg) -> polite.PoliteTransport:
    cfg.setdefault("interval", 0.0)
    return polite.PoliteTransport(
        httpx.MockTransport(web),
        config=polite.PoliteConfig(**cfg),
        hosts=polite.MemoryHostStore(),
        cache=polite.MemoryCache(),
        now=clock or Clock(),
        sleep=_no_wait,
    )


def _client(t: polite.PoliteTransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=t, follow_redirects=True, trust_env=False)


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------


def test_user_agent_names_the_service_its_page_and_a_contact(monkeypatch):
    monkeypatch.delenv("DOCKET_CRAWLER_CONTACT", raising=False)
    # Pinned: site owners see exactly this, and the page in it must resolve.
    expected = (
        "StateGovTheSquare/1.0 (StateGov The Square; +https://stategov.io/square/crawler; "
        "contact: contact@example.org)"
    )
    assert polite.user_agent() == expected
    assert expected == store.USER_AGENT
    assert expected.startswith(polite.ROBOTS_TOKEN + "/")
    # Never the old personal domain anywhere in the docket's identity.
    for path in DOCKET.rglob("*.py"):
        assert "rvtownsquare" not in path.read_text(), path


def test_user_agent_contact_can_be_overridden(monkeypatch):
    monkeypatch.setenv("DOCKET_CRAWLER_CONTACT", "records@example.org")
    assert polite.user_agent().endswith("; contact: records@example.org)")


async def test_every_request_carries_the_role_user_agent():
    web = Web({"/a": httpx.Response(200, text="a")})
    async with _client(_transport(web)) as c:
        await c.get("https://example.gov/a", headers={"User-Agent": "something else"})
    assert {r.headers["user-agent"] for r in web.seen} == {polite.user_agent()}


def test_crawler_client_does_not_trust_proxy_variables():
    c = store.crawler_client(httpx.MockTransport(Web()), hosts=polite.MemoryHostStore(), cache=None)
    assert c.trust_env is False
    assert isinstance(c._transport, polite.PoliteTransport)


# ---------------------------------------------------------------------------
# Buckets: one request per host bucket at a time
# ---------------------------------------------------------------------------


def test_platform_hosts_share_a_bucket_and_api_and_cdn_do_not():
    cfg = polite.PoliteConfig()
    rule = cfg.rule
    assert (
        rule("lrsd.community.diligentoneplatform.com").bucket
        == rule("hssd.community.diligentoneplatform.com").bucket
    )
    assert (
        rule("armorelar.sites.thrillshare.com").bucket
        == rule("gosnellar.sites.thrillshare.com").bucket
    )
    api = rule("thrillshare-cmsv2.services.thrillshare.com").bucket
    cdn = rule("files-backend.assets.thrillshare.com").bucket
    site = rule("armorelar.sites.thrillshare.com").bucket
    assert len({api, cdn, site}) == 3
    assert rule("a.boardbook.org").bucket == rule("meetings.boardbook.org").bucket
    assert rule("www.russellvillear.gov").bucket == "www.russellvillear.gov"
    assert rule("www.russellvillear.gov").interval == 5.0
    assert rule("www.popecountyar.gov").interval == 10.0
    assert rule("geocoding.geo.census.gov").cache is False
    assert rule("openrouter.ai").exempt and rule("stategov.io").exempt


def test_daily_caps_cover_a_day_of_restarted_runs():
    """Pinned to the 2026-10-27 request counts (docs/plan.md): BoardBook read
    2134 pages that day, tigerweb 900, Russellville 741 and Pope County 78."""
    rule = polite.PoliteConfig().rule
    assert rule("meetings.boardbook.org").daily_cap == 2400
    assert rule("meetings.boardbook.org").bucket == "boardbook.org"
    assert rule("tigerweb.geo.census.gov").daily_cap == 1200
    assert rule("www.russellvillear.gov").daily_cap == 1200
    assert rule("www.popecountyar.gov").daily_cap == 120
    assert rule("www.popecountyar.gov").interval == 10.0
    # Everything else keeps the default.
    assert rule("thrillshare-cmsv2.services.thrillshare.com").daily_cap == 600
    assert rule("lrsd.community.diligentoneplatform.com").daily_cap == 600
    assert rule("www.youtube.com").daily_cap == 600


async def test_one_request_in_flight_per_bucket_and_spaced_by_the_interval():
    interval = 0.05
    live = {"now": 0, "max": 0}

    async def slow(request: httpx.Request) -> httpx.Response:
        live["now"] += 1
        live["max"] = max(live["max"], live["now"])
        await asyncio.sleep(0.01)
        live["now"] -= 1
        return httpx.Response(200, text=str(request.url))

    t = polite.PoliteTransport(
        httpx.MockTransport(slow),
        config=polite.PoliteConfig(interval=interval),
        hosts=polite.MemoryHostStore(),
        cache=None,
    )
    hosts = [
        "lrsd.community.diligentoneplatform.com",
        "hssd.community.diligentoneplatform.com",  # same bucket as lrsd
        "thrillshare-cmsv2.services.thrillshare.com",
        "files-backend.assets.thrillshare.com",
        "www.russellvillear.gov",
    ]
    async with httpx.AsyncClient(transport=t) as c:
        await asyncio.gather(*(c.get(f"https://{h}/doc/{i}") for h in hosts for i in range(4)))
    # Different buckets ran at once ...
    assert live["max"] > 1
    assert set(t.buckets) == {
        "diligentoneplatform.com",
        "thrillshare-api",
        "thrillshare-cdn",
        "www.russellvillear.gov",
    }
    # ... but never two requests to one bucket, and never closer than the interval.
    for b in t.buckets.values():
        assert b.max_in_flight == 1, b.name
        gaps = [b2 - b1 for b1, b2 in zip(b.starts, b.starts[1:], strict=False)]
        assert gaps and min(gaps) >= interval * 0.95, (b.name, gaps)
    assert len(t.buckets["diligentoneplatform.com"].starts) == 8 + 2  # 8 pages, 2 robots


async def test_backfill_requests_wait_for_normal_ones():
    clock = time.monotonic
    b = polite.Bucket("x", 0.02, clock, asyncio.sleep)
    order: list[str] = []

    async def go(name: str, lane: str, delay: float = 0.0):
        await asyncio.sleep(delay)
        async with b.slot(lane):
            order.append(name)
            await asyncio.sleep(0.005)

    await asyncio.gather(
        go("first", "normal"),
        go("old-1", "backfill", 0.001),
        go("old-2", "backfill", 0.001),
        go("new-1", "normal", 0.002),
        go("new-2", "normal", 0.003),
    )
    assert order[0] == "first"
    assert order.index("new-1") < order.index("old-1")
    assert order.index("new-2") < order.index("old-1")
    assert b.max_in_flight == 1


# ---------------------------------------------------------------------------
# robots.txt
# ---------------------------------------------------------------------------

ROBOTS = "User-agent: *\nDisallow: /private/\n\nUser-agent: StateGovTheSquare\nDisallow: /secret/\nCrawl-delay: 30\n"


async def test_robots_is_read_once_a_day_per_host():
    clock = Clock()
    web = Web({"/a": httpx.Response(200, text="a")}, robots=ROBOTS)
    async with _client(_transport(web, clock)) as c:
        for _ in range(5):
            await c.get("https://example.gov/a")
        assert web.count("/robots.txt") == 1
        clock.advance(hours=23)
        await c.get("https://example.gov/a")
        assert web.count("/robots.txt") == 1
        clock.advance(hours=2)
        await c.get("https://example.gov/a")
        assert web.count("/robots.txt") == 2


async def test_robots_disallow_is_counted_in_shadow_and_refused_when_enforced():
    web = Web({"/secret/x": httpx.Response(200, text="x")}, robots=ROBOTS)
    t = _transport(web)
    async with _client(t) as c:
        r = await c.get("https://example.gov/secret/x")
        assert r.status_code == 200
    assert t.stats["polite_would_refuse_robots"] == 1

    web = Web({"/secret/x": httpx.Response(200, text="x")}, robots=ROBOTS)
    t = _transport(web, enforce=True)
    async with _client(t) as c:
        with pytest.raises(polite.RobotsDisallowed):
            await c.get("https://example.gov/secret/x")
    assert web.count("/secret/x") == 0
    assert t.stats["polite_refused_robots"] == 1


async def test_robots_crawl_delay_slows_the_bucket():
    web = Web({"/a": httpx.Response(200, text="a")}, robots=ROBOTS)
    t = _transport(web)
    async with _client(t) as c:
        await c.get("https://example.gov/a")
    assert t.buckets["example.gov"].interval == 30.0


async def test_robots_4xx_allows_and_5xx_disallows_until_it_answers():
    web = Web({"/a": httpx.Response(200, text="a")}, robots=404)
    async with _client(_transport(web, enforce=True)) as c:
        assert (await c.get("https://example.gov/a")).status_code == 200

    clock = Clock()
    web = Web({"/a": httpx.Response(200, text="a")}, robots=503)
    t = _transport(web, clock, enforce=True)
    async with _client(t) as c:
        with pytest.raises(polite.RobotsDisallowed):
            await c.get("https://example.gov/a")
        assert web.count("/a") == 0
        # Asked again an hour later, not on every request.
        with pytest.raises(polite.RobotsDisallowed):
            await c.get("https://example.gov/a")
        assert web.count("/robots.txt") == 1
        web.robots = 404
        clock.advance(hours=1, minutes=1)
        assert (await c.get("https://example.gov/a")).status_code == 200


async def test_last_good_robots_stands_in_while_robots_is_down():
    clock = Clock()
    web = Web(
        {"/a": httpx.Response(200, text="a"), "/secret/x": httpx.Response(200, text="x")},
        robots=ROBOTS,
    )
    async with _client(_transport(web, clock, enforce=True)) as c:
        await c.get("https://example.gov/a")
        web.robots = 500
        clock.advance(hours=25)
        assert (await c.get("https://example.gov/a")).status_code == 200
        with pytest.raises(polite.RobotsDisallowed):
            await c.get("https://example.gov/secret/x")


# ---------------------------------------------------------------------------
# Cache: conditional GET, settled documents, references
# ---------------------------------------------------------------------------


async def test_conditional_get_revalidates_with_304():
    def page(request: httpx.Request) -> httpx.Response:
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(
            200,
            text="the listing",
            headers={"ETag": '"v1"', "Last-Modified": "Mon, 26 Oct 2026 10:00:00 GMT"},
        )

    web = Web({"/list": page})
    t = _transport(web)
    async with _client(t) as c:
        first = await c.get("https://example.gov/list")
        second = await c.get("https://example.gov/list")
    assert first.text == second.text == "the listing"
    assert second.status_code == 200
    assert second.extensions[polite.FROM] == "revalidated"
    assert not store.served_from_cache(second)  # a 304 is still a check
    sent = [r for r in web.seen if r.url.path == "/list"][1]
    assert sent.headers["if-none-match"] == '"v1"'
    assert sent.headers["if-modified-since"] == "Mon, 26 Oct 2026 10:00:00 GMT"
    assert t.stats["polite_revalidated_304"] == 1


def _doc_ext(body: bytes, changed_at: datetime | None):
    return polite.extensions(
        polite.DOCUMENT,
        digest=polite.DIGEST_RAW,
        sha256=hashlib.sha256(body).hexdigest(),
        changed_at=changed_at,
    )


async def test_a_settled_document_is_served_without_asking_until_its_recheck():
    clock = Clock()
    body = b"%PDF agenda"
    web = Web({"/agenda.pdf": httpx.Response(200, content=body)})
    t = _transport(web, clock)
    url = "https://example.gov/agenda.pdf"
    ext = _doc_ext(body, T0 - timedelta(days=40))  # the database saw it 40 days ago
    t.config.settle = True
    async with _client(t) as c:
        await c.get(url, extensions=ext)
        clock.advance(hours=6)
        r = await c.get(url, extensions=ext)
        assert r.content == body and store.served_from_cache(r)
        assert web.count("/agenda.pdf") == 1
        # Rechecked within 5 to 9 days.
        clock.advance(days=9)
        r = await c.get(url, extensions=ext)
        assert not store.served_from_cache(r)
        assert web.count("/agenda.pdf") == 2
    assert t.stats["polite_served_from_cache"] == 1


async def test_a_recent_document_and_a_listing_are_always_asked():
    clock = Clock()
    body = b"%PDF minutes"
    web = Web({"/m.pdf": httpx.Response(200, content=body), "/list": httpx.Response(200, text="l")})
    async with _client(_transport(web, clock)) as c:
        for _ in range(3):
            await c.get(
                "https://example.gov/m.pdf", extensions=_doc_ext(body, T0 - timedelta(days=3))
            )
            await c.get("https://example.gov/list")
            clock.advance(hours=6)
    assert web.count("/m.pdf") == 3 and web.count("/list") == 3


async def test_a_new_document_settles_thirty_days_after_it_last_changed():
    clock = Clock()
    versions = iter([b"v1", b"v1", b"v2"] + [b"v2"] * 200)
    web = Web({"/p.pdf": lambda r: httpx.Response(200, content=next(versions))})
    asked = []
    async with _client(_transport(web, clock, settle=True)) as c:
        for _ in range(4 * 70):  # every 6 hours for 70 days
            r = await c.get(
                "https://example.gov/p.pdf", extensions=polite.extensions(polite.DOCUMENT)
            )
            asked.append(not store.served_from_cache(r))
            clock.advance(hours=6)
    # Changed on the third read (day 0.5): asked every run for 30 days after that.
    assert all(asked[: 4 * 30])
    assert sum(asked[4 * 31 :]) < len(asked[4 * 31 :]) / 4


async def test_without_settle_every_document_and_reference_is_asked(monkeypatch):
    """The default: a settled document is still asked (conditionally) every run,
    so retrieved_at, which the app shows as "checked", moves as it always did."""
    monkeypatch.delenv("DOCKET_POLITE_SETTLE", raising=False)
    assert polite.PoliteConfig.from_env().settle is False
    monkeypatch.setenv("DOCKET_POLITE_SETTLE", "1")
    assert polite.PoliteConfig.from_env().settle is True
    clock = Clock()
    body = b"%PDF agenda"
    web = Web(
        {
            "/agenda.pdf": httpx.Response(200, content=body),
            "/query": httpx.Response(200, json={"features": []}),
        }
    )
    t = _transport(web, clock)
    ext = _doc_ext(body, T0 - timedelta(days=400))
    async with _client(t) as c:
        for _ in range(8):
            r = await c.get("https://example.gov/agenda.pdf", extensions=ext)
            assert not store.served_from_cache(r)
            r = await c.get(
                "https://tigerweb.example.gov/query", extensions=polite.extensions(polite.REFERENCE)
            )
            assert not store.served_from_cache(r)
            clock.advance(hours=6)
    assert web.count("/agenda.pdf") == 8 and web.count("/query") == 8
    assert "polite_served_from_cache" not in t.stats


async def test_reference_data_is_reused_for_a_week():
    clock = Clock()
    web = Web({"/query": httpx.Response(200, json={"features": []})})
    async with _client(_transport(web, clock, settle=True)) as c:
        for _ in range(4 * 7):
            await c.get(
                "https://tigerweb.example.gov/query", extensions=polite.extensions(polite.REFERENCE)
            )
            clock.advance(hours=6)
        await c.get(
            "https://tigerweb.example.gov/query", extensions=polite.extensions(polite.REFERENCE)
        )
    assert web.count("/query") == 2


async def test_cookies_are_not_kept_and_private_requests_are_not_cached():
    web = Web(
        {
            "/a": httpx.Response(200, text="a", headers={"Set-Cookie": "session=abc"}),
            "/geo": httpx.Response(200, text="pin"),
        }
    )
    t = _transport(web)
    async with _client(t) as c:
        await c.get("https://example.gov/a")
        await c.get("https://example.gov/geo", extensions=polite.extensions(polite.PRIVATE))
    entry = t.cache.get("https://example.gov/a")
    assert entry is not None
    assert all(k.lower() != "set-cookie" for k, _ in entry.headers)
    assert t.cache.get("https://example.gov/geo") is None


def test_dir_cache_round_trip(tmp_path):
    cache = polite.DirCache(tmp_path, max_bytes=10)
    e = polite.CacheEntry(
        url="https://example.gov/a",
        status=200,
        headers=[("content-type", "text/html")],
        digest="d",
        fetched_at=T0,
        changed_at=T0 - timedelta(days=1),
        etag='"e"',
    )
    cache.put(e, b"0123456789abcdef")
    got = cache.get(e.url)
    assert got == e and cache.body(got) == b"0123456789abcdef"
    cache.close()  # over max_bytes: pruned
    assert cache.get(e.url) is None


# ---------------------------------------------------------------------------
# Breaker, daily cap, kill switches
# ---------------------------------------------------------------------------


async def test_breaker_opens_after_five_failures_and_backs_off():
    clock = Clock()
    status = {"code": 503}
    web = Web({"/a": lambda r: httpx.Response(status["code"], text="busy")})
    t = _transport(web, clock, enforce=True)
    async with _client(t) as c:
        for _ in range(5):
            await c.get("https://example.gov/a")
        with pytest.raises(polite.BreakerOpen):
            await c.get("https://example.gov/a")
        assert web.count("/a") == 5
        state = await t.hosts.get("example.gov")
        assert state.breaker_level == 1 and state.last_failure_class == "http_5xx"
        # One probe after 6 hours; it fails, so the next wait is 24 hours.
        clock.advance(hours=6, minutes=1)
        await c.get("https://example.gov/a")
        assert state.breaker_level == 2
        with pytest.raises(polite.BreakerOpen):
            await c.get("https://example.gov/a")
        clock.advance(hours=24, minutes=1)
        await c.get("https://example.gov/a")  # fails: 72 hours
        assert state.breaker_level == 3
        assert not state.needs_human
        clock.advance(hours=72, minutes=1)
        await c.get("https://example.gov/a")  # still failing on day 7
        clock.advance(hours=72, minutes=1)
        await c.get("https://example.gov/a")
        assert state.needs_human
        # The site recovers: one good answer closes the breaker.
        status["code"] = 200
        clock.advance(hours=72, minutes=1)
        assert (await c.get("https://example.gov/a")).status_code == 200
        assert state.breaker_level == 0 and state.consecutive_failures == 0
        assert not state.needs_human
        await c.get("https://example.gov/a")


async def test_breaker_in_shadow_mode_only_counts():
    web = Web({"/a": httpx.Response(429, text="slow down")})
    t = _transport(web)
    async with _client(t) as c:
        for _ in range(7):
            await c.get("https://example.gov/a")
    assert web.count("/a") == 7
    assert t.stats["polite_would_refuse_breaker"] == 2
    assert t.stats["polite_failure_rate_limited"] == 7


async def test_a_404_is_an_answer_not_a_failure():
    web = Web()
    t = _transport(web, enforce=True)
    async with _client(t) as c:
        for i in range(8):
            assert (await c.get(f"https://example.gov/gone/{i}")).status_code == 404
    state = await t.hosts.get("example.gov")
    assert state.consecutive_failures == 0 and state.breaker_level == 0


def test_failure_classes():
    h = httpx.Headers()
    assert (
        polite.classify_response(403, httpx.Headers({"cf-mitigated": "challenge"}), b"")
        == "challenge"
    )
    assert polite.classify_response(503, h, b"<title>Just a moment...</title>") == "challenge"
    assert polite.classify_response(429, h, b"") == "rate_limited"
    assert polite.classify_response(403, h, b"") == "http_4xx_block"
    assert polite.classify_response(502, h, b"") == "http_5xx"
    assert polite.classify_response(404, h, b"") is None
    assert polite.classify_response(401, h, b"") is None
    req = httpx.Request("GET", "https://example.gov/")
    assert polite.classify_exc(httpx.ReadTimeout("t", request=req)) == "timeout"
    assert (
        polite.classify_exc(httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]")) == "tls_block"
    )
    assert polite.classify_exc(httpx.ConnectError("Connection refused")) == "refused_reset"


async def test_network_errors_count_toward_the_breaker():
    async def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection reset by peer", request=request)

    t = polite.PoliteTransport(
        httpx.MockTransport(refuse),
        config=polite.PoliteConfig(interval=0.0),
        hosts=polite.MemoryHostStore(),
    )
    async with httpx.AsyncClient(transport=t) as c:
        for _ in range(5):
            with pytest.raises(httpx.ConnectError):
                await c.get("https://example.gov/a")
    # robots.txt could not be read either: that counts as a disallow.
    assert t.stats["polite_would_refuse_robots"] == 5
    state = await t.hosts.get("example.gov")
    assert state.last_failure_class == "refused_reset"
    assert state.breaker_level == 1


async def test_daily_cap():
    clock = Clock()
    web = Web({"/a": httpx.Response(200, text="a")})
    t = _transport(web, clock, enforce=True, rules={"example.gov": {"daily_cap": 3}})
    async with _client(t) as c:
        await c.get("https://example.gov/a")  # robots.txt + page = 2
        await c.get("https://example.gov/a")  # 3
        with pytest.raises(polite.DailyCapReached):
            await c.get("https://example.gov/a")
        clock.advance(days=1)
        assert (await c.get("https://example.gov/a")).status_code == 200


async def test_daily_cap_is_per_platform_when_hosts_share_a_bucket():
    clock = Clock()
    web = Web({"/a": httpx.Response(200, text="a")})
    t = _transport(
        web,
        clock,
        enforce=True,
        rules={"*.sites.example.com": {"bucket": "sites.example.com", "daily_cap": 5}},
    )
    async with _client(t) as c:
        await c.get("https://one.sites.example.com/a")  # robots.txt + page = 2
        await c.get("https://two.sites.example.com/a")  # 4
        await c.get("https://three.sites.example.com/a")  # passes at 4, then 6
        # Every district subdomain counts against the one platform cap.
        with pytest.raises(polite.DailyCapReached, match=r"sites\.example\.com \(all its hosts\)"):
            await c.get("https://four.sites.example.com/a")
        with pytest.raises(polite.DailyCapReached):
            await c.get("https://one.sites.example.com/a")
        # A host outside the bucket keeps its own count.
        assert (await c.get("https://example.gov/a")).status_code == 200
        clock.advance(days=1)
        assert (await c.get("https://four.sites.example.com/a")).status_code == 200


@pytest.mark.parametrize(
    "env",
    [
        {"DOCKET_PAUSE_ALL": "1"},
        {"DOCKET_PAUSE_HOSTS": "other.gov, *.example.gov"},
        {"DOCKET_PAUSE_HOSTS": "www.example.gov"},
    ],
)
async def test_kill_switches_from_the_environment_are_always_enforced(monkeypatch, env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    web = Web({"/a": httpx.Response(200, text="a")})
    t = polite.PoliteTransport(httpx.MockTransport(web), hosts=polite.MemoryHostStore(), cache=None)
    assert t.config.enforce is False
    async with httpx.AsyncClient(transport=t) as c:
        with pytest.raises(polite.Paused):
            await c.get("https://www.example.gov/a")
        # Model calls are not collector traffic and are never paused here.
        assert (await c.get("https://openrouter.ai/api/x")).status_code == 404
    assert [r.url.host for r in web.seen] == ["openrouter.ai"]


async def test_kill_switch_rows_pause_one_host_or_all():
    web = Web({"/a": httpx.Response(200, text="a")})
    hosts = polite.MemoryHostStore({"a.gov": polite.HostState(host="a.gov", paused=True)})
    t = polite.PoliteTransport(
        httpx.MockTransport(web), config=polite.PoliteConfig(interval=0.0), hosts=hosts
    )
    async with httpx.AsyncClient(transport=t) as c:
        with pytest.raises(polite.Paused):
            await c.get("https://a.gov/a")
        assert (await c.get("https://b.gov/a")).status_code == 200
        hosts.states["*"] = polite.HostState(host="*", paused=True)
        with pytest.raises(polite.Paused):
            await c.get("https://b.gov/a")


async def test_exempt_hosts_pass_straight_through():
    web = Web({"/api/v1/chat/completions": httpx.Response(200, json={})})
    t = _transport(web)
    async with _client(t) as c:
        await c.post("https://openrouter.ai/api/v1/chat/completions", json={})
    assert web.count("/robots.txt") == 0
    assert "http_requests" not in t.stats


async def test_refusals_are_not_retried(monkeypatch):
    monkeypatch.setenv("DOCKET_PAUSE_ALL", "1")
    slept = []

    async def no_sleep(s):
        slept.append(s)

    monkeypatch.setattr(store, "_sleep", no_sleep)
    web = Web()
    async with store.crawler_client(
        httpx.MockTransport(web), hosts=polite.MemoryHostStore(), cache=None
    ) as c:
        with pytest.raises(polite.Paused):
            await store.get_with_retry(c, "https://example.gov/a")
    assert slept == [] and web.seen == []


def test_check_note_says_why_in_plain_words():
    req = httpx.Request("GET", "https://www.example.gov/a")
    notes = {
        cls.reason: ingest.check_note(cls("x", request=req))
        for cls in (
            polite.Paused,
            polite.RobotsDisallowed,
            polite.BreakerOpen,
            polite.DailyCapReached,
        )
    }
    assert notes["paused"] == "Reading www.example.gov is paused."
    assert "robots.txt" in notes["robots"]
    assert "kept failing" in notes["breaker"]
    assert "request limit" in notes["daily_cap"]


async def test_host_state_survives_in_local_crawl_hosts():
    engine = create_async_engine(TEST_DB_URL, future=True)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sm() as db:
            await db.execute(text("truncate local_crawl_hosts"))
            await db.commit()
        clock = Clock()
        web = Web({"/a": httpx.Response(503, text="down")}, robots=ROBOTS)
        t = polite.PoliteTransport(
            httpx.MockTransport(web),
            config=polite.PoliteConfig(interval=0.0, enforce=True),
            hosts=polite.DbHostStore(sm),
            now=clock,
            sleep=_no_wait,
        )
        async with httpx.AsyncClient(transport=t) as c:
            for _ in range(5):
                await c.get("https://example.gov/a")
        # The next run reads the open breaker and the robots copy back.
        hosts = polite.DbHostStore(sm)
        state = await hosts.get("example.gov")
        assert state.breaker_level == 1 and state.breaker_until is not None
        assert state.robots_status == 200 and "StateGovTheSquare" in state.robots_txt
        assert state.day_count == 6
        t2 = polite.PoliteTransport(
            httpx.MockTransport(web),
            config=polite.PoliteConfig(interval=0.0, enforce=True),
            hosts=hosts,
            now=clock,
            sleep=_no_wait,
        )
        async with httpx.AsyncClient(transport=t2) as c:
            with pytest.raises(polite.BreakerOpen):
                await c.get("https://example.gov/a")
        # A pause row stops every host within a run.
        async with sm() as db:
            await db.execute(
                text("insert into local_crawl_hosts (host, paused) values ('*', true)")
            )
            await db.commit()
        t3 = polite.PoliteTransport(
            httpx.MockTransport(web), config=polite.PoliteConfig(), hosts=polite.DbHostStore(sm)
        )
        async with httpx.AsyncClient(transport=t3) as c:
            with pytest.raises(polite.Paused):
                await c.get("https://other.gov/a")
    finally:
        async with sm() as db:
            await db.execute(text("truncate local_crawl_hosts"))
            await db.commit()
        await engine.dispose()


async def test_host_store_falls_back_to_memory_without_its_table():
    class Broken:
        def __call__(self):
            raise RuntimeError("no database")

    hosts = polite.DbHostStore(Broken())
    web = Web({"/a": httpx.Response(200, text="a")})
    t = polite.PoliteTransport(
        httpx.MockTransport(web), config=polite.PoliteConfig(interval=0.0), hosts=hosts
    )
    async with httpx.AsyncClient(transport=t) as c:
        assert (await c.get("https://example.gov/a")).status_code == 200


# ---------------------------------------------------------------------------
# Every collector request goes through the layer (critic finding 9)
# ---------------------------------------------------------------------------


def test_collectors_fetch_only_through_the_crawler_client():
    src = (DOCKET / "ingest.py").read_text()
    assert "crawler_client()" in src
    assert "http_client(" not in src
    # The only clients built in the docket package: the crawler client and the
    # reader-facing /locate client (store.py), alert email (alerts.py), the
    # YouTube API worker (video.py), the OpenRouter key balance read
    # (key_balance.py) and the grounded extractor eval's model client
    # (extract/eval.py). None of those fetch a government site.
    allowed = {"store.py", "alerts.py", "video.py", "key_balance.py", "extract/eval.py"}
    for path in DOCKET.rglob("*.py"):
        if path.name in allowed or path.relative_to(DOCKET).as_posix() in allowed:
            continue
        body = path.read_text()
        assert not re.search(r"httpx\.(Async)?Client\(", body), path
        assert "http_client(" not in body, path


# ---------------------------------------------------------------------------
# Geocode cache
# ---------------------------------------------------------------------------


async def _fresh_geocache(sm) -> None:
    async with sm() as db:
        await db.execute(text("truncate local_geocode_cache"))
        await db.commit()


def test_geocache_key_ignores_case_and_spacing_and_is_not_the_address():
    a = geocache.key("101 W Main St,  Russellville, AR")
    assert a == geocache.key("101 w main st, russellville, ar")
    assert "main" not in a and len(a) == 64


async def test_geocode_location_asks_the_geocoder_once_per_address():
    engine = create_async_engine(TEST_DB_URL, future=True)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    asked: list[str] = []

    async def census(request: httpx.Request) -> httpx.Response:
        address = request.url.params["address"]
        asked.append(address)
        if "Nowhere" in address:
            return httpx.Response(200, json={"result": {"addressMatches": []}})
        if "Outage" in address:
            return httpx.Response(503, text="down")
        return httpx.Response(
            200,
            json={
                "result": {
                    "addressMatches": [
                        {
                            "matchedAddress": "101 W MAIN ST, RUSSELLVILLE, AR, 72801",
                            "coordinates": {"x": -93.1337, "y": 35.2784},
                            "addressComponents": {"zip": "72801"},
                        }
                    ]
                }
            },
        )

    try:
        await _fresh_geocache(sm)
        async with sm() as db, httpx.AsyncClient(transport=httpx.MockTransport(census)) as client:
            ctx = ingest.Ctx(db=db, client=client, use_ocr=False)
            for _ in range(3):
                loc = await ingest.geocode_location(ctx, "101 W Main St", "City Hall", None)
                assert loc["geocoded"] and loc["lat"] == 35.2784
                miss = await ingest.geocode_location(ctx, "1 Nowhere Rd", None, None)
                assert miss["geocoded"] is False
                down = await ingest.geocode_location(ctx, "9 Outage Ave", None, None)
                assert down["geocoded"] is False
            await db.commit()
            rows = (
                await db.execute(text("select key, matched, zip from local_geocode_cache"))
            ).all()
        assert len([a for a in asked if "Main" in a]) == 1
        assert len([a for a in asked if "Nowhere" in a]) == 1
        # An outage is not an answer: asked again every time (with retries).
        assert len([a for a in asked if "Outage" in a]) >= 3
        assert ctx.stats["geocode_cache_hits"] == 4
        assert len(rows) == 2 and {r.matched for r in rows} == {True, False}
        dumped = " ".join(str(v) for r in rows for v in r)
        assert "Main" not in dumped and "Nowhere" not in dumped
    finally:
        await _fresh_geocache(sm)
        await engine.dispose()


async def test_geocache_entries_expire():
    engine = create_async_engine(TEST_DB_URL, future=True)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await _fresh_geocache(sm)
        async with sm() as db:
            await geocache.remember(
                db, "1 Main St", GeocodeMatch(lat=1.0, lng=2.0, matched_address="x", zip="72801")
            )
            await geocache.remember(db, "2 Main St", None)
            await db.commit()
            hit = await geocache.lookup(db, "1 MAIN ST")
            assert hit is not None and hit.matched and hit.zip == "72801"
            await db.execute(
                text("update local_geocode_cache set expires_at = now() - interval '1 day'")
            )
            await db.commit()
            assert await geocache.lookup(db, "1 Main St") is None
    finally:
        await _fresh_geocache(sm)
        await engine.dispose()
