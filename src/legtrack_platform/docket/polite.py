"""Polite fetching: the one way The Square collectors reach other people's sites.

Every request a collector makes to a government, school, county, city or vendor
host goes through ``PoliteTransport`` (built by ``store.crawler_client``). It

* sends one User-Agent that names the crawler, its page and a contact address;
* keeps one request in flight per host bucket, at least ``interval`` seconds
  apart (5 s unless the host's rule says otherwise). Hosts of one platform
  share a bucket, and a platform's API host and its document CDN get separate
  buckets;
* reads robots.txt once a day per host (RFC 9309: 4xx means no rules, 5xx or
  unreachable means do not crawl) and honors its Crawl-delay;
* asks with If-None-Match / If-Modified-Since when it holds a copy. With
  DOCKET_POLITE_SETTLE=1 it also does not ask at all for a document that has
  not changed in 30 days until its weekly recheck (5 to 9 days, spread per
  URL), or for reference data (boundaries, video titles) checked in the last 7
  days. That is off by default: a copy served without asking leaves the
  document's retrieved_at alone, and the app shows that time as "checked", so
  turning it on is a visible change that waits for app copy or Tal's approval;
* stops calling a host after repeated failures (circuit breaker: 6 h, then
  24 h, then 72 h, one probe after each; flagged for a person after 7 days);
* honors kill switches: DOCKET_PAUSE_ALL=1, DOCKET_PAUSE_HOSTS (comma list,
  wildcards allowed), or ``paused`` on a ``local_crawl_hosts`` row (host "*"
  pauses every host);
* counts requests per day against a cap: per host, or for the whole platform
  when hosts share a bucket (every Thrillshare district subdomain counts
  against one sites.thrillshare.com cap);
* runs backfill requests (``docket_lane="backfill"``) behind normal ones, at
  half the rate.

Robots, the breaker and the daily cap refuse requests only when
DOCKET_POLITE_ENFORCE=1. Until then they log what they would have refused and
count it in the run stats ("polite_would_refuse"), so the layer lands without
changing what a run collects. Kill switches always apply.

Callers say what a request is for with request extensions (``extensions()``):
``docket_role`` is "listing" (the default: always asked, conditionally),
"document" (a posted agenda, minutes or packet), "reference" or "private"
(never cached; the geocoder). ``docket_doc`` carries what the database already
knows about the document (its digest and when it last changed), so a fresh
cache does not start every document's clock from zero.

Own and model hosts (stategov.io, Railway, OpenRouter, localhost) pass straight
through: they are not crawled.
"""

from __future__ import annotations

import asyncio
import contextvars
import fnmatch
import hashlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urljoin
from urllib.robotparser import RobotFileParser

import httpx

log = logging.getLogger("docket.polite")

# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------

#: The token robots.txt rules name to address this crawler.
ROBOTS_TOKEN = "StateGovTheSquare"
#: Address for site owners. Set DOCKET_CRAWLER_CONTACT to change it.
DEFAULT_CONTACT = "contact@example.org"
#: The page that says who runs the crawler and how to reach us.
INFO_URL = "https://stategov.io/square/crawler"


def user_agent(contact: str | None = None) -> str:
    contact = contact or os.environ.get("DOCKET_CRAWLER_CONTACT") or DEFAULT_CONTACT
    return f"{ROBOTS_TOKEN}/1.0 (StateGov The Square; +{INFO_URL}; contact: {contact})"


# ---------------------------------------------------------------------------
# Request roles
# ---------------------------------------------------------------------------

ROLE = "docket_role"
DOC = "docket_doc"
LANE = "docket_lane"
FROM = "docket_from"  # response extension: "network", "revalidated" or "settled"

LISTING = "listing"
DOCUMENT = "document"
REFERENCE = "reference"
PRIVATE = "private"

DIGEST_RAW = "raw"
DIGEST_STABLE_HTML = "stable_html"


def extensions(
    role: str = LISTING,
    *,
    digest: str | None = None,
    sha256: str | None = None,
    changed_at: datetime | None = None,
    lane: str | None = None,
) -> dict[str, Any]:
    """Request extensions for a fetch. httpx keeps them across redirects."""
    ext: dict[str, Any] = {ROLE: role}
    if digest or sha256 or changed_at:
        ext[DOC] = {
            "digest": digest or DIGEST_RAW,
            "sha256": sha256,
            "changed_at": changed_at.isoformat() if changed_at else None,
        }
    if lane:
        ext[LANE] = lane
    return ext


def digest_of(body: bytes, mode: str) -> str:
    if mode == DIGEST_STABLE_HTML:
        from .store import stable_html  # store imports this module

        body = stable_html(body)
    return hashlib.sha256(body).hexdigest()


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


