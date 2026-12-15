"""Which Arkansas hearings are live right now, read from SLIQ Harmony.

The core's live status for every app (specs/legacy-feature-port.md section 1).
Ported from the legacy app's `stateleg-live-sliq.ts` and the media module's
`legtrack_media/sliq.py`, which already reads the same `GetNewData` feed from
Railway for witnesses.

Reads, all on the Harmony application host (`sg001-harmony.sliq.net`), which
the media module and the VPS capture already use:

  - today's ArkLeg calendar (the substrate's own ArkLeg source) for each
    meeting's SLIQ content id, at most every 5 minutes;
  - `GetNewData` per content id for status and agenda, at most every 20
    seconds, and only for meetings that have not ended;
  - the PowerBrowserV2 page every five minutes per live meeting, for the stream the page
    itself marks `IsLive` (the same `availableStreams` signal the VPS capture
    reads to defer live recordings).

Nothing here fetches the video CDN. The stream URL is handed to the viewer's
player as is. Reads happen only when someone asks (no background poller):
a request answers from cache and, when that is stale, starts one refresh in
the background (see `LiveReader`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from .workers import arkleg_html_calendar
from .workers.arkleg_html_calendar import VideoLink

logger = logging.getLogger(__name__)

AR_TZ = ZoneInfo("America/Chicago")
SLIQ_HOST = "https://sg001-harmony.sliq.net"
CUSTOMER = "00284"  # Arkansas
# Far-back cursor: GetNewData returns the whole current agenda on every call.
REPLAY_CURSOR = "2024-01-01T00:00:00.0000000"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

LINKS_TTL_S = 300.0
STATUS_TTL_S = 20.0
# A status read older than this is never served (see LiveReader).
MAX_AGE_S = 60.0
# After a failed read, wait this long before trying that upstream again.
FAIL_RETRY_S = 30.0
# A request with nothing servable waits at most this long for a read.
COLD_WAIT_S = 3.0
READ_TIMEOUT_S = 8.0
_FINAL = ("ended", "cancelled")
STREAM_RETRY_S = 300.0
MAX_MEETINGS = 40

_BILL_RE = re.compile(r"^\s*([A-Z]{1,4}\d+)\b")
# Mock legislatures and youth programs are never shown as real hearings.
_NON_OFFICIAL_RE = re.compile(
    r"\b(boys state|girls state|mock (?:legislature|trial|session|congress)|"
    r"model (?:legislature|congress|government|un|united nations)|"
    r"youth (?:legislature|in government|assembly)|student congress|moot court|"
    r"legislative simulation)\b",
    re.IGNORECASE,
)


def get_new_data_url(content_id: str) -> str:
    c = quote(REPLAY_CURSOR, safe="")
    return (
        f"{SLIQ_HOST}/{CUSTOMER}/Harmony/en/api/PowerBrowserData/GetNewData"
        f"?id={quote(str(content_id), safe='')}"
        f"&eventLast={c}&agendaLast={c}&speakerLast={c}&viewMode=1"
    )


# ── Pure parsing (unit-tested against fixtures) ────────────────────────────


def _slot0_tag(slot0: Any, tag: str) -> str:
    tags = slot0.get("textTags") if isinstance(slot0, dict) else None
    entry = tags.get(tag) if isinstance(tags, dict) else None
    v = entry.get("text") if isinstance(entry, dict) else None
    if isinstance(v, str):
        return v
    return "" if v is None else str(v)


def parse_status(slot0: Any) -> str:
    """MEETINGSTATUS: -1 ended, -3 cancelled, positive live, 0 not started.
    Missing or unparseable is 'unknown', never 'not-started'."""
    raw = _slot0_tag(slot0, "MEETINGSTATUS").strip()
    if raw == "-1":
        return "ended"
    if raw == "-3":
        return "cancelled"
    try:
        n = float(raw)
    except ValueError:
        return "unknown"
    if math.isfinite(n) and n > 0:
        return "live"
    if n == 0:
        return "not-started"
    return "unknown"


def _parse_time(raw: Any) -> float | None:
    """SLIQ startTime (venue-local ISO, sometimes 7 fractional digits) as a
    sortable number, or None. Only used to order items."""
    if not isinstance(raw, str) or not raw:
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    frac = re.search(r"\.(\d+)", s)
    if frac and len(frac.group(1)) > 6:
        s = s.replace("." + frac.group(1), "." + frac.group(1)[:6])
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt.replace(tzinfo=None).timestamp()


def _clean_label(raw: str) -> str:
    t = (raw or "").strip()
    t = re.sub(r"^[A-Z0-9]{1,3}[.)]\s+", "", t)
    while re.search(r"\s*\[[^\]]*\]\s*$", t):
        t = re.sub(r"\s*\[[^\]]*\]\s*$", "", t)
    return t.strip()


def _bill(text: str) -> str | None:
    m = _BILL_RE.match(text or "")
    return m.group(1) if m else None


def _is_top_level(node: dict[str, Any]) -> bool:
    pk = node.get("parentKey")
    return pk is None or pk == "-1" or pk == -1 or pk == ""


def parse_get_new_data(data: Any) -> dict[str, Any]:
    """Status, title, location, the agenda timeline and the current item.

    Only top-level agenda nodes count (witness rows nest under them). The
    current item is the reached item with the latest startTime; with no
    reached item it is None, never guessed. The agenda lists reached items
    in time order, then the rest in feed order.
    """
    arr = data if isinstance(data, list) else []
    slot0 = arr[0] if arr and isinstance(arr[0], dict) else {}
    nodes = arr[1] if len(arr) > 1 and isinstance(arr[1], list) else []
    items: list[dict[str, Any]] = []
    for node in nodes:
        if not isinstance(node, dict) or not _is_top_level(node):
            continue
        text = node.get("text")
        text = text.strip() if isinstance(text, str) else ""
        if not text:
            continue
        st = node.get("startTime")
        t = _parse_time(st)
        label = _clean_label(text)
        items.append(
            {
                "text": text,
                "label": label,
                "bill": _bill(label),
                "start_time": st if t is not None else None,
                "_t": t,
            }
        )
    reached = sorted((i for i in items if i["_t"] is not None), key=lambda i: i["_t"])
    upcoming = [i for i in items if i["_t"] is None]
    current = reached[-1] if reached else None
    return {
        "title": _slot0_tag(slot0, "TITLE").strip(),
        "location": _slot0_tag(slot0, "LOCATION").strip(),
        "status": parse_status(slot0),
        "current_item": None
        if current is None
        else {k: current[k] for k in ("text", "label", "bill", "start_time")},
        "agenda": [{k: i[k] for k in ("label", "bill", "start_time")} for i in reached + upcoming],
    }


def _extract_js_array(html: str, var_name: str) -> list[Any] | None:
    """The JSON array literal assigned to `var_name`, or None. Same scan as
    the VPS capture's `_extract_js_array`."""
    idx = html.find(var_name)
    if idx == -1:
        return None
    start = html.find("[", idx)
    if start == -1:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(html)):
        ch = html[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                try:
                    out = json.loads(html[start : i + 1])
                except (ValueError, TypeError):
                    return None
                return out if isinstance(out, list) else None
    return None


def pick_live_stream(html: str) -> str | None:
    """The stream the page marks `IsLive: true` (video, enabled, https HLS).
    None when the page lists no live stream: an archive stream is never
    handed out as live."""
    streams = _extract_js_array(html, "availableStreams")
    if not isinstance(streams, list):
        return None
    for s in streams:
        if not isinstance(s, dict) or s.get("IsLive") is not True:
            continue
        if not s.get("Enabled", True) or s.get("AudioOnly", False):
            continue
        url = s.get("Url")
        if isinstance(url, str) and url.startswith("https://") and ".m3u8" in url:
            return url
    return None


def is_non_official(title: str | None) -> bool:
    return bool(_NON_OFFICIAL_RE.search(title or ""))


# ── Cached reads ───────────────────────────────────────────────────────────


@dataclass
class _Status:
    at: float
    parsed: dict[str, Any]


@dataclass
class LiveReader:
    """Process-local cache in front of the SLIQ reads, served
    stale-while-revalidate. One instance per process.

    A request is answered from cache at once; when the cache is past its TTL
    one background refresh runs (never two at a time). Only a request with
    nothing servable waits for that refresh, and for at most COLD_WAIT_S.
    A failed refresh is not retried for FAIL_RETRY_S, so a dead upstream
    costs one timeout per window, not one per request.

    Honesty: a status read more than MAX_AGE_S ago is never served. When no
    meeting has a read that recent, the answer is "unknown" (`ok` False),
    never "nothing live". `as_of` is the time of the oldest read behind the
    answer, not the time of the request.
    """

    links_day: date | None = None
    links_at: float = 0.0
    links_failed_at: float = 0.0
    links: list[VideoLink] = field(default_factory=list)
    status: dict[str, _Status] = field(default_factory=dict)
    # content id -> (checked_at, hls url or None)
    streams: dict[str, tuple[float, str | None]] = field(default_factory=dict)
    failed_at: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    links_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    task: asyncio.Task[None] | None = None

    def _reset_for(self, day: date) -> None:
        if self.links_day != day:
            self.links_day = day
            self.links_at = 0.0
            self.links_failed_at = 0.0
            self.links = []
            self.status.clear()
            self.streams.clear()

    async def _get(self, client: httpx.AsyncClient, url: str) -> httpx.Response:
        resp = await client.get(
            url, headers={"User-Agent": USER_AGENT, "Accept": "application/json,text/html"}
        )
        resp.raise_for_status()
        return resp

    async def video_links(self, day: date) -> tuple[list[VideoLink], bool]:
        """Today's calendar video links, and whether they are known. A failed
        calendar read is not retried for FAIL_RETRY_S."""
        async with self.links_lock:
            self._reset_for(day)
            now = time.monotonic()
            if self.links_at and now - self.links_at < LINKS_TTL_S:
                return self.links, True
            if self.links_failed_at and now - self.links_failed_at < FAIL_RETRY_S:
                return self.links, bool(self.links_at)
            try:
                self.links = await arkleg_html_calendar.discover_video_links(
                    day, timeout=READ_TIMEOUT_S, attempts=1
                )
                self.links_at = now
                self.links_failed_at = 0.0
                return self.links, True
            except Exception:
                logger.warning("live: calendar discovery failed", exc_info=True)
                self.links_failed_at = now
                # Keep serving the last good list for today; none means unknown.
                return self.links, bool(self.links_at)

    def _due(self, skip: set[str]) -> list[VideoLink]:
        """Today's meetings worth polling: not skipped (`skip` holds ArkLeg
        meeting ids) and not already ended or cancelled."""
        return [
            link
            for link in self.links[:MAX_MEETINGS]
            if link.arkleg_meeting_id not in skip
            and not (
                link.sliq_content_id in self.status
                and self.status[link.sliq_content_id].parsed["status"] in _FINAL
            )
        ]

    def _serve(
        self, day: date, skip: set[str]
    ) -> tuple[list[tuple[VideoLink, dict[str, Any]]], bool, float | None]:
        """What the cache can honestly answer now: rows, ok, and the
        monotonic time of the oldest read behind them. Ended and cancelled
        are final and never age out; any other read ages out after
        MAX_AGE_S."""
        if self.links_day != day or not self.links_at:
            return [], False, None
        now = time.monotonic()
        rows: list[tuple[VideoLink, dict[str, Any]]] = []
        open_meetings = 0
        open_reads: list[float] = []
        for link in self.links[:MAX_MEETINGS]:
            if link.arkleg_meeting_id in skip:
                continue
            st = self.status.get(link.sliq_content_id)
            if st is None:
                open_meetings += 1
                continue
            if st.parsed["status"] not in _FINAL:
                open_meetings += 1
                if now - st.at > MAX_AGE_S:
                    continue
                open_reads.append(st.at)
            rows.append((link, st.parsed))
        if open_meetings and not open_reads:
            return [], False, None
        return rows, True, min(open_reads) if open_reads else self.links_at

    def _needs_refresh(self, day: date, skip: set[str]) -> bool:
        if self.links_day != day or not self.links_at:
            return True
        now = time.monotonic()
        if now - self.links_at >= LINKS_TTL_S:
            return True
        return any(
            link.sliq_content_id not in self.status
            or now - self.status[link.sliq_content_id].at >= STATUS_TTL_S
            for link in self._due(skip)
        )

    async def _refresh(self, day: date, skip: set[str]) -> None:
        """Re-read the calendar (when due) and every stale status. Never
        raises; a refresh that read nothing marks `failed_at`."""
        async with self.lock:
            try:
                ok = await self._refresh_locked(day, skip)
            except Exception:
                logger.warning("live: refresh failed", exc_info=True)
                ok = False
            self.failed_at = 0.0 if ok else time.monotonic()

    async def _refresh_locked(self, day: date, skip: set[str]) -> bool:
        _, known = await self.video_links(day)
        if not known:
            return False
        due = self._due(skip)
        now = time.monotonic()
        stale = [
            link
            for link in due
            if link.sliq_content_id not in self.status
            or now - self.status[link.sliq_content_id].at >= STATUS_TTL_S
        ]
        if not stale:
            return True
        failures = 0
        async with httpx.AsyncClient(timeout=READ_TIMEOUT_S) as client:
            results = await asyncio.gather(
                *(self._get(client, get_new_data_url(link.sliq_content_id)) for link in stale),
                return_exceptions=True,
            )
            for link, res in zip(stale, results, strict=True):
                # A failed read keeps the last good one, which ages out of
                # `_serve` after MAX_AGE_S: never read as "not live".
                if isinstance(res, BaseException):
                    failures += 1
                    continue
                try:
                    payload = res.json()
                    parsed = parse_get_new_data(payload)
                    if parsed["status"] != "unknown":
                        reported = payload[0].get("id")
                        if reported is not None and str(reported) != link.sliq_content_id:
                            failures += 1
                            continue
                except ValueError:
                    failures += 1
                    continue
                self.status[link.sliq_content_id] = _Status(now, parsed)
            live = [
                link
                for link in due
                if link.sliq_content_id in self.status
                and self.status[link.sliq_content_id].parsed["status"] == "live"
            ]
            await self._streams_for(client, live)
        if failures == len(stale):
            logger.warning("live: every GetNewData read failed (%d)", failures)
            return False
        return True

    async def read(
        self, day: date, skip: set[str]
    ) -> tuple[list[tuple[VideoLink, dict[str, Any]]], bool]:
        """Refresh now, then answer: (link, parsed status) for each of
        today's linked meetings, and whether the read can be trusted."""
        await self._refresh(day, skip)
        rows, ok, _ = self._serve(day, skip)
        return rows, ok

    async def snapshot(
        self, day: date, skip: set[str]
    ) -> tuple[list[tuple[VideoLink, dict[str, Any]]], bool, float | None]:
        """Answer from cache, refreshing in the background when stale.
        `skip` holds ArkLeg meeting ids not to poll (cancelled, not
        legislative or far off). Returns rows, ok and the monotonic time of
        the oldest read behind them."""
        now = time.monotonic()
        idle = self.task is None or self.task.done()
        backing_off = self.failed_at and now - self.failed_at < FAIL_RETRY_S
        if idle and not backing_off and self._needs_refresh(day, skip):
            self.task = asyncio.create_task(self._refresh(day, skip))
        rows, ok, at = self._serve(day, skip)
        if not ok and self.task is not None and not self.task.done():
            # Nothing servable yet: wait for the read in flight, bounded.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(self.task), COLD_WAIT_S)
            rows, ok, at = self._serve(day, skip)
        return rows, ok, at

    async def _streams_for(self, client: httpx.AsyncClient, live: list[VideoLink]) -> None:
        """Re-resolve live URLs and retry missing streams every five minutes."""
        now = time.monotonic()
        want = [
            link
            for link in live
            if link.sliq_content_id not in self.streams
            or now - self.streams[link.sliq_content_id][0] >= STREAM_RETRY_S
        ]
        if not want:
            return
        pages = await asyncio.gather(
            *(self._get(client, link.page_url) for link in want), return_exceptions=True
        )
        for link, page in zip(want, pages, strict=True):
            if isinstance(page, BaseException) and link.sliq_content_id in self.streams:
                continue
            url = None if isinstance(page, BaseException) else pick_live_stream(page.text)
            self.streams[link.sliq_content_id] = (now, url)

    def stream_url(self, content_id: str) -> str | None:
        hit = self.streams.get(content_id)
        return hit[1] if hit else None


reader = LiveReader()


def today_ar() -> date:
    return datetime.now(AR_TZ).date()
