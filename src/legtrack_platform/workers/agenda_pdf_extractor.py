"""Extract bill measure numbers from an agenda PDF.

Inputs: raw PDF bytes (from `arkleg_html_calendar.download_pdf`).
Output: ordered list of `(measure, item_order, context)` items, where
`measure` is normalized to ArkLeg's bill-id form (e.g. "HB1234", no
spaces) and `context` is the surrounding line of text so callers can
use it as a fallback subtitle when we can't resolve to a real bill.

Bill-id regex matches both `HB1234` and `HB 1234` plus joint resolutions
(HJR/SJR) and concurrent resolutions (HCR/SCR). We deduplicate while
preserving order — agendas occasionally list the same bill twice (e.g.
amendment + appropriation reference) but we want one row per measure.

Deferred section: ArkLeg committee agendas routinely end with a "DEFERRED
BILLS" list of parked measures the meeting will not take up. Every bill under
that heading comes back with `is_deferred=True`; a later active heading
("REGULAR AGENDA", "RE-REFERRED BILLS", ...) switches back. A bill listed both
on the live agenda and under the deferred heading is one live item: the active
entry wins.
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass

from pypdf import PdfReader

logger = logging.getLogger(__name__)

# `HB 1234`, `HB1234`, `HJR 7`, `SCR 1`, etc. Trailing word-boundary
# prevents matching "HB12345" as "HB1234". Anchored on a leading
# word-boundary so we don't pick up e.g. "ASHB1234".
_BILL_RE = re.compile(
    r"\b(HB|SB|HR|SR|HJR|SJR|HCR|SCR)\s*(\d+)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ExtractedBill:
    measure: str  # normalized, e.g. "HB1234"
    item_order: int
    context: str  # surrounding line, truncated
    # True when the bill is listed only under the agenda's deferred heading.
    is_deferred: bool = False


def extract_text(pdf_bytes: bytes) -> str:
    """Return concatenated text from all pages. Empty string on parse
    failure — caller logs and moves on; one bad PDF doesn't break a poll.
    """
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception as exc:
        logger.warning("pdf parse failed: %s", exc)
        return ""


def clean_agenda_text(text: str) -> str | None:
    """Normalise extracted agenda text for storage.

    Strips NUL bytes (Postgres TEXT rejects `\\x00`, same reason the FTP
    `_decode` strips them) and trims surrounding whitespace. Returns None
    for empty/blank text so callers store NULL rather than '' — keeps the
    "has any agenda text?" check a simple `IS NOT NULL`.
    """
    cleaned = text.replace("\x00", "").strip()
    return cleaned or None


# Section headings. A heading is a whole line, optionally numbered ("III.",
# "C)", "2."), optionally ending in ":" or a dash. pypdf sometimes runs the
# first item onto the heading's line, so a heading may also be followed
# directly by a bill number on the same line. A bill line that merely
# mentions "deferred" ("HB1001 deferred by sponsor") is not a heading, and a
# bare "DEFERRED" counts only alone on its line: "Deferred HB1004" reads as
# one item's status, not the start of a section.
_DEFERRED_HEADINGS = (
    r"DEFERRED\s+(?:BILLS?|AGENDA|ITEMS?|MEASURES?|LEGISLATION|LIST)",
    r"BILLS?\s+DEFERRED",
    r"BILLS?\s+ON\s+(?:THE\s+)?DEFERRED\s+LIST",
)
_ACTIVE_HEADINGS = (
    r"(?:ACTIVE|REGULAR)\s+(?:AGENDA|BILLS?|ITEMS?)",
    r"RE-?\s?REFERRED(?:\s+(?:BILLS?|ITEMS?|MEASURES?))?",
    r"BILLS?\s+RE-?\s?REFERRED",
    r"(?:NEW|OLD|UNFINISHED|OTHER)\s+BUSINESS",
    r"CONSENT\s+AGENDA",
)
_HEADING_TAIL = (
    r"\s*(?:\(\s*CONT(?:INUED|'D|\.)?\s*\))?\s*[:\-\u2013\u2014]?\s*"
    r"(?:$|(?=(?:HB|SB|HR|SR|HJR|SJR|HCR|SCR)\s*\d))"
)
_HEADING_LEAD = r"^\s*(?:(?:[IVXLC]+|[A-Z]|\d+)[.)]\s+)?"
_DEFERRED_HEADING_RE = re.compile(
    _HEADING_LEAD
    + r"(?:(?:"
    + "|".join(_DEFERRED_HEADINGS)
    + r")"
    + _HEADING_TAIL
    + r"|DEFERRED\s*[:\-\u2013\u2014]?\s*$)",
    re.IGNORECASE | re.MULTILINE,
)
_ACTIVE_HEADING_RE = re.compile(
    _HEADING_LEAD + r"(?:" + "|".join(_ACTIVE_HEADINGS) + r")" + _HEADING_TAIL,
    re.IGNORECASE | re.MULTILINE,
)


def _section_breaks(text: str) -> list[tuple[int, bool]]:
    """Offsets where the agenda enters a deferred (True) or active (False)
    section, in document order. Text before the first break is active."""
    breaks = [(m.start(), True) for m in _DEFERRED_HEADING_RE.finditer(text)]
    breaks += [(m.start(), False) for m in _ACTIVE_HEADING_RE.finditer(text)]
    breaks.sort()
    return breaks


def _normalize_measure(prefix: str, number: str) -> str:
    return f"{prefix.upper()}{int(number)}"


def _context_for_match(text: str, start: int, end: int, *, width: int = 200) -> str:
    """Return the surrounding line (or up to `width` chars), single-spaced."""
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end == -1:
        line_end = len(text)
    line = text[line_start:line_end].strip()
    if len(line) > width:
        line = line[:width].rstrip() + "…"
    return " ".join(line.split())


def extract_bills(pdf_bytes: bytes) -> list[ExtractedBill]:
    """Parse PDF → ordered, deduped list of bill measures with context."""
    return extract_bills_from_text(extract_text(pdf_bytes))


def extract_bills_from_text(text: str) -> list[ExtractedBill]:
    """Bill-measure extraction from already-extracted PDF text.

    Split out from `extract_bills` so callers that also want the raw
    agenda text (to persist it / make it searchable) can run a single
    `extract_text` pass and feed it here, rather than parsing the PDF
    twice. Many agendas — interim/ALC study meetings especially — carry
    no bill numbers at all; those return `[]` here while their text is
    still worth storing.
    """
    if not text:
        return []
    breaks = _section_breaks(text)
    next_break = 0
    deferred = False
    # measure -> (position, context, is_deferred). The first mention sets the
    # position. A deferred-only measure later found on the live agenda moves
    # to that active mention: the active entry wins.
    found: dict[str, tuple[int, str, bool]] = {}
    for m in _BILL_RE.finditer(text):
        while next_break < len(breaks) and breaks[next_break][0] <= m.start():
            deferred = breaks[next_break][1]
            next_break += 1
        measure = _normalize_measure(m.group(1), m.group(2))
        prior = found.get(measure)
        if prior is not None and (deferred or not prior[2]):
            continue
        found[measure] = (
            m.start(),
            _context_for_match(text, m.start(), m.end()),
            deferred,
        )
    ordered = sorted(found.items(), key=lambda kv: kv[1][0])
    return [
        ExtractedBill(
            measure=measure,
            item_order=i,
            context=context,
            is_deferred=is_deferred,
        )
        for i, (measure, (_pos, context, is_deferred)) in enumerate(ordered)
    ]