class PoliteRefusal(httpx.TransportError):
    """The polite layer did not send the request. Never retried."""

    reason = "refused"


class Paused(PoliteRefusal):
    reason = "paused"


class RobotsDisallowed(PoliteRefusal):
    reason = "robots"


class BreakerOpen(PoliteRefusal):
    reason = "breaker"


class DailyCapReached(PoliteRefusal):
    reason = "daily_cap"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

EXEMPT_HOSTS = (
    "openrouter.ai",
    "stategov.io",
    "*.stategov.io",
    "*.railway.app",
    "*.railway.internal",
    "*.up.railway.app",
    "localhost",
    "127.0.0.1",
)

# Hosts of one platform share a bucket; a platform's API and document CDN do not.
DEFAULT_RULES: dict[str, dict[str, Any]] = {
    "*.diligentoneplatform.com": {"bucket": "diligentoneplatform.com"},
    "*.sites.thrillshare.com": {"bucket": "sites.thrillshare.com"},
    "thrillshare-cmsv2.services.thrillshare.com": {"bucket": "thrillshare-api"},
    "files-backend.assets.thrillshare.com": {"bucket": "thrillshare-cdn"},
    # Caps sized from the 2026-10-27 logs: a full run reads about 200 BoardBook
    # pages, 45 tigerweb pages and 43 Russellville pages, and every deploy
    # starts the run over (20 starts that day). These cover that day whole;
    # lower them once the job queue keeps runs from repeating on a restart.
    "*.boardbook.org": {"bucket": "boardbook.org", "daily_cap": 2400},
    "tigerweb.geo.census.gov": {"daily_cap": 1200},
    "www.russellvillear.gov": {"daily_cap": 1200},
    # The county site drops an IP that reads fast (seen 2026-10-16 and -18).
    "www.popecountyar.gov": {"interval": 10.0, "daily_cap": 120},
    # Addresses are never stored, so the geocoder is never cached here (the
    # geocode cache keeps only a hash of the address).
    "geocoding.geo.census.gov": {"cache": False},
}


@dataclass(frozen=True)
class HostRule:
    bucket: str
    interval: float
    daily_cap: int
    cache: bool = True
    exempt: bool = False


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_list(name: str) -> tuple[str, ...]:
    return tuple(p.strip().lower() for p in os.environ.get(name, "").split(",") if p.strip())


@dataclass
class PoliteConfig:
    enforce: bool = False
    interval: float = 5.0
    # Plan 2.4 says 300 a host. The default is 600 because the recorded run of
    # 2026-10-26 already sends more than 300 a day to some buckets at four runs
    # a day (thrillshare-api about 340, boardbook.org about 790), so 300 would
    # refuse today's collection once enforced. A shared-platform bucket counts
    # all its hosts against one cap. Revisit per platform before
    # DOCKET_POLITE_ENFORCE=1 (boardbook.org needs a higher cap or settling).
    daily_cap: int = 600
    backfill_factor: float = 2.0
    breaker_failures: int = 5
    cooldowns: tuple[timedelta, ...] = (
        timedelta(hours=6),
        timedelta(hours=24),
        timedelta(hours=72),
    )
    needs_human_after: timedelta = timedelta(days=7)
    robots_ttl: timedelta = timedelta(hours=24)
    robots_error_ttl: timedelta = timedelta(hours=1)
    # Serve settled documents and fresh reference data without asking.
    settle: bool = False
    settled_after: timedelta = timedelta(days=30)
    recheck_days: tuple[int, int] = (5, 9)
    reference_ttl: timedelta = timedelta(days=7)
    pause_all: bool = False
    pause_hosts: tuple[str, ...] = ()
    rules: dict[str, dict[str, Any]] = field(default_factory=lambda: dict(DEFAULT_RULES))
    exempt: tuple[str, ...] = EXEMPT_HOSTS
    user_agent: str = field(default_factory=user_agent)

    @classmethod
    def from_env(cls) -> PoliteConfig:
        rules = dict(DEFAULT_RULES)
        extra = os.environ.get("DOCKET_POLITE_HOSTS")
        if extra:
            try:
                rules.update({k.lower(): v for k, v in json.loads(extra).items()})
            except (ValueError, AttributeError):
                log.warning("DOCKET_POLITE_HOSTS is not a JSON object; ignored")
        return cls(
            enforce=os.environ.get("DOCKET_POLITE_ENFORCE") == "1",
            settle=os.environ.get("DOCKET_POLITE_SETTLE") == "1",
            interval=_env_float("DOCKET_POLITE_INTERVAL", 5.0),
            daily_cap=int(_env_float("DOCKET_POLITE_DAILY_CAP", 600)),
            pause_all=os.environ.get("DOCKET_PAUSE_ALL") == "1",
            pause_hosts=_env_list("DOCKET_PAUSE_HOSTS"),
            rules=rules,
        )

    def rule(self, host: str) -> HostRule:
        host = host.lower()
        if any(fnmatch.fnmatchcase(host, p) for p in self.exempt):
            return HostRule(bucket=host, interval=0.0, daily_cap=0, cache=False, exempt=True)
        spec: dict[str, Any] = {}
        if host in self.rules:
            spec = self.rules[host]
        else:
            # The longest matching pattern wins.
            for pattern in sorted(self.rules, key=len, reverse=True):
                if fnmatch.fnmatchcase(host, pattern):
                    spec = self.rules[pattern]
                    break
        return HostRule(
            bucket=spec.get("bucket") or host,
            interval=float(spec.get("interval", self.interval)),
            daily_cap=int(spec.get("daily_cap", self.daily_cap)),
            cache=bool(spec.get("cache", True)),
        )

    def paused_by_env(self, host: str) -> bool:
        return self.pause_all or any(fnmatch.fnmatchcase(host, p) for p in self.pause_hosts)


