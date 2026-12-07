"""Parsers for the Osceola City Council (osceolaar.org).

Pure functions only: HTML or extracted text in, dataclasses out. The async
collector that fetches and stores lives in ``mscouncils.py``.

Sources:
- /2025-public-documents and /2026-public-documents: WordPress pages with one
  file block per council packet PDF (each link appears twice, once as the
  title and once as a Download button).
- Each monthly packet starts with the agenda (numbered lines, then lettered
  business items "A) Ordinance: Title - Sponsor"), followed by the draft
  minutes of the previous meeting under a "CITY OF OSCEOLA CITY COUNCIL
  MEETING" heading, then department reports and exhibits. So a meeting's
  outcomes come from the next month's packet.
- Minutes name who made and seconded each motion and say "All Council members
  were in favor" or name who voted no. There is no count and no roll call
  beyond that. Each ordinance or resolution is "introduced" and, when passed,
  "given number 2026-29".
- Some packets are scans with no text layer; the OCR text is noisy.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, time

from bs4 import BeautifulSoup

from ..parsing import defer_outcome, find_date, find_time, similarity, squash
from .blytheville import match_minutes
from .civicplus import ParsedItem, ParsedOutcome

LOCATION_ADDRESS = "303 W. Hale Avenue, Osceola, AR"
LOCATION_NAME = "Council Chambers"

# ---------------------------------------------------------------------------
# Public documents pages
# ---------------------------------------------------------------------------


@dataclass
class PacketLink:
    url: str
    label: str


def parse_links(html: str) -> list[PacketLink]:
    """Packet PDFs on a public documents page, once each, in page order."""
    soup = BeautifulSoup(html, "html.parser")
    out: list[PacketLink] = []
    seen: set[str] = set()
    for a in soup.select("a[href]"):
        href = a["href"].strip()
        if "/wp-content/uploads/" not in href or not href.lower().endswith(".pdf"):
            continue
        if "wp-block-file__button" in (a.get("class") or []) or href in seen:
            continue
        seen.add(href)
        out.append(PacketLink(url=href, label=squash(a.get_text(" ")) or href.rsplit("/", 1)[-1]))
    return out


# ---------------------------------------------------------------------------
# Text clean-up
# ---------------------------------------------------------------------------

_NOISE = (
    # Scanned "was" comes out as "\Vas", "\/as", ",vas", "vvas".
    (re.compile(r"(?:\\[Vv/]|\\\\/|,v|vv|\\/)as\b"), "was"),
    (re.compile(r"\bIVIotion\b"), "Motion"),
    (re.compile(r"\bMotin\b"), "Motion"),
    (re.compile(r"\brnade\b"), "made"),
    (re.compile(r"\bail Council\b"), "all Council"),
    (re.compile(r"\bgive number\b"), "given number"),
    (re.compile(r"\bRoll was call\b"), "Roll was called"),
    # "September 21,2026" and "July 20 th".
    (re.compile(r"(\d),(\d{4})\b"), r"\1, \2"),
    (re.compile(r"\b(\d{1,2})\s+(st|nd|rd|th)\b"), r"\1\2"),
)


def clean(text: str) -> str:
    for pat, rep in _NOISE:
        text = pat.sub(rep, text)
    return text


def _lines(text: str) -> list[str]:
    return [squash(x) for x in text.replace("\f", "\n").splitlines()]


# ---------------------------------------------------------------------------
# Packet
# ---------------------------------------------------------------------------

_MINUTES_HEADING = re.compile(r"CITY\s+OF\s+OSCEOLA\s+CITY\s+COUNCIL\s+MEETING", re.I)


def minutes_start(text: str) -> int | None:
    m = _MINUTES_HEADING.search(text)
    return m.start() if m else None


def parse_packet(text: str) -> tuple[OscAgenda | None, list[OscMinutes]]:
    """The agenda on the packet's first page and every set of draft minutes in it."""
    text = clean(text)
    heads = [m.start() for m in _MINUTES_HEADING.finditer(text)]
    agenda = parse_agenda(text[: heads[0]] if heads else text)
    minutes: list[OscMinutes] = []
    for n, start in enumerate(heads):
        end = heads[n + 1] if n + 1 < len(heads) else len(text)
        mins = parse_minutes(text[start:end])
        if mins is not None:
            minutes.append(mins)
    if agenda and minutes:
        # The January 2026 agenda is headed "January 20, 2025". A packet's
        # agenda always comes after the minutes it carries.
        latest = max(m.meeting_date for m in minutes)
        if agenda.meeting_date <= latest:
            fixed = agenda.meeting_date.replace(year=agenda.meeting_date.year + 1)
            if fixed > latest and (fixed - latest).days < 120:
                agenda.meeting_date = fixed
    return agenda, minutes


