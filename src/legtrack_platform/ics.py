"""iCalendar (RFC 5545) in both directions for the reader's calendar.

Writing: the subscribe feed is plain text we build ourselves, because every
field it carries is ours and the rules are short: escape TEXT values, fold
lines at 75 octets, CRLF line ends.

Reading: a reader's Outlook or Google calendar is parsed with `icalendar` and
expanded with `recurring-ical-events` (RRULE, RDATE, EXDATE and RECURRENCE-ID
overrides), the maintained pair for this; hand-rolling recurrence is where
calendar bugs live.
"""

from __future__ import annotations

import contextlib
import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

AR_TZ = ZoneInfo("America/Chicago")
PRODID = "-//StateGov//Calendar//EN"
CALENDAR_NAME = "StateGov"

# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

_EM_DASH = "\u2014"
_EN_DASH = "\u2013"


def undash(value: str) -> str:
    """House rule: no em or en dashes in anything we publish."""
    return value.replace(_EM_DASH, ", ").replace(_EN_DASH, "-")


def escape_text(value: str) -> str:
    """RFC 5545 section 3.3.11 TEXT escaping."""
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\n", "\\n")
    )


def fold(line: str) -> str:
    """Fold one content line at 75 octets (section 3.1), never inside a
    UTF-8 sequence. Continuation lines start with one space."""
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    parts: list[str] = []
    limit = 75
    start = 0
    while start < len(raw):
        end = min(start + limit, len(raw))
        # Back off to a character boundary (UTF-8 continuation bytes are 10xxxxxx).
        while end < len(raw) and (raw[end] & 0xC0) == 0x80:
            end -= 1
        parts.append(raw[start:end].decode("utf-8"))
        start = end
        limit = 74  # the leading space takes one octet
    return "\r\n ".join(parts)


def fmt_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def fmt_date(d: date) -> str:
    return d.strftime("%Y%m%d")


@dataclass
class FeedEvent:
    uid: str
    summary: str
    dtstamp: datetime
    # A timed start (aware) or, when the time is not posted, a date.
    start: datetime | date
    end: datetime | None = None
    location: str | None = None
    description: str | None = None
    url: str | None = None
    cancelled: bool = False
    last_modified: datetime | None = None
    sequence: int | None = None


def _prop(name: str, value: str) -> str:
    return fold(f"{name}:{value}")


def render_calendar(events: list[FeedEvent]) -> str:
    lines = [
        "BEGIN:VCALENDAR",
        f"PRODID:{PRODID}",
        "VERSION:2.0",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        _prop("X-WR-CALNAME", escape_text(CALENDAR_NAME)),
        "X-WR-TIMEZONE:America/Chicago",
        "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
        "X-PUBLISHED-TTL:PT1H",
    ]
    for ev in events:
        lines.append("BEGIN:VEVENT")
        lines.append(_prop("UID", ev.uid))
        lines.append(f"DTSTAMP:{fmt_utc(ev.dtstamp)}")
        if ev.last_modified is not None:
            lines.append(f"LAST-MODIFIED:{fmt_utc(ev.last_modified)}")
        if ev.sequence is not None:
            lines.append(f"SEQUENCE:{max(0, int(ev.sequence))}")
        if isinstance(ev.start, datetime):
            lines.append(f"DTSTART:{fmt_utc(ev.start)}")
            if ev.end is not None:
                lines.append(f"DTEND:{fmt_utc(ev.end)}")
        else:
            lines.append(f"DTSTART;VALUE=DATE:{fmt_date(ev.start)}")
        lines.append(_prop("SUMMARY", escape_text(undash(ev.summary))))
        if ev.location:
            lines.append(_prop("LOCATION", escape_text(undash(ev.location))))
        if ev.description:
            lines.append(_prop("DESCRIPTION", escape_text(undash(ev.description))))
        if ev.url:
            lines.append(_prop("URL;VALUE=URI", ev.url))
        if ev.cancelled:
            lines.append("STATUS:CANCELLED")
            lines.append("TRANSP:TRANSPARENT")
        else:
            lines.append("STATUS:CONFIRMED")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


# ---------------------------------------------------------------------------
# Meeting titles (ArkLeg posts most of them in capitals)
# ---------------------------------------------------------------------------

