"""Parsers for the Little Rock Board of Directors (littlerock.gov, WordPress).

The meeting-agendas page lists every agenda since 2015 in year tabs, one table
row per meeting: the date, then a link whose text names the meeting
("October 20, 2026, Little Rock City Board of Directors Meeting"). The date
column is sometimes wrong (the September 1, 2026 agenda is dated 8/25), so the
date in the link text, and then the agenda's own header, wins.

Each agenda is a Word page saved as HTML. Its header reads "Board of
Directors Meeting / Tuesday, October 20, 2026, Board Meeting / 6:00 PM".
Items sit in tables: a row with only a heading is a section ("ADDITIONS:",
"CONSENT AGENDA (Items 1 - 13)", "PUBLIC HEARING ITEMS (Item 21)"); an item
row has "M-1 RESOLUTION" or "14. ORDINANCE Board Communication" in its first
cell and the title, "Staff recommends approval." and a synopsis in the second.

The city's minutes are kept in a Laserfiche archive whose newest public
minutes are from March 2024, so outcomes are not read here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from ..parsing import find_time, squash
from .civicplus import ParsedAgenda, ParsedItem

LISTING = "https://littlerock.gov/government/board-of-directors/meeting-agendas/"
ROSTER = "https://littlerock.gov/government/board-of-directors/meet-your-board-members/"
MAYOR = "https://littlerock.gov/government/mayors-office/"

_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
_DATE = re.compile(rf"\b({_MONTHS})\s+(\d{{1,2}}),?\s+(\d{{4}})\b", re.I)
_ITEM = re.compile(r"^(M-\s?\d+|\d+)\.?\s*(.*)$")
_TYPE = re.compile(r"^(RESOLUTION|ORDINANCE|EXECUTIVE SESSION|DISCUSSION|MOTION)\b", re.I)
_CASE = re.compile(r"\b(Z-\d{4,5}(?:-[A-Z])?|LU-\d{4}-\d{2}-\d{2})\b")


def _date(text: str) -> date | None:
    m = _DATE.search(text)
    if not m:
        return None
    try:
        return datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%B %d %Y").date()
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


@dataclass
class LrMeeting:
    meeting_date: date
    title: str
    url: str


def _url(href: str) -> str:
    """Links on the page carry raw spaces; keep existing escapes."""
    return quote(urljoin(LISTING, href.strip()), safe=":/%?=&,#~+")


def parse_listing(html: str) -> list[LrMeeting]:
    soup = BeautifulSoup(html, "html.parser")
    out: list[LrMeeting] = []
    seen: set[str] = set()
    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        a = tr.find("a", href=True)
        if len(tds) < 2 or a is None:
            continue
        text = squash(a.get_text(" "))
        d = _date(text)
        if d is None:
            m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{2,4})$", squash(tds[0].get_text(" ")))
            if not m:
                continue
            year = int(m.group(3)) + (2000 if len(m.group(3)) == 2 else 0)
            try:
                d = date(year, int(m.group(1)), int(m.group(2)))
            except ValueError:
                continue
        url = _url(a["href"])
        if url in seen:
            continue
        seen.add(url)
        title = re.sub(rf"^(?:{_MONTHS})\s+\d{{1,2}},?\s+\d{{4}},?\s*", "", text, flags=re.I)
        out.append(LrMeeting(d, title.rstrip(". ") or "Board of Directors Meeting", url))
    return out


# ---------------------------------------------------------------------------
# Agenda
# ---------------------------------------------------------------------------


def _cell_paragraphs(td) -> list[str]:
    paras = [squash(p.get_text(" ")) for p in td.find_all("p")]
    paras = [p for p in paras if p]
    return paras or ([squash(td.get_text(" "))] if squash(td.get_text(" ")) else [])


def _section(label: str) -> str:
    """ "CONSENT AGENDA (Items 1 - 13)" -> "Consent Agenda"; "ADDITIONS:" -> "Additions"."""
    label = re.split(r"\(|:|\.", label, maxsplit=1)[0]
    label = re.sub(r"\s+", " ", label).strip()
    label = label.title() if label.isupper() else label
    return "Deferrals" if label == "Defferals" else label


def parse_agenda(html: str | bytes) -> tuple[ParsedAgenda, str]:
    """Items, date and start time, plus the meeting kind from the header:
    "special" (Special Called Meeting), "reconvened" or "regular"."""
    soup = BeautifulSoup(html, "html.parser")
    body = soup.body or soup
    head: list[str] = []
    for p in body.find_all("p"):
        if p.find_parent("table"):
            break
        t = squash(p.get_text(" "))
        if t:
            head.append(t)
        if len(head) >= 6:
            break
    head_text = "\n".join(head)
    meeting_date = _date(head_text)
    after = head_text[_DATE.search(head_text).end() :] if meeting_date else head_text
    start = find_time(after)
    top = " ".join(head[:3]).lower()
    kind = "special" if "special" in top else "reconvened" if "reconvened" in top else "regular"
    items: list[ParsedItem] = []
    section: str | None = None
    for table in body.find_all("table"):
        for tr in table.find_all("tr"):
            cells = [_cell_paragraphs(td) for td in tr.find_all("td")]
            cells = [c for c in cells if c]
            if not cells:
                continue
            first = " ".join(cells[0])
            m = _ITEM.match(first)
            if not m or not (_TYPE.match(m.group(2).strip(" .")) or len(cells) > 1):
                if len(cells) == 1 or not any(cells[1:]):
                    section = _section(first)
                continue
            number = re.sub(r"\s", "", m.group(1))
            kind_word = (_TYPE.match(m.group(2).strip(" .")) or [None])[0]
            kind_word = kind_word.upper() if kind_word else None
            paras = cells[1] if len(cells) > 1 else []
            title = paras[0] if paras else (kind_word or "").title()
            if not title:
                continue
            note = re.search(r"\(([^)]*)\)", m.group(2))
            text = "\n".join(paras + ([note.group(1)] if note else []))
            sec = section or ("Modifications" if number.startswith("M-") else None)
            if kind_word in ("EXECUTIVE SESSION",):
                kind_ = "procedural"
            elif sec and "public hearing" in sec.lower():
                kind_ = "public_hearing"
            elif kind_word == "DISCUSSION":
                kind_ = "info"
            else:
                kind_ = "action"
            items.append(
                ParsedItem(
                    item_key=f"num:{number}",
                    ordinal=len(items) + 1,
                    section=sec,
                    number=number,
                    kind=kind_,
                    title=title,
                    text=text,
                    case_numbers=list(dict.fromkeys(_CASE.findall(title))),
                )
            )
    # An item number appears once per agenda; a repeat is the same item
    # listed again under a later heading, and the first listing stands.
    seen: set[str] = set()
    unique = []
    for it in items:
        if it.item_key in seen:
            continue
        seen.add(it.item_key)
        it.ordinal = len(unique) + 1
        unique.append(it)
    location = "Board Chambers" if "Board Chambers" in squash(body.get_text(" ")) else None
    return ParsedAgenda(meeting_date, start, location, unique), kind


# ---------------------------------------------------------------------------
# Roster
# ---------------------------------------------------------------------------


def parse_roster(html: str) -> list[dict]:
    """Directors: wards 1 to 7 and at-large positions 8 to 10."""
    soup = BeautifulSoup(html, "html.parser")
    people: list[dict] = []
    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 2:
            continue
        name = squash(tds[0].get_text(" "))
        seat = squash(tds[1].get_text(" "))
        m = re.fullmatch(r"(Ward|Position)\s+(\d{1,2})", seat)
        if not name or not m:
            continue
        role = "Director"
        vm = re.match(r"Vice[- ]Mayor\s+", name, re.I)
        if vm:
            role, name = "Vice Mayor", name[vm.end() :]
        ward = m.group(1) == "Ward"
        people.append(
            {
                "full_name": name,
                "role": role,
                "seat_kind": "ward" if ward else "at_large",
                "seat_number": m.group(2),
                "seat_label": seat,
            }
        )
    return people


def parse_mayor(html: str) -> str | None:
    """ "Mayor Frank Scott, Jr." from the Mayor's Office page heading."""
    soup = BeautifulSoup(html, "html.parser")
    for h in soup.find_all(["h1", "h2", "h3"]):
        m = re.fullmatch(r"Mayor\s+(.+)", squash(h.get_text(" ")))
        if m and len(m.group(1).split()) >= 2:
            return m.group(1)
    return None