_MONTH = re.compile(
    r"\b(?:January|February|March|April|May|June|July|August|September|October|November"
    r"|December)\b",
    re.I,
)


def read_enough(text: str) -> bool:
    """True once a packet's text holds every set of minutes its agenda lists.

    Used to stop reading a scanned packet page by page: the rest is reports
    and exhibits.
    """
    text = clean(text)
    start = minutes_start(text)
    if start is None:
        return False
    agenda = parse_agenda(text[:start])
    want = 1
    for it in agenda.items if agenda else []:
        if it.item_key == "minutes":
            want = max(1, len(_MONTH.findall(it.title)))
    return len(_END.findall(text[start:])) >= want


# ---------------------------------------------------------------------------
# Agendas
# ---------------------------------------------------------------------------


@dataclass
class OscAgenda:
    meeting_date: date
    start_time: time | None
    special: bool
    title: str
    location_address: str | None
    items: list[ParsedItem]


_NUMBERED = re.compile(r"^(?:\d{1,2}\s*\.|\.)\s*(.*)$")
_MINUTES_LINE = re.compile(r"^(?:\d{1,2}\s*\.\s*)?ACTION\s*:\s*MINUTES\s*:\s*(.+)$", re.I)
_HEARING_LINE = re.compile(r"^(?:\d{1,2}\s*\.\s*)?(Public Hearing\b.*)$", re.I)
_BUSINESS = re.compile(r"\bBU[IS]{2}NESS\b", re.I)
_AGENDA_END = re.compile(r"^(?:\d{1,2}\s*\.\s*|\.\s*)?(?:ANNOUNCEMENTS|ADJOURN)", re.I)
_REPORTS = re.compile(r"\bREPORTS\s*:", re.I)
_LIST_MARK = re.compile(r"\b\d{1,2}\s*\.?\)")
_LETTERED = re.compile(r"^([A-Z1l])\s*\)\s*(\S.*)$")
_LETTERED_BARE = re.compile(r"^([A-Z])\s+((?:Ordinance|Resolution)\b.*)$")
_KIND_DASH = re.compile(r"^(Ordinance|Resolution)\s*[\u2014\u2013-]\s*", re.I)
_SPONSOR = re.compile(r"^(.*\S)\s*[-\u2013\u2014]\s*([A-Z][A-Za-z.'&/ ]{1,40})?$")
_ACTION_WORDS = re.compile(
    r"^(?:Ordinance|Resolution)\b|\b(?:bid|purchase|request|approv\w*|contract|budget|permit)\b",
    re.I,
)


def _split_sponsor(title: str) -> tuple[str, str | None]:
    """ "Resolution: Demolition Bid- Liz Mosley" -> title and sponsor."""
    title = _KIND_DASH.sub(lambda m: f"{m.group(1).title()}: ", title.strip())
    if _LIST_MARK.search(title):
        # A list of properties and owners; its dashes are not a sponsor.
        return title, None
    m = _SPONSOR.match(title)
    if not m:
        return title, None
    sponsor = (m.group(2) or "").strip() or None
    if sponsor and len(sponsor.split()) > 5:
        return title, None
    return m.group(1).strip(" -\u2013\u2014"), sponsor


def _item_kind(title: str) -> str:
    return "action" if _ACTION_WORDS.search(title) else "info"


