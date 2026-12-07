"""Shared text helpers for local-body parsers.

Everything here extracts what the source literally says. Nothing guesses: a
money string that does not parse cleanly (the source typo "$50.000.00") is
dropped rather than repaired, and a tally is never turned into yes/no counts
unless the caller knows which side won.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

CHICAGO = ZoneInfo("America/Chicago")

MONTHS = {
    m: i
    for i, m in enumerate(
        [
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ],
        start=1,
    )
}

_MONEY = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d{2})?(?![\d,.]*\d)")
_MONEY_WORD = re.compile(r"\$\s?(\d+(?:\.\d+)?)\s+(million|billion)\b", re.I)


@dataclass
class Money:
    amount_cents: int
    as_written: str
    context: str | None


def find_money(text: str) -> list[Money]:
    """Dollar amounts as written. Identical amounts are listed once."""
    out: list[Money] = []
    seen: set[int] = set()
    flat = " ".join(text.split())
    for m in _MONEY_WORD.finditer(flat):
        mult = 1_000_000 if m.group(2).lower() == "million" else 1_000_000_000
        cents = round(float(m.group(1)) * mult * 100)
        if cents not in seen:
            seen.add(cents)
            out.append(Money(cents, m.group(0), _context(flat, m.start(), m.end())))
    for m in _MONEY.finditer(flat):
        # "$1 million" was already taken above.
        if _MONEY_WORD.match(flat, m.start()):
            continue
        whole = int(m.group(1).replace(",", ""))
        frac = int(m.group(2)[1:]) if m.group(2) else 0
        cents = whole * 100 + frac
        if cents == 0 or cents in seen:
            continue
        seen.add(cents)
        out.append(Money(cents, m.group(0).replace("$ ", "$"), _context(flat, m.start(), m.end())))
    return out


def _context(flat: str, start: int, end: int, width: int = 70) -> str:
    a = max(0, start - width)
    b = min(len(flat), end + 20)
    snippet = flat[a:b].strip()
    if a > 0:
        snippet = "..." + snippet
    if b < len(flat):
        snippet += "..."
    return snippet


_STREET = (
    r"(?:Avenue|Ave|Street|St|Drive|Dr|Road|Rd|Boulevard|Blvd|Lane|Ln|Parkway|Pkwy|"
    r"Court|Ct|Circle|Cir|Place|Pl|Way|Trail|Terrace)"
)
_DIR = r"(?:[NSEW]\.?|North|South|East|West)"
_ADDRESS = re.compile(
    rf"\b(\d{{1,5}}(?:-\d{{1,5}})?)\s+(Block of\s+)?({_DIR}\s+)?"
    rf"((?:[A-Z0-9][A-Za-z0-9']*\s+){{0,3}}?)({_STREET})\b\.?"
    rf"|\b(\d{{1,5}})\s+({_DIR}\s+)?(?:Hwy|Highway)\s+(\d{{1,4}})\b"
)


def find_address(text: str) -> str | None:
    """First street address as written in the text, or None."""
    flat = " ".join(text.split())
    for m in _ADDRESS.finditer(flat):
        s = m.group(0).strip().rstrip(".")
        # Skip things like "2021 Street Sales Tax" or "1 Cent".
        if m.group(1) and not m.group(4) and not m.group(3):
            continue
        if (
            m.group(1)
            and m.group(1).isdigit()
            and 1990 <= int(m.group(1)) <= 2100
            and not m.group(3)
        ):
            continue
        return s
    return None


def similarity(a: str, b: str, limit: int = 240) -> float:
    """Word-sequence similarity of two titles, 0..1."""
    wa = re.sub(r"[^a-z0-9 ]+", " ", a.lower()).split()
    wb = re.sub(r"[^a-z0-9 ]+", " ", b.lower()).split()
    sa = " ".join(wa)[:limit]
    sb = " ".join(wb)[:limit]
    if not sa or not sb:
        return 0.0
    return SequenceMatcher(None, sa, sb).ratio()


_DATE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b",
    re.I,
)
_TIME = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\.?", re.I)


def find_date(text: str) -> date | None:
    m = _DATE.search(text)
    if not m:
        return None
    try:
        return date(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2)))
    except ValueError:
        return None


def find_time(text: str) -> time | None:
    m = _TIME.search(text)
    if not m:
        return None
    hour = int(m.group(1)) % 12
    if m.group(3).lower() == "p":
        hour += 12
    minute = int(m.group(2) or 0)
    if hour > 23 or minute > 59:
        return None
    return time(hour, minute)


def local_dt(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=CHICAGO)


def squash(text: str) -> str:
    return " ".join(text.split())


def drop_repeated_sentences(text: str) -> str:
    """Collapse a sentence the source printed twice in a row ("Submitted by the
    City of Russellville. Submitted by the City of Russellville.")."""
    return re.sub(r"(?<![^\s])([A-Z][^.]{3,}\.)(?:\s+\1)+", r"\1", text)


_YT_ID = re.compile(
    r"(?:youtube\.com/(?:live/|watch\?(?:.*&)?v=|embed/|shorts/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)


def youtube_id(url: str) -> str | None:
    m = _YT_ID.search(url or "")
    return m.group(1) if m else None


def name_key(name: str) -> str:
    """Last name, lowercased, without honorifics or suffixes ("Mr. Keller" -> "keller")."""
    words = re.sub(r"[^A-Za-z' -]+", " ", name).split()
    words = [
        w
        for w in words
        if w.lower().rstrip(".")
        not in {"mr", "mrs", "ms", "dr", "miss", "justice", "jr", "sr", "ii", "iii"}
    ]
    return words[-1].lower() if words else name.lower().strip()


# ---------------------------------------------------------------------------
# Motion verbs -> outcome status
# ---------------------------------------------------------------------------

_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
_DEFER_VERB = re.compile(
    r"\b(tabl(?:e|ed|ing)|postpon\w*|defer\w*|withdr[ae]w\w*|continu(?:e|ed|ing))\b", re.I
)
# "to the February 10, 2026 Agenda Prep Meeting", "until next month", "to the next meeting"
_TO_LATER = re.compile(
    r"\b(?:to|until)\s+(?:the\s+)?(?:next\b|(?:" + _MONTHS + r")\b|\w+\s+meeting\b)", re.I
)
# The motion's own verb: "made a Motion to Table ...", "To table ...",
# "Move to approve tabling ...". A defer word later in the motion ("the cost
# for continuing ...") is not what the motion does.
_MAIN_VERB = re.compile(
    r"^(?:.*?\bmade a motion to|\s*move to|\s*to)\s+(?:approve\s+(?=tabl))?(\w+)", re.I | re.S
)
_SAME_MEETING = re.compile(r"end of (?:the|this) meeting|later in (?:the|this) meeting", re.I)


def defer_outcome(motion: str, carried: bool) -> tuple[str, str] | None:
    """(status, label) when the motion that decided an item put it off.

    tabled: set aside with no date. postponed: moved to a named later meeting or
    date. withdrawn: pulled by its sponsor. continued: a hearing carried over.
    A failed motion to put an item off decides nothing, so it is see_source.
    None when the motion is not one of these (approve, adopt, deny, ...).
    """
    lead = _MAIN_VERB.search(motion)
    m = _DEFER_VERB.match(motion, lead.start(1)) if lead else None
    if not m:
        return None
    verb = m.group(1).lower()
    if verb.startswith("tabl"):
        if _SAME_MEETING.search(motion):
            return "see_source", "Set aside until later in the meeting (see minutes)"
        status = "postponed" if _TO_LATER.search(motion[m.end() :]) else "tabled"
        noun = "table"
    elif verb.startswith(("postpon", "defer")):
        status, noun = "postponed", "postpone"
    elif verb.startswith("withdr"):
        status, noun = "withdrawn", "withdraw"
    else:
        status, noun = "continued", "continue"
    if not carried:
        return "see_source", f"Motion to {noun} failed (see minutes)"
    return status, status.capitalize()


# Housekeeping a body votes on but that decides nothing for residents:
# "Consider approving minutes from the May 13, 2025, Regular Board Meeting",
# "Consider approving the January 28, 2025, Called Board Meeting Minutes",
# "Approval of the agenda".
_PROCEDURAL_TITLE = re.compile(
    r"^(?:consider\s+)?(?:approv\w*|adopt\w*)\s+(?:of\s+)?(?:the\s+)?"
    r"(?:minutes\b|[^.]{0,80}?\bminutes\.?$|agenda\.?$)",
    re.I,
)


def is_procedural_title(title: str) -> bool:
    return bool(_PROCEDURAL_TITLE.match(title.strip()))
