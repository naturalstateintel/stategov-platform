"""The freshness ledger: the ONE definition of stale and dark for every body.

Written out in plain words in ``docs/docket-health.md`` (definition v1). The
health endpoint, the ops board and later the app's coverage states all read
``body_state``; nothing else may define its own stale or dark rule (master plan
critic finding 12). Change the rule here and in that doc together, and bump
``DEFINITION``.

A body is fed by up to two feeds:

- **crawl**: we fetch its documents from a website or platform;
- **records**: a clerk sends them to us under a records request (WS9).

Each feed is judged on its own evidence. The body is ``fresh`` when any feed
is fresh, ``dark`` when its crawl feed has not been reached for 7 days and no
feed is fresh, and ``stale`` otherwise. A body with no feed at all is
``not_collected``: nothing was promised, so it is neither stale nor dark. A
human ``coverage_override`` (reason plus expiry date) wins while it lasts.

Every input is measured from stored data. When an input is unknown the rule
falls back to the written floor, never to a guess.
"""

from __future__ import annotations

import statistics
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from itertools import pairwise

DEFINITION = "docket-health v1 (docs/docket-health.md)"

# Dark: no finished check of the crawl feed for this long.
DARK_AFTER = timedelta(days=7)
# Stale floor in days, by body kind. The plan's numbers for a body that meets
# monthly: 60 days for a school board, 90 for a city, county or anything else.
STALE_FLOOR_DAYS = {"school_board": 60}
DEFAULT_STALE_FLOOR_DAYS = 90
# The window stretches to twice the body's own measured meeting interval.
INTERVAL_FACTOR = 2
INTERVAL_SAMPLES = 12  # latest held meetings used to measure the interval
MIN_INTERVAL_MEETINGS = 3  # fewer than this and the interval is unknown
# Records feed: the request cadence (30 days for Tier A, 91 for Tier B) plus
# this much time for the clerk to answer and for us to file the records.
RECORDS_GRACE_DAYS = 30
# A job is late once its next run is this far overdue.
HEARTBEAT_GRACE = timedelta(hours=2)

# check_status values that mean a check finished (some or all sources answered).
CHECK_SUCCESS = ("ok", "partial")

STATES = ("fresh", "stale", "dark", "checking", "not_collected")


@dataclass
class RecordsFeed:
    """A body's records-request feed, from the records desk tables (WS9)."""

    # Days between standing requests: 30 (Tier A), 91 (Tier B), None (Tier C,
    # on demand, never stale on schedule).
    cadence_days: int | None
    # Last day covered by the records we hold.
    covering_through: date | None
    last_request_sent_at: datetime | None = None
    # Due date of the latest request (3 working days after it was sent).
    response_due_on: date | None = None
    last_response_at: datetime | None = None


@dataclass
class BodyInputs:
    slug: str
    level: str
    kind: str
    # Crawl feed. checked_at is None when no collector has ever checked the body.
    checked_at: datetime | None = None
    check_status: str | None = None
    last_success_at: datetime | None = None
    created_at: datetime | None = None
    # Newest time a document of the body's meetings was first seen or changed.
    last_new_doc_at: datetime | None = None
    # Dates of held (past, not cancelled) meetings on file.
    meeting_dates: list[date] = field(default_factory=list)
    records: RecordsFeed | None = None
    # {state, reason, expires_on (ISO date)}; ignored without a future expiry.
    override: dict | None = None


@dataclass
class BodyState:
    slug: str
    level: str
    kind: str
    state: str
    reason: str
    crawl: str | None
    records: str | None
    window_days: int | None
    interval_days: int | None
    last_success_at: datetime | None
    last_new_doc_at: datetime | None
    overridden: bool = False

    def as_dict(self) -> dict:
        d = asdict(self)
        for k in ("last_success_at", "last_new_doc_at"):
            d[k] = d[k].isoformat() if d[k] else None
        return d


def meeting_interval_days(dates: list[date]) -> int | None:
    """Median gap in days between the latest held meetings, or None when fewer
    than ``MIN_INTERVAL_MEETINGS`` distinct meeting dates are on file."""
    days = sorted(set(dates))[-INTERVAL_SAMPLES:]
    if len(days) < MIN_INTERVAL_MEETINGS:
        return None
    gaps = [(b - a).days for a, b in pairwise(days)]
    return int(statistics.median_low(gaps))


def stale_window_days(kind: str, interval_days: int | None) -> int:
    floor = STALE_FLOOR_DAYS.get(kind, DEFAULT_STALE_FLOOR_DAYS)
    if interval_days is None:
        return floor
    return max(floor, INTERVAL_FACTOR * interval_days)


def last_success(b: BodyInputs) -> datetime | None:
    """The last finished check. Rows written before the column existed carry it
    only in check_status, which describes the check at checked_at."""
    if b.last_success_at is not None:
        return b.last_success_at
    if b.check_status in CHECK_SUCCESS:
        return b.checked_at
    return None