# ---------------------------------------------------------------------------
# Per-host state (robots, breaker, daily count, pause)
# ---------------------------------------------------------------------------


@dataclass
class HostState:
    host: str
    robots_txt: str | None = None
    # HTTP status of the last robots.txt read; 0 = unreachable; None = never read.
    robots_status: int | None = None
    robots_fetched_at: datetime | None = None
    consecutive_failures: int = 0
    breaker_level: int = 0
    breaker_until: datetime | None = None
    last_failure_class: str | None = None
    last_failure_at: datetime | None = None
    last_success_at: datetime | None = None
    blocked_since: datetime | None = None
    needs_human: bool = False
    paused: bool = False
    day: date | None = None
    day_count: int = 0

    def count(self, today: date) -> None:
        if self.day != today:
            self.day, self.day_count = today, 0
        self.day_count += 1

    def today_count(self, today: date) -> int:
        return self.day_count if self.day == today else 0


class HostStore(Protocol):
    async def get(self, host: str) -> HostState: ...
    async def save(self, state: HostState) -> None: ...
    def known(self) -> list[HostState]: ...
    async def paused(self) -> set[str]: ...
    async def close(self) -> None: ...


class MemoryHostStore:
    def __init__(self, states: dict[str, HostState] | None = None) -> None:
        self.states: dict[str, HostState] = states or {}

    async def get(self, host: str) -> HostState:
        return self.states.setdefault(host, HostState(host=host))

    async def save(self, state: HostState) -> None:
        self.states[state.host] = state

    def known(self) -> list[HostState]:
        """Every host state read or written so far (a database store loads all
        rows on its first get)."""
        return list(self.states.values())

    async def paused(self) -> set[str]:
        return {h for h, s in self.states.items() if s.paused}

    async def close(self) -> None:
        return None


class DbHostStore(MemoryHostStore):
    """``local_crawl_hosts``, through its own session so a collector's rollback
    never undoes a breaker or a daily count. Any database error drops it back
    to memory for the rest of the run (logged), so a missing table never stops
    a collector."""

    _FIELDS = tuple(f.name for f in fields(HostState))

    def __init__(self, sessionmaker: Callable[[], Any]) -> None:
        super().__init__()
        self._sessionmaker = sessionmaker
        self._loaded = False
        self._broken = False
        self._paused_read = 0.0
        self._paused: set[str] = set()

    async def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            from sqlalchemy import text

            async with self._sessionmaker() as db:
                rows = (await db.execute(text("SELECT * FROM local_crawl_hosts"))).mappings()
                for r in rows:
                    self.states[r["host"]] = HostState(**{k: r[k] for k in self._FIELDS if k in r})
        except Exception as exc:
            self._broken = True
            log.warning("local_crawl_hosts unreadable (%s); host state kept in memory", exc)

    async def get(self, host: str) -> HostState:
        await self._load()
        return await super().get(host)

    async def save(self, state: HostState) -> None:
        await super().save(state)
        if self._broken:
            return
        try:
            from sqlalchemy import text

            cols = ", ".join(self._FIELDS)
            vals = ", ".join(f":{k}" for k in self._FIELDS)
            sets = ", ".join(f"{k} = EXCLUDED.{k}" for k in self._FIELDS if k != "host")
            async with self._sessionmaker() as db:
                await db.execute(
                    text(
                        f"INSERT INTO local_crawl_hosts ({cols}, updated_at) VALUES ({vals}, now())"
                        f" ON CONFLICT (host) DO UPDATE SET {sets}, updated_at = now()"
                    ),
                    asdict(state),
                )
                await db.commit()
        except Exception as exc:
            self._broken = True
            log.warning("local_crawl_hosts unwritable (%s); host state kept in memory", exc)

    async def paused(self) -> set[str]:
        """Paused hosts, re-read at most once a minute so a pause set during a
        run takes effect within a minute."""
        await self._load()
        if self._broken:
            return await super().paused()
        if time.monotonic() - self._paused_read < 60:
            return self._paused
        self._paused_read = time.monotonic()
        try:
            from sqlalchemy import text

            async with self._sessionmaker() as db:
                rows = await db.execute(text("SELECT host FROM local_crawl_hosts WHERE paused"))
                self._paused = {r[0] for r in rows}
        except Exception as exc:
            log.warning("could not read paused hosts (%s)", exc)
        return self._paused


