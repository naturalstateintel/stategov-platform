"""Parsers for the City of Russellville (CivicPlus AgendaCenter).

Pure functions only: HTML or extracted text in, dataclasses out. The async
collector that fetches and stores lives in ``russellville.py``.

Sources:
- AgendaCenter list page: one row per meeting with agenda, minutes and video
  links (the video link is the city's own match, so it beats any guess from
  the YouTube feed).
- City Council agendas: text PDFs with "Item N." blocks under section labels.
- City Council minutes: scanned PDFs (OCR). Each item is repeated with its
  motion and result; ordinances carry a named Yes/No grid.
- Planning Commission agendas and minutes: text PDFs keyed by case number.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..ocr import GrayPage, Line
from ..parsing import (
    CHICAGO,
    defer_outcome,
    find_date,
    find_time,
    is_procedural_title,
    similarity,
    squash,
)

# ---------------------------------------------------------------------------
# Shared dataclasses
# ---------------------------------------------------------------------------


@dataclass
class ParsedItem:
    item_key: str
    ordinal: int
    section: str | None
    number: str | None
    kind: str
    title: str
    text: str
    sponsor: str | None = None
    case_numbers: list[str] = field(default_factory=list)


@dataclass
class ParsedAgenda:
    meeting_date: date | None
    start_time: time | None
    location_text: str | None
    items: list[ParsedItem]


@dataclass
class ParsedOutcome:
    status: str
    label: str
    vote_kind: str | None
    yes: int | None = None
    no: int | None = None
    abstain: int | None = None
    absent: int | None = None
    as_written: str | None = None
    roll: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class MinutesBlock:
    section: str | None
    number: str | None
    title: str
    text: str
    case_numbers: list[str] = field(default_factory=list)
    outcome: ParsedOutcome | None = None


# ---------------------------------------------------------------------------
# AgendaCenter list page
# ---------------------------------------------------------------------------


@dataclass
class AgendaRow:
    file_key: str  # "10152026-1184"
    meeting_date: date
    posted_at: datetime | None
    agenda_url: str
    agenda_title: str
    minutes_url: str | None
    media_url: str | None


_POSTED = re.compile(r"Posted\s+(.+?\d{4})\s+(\d{1,2}:\d{2}\s*[AP]M)", re.I)


def parse_agenda_center(html: str, cat_id: int, base_url: str) -> list[AgendaRow]:
    soup = BeautifulSoup(html, "html.parser")
    table = soup.select_one(f"#table{cat_id}")
    if table is None:
        return []
    rows: list[AgendaRow] = []
    for tr in table.select("tr.catAgendaRow"):
        strong = tr.select_one("h3 strong")
        link = tr.select_one("td p a[href]")
        if strong is None or link is None:
            continue
        d = find_date(strong.get("aria-label") or strong.get_text(" "))
        if d is None:
            continue
        href = link["href"]
        m = re.search(r"_(\d{8}-\d+)", href)
        if not m:
            continue
        posted_at = None
        pm = _POSTED.search(tr.select_one("h3").get_text(" "))
        if pm:
            pd = find_date(squash(pm.group(1)).replace(" ,", ","))
            pt = find_time(pm.group(2))
            if pd and pt:
                posted_at = datetime.combine(pd, pt, tzinfo=CHICAGO)
        minutes = tr.select_one("td.minutes a[href]")
        media = tr.select_one("td.media a[href]")
        rows.append(
            AgendaRow(
                file_key=m.group(1),
                meeting_date=d,
                posted_at=posted_at,
                agenda_url=urljoin(base_url, href),
                agenda_title=squash(link.get_text(" ")),
                minutes_url=urljoin(base_url, minutes["href"]) if minutes else None,
                media_url=media["href"].strip() if media else None,
            )
        )
    return rows


# ---------------------------------------------------------------------------
# City Council agenda
# ---------------------------------------------------------------------------

# Label lines in the council agenda and minutes. Value is (canonical section,
# whether items under it are real business).
_COUNCIL_LABELS: list[tuple[str, str]] = [
    (r"Welcome and Call to Order", "Call to Order"),
    (r"Prayer\s*/\s*Moment of Silence", "Prayer"),
    (r"Roll Call", "Roll Call"),
    (r"Attendees", "Attendees"),
    (r"Approval of Minutes", "Approval of Minutes"),
    (r"Financial Report", "Financial Report"),
    (r"Mayor'?.?s Report", "Mayor's Report"),
    (r"Departmental Report", "Departmental Report"),
    (r"Personnel Committee", "Personnel Committee"),
    (r"Finance Committee", "Finance Committee"),
    (r"Unfinished \(Old\) Business", "Old Business"),
    (r"Old Business", "Old Business"),
    (r"New Business", "New Business"),
]
_LABEL_RE = re.compile(
    r"^\s*(" + "|".join(p for p, _ in _COUNCIL_LABELS) + r")\s*\.?\s*(.*)$", re.I
)
_BUSINESS_SECTIONS = {
    "Mayor's Report",
    "Finance Committee",
    "Personnel Committee",
    "Old Business",
    "New Business",
}
_ITEM_RE = re.compile(r"^\s*[Il1]tem\s+(\d{1,2}[a-zA-Z]?)\s*[.,:]?\s+(.*)$")
_ITEM_ONLY_RE = re.compile(r"^\s*[Il1]tem\s+(\d{1,2}[a-zA-Z]?)\s*[.,:]?\s*$")
_FOOTER_RE = re.compile(
    r"Meeting,\s+(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b"
    r"|Agenda Prep Meeting",
    re.I,
)
_SUBMEETING_RE = re.compile(r"^\s*\d{1,2}:\d{2}\s*[ap]\.?m\.?\s+Meeting\s*$", re.I)
_SPONSOR_RE = re.compile(
    r"\b(?:Sponsored|Submitted)(?:\s+by)?\s+(.+?)(?:\.\s|\.$|$|\s+(?:Second|Third|First)\s+(?:of|and)\s)",
    re.I,
)
CASE_RE = re.compile(r"\b([A-Z]{3,5})-(\d{4}-\d{6})\b")


def _section_of(label: str) -> str:
    for pattern, name in _COUNCIL_LABELS:
        if re.fullmatch(pattern, label.strip(), re.I):
            return name
    return label.strip()


def _sponsor(text: str) -> str | None:
    m = _SPONSOR_RE.search(squash(text))
    if not m:
        return None
    s = m.group(1).strip().rstrip(".,")
    return s or None


def _kind_for(section: str | None, title: str) -> str:
    t = title.strip().lower()
    if section in ("Mayor's Report", "Departmental Report", "Financial Report"):
        return "info"
    if t.startswith("public hearing"):
        return "public_hearing"
    if section not in _BUSINESS_SECTIONS or is_procedural_title(title):
        return "procedural"
    if re.match(r"(introduction|presentation|recognition|update|report)\b", t):
        return "info"
    return "action"


def _finish_items(raw: list[dict]) -> list[ParsedItem]:
    items: list[ParsedItem] = []
    seen: dict[str, int] = {}
    for i, it in enumerate(raw):
        lines = it["lines"]
        while lines and not lines[-1].strip():
            lines.pop()
        text = "\n".join(ln.rstrip() for ln in lines).strip()
        paragraphs = re.split(r"\n\s*\n", text)
        title = squash(paragraphs[0]) if paragraphs and paragraphs[0] else squash(text)
        section = it["section"]
        number = it["number"]
        base = f"{(section or 'pre').lower().replace(' ', '-')}:{number or it['label']}"
        base = re.sub(r"[^a-z0-9:'-]+", "-", base.lower())[:56]
        n = seen.get(base, 0) + 1
        seen[base] = n
        key = base if n == 1 else f"{base}#{n}"
        cases = ["-".join(m) for m in CASE_RE.findall(text)]
        items.append(
            ParsedItem(
                item_key=key,
                ordinal=i + 1,
                section=section,
                number=number,
                kind=it.get("kind") or _kind_for(section, title),
                title=title or it["label"],
                text=squash(text) if it.get("flat") else text,
                sponsor=_sponsor(text) if number else None,
                case_numbers=cases,
            )
        )
    return items


def parse_council_agenda(text: str) -> ParsedAgenda:
    lines = text.splitlines()
    meeting_date = find_date("\n".join(lines[:6]))
    raw: list[dict] = []
    section: str | None = None
    current: dict | None = None
    for line in lines:
        stripped = line.strip()
        if _FOOTER_RE.search(stripped):
            current = None
            section = None
            continue
        if _SUBMEETING_RE.match(stripped) or re.fullmatch(r"Adjourn(?:ment)?\.?", stripped, re.I):
            current = None
            continue
        m = _LABEL_RE.match(line)
        if m and not line.startswith(" " * 6):
            section = _section_of(m.group(1))
            value = m.group(2).strip()
            if not value:
                current = None
                continue
            current = {
                "section": section,
                "number": None,
                "label": section,
                "lines": [f"{section}. {value}".strip() if value else section],
                "kind": "procedural",
                "flat": True,
            }
            raw.append(current)
            continue
        m = _ITEM_RE.match(line) or _ITEM_ONLY_RE.match(line)
        if m and section in _BUSINESS_SECTIONS:
            current = {
                "section": section,
                "number": m.group(1),
                "label": f"Item {m.group(1)}",
                "lines": [m.group(2) if m.lastindex and m.lastindex >= 2 else ""],
            }
            raw.append(current)
            continue
        if current is not None:
            if not stripped and current["number"] is None:
                current = None
                continue
            current["lines"].append(stripped)
    items = _finish_items(raw)
    return ParsedAgenda(meeting_date=meeting_date, start_time=None, location_text=None, items=items)


# ---------------------------------------------------------------------------
# Planning Commission agenda
# ---------------------------------------------------------------------------

_PC_LABEL_RE = re.compile(
    r"^\s*(Welcome and Call to Order|Attendance|Approval of Minutes|Old Business|New Business)"
    r"\s*\.?\s*(.*)$",
    re.I,
)
_PC_SECTIONS = {
    "welcome and call to order": "Call to Order",
    "attendance": "Attendance",
    "approval of minutes": "Approval of Minutes",
    "old business": "Old Business",
    "new business": "New Business",
}
_PC_ITEM_RE = re.compile(r"^\s*Item\s+(\d{1,2}[a-zA-Z]?)\s*\.?\s+(.*)$")


def parse_pc_agenda(text: str) -> ParsedAgenda:
    lines = text.splitlines()
    head = " ".join(squash(ln) for ln in lines[:6])
    meeting_date = find_date(head)
    start = find_time(head)
    loc = None
    lm = re.search(r"\bin (City Hall Council Chambers|[^.]+Chambers)", head)
    if lm:
        loc = lm.group(1).strip()
    raw: list[dict] = []
    section: str | None = None
    current: dict | None = None
    for line in lines:
        stripped = line.strip()
        m = _PC_LABEL_RE.match(line)
        if m:
            section = _PC_SECTIONS[m.group(1).lower()]
            value = m.group(2).strip()
            if section in ("Old Business", "New Business"):
                current = None
                if value and value.upper() != "NONE":
                    current = {
                        "section": section,
                        "number": None,
                        "label": section,
                        "lines": [value],
                        "kind": None,
                    }
                    raw.append(current)
                continue
            current = {
                "section": section,
                "number": None,
                "label": section,
                "lines": [f"{section}. {value}".strip()],
                "kind": "procedural",
                "flat": True,
            }
            raw.append(current)
            current = None
            continue
        m = _PC_ITEM_RE.match(line)
        if m and section in ("Old Business", "New Business"):
            current = {
                "section": section,
                "number": m.group(1),
                "label": f"Item {m.group(1)}",
                "lines": [m.group(2)],
            }
            raw.append(current)
            continue
        if current is not None and stripped:
            current["lines"].append(stripped)
    items = _finish_items(raw)
    for it in items:
        if it.number:
            # One paragraph per PC item; the whole text is the title as posted.
            it.title = squash(it.text)
            if it.case_numbers:
                it.item_key = f"case:{it.case_numbers[0]}"
    _dedupe_keys(items)
    return ParsedAgenda(meeting_date=meeting_date, start_time=start, location_text=loc, items=items)


def _dedupe_keys(items: list[ParsedItem]) -> None:
    seen: dict[str, int] = {}
    for it in items:
        n = seen.get(it.item_key, 0) + 1
        seen[it.item_key] = n
        if n > 1:
            it.item_key = f"{it.item_key}#{n}"


# ---------------------------------------------------------------------------
# City Council minutes (OCR lines)
# ---------------------------------------------------------------------------

_RESULT_RE = re.compile(
    r"\bMotion\s+(Passed|Carried|Denied|Failed)\b|\bmotion\s+(passed|failed)\b", re.I
)
_TALLY_RE = re.compile(r"\bVote\s+(\d{1,2})\s*-\s*(\d{1,2})\b", re.I)
_MOTION_RE = re.compile(r"made a Motion to (\w+)", re.I)
_MOVER_RE = re.compile(
    r"(?:(?:Mr|Mrs|Ms|Dr)\.\s+|(?:Vice\s+)?(?:Chairman|Chairwoman|Chair|Commissioner|Secretary)\s+)?"
    r"[A-Z][\w'-]+\s+made a motion",
    re.I,
)
# 2026 minutes say "Read for the First of Three Readings"; 2025 minutes say
# "Approve Item 2, to Suspend the Rules ... and Read the First of Three Readings"
# (once "Frist", once without "Read the"). Either way the motion was a reading.
_READING_RE = re.compile(
    r"\b((?:First|Frist|Second|Third)(?: and Final)?(?: of (?:Two|Three))? Readings?)\b", re.I
)
_SECTION_NAMED_RE = re.compile(
    r"\b(New|Old|Unfinished|Unfinanced|Finance)\s+(?:Business\s+|Committee\s+)?Item\s+"
    r"(\d{1,2}[a-zA-Z]?)\b",
    re.I,
)
_SECTION_NAMED = {
    "new": "New Business",
    "old": "Old Business",
    "unfinished": "Old Business",
    "unfinanced": "Old Business",
    "finance": "Finance Committee",
}
_HONORIFIC = re.compile(r"^(Mr|Mrs|Ms|Dr|Miss)\.?$", re.I)
_MARK = re.compile(r"^[<(]?[xXkK]+[)]?$")


def _own_results(
    flat: str, results: list[re.Match], section: str | None, number: str | None
) -> list[re.Match]:
    """Results of motions on this item. Minutes sometimes print another item's
    motion under this one ("Motion to Adopt Unfinanced Business Item 1" after
    New Business Item 2's own motions), and its tally must not become this
    item's. Clerks also mislabel this item's own motions ("Finance Item 2" for
    Old Business Item 2, "Item 1 and 1a" for Item 1a), so a motion is another
    item's only when both its section and its number differ from this item's."""
    if section is None or number is None:
        return results
    own = []
    prev = 0
    for r in results:
        movers = list(_MOVER_RE.finditer(flat, prev, r.start()))
        motion = flat[movers[-1].start() : r.start()] if movers else flat[prev : r.start()]
        named = [
            (_SECTION_NAMED[s.lower()], n.lower()) for s, n in _SECTION_NAMED_RE.findall(motion)
        ]
        if not named or any(s == section or n == number.lower() for s, n in named):
            own.append(r)
        prev = r.end()
    # If every motion names another item, the clerk most likely mislabeled
    # this item's own motion; keep them rather than show nothing.
    return own or results


def _minutes_outcome(
    text: str,
    roll: list[tuple[str, str]] | None,
    section: str | None = None,
    number: str | None = None,
) -> ParsedOutcome | None:
    flat = squash(text)
    results = _own_results(flat, list(_RESULT_RE.finditer(flat)), section, number)
    if not results:
        return None
    last = results[-1]
    word = (last.group(1) or last.group(2)).lower()
    passed = word in ("passed", "carried")
    # Only motions whose result is printed count. When OCR loses the result of a
    # later motion (a "Motion to Adopt" cut at a page break), its outcome is
    # unknown and must not borrow the tally of the reading before it.
    head = flat[: last.end()]
    motions = [m.group(1).lower() for m in _MOTION_RE.finditer(head)]
    readings = _READING_RE.findall(head)
    adopt = any(v in ("adopt",) for v in motions)
    amended = any(v == "amend" for v in motions)

    # as_written: the last motion through its tally.
    movers = [m for m in _MOVER_RE.finditer(flat) if m.start() < last.start()]
    start = movers[-1].start() if movers else max(flat.rfind(". ", 0, last.start()) + 2, 0)
    tally = _TALLY_RE.search(flat, last.end())
    end = tally.end() + 1 if tally else last.end() + 1
    as_written = flat[start:end].strip()

    deferred = defer_outcome(as_written, passed)
    if deferred:
        status, label = deferred
    elif readings and not adopt:
        reading = _reading_label(readings[-1])
        if passed:
            status, label = "see_source", f"Read for the {reading}"
        else:
            status, label = "failed", "Failed"
    else:
        status = "passed" if passed else "failed"
        label = "Passed" if passed else "Failed"
        if amended and passed:
            label = "Passed, amended (see minutes)"

    out = ParsedOutcome(status=status, label=label, vote_kind=None, as_written=as_written)
    a = b = None
    if tally:
        a, b = int(tally.group(1)), int(tally.group(2))
        out.vote_kind = "tally"
        if passed and status != "failed":
            out.yes, out.no = a, b
    elif re.search(r"unanimous", flat, re.I):
        out.vote_kind = "unanimous"
    elif re.search(r"voice vote", flat, re.I):
        out.vote_kind = "voice"
    if roll:
        yes = sum(1 for _, p in roll if p == "yes")
        no = sum(1 for _, p in roll if p == "no")
        # A named grid is only trusted when it agrees with the stated tally.
        agrees = tally is None or {yes, no} == {a, b}
        if agrees and ((passed and yes >= no) or (not passed and no >= yes) or tally is None):
            out.roll = roll
            out.vote_kind = "named"
            out.yes, out.no = yes, no
    if out.yes is not None and out.no is not None:
        if out.status in ("passed", "failed"):
            out.label = f"{out.label} {out.yes}-{out.no}"
        elif out.status != "see_source" or out.label.startswith("Read for"):
            out.label = f"{out.label}, {out.yes}-{out.no}"
    return out


def _reading_label(as_written: str) -> str:
    """'Second of Three Reading' -> 'second of three readings'. The clerk's
    wording stays in as_written; the label uses one consistent form."""
    r = as_written.lower().replace("frist", "first")
    r = re.sub(r"\breadings?\b", "reading", r)
    if re.search(r"\bof (?:two|three)\b", r):
        r = r.replace(" reading", " readings")
    return r


def parse_grid(
    header: Line, rows: list[Line], page: GrayPage | None
) -> list[tuple[str, str]] | None:
    """Read a "Name / Yes / No" roll-call grid.

    Uses ink in each Yes and No cell of the page image. Returns None when the
    image is missing or any row is ambiguous (both or neither cell marked).
    """
    if page is None or len(header.words) < 3:
        return None
    words = header.words
    yes_word = next((w for w in words if w.text.lower().startswith("yes")), None)
    if yes_word is None:
        return None
    after = [w for w in words if w.left > yes_word.left + yes_word.width]
    if not after:
        return None
    no_word = after[0]
    yes_x = yes_word.left + yes_word.width // 2
    no_x = no_word.left + no_word.width // 2
    half = max(30, (no_x - yes_x) // 3)
    name_limit = yes_word.left - 20
    out: list[tuple[str, str]] = []
    for row in rows:
        name_words = [w for w in row.words if w.left < name_limit and not _MARK.match(w.text)]
        if not name_words:
            return None
        top = min(w.top for w in name_words)
        bottom = max(w.top + w.height for w in name_words)
        pad = (bottom - top) // 4
        y_ink = page.dark_fraction(yes_x - half, top - pad, yes_x + half, bottom + pad)
        n_ink = page.dark_fraction(no_x - half, top - pad, no_x + half, bottom + pad)
        marked_yes = y_ink > 0.01 and y_ink > 3 * n_ink
        marked_no = n_ink > 0.01 and n_ink > 3 * y_ink
        if marked_yes == marked_no:
            return None
        name = " ".join(w.text for w in sorted(name_words, key=lambda w: w.left))
        out.append((name, "yes" if marked_yes else "no"))
    return out or None


def parse_council_minutes(
    lines: list[Line], pages: dict[int, GrayPage] | None = None
) -> list[MinutesBlock]:
    pages = pages or {}
    raw: list[dict] = []
    section: str | None = None
    current: dict | None = None
    i = 0
    while i < len(lines):
        ln = lines[i]
        text = ln.text.strip()
        m = _LABEL_RE.match(text)
        if m and not _ITEM_RE.match(text):
            section = _section_of(m.group(1))
            current = None
            i += 1
            continue
        if _SUBMEETING_RE.match(text):
            current = None
            i += 1
            continue
        m = _ITEM_RE.match(text) or _ITEM_ONLY_RE.match(text)
        if m and section in _BUSINESS_SECTIONS:
            current = {
                "section": section,
                "number": m.group(1),
                "lines": [m.group(2) if m.lastindex and m.lastindex >= 2 else ""],
                "grids": [],
            }
            raw.append(current)
            i += 1
            continue
        if (
            current is not None
            and ln.words
            and ln.words[0].text == "Name"
            and any(w.text.lower().startswith("yes") for w in ln.words[1:3])
        ):
            rows: list[Line] = []
            j = i + 1
            while (
                j < len(lines)
                and lines[j].page == ln.page
                and lines[j].words
                and _HONORIFIC.match(lines[j].words[0].text)
            ):
                rows.append(lines[j])
                j += 1
            current["grids"].append(parse_grid(ln, rows, pages.get(ln.page)))
            i = j
            continue
        if current is not None:
            current["lines"].append(text)
        i += 1

    blocks: list[MinutesBlock] = []
    for r in raw:
        text = "\n".join(r["lines"]).strip()
        motion_at = re.search(r"(Mr|Mrs|Ms|Dr)\.?\s+\w+\s+made a Motion", text)
        title = squash(text[: motion_at.start()] if motion_at else text)
        grids = [g for g in r["grids"] if g]
        roll = grids[-1] if len(r["grids"]) and r["grids"][-1] else None
        if r["grids"] and not r["grids"][-1]:
            roll = None
        blocks.append(
            MinutesBlock(
                section=r["section"],
                number=r["number"],
                title=title,
                text=text,
                case_numbers=["-".join(m) for m in CASE_RE.findall(text)],
                outcome=_minutes_outcome(text, roll, r["section"], r["number"]),
            )
        )
        del grids
    return blocks


# ---------------------------------------------------------------------------
# Planning Commission minutes (text PDF)
# ---------------------------------------------------------------------------

_ORDER_RE = re.compile(
    r"The\s+(\w+)\s+Order\s+of\s+Business\s+is\s+(?:an?\s+|the\s+)?(.*?)(?=The\s+\w+\s+Order\s+of\s+Business\s+is|\Z)",
    re.S | re.I,
)
_PC_MOTION_RE = re.compile(
    r"made a motion to (approve|deny|table|postpone|defer|withdraw|continue)\b"
    r"((?:(?!made a motion).)*?)"
    r"(passed unanimously|passed|failed|was denied|died)"
    r"(?:\s+(\d{1,2})\s*-\s*(\d{1,2}))?",
    re.S | re.I,
)


def _pc_member(line: str) -> tuple[str, str | None]:
    """'Wendell Miller, Chairman' or 'Vice Chairman, John Choate' -> (name, role)."""
    parts = [p.strip() for p in line.split(",") if p.strip()]
    if len(parts) == 2:
        role_first = re.search(r"chair|secretary|vice", parts[0], re.I)
        if role_first:
            return parts[1], parts[0]
        return parts[0], parts[1]
    return line.strip(), None


def parse_pc_minutes(
    text: str,
) -> tuple[list[tuple[str, str | None]], list[tuple[str, str | None]], list[MinutesBlock]]:
    """Return (members_present, members_absent, blocks); members are (name, role)."""
    flat_lines = [squash(ln) for ln in text.splitlines()]
    present: list[str] = []
    absent: list[str] = []
    mode = None
    for ln in flat_lines:
        low = ln.lower()
        if low.startswith("members present"):
            mode = present
            continue
        if low.startswith("members absent"):
            mode = absent
            continue
        if low.startswith("visitors") or low.startswith("welcome"):
            mode = None
            continue
        if mode is not None and ln:
            mode.append(ln)
    present = [_pc_member(x) for x in present]
    absent = [_pc_member(x) for x in absent]
    blocks: list[MinutesBlock] = []
    body = "\n".join(flat_lines)
    for m in _ORDER_RE.finditer(body):
        chunk = m.group(2)
        first_para = squash(chunk.split("\n\n")[0])
        title = squash(re.split(r"(?<=\))\s|\n[A-Z][a-z]+ (?:II )?[A-Z][a-z]+ presented", chunk)[0])
        cases = ["-".join(c) for c in CASE_RE.findall(title)]
        motions = list(_PC_MOTION_RE.finditer(chunk))
        outcome = None
        if motions:
            # The last motion that carried decides the item; a motion that died
            # or failed before it does not.
            mm = next(
                (x for x in reversed(motions) if x.group(3).lower().startswith("passed")),
                motions[-1],
            )
            verb = mm.group(1).lower()
            result = mm.group(3).lower()
            carried = result.startswith("passed")
            deferred = defer_outcome(mm.group(0), carried)
            if deferred:
                status, label = deferred
            elif verb == "deny":
                status = "failed" if carried else "see_source"
                label = "Denied" if carried else "Motion to deny failed (see minutes)"
            else:
                status = "passed" if carried else "failed"
                label = "Approved" if carried else "Failed"
            vote_kind = "unanimous" if "unanimous" in result else None
            yes = no = None
            if mm.group(4) and mm.group(5):
                vote_kind = "tally"
                if carried and verb == "approve":
                    yes, no = int(mm.group(4)), int(mm.group(5))
            if vote_kind == "unanimous":
                label += ", unanimous"
            movers = [x for x in _MOVER_RE.finditer(chunk) if x.start() <= mm.start()]
            start = movers[-1].start() - 1 if movers else chunk.rfind(".", 0, mm.start())
            outcome = ParsedOutcome(
                status=status,
                label=label,
                vote_kind=vote_kind,
                yes=yes,
                no=no,
                as_written=squash(chunk[start + 1 : mm.end()]) + ".",
            )
        blocks.append(
            MinutesBlock(
                section="Order of Business",
                number=m.group(1).lower(),
                title=title or first_para,
                text=squash(chunk),
                case_numbers=cases,
                outcome=outcome,
            )
        )
    return present, absent, blocks


# ---------------------------------------------------------------------------
# Matching minutes to agenda items
# ---------------------------------------------------------------------------


def match_blocks(
    items: list[ParsedItem], blocks: list[MinutesBlock], threshold: float = 0.55
) -> dict[str, MinutesBlock]:
    """Map agenda item_key -> minutes block. Two signals must agree.

    Council: same section and number AND title similarity >= threshold.
    Planning Commission: same case number (digits part; the prefix can differ
    between agenda and minutes) AND title similarity >= threshold - 0.15.
    Each block is used at most once; ambiguous items are left unmatched.
    """
    out: dict[str, MinutesBlock] = {}
    used: set[int] = set()
    for it in items:
        if not it.number:
            continue
        best: tuple[float, int] | None = None
        for bi, b in enumerate(blocks):
            if bi in used:
                continue
            if it.case_numbers and b.case_numbers:
                digits_a = {c.split("-", 1)[1] for c in it.case_numbers}
                digits_b = {c.split("-", 1)[1] for c in b.case_numbers}
                if not digits_a & digits_b:
                    continue
                need = threshold - 0.15
            else:
                if b.section != it.section or (b.number or "").lower() != (it.number or "").lower():
                    continue
                need = threshold
            score = max(similarity(it.title, b.title), similarity(squash(it.text), b.title))
            if score >= need and (best is None or score > best[0]):
                best = (score, bi)
        if best is not None:
            used.add(best[1])
            out[it.item_key] = blocks[best[1]]
    return out


# ---------------------------------------------------------------------------
# Council roster page
# ---------------------------------------------------------------------------


@dataclass
class RosterMember:
    full_name: str
    seat_kind: str | None
    seat_number: str | None
    seat_label: str | None
    role: str | None = None


def parse_council_roster(html: str) -> tuple[str | None, list[RosterMember]]:
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text("\n")
    lines = [squash(x) for x in text.splitlines() if squash(x)]
    schedule = None
    for i, ln in enumerate(lines):
        if ln.lower().startswith("meets the"):
            when = ln
            t = lines[i - 1] if i and re.search(r"\d\s*[ap]\.m\.", lines[i - 1]) else None
            schedule = f"{when}, {t}" if t else when
            break
    members: list[RosterMember] = []
    for i, ln in enumerate(lines):
        m = re.match(r"^,?\s*Ward\s+(\d+),\s*Position\s+(\d+)$", ln)
        if m and i > 0:
            members.append(
                RosterMember(
                    full_name=lines[i - 1].rstrip(","),
                    seat_kind="ward",
                    seat_number=m.group(1),
                    seat_label=f"Ward {m.group(1)}, Position {m.group(2)}",
                    role="Council Member",
                )
            )
    return schedule, members


def parse_mayor(html: str) -> str | None:
    """The mayor's name from the City Council Members page, which lists
    "Fred Teague" then "Mayor, City of Russellville" above the council."""
    soup = BeautifulSoup(html, "html.parser")
    lines = [squash(x) for x in soup.get_text("\n").splitlines() if squash(x)]
    for i, ln in enumerate(lines):
        if re.fullmatch(r"Mayor,\s*City of Russellville", ln) and i > 0:
            name = lines[i - 1]
            if re.fullmatch(r"[A-Z][\w.'-]+(?: [A-Z][\w.'-]+){1,3}", name):
                return name
    return None
