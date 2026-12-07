"""Parsers for the Pulaski County Quorum Court.

The county posts its agendas and minutes in a public Laserfiche Cloud portal
(repository r-67d81273): folder 34 holds agendas, folder 35 minutes, for the
full court and for its Agenda and Budget committees. The folder listing is a
JSON service; each entry carries the document id, a name such as
"AUGUST 2026 REGULAR MEETING" and template fields [name, month, type, year].
The month field and the name are sometimes wrong (an "OCTOBER 2026" file that
holds the October 2025 minutes), so the meeting date always comes from the
document itself.

Both agendas and minutes are scans with no text layer, so they are read from
the OCR text. What a document says, and what we take from it:

- The header: "PULASKI COUNTY QUORUM COURT", "9TH REGULAR MEETING" (or
  "SPECIAL MEETING", "BIENNIAL ORGANIZATIONAL MEETING"), the room, then
  "TUESDAY, SEPTEMBER 22, 2026 6:00 P.M.".
- "Items for Consideration", then "ORDINANCES" / "RESOLUTIONS" sections of
  items "26-I-57 A RESOLUTION ... Sponsor: Justice Curry". OCR reads the "I"
  as 1, J, ] or "I1"; an "A" suffix marks an amended version of the same item.
- In minutes each item is followed by the motions and, for a roll call,
  "Vote to adopt the item: 9-4" with "Ayes:", "Nays:", "Present:" and
  "Absent Non-Voting:" lists of last names. The vote that decides the item is
  the last "Vote to adopt"; votes to amend or to suspend the rules are not a
  justice's position on the item. "Present" is stored as abstain.
- A motion to withdraw the item, a first reading with no vote, a referral
  back to committee, and a unanimous voice vote are read from the minutes'
  own sentences. Anything else gets no outcome.

Committee agendas and minutes are not read: the Agenda and Budget committees
do not decide items, and the full court's minutes carry every decision.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time

from bs4 import BeautifulSoup

from ..parsing import find_time, squash
from .civicplus import ParsedItem, ParsedOutcome

REPO = "r-67d81273"
PORTAL = "https://portal.laserfiche.com/Portal"
AGENDAS_FOLDER = 34
MINUTES_FOLDER = 35
# Meeting types of the full court, as the listing's type field spells them
# ("ORGANIZATIONAL MEETI" is cut short there).
COURT_TYPES = ("REGULAR MEETING", "SPECIAL MEETING", "ORGANIZATIONAL")


def file_url(entry_id: int) -> str:
    return f"{PORTAL}/ElectronicFile.aspx?docid={entry_id}&repo={REPO}"


# ---------------------------------------------------------------------------
# Laserfiche folder listing
# ---------------------------------------------------------------------------


@dataclass
class LfEntry:
    entry_id: int
    name: str
    folder: int
    kind: str | None  # template "type" field, e.g. "REGULAR MEETING"
    year: int | None
    created: datetime | None
    modified: datetime | None


def _lf_when(s: str | None) -> datetime | None:
    """Listing timestamps are UTC (uploads at "01:33 AM" are evening uploads)."""
    try:
        return datetime.strptime(s or "", "%m/%d/%Y %I:%M:%S %p").replace(tzinfo=UTC)
    except ValueError:
        return None


def parse_listing(data: dict, folder: int) -> list[LfEntry]:
    """Electronic documents from a GetFolderListing2 response."""
    out: list[LfEntry] = []
    for e in (data.get("data") or {}).get("results") or []:
        if not e or not e.get("isEdoc") or (e.get("extension") or "").lower() != "pdf":
            continue
        cols = e.get("data") or []
        year = re.fullmatch(r"\d{4}", str(cols[3]).strip()) if len(cols) > 3 else None
        stamps = [c for c in cols if isinstance(c, str) and _lf_when(c)]
        out.append(
            LfEntry(
                entry_id=int(e["entryId"]),
                name=squash(e.get("name") or ""),
                folder=folder,
                kind=str(cols[2]).strip().upper() or None if len(cols) > 2 else None,
                year=int(year.group(0)) if year else None,
                created=_lf_when(stamps[-2]) if len(stamps) >= 2 else None,
                modified=_lf_when(stamps[-1]) if stamps else None,
            )
        )
    return out


def is_court_meeting(e: LfEntry) -> bool:
    """A full-court meeting, not a committee."""
    label = f"{e.kind or ''} {e.name}".upper()
    return "COMMITTEE" not in label and any(t in label for t in COURT_TYPES)


# ---------------------------------------------------------------------------
# Roster (pulaskicounty.net/quorum-court)
# ---------------------------------------------------------------------------


def parse_roster(html: str) -> tuple[str | None, list[tuple[str, int]]]:
    """The meeting schedule sentence and (full name, district) per justice."""
    soup = BeautifulSoup(html, "html.parser")
    people: list[tuple[str, int]] = []
    for card in soup.select(".staff__card"):
        name = card.select_one(".staff__name")
        pos = card.select_one(".staff__position")
        m = re.fullmatch(r"District\s+(\d{1,2})", squash(pos.get_text(" "))) if pos else None
        if name and m:
            people.append((squash(name.get_text(" ")), int(m.group(1))))
    text = squash(soup.get_text(" "))
    sched = re.search(r"The Pulaski County Quorum Court meets [^.]*\bp\.m\.", text)
    return (sched.group(0) if sched else None), people


# ---------------------------------------------------------------------------
# Agenda and minutes text
# ---------------------------------------------------------------------------

_MONTHS = "JANUARY|FEBRUARY|MARCH|APRIL|MAY|JUNE|JULY|AUGUST|SEPTEMBER|OCTOBER|NOVEMBER|DECEMBER"
_DATE = re.compile(rf"\b({_MONTHS})\s+(\d{{1,2}}),?\s+(\d{{4}})\b", re.I)
# "26-I-57", OCR'd as "26-1-57", "26-I1-61", "26-]-58", "26-J-66A.", "26-I-56A**"
_ID = r"(\d{2})\s?-\s?[I1lJ\]|!]{1,2}\s?-\s?(\d{1,3})([A-Z])?"
_ID_LINE = re.compile(rf"^{_ID}(?![\d-])\W*\s*(.*)$")
_ID_ANY = re.compile(rf"\b{_ID}(?![\d-])")
_TITLE_START = re.compile(r"^(?:AN?\s+(?:ORDINANCE|RESOLUTION|AMENDMENT)\b)")
_SECTION = re.compile(r"^(ORDINANCES?|RESOLUTIONS?)\s*$")
_SPONSOR = re.compile(r"^Sponsors?\s*:\s*(.*)$", re.I)
_END = re.compile(r"^(?:The meeting was adjourned|Adjournment Motion)", re.I)
_SWAGIT = re.compile(r"https?://pulaskicountyar\.new\.swagit\.com/videos/\d+")


def item_id(year: str, num: str) -> str:
    return f"{year}-I-{int(num):02d}"


@dataclass
class QcItem:
    item: ParsedItem
    body: str = ""  # minutes text after the sponsor line, up to the next item
    outcome: ParsedOutcome | None = None


@dataclass
class QcDoc:
    meeting_date: date
    start_time: time | None
    kind: str  # regular | special | organizational
    location_text: str | None
    items: list[QcItem]
    video_url: str | None = None
    notes: list[str] = field(default_factory=list)


def _header(text: str) -> tuple[date | None, time | None, str, str | None]:
    head = "\n".join(text.splitlines()[:10])
    d = None
    m = _DATE.search(head)
    if m:
        try:
            d = datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%B %d %Y").date()
        except ValueError:
            d = None
    after = head[m.end() :] if m else head
    t = find_time(after)
    up = head.upper()
    kind = (
        "special"
        if "SPECIAL MEETING" in up
        else "organizational"
        if "ORGANIZATIONAL" in up
        else "regular"
    )
    loc = re.search(r"^(PULASKI COUNTY ADMINISTRATION BUILDING[^\n]*)", head, re.M)
    return d, t, kind, (loc.group(1).title() if loc else None)


def _late_item_ids(text: str) -> list[str]:
    """Items the court took up by suspending the rules ("to consider Item 26-I-63")."""
    return [
        item_id(m.group(1), m.group(2))
        for m in re.finditer(rf"suspend the rules to consider Item {_ID}", text, re.I)
    ]


def parse_document(text: str) -> QcDoc | None:
    """An agenda or minutes document. None when the header has no date."""
    d, t, kind, loc = _header(text)
    if d is None:
        return None
    lines = [ln.strip() for ln in text.splitlines()]
    try:
        start = next(i for i, ln in enumerate(lines) if re.match(r"Items? for Consideration", ln))
    except StopIteration:
        return QcDoc(d, t, kind, loc, [], video_url=_video(text))
    section = None
    pending_ids: list[tuple[str, str]] = []  # ids read before their titles
    late = _late_item_ids(text)
    blocks: list[dict] = []
    cur: dict | None = None
    state = "idle"  # idle | title | sponsor | body
    for ln in lines[start + 1 :]:
        if _END.match(ln):
            break
        if not ln or re.fullmatch(r"\d{1,2}", ln) or re.match(r"Item #\s*Title", ln, re.I):
            continue
        sec = _SECTION.match(ln)
        if sec:
            section = sec.group(1).rstrip("S").title() + "s"
            state = "idle"
            continue
        idm = _ID_LINE.match(ln)
        rest = idm.group(4).strip() if idm else ln
        starts_title = bool(_TITLE_START.match(rest))
        if idm and not starts_title and not rest.lstrip("*").strip():
            # An id on its own line; its title follows (or follows the next id).
            pending_ids.append((idm.group(0).split()[0].strip(" .*©"), item_id(*idm.group(1, 2))))
            continue
        if (idm and starts_title) or (starts_title and state != "title"):
            if idm:
                key = item_id(*idm.group(1, 2))
                number = f"{key}{idm.group(3) or ''}"
            elif pending_ids:
                _, key = pending_ids.pop(0)
                number = key
            else:
                used = {b["key"] for b in blocks}
                key = next((x for x in late if x not in used), None)
                number = key
            cur = {
                "key": key,
                "number": number,
                "section": section,
                "title": [rest],
                "sponsor": None,
                "body": [],
                "notes": [],
            }
            blocks.append(cur)
            state = "title"
            continue
        if cur is None:
            continue
        sp = _SPONSOR.match(ln)
        if sp and state == "title":
            cur["sponsor"] = sp.group(1).strip() or None
            state = "sponsor" if ln.endswith(",") else "body"
            continue
        if state == "sponsor":
            # A sponsor list that wraps onto the next line.
            cur["sponsor"] = f"{cur['sponsor']} {ln}"
            state = "sponsor" if ln.endswith(",") else "body"
            continue
        if state == "title":
            cur["title"].append(ln)
        elif ln.startswith("**"):
            cur["notes"].append(ln.strip("* "))
        else:
            cur["body"].append(ln)
    items: list[QcItem] = []
    for n, b in enumerate(blocks, 1):
        title = squash(" ".join(b["title"]))
        kind_ = "action"
        it = ParsedItem(
            item_key=f"item:{b['key']}" if b["key"] else f"untitled:{n}",
            ordinal=n,
            section=b["section"],
            number=b["number"],
            kind=kind_,
            title=title,
            text=squash(" ".join([title, *b["notes"]])),
            sponsor=b["sponsor"],
        )
        items.append(QcItem(item=it, body="\n".join(b["body"])))
    doc = QcDoc(d, t, kind, loc, items, video_url=_video(text))
    for qi in items:
        qi.outcome = item_outcome(qi, doc.notes)
    return doc


def _video(text: str) -> str | None:
    m = _SWAGIT.search(text)
    return m.group(0) if m else None


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------

_VOTE = re.compile(
    r"^Vote to (?P<what>[^:\n]+?)\s*:\s*(?P<tally>[|Il\d][|Il\d\s-]*?)\s*(?:present)?\s*$",
    re.I | re.M,
)
_LIST = re.compile(r"^(Ayes|Nays|Present|Absent Non-?Voting)\s*:\s*(.*)$", re.I)
_POSITION = {"ayes": "yes", "nays": "no", "present": "abstain"}
_NAME = re.compile(r"^[A-Z][A-Za-z'\-]+$")
_RESULT = re.compile(
    r"\bThe\s+motion(?:\s+to\s+(?P<to>\w+)[^.]*?)?\s+(?P<verb>passed|failed|carried)\b"
    r"(?:\s+to\s+(?P<to2>\w+))?(?P<how>[^.]*)\.",
    re.I,
)
_MOTION = re.compile(r"\bmade\s+a\s+motion\s+to\s+(?P<to>\w+)(?P<rest>[^.]*)", re.I)


@dataclass
class _Vote:
    what: str
    tally: tuple[int, ...]
    start: int
    end: int
    roll: list[tuple[str, str]]


def _tally(s: str, present: bool) -> tuple[int, ...]:
    """ "12-0-1 Present" is ayes, nays, present; "14-1 Present" is ayes, present."""
    s = re.sub(r"[|Il]", "1", s)
    nums = tuple(int(x) for x in re.findall(r"\d+", s))
    if present and len(nums) == 2:
        return (nums[0], 0, nums[1])
    return nums


def _votes(body: str) -> list[_Vote]:
    out: list[_Vote] = []
    lines = body.split("\n")
    offsets = [0]
    for ln in lines:
        offsets.append(offsets[-1] + len(ln) + 1)
    i = 0
    while i < len(lines):
        m = _VOTE.match(lines[i])
        if not m:
            i += 1
            continue
        roll: list[tuple[str, str]] = []
        j = i + 1
        label = None
        while j < len(lines):
            lm = _LIST.match(lines[j])
            if lm:
                label = lm.group(1).lower()
                names = lm.group(2)
            elif label and re.fullmatch(r"[A-Z][A-Za-z'\-]+(?:,\s*[A-Z][A-Za-z'\-]+)*,?", lines[j]):
                names = lines[j]
            else:
                break
            pos = "absent" if label.startswith("absent") else _POSITION[label]
            for nm in re.split(r",", names.replace("|", "")):
                nm = re.sub(r"\(.*?\)", "", nm).strip()
                if nm:
                    roll.append((nm, pos))
            j += 1
        tally = _tally(m.group("tally"), bool(re.search(r"present\s*$", lines[i], re.I)))
        out.append(_Vote(m.group("what").strip(), tally, offsets[i], offsets[j], roll))
        i = j
    return out


def _roll_ok(v: _Vote) -> bool:
    if not v.roll or not all(_NAME.match(n) for n, _ in v.roll):
        return False
    names = [n.lower() for n, _ in v.roll]
    if len(set(names)) != len(names):
        return False
    yes = sum(1 for _, p in v.roll if p == "yes")
    no = sum(1 for _, p in v.roll if p == "no")
    abstain = sum(1 for _, p in v.roll if p == "abstain")
    want = (*v.tally, 0, 0, 0)[:3]
    return (yes, no, abstain) == want


def _refers_to(text: str, key: str | None) -> bool:
    """The sentence names this item (or names no item at all)."""
    ids = [item_id(m.group(1), m.group(2)) for m in _ID_ANY.finditer(text)]
    return not ids or key in ids


def item_outcome(qi: QcItem, notes: list[str]) -> ParsedOutcome | None:
    body = qi.body
    if not body:
        return None
    key = qi.item.number and item_id(*re.match(r"(\d{2})-I-(\d+)", qi.item.number).groups())
    where = qi.item.number or qi.item.title[:40]
    votes = _votes(body)
    adopt = [v for v in votes if re.match(r"adopt\b", v.what, re.I)]
    if adopt:
        v = adopt[-1]
        before = body[: v.start]
        results = list(_RESULT.finditer(before))
        res = results[-1] if results else None
        if res is None or (res.group("to") or "").lower() in ("amend", "suspend", "withdraw"):
            notes.append(f"{where}: vote recorded but the result is not stated; no outcome stored")
            return None
        status = "failed" if res.group("verb").lower() == "failed" else "passed"
        amended = "as amended" in v.what.lower()
        label = "Failed" if status == "failed" else "Passed as amended" if amended else "Passed"
        motion = list(_MOTION.finditer(before))
        first = next(
            (m for m in reversed(motion) if m.group("to").lower() == "adopt"),
            None,
        )
        as_written = squash(body[first.start() if first else res.start() : v.end])
        # The sentence starts at "Justice X made a motion"; take the name too.
        if first:
            lead = re.search(r"(?:Justice|Judge)\s+[\w'-]+\s*$", body[: first.start()])
            if lead:
                as_written = squash(body[lead.start() : v.end])
        out = ParsedOutcome(status=status, label=label, vote_kind=None, as_written=as_written)
        if _roll_ok(v):
            out.roll = v.roll
            out.vote_kind = "named"
            out.yes = sum(1 for _, p in v.roll if p == "yes")
            out.no = sum(1 for _, p in v.roll if p == "no")
            out.abstain = sum(1 for _, p in v.roll if p == "abstain")
            out.absent = sum(1 for _, p in v.roll if p == "absent")
        elif len(v.tally) >= 2:
            out.vote_kind = "tally"
            out.yes, out.no = v.tally[0], v.tally[1]
            out.abstain = v.tally[2] if len(v.tally) > 2 else 0
            notes.append(f"{where}: roll call names did not match the tally; counts kept")
        else:
            notes.append(f"{where}: could not read the tally; result kept without counts")
            return out
        out.label = f"{out.label} {out.yes}-{out.no}"
        return out
    flat = squash(body)
    m = re.search(
        r"(?:Justice|Judge)\s+[\w'-]+\s+made a motion to withdraw (?:Item\s+)?([^,.]*)[^.]*\.\s*"
        r"The motion passed[^.]*\.",
        flat,
        re.I,
    )
    if m and _refers_to(m.group(1), key):
        return ParsedOutcome(
            status="withdrawn", label="Withdrawn", vote_kind=None, as_written=m.group(0)
        )
    m = re.search(r"[^.]*\bread for the (first|second|third) time\b[^.]*\.", flat, re.I)
    if m:
        return ParsedOutcome(
            status="see_source",
            label=f"Read for the {m.group(1).lower()} time",
            vote_kind=None,
            as_written=m.group(0).strip(),
        )
    m = re.search(
        r"(?:Justice|Judge)\s+[\w'-]+\s+made a motion to refer the item back to (?:the )?"
        r"committee[^.]*\.\s*The motion passed[^.]*\.",
        flat,
        re.I,
    )
    if m:
        return ParsedOutcome(
            status="see_source",
            label="Referred back to committee",
            vote_kind=None,
            as_written=m.group(0),
        )
    m = re.search(
        r"(?:Justice|Judge)\s+[\w'-]+\s+made a motion to adopt the item[^.]*\.(?:\s*[^.]*\.)*?"
        r"\s*The motion passed by unanimous voice vote[^.]*\.",
        flat,
        re.I,
    )
    if m and not re.search(r"made a motion to (?!adopt)", m.group(0), re.I):
        return ParsedOutcome(
            status="passed",
            label="Passed by voice vote",
            vote_kind="voice",
            as_written=m.group(0),
        )
    return None


def merge(agenda: QcDoc | None, minutes: QcDoc | None) -> list[QcItem]:
    """Agenda items in order, with the minutes' outcomes; items taken up only
    in the minutes (late filings) follow. Items match on the base id, so the
    amended "26-I-56A" on an agenda is the same item as "26-I-56"."""
    if agenda is None:
        return list(minutes.items) if minutes else []
    out = [QcItem(item=qi.item) for qi in agenda.items]
    if minutes is None:
        return out
    by_key = {qi.item.item_key: qi for qi in out}
    n = len(out)
    for mi in minutes.items:
        hit = by_key.get(mi.item.item_key)
        if hit is not None:
            hit.outcome, hit.body = mi.outcome, mi.body
            continue
        n += 1
        mi.item.ordinal = n
        out.append(mi)
        by_key[mi.item.item_key] = mi
    return out