# Same lists the StateGov One data build uses, so titles read alike everywhere.
_ACRONYMS = {
    "ALC", "JBC", "PEER", "JPR", "MAC", "OSC", "BLR", "DHS", "ADE", "ARPA",
    "II", "III", "IV", "CAR", "ATRS", "UAMS",
}
_SMALL = {"and", "of", "the", "on", "for", "to", "in", "&"}


def tidy_title(raw: str) -> str:
    """'ALC - JBC BUDGET HEARINGS' -> 'ALC-JBC Budget Hearings';
    'JUDICIARY COMMITTEE - SENATE' -> 'Judiciary Committee, Senate'.
    Only casing and separators change; a title already in mixed case keeps
    its casing."""
    t = re.sub(r"\s+", " ", undash(raw or "").strip())
    if not t:
        return t
    t = re.sub(r"\bALC\s*-\s*JBC\b", "ALC-JBC", t)
    t = re.sub(r"\s+-\s*|\s*-\s+", ", ", t)
    if any(c.islower() for c in t):
        return t
    words = []
    for i, w in enumerate(t.split(" ")):
        core = w.strip(",()")
        if core.upper() in _ACRONYMS or (
            "-" in core and all(p.upper() in _ACRONYMS for p in core.split("-"))
        ):
            words.append(w)
        elif i and core.lower() in _SMALL:
            words.append(w.lower())
        elif w[:1] == "(":
            words.append(w[:2].upper() + w[2:].lower())
        else:
            words.append(w[:1].upper() + w[1:].lower())
    return " ".join(words)


def measure_label(measure: str) -> str:
    """'HB1234' -> 'HB 1234'."""
    m = re.fullmatch(r"([A-Za-z]+)\s*(\d+)", measure.strip())
    return f"{m.group(1).upper()} {m.group(2)}" if m else measure.strip()


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


class NotACalendarError(Exception):
    pass


class CalendarTooBusyError(NotACalendarError):
    """Its repeating events would expand past the budget for one read."""


def looks_like_calendar(body: bytes) -> bool:
    head = body[:4096].lstrip(b"\xef\xbb\xbf \t\r\n").upper()
    return head.startswith(b"BEGIN:VCALENDAR")


@dataclass
class ExternalEvent:
    id: str
    title: str | None
    start: str
    end: str | None
    all_day: bool
    location: str | None


def _as_local(value: datetime) -> datetime:
    # A floating time (no zone) is read as Arkansas time.
    if value.tzinfo is None:
        return value.replace(tzinfo=AR_TZ)
    return value.astimezone(AR_TZ)


def _text(component, name: str) -> str | None:
    v = component.get(name)
    if v is None:
        return None
    s = str(v).strip()
    return undash(s) or None


MAX_EXTERNAL_EVENTS = 1000
# recurring-ical-events (and the dateutil rrule under it) builds every
# occurrence in the range as a list, walking each rule from its DTSTART. A
# calendar is untrusted input: one FREQ=SECONDLY line is millions of objects.
# So each series is bounded from its rule alone, before anything expands:
# occurrences inside the range, and steps walked from DTSTART to the range end.
MAX_EXPANDED = 10 * MAX_EXTERNAL_EVENTS
MAX_RRULE_STEPS = 2_000_000

_FREQ_SECONDS = {
    "SECONDLY": 1,
    "MINUTELY": 60,
    "HOURLY": 3600,
    "DAILY": 86400,
    "WEEKLY": 7 * 86400,
    "MONTHLY": 28 * 86400,
    "YEARLY": 365 * 86400,
}
# BY parts that can put more than one occurrence in one FREQ period, with the
# finest spacing those occurrences can have.
_BY_SECONDS = {
    "BYSECOND": 1,
    "BYMINUTE": 60,
    "BYHOUR": 3600,
    "BYDAY": 86400,
    "BYMONTHDAY": 86400,
    "BYYEARDAY": 86400,
    "BYWEEKNO": 86400,
    "BYMONTH": 28 * 86400,
}


def _aware(v, fallback: datetime) -> datetime:
    if isinstance(v, datetime):
        return v if v.tzinfo is not None else v.replace(tzinfo=AR_TZ)
    if isinstance(v, date):
        return datetime.combine(v, time.min, tzinfo=AR_TZ)
    return fallback