# ---------------------------------------------------------------------------
# Response cache
# ---------------------------------------------------------------------------

# Never stored: hop-by-hop, encoding (bodies are kept decoded) and cookies.
_DROP_HEADERS = {
    "set-cookie",
    "content-encoding",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
}
CACHEABLE_STATUS = {200, 301, 302, 303, 307, 308}
MAX_CACHED_BODY = 64 * 1024 * 1024


@dataclass
class CacheEntry:
    url: str
    status: int
    headers: list[tuple[str, str]]
    digest: str
    fetched_at: datetime
    changed_at: datetime
    revalidated_at: datetime | None = None
    etag: str | None = None
    last_modified: str | None = None

    @property
    def checked_at(self) -> datetime:
        return max(self.fetched_at, self.revalidated_at or self.fetched_at)

    def to_json(self) -> str:
        d = asdict(self)
        for k in ("fetched_at", "changed_at", "revalidated_at"):
            d[k] = d[k].isoformat() if d[k] else None
        return json.dumps(d)

    @classmethod
    def from_json(cls, s: str) -> CacheEntry:
        d = json.loads(s)
        for k in ("fetched_at", "changed_at", "revalidated_at"):
            d[k] = datetime.fromisoformat(d[k]) if d[k] else None
        d["headers"] = [tuple(h) for h in d["headers"]]
        return cls(**d)


class MemoryCache:
    def __init__(self) -> None:
        self.entries: dict[str, tuple[CacheEntry, bytes]] = {}

    def get(self, url: str) -> CacheEntry | None:
        hit = self.entries.get(url)
        return hit[0] if hit else None

    def body(self, entry: CacheEntry) -> bytes | None:
        hit = self.entries.get(entry.url)
        return hit[1] if hit else None

    def put(self, entry: CacheEntry, body: bytes | None) -> None:
        if body is None:
            old = self.entries.get(entry.url)
            body = old[1] if old else b""
        self.entries[entry.url] = (entry, body)

    def close(self) -> None:
        return None


class DirCache:
    """Entries on disk, one JSON and one body file per URL. Pruned to
    ``max_bytes`` (least recently used first) when the client closes."""

    def __init__(self, root: Path, max_bytes: int = 2 * 1024**3) -> None:
        self.root = root
        self.max_bytes = max_bytes
        root.mkdir(parents=True, exist_ok=True)

    def _paths(self, url: str) -> tuple[Path, Path]:
        key = hashlib.sha256(url.encode()).hexdigest()
        d = self.root / key[:2]
        return d / f"{key}.json", d / f"{key}.body"

    def get(self, url: str) -> CacheEntry | None:
        meta, _ = self._paths(url)
        try:
            entry = CacheEntry.from_json(meta.read_text())
        except (OSError, ValueError, TypeError, KeyError):
            return None
        return entry if entry.url == url else None

    def body(self, entry: CacheEntry) -> bytes | None:
        meta, body = self._paths(entry.url)
        try:
            data = body.read_bytes()
            os.utime(meta)
            return data
        except OSError:
            return None

    def put(self, entry: CacheEntry, body: bytes | None) -> None:
        meta, path = self._paths(entry.url)
        try:
            meta.parent.mkdir(parents=True, exist_ok=True)
            if body is not None:
                tmp = path.with_suffix(".tmp")
                tmp.write_bytes(body)
                os.replace(tmp, path)
            tmp = meta.with_suffix(".jtmp")
            tmp.write_text(entry.to_json())
            os.replace(tmp, meta)
        except OSError as exc:
            log.warning("http cache write failed (%s)", exc)

    def close(self) -> None:
        try:
            files = [p for p in self.root.rglob("*.json")]
            total = 0
            sized = []
            for meta in files:
                body = meta.with_suffix(".body")
                size = meta.stat().st_size + (body.stat().st_size if body.exists() else 0)
                total += size
                sized.append((meta.stat().st_mtime, meta, body, size))
            for _, meta, body, size in sorted(sized):
                if total <= self.max_bytes:
                    break
                meta.unlink(missing_ok=True)
                body.unlink(missing_ok=True)
                total -= size
        except OSError as exc:
            log.warning("http cache prune failed (%s)", exc)


