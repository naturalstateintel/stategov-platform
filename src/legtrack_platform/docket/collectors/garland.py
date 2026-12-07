"""Parsers for Garland County bodies (CivicPlus AgendaCenter sites).

Pure functions only: text or HTML in, dataclasses out. The collectors that
fetch and store live in ``docket/garland.py``.

Sources:
- Hot Springs Board of Directors (hotspringsar.gov AgendaCenter, category 1).
  Since January 2026 each posting is a "Board Packet" PDF: the agenda, then the
  DRAFT minutes of the previous meeting(s), then the item documents. 2025
  postings are the agenda alone, and the approved minutes are scanned PDFs
  (OCR). Minutes list each director's vote on items decided by roll call.
  Items are keyed by their resolution or ordinance number (R-26-182), since the
  minutes renumber items.
- Hot Springs Planning Commission (same site, category 2). Agendas are text or
  scanned PDFs keyed by case number (RZ-26-191); minutes are scanned PDFs that
  name each commissioner's vote ("Ayes: Commissioner ...").
- Garland County Quorum Court (garlandcounty.org AgendaCenter, category 2).
  Each posting is a packet: the agenda, then the DRAFT minutes of the previous
  meeting with each justice's vote on resolutions and ordinances.

Everything is read as written. A vote whose names do not add up to the total
the minutes print is kept as counts without names.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, time

from bs4 import BeautifulSoup

from ..parsing import defer_outcome, find_date, find_time, similarity, squash
from .civicplus import ParsedItem, ParsedOutcome

# Resolution, ordinance or special-meeting item number as the city prints it.
LEG_RE = re.compile(r"\b((?:R|O|SP)-\d{2}-\d{1,3})\b")
# Planning case numbers: RZ-26-191, PS-26-146, CU-25-142, PD-25-140.
HS_CASE_RE = re.compile(r"\b([A-Z]{2})-(\d{2}-\d{2,4})\b")
# Garland County resolutions and ordinances: R-26-18, O-26-12.
QC_LEG_RE = re.compile(r"^([RO]-\d{2}-\d{1,3})\s+(.*)$")


def clean(text: str) -> str:
    """Normalize ligatures and quotes, and drop form feeds."""
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\f", "\n")
    return text.translate(
        str.maketrans({"\u201c": '"', "\u201d": '"', "\u2019": "'", "\u2018": "'"})
    )


@dataclass
class GcAgenda:
    meeting_date: date
    start_time: time | None
    location_name: str | None
    location_address: str | None
    items: list[ParsedItem]


@dataclass
class GcMinutes:
    meeting_date: date
    start_time: time | None
    special: bool
    # Outcomes by item_key (the resolution, ordinance or case number).
    outcomes: dict[str, ParsedOutcome] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Shared: footers and item numbering
# ---------------------------------------------------------------------------

_PAGE_RE = re.compile(r"^(?:Page\s+)?\d+\s+of\s+\d+$|^Page\s+\d+(?:\s+\d+)?$|^\d{1,3}$", re.I)
_DATE_ONLY_RE = re.compile(r"^(?:Board of Directors\s+)?[A-Z][a-z]+ \d{1,2}, \d{4}$")
_PAGE_REF_RE = re.compile(r"^\d{1,3}(?:\s*-\s*\d{1,3})?\s*>?$")
_NUMBERED_RE = re.compile(r"^(?:\d{1,3}(?:\s*-\s*\d{1,3})?\s+)?(\d{1,2})\.\s+(\S.*)$")
_LETTERED_RE = re.compile(r"^[A-Z][a-z]?\.\s+[A-Z][A-Z'&,/ -]{3,}$")


def _is_footer(s: str) -> bool:
    return bool(_PAGE_RE.match(s) or _DATE_ONLY_RE.match(s) or s in ("Board of Directors", "DATE:"))


def _title_case_kind(title: str) -> str:
    if re.match(r"(Interview|Presentation|Recognition|Report)\b", title, re.I):
        return "info"
    return "action"


def _leg_number(text: str) -> str | None:
    m = LEG_RE.search(text[:80])
    return m.group(1) if m else None


def _dedupe(items: list[ParsedItem]) -> list[ParsedItem]:
    seen: dict[str, int] = {}
    for it in items:
        n = seen.get(it.item_key, 0) + 1
        seen[it.item_key] = n
        if n > 1:
            it.item_key = f"{it.item_key}#{n}"
    return items


# ---------------------------------------------------------------------------
# Hot Springs Board of Directors: agenda
# ---------------------------------------------------------------------------

_BOARD_SECTIONS = {
    "CONSENT AGENDA SECTION": "Consent Agenda",
    "CONSENT AGENDA": "Consent Agenda",
    "OLD BUSINESS": "Old Business",
    "NEW BUSINESS": "New Business",
    "PUBLIC HEARING": "Public Hearing",
    "PUBLIC HEARINGS": "Public Hearing",
}
_BOARD_STOP = re.compile(
    r"^(PUBLIC COMMENTARY|EXECUTIVE SESSION|RECONVENE\b.*|MINUTES)$|^[A-Z][a-z]?\.\s+[A-Z]"
)


def parse_board_agenda(text: str) -> GcAgenda | None:
    """The agenda at the top of a Hot Springs board posting (packet or agenda alone)."""
    lines = [squash(ln) for ln in clean(text).splitlines()]
    try:
        start = next(i for i, s in enumerate(lines[:12]) if s == "AGENDA")
    except StopIteration:
        return None
    head = [s for s in lines[start + 1 : start + 6] if s]
    date_line = next((s for s in head if find_date(s)), None)
    if date_line is None:
        return None
    where = head[head.index(date_line) + 1] if head.index(date_line) + 1 < len(head) else None
    address = None
    if where and re.search(r"\d+\s+\w+", where):
        # "Board Chambers, 133 Convention Boulevard"
        m = re.search(r"\b(\d+\s+.+)$", where)
        address = m.group(1) if m else None

    raw: list[dict] = []
    section: str | None = None
    current: dict | None = None
    for s in lines[start + 1 :]:
        if not s or _is_footer(s) or _PAGE_REF_RE.match(s):
            continue
        if s == "MINUTES":
            break
        if s in _BOARD_SECTIONS:
            section, current = _BOARD_SECTIONS[s], None
            continue
        if _BOARD_STOP.match(s):
            section, current = None, None
            continue
        m = _NUMBERED_RE.match(s)
        if m and section is not None:
            current = {"number": m.group(1), "section": section, "lines": [m.group(2)]}
            raw.append(current)
        elif current is not None:
            current["lines"].append(s)

    items: list[ParsedItem] = []
    for r in raw:
        title = squash(" ".join(r["lines"]))
        leg = _leg_number(title)
        items.append(
            ParsedItem(
                item_key=leg or f"agenda:{r['number']}",
                ordinal=len(items) + 1,
                section=r["section"],
                number=r["number"],
                kind=_title_case_kind(re.sub(r"^SP-\d{2}-\d+\s+", "", title)),
                title=title,
                text=title,
                case_numbers=[leg] if leg else [],
            )
        )
    return GcAgenda(
        meeting_date=find_date(date_line),
        start_time=find_time(date_line),
        location_name=where,
        location_address=address,
        items=_dedupe(items),
    )


# ---------------------------------------------------------------------------
# Hot Springs Board of Directors: minutes (draft in a packet, or OCR)
# ---------------------------------------------------------------------------

_MIN_HEAD_RE = re.compile(r"^Board of Directors (?:Special )?Meeting$", re.I)
_SIGNATURE_RE = re.compile(r"^_{8,}")
_MIN_SECTIONS = re.compile(
    r"^(CONSENT AGENDA SECTION|CONSENT AGENDA|OLD BUSINESS|NEW BUSINESS|PUBLIC HEARINGS?"
    r"|EXECUTIVE SESSION|RECONVENE.*|PUBLIC COMMENTARY)$"
)
# "16. Consider Resolution R-26-153", "3. SP-26-09 Interview ...". OCR text
# reads the number as "1," or "2s", drops it, or reads O-26-34 as "0-26-34".
_MIN_ITEM_RE = re.compile(
    r"^(?:(\d{1,2})\s?[.,:;s]?\s+)?(?:(?:Consider|Approve)\s+(?:Resolution|Ordinance)\s+"
    r"([RO0]-\d{2}-\d{1,3})|(SP-\d{2}-\d{1,3}))\b"
)
# "Motion passed 5-0", "the motion to table passed 5-0", "Motion failed 3-2".
_RESULT_RE = re.compile(
    r"\b(?:motion|Motion)(?:\s+to\s+([A-Za-z ]+?))?\s+(passed|failed|carried|unanimously carried)"
    r"(?:\s+(\d{1,2})\s*-\s*(\d{1,2}))?",
)
_AYE_RE = re.compile(
    r'voted\s*"aye"\s*,?\s*(.*?)\s*,?\s*total\s+(\d+)\s*\.?\s*Voting\s*"no"\s*,?\s*(.*?)\s*,?\s*'
    r"total\s+(\d+)",
    re.I | re.S,
)
_VOTE_ON_RE = re.compile(r"vote on the Motion to ([A-Za-z ]+?)(?:;|,|\s+and\b)", re.I)
_TITLE_WORD = re.compile(r"^(?:Directors?|Mayor|Vice Mayor)\s+", re.I)


def _split_board_names(text: str) -> list[str]:
    text = re.sub(r"(\w)-\s+(\w)", r"\1-\2", squash(text))
    if re.fullmatch(r"none\.?", text.strip(), re.I) or not text.strip():
        return []
    parts = re.split(r",\s*|\s+and\s+", text)
    out: list[str] = []
    for p in parts:
        p = p.strip(" .")
        while _TITLE_WORD.match(p):
            p = _TITLE_WORD.sub("", p)
        if p:
            out.append(p)
    return out


def _board_roll(seg: str) -> tuple[list[tuple[str, str]], int, int] | None:
    m = _AYE_RE.search(seg)
    if not m:
        return None
    ayes = _split_board_names(m.group(1))
    noes = _split_board_names(m.group(3))
    total_yes, total_no = int(m.group(2)), int(m.group(4))
    # A missing comma ("Directors Beard Dobbs-Smith") joins two names.
    if len(ayes) != total_yes:
        ayes = [w for a in ayes for w in a.split()]
    if len(noes) != total_no:
        noes = [w for a in noes for w in a.split()]
    roll = [(n, "yes") for n in ayes] + [(n, "no") for n in noes]
    if len(ayes) != total_yes or len(noes) != total_no:
        roll = []
    return roll, total_yes, total_no


def _board_outcome(seg: str) -> ParsedOutcome | None:
    """The outcome of one minutes item: the last vote the minutes print."""
    flat = re.sub(r"(\w)-\s+(\w)", r"\1-\2", squash(seg))
    results = list(_RESULT_RE.finditer(flat))
    if not results:
        return None
    last = results[-1]
    word = last.group(2).lower()
    carried = word != "failed"
    # Which motion the last vote decided: "Motion to Table passed 4-1", "called
    # for a vote on the Motion to Table", "the motion to table passed".
    motion = last.group(1)
    if not motion:
        on = [m for m in _VOTE_ON_RE.finditer(flat) if m.start() < last.start()]
        motion = on[-1].group(1) if on else "Adopt"
    motion = motion.strip().lower()
    # as_written: from the paragraph that opened the vote through the result.
    starts = [
        m.start()
        for m in re.finditer(r"(Roll Call:|Voice Vote:|Motion to [A-Z][\w ]*:)", flat)
        if m.start() < last.start()
    ]
    start = starts[-1] if starts else max(flat.rfind(". ", 0, last.start()) + 2, 0)
    as_written = flat[start : last.end()].strip()
    if not as_written.endswith("."):
        as_written += "."
    # A tabling motion names the date it moves to; that sentence comes earlier.
    motion_text = as_written
    if motion.startswith(("table", "postpone", "defer", "withdraw")):
        para = [m for m in re.finditer(r"Motion to (?:Table|Postpone|Defer|Withdraw)\w*:", flat)]
        if para:
            motion_text = flat[para[-1].end() : last.end()]
        deferred = defer_outcome("to " + motion + " " + motion_text, carried)
    else:
        deferred = None
    yes = int(last.group(3)) if last.group(3) else None
    no = int(last.group(4)) if last.group(4) else None
    if deferred:
        status, label = deferred
    elif motion.startswith(("adopt", "approve")):
        status = "passed" if carried else "failed"
        label = "Passed" if carried else "Failed"
        if carried and re.search(r"Motion to Adopt as Amended|motion to amend passed", flat, re.I):
            label = "Passed as amended"
    else:
        # A vote on some other motion (suspend the rules, amend) with no
        # adopting vote after it: the item's fate is not stated.
        return None
    out = ParsedOutcome(status=status, label=label, vote_kind=None, as_written=as_written)
    tail = flat[start : last.end()]
    roll = _board_roll(tail) if "roll call" in tail.lower() or '"aye"' in tail else None
    if roll and roll[0] and status in ("passed", "failed"):
        out.roll = roll[0]
        out.vote_kind = "named"
        out.yes, out.no = roll[1], roll[2]
    elif yes is not None:
        out.vote_kind = "tally"
        out.yes, out.no = yes, no
    elif re.search(r"voice vote", tail, re.I):
        out.vote_kind = "voice"
    if out.yes is not None and out.no is not None:
        out.label = (
            f"{out.label} {out.yes}-{out.no}"
            if status in ("passed", "failed")
            else f"{out.label}, {out.yes}-{out.no}"
        )
    return out


def parse_board_minutes(text: str) -> list[GcMinutes]:
    """Each set of board minutes in a posting: a packet's draft minutes (one or
    two meetings), or one scanned set of approved minutes (OCR text)."""
    lines = [squash(ln) for ln in clean(text).splitlines()]
    heads = [
        i
        for i, s in enumerate(lines)
        if _MIN_HEAD_RE.match(s) and any(x == "MINUTES" for x in lines[max(0, i - 3) : i])
    ]
    out: list[GcMinutes] = []
    for n, h in enumerate(heads):
        date_line = next((s for s in lines[h + 1 : h + 4] if find_date(s)), None)
        if date_line is None:
            continue
        stop = heads[n + 1] if n + 1 < len(heads) else len(lines)
        end = next((j for j in range(h, stop) if _SIGNATURE_RE.match(lines[j])), stop)
        block = [s for s in lines[h + 1 : end] if s and not _is_footer(s)]
        out.append(
            GcMinutes(
                meeting_date=find_date(date_line),
                start_time=find_time(date_line),
                special="special" in lines[h].lower(),
                outcomes=_board_outcomes(block),
            )
        )
    return out


def _board_outcomes(block: list[str]) -> dict[str, ParsedOutcome]:
    outcomes: dict[str, ParsedOutcome] = {}
    section: str | None = None
    consent_motion: list[str] = []
    consent_items: list[str] = []
    current: tuple[str, list[str]] | None = None

    def close() -> None:
        nonlocal current
        if current is not None and section != "consent":
            oc = _board_outcome("\n".join(current[1]))
            if oc is not None:
                outcomes.setdefault(current[0], oc)
        current = None

    for s in block:
        sec = _MIN_SECTIONS.match(s)
        if sec or _LETTERED_RE.match(s):
            close()
            name = sec.group(1) if sec else ""
            section = "consent" if name.startswith("CONSENT") else ("business" if sec else None)
            continue
        m = _MIN_ITEM_RE.match(s)
        if m and section is not None and (m.group(1) or m.group(2)):
            close()
            key = m.group(3) or re.sub(r"^0-", "O-", m.group(2))
            if section == "consent":
                consent_items.append(key)
            else:
                current = (key, [s])
            continue
        if section == "consent" and not consent_items:
            consent_motion.append(s)
        elif current is not None:
            current[1].append(s)
    close()

    motion = squash(" ".join(consent_motion))
    r = _RESULT_RE.search(motion)
    if consent_items and r and r.group(2).lower() != "failed":
        mover = re.search(r"\b(?:Director|Mayor)\s+\S+\s+made a motion", motion)
        as_written = motion[mover.start() if mover else 0 : r.end()].strip() + "."
        label = "Passed on the consent agenda"
        oc_yes = int(r.group(3)) if r.group(3) else None
        oc_no = int(r.group(4)) if r.group(4) else None
        for key in consent_items:
            outcomes.setdefault(
                key,
                ParsedOutcome(
                    status="passed",
                    label=f"{label}, {oc_yes}-{oc_no}" if oc_yes is not None else label,
                    vote_kind="tally" if oc_yes is not None else "voice",
                    yes=oc_yes,
                    no=oc_no,
                    as_written=as_written,
                ),
            )
    return outcomes


# ---------------------------------------------------------------------------
# Hot Springs Board of Directors: roster page (/223/Board-of-Directors)
# ---------------------------------------------------------------------------


@dataclass
class Member:
    full_name: str
    role: str
    seat_kind: str
    seat_number: str | None
    seat_label: str


def parse_board_roster(html: str) -> list[Member]:
    """The mayor and six district directors, from the table of linked names."""
    soup = BeautifulSoup(html, "html.parser")
    out: list[Member] = []
    for a in soup.find_all("a", href=re.compile(r"directory\.aspx\?EID=", re.I)):
        cell = squash(a.parent.get_text(" ")) if a.parent else ""
        name = squash(a.get_text(" "))
        rest = cell[cell.find(name) + len(name) :].strip() if name in cell else cell
        if re.match(r"^,?\s*Mayor\b", rest):
            out.append(Member(name, "Mayor", "mayor", None, "Mayor"))
            continue
        d = re.match(r"^,?\s*Director\s*-?\s*District\s+(\d+)", rest)
        if d:
            out.append(Member(name, "Director", "ward", d.group(1), f"District {d.group(1)}"))
    seen: set[str] = set()
    return [m for m in out if not (m.full_name in seen or seen.add(m.full_name))]


# ---------------------------------------------------------------------------
# Hot Springs Planning Commission
# ---------------------------------------------------------------------------

_PC_SECTIONS = {
    "CONSENT AGENDA": "Consent Agenda",
    "OLD BUSINESS": "Old Business",
    "NEW BUSINESS": "New Business",
    "PUBLIC HEARINGS": "Public Hearing",
}
_PC_ITEM_RE = re.compile(
    r"^(?:\d{1,3}(?:\s*-\s*\d{1,3})?\s+)?(\d{1,2})\.\s+([A-Z]{2}-\d{2}-\d{2,4}\b.*)$"
)
# An attached staff packet: "PB-26-191 - RZ-26-191 - ... - Pdf" or the case's
# own document name, printed under the item.
_PC_ATTACH_RE = re.compile(r"^[A-Z]{2}-\d{2}-\d{2,4}\s*-")
_PC_HEADING_RE = re.compile(r"^[A-Z][A-Z' &]{3,}$")


def _case_numbers(text: str) -> list[str]:
    out: list[str] = []
    for p, n in HS_CASE_RE.findall(text):
        c = f"{p}-{n}"
        if p != "PB" and c not in out:
            out.append(c)
    return out


def parse_pc_agenda(text: str) -> GcAgenda | None:
    lines = [squash(ln) for ln in clean(text).splitlines()]
    try:
        start = next(i for i, s in enumerate(lines[:15]) if s == "AGENDA")
    except StopIteration:
        return None
    head = [s for s in lines[start + 1 : start + 6] if s]
    date_line = next((s for s in head if find_date(s)), None)
    if date_line is None:
        return None
    idx = head.index(date_line)
    where = head[idx + 1] if idx + 1 < len(head) and head[idx + 1] != "Page" else None
    address = None
    if where:
        m = re.search(r"\b(\d+\s+.+)$", where)
        address = m.group(1) if m else None

    raw: list[dict] = []
    section: str | None = None
    current: dict | None = None
    for s in lines[start + 1 :]:
        if not s or _is_footer(s) or s == "Page":
            continue
        if s in _PC_SECTIONS:
            section, current = _PC_SECTIONS[s], None
            continue
        m = _PC_ITEM_RE.match(s)
        if m:
            current = {"number": m.group(1), "section": section, "lines": [m.group(2)]}
            raw.append(current)
            continue
        if _PC_HEADING_RE.match(s) or _PC_ATTACH_RE.match(s):
            current = None
            if _PC_HEADING_RE.match(s):
                section = None
            continue
        if current is not None:
            current["lines"].append(s)

    items: list[ParsedItem] = []
    for r in raw:
        text_ = squash(" ".join(r["lines"]))
        title = re.split(r"\s\*", text_)[0].strip()
        cases = _case_numbers(title)
        items.append(
            ParsedItem(
                item_key=cases[0] if cases else f"agenda:{r['number']}",
                ordinal=len(items) + 1,
                section=r["section"],
                number=r["number"],
                kind="action",
                title=title,
                text=text_,
                case_numbers=cases,
            )
        )
    return GcAgenda(
        meeting_date=find_date(date_line),
        start_time=find_time(date_line),
        location_name=where,
        location_address=address,
        items=_dedupe(items),
    )


_PC_MIN_ITEM_RE = re.compile(r"^\d{1,2}\.\s+(?P<code>[A-Z]{2,5})-?\s?(?P<num>\d{2}-\d{2,4})\b")
# Some items are printed with no number ("SPA-26-149 - Special Use Permit ...") or with
# an OCR-damaged one ("4, RZ-26-126 - ...", "f3. RZ-25-182 - ..."). Without a cut there,
# the item above takes that item's vote. The dash after the code keeps sentences that
# only name a case ("PS-23-173 remain unchanged") inside their item.
_PC_MIN_CASE_RE = re.compile(
    r"^(?:\S{1,3}\s+)?(?P<code>[A-Z]{2,5})-\s?(?P<num>\d{2}-\d{2,4})\s*[-\u2013\u2014]"
)
_PC_MIN_HEADS = re.compile(
    r"^(Consent Agenda|Old Business|New Business|Directors Report|Adjournment|"
    r"Approval of Agenda|Approval of Minutes|Public Hearings?)$",
    re.I,
)
_MOVED_RE = re.compile(
    r"Moved by (.+?), seconded by (.+?), to (.+?)\.\s*"
    r"(Carried|Failed|Defeated|Denied|Not Carried)\b[^:]*:\s*(.*?)"
    r"(?=Moved by|$)",
    re.S,
)
# "Alternate #3 Brock Baker" is a seat title like "Commissioner". OCR can eat the
# C of "Commissioner" and leave junk in its place ("Walker,€@ommissioner").
_PC_ROLE_SPLIT = re.compile(
    r"(?:,\s*)?(?:\band\s+)?"
    r"(?:Vice Chair|Chairman|Chair|Commissioner|[^\sA-Za-z]{1,2}ommissioner|Secretary"
    r"|Alternate\s*#?\s*\d*)\s+"
)


_PC_NEXT_ITEM = re.compile(r"\s(?:\d|[A-Z]{2,5}-\d)")


def _pc_names(text: str) -> list[str]:
    names = []
    for p in _PC_ROLE_SPLIT.split(text):
        # The last name can run straight into the next item ("Bill Vowell 4.
        # MISC-25-075 ...", "Bill Vowell SPA-26-037 - ..."). Names hold no digits.
        p = _PC_NEXT_ITEM.split(p, maxsplit=1)[0]
        p = re.sub(r"[^A-Za-z' .-]+", " ", p)
        p = squash(re.sub(r"\band\s*$", "", p.strip(" ,.")))
        # OCR can run a vote list into the next paragraph; that is not a name.
        if p and len(p.split()) <= 4 and len(p) <= 40:
            names.append(p)
    return names


def _pc_vote_lists(text: str) -> dict[str, list[str]]:
    """ "Ayes: ... Nays: ... Absent: ..." -> {"yes": [...], "no": [...], ...}."""
    pos = {
        "ayes": "yes",
        "aye": "yes",
        "nays": "no",
        "nay": "no",
        "absent": "absent",
        "abstain": "abstain",
        "abstained": "abstain",
        "recused": "abstain",
    }
    out: dict[str, list[str]] = {}
    parts = re.split(r"\b(Ayes|Aye|Nays|Nay|Absent|Abstain(?:ed)?|Recused)\s*:", text)
    for label, body in zip(parts[1::2], parts[2::2], strict=False):
        out.setdefault(pos[label.lower()], []).extend(_pc_names(body))
    return out


def _canon_names(rolls: list[list[str]]) -> dict[str, str]:
    """OCR sometimes glues a stray letter to a name ("Ledante Walkerg"). Within
    one set of minutes, a spelling seen once next to a close one seen more often
    is read as that one."""
    counts: dict[str, int] = {}
    for r in rolls:
        for n in r:
            counts[n] = counts.get(n, 0) + 1
    out: dict[str, str] = {}
    for n in counts:
        best = max(
            (m for m in counts if m.split()[0] == n.split()[0] and similarity(m, n) >= 0.85),
            key=lambda m: (counts[m], -len(m)),
            default=n,
        )
        out[n] = best
    return out


def parse_pc_minutes(text: str) -> GcMinutes | None:
    lines = [squash(ln) for ln in clean(text).splitlines()]
    date_line = next((s for s in lines[:12] if find_date(s)), None)
    if date_line is None:
        return None
    blocks: list[tuple[str | None, str, list[str]]] = []
    section: str | None = None
    current: list[str] | None = None
    for s in lines:
        if not s or _is_footer(s):
            continue
        if _PC_MIN_HEADS.match(s):
            section = s.title()
            current = [s]
            blocks.append((section, "", current))
            continue
        m = _PC_MIN_ITEM_RE.match(s) or _PC_MIN_CASE_RE.match(s)
        if m:
            current = [s]
            blocks.append((section, f"{m['code']}-{m['num']}", current))
            continue
        if current is not None:
            current.append(s)
    flat_blocks = [(sec, key, squash(" ".join(b))) for sec, key, b in blocks]
    canon = _canon_names([names for _, _, t in flat_blocks for names in _pc_vote_lists(t).values()])
    outcomes: dict[str, ParsedOutcome] = {}
    # One vote covers the consent agenda. It can sit under the heading or after
    # the last consent item, so find it before giving it to the items.
    consent: ParsedOutcome | None = None
    for sec, key, t in flat_blocks:
        motions = list(_MOVED_RE.finditer(t)) if sec == "Consent Agenda" else []
        if motions and (not key or "consent agenda" in motions[-1].group(3).lower()):
            consent = _pc_outcome(t, canon) or consent
    for sec, key, t in flat_blocks:
        if not key:
            continue
        oc = _pc_outcome(t, canon)
        if oc is None:
            # "*Item deferred by the applicant ...*", not a plat condition such as
            # "sidewalks ... are deferred until such time as each lot develops".
            dm = re.search(r"\*?\s*([^*.]*\bdeferred\s+(?:by|to)\b[^*]*)\*?", t, re.I)
            if dm:
                oc = ParsedOutcome(
                    status="postponed",
                    label="Postponed",
                    vote_kind=None,
                    as_written=squash(dm.group(1)).rstrip(". ") + ".",
                )
        if oc is None and sec == "Consent Agenda":
            oc = consent
        if oc is not None:
            outcomes.setdefault(key, oc)
    return GcMinutes(
        meeting_date=find_date(date_line),
        start_time=find_time(date_line),
        special=False,
        outcomes=outcomes,
    )


def _pc_outcome(t: str, canon: dict[str, str]) -> ParsedOutcome | None:
    motions = list(_MOVED_RE.finditer(t))
    if not motions:
        return None
    m = motions[-1]
    action = m.group(3)
    carried = m.group(4).lower() == "carried"
    as_written = squash(t[m.start() : m.end()])
    deferred = defer_outcome("to " + action, carried)
    if deferred:
        status, label = deferred
    elif re.match(r"(deny|denied|disapprove|recommend denial)", action, re.I):
        status = "failed" if carried else "see_source"
        label = "Denied" if carried else "Motion to deny failed (see minutes)"
    elif re.match(r"(approve|recommend|accept|adopt)", action, re.I):
        status = "passed" if carried else "failed"
        label = "Approved" if carried else "Failed"
    else:
        return None
    lists = _pc_vote_lists(m.group(5))
    roll = [(canon.get(n, n), p) for p, names in lists.items() for n in names]
    out = ParsedOutcome(status=status, label=label, vote_kind=None, as_written=as_written)
    if roll:
        out.roll = roll
        out.vote_kind = "named"
        out.yes = sum(1 for _, p in roll if p == "yes")
        out.no = sum(1 for _, p in roll if p == "no")
        out.abstain = sum(1 for _, p in roll if p == "abstain") or None
        out.absent = sum(1 for _, p in roll if p == "absent") or None
        out.label = (
            f"{label} {out.yes}-{out.no}"
            if status in ("passed", "failed")
            else f"{label}, {out.yes}-{out.no}"
        )
    return out


# ---------------------------------------------------------------------------
# Garland County Quorum Court: packet agenda
# ---------------------------------------------------------------------------

_QC_SECTIONS = {
    "Reading of Proposed Resolutions:": "Resolutions",
    "Reading of Proposed Ordinances:": "Ordinances",
    "Other Business:": "Other Business",
    "Old Business:": "Old Business",
    "New Business:": "New Business",
}
_QC_OTHER_RE = re.compile(r"^(\d{1,2})\.\s+(.*)$")
_QC_STOP = re.compile(r"^(Adjourn\.?|GARLAND COUNTY QUORUM COURT)$")


def parse_qc_agenda(text: str) -> GcAgenda | None:
    lines = [squash(ln) for ln in clean(text).splitlines()]
    try:
        start = next(i for i, s in enumerate(lines[:10]) if s == "MEETING AGENDA")
    except StopIteration:
        return None
    meeting_date = find_date(" ".join(lines[start : start + 3]).title())
    if meeting_date is None:
        return None
    intro_end = next((i for i in range(start, len(lines)) if lines[i].endswith("presiding.")), None)
    intro = " ".join(lines[start + 2 : (intro_end or start + 6) + 1])
    tm = re.search(r"\bat\s+(\d{1,2}:\d{2}\s*[ap]\.?m\.?)", intro, re.I)
    loc = re.search(r"held in (?:the )?(.+?) on ", intro)
    addr = re.search(r"[ap]\.?m\.?,\s*(\d+\s+[^,]+,\s*Hot Springs,\s*Arkansas)", intro, re.I)

    raw: list[dict] = []
    section: str | None = None
    current: dict | None = None
    for s in lines[start + 1 :]:
        if _QC_STOP.match(s):
            break
        if not s or _is_footer(s):
            continue
        head = next((k for k in _QC_SECTIONS if s.startswith(k)), None)
        if head:
            section, current = _QC_SECTIONS[head], None
            continue
        if section in ("Resolutions", "Ordinances"):
            m = QC_LEG_RE.match(s)
            if m:
                current = {"number": m.group(1), "section": section, "lines": [m.group(2)]}
                raw.append(current)
            elif current is not None:
                current["lines"].append(s)
        elif section is not None:
            m = _QC_OTHER_RE.match(s)
            if m:
                current = {"number": m.group(1), "section": section, "lines": [m.group(2)]}
                raw.append(current)
            elif current is not None:
                current["lines"].append(s)

    items: list[ParsedItem] = []
    for r in raw:
        title = squash(" ".join(r["lines"]))
        is_leg = r["section"] in ("Resolutions", "Ordinances")
        kind = "action"
        if not is_leg and re.match(r"Acknowledg", title, re.I):
            kind = "info"
        items.append(
            ParsedItem(
                item_key=r["number"] if is_leg else f"{_slug(r['section'])}:{r['number']}",
                ordinal=len(items) + 1,
                section=r["section"],
                number=r["number"],
                kind=kind,
                title=f"{r['number']} {title}" if is_leg else title,
                text=title,
                case_numbers=[r["number"]] if is_leg else [],
            )
        )
    return GcAgenda(
        meeting_date=meeting_date,
        start_time=find_time(tm.group(1)) if tm else None,
        location_name=loc.group(1) if loc else None,
        location_address=addr.group(1) if addr else None,
        items=_dedupe(items),
    )


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


# ---------------------------------------------------------------------------
# Garland County Quorum Court: draft minutes in the next packet
# ---------------------------------------------------------------------------

_QC_MIN_HEAD = re.compile(r"^MINUTES FOR THE (SPECIAL )?MEETING\b", re.I)
_QC_ITEM_START = re.compile(
    r"\b(?:A|An)\s+(?:Resolution|Ordinance|ordinance|resolution)\s+was\s+taken from the agenda"
)
_QC_NUMBER = re.compile(r"\b(?:Proposed\s+)?(?:Resolution|Ordinance)\s+([RO]-\d{2}-\d{1,3})\b")
# One recorded vote: 'voted "Yes": A, B and C. Voting "Nay": none Absent: D.
# Total For: 12 Total Against:0, Absent:1. Motion passed.' The word "Yes" and
# its closing quote are sometimes missing.
_QC_VOTE = re.compile(
    r'voted\s*"?\s*(?:Yes"?\s*:?)?\s*(?P<yes>.*?)\s*Voting\s*"?\s*Nay"?\s*:?\s*(?P<nay>.*?)'
    r"\s*Absent\s*:?\s*(?P<absent>.*?)\s*\.?\s*Total\s+For\s*:?\s*(?P<tf>\d+)\s*,?\s*"
    r"Total\s+Against\s*:?\s*(?P<ta>\d+)(?P<tail>.*?)"
    r"(?:Motion\s+(?P<result>passed|failed|carried)|The\s+\w+\s+was\s+(?P<word>adopted|defeated))",
    re.I | re.S,
)


def _qc_names(text: str) -> list[str]:
    text = squash(text).strip(" .;,")
    if not text or re.fullmatch(r"none", text, re.I):
        return []
    return [p.strip(" .") for p in re.split(r",\s*|\s+and\s+", text) if p.strip(" .")]


def parse_qc_minutes(text: str) -> list[GcMinutes]:
    lines = [squash(ln) for ln in clean(text).splitlines()]
    out: list[GcMinutes] = []
    for i, s in enumerate(lines):
        m = _QC_MIN_HEAD.match(s)
        if not m:
            continue
        meeting_date = find_date(s.title())
        if meeting_date is None:
            continue
        end = next(
            (j for j in range(i + 1, len(lines)) if lines[j].startswith(("ATTEST", "MINUTES FOR"))),
            len(lines),
        )
        body = [x for x in lines[i + 1 : end] if x and not _is_footer(x)]
        flat = " ".join(body)
        tm = re.search(r"\bat\s+(\d{1,2}:\d{2}\s*[ap]\.?m\.?)", flat[:400], re.I)
        out.append(
            GcMinutes(
                meeting_date=meeting_date,
                start_time=find_time(tm.group(1)) if tm else None,
                special=bool(m.group(1)),
                outcomes=_qc_outcomes(flat),
            )
        )
    return out


def _qc_outcomes(flat: str) -> dict[str, ParsedOutcome]:
    starts = [m.start() for m in _QC_ITEM_START.finditer(flat)]
    stop = re.search(r"\bOther Business:", flat)
    outcomes: dict[str, ParsedOutcome] = {}
    for n, a in enumerate(starts):
        b = (
            starts[n + 1]
            if n + 1 < len(starts)
            else (stop.start() if stop and stop.start() > a else len(flat))
        )
        seg = flat[a:b]
        num = _QC_NUMBER.search(seg)
        if not num:
            continue
        oc = _qc_outcome(seg)
        if oc is not None:
            outcomes.setdefault(num.group(1), oc)
    return outcomes


def _qc_outcome(seg: str) -> ParsedOutcome | None:
    # The motion to adopt and the vote that follows it.
    adopt = None
    for m in re.finditer(r"(?:A motion was made by|Justice \w+ made a motion)", seg):
        clause = seg[m.start() : m.start() + 300]
        if re.search(r"\bto adopt\b", clause.split("Upon")[0], re.I):
            adopt = m
    if adopt is None:
        return None
    v = _QC_VOTE.search(seg, adopt.start())
    if v is None:
        if re.search(r"voice vote", seg[adopt.start() :], re.I):
            return ParsedOutcome(
                status="passed"
                if re.search(r"motion (passed|carried)", seg[adopt.start() :], re.I)
                else "see_source",
                label="Passed by voice vote",
                vote_kind="voice",
                as_written=squash(seg[adopt.start() :]),
            )
        return None
    carried = (v.group("result") or v.group("word")).lower() not in ("failed", "defeated")
    yes = _qc_names(v.group("yes"))
    nay = _qc_names(v.group("nay"))
    absent = _qc_names(v.group("absent"))
    tf, ta = int(v.group("tf")), int(v.group("ta"))
    # A missing comma ("McGrew Hunter") joins two names.
    if len(yes) != tf:
        yes = [w for n in yes for w in n.split()]
    if len(nay) != ta:
        nay = [w for n in nay for w in n.split()]
    status = "passed" if carried else "failed"
    label = "Passed" if carried else "Failed"
    as_written = squash(seg[adopt.start() : v.end()]) + "."
    out = ParsedOutcome(
        status=status, label=label, vote_kind="tally", yes=tf, no=ta, as_written=as_written
    )
    if len(yes) == tf and len(nay) == ta:
        out.roll = (
            [(n, "yes") for n in yes] + [(n, "no") for n in nay] + [(n, "absent") for n in absent]
        )
        out.vote_kind = "named"
        out.absent = len(absent)
    out.label = f"{label} {tf}-{ta}"
    return out


# ---------------------------------------------------------------------------
# Garland County Quorum Court: justices (staff directory page)
# ---------------------------------------------------------------------------


def parse_qc_roster(html: str) -> list[Member]:
    soup = BeautifulSoup(html, "html.parser")
    out: list[Member] = []
    for a in soup.find_all("a", href=re.compile(r"/directory/employee\?eid=", re.I)):
        name = squash(a.get_text(" "))
        box = a.find_parent("div")
        role = ""
        if box is not None:
            sub = box.find("div")
            role = squash(sub.get_text(" ")) if sub else ""
        m = re.search(r"Justice of the Peace,?\s+District\s+(\d+)", role, re.I)
        if not m or not name:
            continue
        out.append(
            Member(
                name, "Justice of the Peace", "jp_district", m.group(1), f"District {m.group(1)}"
            )
        )
    out.sort(key=lambda m: int(m.seat_number or 0))
    return out
