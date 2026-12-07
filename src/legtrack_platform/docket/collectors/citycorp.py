"""Parsers for Russellville City Corporation, the city-owned water and sewer utility.

City Corporation posts one board packet PDF a month in a public SharePoint
folder (linked from citycorporation.com/administration). A packet opens with
the coming meeting's agenda, then prints the DRAFT minutes of the previous
meeting (sometimes two, when a workshop and a regular meeting fell on the same
day), then the item memos ("Board Item No. 5a") and the financials.

Minutes are paragraphs headed "Heading: ..." with motions written as
"X made a motion to ... Y seconded. There being no nays, the motion passed
unanimously." They name the mover and seconder, not each director's vote, so
an outcome is stored as unanimous with no counts. Any other wording is left
without an outcome rather than guessed at.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, time

from bs4 import BeautifulSoup

from ..parsing import find_date, find_time, similarity, squash
from .civicplus import ParsedItem, ParsedOutcome

# ---------------------------------------------------------------------------
# SharePoint folder listing
# ---------------------------------------------------------------------------


@dataclass
class PacketFile:
    path: str  # server-relative, e.g. "/bp/Shared Documents/Website/Board Packets/2026/..."
    name: str
    created: datetime | None
    modified: datetime | None


def _when(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_folder(data: dict) -> tuple[list[PacketFile], list[str]]:
    """PDF files and subfolder paths from a SharePoint folder (REST, odata=nometadata)."""
    files = [
        PacketFile(
            path=f["ServerRelativeUrl"],
            name=f["Name"],
            created=_when(f.get("TimeCreated")),
            modified=_when(f.get("TimeLastModified")),
        )
        for f in data.get("Files", [])
        if f.get("Name", "").lower().endswith(".pdf")
    ]
    folders = [f["ServerRelativeUrl"] for f in data.get("Folders", []) if f.get("Name") != "Forms"]
    return files, folders


# ---------------------------------------------------------------------------
# Agenda (first page of the packet)
# ---------------------------------------------------------------------------


@dataclass
class CcAgenda:
    title: str
    meeting_date: date
    start_time: time | None
    location_name: str | None
    location_address: str | None
    items: list[ParsedItem]


_TOP = re.compile(r"^(\d{1,2})\.\s+(.*)$")
_SUB = re.compile(r"^\s+([a-z])\.\s+(.*)$")
_PROCEDURAL = re.compile(
    r"^(Call to Order|Adjourn|Approv\w* of .*Minutes|Review and Consideration of .*Minutes"
    r"|Next .*Meeting|Other (Unfinished|New) Business)\b",
    re.I,
)
_ACTION = re.compile(
    r"^(Consider|Approv|Award|Accept|Adopt|Authoriz|Appoint|Elect|Select|Ratify|Renew)", re.I
)
_PLACEHOLDER = re.compile(r"^Other (Unfinished|New) Business$", re.I)


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:48]


def parse_packet_agenda(text: str) -> CcAgenda | None:
    lines = clean_text(text).splitlines()
    try:
        start = next(i for i, ln in enumerate(lines[:40]) if ln.strip() == "AGENDA")
    except StopIteration:
        return None
    head = [squash(ln) for ln in lines[:start] if ln.strip()]
    date_idx = next((i for i, ln in enumerate(head) if find_date(ln)), None)
    if date_idx is None or date_idx == 0:
        return None
    meeting_date = find_date(head[date_idx])
    place = head[1:date_idx]
    address = next((p for p in place if re.match(r"^\d+\s", p)), None)
    name = ", ".join(p for p in place if p != address) or None

    raw: list[dict] = []
    top: dict | None = None
    current: dict | None = None
    for line in lines[start + 1 :]:
        if not line.strip():
            continue
        tm = _TOP.match(line)
        sm = _SUB.match(line)
        if tm:
            top = {"number": tm.group(1), "title": squash(tm.group(2)), "subs": []}
            raw.append(top)
            current = top
            if re.match(r"Adjourn\b", top["title"], re.I):
                break
        elif sm and top is not None:
            current = {"number": f"{top['number']}{sm.group(1)}", "title": squash(sm.group(2))}
            top["subs"].append(current)
        elif current is not None and line.startswith(" ") and len(line) - len(line.lstrip()) < 20:
            # A wrapped item line; deeply indented text is a page footer.
            current["title"] = squash(current["title"] + " " + line)
        else:
            break

    items: list[ParsedItem] = []
    for r in raw:
        if r["subs"]:
            for s in r["subs"]:
                items.append(_agenda_item(len(items) + 1, r["title"], s, nested=True))
        else:
            items.append(_agenda_item(len(items) + 1, None, r, nested=False))
    return CcAgenda(
        title=head[0],
        meeting_date=meeting_date,
        start_time=find_time(head[date_idx]),
        location_name=name,
        location_address=address,
        items=items,
    )


def _agenda_item(ordinal: int, section: str | None, r: dict, *, nested: bool) -> ParsedItem:
    title = r["title"]
    if section and re.match(r"Next .*Meeting", section, re.I):
        kind = "procedural"
        title = f"{section}: {title}"
    elif _PROCEDURAL.match(title) or _PLACEHOLDER.match(title):
        kind = "procedural"
    elif _ACTION.match(title):
        kind = "action"
    else:
        kind = "info"
    return ParsedItem(
        item_key=f"agenda:{r['number']}",
        ordinal=ordinal,
        section=section,
        number=r["number"],
        kind=kind,
        title=title,
        text=title,
    )


_MEMO = re.compile(r"^Board Item No\.\s*(\d{1,2}[a-z]?)\s*$")


def parse_item_memos(text: str) -> dict[str, str]:
    """The packet's one-page memo for each item, by number ("5a"): the
    "Item Description", "Discussion" and "Recommendation" paragraphs."""
    lines = clean_text(text).splitlines()
    out: dict[str, str] = {}
    for i, ln in enumerate(lines):
        m = _MEMO.match(ln.strip())
        if not m:
            continue
        body: list[str] = []
        seen_rec = False
        for nxt in lines[i + 1 : i + 120]:
            s = nxt.strip()
            if _MEMO.match(s):
                break
            if not s:
                if seen_rec:
                    break
                body.append("")
                continue
            if s.startswith("Recommendation:"):
                seen_rec = True
            body.append(s)
        paras = [squash(p) for p in "\n".join(body).split("\n\n") if p.strip()]
        if seen_rec and paras and paras[0].startswith("Item Description:"):
            out.setdefault(m.group(1), "\n\n".join(paras))
    return out


# ---------------------------------------------------------------------------
# Draft minutes (inside the next month's packet)
# ---------------------------------------------------------------------------


@dataclass
class CcMinutes:
    meeting_date: date
    start_time: time | None
    location_text: str | None
    directors_present: list[str]
    items: list[ParsedItem]
    outcomes: dict[str, ParsedOutcome] = field(default_factory=dict)


_MINUTES_HEAD = re.compile(r"^\s*(Special Called )?Board of Directors Meeting\s*$", re.I)
_SIGNATURE = re.compile(r"^\s*_{8,}\s*$")
_SECTION = re.compile(r"^(Unfinished Business|New Business|Old Business)$", re.I)
_HEADING = re.compile(r"^([A-Z][^:]{2,160}?):\s+(.*)$")
_ATTENDANCE = re.compile(r"^(PRESENT|ABSENT|Directors|City Corp|Others|Staff|Guests)\b[^:]*:", re.I)
_PASSED = re.compile(r"the motion passed unanimously", re.I)
_NOT_PASSED = re.compile(
    r"\b(motion (failed|died|was denied|was withdrawn)|nays?:|opposed|voted (no|against))\b", re.I
)
_MOTION = re.compile(r"\bmade a motion\b", re.I)
_MINUTES_PROCEDURAL = re.compile(r"(\bMinutes\b|^Adjourn|^Next .*Meeting|^Call to Order)", re.I)


def clean_text(text: str) -> str:
    """Undo two text-layer quirks of these packets: ligatures ("ﬁ", "ﬃ") and an
    "f" glyph that some packets map to a form feed ("Board o\\f Directors").
    A form feed at the start of a line followed by a capital or a space is a
    real page break and is kept as a line break."""
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"(?<=[^\n])\f", "f", text)
    text = re.sub(r"(?m)^\f(?=[a-z])", "f", text)
    return text.replace("\f", "\n")


def parse_packet_minutes(text: str) -> list[CcMinutes]:
    lines = clean_text(text).splitlines()
    out: list[CcMinutes] = []
    i = 0
    while i < len(lines):
        if not _MINUTES_HEAD.match(lines[i]):
            i += 1
            continue
        end = next(
            (j for j in range(i + 1, min(len(lines), i + 400)) if _SIGNATURE.match(lines[j])),
            None,
        )
        if end is None:
            break
        m = _parse_minutes_block(lines[i + 1 : end])
        if m is not None:
            out.append(m)
        i = end + 1
    return out


def _parse_minutes_block(block: list[str]) -> CcMinutes | None:
    head: list[str] = []
    k = 0
    while k < len(block) and not block[k].strip().startswith("PRESENT"):
        if block[k].strip():
            head.append(squash(block[k]))
        k += 1
    date_line = next((h for h in head if find_date(h)), None)
    if date_line is None:
        return None
    location = " ".join(h for h in head if h != date_line) or None

    # Attendance: labelled blocks ("Directors:", "City Corp:", "Others:") whose
    # names are separated by wide gaps, then "... called to order ...".
    directors: list[str] = []
    label: str | None = None
    body_start = len(block)
    for j in range(k, len(block)):
        s = block[j].strip()
        if not s:
            continue
        if re.search(r"called to order", s, re.I):
            body_start = j + 1
            break
        am = _ATTENDANCE.match(s)
        if am:
            label = am.group(1).lower()
            s = s[am.end() :].strip()
        elif _SECTION.match(s) or _HEADING.match(s):
            body_start = j
            break
        if label == "directors" and s:
            directors += [squash(n) for n in re.split(r"\s{2,}", s) if n.strip()]

    # Paragraphs: a blank line, a section name, or a "Heading: ..." line that
    # follows the end of a sentence starts a new one (some packets have no
    # blank lines between paragraphs).
    paras: list[str] = []
    cur: list[str] = []
    prev_end = True
    for raw in block[body_start:]:
        s = raw.strip()
        if not s:
            if cur:
                paras.append(squash(" ".join(cur)))
                cur = []
            prev_end = True
            continue
        if _SECTION.match(s) or (_HEADING.match(s) and prev_end):
            if cur:
                paras.append(squash(" ".join(cur)))
            cur = [s]
            prev_end = bool(_SECTION.match(s))
            continue
        cur.append(s)
        prev_end = s.endswith((".", ":"))
    if cur:
        paras.append(squash(" ".join(cur)))

    items: list[ParsedItem] = []
    outcomes: dict[str, ParsedOutcome] = {}
    section: str | None = None
    seen: dict[str, int] = {}
    for p in paras:
        if _SECTION.match(p):
            section = p.title()
            continue
        hm = _HEADING.match(p)
        if not hm:
            if items:
                items[-1].text = f"{items[-1].text} {p}"
            continue
        heading, body = squash(hm.group(1)), squash(hm.group(2))
        base = f"minutes:{_slug(heading)}"
        n = seen.get(base, 0) + 1
        seen[base] = n
        key = base if n == 1 else f"{base}#{n}"
        if _MINUTES_PROCEDURAL.search(heading):
            kind = "procedural"
        elif _MOTION.search(body):
            kind = "action"
        else:
            kind = "info"
        items.append(
            ParsedItem(
                item_key=key,
                ordinal=len(items) + 1,
                section=section,
                number=None,
                kind=kind,
                title=heading,
                text=body,
            )
        )
    # After orphan paragraphs are joined: a motion can sit below a blank line.
    for it in items:
        oc = _outcome(it.text)
        if oc is not None:
            outcomes[it.item_key] = oc
    return CcMinutes(
        meeting_date=find_date(date_line),
        start_time=find_time(date_line),
        location_text=location,
        directors_present=directors,
        items=items,
        outcomes=outcomes,
    )


def _outcome(body: str) -> ParsedOutcome | None:
    """Passed unanimously, as written; None for any other wording."""
    first = _MOTION.search(body)
    passes = list(_PASSED.finditer(body))
    last = passes[-1] if passes else None
    if first is None or last is None or _NOT_PASSED.search(body):
        return None
    # From the sentence holding the first motion through "... passed unanimously."
    start = body.rfind(". ", 0, first.start())
    start = 0 if start < 0 else start + 2
    stop = body.find(".", last.end())
    as_written = body[start : stop + 1 if stop >= 0 else len(body)].strip()
    return ParsedOutcome(
        status="passed", label="Passed unanimously", vote_kind="unanimous", as_written=as_written
    )


_LEAD = re.compile(
    r"^(review and consideration of|consideration of|consider|review of|approval of|approve|"
    r"appointment of|election of)\s+(the\s+)?",
    re.I,
)


def _core(title: str) -> str:
    t = _LEAD.sub("", squash(title))
    return re.sub(r"\b(board meeting|city corporation|board of directors)\b", " ", t, flags=re.I)


_MONTH = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\b",
    re.I,
)


def _months(title: str) -> set[str]:
    return {x.lower() for x in _MONTH.findall(title)}


def match_minutes(
    agenda: list[ParsedItem], minutes: list[ParsedItem], threshold: float = 0.6
) -> dict[str, str]:
    """Map minutes item_key -> agenda item_key for the same question.

    The minutes reword the agenda ("Consider X" becomes "Consideration of X"),
    so titles are compared without the lead verb. Each agenda item is used at
    most once; a minutes item with no close agenda title stays unmatched.
    """
    out: dict[str, str] = {}
    used: set[str] = set()
    for m in minutes:
        best: tuple[float, str] | None = None
        for a in agenda:
            if a.item_key in used or _PLACEHOLDER.match(a.title):
                continue
            # "October 2025 Minutes" is not "September 2025 Minutes".
            if _months(a.title) != _months(m.title):
                continue
            score = similarity(_core(a.title), _core(m.title))
            if score >= threshold and (best is None or score > best[0]):
                best = (score, a.item_key)
        if best is not None:
            out[m.item_key] = best[1]
            used.add(best[1])
    return out


# ---------------------------------------------------------------------------
# Board roster (citycorporation.com/administration)
# ---------------------------------------------------------------------------


def parse_board_roster(html: str) -> list[tuple[str, str]]:
    """(name, role) pairs under "City Corporation Board of Directors"."""
    soup = BeautifulSoup(html, "html.parser")
    lines = [squash(x) for x in soup.get_text("\n").splitlines() if squash(x)]
    try:
        start = lines.index("City Corporation Board of Directors") + 1
    except ValueError:
        return []
    out: list[tuple[str, str]] = []
    k = start
    while k + 1 < len(lines) and not lines[k].lower().startswith("contact"):
        name, role = lines[k], lines[k + 1]
        if not re.fullmatch(r"[A-Z][A-Za-z.'-]+(?: [A-Z][A-Za-z.'-]+){1,3}", name):
            break
        out.append((name, role))
        k += 2
    return out