def parse_agenda(text: str) -> OscAgenda | None:
    lines = [ln for ln in _lines(text) if ln]
    if not lines or not any(re.match(r"^AGENDA\b", ln, re.I) for ln in lines[:3]):
        return None
    head = " ".join(lines[:6])
    meeting_date = find_date(head)
    if meeting_date is None:
        return None
    special = bool(re.search(r"\bSPECIAL\b", head, re.I))
    address = LOCATION_ADDRESS if re.search(r"\b303\s+W\.?\s*HALE\b", head, re.I) else None
    items: list[ParsedItem] = []
    current: list[str] | None = None
    expected = "A"
    in_business = False

    def add(key: str, kind: str, title: str, sponsor: str | None = None) -> None:
        items.append(
            ParsedItem(
                item_key=key,
                ordinal=len(items) + 1,
                section="Business" if kind != "procedural" and key.startswith("item-") else None,
                number=key.removeprefix("item-") if key.startswith("item-") else None,
                kind=kind,
                title=title,
                text=title,
                sponsor=sponsor,
            )
        )

    def close() -> None:
        nonlocal current
        if current is None:
            return
        letter, body = current[0], squash(" ".join(current[1:]))
        title, sponsor = _split_sponsor(body)
        if title:
            add(f"item-{letter}", _item_kind(title), title, sponsor)
        current = None

    minutes_parts: list[str] | None = None
    for ln in lines[3:]:
        if _AGENDA_END.match(ln):
            break
        if minutes_parts is not None:
            if _NUMBERED.match(ln) or _BUSINESS.search(ln) or _REPORTS.search(ln):
                add(
                    "minutes",
                    "procedural",
                    f"Approval of minutes: {squash(' '.join(minutes_parts))}",
                )
                minutes_parts = None
            else:
                minutes_parts.append(ln)
                continue
        mm = _MINUTES_LINE.match(ln)
        if mm and not in_business:
            minutes_parts = [mm.group(1)]
            continue
        hearing = _HEARING_LINE.match(ln)
        if hearing and not in_business:
            add("public-hearing", "public_hearing", hearing.group(1))
            continue
        if _BUSINESS.search(ln) and not in_business:
            in_business = True
            continue
        if not in_business:
            continue
        lm = _LETTERED.match(ln) or _LETTERED_BARE.match(ln)
        letter = lm.group(1) if lm else None
        if letter in ("1", "l") and expected == "I":
            letter = "I"
        # A letter may be skipped ("D)" then "F)"); a sub-list restarting at
        # "A)" inside an item is part of that item.
        if lm and letter and expected <= letter <= chr(ord(expected) + 2):
            close()
            current = [letter, lm.group(2)]
            expected = chr(ord(letter) + 1)
            continue
        if current is not None:
            current.append(ln)
    close()
    if minutes_parts is not None:
        add("minutes", "procedural", f"Approval of minutes: {squash(' '.join(minutes_parts))}")
    title = "Special Called Meeting" if special else "Regular City Council Meeting"
    return OscAgenda(
        meeting_date=meeting_date,
        start_time=find_time(head),
        special=special,
        title=title,
        location_address=address,
        items=items,
    )


# ---------------------------------------------------------------------------
# Minutes
# ---------------------------------------------------------------------------


@dataclass
class OscMinutes:
    meeting_date: date
    start_time: time | None
    special: bool
    absent: list[str]
    items: list[ParsedItem]
    outcomes: dict[str, ParsedOutcome] = field(default_factory=dict)
    adjourned: bool = False


_INTRO = re.compile(
    r"(?:The next\s+)?\b(Resolution|Ordinance)s?\s*"
    r"((?:\d{4}-\d{1,3}\s*,?\s*(?:and\s+)?)*)"
    r"\(?\s*([^().]{2,80}?)\s*\)?\s+(?:was|were)\s+introduced",
    re.I,
)
_GIVEN = re.compile(
    r"\b(Resolution|Ordinance)\s+(?:was|were)\s+(?:passed|approved|adopted)\b[^.]*?"
    r"\bgiven\s+number\s+(\d{4}\s*-\s*\d{1,3})",
    re.I,
)
_MOTION = re.compile(r"\bMotion was made by\b|\b[A-Z][a-z]+ [A-Z][a-z]+ motioned\b")
_FAVOR = re.compile(r"\ball Council members (?:were in favor|voted aye)([^.]*)\.?", re.I)
_EXCEPT_NO = re.compile(r"\bexcept\s+(.+?)\s+who\s+voted\s+no\b", re.I)
_TIE = re.compile(r"\bMayor\s+\w+\s+broke\s+the\s+tie\b|\bMayor broke the tie\b", re.I)
_NO_VOTE = re.compile(r"\bnot up for (?:a )?vote\b", re.I)
_TABLE = re.compile(
    r"Motion was made by [^.]*?\bto\s+table\s+(Ordinance|Resolution)s?\s*"
    r"(?:\d{4}-\d{1,3}\s*)?\(([^)]{2,80})\)([^.]*)\.",
    re.I,
)
_APPROVE_MINUTES = re.compile(
    r"(Motion was made by [^.]*?\bto approve\b[^.]*?\bminutes)\s*\.\s*([^.]*\.)?", re.I
)
_END = re.compile(
    r"\bno further business\b[^.]*\.|\bmeeting (?:was )?adjourned\b|\bfor meeting to be adjourned\b",
    re.I,
)