def default_cache() -> DirCache | None:
    """DOCKET_HTTP_CACHE=0 turns the cache off. DOCKET_HTTP_CACHE_DIR should be
    a volume, or the copies (and the request savings) end with each deploy."""
    if os.environ.get("DOCKET_HTTP_CACHE") == "0":
        return None
    root = os.environ.get("DOCKET_HTTP_CACHE_DIR") or os.path.join(
        tempfile.gettempdir(), "docket-http-cache"
    )
    max_mb = _env_float("DOCKET_HTTP_CACHE_MAX_MB", 2048)
    try:
        return DirCache(Path(root), int(max_mb * 1024 * 1024))
    except OSError as exc:
        log.warning("http cache unavailable at %s (%s)", root, exc)
        return None


# ---------------------------------------------------------------------------
# Buckets
# ---------------------------------------------------------------------------


class Bucket:
    """One request in flight at a time, ``interval`` seconds from the end of one
    to the start of the next. Backfill requests wait while normal ones queue."""

    def __init__(
        self,
        name: str,
        interval: float,
        clock: Callable[[], float],
        sleep: Callable[[float], Awaitable[None]],
        backfill_factor: float = 2.0,
    ) -> None:
        self.name = name
        self.interval = interval
        self.backfill_factor = backfill_factor
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._next_at = 0.0
        self._normal_waiting = 0
        self.in_flight = 0
        self.max_in_flight = 0
        self.starts: list[float] = []

    @asynccontextmanager
    async def slot(self, lane: str = "normal"):
        backfill = lane == "backfill"
        if not backfill:
            self._normal_waiting += 1
        try:
            while True:
                await self._lock.acquire()
                if backfill and self._normal_waiting:
                    self._lock.release()
                    await self._sleep(max(self.interval, 0.01))
                    continue
                break
        finally:
            if not backfill:
                self._normal_waiting -= 1
        try:
            gap = self.interval * (self.backfill_factor if backfill else 1.0)
            wait = self._next_at - self._clock()
            if wait > 0:
                await self._sleep(wait)
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.starts.append(self._clock())
            try:
                yield
            finally:
                self.in_flight -= 1
                self._next_at = self._clock() + gap
        finally:
            self._lock.release()


# ---------------------------------------------------------------------------
# Failure classes
# ---------------------------------------------------------------------------

_CHALLENGE_MARKS = (b"cf-chl", b"Just a moment...", b"challenge-platform", b"captcha")


def classify_response(status: int, headers: httpx.Headers, body: bytes) -> str | None:
    """A breaker failure class, or None when the host answered normally. A plain
    404 or 410 is an answer, not a failure."""
    if status in (403, 429, 503) and (
        headers.get("cf-mitigated") == "challenge"
        or any(m in body[:20000] for m in _CHALLENGE_MARKS)
    ):
        return "challenge"
    if status == 429:
        return "rate_limited"
    if status in (403, 406, 451):
        return "http_4xx_block"
    if status >= 500:
        return "http_5xx"
    return None


def classify_exc(exc: BaseException) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    text = f"{type(exc).__name__} {exc}".lower()
    if any(w in text for w in ("ssl", "tls", "certificate")):
        return "tls_block"
    return "refused_reset"


# ---------------------------------------------------------------------------
# The transport
# ---------------------------------------------------------------------------


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass
class Tally:
    """The requests one check sent, for its ``local_source_checks`` row. The
    job queue sets ``TALLY`` around each check; every request made in that
    task (and tasks it starts) is counted here. Unset, nothing is counted."""

    requests: int = 0
    bytes: int = 0
    not_modified: int = 0
    from_cache: int = 0
    statuses: dict[str, int] = field(default_factory=dict)
    max_status: int | None = None

    def response(self, status: int, size: int) -> None:
        self.requests += 1
        self.bytes += size
        self.statuses[str(status)] = self.statuses.get(str(status), 0) + 1
        self.max_status = max(self.max_status or 0, status)


TALLY: contextvars.ContextVar[Tally | None] = contextvars.ContextVar("docket_tally", default=None)


class PoliteTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        *,
        config: PoliteConfig | None = None,
        hosts: HostStore | None = None,
        cache: MemoryCache | DirCache | None = None,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = _utcnow,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.inner = inner
        self.config = config or PoliteConfig.from_env()
        self.hosts: HostStore = hosts or MemoryHostStore()
        self.cache = cache
        self.clock = clock
        self.now = now
        self.sleep = sleep
        self.buckets: dict[str, Bucket] = {}
        self.stats: dict[str, int] = {}
        self.by_host: dict[str, int] = {}
        self._robots_lock: dict[str, asyncio.Lock] = {}
        self._buckets_of: dict[str, str] = {}
        self._parsers: dict[tuple[str, Any], RobotFileParser] = {}

    # -- bookkeeping -------------------------------------------------------

    def bump(self, key: str, n: int = 1) -> None:
        self.stats[key] = self.stats.get(key, 0) + n

    def bucket(self, rule: HostRule) -> Bucket:
        b = self.buckets.get(rule.bucket)
        if b is None:
            b = self.buckets[rule.bucket] = Bucket(
                rule.bucket, rule.interval, self.clock, self.sleep, self.config.backfill_factor
            )
        return b

    def _refuse(self, cls: type[PoliteRefusal], request: httpx.Request, why: str) -> None:
        """Raise when enforcing; otherwise log and count what would be refused."""
        if self.config.enforce:
            self.bump(f"polite_refused_{cls.reason}")
            log.warning("polite: not fetching %s (%s)", request.url.host, why)
            raise cls(why, request=request)
        self.bump("polite_would_refuse")
        self.bump(f"polite_would_refuse_{cls.reason}")
        log.info("polite: would not fetch %s (%s); not enforced", request.url.host, why)

    # -- entry point -------------------------------------------------------

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = (request.url.host or "").lower()
        rule = self.config.rule(host)
        if rule.exempt:
            return await self.inner.handle_async_request(request)

        if self.config.paused_by_env(host):
            self.bump("polite_refused_paused")
            raise Paused(f"{host} is paused (environment)", request=request)
        paused = await self.hosts.paused()
        if "*" in paused or host in paused or any(fnmatch.fnmatchcase(host, p) for p in paused):
            self.bump("polite_refused_paused")
            raise Paused(f"{host} is paused (local_crawl_hosts)", request=request)

        role = request.extensions.get(ROLE, LISTING)
        doc = request.extensions.get(DOC) or {}
        lane = request.extensions.get(LANE, "normal")
        url = str(request.url)
        now = self.now()
        use_cache = (
            self.cache is not None and rule.cache and role != PRIVATE and request.method == "GET"
        )
        entry = self.cache.get(url) if use_cache else None
        if entry is not None and self._serve_without_asking(entry, role, url, now):
            body = self.cache.body(entry)
            if body is not None:
                self.bump("polite_served_from_cache")
                if (tally := TALLY.get()) is not None:
                    tally.from_cache += 1
                return self._from_cache(request, entry, body, "settled")
            entry = None

        state = await self.hosts.get(host)
        self._gate(state, rule, request, now)
        await self._robots_gate(state, rule, request)

        headers = request.headers.copy()
        headers["User-Agent"] = self.config.user_agent
        if entry is not None:
            if entry.etag and "if-none-match" not in headers:
                headers["If-None-Match"] = entry.etag
            if entry.last_modified and "if-modified-since" not in headers:
                headers["If-Modified-Since"] = entry.last_modified
        send = httpx.Request(
            request.method,
            request.url,
            headers=headers,
            stream=request.stream,
            extensions=request.extensions,
        )
        resp, body = await self._send(state, rule, send, lane)
        failure = classify_response(resp.status_code, resp.headers, body)
        if failure:
            await self._failure(state, failure)
        else:
            await self._success(state)

        if resp.status_code == 304 and entry is not None:
            cached = self.cache.body(entry)
            if cached is not None:
                entry.revalidated_at = self.now()
                self.cache.put(entry, None)
                self.bump("polite_revalidated_304")
                if (tally := TALLY.get()) is not None:
                    tally.not_modified += 1
                return self._from_cache(request, entry, cached, "revalidated")

        # The body is already decoded, so its encoding headers no longer apply.
        live_headers = [
            (k, v)
            for k, v in resp.headers.multi_items()
            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
        ]
        if use_cache and resp.status_code in CACHEABLE_STATUS and len(body) <= MAX_CACHED_BODY:
            self._store(url, resp, body, entry, doc)
        return httpx.Response(
            resp.status_code,
            headers=live_headers,
            content=body,
            request=request,
            extensions={
                "http_version": resp.extensions.get("http_version", b"HTTP/1.1"),
                "reason_phrase": resp.extensions.get("reason_phrase", b""),
                FROM: "network",
            },
        )

    async def _send(
        self, state: HostState, rule: HostRule, request: httpx.Request, lane: str
    ) -> tuple[httpx.Response, bytes]:
        async with self.bucket(rule).slot(lane):
            state.count(self.now().date())
            self.bump("http_requests")
            self.by_host[state.host] = self.by_host.get(state.host, 0) + 1
            try:
                resp = await self.inner.handle_async_request(request)
                try:
                    body = await resp.aread()
                finally:
                    await resp.aclose()
                if (tally := TALLY.get()) is not None:
                    tally.response(resp.status_code, len(body))
            except httpx.TransportError as exc:
                if (tally := TALLY.get()) is not None:
                    tally.requests += 1
                await self._failure(state, classify_exc(exc))
                raise
        return resp, body

    # -- cache -------------------------------------------------------------

    def _serve_without_asking(self, entry: CacheEntry, role: str, url: str, now: datetime) -> bool:
        if not self.config.settle or entry.status not in CACHEABLE_STATUS:
            return False
        age = now - entry.checked_at
        if role == REFERENCE:
            return age < self.config.reference_ttl
        if role == DOCUMENT:
            lo, hi = self.config.recheck_days
            spread = int(hashlib.sha256(url.encode()).hexdigest()[:8], 16) % (hi - lo + 1)
            return now - entry.changed_at >= self.config.settled_after and age < timedelta(
                days=lo + spread
            )
        return False

    def _from_cache(
        self, request: httpx.Request, entry: CacheEntry, body: bytes, how: str
    ) -> httpx.Response:
        return httpx.Response(
            entry.status,
            headers=entry.headers,
            content=body,
            request=request,
            extensions={"http_version": b"HTTP/1.1", "reason_phrase": b"", FROM: how},
        )

    def _store(
        self,
        url: str,
        resp: httpx.Response,
        body: bytes,
        entry: CacheEntry | None,
        doc: dict[str, Any],
    ) -> None:
        now = self.now()
        if 300 <= resp.status_code < 400:
            digest = hashlib.sha256(resp.headers.get("location", "").encode()).hexdigest()
        else:
            digest = digest_of(body, doc.get("digest") or DIGEST_RAW)
        if entry is not None and entry.digest == digest and entry.status == resp.status_code:
            changed_at = entry.changed_at
        elif entry is None and doc.get("sha256") == digest and doc.get("changed_at"):
            # The database already holds this version: keep its clock.
            changed_at = min(datetime.fromisoformat(doc["changed_at"]), now)
        else:
            changed_at = now
        self.cache.put(
            CacheEntry(
                url=url,
                status=resp.status_code,
                headers=[
                    (k, v) for k, v in resp.headers.multi_items() if k.lower() not in _DROP_HEADERS
                ],
                digest=digest,
                fetched_at=now,
                changed_at=changed_at,
                etag=resp.headers.get("etag"),
                last_modified=resp.headers.get("last-modified"),
            ),
            body,
        )

    # -- breaker and daily cap ---------------------------------------------

    def _gate(self, state: HostState, rule: HostRule, request: httpx.Request, now: datetime):
        if state.breaker_until and now < state.breaker_until:
            self._refuse(
                BreakerOpen,
                request,
                f"stopped after repeated failures ({state.last_failure_class}) until "
                f"{state.breaker_until.isoformat(timespec='minutes')}",
            )
        if rule.bucket == state.host:
            used, what = state.today_count(now.date()), state.host
        else:
            # Hosts that share a bucket (one platform) share one daily cap.
            used = sum(
                s.today_count(now.date())
                for s in self.hosts.known()
                if self._bucket_of(s.host) == rule.bucket
            )
            what = f"{rule.bucket} (all its hosts)"
        if used >= rule.daily_cap:
            self._refuse(
                DailyCapReached, request, f"daily cap of {rule.daily_cap} for {what} reached"
            )

    def _bucket_of(self, host: str) -> str:
        b = self._buckets_of.get(host)
        if b is None:
            b = self._buckets_of[host] = self.config.rule(host).bucket
        return b

    async def _failure(self, state: HostState, kind: str) -> None:
        now = self.now()
        self.bump(f"polite_failure_{kind}")
        state.consecutive_failures += 1
        state.last_failure_class = kind
        state.last_failure_at = now
        if state.breaker_until and now < state.breaker_until:
            pass  # already open (a request sent while not enforcing)
        elif state.breaker_level > 0:
            # The probe after a cooldown failed: wait longer.
            state.breaker_level += 1
            state.breaker_until = now + self._cooldown(state.breaker_level)
        elif state.consecutive_failures >= self.config.breaker_failures:
            state.breaker_level = 1
            state.blocked_since = state.blocked_since or now
            state.breaker_until = now + self._cooldown(1)
            log.warning("polite: breaker open for %s (%s)", state.host, kind)
        if state.blocked_since and now - state.blocked_since >= self.config.needs_human_after:
            if not state.needs_human:
                log.warning("polite: %s failing for 7 days; needs a person", state.host)
            state.needs_human = True
        await self.hosts.save(state)

    async def _success(self, state: HostState) -> None:
        state.consecutive_failures = 0
        state.breaker_level = 0
        state.breaker_until = None
        state.blocked_since = None
        state.needs_human = False
        state.last_success_at = self.now()
        await self.hosts.save(state)

    def _cooldown(self, level: int) -> timedelta:
        steps = self.config.cooldowns
        return steps[min(level, len(steps)) - 1]

    # -- robots.txt --------------------------------------------------------

    async def _robots_gate(self, state: HostState, rule: HostRule, request: httpx.Request):
        if request.url.path == "/robots.txt":
            return
        lock = self._robots_lock.setdefault(state.host, asyncio.Lock())
        async with lock:
            if self._robots_stale(state):
                await self._read_robots(state, rule, request.url)
        allowed, delay = self._robots_allows(state, str(request.url))
        if delay:
            b = self.bucket(rule)
            b.interval = max(b.interval, min(delay, 120.0))
        if not allowed:
            self._refuse(RobotsDisallowed, request, "robots.txt asks crawlers not to read this")

    def _robots_stale(self, state: HostState) -> bool:
        if state.robots_fetched_at is None:
            return True
        ttl = (
            self.config.robots_ttl
            if state.robots_status and state.robots_status < 500
            else self.config.robots_error_ttl
        )
        return self.now() - state.robots_fetched_at >= ttl

    async def _read_robots(self, state: HostState, rule: HostRule, url: httpx.URL) -> None:
        """Read robots.txt through the host's bucket, following up to 5 redirects."""
        target = f"{url.scheme}://{url.netloc.decode()}/robots.txt"
        status, text = 0, None
        for _ in range(5):
            req = httpx.Request("GET", target, headers={"User-Agent": self.config.user_agent})
            self.bump("polite_robots_fetches")
            try:
                resp, body = await self._send(
                    state, self.config.rule(req.url.host or state.host), req, "normal"
                )
            except httpx.TransportError:
                status = 0  # _send counted the failure
                break
            status = resp.status_code
            if 300 <= status < 400 and resp.headers.get("location"):
                target = urljoin(target, resp.headers["location"])
                continue
            if 200 <= status < 300:
                text = body[: 512 * 1024].decode("utf-8", "replace")
            elif status >= 500:
                await self._failure(state, "http_5xx")
            break
        now = self.now()
        if (status == 0 or status >= 500) and state.robots_txt and state.robots_status == 200:
            # RFC 9309: the last good copy may stand in while the file is
            # unreachable. Try again in an hour.
            state.robots_fetched_at = now - self.config.robots_ttl + self.config.robots_error_ttl
        else:
            state.robots_status = status
            state.robots_txt = text
            state.robots_fetched_at = now
        await self.hosts.save(state)

    def _robots_allows(self, state: HostState, url: str) -> tuple[bool, float | None]:
        status = state.robots_status
        if status is None:
            return True, None
        if status == 0 or status >= 500:
            return False, None
        if not (200 <= status < 300) or not state.robots_txt:
            return True, None  # 4xx (or empty): no rules
        key = (state.host, state.robots_fetched_at)
        parser = self._parsers.get(key)
        if parser is None:
            parser = RobotFileParser()
            parser.parse(state.robots_txt.splitlines())
            self._parsers[key] = parser
        delay = parser.crawl_delay(ROBOTS_TOKEN)
        return parser.can_fetch(ROBOTS_TOKEN, url), float(delay) if delay else None

    # -- lifecycle ---------------------------------------------------------

    async def aclose(self) -> None:
        try:
            if self.cache is not None:
                await asyncio.to_thread(self.cache.close)
            await self.hosts.close()
        finally:
            await self.inner.aclose()


def run_stats(client: httpx.AsyncClient) -> dict[str, int]:
    """The polite layer's counts for a client from ``store.crawler_client``."""
    t = getattr(client, "_transport", None)
    return dict(t.stats) if isinstance(t, PoliteTransport) else {}
