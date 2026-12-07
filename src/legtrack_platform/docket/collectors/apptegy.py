"""Parsers for school boards whose district sites run on Apptegy (Thrillshare).

A district's own domain sits behind a bot challenge, so documents are read
from the Thrillshare content API the site itself calls:
``{API}/{section}/documents?folder_id=N`` lists a folder's PDFs and subfolders,
paged with ``page_no``. Boards file agendas and minutes in year folders, some
with month folders below. Roster pages are drawn in the browser, but the page
HTML carries each text block as escaped JSON, which is enough to read.

Agendas open with a header (meeting date, time, sometimes the kind of meeting)
and then number their items, with lettered or bulleted sub-items. Scanned
agendas come through OCR, so Roman numerals are often misread ("Il.", "Vil.");
items are numbered by position rather than by the numeral as read.

Minutes record each motion, who made and seconded it, and the result as
written. Three kinds of result are read:

- named votes: "Yeas: Hollingsead, Hopper, Carter, Winstead / Nays: None /
  Motion carried." (Armorel),
- a count: "Motion passed 5-0" (Osceola, Lake Hamilton), "Motion passed 7/0."
  (Manila),
- "Motion passed, all voted in favor" (Gosnell), stored as unanimous with no
  names.

A motion whose wording names no result is left without an outcome.
"""

from __future__ import annotations

import html as htmllib
import re
from dataclasses import dataclass, field
from datetime import date, time

from ..parsing import defer_outcome, find_date, find_time, is_procedural_title, squash
from .civicplus import ParsedItem, ParsedOutcome

API = "https://thrillshare-cmsv2.services.thrillshare.com/api/v2/s"

# ---------------------------------------------------------------------------
# Folder listing
# ---------------------------------------------------------------------------


@dataclass
class ApFile:
    name: str
    url: str
    # Folder names from the walk's root down to the file.
    path: tuple[str, ...] = ()


@dataclass
class ApFolder:
    id: int
    name: str
    count: int


def folder_url(section: int, folder_id: int, page: int = 1) -> str:
    url = f"{API}/{section}/documents?folder_id={folder_id}"
    return url if page == 1 else f"{url}&page_no={page}"


def parse_folder(data: dict) -> tuple[list[ApFile], list[ApFolder], int]:
    """PDFs, subfolders and the page count of one folder listing."""
    files = [
        ApFile(name=squash(d.get("file_name") or ""), url=d["url"])
        for d in data.get("documents", [])
        if (d.get("file_extension") or "").lower() == "pdf" and d.get("url")
    ]
    meta = data.get("meta") or {}
    folders = [
        ApFolder(
            id=int(f["id"]),
            name=squash(f.get("folder_name") or ""),
            count=f.get("asset_count") or 0,
        )
        for f in meta.get("folders") or data.get("items") or []
        if "folder_name" in f
    ]
    last = (meta.get("links") or {}).get("last") or ""
    m = re.search(r"page_no=(\d+)", last)
    return files, folders, int(m.group(1)) if m else 1


_YEAR = re.compile(r"(?<!\d)(20\d{2})(?!\d)")
# "2024-25 Agendas": a school year whose second year is written short.
_SHORT_RANGE = re.compile(r"(?<!\d)20\d{2}\s*[-\u2013]\s*(\d{2})(?!\d)")


def before_year(name: str, year: int) -> bool:
    """True when every year a folder or file name gives is earlier than ``year``
    ("2023-2024 Board Minutes", "2023-24 Agendas", "September 2024"). A name
    with no year is kept."""
    years = [int(y) for y in _YEAR.findall(name)]
    years += [2000 + int(y) for y in _SHORT_RANGE.findall(name)]
    return bool(years) and max(years) < year


@dataclass(frozen=True)
class Board:
    """Where one board files its documents on Thrillshare."""

    section: int
    publisher: str
    # Root folders, walked down through year and month folders.
    agenda_folders: tuple[int, ...]
    minutes_folders: tuple[int, ...]
    roster_url: str | None = None
    # File names that are not meeting documents.
    skip: str | None = None


