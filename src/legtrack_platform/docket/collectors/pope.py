"""Parsers for the Pope County Quorum Court (popecountyar.gov).

The county posts each meeting as a calendar entry (``/calendar-view?id=N``)
whose page title carries the date, plus a link to the agenda PDF. The
``/calendar`` listing names the upcoming entries only. The
``/meetings-agendas`` page, kept by hand, still shows the current agenda after
its meeting has passed, which catches a meeting the listing dropped before we
saw it. Minutes are
not posted online; outcomes come from the Journals of Proceedings the County
Clerk provides (see ``pope_journal``).
Ordinances name the sponsoring justice right-aligned on the item's last line.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, time
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..parsing import find_date, find_time, squash
from .civicplus import ParsedAgenda, ParsedItem


@dataclass
class PopeCalendarEntry:
    calendar_id: int
    meeting_date: date
    title: str
    start_time: time | None
    agenda_urls: list[str]


_TITLE_RE = re.compile(r"^\s*(\d{4})-(\d{2})-(\d{2})\s+-\s+(.*?)\s+-\s+Pope County Arkansas\s*$")
_INCLUDE = re.compile(r"QUORUM COURT MEETING|SPECIAL CALLED QUORUM COURT", re.I)
_EXCLUDE = re.compile(r"AGENDA DEADLINE|WORKSHOP|COMMITTEE", re.I)
# show_image id 937 is a site-wide image, not an agenda.
_SKIP_IMAGE_IDS = {"937"}


def parse_calendar_entry(html: str, calendar_id: int, base_url: str) -> PopeCalendarEntry | None:
    """Return the entry when it is a Quorum Court meeting, else None."""
    soup = BeautifulSoup(html, "html.parser")
    if soup.title is None:
        return None
    m = _TITLE_RE.match(soup.title.get_text())
    if not m:
        return None
    title = squash(m.group(4))
    if not _INCLUDE.search(title) or _EXCLUDE.search(title):
        return None
    try:
        d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    start = None
    for tag in soup.select(".calendar_extra_tag"):
        if "start time" in tag.get_text().lower():
            item = tag.find_next_sibling(class_="calendar_extra_item")
            if item:
                start = find_time(item.get_text())
            break
    if start is None:
        start = find_time(title)
    urls: list[str] = []
    for a in soup.select('a[href*="show_image.php"]'):
        im = re.search(r"id=(\d+)", a["href"])
        if im and im.group(1) not in _SKIP_IMAGE_IDS:
            u = urljoin(base_url, a["href"])
            if u not in urls:
                urls.append(u)
    return PopeCalendarEntry(
        calendar_id=calendar_id, meeting_date=d, title=title, start_time=start, agenda_urls=urls
    )


def parse_calendar_listing(html: str) -> list[int]:
    """Calendar ids of the Quorum Court meetings on the ``/calendar`` listing.

    The listing shows only upcoming entries, so one request finds the next
    meetings without walking every id. The category label is not reliable (a
    December 2026 meeting is filed under the agenda-deadline category), so the
    entry title decides, by the same rules as a calendar page.
    """
    soup = BeautifulSoup(html, "html.parser")
    ids: list[int] = []
    for a in soup.select('a.cal_item[href*="calendar-view"]'):
        m = re.search(r"id=(\d+)", a["href"])
        t = a.select_one(".cal_title")
        if not m or t is None:
            continue
        title = squash(t.get_text())
        if _INCLUDE.search(title) and not _EXCLUDE.search(title) and int(m.group(1)) not in ids:
            ids.append(int(m.group(1)))
    return ids


@dataclass
class PopeAgendaPost:
    """One meeting line on ``/meetings-agendas``, with the agenda links of its section."""

    meeting_date: date
    title: str
    start_time: time | None
    agenda_urls: list[str]


# The page spells the heading three ways (QUORUM, QUOURM, QUROUM).
_QC_HEADING = re.compile(r"^(SPECIAL CALLED )?Q\w{4,5} COURT MEETINGS?$", re.I)
_QC_LINE = re.compile(r"Q\w{4,5} COURT MEETING", re.I)
_RULE = re.compile(r"^_{5,}$")


def parse_meetings_agendas(html: str, base_url: str) -> list[PopeAgendaPost]:
    """The dated Quorum Court meetings on the county's ``/meetings-agendas`` page.

    The clerk keeps the current agenda here by hand: a bold section heading
    ("QUORUM COURT MEETING", "SPECIAL CALLED QUOURM COURT MEETING"), the agenda
    link, then a line naming the meeting with its date. The page keeps a past
    meeting after it leaves the ``/calendar`` listing, which shows only upcoming
    entries. A line with no date (an empty special-meeting slot) is skipped.
    """
    soup = BeautifulSoup(html, "html.parser")
    root = soup.select_one("#bodyContainer") or soup
    posts: list[PopeAgendaPost] = []
    in_qc = False
    urls: list[str] = []
    for p in root.find_all("p"):
        text = squash(p.get_text(" "))
        if not text:
            continue
        bold = p.find("strong")
        if _RULE.match(text) or (bold is not None and squash(bold.get_text()) == text):
            in_qc = bool(_QC_HEADING.match(text))
            urls = []
            continue
        if not in_qc:
            continue
        for a in p.select('a[href*="show_image.php"]'):
            im = re.search(r"id=(\d+)", a["href"])
            if im and im.group(1) not in _SKIP_IMAGE_IDS:
                u = urljoin(base_url, a["href"])
                if u not in urls:
                    urls.append(u)
        d = find_date(text)
        if d is None or not _QC_LINE.search(text) or _EXCLUDE.search(text):
            continue
        title = squash(text.split("(", 1)[0])
        posts.append(
            PopeAgendaPost(
                meeting_date=d, title=title, start_time=find_time(title), agenda_urls=list(urls)
            )
        )
    return posts


_LABEL = re.compile(r"^([A-Z][A-Z &/,'\u2019-]+?):\s*(.*)$")
_ITEM = re.compile(r"^\s*(\d{1,2})\.\s+(.*)$")
_SPONSOR_TAIL = re.compile(r"^(.*?)\s{3,}(JUSTICES?\s+[A-Z][A-Z' .-]+?)\s*$")
_SPONSOR_ONLY = re.compile(r"^\s{10,}(JUSTICES?\s+[A-Z][A-Z' .-]+?)\s*$")
_STOP = re.compile(
    r"^(ITEMS OR ORDINANCES COMING OUT|COMMENTS FROM THE PUBLIC:|ANNOUNCEMENTS:|ADJOURN:)"
)
_PROCEDURAL_LABELS = {
    "CALL TO ORDER": "Call to Order",
    "PRAYER": "Prayer",
    "ROLL CALL": "Roll Call",
    "JOURNAL OF PROCEEDINGS": "Journal of Proceedings",
    "COMMITTEE & OTHER REPORTS": "Committee and Other Reports",
    "CORRESPONDENCE": "Correspondence",
}


def parse_pope_agenda(text: str) -> ParsedAgenda:
    lines = text.splitlines()
    head = " ".join(squash(ln) for ln in lines[:8])
    meeting_date = find_date(head)
    tm = re.search(r"TIME:\s*([0-9:]+\s*[AP]\.?M\.?)", head, re.I)
    start = find_time(tm.group(1)) if tm else None

    raw: list[dict] = []
    section: str | None = None
    current: dict | None = None
    for line in lines:
        stripped = line.strip()
        if not stripped or re.fullmatch(r"\d{1,2}", stripped):
            continue
        if _STOP.match(stripped):
            section = None
            current = None
            continue
        lm = _LABEL.match(stripped)
        if lm and not _ITEM.match(line):
            label = lm.group(1).strip()
            value = lm.group(2).strip()
            if label in ("UNFINISHED BUSINESS", "NEW BUSINESS"):
                section = (
                    "Unfinished Business" if label.startswith("UNFINISHED") else "New Business"
                )
                current = None
                if value:
                    current = {
                        "section": section,
                        "number": None,
                        "label": section,
                        "lines": [value],
                        "sponsor": None,
                        "kind": "action",
                    }
                    raw.append(current)
                continue
            section = None
            current = None
            if label in _PROCEDURAL_LABELS and value:
                raw.append(
                    {
                        "section": _PROCEDURAL_LABELS[label],
                        "number": None,
                        "label": _PROCEDURAL_LABELS[label],
                        "lines": [f"{label}: {value}"],
                        "sponsor": None,
                        "kind": "procedural",
                    }
                )
            continue
        im = _ITEM.match(line)
        if im and section:
            current = {
                "section": section,
                "number": im.group(1),
                "label": f"Item {im.group(1)}",
                "lines": [],
                "sponsor": None,
                "kind": None,
            }
            raw.append(current)
            _add_line(current, im.group(2))
            continue
        if current is not None:
            _add_line(current, line)

    items: list[ParsedItem] = []
    seen: dict[str, int] = {}
    for i, r in enumerate(raw):
        body = squash(" ".join(r["lines"]))
        if not body:
            continue
        base = f"{r['section'].lower().replace(' ', '-')}:{r['number'] or 'text'}"
        n = seen.get(base, 0) + 1
        seen[base] = n
        kind = r["kind"]
        if kind is None:
            kind = (
                "info"
                if re.match(r"(DISCUSSION|NOTIFICATION|PRESENTATION|REPORT)\b", body)
                else "action"
            )
        items.append(
            ParsedItem(
                item_key=base if n == 1 else f"{base}#{n}",
                ordinal=i + 1,
                section=r["section"],
                number=r["number"],
                kind=kind,
                title=body,
                text=body,
                sponsor=r["sponsor"],
            )
        )
    return ParsedAgenda(
        meeting_date=meeting_date, start_time=start, location_text=None, items=items
    )


def _add_line(current: dict, line: str) -> None:
    so = _SPONSOR_ONLY.match(line)
    if so:
        current["sponsor"] = _title_sponsor(so.group(1))
        return
    st = _SPONSOR_TAIL.match(line)
    if st and st.group(1).strip():
        current["lines"].append(st.group(1).strip())
        current["sponsor"] = _title_sponsor(st.group(2))
        return
    current["lines"].append(line.strip())


def _title_sponsor(s: str) -> str:
    # Kept as written ("JUSTICE SPARKS"); the API shows it verbatim.
    return squash(s)


@dataclass
class JpMember:
    full_name: str
    district: str
    role: str | None


def parse_jp_roster(html: str) -> list[JpMember]:
    soup = BeautifulSoup(html, "html.parser")
    lines = [squash(x) for x in soup.get_text("\n").splitlines() if squash(x)]
    out: list[JpMember] = []
    pending_role: list[str] = []
    for i, ln in enumerate(lines):
        m = re.fullmatch(r"District\s+(\d{1,2})", ln)
        if not m or i == 0:
            if ln.isupper() and len(ln) < 40 and not ln.startswith("JP"):
                pending_role.append(ln)
            elif ln == "Email" or re.match(r"^\(\d{3}\)", ln):
                pending_role = []
            continue
        name = re.sub(r"^Justice\s+", "", lines[i - 1]).strip()
        role = " ".join(pending_role).title() if pending_role else None
        out.append(JpMember(full_name=name, district=m.group(1), role=role))
        pending_role = []
    return out
