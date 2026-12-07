"""Parsers for the Blytheville City Council (cityofblytheville.gov).

Pure functions only: HTML or extracted text in, dataclasses out. The async
collector that fetches and stores lives in ``ingest.py``.

Sources:
- /government/agendas-minutes: one table for every city board. City Council
  rows carry data-category="4". An agenda and its minutes are separate rows,
  each linking one PDF or Word (.docx) file. Older rows say "Agenda for
  <meeting date>"; newer rows show only the posting date, so the meeting date
  comes from the document itself.
- Agendas: standing lines (call to order, approval of minutes, committee
  reports) and numbered business items ("1. ORDINANCE: ...") under OLD
  BUSINESS and NEW BUSINESS.
- Minutes: each ordinance or resolution under its own "ORDINANCE NO. 2090"
  heading, followed by its motions. A motion names who made and seconded it
  and gives the vote as a count ("vote 6/0"). Members are named only when they
  voted no or abstained; there is no roll call.
- /government/city-council: the six council members with ward and position.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, time
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from ..parsing import defer_outcome, find_date, find_time, similarity, squash
from .civicplus import ParsedItem, ParsedOutcome

COUNCIL_CATEGORY = "4"

# ---------------------------------------------------------------------------
# Word documents
# ---------------------------------------------------------------------------

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def docx_text(content: bytes) -> str:
    """Paragraph text of a .docx, one paragraph per line (stdlib only)."""
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        root = ElementTree.fromstring(z.read("word/document.xml"))
    out: list[str] = []
    for p in root.iter(f"{_W}p"):
        parts: list[str] = []
        for el in p.iter():
            if el.tag == f"{_W}t":
                parts.append(el.text or "")
            elif el.tag == f"{_W}tab":
                parts.append("\t")
            elif el.tag in (f"{_W}br", f"{_W}cr"):
                parts.append("\n")
        out.append("".join(parts))
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Agendas & Minutes list page
# ---------------------------------------------------------------------------


@dataclass
class ListRow:
    url: str
    title: str
    # The meeting date the row is filed under, or the date in its title.
    row_date: date | None
    posted: date | None
    is_minutes: bool
    year: int


_NUM_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
_SHORT_DATE = re.compile(r"\b([A-Z][a-z]{2,8})\.?\s+(\d{1,2}),\s*(\d{4})\b")


def _num_date(text: str) -> date | None:
    m = _NUM_DATE.search(text)
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
    except ValueError:
        return None


def _any_date(text: str) -> date | None:
    """ "September 14, 2026", "Sep 12, 2025" or "9/14/2026"."""
    d = find_date(text)
    if d:
        return d
    m = _SHORT_DATE.search(text)
    if m:
        for fmt in ("%b %d %Y", "%B %d %Y"):
            try:
                return datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", fmt).date()
            except ValueError:
                continue
    return _num_date(text)


def parse_list(html: str, from_year: int) -> list[ListRow]:
    """City Council rows from from_year on, in page order."""
    soup = BeautifulSoup(html, "html.parser")
    out: list[ListRow] = []
    for tr in soup.select("tr[data-agenda-item]"):
        if tr.get("data-category") != COUNCIL_CATEGORY:
            continue
        try:
            year = int(tr.get("data-year") or 0)
        except ValueError:
            continue
        if year < from_year:
            continue
        link = tr.select_one("td.agenda-title a[href]") or tr.select_one("a.agenda-doc-link")
        if link is None:
            continue
        title = squash(link.get_text(" "))
        strong = tr.select_one("td.agenda-date strong")
        filed = squash(strong.get_text(" ")) if strong else ""
        posted_el = tr.select_one("span.agenda-posted")
        posted_text = squash(posted_el.get_text(" ")) if posted_el else ""
        if filed.lower().startswith("agenda for"):
            row_date = _any_date(filed)
            posted = _any_date(posted_text)
        else:
            # Newer rows show only the posting date; the title names the meeting.
            row_date = _any_date(title)
            posted = _any_date(filed)
        out.append(
            ListRow(
                url=link["href"],
                title=title,
                row_date=row_date,
                posted=posted,
                is_minutes="minutes" in title.lower(),
                year=year,
            )
        )
    return out


def meeting_key(d: date, special: bool) -> str:
    return f"{d.isoformat()}-special" if special else d.isoformat()


# ---------------------------------------------------------------------------
# Agendas
# ---------------------------------------------------------------------------


@dataclass
class BlyAgenda:
    meeting_date: date
    start_time: time | None
    special: bool
    title: str
    location: str | None
    items: list[ParsedItem]


_SECTION = re.compile(r"^(OLD BUSINESS|NEW BUSINESS)\s*:?\s*$", re.I)
_NUMBERED = re.compile(r"^(\d{1,2})\.\s+(\S.*)$")
_STOP = re.compile(r"^(ADJOURNMENT|ADJOURN)\b", re.I)
_STANDING = {
    "APPROVAL OF MINUTES": ("minutes", "Approval of Minutes"),
    "APPROVAL OF FINANCIAL REPORTS": ("financial-reports", "Approval of Financial Reports"),
}


def _lines(text: str) -> list[str]:
    return [squash(x) for x in text.replace("\f", "\n").splitlines()]


def _header_date(text: str) -> date | None:
    # "December 16 , 2025 - 5:00 P.M." has a space before the comma.
    head = re.sub(r"\s+,", ",", squash(text[:1500]))
    return find_date(head)


def _is_special(head: str) -> bool:
    return bool(re.search(r"\bspecial\b", head, re.I))


def _kind_of(title: str) -> str:
    return "action"


def parse_agenda(text: str) -> BlyAgenda | None:
    lines = _lines(text)
    start = next((i for i, ln in enumerate(lines) if re.match(r"^CALL TO ORDER\b", ln, re.I)), None)
    if start is None:
        return None
    head = " ".join(ln for ln in lines[:start] if ln)
    meeting_date = _header_date(head)
    if meeting_date is None:
        return None
    special = _is_special(head)
    location = None
    for i, ln in enumerate(lines[:start]):
        if _header_date(ln) is not None:
            location = next((x for x in lines[i + 1 : start] if x), None)
            break
    items: list[ParsedItem] = []
    section: str | None = None
    current: list[str] | None = None

    def close() -> None:
        nonlocal current
        if current is None:
            return
        number, body = current[0], squash(" ".join(current[1:]))
        items.append(
            ParsedItem(
                item_key=f"item-{number}",
                ordinal=len(items) + 1,
                section=section,
                number=number,
                kind=_kind_of(body),
                title=body,
                text=body,
            )
        )
        current = None

    for ln in lines[start:]:
        if not ln:
            close()
            continue
        if _STOP.match(ln):
            close()
            break
        sec = _SECTION.match(ln)
        if sec:
            close()
            section = sec.group(1).title()
            continue
        num = _NUMBERED.match(ln)
        if num:
            close()
            current = [num.group(1), num.group(2)]
            continue
        if current is not None:
            current.append(ln)
            continue
        standing = _STANDING.get(ln.upper().rstrip(" :"))
        if standing:
            key, title = standing
            items.append(
                ParsedItem(
                    item_key=key,
                    ordinal=len(items) + 1,
                    section=None,
                    number=None,
                    kind="procedural",
                    title=title,
                    text=title,
                )
            )
    close()
    kind = "Special City Council Meeting" if special else "Regular City Council Meeting"
    return BlyAgenda(
        meeting_date=meeting_date,
        start_time=find_time(head),
        special=special,
        title=kind,
        location=location,
        items=items,
    )


# ---------------------------------------------------------------------------
# Minutes
# ---------------------------------------------------------------------------


@dataclass
class BlyMinutes:
    meeting_date: date
    start_time: time | None
    special: bool
    absent: list[str]
    items: list[ParsedItem]
    outcomes: dict[str, ParsedOutcome] = field(default_factory=dict)


_HEADING = re.compile(r"^(ORDINANCE|RESOLUTION)\s+NO\.?\s*([\w-]*)\s*$", re.I)
# A line that closes the last ordinance or resolution block.
_BLOCK_END = re.compile(
    r"^(The Mayor (?:called|presented|took|asked|wished|recognized|announced|read)\b"
    r"|There being no further business|At this time\b)",
    re.I,
)
_MOTION = re.compile(r"\bmade the motion\b", re.I)
_VOTE = re.compile(r"\b(?:the\s+)?vote(?:\s+was)?\s*\(?(\d{1,2})\s*/\s*(\d{1,2})\)?", re.I)
_PURPOSE = re.compile(r"\bto\s+(\w+)", re.I)
_DECIDES = re.compile(r"^(adopt|approve|accept|pass|award|authorize|ratify|confirm)", re.I)
_TIE_YES = re.compile(r"\bMayor (?:placed a yes vote|voted yes|voted in favor|cast a yes)", re.I)
_PASSED = re.compile(r"\b(?:Ordinance|Resolution|Motion) (?:was )?passed\b", re.I)
_FAILED = re.compile(
    r"\b(?:does|did) not pass\b|\bfailed\b|\bMayor did not vote\b|\bvoted no\b(?=[^.]*Mayor)",
    re.I,
)


@dataclass
class _Motion:
    start: int
    end: int
    purpose: str
    yes: int
    no: int
    text: str


def _sentence_start(flat: str, pos: int) -> int:
    i = flat.rfind(". ", 0, pos)
    return 0 if i < 0 else i + 2


def _motions(flat: str) -> list[_Motion]:
    """Each "X made the motion, seconded by Y ..., vote N/N" with its count."""
    found = list(_MOTION.finditer(flat))
    out: list[_Motion] = []
    for n, m in enumerate(found):
        limit = found[n + 1].start() if n + 1 < len(found) else len(flat)
        vote = _VOTE.search(flat, m.end(), limit)
        if vote is None:
            continue
        start = _sentence_start(flat, m.start())
        stop = flat.find(".", vote.end())
        stop = len(flat) if stop < 0 or stop > limit else stop + 1
        # "seconded by Moore to adopt the Resolution, vote 6/0" or
        # "seconded by McAdoo-Brothers, vote 5/0 to amend the agenda".
        between = flat[m.end() : stop]
        between = re.sub(r"^.*?\bseconded by\s+[\w.'\u2019\- \u2013]+?(?=,|\s+to\b|$)", "", between)
        purpose = _PURPOSE.search(between)
        out.append(
            _Motion(
                start=start,
                end=stop,
                purpose=purpose.group(1).lower() if purpose else "",
                yes=int(vote.group(1)),
                no=int(vote.group(2)),
                text=flat[start:stop].strip(),
            )
        )
    return out


def _abstained(motion_text: str) -> bool:
    return bool(re.search(r"\babstain", motion_text, re.I)) and not re.search(
        r"\bvoting no\b", motion_text, re.I
    )


def parse_outcome(body: str) -> ParsedOutcome | None:
    """The decisive motion in one block of minutes, as a count.

    The deciding motion is the last one to adopt, approve, accept or pass the
    item (a later motion on the emergency clause does not decide it). A block
    whose only motion has no stated purpose ("Jones made the motion, seconded
    by Moore, the vote was 5/0.") is read as that motion. Readings and motions
    to suspend the rules decide nothing; a block with only those gets no
    outcome.
    """
    flat = squash(body)
    motions = _motions(flat)
    if not motions:
        return None
    decisive = [m for m in motions if _DECIDES.match(m.purpose)]
    if decisive:
        mo = decisive[-1]
    elif len(motions) == 1 and not motions[0].purpose:
        mo = motions[0]
    else:
        tabled = [m for m in motions if m.purpose.startswith("tabl")]
        if not tabled:
            return _reading(motions)
        mo = tabled[-1]
    # The sentences after the vote say how a tie was broken.
    nxt = [m.start for m in motions if m.start > mo.start]
    tail_end = nxt[0] if nxt else len(flat)
    as_written = flat[mo.start : tail_end].strip()
    yes, no = mo.yes, mo.no
    abstain = None
    if _abstained(mo.text):
        no, abstain = 0, mo.no
    tail = flat[mo.end : tail_end]
    mayor_yes = yes == no and bool(_TIE_YES.search(tail))
    if _PASSED.search(tail) or mayor_yes:
        carried = True
    elif _FAILED.search(tail):
        carried = False
    else:
        carried = yes > no
    deferred = defer_outcome(f"to {mo.purpose}", carried) if mo.purpose else None
    if deferred:
        status, label = deferred
    elif carried:
        status = "passed"
        label = "Passed on the Mayor's tie-breaking vote" if mayor_yes else "Passed"
    else:
        status, label = "failed", "Failed"
    return ParsedOutcome(
        status=status,
        label=label,
        vote_kind="tally",
        yes=yes,
        no=no,
        abstain=abstain,
        as_written=as_written,
    )


_READING = re.compile(r"\bfor the (first|second|third) time\b", re.I)


def _reading(motions: list[_Motion]) -> ParsedOutcome | None:
    """An ordinance only read this meeting ("Ordinance did not go to third reading")."""
    reads = [(m, _READING.search(m.text)) for m in motions if m.yes > m.no]
    reads = [(m, r) for m, r in reads if r]
    if not reads:
        return None
    mo, r = reads[-1]
    return ParsedOutcome(
        status="see_source",
        label=f"Read for the {r.group(1).lower()} time",
        vote_kind="tally",
        yes=mo.yes,
        no=mo.no,
        as_written=mo.text,
    )


def _absent(flat: str) -> list[str]:
    m = re.search(
        r"Council Members?\s+([A-Z][^.]*?(?:Jr\.|Sr\.)?[^.]*?),?\s+(?:was|were) absent", flat
    )
    if not m:
        return []
    names = re.split(r",\s*(?:and\s+)?|\s+and\s+", m.group(1))
    out: list[str] = []
    for n in names:
        n = n.strip(" ,")
        if not n:
            continue
        if re.fullmatch(r"(?:Jr|Sr|II|III)\.?", n) and out:
            out[-1] = f"{out[-1]}, {n}"
        else:
            out.append(n)
    return out


def _paragraph_motion(flat: str, lead: re.Pattern[str]) -> str | None:
    """The text from a lead phrase to the end of its first counted motion."""
    m = lead.search(flat)
    if not m:
        return None
    vote = _VOTE.search(flat, m.end(), m.end() + 600)
    if vote is None:
        return None
    stop = flat.find(".", vote.end())
    return flat[m.start() : stop + 1 if stop >= 0 else len(flat)]


_MINUTES_LEAD = re.compile(r"approval of (?:the )?minutes", re.I)
_REPORTS_LEAD = re.compile(r"approval of (?:the )?financial reports?", re.I)
_TITLE_PREFIX = re.compile(r"^(?:AN? )?(?:ORDINANCE|RESOLUTION)\s*:?\s*", re.I)


def parse_minutes(text: str) -> BlyMinutes | None:
    lines = _lines(text)
    head = " ".join(lines[:12])
    if not re.search(r"\bMINUTES\b", head, re.I):
        return None
    meeting_date = _header_date(head)
    if meeting_date is None:
        return None
    flat_all = squash(text)
    items: list[ParsedItem] = []
    outcomes: dict[str, ParsedOutcome] = {}

    preamble_end = next((i for i, ln in enumerate(lines) if _HEADING.match(ln)), len(lines))
    preamble = squash(" ".join(lines[:preamble_end]))
    for key, title, lead in (
        ("minutes", "Approval of Minutes", _MINUTES_LEAD),
        ("financial-reports", "Approval of Financial Reports", _REPORTS_LEAD),
    ):
        para = _paragraph_motion(preamble, lead)
        if para is None:
            continue
        oc = parse_outcome(para)
        if oc is None:
            continue
        items.append(
            ParsedItem(
                item_key=key,
                ordinal=len(items) + 1,
                section=None,
                number=None,
                kind="procedural",
                title=title,
                text=title,
            )
        )
        outcomes[key] = oc

    i = preamble_end
    blank_numbers = 0
    while i < len(lines):
        h = _HEADING.match(lines[i])
        if not h:
            i += 1
            continue
        kind_word = h.group(1).title()
        number = h.group(2).strip("_-") or None
        j = i + 1
        title_lines: list[str] = []
        while j < len(lines) and (not lines[j] or not re.search(r"[a-z]", lines[j])):
            if _HEADING.match(lines[j]):
                break
            if lines[j]:
                title_lines.append(lines[j])
            elif title_lines:
                j += 1
                break
            j += 1
        body_lines: list[str] = []
        while j < len(lines) and not _HEADING.match(lines[j]) and not _BLOCK_END.match(lines[j]):
            body_lines.append(lines[j])
            j += 1
        title = squash(" ".join(title_lines))
        if number:
            key = f"{kind_word.lower()}-{number}"
        else:
            blank_numbers += 1
            key = f"{kind_word.lower()}-unnumbered-{blank_numbers}"
        body = squash(" ".join(body_lines))
        items.append(
            ParsedItem(
                item_key=key,
                ordinal=len(items) + 1,
                section=None,
                number=number,
                kind="action",
                title=f"{kind_word.upper()}: {_TITLE_PREFIX.sub('', title)}",
                text=body,
            )
        )
        oc = parse_outcome(body)
        if oc is not None:
            outcomes[key] = oc
        i = j
    absent = _absent(flat_all)
    if absent:
        for oc in outcomes.values():
            oc.absent = len(absent)
    return BlyMinutes(
        meeting_date=meeting_date,
        start_time=find_time(head),
        special=_is_special(head),
        absent=absent,
        items=items,
        outcomes=outcomes,
    )


def _kind_word(title: str) -> str | None:
    m = re.match(r"^(ORDINANCE|RESOLUTION)\b", title.strip(), re.I)
    return m.group(1).lower() if m else None


def _core(title: str) -> str:
    return _TITLE_PREFIX.sub("", squash(title))


def match_minutes(
    agenda: list[ParsedItem], minutes: list[ParsedItem], threshold: float = 0.6
) -> dict[str, str]:
    """Map minutes item_key -> agenda item_key for the same question.

    Standing items match by key. Ordinances and resolutions match by kind and
    title; pairs are taken best first, so two near-identical titles (two bond
    ordinances, two liens) go to the closer one, with agenda order breaking ties.
    """
    out: dict[str, str] = {}
    agenda_keys = {a.item_key for a in agenda}
    for m in minutes:
        if m.kind == "procedural" and m.item_key in agenda_keys:
            out[m.item_key] = m.item_key
    pairs: list[tuple[float, int, str, str]] = []
    for mi, m in enumerate(minutes):
        if m.kind == "procedural":
            continue
        for ai, a in enumerate(agenda):
            if a.kind == "procedural" or _kind_word(a.title) != _kind_word(m.title):
                continue
            score = similarity(_core(a.title), _core(m.title))
            if score >= threshold:
                pairs.append((-score, abs(mi - ai), m.item_key, a.item_key))
    used: set[str] = set(out.values())
    for _, _, mkey, akey in sorted(pairs):
        if mkey in out or akey in used:
            continue
        out[mkey] = akey
        used.add(akey)
    return out


# ---------------------------------------------------------------------------
# Roster (/government/city-council)
# ---------------------------------------------------------------------------

_ROMAN = {"I": "1", "II": "2", "III": "3", "IV": "4", "V": "5"}


@dataclass
class RosterMember:
    full_name: str
    seat_number: str
    position: str


def parse_roster(html: str) -> list[RosterMember]:
    """ "Linda Moore, Ward I: Precincts 1A ... Position 1" entries under Members."""
    soup = BeautifulSoup(html, "html.parser")
    out: list[RosterMember] = []
    for li in soup.select("li"):
        text = squash(li.get_text(" "))
        m = re.match(r"^(.+?)\s*,\s*Ward\s+([IVX]+|\d+)\s*:.*?\bPosition\s+(\d+)\s*$", text, re.I)
        if not m:
            continue
        ward = m.group(2).upper()
        out.append(
            RosterMember(
                full_name=m.group(1).strip(),
                seat_number=_ROMAN.get(ward, ward),
                position=m.group(3),
            )
        )
    return out