def _names(text: str) -> list[str]:
    return [n.strip(" ,.") for n in re.split(r",\s*(?:and\s+)?|\s+and\s+", text) if n.strip(" ,.")]


def _absent(flat: str) -> list[str]:
    m = re.search(r"\bexcept\s+([^.]+?)\s+who\s+(?:was|were)\s+absent\b", flat, re.I)
    if m:
        return _names(m.group(1))
    m = re.search(r"Council Members Absent\s*:\s*(.+?)(?=\s+The meeting\b|\s+Officers?\b|$)", flat)
    return _names(m.group(1)) if m else []


def _number(raw: str) -> str:
    return re.sub(r"\s+", "", raw)


def _vote(segment: str) -> tuple[str, str, str | None]:
    """(status, label, vote_kind) from the sentences after a motion."""
    favor = _FAVOR.search(segment)
    noes = _EXCEPT_NO.search(segment)
    if _TIE.search(segment):
        return "passed", "Passed on the Mayor's tie-breaking vote", "voice"
    if favor and not noes:
        return "passed", "Passed unanimously", "unanimous"
    return "passed", "Passed", "voice" if favor or noes else None


def _last_motion(segment: str) -> int:
    found = list(_MOTION.finditer(segment))
    return found[-1].start() if found else 0


def _outcomes_in(
    body: str, numbers: list[str]
) -> list[tuple[str | None, str | None, ParsedOutcome | None]]:
    """(number, kind word, outcome) for each question one introduced block
    decided. The kind word is set when the sentence that gave the number names
    a different kind ("Ordinance was adopted ... given number 2024-09" inside a
    resolution's block)."""
    if _NO_VOTE.search(body) and not _GIVEN.search(body):
        return [
            (
                numbers[0] if numbers else None,
                None,
                ParsedOutcome(
                    status="see_source",
                    label="Discussed, no vote",
                    vote_kind=None,
                    as_written=_sentence_at(body, _NO_VOTE.search(body).start()),
                ),
            )
        ]
    out: list[tuple[str | None, str | None, ParsedOutcome | None]] = []
    prev = 0
    for g in _GIVEN.finditer(body):
        segment = body[prev : g.end()]
        start = _last_motion(segment)
        status, label, vote_kind = _vote(segment[start:])
        out.append(
            (
                _number(g.group(2)),
                g.group(1).title(),
                ParsedOutcome(
                    status=status,
                    label=label,
                    vote_kind=vote_kind,
                    as_written=_finish(segment[start:]),
                ),
            )
        )
        prev = g.end()
    if out:
        return out
    tabled = re.search(r"Motion was made by [^.]*?\bto\s+(table|postpone)\b[^.]*\.", body, re.I)
    if tabled:
        deferred = defer_outcome(tabled.group(0)[tabled.group(0).find(" to ") :], True)
        if deferred:
            return [
                (
                    numbers[0] if numbers else None,
                    None,
                    ParsedOutcome(
                        status=deferred[0],
                        label=deferred[1],
                        vote_kind=None,
                        as_written=tabled.group(0),
                    ),
                )
            ]
    return [(n, None, None) for n in numbers] or [(None, None, None)]


def _sentence_at(flat: str, pos: int) -> str:
    a = flat.rfind(". ", 0, pos)
    b = flat.find(".", pos)
    return flat[a + 2 if a >= 0 else 0 : b + 1 if b >= 0 else len(flat)].strip()


def _finish(segment: str) -> str:
    """A motion and its result, without text the scan dropped in between."""
    return squash(segment).strip()[:600]


def _block_title(kind: str, short: str) -> str:
    return f"{kind.title()}: {squash(short).strip(' ()')}"