BOARDS = {
    "armorel-school-board": Board(
        section=34139,
        publisher="Armorel School District",
        agenda_folders=(20195373,),
        minutes_folders=(20195144,),
        roster_url="https://armorelar.sites.thrillshare.com/page/board-of-education",
    ),
    # Gosnell's agendas are scans, and poppler cannot open some of them; the
    # minutes carry the decisions.
    "gosnell-school-board": Board(
        section=99478,
        publisher="Gosnell School District",
        agenda_folders=(),
        minutes_folders=(20199135,),
        roster_url="https://gosnellar.sites.thrillshare.com/page/school-board",
    ),
    "osceola-school-board": Board(
        section=127149,
        publisher="Osceola School District",
        agenda_folders=(20279384,),
        minutes_folders=(20279321,),
        roster_url="https://osceolasdar.sites.thrillshare.com/page/school-board",
    ),
    "manila-school-board": Board(
        section=248439,
        publisher="Manila School District",
        agenda_folders=(21455110,),
        minutes_folders=(21455098,),
    ),
    "lake-hamilton-school-board": Board(
        section=84565,
        publisher="Lake Hamilton School District",
        agenda_folders=(23691863,),
        minutes_folders=(23691742,),
        skip=r"personnel action",
    ),
}


# ---------------------------------------------------------------------------
# Shared text helpers
# ---------------------------------------------------------------------------

_LEADER = re.compile(r"\s*(?:…[….]*|\.{3,}[….]*)\s*")
_WEEKDAY = re.compile(r"\b(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b", re.I)
_MEET_WORD = re.compile(r"\b(met|meet|meeting|session|held)\b", re.I)


def _lines(text: str) -> list[str]:
    text = text.replace("\f", "\n").replace("​", "")
    return [ln.rstrip() for ln in text.splitlines()]


def meeting_kind(text: str) -> str:
    """The kind of meeting a header or opening sentence names."""
    if re.search(r"\bexpulsion\b", text, re.I):
        return "Expulsion Hearing"
    if re.search(r"\bwork session\b", text, re.I):
        return "Work Session"
    # "called the meeting to order" is not a called meeting.
    if re.search(r"\bspecial\b|\bcalled\s+(?:board\s+)?(?:meeting|session)\b", text, re.I):
        return "Special Board Meeting"
    # Manila's scans read "Regular" as "Reqular".
    if re.search(r"\bre[gq]ular\b", text, re.I):
        return "Regular Board Meeting"
    return "Board Meeting"


# "Minutes of Previous Meeting July 16, 2026" and "minutes from the regular
# meeting held July 20, 2026" name an earlier meeting, not this one.
_EARLIER = re.compile(
    r"(?:\b(?:previous|prior|last)\b|\bminutes\b[^.]{0,120}\bheld\b)[^.]{0,30}$", re.I
)


def _meeting_date(head: str, default: date | None = None) -> date | None:
    """The date the meeting is on: one next to a weekday or "met/meeting/
    session" wins over a memo date printed above it. ``default`` (the date in
    the file name) stands in when scanning garbled the month."""
    flat = squash(head)
    best = None
    for m in re.finditer(
        r"\b(January|February|March|April|May|June|July|August|September|October|November"
        r"|December)\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}",
        flat,
        re.I,
    ):
        d = find_date(m.group(0).title())
        before = flat[max(0, m.start() - 100) : m.start()]
        if d is None or _EARLIER.search(before):
            continue
        if _WEEKDAY.search(flat[max(0, m.start() - 12) : m.start()]) or _MEET_WORD.search(before):
            return d
        best = best or d
    return best or default


_NAME_DATE = re.compile(r"(?<!\d)(\d{1,2})\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{4}|\d{2})(?!\d)")


