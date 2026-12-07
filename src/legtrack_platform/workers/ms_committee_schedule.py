"""Scrape the Mississippi committee meeting schedule into `scheduled_meetings`.

MS publishes a committee meeting schedule per chamber — committee + date +
time + room — live even during the interim:

  - House:  https://billstatus.ls.state.ms.us/htms/h_sched.htm  (Bootstrap HTML
            grid: `<p class="fw-bold">DATE</p>` headers, then `.row`s of
            time / room / committee-name cells)
  - Senate: https://billstatus.ls.state.ms.us/htms/s_sched.htm  (a `<PRE>` text
            block: a DATE line, then `TIME  ROOM  description` lines)

MS does NOT publish per-meeting bill dockets, so these rows carry NO bills —
the committee bill-load is a separate, session-gated feature. `committee_id`
stays NULL (visible-unlinked, never silent) until MS committees exist; the
committee/meeting name rides in `description`, the same convention as
`ms_media_meetings`.

Reconciliation: schedule-derived rows use a synthetic `msched:<hash>`
`arkleg_meeting_id` so they never collide with media-derived MS rows (which key
on the media external id). Each sync DELETEs the future `msched:` rows and
re-INSERTs the current scrape, so removals / WNM / time changes converge — the
same cumulative-snapshot reasoning as AR's `committee_agendas` DELETE+INSERT.

Runs inside the MS ingester poll loop (same kill-switch); failure-isolated.
"""

from __future__ import annotations

import hashlib
import html as html_lib
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup, Tag
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..db import session_scope
from ..models import ScheduledMeeting

logger = logging.getLogger(__name__)

_MS_TZ = ZoneInfo("America/Chicago")
_HOUSE_URL = "https://billstatus.ls.state.ms.us/htms/h_sched.htm"
_SENATE_URL = "https://billstatus.ls.state.ms.us/htms/s_sched.htm"
_HTTP_TIMEOUT = 30.0
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_MONTHS = {
    m.lower(): i
    for i, m in enumerate(
        [
            "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November", "December",
        ],
        start=1,
    )
}
# "WEDNESDAY, JUNE 03, 2026" / "TUESDAY, June 9, 2026" (case-insensitive month).
_DATE_RE = re.compile(r"^[A-Za-z]+,\s+([A-Za-z]+)\s+(\d{1,2}),\s+(\d{4})\s*$")
# "1:00 PM" (House) / "08:00A" (Senate). The meridian may be a bare "A"/"P".
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})\s*([AP])\.?M?\.?$", re.IGNORECASE)


@dataclass(frozen=True)
class ScheduleEntry:
    chamber: str  # 'H' | 'S'
    meeting_dt: datetime
    room: str | None
    name: str  # committee name (House) or schedule description (Senate)
    note: str | None  # secondary line (e.g. a joint-hearing title), House only


def _parse_date(line: str) -> tuple[int, int, int] | None:
    m = _DATE_RE.match(line.strip())
    if not m:
        return None
    mon = _MONTHS.get(m.group(1).lower())
    if not mon:
        return None
    return (int(m.group(3)), mon, int(m.group(2)))  # (year, month, day)


def _parse_time(s: str) -> tuple[int, int] | None:
    m = _TIME_RE.match(s.strip())
    if not m:
        return None
    hour = int(m.group(1)) % 12
    if m.group(3).upper() == "P":
        hour += 12
    minute = int(m.group(2))
    if hour > 23 or minute > 59:
        return None
    return (hour, minute)


def _mk_dt(ymd: tuple[int, int, int], hm: tuple[int, int]) -> datetime:
    y, mo, d = ymd
    h, mi = hm
    return datetime(y, mo, d, h, mi, tzinfo=_MS_TZ)


# ── Parsers (pure; tested against saved fixtures) ──────────────────────────────


def parse_house_schedule(html: str) -> list[ScheduleEntry]:
    """House schedule: Bootstrap grid. Date headers are `<p class="fw-bold">`
    DIRECT children of `.container`; meeting rows are `<div class="row">` with
    time / room `.col`s and a `.col-6` committee block."""
    soup = BeautifulSoup(html, "html.parser")
    container = soup.find("div", class_="container") or soup
    entries: list[ScheduleEntry] = []
    cur: tuple[int, int, int] | None = None
    for el in container.children:
        if not isinstance(el, Tag):
            continue
        classes = el.get("class") or []
        if el.name == "p" and "fw-bold" in classes:
            cur = _parse_date(el.get_text())
        elif el.name == "div" and "row" in classes and cur is not None:
            entry = _house_row_to_entry(el, cur)
            if entry is not None:
                entries.append(entry)
    return entries


def _house_row_to_entry(row: Tag, cur: tuple[int, int, int]) -> ScheduleEntry | None:
    cols = row.find_all("div", class_="col", recursive=False)
    if len(cols) < 2:
        return None
    hm = _parse_time(cols[0].get_text(strip=True))
    if hm is None:  # header label row ("Time"), or WNM / TBA / BC — no real time
        return None
    room = cols[1].get_text(strip=True) or None
    block = row.find("div", class_="col-6", recursive=False)
    if block is None:
        return None
    lines = [
        p.get_text(strip=True)
        for p in block.find_all("p")
        if not p.has_attr("hidden") and p.get_text(strip=True)
    ]
    if not lines:
        return None
    note = " · ".join(lines[1:]) if len(lines) > 1 else None
    return ScheduleEntry("H", _mk_dt(cur, hm), room, lines[0], note)


