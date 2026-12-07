"""ics.py: the feed writer (escaping, folding, VEVENT shape), meeting title
tidying, and the reader's-calendar expander (recurrence, EXDATE, overrides)."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from legtrack_platform.ics import (
    FeedEvent,
    NotACalendarError,
    escape_text,
    expand_events,
    fold,
    looks_like_calendar,
    measure_label,
    render_calendar,
    tidy_title,
)


def unfold(text: str) -> str:
    return text.replace("\r\n ", "")


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def test_escape_text():
    assert escape_text("a;b,c\\d\ne") == "a\\;b\\,c\\\\d\\ne"
    assert escape_text("x\r\ny\rz") == "x\\ny\\nz"


def test_fold_keeps_lines_within_75_octets_and_unfolds_back():
    line = "DESCRIPTION:" + "Room A, " * 40 + "ééé café " * 10
    folded = fold(line)
    for part in folded.split("\r\n"):
        assert len(part.encode("utf-8")) <= 75
    assert unfold(folded) == line


def test_fold_never_splits_a_multibyte_character():
    line = "SUMMARY:" + "é" * 100
    folded = fold(line)
    # Decoding each physical line on its own proves no sequence was cut.
    for part in folded.split("\r\n"):
        part.encode("utf-8").decode("utf-8")
        assert len(part.encode("utf-8")) <= 75
    assert unfold(folded) == line


def test_short_line_is_not_folded():
    assert fold("UID:x@stategov.io") == "UID:x@stategov.io"


def _event(**kw) -> FeedEvent:
    base = dict(
        uid="abc@stategov.io",
        summary="Judiciary Committee, House",
        dtstamp=datetime(2026, 11, 10, 15, 0, tzinfo=UTC),
        start=datetime(2026, 11, 12, 16, 0, tzinfo=UTC),
        location="Room 149",
        description="Your committee\nhttps://app.stategov.io/#/hearing/abc",
        url="https://app.stategov.io/#/hearing/abc",
    )
    base.update(kw)
    return FeedEvent(**base)


def test_render_calendar_shape():
    body = render_calendar([_event()])
    assert body.endswith("\r\n")
    assert "\n" not in body.replace("\r\n", "")
    lines = unfold(body).split("\r\n")
    assert lines[0] == "BEGIN:VCALENDAR"
    assert "VERSION:2.0" in lines
    assert "PRODID:-//StateGov//Calendar//EN" in lines
    assert "CALSCALE:GREGORIAN" in lines
    assert "X-WR-CALNAME:StateGov" in lines
    assert "X-WR-TIMEZONE:America/Chicago" in lines
    assert "UID:abc@stategov.io" in lines
    assert "DTSTAMP:20261110T150000Z" in lines
    assert "DTSTART:20261112T160000Z" in lines
    assert "SUMMARY:Judiciary Committee\\, House" in lines
    assert "LOCATION:Room 149" in lines
    assert "DESCRIPTION:Your committee\\nhttps://app.stategov.io/#/hearing/abc" in lines
    assert "URL;VALUE=URI:https://app.stategov.io/#/hearing/abc" in lines
    assert "STATUS:CONFIRMED" in lines
    assert not any(line.startswith("DTEND") for line in lines)
    assert lines.count("BEGIN:VEVENT") == lines.count("END:VEVENT") == 1
    assert lines[-2] == "END:VCALENDAR"


def test_render_all_day_event():
    lines = unfold(render_calendar([_event(start=date(2026, 11, 12))])).split("\r\n")
    assert "DTSTART;VALUE=DATE:20261112" in lines
    assert not any(line.startswith("DTEND") for line in lines)


def test_render_cancelled_event():
    lines = unfold(render_calendar([_event(cancelled=True)])).split("\r\n")
    assert "STATUS:CANCELLED" in lines
    assert "TRANSP:TRANSPARENT" in lines


def test_render_never_emits_long_dashes():
    em, en = chr(0x2014), chr(0x2013)
    body = render_calendar([_event(summary=f"Budget {em} Day 2", location=f"Room 1{en}2")])
    assert em not in body and en not in body


def test_empty_calendar_is_valid():
    import icalendar

    cal = icalendar.Calendar.from_ical(render_calendar([]))
    assert cal.get("VERSION") == "2.0"


def test_rendered_feed_parses_with_icalendar():
    import icalendar

    long_desc = "Your committee\nHB 1234 on agenda\n" + "x" * 300
    cal = icalendar.Calendar.from_ical(render_calendar([_event(description=long_desc)]))
    (ev,) = cal.walk("VEVENT")
    assert str(ev["DESCRIPTION"]) == long_desc
    assert str(ev["SUMMARY"]) == "Judiciary Committee, House"


# ---------------------------------------------------------------------------
# Titles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,want",
    [
        ("JUDICIARY COMMITTEE - HOUSE", "Judiciary Committee, House"),
        ("ALC - JBC BUDGET HEARINGS", "ALC-JBC Budget Hearings"),
        ("PUBLIC HEALTH, WELFARE AND LABOR COMMITTEE - SENATE", "Public Health, Welfare and Labor Committee, Senate"),
        ("ALC-JBC REVIEW (II)", "ALC-JBC Review (II)"),
        ("Already Mixed Case - Keep", "Already Mixed Case, Keep"),
        ("", ""),
    ],
)
def test_tidy_title(raw, want):
    assert tidy_title(raw) == want


def test_measure_label():
    assert measure_label("HB1234") == "HB 1234"
    assert measure_label("sjr 5") == "SJR 5"
    assert measure_label("odd") == "odd"


# ---------------------------------------------------------------------------
# Reading the reader's calendar
# ---------------------------------------------------------------------------

# A weekly Tuesday 9:00 Chicago series, one week cancelled (EXDATE) and one
# week moved to 14:00 (RECURRENCE-ID override); an event with no end; an
# all-day event spanning two days; and an event outside the range.
RECURRING = b"""BEGIN:VCALENDAR\r
VERSION:2.0\r
PRODID:-//Test//EN\r
BEGIN:VTIMEZONE\r
TZID:Central Standard Time\r
BEGIN:STANDARD\r
DTSTART:16010101T020000\r
TZOFFSETFROM:-0500\r
TZOFFSETTO:-0600\r
RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=1SU;BYMONTH=11\r
END:STANDARD\r
BEGIN:DAYLIGHT\r
DTSTART:16010101T020000\r
TZOFFSETFROM:-0600\r
TZOFFSETTO:-0500\r
RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=2SU;BYMONTH=3\r
END:DAYLIGHT\r
END:VTIMEZONE\r
BEGIN:VEVENT\r
UID:weekly-1\r
SUMMARY:Staff meeting\r
LOCATION:Capitol 350\r
DTSTART;TZID=Central Standard Time:20261103T090000\r
DTEND;TZID=Central Standard Time:20261103T100000\r
RRULE:FREQ=WEEKLY;BYDAY=TU\r
EXDATE;TZID=Central Standard Time:20261117T090000\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:weekly-1\r
RECURRENCE-ID;TZID=Central Standard Time:20261124T090000\r
SUMMARY:Staff meeting (moved)\r
DTSTART;TZID=Central Standard Time:20261124T140000\r
DTEND;TZID=Central Standard Time:20261124T150000\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:no-end\r
SUMMARY:Call back \xe2\x80\x94 Rep. Doe\r
DTSTART:20261112T180000Z\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:allday\r
SUMMARY:Conference\r
DTSTART;VALUE=DATE:20261119\r
DTEND;VALUE=DATE:20261121\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:far\r
SUMMARY:Far away\r
DTSTART:20270301T150000Z\r
END:VEVENT\r
END:VCALENDAR\r
"""


def test_weekly_series_expands_with_exdate_and_override():
    events = expand_events(RECURRING, date(2026, 11, 9), date(2026, 11, 30))
    staff = [e for e in events if e.title and e.title.startswith("Staff meeting")]
    starts = [e.start for e in staff]
    assert starts == [
        "2026-11-10T09:00:00-06:00",
        # 2026-11-17 is excluded by EXDATE
        "2026-11-24T14:00:00-06:00",
    ]
    moved = staff[1]
    assert moved.title == "Staff meeting (moved)"
    assert moved.end == "2026-11-24T15:00:00-06:00"
    assert staff[0].location == "Capitol 350"
    assert len({e.id for e in events}) == len(events)


def test_event_without_end_reports_no_end():
    events = expand_events(RECURRING, date(2026, 11, 9), date(2026, 11, 30))
    (call,) = [e for e in events if e.title and e.title.startswith("Call back")]
    assert call.start == "2026-11-12T12:00:00-06:00"
    assert call.end is None
    assert call.all_day is False
    assert chr(0x2014) not in call.title


def test_all_day_end_is_last_day_inclusive():
    events = expand_events(RECURRING, date(2026, 11, 9), date(2026, 11, 30))
    (conf,) = [e for e in events if e.title == "Conference"]
    assert conf.all_day is True
    assert conf.start == "2026-11-19"
    assert conf.end == "2026-11-20"


def test_range_excludes_far_events():
    events = expand_events(RECURRING, date(2026, 11, 9), date(2026, 11, 30))
    assert not [e for e in events if e.title == "Far away"]


def test_ids_are_stable_across_reads():
    a = expand_events(RECURRING, date(2026, 11, 9), date(2026, 11, 30))
    b = expand_events(RECURRING, date(2026, 11, 1), date(2026, 11, 30))
    ids_a = {e.start: e.id for e in a}
    ids_b = {e.start: e.id for e in b}
    for start, key in ids_a.items():
        assert ids_b[start] == key


def test_not_a_calendar():
    assert looks_like_calendar(b"\xef\xbb\xbf\r\nBEGIN:VCALENDAR\r\n")
    assert not looks_like_calendar(b"<!doctype html><html></html>")
    with pytest.raises(NotACalendarError):
        expand_events(b"<html>login</html>", date(2026, 11, 1), date(2026, 11, 30))
    with pytest.raises(NotACalendarError):
        expand_events(b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\n\x00garbage", date(2026, 11, 1), date(2026, 11, 30))


def _series(*rules: str, dtstart: str = "20261103T120000Z") -> bytes:
    events = "".join(
        f"BEGIN:VEVENT\r\nUID:dummy-{n}\r\nSUMMARY:x\r\nDTSTART:{dtstart}\r\n"
        f"DTEND:{dtstart[:-2]}1Z\r\nRRULE:{rule}\r\nEND:VEVENT\r\n"
        for n, rule in enumerate(rules)
    )
    return f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n{events}END:VCALENDAR\r\n".encode()


def test_runaway_recurrence_is_refused_before_it_expands(monkeypatch):
    """A tiny rule can stand for millions of occurrences, and the expander
    builds them all as a list. The budget is checked from the rule alone, so a
    runaway series is refused fast and the expander never runs."""
    import time

    import recurring_ical_events

    calls = []
    real = recurring_ical_events.of
    monkeypatch.setattr(
        recurring_ical_events, "of", lambda *a, **kw: calls.append(1) or real(*a, **kw)
    )
    for body, first, last in (
        # 20,000 occurrences in one day.
        (_series("FREQ=SECONDLY;COUNT=20000"), date(2026, 11, 3), date(2026, 11, 3)),
        # About 5.4 million over the widest range the API accepts.
        (_series("FREQ=SECONDLY"), date(2026, 11, 3), date(2027, 1, 4)),
        # Within the range it is quiet, but the walk from 2001 is not.
        (
            _series("FREQ=SECONDLY", dtstart="20010101T000000Z"),
            date(2026, 11, 3),
            date(2026, 11, 3),
        ),
    ):
        t0 = time.monotonic()
        with pytest.raises(NotACalendarError):
            expand_events(body, first, last)
        assert time.monotonic() - t0 < 1.0
    assert calls == []


def test_busy_but_ordinary_calendar_still_expands():
    # Fifty daily series running since 2015, read over the widest range.
    body = _series(*["FREQ=DAILY"] * 50, dtstart="20150105T150000Z")
    events = expand_events(body, date(2026, 11, 3), date(2027, 1, 4))
    assert len(events) == 1000