def name_date(name: str) -> date | None:
    """The date a file name gives ("School Board Minutes 07- 17- 2025",
    "8/17/26 Board Minutes", "Minutes-September 30, 2026")."""
    m = _NAME_DATE.search(name)
    if m:
        year = int(m.group(3))
        try:
            return date(year + 2000 if year < 100 else year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    return find_date(name.title())


# ---------------------------------------------------------------------------
# Agendas
# ---------------------------------------------------------------------------


@dataclass
class ApAgenda:
    title: str
    meeting_date: date
    start_time: time | None
    items: list[ParsedItem]


_ROMAN_OCR = r"(?:[IVXivxl|1]{1,4}|M[l1I]|[IV][il1]{1,3}|V[il1]{1,3})"
_TOP_DIGIT = re.compile(r"^\s*(?:Agenda Item\s+)?(\d{1,2})[.:;)]\s+(\S.*)$", re.I)
_TOP_ROMAN = re.compile(r"^\s*" + _ROMAN_OCR + r"[.:;)]\s*\|?\s+(\S.*)$")
_SUB = re.compile(r"^\s*(?:([A-Za-z])[.)]|[●•▪◦·])\s*(\S.*)$")
_ROMAN = ["I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII", "XIII", "XIV"]
_AGENDA_PROCEDURAL = re.compile(
    r"^(Call(ed)? (the )?Meeting to Order|Call to Order|Establish\w* (of )?(a )?Quorum|Roll Call"
    r"|Invocation|Prayer|Pledge|Opening Prayer|Welcome|Adjourn\w*|Executive Session"
    r"|Return to Open Session|Approv\w* (of )?(the )?(Minutes|Agenda)|Minutes of (the )?Previous)",
    re.I,
)
_AGENDA_ACTION = re.compile(
    r"^(To )?(Approv|Consider|Adopt|Accept|Award|Authoriz|Elect|Appoint|Ratify|Renew|Resolution"
    r"|Hiring|Bids?\b|Personnel|Purchas|Contract)",
    re.I,
)


def _top_match(line: str, roman: bool) -> tuple[str | None, str] | None:
    if roman:
        m = _TOP_ROMAN.match(line)
        return (None, m.group(1)) if m else None
    m = _TOP_DIGIT.match(line)
    return (m.group(1), m.group(2)) if m else None


def parse_agenda(text: str, default_date: date | None = None) -> ApAgenda | None:
    lines = _lines(text)
    digit_tops = sum(1 for ln in lines if _TOP_DIGIT.match(ln))
    roman = digit_tops < 2
    first = next((i for i, ln in enumerate(lines) if _top_match(ln, roman)), None)
    if first is None:
        return None
    head = "\n".join(lines[:first])
    meeting_date = _meeting_date(head, default_date)
    if meeting_date is None:
        return None
    head_lines = [ln for ln in lines[:first] if ln.strip()]
    date_at = next(
        (i for i, ln in enumerate(head_lines) if find_date(ln) == meeting_date),
        0,
    )
    start = next(
        (t for ln in head_lines[date_at:] + head_lines[:date_at] if (t := find_time(ln))),
        None,
    )

    raw: list[dict] = []
    top: dict | None = None
    current: dict | None = None
    gap = False
    for line in lines[first:]:
        if not line.strip():
            gap = True
            continue
        line = _LEADER.sub(" - ", line)
        tm = _top_match(line, roman)
        sm = _SUB.match(line) if top is not None and not tm else None
        if tm:
            n = len(raw) + 1
            number = tm[0] or (_ROMAN[n - 1] if n <= len(_ROMAN) else str(n))
            top = {"n": n, "number": number, "title": _item_title(tm[1]), "subs": []}
            raw.append(top)
            current = top
        elif sm:
            k = len(top["subs"])
            letter = (sm.group(1) or chr(ord("a") + k)).lower()
            current = {
                "n": f"{top['n']}{letter}",
                "number": f"{top['number']}{letter}",
                "title": _item_title(sm.group(2)),
            }
            top["subs"].append(current)
        elif current is not None and not gap and not current["title"].endswith((".", ":")):
            # A wrapped item line.
            current["title"] = squash(f"{current['title']} {line}")
        gap = False
        if tm and re.match(r"Adjourn", top["title"], re.I):
            break

    items: list[ParsedItem] = []
    for r in raw:
        if r["subs"]:
            for s in r["subs"]:
                items.append(_agenda_item(len(items) + 1, r["title"].rstrip(":"), s))
        else:
            items.append(_agenda_item(len(items) + 1, None, r))
    return ApAgenda(
        title=meeting_kind(head),
        meeting_date=meeting_date,
        start_time=start,
        items=items,
    )


def _item_title(s: str) -> str:
    s = squash(s.replace("*", " ")).strip(" |-")
    return s


def _agenda_item(ordinal: int, section: str | None, r: dict) -> ParsedItem:
    title = r["title"]
    if _AGENDA_PROCEDURAL.match(title) or is_procedural_title(title):
        kind = "procedural"
    elif _AGENDA_ACTION.match(title) or (section and re.search(r"\baction\b", section, re.I)):
        kind = "action"
    else:
        kind = "info"
    return ParsedItem(
        item_key=f"agenda:{r['n']}",
        ordinal=ordinal,
        section=section,
        number=r["number"],
        kind=kind,
        title=title,
        text=title,
    )


# ---------------------------------------------------------------------------
# Minutes
# ---------------------------------------------------------------------------


@dataclass
class ApMinutes:
    title: str
    meeting_date: date
    start_time: time | None
    present: list[str]
    absent: list[str]
    items: list[ParsedItem]
    outcomes: dict[str, ParsedOutcome] = field(default_factory=dict)


# The result of a motion: "Motion carried.", "Motion passed 5-0",
# "Motion was passed 5-0.", "Motion passed 7/0.", "Motion passed, all voted in
# favor", or a bare count after the seconder ("second by Matt Diggs; passed 5-0").
_RESULT = re.compile(
    r"(?:\bmotions?\s+(?:was\s+)?(?P<verb>passed|carried|approved|failed|died)\b"
    r"|(?<=[;,]\s)(?P<verb2>passed|carried|failed)(?=\s*\d))"
    r"(?P<rest>\s*[,;:]?\s*(?:by a vote of\s*)?(?P<y>\d{1,2})\s*[-/\u2013]\s*(?P<n>\d{1,2})\b"
    r"|\s*[,;:]?\s*all (?:members )?voted in favor|\s+unanimously)?",
    re.I,
)
# Where a motion's sentence starts.
_START = re.compile(
    r"\b(?:A\s+)?[Mm]otion\s+was\s+made\s+by\b"
    r"|\bThere\s+was\s+a\s+motion\b"
    r"|\b(?:(?:Mr|Mrs|Ms|Dr)\.\s+)?[A-Z][\w'\u2019-]+(?:\s+[A-Z][\w'\u2019.-]*){0,3}\s+made\s+a\s+motion\b"
    r"|\bMotion\s+to\b"
    r"|\bThe\s+[Bb]oard\s+voted\s+to\b"
)
_WHAT = [
    # Armorel: "A motion was made by Mr. Hopper and seconded by Mrs. Winstead to approve ..."
    re.compile(
        r"motion was made by .{2,60}? and seconded by .{2,60}? to (?P<what>.+?)(?:\.\s|\.?\s*Yeas?:|$)",
        re.I,
    ),
    # Manila: "Motion was made by Monte Middleton to accept ... Seconded by ..."
    re.compile(r"motion was made by .{2,60}? to (?P<what>.+?)\.?\s+Seconded by", re.I),
    # Osceola: "Jacqueline Baker made a motion to approve ... and Denise Williams seconded"
    re.compile(
        r"made a\s+motion to (?P<what>.+?)\s+and\s+(?:(?:Mr|Mrs|Ms|Dr)\.\s+)?"
        r"(?:[A-Z][\w'\u2019.-]*\s+){1,3}seconded",
    ),
    # Gosnell: "Motion to approve ... Motion: John Weiss"
    re.compile(r"^Motion to (?P<what>.+?)\s+Motion:", re.I),
    # Manila and Osceola: "Motion to adjourn was made by ..."
    re.compile(r"^Motion to (?P<what>.+?)\s+was made by", re.I),
    # Lake Hamilton: "There was a motion to approve ..., by Dr. Brian Peters, second by ..."
    re.compile(r"There was a motion to (?P<what>.+?),?\s+by\s+(?:Mr|Mrs|Ms|Dr)?\.?\s*[A-Z]", re.I),
    # Lake Hamilton: "The Board voted to approve ... . Motion by ..."
    re.compile(
        r"The board voted to (?P<what>.+?)(?:\.\s+(?:Motion by|[A-Z][\w'\u2019.-]* [A-Z][\w'\u2019-]* made a motion)|;)",
        re.I,
    ),
    # Lake Hamilton, 2025: "A motion was made by Dr. Brian Peters, seconded by Mr. Mark
    # Curry, to accept ..." and "Mr. Mark Curry made a motion, seconded by ..., to approve ..."
    re.compile(
        r"(?:motion was made by .{2,60}?|made a\s+motion),\s*seconded by .{2,60}?,\s*"
        r"to (?P<what>.+?)\.?$",
        re.I,
    ),
    re.compile(r"made a\s+motion to (?P<what>.+?)(?:\.\s|,?\s+second)", re.I),
]
_VOTES = re.compile(
    r"Yeas?:\s*(?P<yeas>.*?)\s*Nays?:\s*(?P<nays>.*?)"
    r"(?:\s*Abstain\w*:\s*(?P<abstain>.*?))?(?:\s*Absent:\s*(?P<absent>.*?))?\s*$",
    re.I | re.S,
)
_MINUTES_PROCEDURAL = re.compile(
    r"^(adjourn|(?:approve|accept|adopt) the agenda|go into executive session|enter executive"
    r"|(?:approve|accept)\b.{0,80}\bminutes\b)",
    re.I,
)
_HONORIFIC = re.compile(r"^(?:Mr|Mrs|Ms|Miss|Dr)\.?\s+")


def _clean_minutes(text: str) -> str:
    """Drop page headers a scan repeats on every page (Osceola prints the
    district, board, meeting and date at the top of each page)."""
    lines = _lines(text)
    head = [squash(ln) for ln in lines if ln.strip()][:6]
    seen: set[str] = set()
    out: list[str] = []
    for ln in lines:
        s = squash(ln)
        if s in head:
            if s in seen:
                continue
            seen.add(s)
        out.append(ln)
    return "\n".join(out)


def _attendance(head: str) -> tuple[list[str], list[str]]:
    """Board members named as present and absent, as written."""
    flat = squash(head.replace("\n", ", "))
    pm = re.search(
        r"(?:Members\s+)?Present:\s*(?P<p>.*?)(?:\bAbsent:\s*(?P<a>.*?))?"
        r"(?=,?\s*(?:Others present|Also present|ITEMS OF BUSINESS|BUSINESS|ROLL CALL|INFORMATIONAL"
        r"|ACTION ITEMS|VISITORS|\d{1,2}\.\s)|$)",
        flat,
        re.I,
    )
    if not pm:
        return [], []

    def names(s: str | None) -> list[str]:
        out = []
        for part in re.split(r"[,;]", s or ""):
            n = _HONORIFIC.sub("", squash(part.strip(" _.")))
            if not n or re.search(r"superintendent|recorder|none", n, re.I):
                continue
            if re.fullmatch(r"[A-Z][\w'\u2019.-]*(?: [A-Z][\w'\u2019.-]*){1,3}", n):
                out.append(n)
        return out

    return names(pm.group("p")), names(pm.group("a"))


def parse_minutes(
    text: str, members: list[str] | None = None, default_date: date | None = None
) -> ApMinutes | None:
    """Motions and their results. ``members`` (full names from the roster)
    turns the surnames in a "Yeas:" line into full names. ``default_date`` is
    the date in the file name, used when the text gives none."""
    text = _clean_minutes(text)
    lines = _lines(text)
    head = "\n".join(lines[:20])
    meeting_date = _meeting_date(head, default_date)
    if meeting_date is None:
        return None
    flat_head = squash(head)
    dm = re.search(re.escape(str(meeting_date.year)), flat_head)
    start = find_time(flat_head[dm.end() :] if dm else flat_head) or find_time(flat_head)
    present, absent = _attendance("\n".join(lines[:40]))
    full = {_surname(n): n for n in [*(members or []), *present, *absent]}

    flat = squash(text)
    items: list[ParsedItem] = []
    outcomes: dict[str, ParsedOutcome] = {}
    floor = 0
    for rm in _RESULT.finditer(flat):
        starts = list(_START.finditer(flat, floor, rm.start()))
        floor = rm.end()
        if not starts:
            continue
        # The first motion phrase after the last result; "Motion: John Weiss"
        # (Gosnell's mover line) is not a new motion.
        s = next((x for x in starts if not flat.startswith("Motion:", x.start())), None)
        if s is None:
            continue
        mstart = s.start()
        motion = flat[mstart : rm.start()].strip()
        as_written = flat[mstart : rm.end()].strip()
        if not as_written.endswith("."):
            as_written += "."
        what = _what(motion)
        title = _motion_title(what) if what else _first_sentence(motion)
        verb = (rm.group("verb") or rm.group("verb2")).lower()
        carried = verb in ("passed", "carried", "approved")
        oc = _outcome(motion, what, carried, rm, as_written, full)
        key = f"minutes:{len(items) + 1}"
        if _MINUTES_PROCEDURAL.match(what or "") or re.match(r"Adjourn", title, re.I):
            kind = "procedural"
        else:
            kind = "action"
        items.append(
            ParsedItem(
                item_key=key,
                ordinal=len(items) + 1,
                section=None,
                number=None,
                kind=kind,
                title=title,
                text=as_written,
            )
        )
        outcomes[key] = oc
    return ApMinutes(
        title=meeting_kind(squash(" ".join(lines[:8]))),
        meeting_date=meeting_date,
        start_time=start,
        present=present,
        absent=absent,
        items=items,
        outcomes=outcomes,
    )


def _what(motion: str) -> str | None:
    for rx in _WHAT:
        m = rx.search(motion)
        if m:
            return squash(m.group("what")).strip(" ,;")
    return None


def _motion_title(what: str) -> str:
    t = re.sub(r",?\s+as presented(?: herein)?\.?$", "", what, flags=re.I).strip(" .,;")
    return t[:1].upper() + t[1:] if t else what


def _first_sentence(motion: str) -> str:
    m = re.match(r"(.{10,200}?[.;])(?:\s|$)", motion)
    return squash(m.group(1) if m else motion[:200]).rstrip(".;")


def _surname(name: str) -> str:
    words = _HONORIFIC.sub("", squash(name)).split()
    return words[-1].lower() if words else ""


def _names(s: str | None, full: dict[str, str]) -> list[str]:
    out = []
    # "Jowers, Hopper, Carter. Winstead": a typed period between names too.
    for part in re.split(
        r",|;|\band\b|(?<!\bMr)(?<!\bMrs)(?<!\bMs)(?<!\bDr)\.\s+(?=[A-Z])", s or ""
    ):
        n = _HONORIFIC.sub("", squash(part)).strip(" .")
        if not n or n.lower() == "none":
            continue
        out.append(full.get(_surname(n), n))
    return out


def _outcome(
    motion: str,
    what: str | None,
    carried: bool,
    rm: re.Match,
    as_written: str,
    full: dict[str, str],
) -> ParsedOutcome:
    deferred = defer_outcome(f"to {what}", carried) if what else None
    status, label = deferred or (("passed", "Passed") if carried else ("failed", "Failed"))
    oc = ParsedOutcome(status=status, label=label, vote_kind=None, as_written=as_written)
    votes = _VOTES.search(motion)
    rest = (rm.group("rest") or "").lower()
    if votes:
        yeas = _names(votes.group("yeas"), full)
        nays = _names(votes.group("nays"), full)
        abstain = _names(votes.group("abstain"), full)
        oc.vote_kind = "named"
        oc.roll = (
            [(n, "yes") for n in yeas]
            + [(n, "no") for n in nays]
            + [(n, "abstain") for n in abstain]
        )
        oc.yes, oc.no = len(yeas), len(nays)
        if abstain:
            oc.abstain = len(abstain)
        if status in ("passed", "failed"):
            oc.label = f"{label} {oc.yes}-{oc.no}"
    elif rm.group("y"):
        a, b = int(rm.group("y")), int(rm.group("n"))
        oc.vote_kind = "tally"
        # The count is the winning side first only when it says so.
        if (carried and a >= b) or (not carried and a <= b):
            oc.yes, oc.no = a, b
            if status in ("passed", "failed"):
                oc.label = f"{label} {a}-{b}"
    elif "favor" in rest or "unanimous" in rest:
        if status == "passed":
            oc.vote_kind = "unanimous"
            oc.label = "Passed unanimously"
    return oc


# ---------------------------------------------------------------------------
# Board roster (the district's school board page)
# ---------------------------------------------------------------------------


@dataclass
class ApMember:
    full_name: str
    role: str | None
    zone: str | None


def page_text(html: str) -> list[str]:
    """Lines of the page's text blocks. The blocks are HTML strings inside the
    page's JSON state, escaped once or twice."""
    s = html
    for _ in range(3):
        s = (
            s.replace("\\u003C", "<")
            .replace("\\u003c", "<")
            .replace("\\u003E", ">")
            .replace("\\u003e", ">")
            .replace("\\u0026", "&")
            .replace('\\"', '"')
            .replace("\\\\", "\\")
        )
    out: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(r'"type":"CONTENT_NODE_TEXT","content":\{"html":"(.*?)"\}', s):
        block = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>|</div>", "\n", m.group(1))
        block = htmllib.unescape(re.sub(r"<[^>]+>", "", block))
        if block in seen:
            continue
        seen.add(block)
        out += [squash(ln) for ln in block.splitlines() if squash(ln)]
    return out


_ROLES = (
    r"(?:President|Vice[- ]President|Secretary|Treasurer|Disbursing Officer|Board Member|Member)"
)
# Armorel: "President - Scott Jowers" then "(Zone 5 Term Renewal 2028) ..."
_ROLE_NAME = re.compile(
    rf"^(?P<role>{_ROLES})\s*-\s*(?P<name>[A-Z][\w'\u2019.-]*(?: [A-Z][\w'\u2019.-]*){{1,3}})$"
)
_ZONE = re.compile(r"^\(?\s*Zone\s+(\d{1,2})\b", re.I)
# Osceola: "Torian Bell, President - tbell@osd1.org", "Mark Baker - mbaker@osd1.org"
_NAME_EMAIL = re.compile(
    rf"^(?P<name>[A-Z][\w'\u2019.-]*(?: [A-Z][\w'\u2019.-]*){{1,3}})(?:,\s*(?P<role>{_ROLES}))?\s*-\s*\S+@\S+$"
)
# Gosnell: "Front Row: Lee Ketchum, Vice President; Donnie Wright, President; ..."
_ROW = re.compile(r"^(?:Front|Back|Middle|Top|Bottom)?\s*Row:\s*(.+)$", re.I)


def _role(r: str | None) -> str | None:
    if not r or re.fullmatch(r"(Board )?Member", r, re.I):
        return None
    return r.replace("Vice-President", "Vice President")


def parse_roster(lines: list[str]) -> list[ApMember]:
    out: list[ApMember] = []
    for i, ln in enumerate(lines):
        m = _ROLE_NAME.match(ln)
        if m:
            z = _ZONE.match(lines[i + 1]) if i + 1 < len(lines) else None
            out.append(ApMember(m.group("name"), _role(m.group("role")), z.group(1) if z else None))
            continue
        m = _NAME_EMAIL.match(ln)
        if m:
            out.append(ApMember(m.group("name"), _role(m.group("role")), None))
            continue
        m = _ROW.match(ln)
        if m:
            for part in re.split(r"[;,]", m.group(1)):
                p = squash(part)
                if re.fullmatch(_ROLES, p, re.I) and out:
                    out[-1].role = _role(p)
                elif re.fullmatch(r"[A-Z][\w'\u2019.-]*(?: [A-Z][\w'\u2019.-]*){1,3}", p):
                    out.append(ApMember(p, None, None))
    return out


# ---------------------------------------------------------------------------
# Agendas and minutes into meetings
# ---------------------------------------------------------------------------


def pair_meetings(
    agendas: list[ApAgenda], minutes: list[ApMinutes]
) -> list[tuple[ApAgenda | None, ApMinutes | None]]:
    """One (agenda, minutes) pair per meeting. Documents of one day pair up by
    start time, then by kind of meeting, then by the nearest start within an
    hour; a lone agenda and lone minutes on the same day are one meeting even
    when their times differ (the minutes give the time the meeting was called
    to order, which runs late after an earlier hearing)."""
    days: dict[date, tuple[list[ApAgenda], list[ApMinutes]]] = {}
    # A document posted twice (a corrected agenda next to the first one)
    # is one meeting; the later file stands.
    for a in {(a.meeting_date, a.start_time, a.title): a for a in agendas}.values():
        days.setdefault(a.meeting_date, ([], []))[0].append(a)
    for m in {(m.meeting_date, m.start_time, m.title): m for m in minutes}.values():
        days.setdefault(m.meeting_date, ([], []))[1].append(m)
    out: list[tuple[ApAgenda | None, ApMinutes | None]] = []
    for d in sorted(days):
        ags, mins = days[d]
        if len(ags) <= 1 and len(mins) <= 1:
            out.append((ags[0] if ags else None, mins[0] if mins else None))
            continue
        left = list(mins)
        pairs: list[tuple[ApAgenda, ApMinutes | None]] = []
        for a in ags:
            m = next((x for x in left if a.start_time and x.start_time == a.start_time), None)
            m = m or next((x for x in left if x.title == a.title), None)
            if m is not None:
                left.remove(m)
            pairs.append((a, m))
        # Closest start times first, so a hearing's agenda does not take the
        # minutes of the meeting that followed it.
        near = sorted(
            (
                (abs(_minutes_of(a.start_time) - _minutes_of(m.start_time)), n, k)
                for n, (a, none) in enumerate(pairs)
                if none is None and a.start_time
                for k, m in enumerate(left)
                if m.start_time
            ),
            key=lambda x: (x[0], x[1], x[2]),
        )
        taken: set[int] = set()
        for gap, n, k in near:
            if gap <= 60 and pairs[n][1] is None and k not in taken:
                pairs[n] = (pairs[n][0], left[k])
                taken.add(k)
        left = [m for k, m in enumerate(left) if k not in taken]
        out += pairs
        out += [(None, m) for m in left]
    return out


def _minutes_of(t: time) -> int:
    return t.hour * 60 + t.minute


def meeting_key(a: ApAgenda | None, m: ApMinutes | None, same_day: int) -> str:
    """The meeting's external key: its date, plus the start time when two
    meetings share the day (an expulsion hearing before the regular meeting)."""
    d = (a or m).meeting_date
    t = (a.start_time if a else None) or (m.start_time if m else None)
    return f"{d.isoformat()}T{t:%H:%M}" if same_day > 1 and t else d.isoformat()