def parse_senate_schedule(html: str) -> list[ScheduleEntry]:
    """Senate schedule: a `<PRE>` text block. Title lines are centered (leading
    whitespace); a DATE line and `TIME  ROOM  description` lines are
    left-aligned. Stop at the legend separator."""
    m = re.search(r"<pre>(.*?)</pre>", html, re.IGNORECASE | re.DOTALL)
    if not m:
        return []
    text = html_lib.unescape(m.group(1))
    entries: list[ScheduleEntry] = []
    cur: tuple[int, int, int] | None = None
    for raw in text.split("\n"):
        if not raw.strip():
            continue
        stripped = raw.strip()
        if stripped.startswith("___") or stripped.upper().startswith("LEGEND"):
            break
        if raw[:1].isspace():  # centered title lines
            continue
        ymd = _parse_date(stripped)
        if ymd is not None:
            cur = ymd
            continue
        if cur is None:
            continue
        parts = stripped.split(None, 2)
        hm = _parse_time(parts[0]) if parts else None
        if hm is None:
            continue
        room = parts[1] if len(parts) > 1 else None
        desc = parts[2].strip() if len(parts) > 2 else ""
        entries.append(ScheduleEntry("S", _mk_dt(cur, hm), room, desc or "Committee meeting", None))
    return entries


# ── Sync ───────────────────────────────────────────────────────────────────────


def is_schedule_noise(name: str) -> bool:
    """True for schedule rows that aren't committee meetings — room bookings
    ('Reserved all day for…', 'Reserved for Stennis Institute…'). Conservative:
    only the explicit 'Reserved' booking prefix, so real committee meetings
    (including organizational/select committees) are always kept."""
    return name.strip().lower().startswith("reserved")


def _meeting_key(entry: ScheduleEntry) -> str:
    """Stable synthetic id (≤32 chars) for a schedule-derived meeting."""
    digest = hashlib.sha1(
        f"{entry.chamber}|{entry.meeting_dt.isoformat()}|{entry.name}".encode()
    ).hexdigest()[:16]
    return f"msched:{digest}"  # 7 + 16 = 23 chars


def entry_to_row(entry: ScheduleEntry) -> dict[str, object]:
    description = entry.name if not entry.note else f"{entry.name} — {entry.note}"
    return {
        "jurisdiction": "MS",
        "arkleg_meeting_id": _meeting_key(entry),
        "committee_id": None,
        "meeting_date": entry.meeting_dt,
        "location": (entry.room or None) and entry.room[:256],
        "description": description,
        "is_legislative": True,
    }


async def _fetch(client: httpx.AsyncClient, url: str) -> str:
    resp = await client.get(url)
    resp.raise_for_status()
    return resp.text


async def sync_ms_committee_schedule() -> dict[str, int]:
    """One full sync pass. Returns counters (for logs/tests)."""
    counters = {"house": 0, "senate": 0, "upserted": 0, "skipped": 0}
    # Certificate and hostname checks stay on: these responses replace stored
    # schedule rows. The host now serves its full chain (GlobalSign OV, checked
    # 2026-11-23), so the default trust store verifies it. If it ever drops the
    # intermediate again, add that CA to a bundle here; never turn checks off.
    # A failed check raises before the DELETE below, so the last good schedule stays.
    async with httpx.AsyncClient(
        timeout=_HTTP_TIMEOUT, headers={"User-Agent": _USER_AGENT}
    ) as client:
        house = parse_house_schedule(await _fetch(client, _HOUSE_URL))
        senate = parse_senate_schedule(await _fetch(client, _SENATE_URL))

    counters["house"] = len(house)
    counters["senate"] = len(senate)

    # Drop room bookings (not committee meetings), then dedup on the synthetic
    # key (a committee can't meet twice at the same minute under the same name).
    rows: dict[str, dict[str, object]] = {}
    for entry in (*house, *senate):
        if is_schedule_noise(entry.name):
            counters["skipped"] = counters.get("skipped", 0) + 1
            continue
        row = entry_to_row(entry)
        rows[str(row["arkleg_meeting_id"])] = row

    async with session_scope() as db:
        # Refresh future schedule-derived rows so removals / WNM / time changes
        # converge. Scoped to msched: keys + future dates — media-derived MS
        # rows (recorded hearings) and past schedule rows are left untouched.
        await db.execute(
            sql_text(
                "DELETE FROM scheduled_meetings "
                "WHERE jurisdiction = 'MS' "
                "AND arkleg_meeting_id LIKE 'msched:%' "
                "AND meeting_date >= now() - interval '1 day'"
            )
        )
        for row in rows.values():
            await db.execute(
                pg_insert(ScheduledMeeting.__table__)
                .values(**row)
                .on_conflict_do_update(
                    index_elements=["jurisdiction", "arkleg_meeting_id"],
                    set_={
                        "meeting_date": row["meeting_date"],
                        "location": row["location"],
                        "description": row["description"],
                    },
                )
            )
        counters["upserted"] = len(rows)

    return counters


async def sync_ms_committee_schedule_safe() -> None:
    """Failure-isolated entry point for the MS ingester poll loop."""
    try:
        counters = await sync_ms_committee_schedule()
        logger.info(
            "ms committee schedule: %d house + %d senate -> %d meetings upserted "
            "(%d room bookings skipped)",
            counters["house"],
            counters["senate"],
            counters["upserted"],
            counters["skipped"],
        )
    except Exception:
        logger.exception("ms committee schedule sync failed (dataset poll unaffected)")