def crawl_state(b: BodyInputs, now: datetime, window_days: int) -> tuple[str | None, str]:
    if b.checked_at is None:
        return None, "No collector checks this body."
    ok_at = last_success(b)
    if ok_at is None:
        since = b.created_at or b.checked_at
        if now - since > DARK_AFTER:
            return "dark", "No check of its sources has ever finished."
        return "checking", "Its first checks have not finished yet."
    if now - ok_at > DARK_AFTER:
        return "dark", f"No check of its sources has finished for {(now - ok_at).days} days."
    if b.last_new_doc_at is None:
        return "stale", "Its sources answer, but no meeting document is on file."
    age = (now - b.last_new_doc_at).days
    if age > window_days:
        return "stale", f"Nothing new for {age} days (window {window_days})."
    return "fresh", f"New documents {age} days ago (window {window_days})."


def records_state(r: RecordsFeed | None, today: date) -> tuple[str | None, str]:
    """Records-fed bodies are judged on what the records cover and on the open
    request's due date, never on when a document last arrived."""
    if r is None:
        return None, ""
    open_request = r.last_request_sent_at is not None and (
        r.last_response_at is None or r.last_response_at < r.last_request_sent_at
    )
    waiting = open_request and r.response_due_on is not None and r.response_due_on >= today
    overdue = open_request and r.response_due_on is not None and r.response_due_on < today
    if r.cadence_days is None:
        # Tier C: asked on demand. Stale only while a request is past due.
        if overdue:
            return "stale", f"Records request past due since {r.response_due_on.isoformat()}."
        return "fresh", "Records are requested on demand."
    limit = r.cadence_days + RECORDS_GRACE_DAYS
    if r.covering_through is not None and (today - r.covering_through).days <= limit:
        return "fresh", f"Records cover through {r.covering_through.isoformat()}."
    if waiting:
        return "fresh", f"Records request due {r.response_due_on.isoformat()}."
    through = r.covering_through.isoformat() if r.covering_through else "nothing yet"
    if overdue:
        return "stale", (
            f"Records cover {through}; the request was due {r.response_due_on.isoformat()}."
        )
    return "stale", f"Records cover {through} and no request is waiting."


def _override(b: BodyInputs, today: date) -> tuple[str, str] | None:
    o = b.override or {}
    try:
        expires = date.fromisoformat(str(o.get("expires_on")))
    except ValueError:
        return None
    if expires < today or o.get("state") not in STATES or not o.get("reason"):
        return None
    return str(o["state"]), f"Set by hand until {expires.isoformat()}: {o['reason']}"


def body_state(b: BodyInputs, now: datetime, today: date | None = None) -> BodyState:
    """The one ledger state for a body at ``now`` (``today`` is the local date)."""
    today = today or now.date()
    interval = meeting_interval_days([d for d in b.meeting_dates if d <= today])
    window = stale_window_days(b.kind, interval)
    crawl, crawl_why = crawl_state(b, now, window)
    recs, recs_why = records_state(b.records, today)

    def out(state: str, reason: str, overridden: bool = False) -> BodyState:
        return BodyState(
            slug=b.slug,
            level=b.level,
            kind=b.kind,
            state=state,
            reason=reason,
            crawl=crawl,
            records=recs,
            window_days=window if crawl is not None else None,
            interval_days=interval,
            last_success_at=last_success(b),
            last_new_doc_at=b.last_new_doc_at,
            overridden=overridden,
        )

    manual = _override(b, today)
    if manual:
        return out(manual[0], manual[1], overridden=True)
    if crawl is None and recs is None:
        return out("not_collected", crawl_why)
    if recs == "fresh":
        return out("fresh", recs_why)
    if crawl == "fresh":
        return out("fresh", crawl_why)
    if crawl == "dark":
        return out("dark", crawl_why)
    if crawl == "checking" and recs is None:
        return out("checking", crawl_why)
    return out("stale", recs_why if recs == "stale" else crawl_why)


def tally(states: list[BodyState]) -> dict:
    """Counts by state, the tracked base and the two shares the board alarms on."""
    counts = {s: 0 for s in STATES}
    for s in states:
        counts[s.state] = counts.get(s.state, 0) + 1
    tracked = len(states) - counts["not_collected"]

    def pct(n: int) -> float:
        return round(100.0 * n / tracked, 1) if tracked else 0.0

    return {
        "total": len(states),
        "tracked": tracked,
        **counts,
        "overridden": sum(1 for s in states if s.overridden),
        "stale_pct": pct(counts["stale"]),
        "dark_pct": pct(counts["dark"]),
    }


# The board alarms on totals, never on one body (L07): a share of the tracked
# bodies AND at least this many bodies.
STALE_ALARM_PCT = 10.0
DARK_ALARM_PCT = 5.0
ALARM_MIN_BODIES = 2


def stale_alarm(t: dict) -> bool:
    return t["stale"] >= ALARM_MIN_BODIES and t["stale_pct"] >= STALE_ALARM_PCT


def dark_alarm(t: dict) -> bool:
    return t["dark"] >= ALARM_MIN_BODIES and t["dark_pct"] >= DARK_ALARM_PCT
