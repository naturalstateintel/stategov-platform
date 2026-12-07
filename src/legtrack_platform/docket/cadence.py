"""When the job queue checks a source again (master plan 2.4, statewide WS4).

The cadence table from the plan, as one pure function of stored facts:

| Source state | Check |
|---|---|
| Upcoming meeting, from 7 days out | 08:00, 12:00 and 17:00 Central |
| Discovery (list pages, APIs, RSS) | Daily |
| Minutes watch | Every 2 days, from day 7 to day 90 after a meeting |
| Settled bodies (nothing new expected) | Every 6 days (the plan says monthly; see below) |
| Platform folder discovery (Thrillshare) | Weekly |

Every due time counts from the last finished check, so a restart or a deploy
never moves one earlier. A source never checked is due at once.

Settled bodies: the plan's monthly check would turn every settled body dark,
because the freshness ledger (``ledger.DARK_AFTER``, docs/docket-health.md)
calls a crawled body dark after 7 days without a finished check. Until that
rule changes, settled means a day short of dark.

Today's collectors check a whole body in one step, with every source of the
body. A step's roles are the union of its sources' roles, so a step with an
agenda source is on discovery (daily) at least, and on the three daily
slots while a meeting is 7 days out or closer. The minutes watch and the
platform folder class apply once WS7 adapters check sources one by one.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from . import ledger
from .parsing import CHICAGO

UPCOMING_SLOTS = (time(8), time(12), time(17))
UPCOMING_WINDOW = timedelta(days=7)
# A slot check never follows the last check by less than this.
SLOT_MIN_GAP = timedelta(hours=2)
DISCOVERY_EVERY = timedelta(days=1)
MINUTES_WATCH_EVERY = timedelta(days=2)
MINUTES_WATCH_FROM, MINUTES_WATCH_UNTIL = timedelta(days=7), timedelta(days=90)
# A body is settled when it has held no meeting for this long and none is posted.
SETTLED_AFTER = timedelta(days=180)
SETTLED_EVERY = min(timedelta(days=30), ledger.DARK_AFTER - timedelta(days=1))
PLATFORM_FOLDERS_EVERY = timedelta(days=7)

# Jobs that are not a body's sources.
BOUNDARIES_EVERY = timedelta(days=7)  # plan 4.1: weekly AGIO change check
PHOTOS_EVERY = timedelta(days=1)  # photos.RECHECK_EVERY
SUMMARIES_EVERY = timedelta(hours=6)  # the serial loop's interval
# After a check stores something new, summaries run this soon.
SUMMARIES_AFTER_CHANGE = timedelta(minutes=5)

# Roles whose pages list what is coming (and so are read on discovery).
LISTING_ROLES = frozenset({"agenda", "packet", "roster", "video", "participation", "votes"})
# Roles that announce an upcoming meeting.
UPCOMING_ROLES = frozenset({"agenda", "packet"})
# Roles that only arrive after a meeting.
AFTER_ROLES = frozenset({"minutes", "journal"})

CLASSES = ("upcoming_meeting", "discovery", "minutes_watch", "settled", "platform_folders")


@dataclass(frozen=True)
class BodyFacts:
    """What the database knows about a body's meetings, on ``today``."""

    # Earliest meeting on or after today that is not cancelled.
    next_meeting: date | None = None
    # Latest meeting before today.
    last_meeting: date | None = None
    # A meeting held 7 to 90 days ago with no minutes stored yet.
    awaiting_minutes: bool = False


def next_slot(after: datetime) -> datetime:
    """The first upcoming-meeting slot (Central time) at or after ``after``."""
    local = after.astimezone(CHICAGO)
    day = local.date()
    while True:
        for t in UPCOMING_SLOTS:
            slot = datetime.combine(day, t, tzinfo=CHICAGO)
            if slot >= local:
                return slot.astimezone(after.tzinfo)
        day += timedelta(days=1)


def settled(today: date, facts: BodyFacts) -> bool:
    if facts.next_meeting is not None or facts.awaiting_minutes:
        return False
    return facts.last_meeting is None or today - facts.last_meeting > SETTLED_AFTER


def next_check(
    last: datetime | None,
    now: datetime,
    facts: BodyFacts,
    roles: Iterable[str],
    *,
    platform_folders: bool = False,
) -> tuple[datetime, str]:
    """(due time, cadence class) of a source's next check.

    ``last`` is the last finished check (None: never checked, due now). The
    earliest time any of the source's classes asks for wins.
    """
    roles = frozenset(roles)
    today = now.astimezone(CHICAGO).date()
    if platform_folders:
        return (now if last is None else last + PLATFORM_FOLDERS_EVERY), "platform_folders"
    options: list[tuple[datetime, str]] = []
    is_settled = settled(today, facts)
    if (
        roles & UPCOMING_ROLES
        and facts.next_meeting is not None
        and facts.next_meeting - today <= UPCOMING_WINDOW
    ):
        options.append(
            (now if last is None else next_slot(last + SLOT_MIN_GAP), "upcoming_meeting")
        )
    if roles & LISTING_ROLES and not is_settled:
        options.append((now if last is None else last + DISCOVERY_EVERY, "discovery"))
    if roles & AFTER_ROLES and facts.awaiting_minutes:
        options.append((now if last is None else last + MINUTES_WATCH_EVERY, "minutes_watch"))
    if not options:
        options.append((now if last is None else last + SETTLED_EVERY, "settled"))
    return min(options, key=lambda o: (o[0], CLASSES.index(o[1])))


def every(last: datetime | None, now: datetime, interval: timedelta) -> datetime:
    """A fixed-interval job's next due time (never run: due now)."""
    return now if last is None else last + interval
