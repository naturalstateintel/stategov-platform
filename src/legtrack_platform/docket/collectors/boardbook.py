"""Parsers for the Russellville School District board (BoardBook, org 2994).

BoardBook lists meetings with agenda and minutes links. Agenda pages are HTML
with numbered items ("7.1. Consider approving ..."). Minutes are scanned PDFs
(OCR) that print each motion with a named roll call ("Jason Cunningham: Yea")
and a count line ("Yea: 6, Nay: 1"). Named votes are kept only when the names
add up to the printed count.

The district's own roster page blocks automated requests, so members come
from the minutes attendance list and zone seats stay unknown.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date, time
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..parsing import defer_outcome, find_date, find_time, is_procedural_title, similarity, squash
from .civicplus import ParsedAgenda, ParsedItem, ParsedOutcome

BASE = "https://meetings.boardbook.org"


@dataclass
class BoardBookMeeting:
    meeting_id: str
    meeting_date: date
    start_time: time | None
    title: str
    meeting_type: str | None
    location: dict | None
    stream_url: str | None
    agenda_url: str | None
    minutes_url: str | None


def parse_org_page(html: str) -> list[BoardBookMeeting]:
    soup = BeautifulSoup(html, "html.parser")
    out: list[BoardBookMeeting] = []
    for tr in soup.select("#PublicMeetingsTable tbody tr"):
        tds = tr.find_all("td", recursive=False)
        if not tds:
            continue
        first = tds[0].find("div")
        heading = squash(first.get_text(" ")) if first else ""
        d = find_date(heading)
        if d is None:
            continue
        agenda = tr.select_one('a[href*="/Public/Agenda/"]')
        minutes = tr.select_one('a[href*="/Public/Minutes/"]')
        href = (agenda or minutes)["href"] if (agenda or minutes) else None
        mid = re.search(r"meeting=(\d+)", href or "")
        if not mid:
            continue
        title = re.split(r"\s+-\s+", heading, maxsplit=1)
        mtype = None
        tdiv = tds[0].select_one(".margin-top-10")
        if tdiv:
            mtype = squash(tdiv.get_text(" ").replace("Meeting Type:", "")) or None
        loc = None
        if len(tds) > 1:
            parts = {}
            for key in ("description", "line1", "csz"):
                sp = tds[1].select_one(f'span[id$="-{key}"]')
                if sp and squash(sp.get_text()):
                    parts[key] = squash(sp.get_text())
            if parts:
                address = ", ".join(p for p in (parts.get("line1"), parts.get("csz")) if p) or None
                loc = {"name": parts.get("description"), "address": address}
        stream = None
        for a in tr.select("a[href]"):
            if "Streaming Meeting URL" in a.get_text() and re.search(
                r"youtube\.com/watch|youtu\.be/|youtube\.com/live/", a["href"]
            ):
                stream = a["href"]
        out.append(
            BoardBookMeeting(
                meeting_id=mid.group(1),
                meeting_date=d,
                start_time=find_time(heading),
                title=title[1] if len(title) > 1 else heading,
                meeting_type=mtype,
                location=loc,
                stream_url=stream,
                agenda_url=urljoin(BASE, agenda["href"]) if agenda else None,
                minutes_url=urljoin(BASE, minutes["href"]) if minutes else None,
            )
        )
    return out


_PROCEDURAL_SECTIONS = re.compile(
    r"^(CALL TO ORDER|ROLL CALL|ADJOURNMENT|ADJOURN|PUBLIC COMMENT|EXECUTIVE SESSION|PLEDGE)", re.I
)
_INFO_SECTIONS = re.compile(
    r"^(CELEBRATIONS?|INFORMATION|TEACHING AND LEARNING|RECOGNITIONS?|REPORTS?)\b", re.I
)
_NUM = re.compile(r"^(\d{1,2}(?:\.\d{1,2})*)\.\s+(.*)$")


def _bb_kind(section: str, title: str) -> str:
    if _PROCEDURAL_SECTIONS.match(section) or is_procedural_title(title):
        return "procedural"
    if re.match(r"(consider|approve|adopt|accept|authorize|award)\b", title, re.I):
        return "action"
    if _INFO_SECTIONS.match(section) or re.search(r"\breport\b", title, re.I):
        return "info"
    return "info"


def parse_agenda_page(html: str) -> ParsedAgenda:
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text() if soup.title else ""
    meeting_date = find_date(title)
    start = find_time(title)
    rows = []
    for tr in soup.select("tr.agenda-item-information"):
        fc = tr.select_one("div.form-check")
        if fc is None:
            continue
        text = squash(fc.get_text(" "))
        pm = re.search(r"padding-left:\s*([\d.]+)em", str(tr))
        level = float(pm.group(1)) if pm else 0.0
        m = _NUM.match(text)
        if not m:
            continue
        rows.append((level, m.group(1), m.group(2), tr.get("data-agendaitemid")))
    items: list[ParsedItem] = []
    section = ""
    children: dict[str, int] = {}
    for level, num, _text, _ in rows:
        if level > 0:
            parent = num.rsplit(".", 1)[0]
            children[parent] = children.get(parent, 0) + 1
    for level, num, text, agenda_item_id in rows:
        if level == 0:
            section = text
            if children.get(num):
                continue
            # A section with no sub-items is itself the item (e.g. PUBLIC COMMENT).
        items.append(
            ParsedItem(
                item_key=f"bb:{agenda_item_id}" if agenda_item_id else f"num:{num}",
                ordinal=len(items) + 1,
                section=section.title() if section.isupper() else section,
                number=num,
                kind=_bb_kind(section, text),
                title=text,
                text=text,
            )
        )
    return ParsedAgenda(
        meeting_date=meeting_date, start_time=start, location_text=None, items=items
    )


def minutes_pdf_url(minutes_page_html: str) -> str | None:
    soup = BeautifulSoup(minutes_page_html, "html.parser")
    inp = soup.select_one("#NewDocumentViewerDocumentID")
    if inp is None or not inp.get("value", "").isdigit():
        return None
    return f"{BASE}/Documents/DownloadPDF/{inp['value']}?org=2994"


@dataclass
class BoardMotion:
    applies_to: list[str]
    outcome: ParsedOutcome
    section_number: str | None = None


@dataclass
class ParsedBoardMinutes:
    attendance: list[tuple[str, str]]
    items: dict[str, str] = field(default_factory=dict)  # number -> title in minutes
    motions: list[BoardMotion] = field(default_factory=list)


# One member per line: "Jeff Terry: Present". OCR leaves stray marks around the
# word ("Tyler Loop: , Present", "Don Jacimore: Present '"), and a note may
# follow ("Present (Virtual)"). A second colon means a roll call line ("Tyler
# Loop: Absent, Jason Cunningham: Yea, ..."), which is not the attendance.
_ATTEND = re.compile(
    r"^([A-Z][A-Za-z.'-]+(?: [A-Z][A-Za-z.'-]+){1,3}):\s*[,.;]?\s*(Present|Absent)\b[^:]*$"
)
_VOTE_PAIR = re.compile(
    r"([A-Z][A-Za-z.'-]+(?: [A-Z][A-Za-z.'-]+){1,3}):\s*(Yea|Nay|Abstain|Absent|Present)\b"
)
_COUNT = re.compile(
    r"\bYea:\s*(\d{1,2})(?:,\s*Nay:\s*(\d{1,2}))?(?:,\s*Abstain:\s*(\d{1,2}))?(?:,\s*Absent:\s*(\d{1,2}))?"
)
_MOTION = re.compile(
    r"This motion,\s+made by\s+(.+?)\s+and\s+seconded by\s+(.+?),\s+(Carried|Failed|Passed)\b",
    re.S | re.I,
)
# Motion text starts with a capital "To" and a lowercase verb ("To approve").
# Section headings are all caps ("CALL TO ORDER"), so they never match.
_MOTION_START = re.compile(r"\bTo [a-z]")
_RANGE = re.compile(
    r"items?\s+(\d{1,2})\.(\d{1,2})\s+(?:through|-|to)\s+(?:\d{1,2}\.)?(\d{1,2})", re.I
)
_LIST = re.compile(r"items?\s+((?:\d{1,2}\.\d{1,2}(?:,\s*|\s+and\s+)?)+)", re.I)
# "... and to table item 6.19 to be voted on at the end of the meeting": a
# second clause that puts some items off while the motion approves the rest.
_DEFER_CLAUSE = re.compile(
    r"\band (to (?:table|postpone|defer|withdraw|continue)\s+"
    r"items?\s+((?:\d{1,2}\.\d{1,2}(?:,\s*|\s+and\s+)?)+).*)$",
    re.I | re.S,
)
# "To pull items 6.5, 6.14 ... for further discussion" decides nothing.
_PULL = re.compile(r"^To pull\b", re.I)
# A carried motion to reject or deny means the item itself failed.
_REJECT = re.compile(r"^To (reject|deny)\b", re.I)
_POS = {"yea": "yes", "nay": "no", "abstain": "abstain", "absent": "absent", "present": "present"}


def parse_board_minutes(text: str) -> ParsedBoardMinutes:
    lines = [squash(ln) for ln in text.splitlines()]
    attendance: list[tuple[str, str]] = []
    for ln in lines:
        m = _ATTEND.match(ln)
        # The first line for a name is the roll at the start of the meeting.
        if m and all(m.group(1) != name for name, _ in attendance):
            attendance.append((m.group(1), m.group(2).lower()))
    out = ParsedBoardMinutes(attendance=attendance)

    # Walk numbered headings so each motion knows which item it follows.
    flat_parts: list[tuple[str | None, str | None, str]] = []  # (section, item, line)
    section = item = None
    for ln in lines:
        if not ln:
            continue
        m = _NUM.match(ln)
        if m:
            num = m.group(1)
            if "." in num:
                item = num
                out.items[num] = m.group(2)
            else:
                section, item = num, None
        flat_parts.append((section, item, ln))

    joined = ""
    index: list[tuple[int, str | None, str | None]] = []
    for sec, it, ln in flat_parts:
        index.append((len(joined), sec, it))
        joined += ln + " "

    def ctx_at(pos: int) -> tuple[str | None, str | None]:
        sec = it = None
        for start, s, i in index:
            if start > pos:
                break
            sec, it = s, i
        return sec, it

    motions = list(_MOTION.finditer(joined))
    for k, mm in enumerate(motions):
        end = motions[k + 1].start() if k + 1 < len(motions) else len(joined)
        tail = joined[mm.end() : end]
        # Votes run until the count line.
        cm = _COUNT.search(tail)
        vote_zone = tail[: cm.start()] if cm else ""
        roll = [(n, _POS[p.lower()]) for n, p in _VOTE_PAIR.findall(vote_zone)]
        carried = mm.group(3).lower() in ("carried", "passed")
        floor = motions[k - 1].end() if k else 0
        window_start = max(floor, mm.start() - 600)
        starts = list(_MOTION_START.finditer(joined, window_start, mm.start()))
        if not starts:
            continue
        mstart = starts[-1].start()
        # OCR splits "6.14" as "6. 14".
        motion_text = re.sub(r"(\d)\. (\d{2})\b", r"\1.\2", squash(joined[mstart : mm.start()]))
        as_written = squash(joined[mstart : mm.end()]) + "."
        clause = _DEFER_CLAUSE.search(motion_text)
        main_text = motion_text[: clause.start()] if clause else motion_text
        rejected = bool(_REJECT.match(motion_text))
        if _PULL.match(motion_text):
            status, label = "see_source", "Pulled for discussion (see minutes)"
        elif rejected:
            status, label = ("failed", "Rejected") if carried else ("see_source", "See minutes")
        else:
            status, label = defer_outcome(main_text, carried) or (
                ("passed", "Passed") if carried else ("failed", "Failed")
            )
        oc = ParsedOutcome(status=status, label=label, vote_kind=None, as_written=as_written)
        if cm:
            yes = int(cm.group(1))
            no = int(cm.group(2)) if cm.group(2) else 0
            abstain = int(cm.group(3)) if cm.group(3) else None
            absent = int(cm.group(4)) if cm.group(4) else None
            oc.vote_kind = "tally"
            oc.yes, oc.no, oc.abstain, oc.absent = yes, no, abstain, absent
            oc.as_written = f"{as_written} {cm.group(0)}"
            ny = sum(1 for _, p in roll if p == "yes")
            nn = sum(1 for _, p in roll if p == "no")
            if roll and ny == yes and nn == no:
                oc.vote_kind = "named"
                oc.roll = roll
            oc.label = (
                f"{oc.label} {yes}-{no}"
                if status in ("passed", "failed")
                else (f"{oc.label}, {yes}-{no}" if status != "see_source" else oc.label)
            )
        if rejected and status == "failed" and oc.yes is not None:
            # A "Yea" here is a vote against the item, so neither the names nor
            # the counts are positions on it; the label says what the tally was.
            oc.label = f"Rejected, {oc.yes}-{oc.no} on a motion to reject"
            oc.yes = oc.no = oc.abstain = oc.absent = None
            oc.roll = None
        if status == "see_source" and label.startswith("Pulled"):
            # The tally and names belong to the motion to pull, not to the item.
            oc.yes = oc.no = oc.abstain = oc.absent = None
            oc.vote_kind, oc.roll = None, None
        sec, it = ctx_at(mstart)
        applies: list[str] = []
        rm = _RANGE.search(main_text)
        lm = _LIST.search(main_text)
        if rm:
            major = rm.group(1)
            applies = [f"{major}.{n}" for n in range(int(rm.group(2)), int(rm.group(3)) + 1)]
        elif lm:
            applies = re.findall(r"\d{1,2}\.\d{1,2}", lm.group(1))
        elif it:
            applies = [it]
        out.motions.append(BoardMotion(applies_to=applies, outcome=oc, section_number=sec))
        if clause:
            put_off = re.findall(r"\d{1,2}\.\d{1,2}", clause.group(2))
            st, lb = defer_outcome(clause.group(1), carried) or ("see_source", "See minutes")
            if st not in ("passed", "failed", "see_source") and oc.yes is not None:
                lb = f"{lb}, {oc.yes}-{oc.no}"
            sub = replace(oc, status=st, label=lb)
            out.motions.append(BoardMotion(applies_to=put_off, outcome=sub, section_number=sec))
    return out


def match_board_items(
    items: list[ParsedItem], minutes: ParsedBoardMinutes, threshold: float = 0.6
) -> dict[str, ParsedOutcome]:
    """item_key -> outcome. Number must match AND the titles must agree."""
    out: dict[str, ParsedOutcome] = {}
    for motion in minutes.motions:
        for num in motion.applies_to:
            minutes_title = minutes.items.get(num)
            if not minutes_title:
                continue
            for it in items:
                if it.number == num and similarity(it.title, minutes_title) >= threshold:
                    out[it.item_key] = motion.outcome
    return out


def minutes_items_as_agenda(minutes: ParsedBoardMinutes) -> list[ParsedItem]:
    """Items as printed in the minutes, for meetings whose agenda page is gone."""
    items: list[ParsedItem] = []
    for num, title in minutes.items.items():
        items.append(
            ParsedItem(
                item_key=f"num:{num}",
                ordinal=len(items) + 1,
                section=None,
                number=num,
                kind=_bb_kind("", title),
                title=title,
                text=title,
            )
        )
    return items