def parse_minutes(text: str) -> OscMinutes | None:
    """One set of draft minutes, from its heading to the end of the packet section."""
    flat = squash(text)
    head = flat[:400]
    meeting_date = find_date(head)
    if meeting_date is None:
        return None
    special = bool(re.search(r"\bSPECIAL\s+MEETING\b", head, re.I))
    end = _END.search(flat)
    adjourned = end is not None
    if end:
        flat = flat[: end.end()]
    items: list[ParsedItem] = []
    outcomes: dict[str, ParsedOutcome] = {}

    def add(key: str, kind: str, title: str, number: str | None, body: str) -> str:
        n = 2
        base = key
        while any(it.item_key == key for it in items):
            key = f"{base}-{n}"
            n += 1
        items.append(
            ParsedItem(
                item_key=key,
                ordinal=len(items) + 1,
                section=None,
                number=number,
                kind=kind,
                title=title,
                text=body,
            )
        )
        return key

    intros = list(_INTRO.finditer(flat))
    first = intros[0].start() if intros else len(flat)
    am = _APPROVE_MINUTES.search(flat, 0, first)
    if am:
        result = am.group(2) or ""
        status, label, vote_kind = _vote(result)
        key = add("minutes", "procedural", "Approval of minutes", None, am.group(1))
        outcomes[key] = ParsedOutcome(
            status=status,
            label=label,
            vote_kind=vote_kind,
            as_written=squash(f"{am.group(1)}. {result}"),
        )

    unnumbered = 0
    for n, intro in enumerate(intros):
        stop = intros[n + 1].start() if n + 1 < len(intros) else len(flat)
        body = flat[intro.end() : stop]
        kind_word = intro.group(1).title()
        short = intro.group(3)
        listed = [_number(x) for x in re.findall(r"\d{4}\s*-\s*\d{1,3}", intro.group(2))]
        decided = _outcomes_in(body, listed)
        for number, given_kind, oc in decided:
            if number is None and len(decided) == 1 and len(listed) == 1:
                number = listed[0]
            word = given_kind or kind_word
            # A number given to a different kind of measure than the one
            # introduced has no title of its own in the minutes.
            title = _block_title(kind_word, short) if word == kind_word else f"{word} {number}"
            if number:
                key = f"{word.lower()}-{number}"
            else:
                unnumbered += 1
                key = f"{word.lower()}-unnumbered-{unnumbered}"
            # The text kept is what the minutes say happened, not the
            # resolution's own wording (often a noisy scan of the document).
            said = squash(f"{intro.group(0)}. {oc.as_written if oc and oc.as_written else ''}")
            key = add(key, "action", title, number, said)
            if oc is not None:
                outcomes[key] = oc

    for t in _TABLE.finditer(flat):
        title = _block_title(t.group(1), t.group(2))
        if any(it.title.lower() == title.lower() and it.item_key in outcomes for it in items):
            continue
        deferred = defer_outcome(t.group(0)[t.group(0).find(" to ") :], True)
        if not deferred:
            continue
        unnumbered += 1
        key = add(
            f"{t.group(1).lower()}-unnumbered-{unnumbered}", "action", title, None, t.group(0)
        )
        outcomes[key] = ParsedOutcome(
            status=deferred[0], label=deferred[1], vote_kind=None, as_written=t.group(0)
        )

    absent = _absent(flat)
    if absent:
        for oc in outcomes.values():
            oc.absent = len(absent)
    return OscMinutes(
        meeting_date=meeting_date,
        start_time=find_time(flat[:600]),
        special=special,
        absent=absent,
        items=items,
        outcomes=outcomes,
        adjourned=adjourned,
    )


# ---------------------------------------------------------------------------
# Matching minutes to the agenda
# ---------------------------------------------------------------------------

_PREFIX = re.compile(r"^(?:Ordinance|Resolution)s?\s*:?\s*", re.I)


def match(agenda: list[ParsedItem], minutes: list[ParsedItem]) -> dict[str, str]:
    """Map minutes item_key -> agenda item_key.

    Titles are short and loosely written ("Mill Tax" for "Mileage Tax"), so
    the bar is lower than Blytheville's. When one block of minutes passed
    several numbered resolutions under one title, a loose match is kept for
    only one of them: "Equipment Purchase Water Dept" three times must not
    claim the agenda's "Equipment Purchase Police Dept".
    """
    out = match_minutes(agenda, minutes, threshold=0.5)
    titles = {a.item_key: a.title for a in agenda}
    by_title: dict[str, list[ParsedItem]] = {}
    for m in minutes:
        by_title.setdefault(m.title.lower(), []).append(m)
    for group in by_title.values():
        if len(group) < 2:
            continue
        scored = [
            (similarity(_PREFIX.sub("", m.title), _PREFIX.sub("", titles[out[m.item_key]])), m)
            for m in group
            if m.item_key in out
        ]
        loose = sorted((x for x in scored if x[0] < 0.9), key=lambda x: -x[0])
        keep_one = not any(score >= 0.9 for score, _ in scored)
        for n, (_, m) in enumerate(loose):
            if keep_one and n == 0:
                continue
            del out[m.item_key]
    return out