def _rule_cost(rule, dtstart: datetime, start: datetime, stop: datetime) -> tuple[int, int]:
    """Upper bounds for one RRULE: (occurrences in [start, stop), steps walked)."""
    freq = str((rule.get("FREQ") or ["DAILY"])[0]).upper()
    try:
        interval = max(int((rule.get("INTERVAL") or [1])[0]), 1)
    except (TypeError, ValueError):
        interval = 1
    spacing = _FREQ_SECONDS.get(freq, 1) * interval
    for part, secs in _BY_SECONDS.items():
        if rule.get(part) and secs < spacing:
            spacing = secs
    end = stop
    until = rule.get("UNTIL")
    if until:
        end = min(end, _aware(until[0], stop))
    count = None
    with contextlib.suppress(TypeError, ValueError):
        count = int((rule.get("COUNT") or [None])[0])
    walked = max((end - dtstart).total_seconds(), 0) // spacing + 1
    inside = max((end - max(start, dtstart)).total_seconds(), 0) // spacing + 1
    if count is not None:
        walked, inside = min(walked, count), min(inside, count)
    return int(inside), int(walked)


def _check_budget(cal, start: datetime, stop: datetime) -> None:
    """Raise CalendarTooBusyError before expansion if the repeating events
    could build more than MAX_EXPANDED occurrences or walk more than
    MAX_RRULE_STEPS rule steps. The bounds are generous: real calendars sit far
    below them."""
    inside = walked = 0
    for ev in cal.walk("VEVENT"):
        rules = ev.get("RRULE")
        rdates = ev.get("RDATE")
        if rules is None and rdates is None:
            continue
        dts = ev.get("DTSTART")
        dtstart = _aware(dts.dt if dts is not None else None, start)
        for rule in rules if isinstance(rules, list) else [rules] if rules is not None else []:
            i, w = _rule_cost(rule, dtstart, start, stop)
            inside += i
            walked += w
        for group in rdates if isinstance(rdates, list) else [rdates] if rdates is not None else []:
            n = len(getattr(group, "dts", None) or [])
            inside += n
            walked += n
        if inside > MAX_EXPANDED or walked > MAX_RRULE_STEPS:
            raise CalendarTooBusyError


def expand_events(body: bytes, first: date, last: date) -> list[ExternalEvent]:
    """Events overlapping [first, last] (whole days, Arkansas time), with
    recurring series expanded. Raises NotACalendarError when it cannot be read."""
    import icalendar
    import recurring_ical_events

    if not looks_like_calendar(body):
        raise NotACalendarError
    try:
        cal = icalendar.Calendar.from_ical(body)
        start = datetime.combine(first, time.min, tzinfo=AR_TZ)
        stop = datetime.combine(last + timedelta(days=1), time.min, tzinfo=AR_TZ)
        _check_budget(cal, start, stop)
        occurrences = recurring_ical_events.of(cal).between(start, stop)
    except CalendarTooBusyError:
        raise
    except Exception as exc:  # malformed input of any shape
        raise NotACalendarError from exc

    out: list[ExternalEvent] = []
    for ev in occurrences:
        dtstart = ev.get("DTSTART")
        if dtstart is None:
            continue
        s = dtstart.dt
        dtend = ev.get("DTEND")
        e = dtend.dt if dtend is not None else None
        uid = str(ev.get("UID") or "")
        if isinstance(s, datetime):
            s_local = _as_local(s)
            e_local = _as_local(e) if isinstance(e, datetime) else None
            # The expander gives an event with no end an end equal to its start;
            # that is no end at all, so report none rather than invent one.
            if e_local is not None and e_local <= s_local:
                e_local = None
            start_s = s_local.isoformat()
            end_s = e_local.isoformat() if e_local else None
            all_day = False
        else:
            # All-day: DTEND is exclusive in iCalendar; report the last day.
            is_day = isinstance(e, date) and not isinstance(e, datetime)
            end_day = e - timedelta(days=1) if is_day and e > s else s
            start_s = s.isoformat()
            end_s = end_day.isoformat()
            all_day = True
        key = hashlib.sha256(f"{uid}|{start_s}".encode()).hexdigest()[:20]
        out.append(
            ExternalEvent(
                id=key,
                title=_text(ev, "SUMMARY"),
                start=start_s,
                end=end_s,
                all_day=all_day,
                location=_text(ev, "LOCATION"),
            )
        )
    out.sort(key=lambda x: (x.start[:10], not x.all_day, x.start))
    return out[:MAX_EXTERNAL_EVENTS]
