"""Parsers for school boards on Diligent Community portals.

The Hot Springs and Little Rock school districts publish board meetings on
<district>.community.diligentoneplatform.com. A JSON service lists meetings by
date range and each meeting's documents. Agendas are Word documents the portal
also serves as HTML: each section has an anchor (AgendaHeading<N>) and each
item another (AgendaItem<N>), followed by a table with the number ("VI." and
"A)" in Hot Springs, "5." and "5.1" in Little Rock) and the title.

Minutes are the same outline filled in after the meeting (MinutesHeading and
MinutesItem anchors). Each motion sits in a row anchored Resolution<N>: the
motion, "Moved by: X; seconded by: Y", the votes by name ("Aye:" and "Absent:"
in Hot Springs, "FOR:" and "AGAINST:" in Little Rock) and a result line
("Passed 4-0", "Carried 5-2"). A motion nobody seconded says so instead. Named
votes are kept only when the names add up to the printed count.

Minutes appear once the board approves them, at its next regular meeting.
Little Rock lists them as HTML. Hot Springs lists a PDF whose Html field holds
the id of an HTML copy; when there is no copy, the PDF text is read.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, time

from bs4 import BeautifulSoup

from ..parsing import defer_outcome, find_time, is_procedural_title, similarity, squash
from .civicplus import ParsedItem, ParsedOutcome


@dataclass(frozen=True)
class Site:
    base: str
    publisher: str
    # Members page for the board's regular meetings. None: members come from
    # the attendance list in the latest minutes.
    roster_url: str | None = None
    # Zones on the state school zone map (Arkansas GIS Office layer 32).
    zones: int = 0
    # Meeting types left out: closed hearings with nothing on the public record.
    skip_types: tuple[str, ...] = ()


_HSSD = "https://hssd.community.diligentoneplatform.com"
_LRSD = "https://lrsd.community.diligentoneplatform.com"

SITES: dict[str, Site] = {
    # The district's members page lists the superintendent with the board and
    # its officer titles are out of date, so members come from the minutes.
    "hssd-school-board": Site(_HSSD, "Hot Springs School District"),
    "lrsd-school-board": Site(
        _LRSD,
        "Little Rock School District",
        roster_url=f"{_LRSD}/portal/members.aspx?id=24",
        zones=7,
        skip_types=("Personnel Hearing",),
    ),
}


def meetings_url(base: str, start: date, end: date) -> str:
    return f"{base}/Services/MeetingsService.svc/meetings?from={start:%Y-%m-%d}&to={end:%Y-%m-%d}"


def documents_url(base: str, meeting_id: int) -> str:
    return f"{base}/Services/MeetingsService.svc/meetings/{meeting_id}/meetingDocuments"


def document_url(base: str, doc_id: int) -> str:
    return f"{base}/document/{doc_id}/"


# ---------------------------------------------------------------------------
# Meeting and document listings
# ---------------------------------------------------------------------------


@dataclass
class DiligentMeeting:
    meeting_id: int
    meeting_date: date
    start_time: time | None
    title: str
    meeting_type: str | None
    location: str | None


def parse_meetings(rows: list[dict]) -> list[DiligentMeeting]:
    out: list[DiligentMeeting] = []
    for r in rows:
        try:
            d = date.fromisoformat(str(r.get("MeetingDate") or "")[:10])
        except ValueError:
            continue
        out.append(
            DiligentMeeting(
                meeting_id=int(r["Id"]),
                meeting_date=d,
                start_time=find_time(r.get("MeetingTime") or ""),
                title=squash(r.get("Name") or r.get("CleanName") or ""),
                meeting_type=r.get("MeetingTypeName") or None,
                location=squash(r.get("MeetingLocation") or "") or None,
            )
        )
    return sorted(out, key=lambda m: (m.meeting_date, m.meeting_id))


AGENDA_TYPE = 1
MINUTES_TYPE = 2


@dataclass
class DiligentDocs:
    agenda_id: int | None = None
    agenda_html: str | None = None
    # The minutes document to read: the HTML copy when there is one.
    minutes_id: int | None = None
    minutes_html: str | None = None  # when the listing carries the HTML itself
    minutes_pdf: bool = False


def _is_html(value: str | None) -> bool:
    return bool(value) and value.lstrip().startswith("<")


def parse_documents(data: dict) -> DiligentDocs:
    docs = (data or {}).get("Documents") or []
    out = DiligentDocs()
    agendas = [d for d in docs if d.get("Type") == AGENDA_TYPE and _is_html(d.get("Html"))]
    if agendas:
        a = max(agendas, key=lambda d: d["Id"])
        out.agenda_id, out.agenda_html = int(a["Id"]), a["Html"]
    minutes = sorted(
        (d for d in docs if d.get("Type") == MINUTES_TYPE), key=lambda d: d["Id"], reverse=True
    )
    html = next((d for d in minutes if _is_html(d.get("Html"))), None)
    ref = next((d for d in minutes if str(d.get("Html") or "").strip().isdigit()), None)
    pdf = next((d for d in minutes if d.get("Format") == "pdf"), None)
    if html is not None:
        out.minutes_id, out.minutes_html = int(html["Id"]), html["Html"]
    elif ref is not None:
        out.minutes_id = int(str(ref["Html"]).strip())
    elif pdf is not None:
        out.minutes_id, out.minutes_pdf = int(pdf["Id"]), True
    return out


# ---------------------------------------------------------------------------
# Outline (agenda and minutes share it)
# ---------------------------------------------------------------------------

_ANCHOR = re.compile(r"^(?:Agenda|Minutes)(Heading|Item)(\d+)$")
_RESOLUTION = re.compile(r"^Resolution\d+$")
_NUMBER = re.compile(r"^([IVXL]+|\d{1,2}(?:\.\d{1,2})?|[A-Z])[.)]?$")
_PROCEDURAL = re.compile(
    r"^(call to order|roll call|pledge|welcome|adjourn|public comment|executive session"
    r"|approval of (?:the )?agenda)",
    re.I,
)
_ACTION_SECTION = re.compile(r"\b(action|consent)\b", re.I)
_ACTION_TITLE = re.compile(
    r"^(approv|consider|adopt|accept|authoriz|award|ratif|renew|select)", re.I
)


def _kind(section: str, title: str) -> str:
    if _PROCEDURAL.match(title) or _PROCEDURAL.match(section) or is_procedural_title(title):
        return "procedural"
    if _ACTION_SECTION.search(section) or _ACTION_TITLE.match(title):
        return "action"
    return "info"


def _number(raw: str) -> str | None:
    m = _NUMBER.match(squash(raw))
    return m.group(1) if m else None


def _full_number(heading: str | None, num: str) -> str:
    """'VI' + 'A' -> 'VI.A'. Little Rock items already carry it ('5.1')."""
    if "." in num or not heading:
        return num
    return f"{heading}.{num}"


def _lines(el) -> list[str]:
    return [ln for ln in (squash(x) for x in el.get_text("\n").split("\n")) if ln]


@dataclass
class _Entry:
    kind: str  # heading | item | motion
    anchor: str = ""
    number: str = ""
    title: str = ""
    text: str = ""


def _walk(html: str) -> list[_Entry]:
    soup = BeautifulSoup(html, "html.parser")
    out: list[_Entry] = []
    for a in soup.find_all("a", attrs={"name": True}):
        name = a["name"]
        m = _ANCHOR.match(name)
        if m:
            table = a.find_next("table")
            tr = table.find("tr") if table else None
            tds = tr.find_all("td", recursive=False) if tr else []
            # The number cell comes first, after an empty indent cell in
            # older agendas; the title cell follows it.
            k = next((k for k, td in enumerate(tds) if squash(td.get_text(" "))), None)
            if k is None or k + 1 >= len(tds):
                continue
            num = _number(tds[k].get_text(" "))
            cell = tds[k + 1]
            head = cell.find(["h1", "h2", "h3", "h4", "h5"]) or cell.find("p")
            title = squash(head.get_text(" ")) if head else ""
            if not num or not title:
                continue
            lines = _lines(cell)
            if lines and lines[0] == title:
                lines = lines[1:]
            out.append(
                _Entry(
                    "heading" if m.group(1) == "Heading" else "item",
                    m.group(2),
                    num,
                    title,
                    "\n".join(lines),
                )
            )
        elif _RESOLUTION.match(name):
            tr = a.find_parent("tr")
            if tr is not None:
                out.append(_Entry("motion", text=" ".join(_lines(tr))))
    return out


def _outline(entries: list[_Entry]) -> list[tuple[_Entry, str, str | None]]:
    """(entry, full number, section title) for items, plus motions in place.
    A section with no items under it is itself an item (Public Comment)."""
    has_items: set[int] = set()
    current = None
    for i, e in enumerate(entries):
        if e.kind == "heading":
            current = i
        elif e.kind == "item" and current is not None:
            has_items.add(current)
    out: list[tuple[_Entry, str, str | None]] = []
    heading: _Entry | None = None
    for i, e in enumerate(entries):
        if e.kind == "heading":
            heading = e
            if i not in has_items:
                out.append((e, e.number, None))
        elif e.kind == "item":
            out.append(
                (
                    e,
                    _full_number(heading.number if heading else None, e.number),
                    heading.title if heading else None,
                )
            )
        else:
            out.append((e, "", None))
    return out


def _items(outline: list[tuple[_Entry, str, str | None]], prefix: str) -> list[ParsedItem]:
    items: list[ParsedItem] = []
    for e, num, section in outline:
        if e.kind == "motion":
            continue
        items.append(
            ParsedItem(
                item_key=f"{prefix}:{e.anchor}" if e.anchor else f"num:{num}",
                ordinal=len(items) + 1,
                section=section,
                number=num,
                kind=_kind(section or "", e.title),
                title=e.title,
                text="\n".join(x for x in (e.title, e.text) if x),
            )
        )
    return items


def parse_agenda(html: str) -> list[ParsedItem]:
    return _items(_outline(_walk(html)), "dl")


# ---------------------------------------------------------------------------
# Minutes
# ---------------------------------------------------------------------------


@dataclass
class Motion:
    applies_to: list[str]
    outcome: ParsedOutcome
    # False for motions that decide nothing about the item itself: an
    # amendment, or suspending the rules to take an item out of order.
    main: bool = True


@dataclass
class ParsedMinutes:
    present: list[str] = field(default_factory=list)
    absent: list[str] = field(default_factory=list)
    titles: dict[str, str] = field(default_factory=dict)  # number -> title in the minutes
    items: list[ParsedItem] = field(default_factory=list)
    motions: list[Motion] = field(default_factory=list)


# "Carried 7-0", "Passed 4-0", "Denied 2-7", a bare "Carried", or in 2025
# Little Rock minutes sometimes the count alone ("7-1").
_RESULT = re.compile(
    r"\b(?P<word>Carried|Passed|Failed|Defeated|Denied)"
    r"(?:\s+(?P<yes>\d{1,2})\s*-\s*(?P<no>\d{1,2})\b)?"
    r"|(?<![\d./-])(?P<byes>\d{1,2})-(?P<bno>\d{1,2})(?![\d/-])"
    r"|\b(?P<unseconded>(?:This|The) motion did not receive a second)[^.]*\.?",
    re.I,
)
# Labels before each list of names, with or without a colon. "Abstain
# (Against)" repeats names already listed under AGAINST, so it is skipped.
_VOTE_LABEL = re.compile(
    r"\b(FOR|AGAINST|Ayes?|AYES?|Nays?|NAYS?|Absent|ABSENT|Abstain(?:ed)?|ABSTAIN(?:ED)?"
    r"|Recused|RECUSED)"
    r"(\s*\(Against\))?\s*:?(?=\s)"
)
_POSITION = {
    "for": "yes",
    "aye": "yes",
    "ayes": "yes",
    "against": "no",
    "nay": "no",
    "nays": "no",
    "absent": "absent",
    "abstain": "abstain",
    "abstained": "abstain",
    # A member who sits out a vote for a conflict casts no vote either way.
    "recused": "abstain",
}
# "I move that ...", "called for a motion to approve ...", "motioned to approve ..."
_CLAUSE = re.compile(r"\b(?:I\s+)?(?:move[sd]?|motion(?:ed)?)\s+(?:that\s+)?(.*)$", re.I | re.S)
_NOT_MAIN = re.compile(
    r"suspend the rules|out of (?:its )?regular order|\bto amend\b|amend the motion|\bamendment\b",
    re.I,
)
# "5.1 - Personnel Changes" lines in a motion that approves a list of items.
_LISTED = re.compile(r"(?<![\d.])(\d{1,2}\.\d{1,2})\s+-\s+\S")


def split_names(text: str) -> list[str]:
    parts = re.split(r",\s*(?:and\s+)?|\s+and\s+", squash(text))
    return [p.strip(" .;") for p in parts if p.strip(" .;")]


def parse_motion(text: str, current: str | None) -> Motion | None:
    """One motion: its text, 'Moved by', the votes and the result line."""
    text = squash(text)
    moved = text.find("Moved by:")
    if moved < 0:
        return None
    res = _RESULT.search(text, moved)
    if res is None:
        return None
    before = text[:moved].strip()
    clauses = list(_CLAUSE.finditer(before))
    clause = clauses[-1].group(1) if clauses else before
    as_written = squash(text[: res.end()])
    applies = _LISTED.findall(before) or ([current] if current else [])
    main = not _NOT_MAIN.search(clause)
    if res.group("unseconded"):
        oc = ParsedOutcome(
            status="see_source",
            label="Motion died for lack of a second",
            vote_kind=None,
            as_written=as_written,
        )
        return Motion(applies_to=applies, outcome=oc, main=main)
    yes = no = None
    if res.group("word"):
        carried = res.group("word").lower() in ("carried", "passed")
        if res.group("yes"):
            yes, no = int(res.group("yes")), int(res.group("no"))
    else:
        yes, no = int(res.group("byes")), int(res.group("bno"))
        carried = yes > no
    roll: list[tuple[str, str]] = []
    zone = text[moved : res.start()]
    labels = list(_VOTE_LABEL.finditer(zone))
    for k, lm in enumerate(labels):
        end = labels[k + 1].start() if k + 1 < len(labels) else len(zone)
        if lm.group(2):
            continue
        pos = _POSITION[lm.group(1).lower()]
        roll.extend((n, pos) for n in split_names(zone[lm.end() : end]))
    to_clause = re.search(r"\bto\s+\w.*$", clause, re.S)
    status, label = defer_outcome(to_clause.group(0) if to_clause else clause, carried) or (
        ("passed", "Passed") if carried else ("failed", "Failed")
    )
    if yes is None:
        oc = ParsedOutcome(status=status, label=label, vote_kind=None, as_written=as_written)
        return Motion(applies_to=applies, outcome=oc, main=main)
    if status in ("passed", "failed"):
        label = f"{label} {yes}-{no}"
    elif status != "see_source":
        label = f"{label}, {yes}-{no}"
    absent = sum(1 for _, p in roll if p == "absent")
    abstain = sum(1 for _, p in roll if p == "abstain")
    oc = ParsedOutcome(
        status=status,
        label=label,
        vote_kind="tally",
        yes=yes,
        no=no,
        abstain=abstain or None,
        absent=absent or None,
        as_written=as_written,
    )
    ny = sum(1 for _, p in roll if p == "yes")
    nn = sum(1 for _, p in roll if p == "no")
    if roll and ny == yes and nn == no:
        oc.vote_kind, oc.roll = "named", roll
    return Motion(applies_to=applies, outcome=oc, main=main)


_ATTEND = re.compile(
    r"Board Members Present:\s*(.*?)\s*Board Members Absent:\s*(.*?)\s*"
    r"(?=Central Office|Staff|Others|Also Present|\b[IVX]+\.\s|$)",
    re.S,
)


def _attendance(flat: str, out: ParsedMinutes) -> None:
    m = _ATTEND.search(flat)
    if m:
        out.present = split_names(m.group(1))
        out.absent = split_names(m.group(2))


def _minutes_from(outline: list[tuple[_Entry, str, str | None]], prefix: str) -> ParsedMinutes:
    out = ParsedMinutes(items=_items(outline, prefix))
    current = None
    for e, num, _section in outline:
        if e.kind == "motion":
            motion = parse_motion(e.text, current)
            if motion is not None:
                out.motions.append(motion)
        else:
            out.titles[num] = e.title
            current = num
    return out


def parse_minutes_html(html: str) -> ParsedMinutes:
    entries = _walk(html)
    # Headings that hold items still take motions (a consent agenda's motion
    # follows its last item), so the outline keeps every heading's number.
    out = _minutes_from(_outline(entries), "dlm")
    for e in entries:
        if e.kind == "heading":
            out.titles.setdefault(e.number, e.title)
    _attendance(squash(BeautifulSoup(html, "html.parser").get_text(" ")), out)
    return out


_PAGE = re.compile(r"^Page \d+ of \d+$")
_TEXT_HEADING = re.compile(r"^([IVXL]+|\d{1,2})\.$")
_TEXT_ITEM = re.compile(r"^(?:([A-Z])\)|(\d{1,2}\.\d{1,2}))$")


def _title_open(title: str) -> bool:
    """A title wraps onto the next line while a parenthesis is open or the
    line ends mid-phrase ("Facilities &")."""
    return title.count("(") > title.count(")") or title.endswith(("&", "-", ",", "/"))


# pdftotext -layout puts the number and the title on one line, a wide gap
# between them, and the agenda page number far to the right ("5" or "339 - 344").
_LAYOUT_NUMBER = re.compile(r"^((?:[IVXL]+|\d{1,2})\.|[A-Z]\)|\d{1,2}\.\d{1,2})\s{2,}(\S.*)$")
_LAYOUT_PAGES = re.compile(r"\s{3,}\d{1,4}(?:\s*-\s*\d{1,4})?$")


def _text_lines(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.splitlines():
        raw = _LAYOUT_PAGES.sub("", raw.strip())
        m = _LAYOUT_NUMBER.match(raw)
        parts = [m.group(1), m.group(2)] if m else [raw]
        for part in parts:
            part = squash(part)
            if part and not _PAGE.match(part):
                lines.append(part)
    return lines


def parse_minutes_text(text: str) -> ParsedMinutes:
    """Minutes PDF text (pdftotext, with or without -layout): a number ("VI."
    or "A)"), the title after it, then the item's text and its motions.
    Reading stops where a number comes round again."""
    lines = _text_lines(text)
    preamble: list[str] = []
    blocks: list[tuple[_Entry, list[str]]] = []
    seen: set[str] = set()
    heading: str | None = None
    i = 0
    while i < len(lines):
        hm = _TEXT_HEADING.match(lines[i])
        im = None if hm else _TEXT_ITEM.match(lines[i])
        if (hm or im) and i + 1 < len(lines):
            title = lines[i + 1]
            j = i + 2
            while j < len(lines) and _title_open(title):
                title = f"{title} {lines[j]}"
                j += 1
            num = hm.group(1) if hm else (im.group(1) or im.group(2))
            if hm:
                heading = num
            full = _full_number(heading, num) if im else num
            if full in seen:
                # The minutes are over: Hot Springs appends the previous
                # meeting's minutes and other attachments to the PDF.
                break
            seen.add(full)
            blocks.append((_Entry("heading" if hm else "item", number=num, title=title), []))
            i = j
            continue
        (blocks[-1][1] if blocks else preamble).append(lines[i])
        i += 1
    entries: list[_Entry] = []
    for entry, body in blocks:
        flat = " ".join(body)
        entry.text = flat
        entries.append(entry)
        start = 0
        for res in _RESULT.finditer(flat):
            chunk = flat[start : res.end()]
            if "Moved by:" in chunk:
                entries.append(_Entry("motion", text=chunk))
                start = res.end()
    out = _minutes_from(_outline(entries), "")
    for e in entries:
        if e.kind == "heading":
            out.titles.setdefault(e.number, e.title)
    _attendance(" ".join(preamble), out)
    return out


SAME_TITLE = 0.9


def _rank(oc: ParsedOutcome) -> int:
    if oc.status == "see_source":
        return 0
    if oc.status == "failed":
        return 1
    return 2


def match_items(
    items: list[ParsedItem], minutes: ParsedMinutes, threshold: float = 0.6
) -> dict[str, ParsedOutcome]:
    """item_key -> outcome. The number must match AND the titles must agree,
    or, when no item has that number, exactly one item has the same title.

    When several motions follow one item (a failed motion, then one that
    carried), the last motion that carried decides it; failing that, the
    last one voted down; failing that, the last one nobody seconded.
    """
    found: dict[str, list[ParsedOutcome]] = {}
    for motion in minutes.motions:
        if not motion.main:
            continue
        for num in motion.applies_to:
            title = minutes.titles.get(num)
            if not title:
                continue
            hits = [
                it for it in items if it.number == num and similarity(it.title, title) >= threshold
            ]
            if not hits:
                # Some minutes number items differently from the agenda
                # ("6.1" for "VI.A"): then one item with the same title.
                hits = [it for it in items if similarity(it.title, title) >= SAME_TITLE]
                hits = hits if len(hits) == 1 else []
            for it in hits:
                found.setdefault(it.item_key, []).append(motion.outcome)
    out: dict[str, ParsedOutcome] = {}
    for key, ocs in found.items():
        best = max(range(len(ocs)), key=lambda k: (_rank(ocs[k]), k))
        out[key] = ocs[best]
    return out


# ---------------------------------------------------------------------------
# Members page
# ---------------------------------------------------------------------------


def parse_roster(html: str, zones: int) -> list[dict]:
    """People on a members page, with their zone seat when the title names one
    the state zone map has ("Board Member - Zone 5"). A zone number the map
    does not have is kept as written in the seat label only."""
    soup = BeautifulSoup(html, "html.parser")
    people: list[dict] = []
    for block in soup.select("div.item-template"):
        name_el = block.select_one(".member-name")
        if name_el is None or not squash(name_el.get_text()):
            continue
        title_el = block.find("span", id=re.compile(r"_Title$"))
        title = squash(title_el.get_text()) if title_el else ""
        zm = re.search(r"\bZone\s+(\d{1,2})\b", title)
        role = squash(re.sub(r"[-,]?\s*Zone\s+\d{1,2}\b", "", title)).strip(" -,") or None
        n = int(zm.group(1)) if zm else None
        on_map = n is not None and 1 <= n <= zones
        people.append(
            {
                "full_name": squash(name_el.get_text()),
                "role": role,
                "seat_kind": "school_zone" if on_map else None,
                "seat_number": str(n) if on_map else None,
                "seat_label": f"Zone {n}" if n is not None else None,
            }
        )
    return people
