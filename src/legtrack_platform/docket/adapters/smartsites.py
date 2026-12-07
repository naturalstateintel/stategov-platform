"""SmartSites (ParentSquare) discovery: board documents linked from site pages.

About 46 Arkansas districts run their sites on SmartSites. There is no
document API; a board posts agendas and minutes as files on one or more pages
of its site, and the files live under
``https://files.smartsites.parentsquare.com/<site id>/`` (older uploads under
``https://s3.amazonaws.com/scschoolfiles/<site id>/``). Pages put the links in
three shapes, all read here:

- the document component: ``a.ss-document-link`` whose ``aria-label`` reads
  "Download <title>, PDF file, added 2026-09-01",
- editor text: lists, tables and accordions of plain links, often titled only
  by the meeting date ("October 20th, 2025") or "Download Minutes",
- tabs and accordions whose labels say what the links below them are
  ("2026-2027 Meeting Minutes & Recordings", "School Board Meeting Agendas").

A source gives the page in ``url``; ``config.pages`` lists more pages, each
``{url, role}`` where ``role`` (agenda or minutes) is what the page holds when
a link and its heading do not say. A link counts only when its title, file
name, heading or page role says agenda, minutes or packet, so a handbook or a
football schedule on the same page is left out.

Boards often keep a page per school year, or a board page that only links to
the agenda and minutes pages. So when ``config.pages`` is not given, the
adapter also reads the same site's pages that the source page links as board
agendas or minutes ("2026-2027 School Board Agendas and Minutes", "Board
Minutes"), skipping years before ``since``, at most ``FOLLOW_BUDGET`` of them.
After a call, ``SmartSitesAdapter.found`` names the pages that held documents,
so they can be written into ``config.pages``.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup, Tag

from ..collectors import apptegy
from ..parsing import squash
from ..store import fetch
from . import BodySource, DocRef

DELAY_SECONDS = 0.0
FOLLOW_BUDGET = 6

_FILE = re.compile(
    r"^https?://(?:files\.smartsites\.parentsquare\.com|s3\.amazonaws\.com/scschoolfiles)"
    r"/(\d+)/[^?#]+\.(pdf|docx?)$",
    re.I,
)
_MINUTES = re.compile(r"\bminutes?\b|\bmin\b|\bmins\b", re.I)
_AGENDA = re.compile(r"\bagendas?\b", re.I)
_PACKET = re.compile(r"\bpacket\b|\bboard\s+book\b", re.I)
_NOT_BOARD = re.compile(
    r"\bppc\b|personnel\s+polic|\bcommittee\b|\bwellness\b|\bpto\b|\bpta\b"
    r"|\bbooster|\bstudent\s+council\b|\bschedule\b|\bhandbook\b|\bcalendar\b",
    re.I,
)
# Link text that says nothing about which document it is.
_GENERIC = re.compile(
    r"^(?:\.?(?:pdf|docx?)|download(?:\s+(?:minutes|agenda|file|pdf))?|view|click\s+here|here"
    r"|minutes|agenda|link)?$",
    re.I,
)
_ADDED = re.compile(
    r"^Download (.*?)\s*, (?:PDF|DOCX?|Word) file(?:, added (\d{4}-\d{2}-\d{2}))?$", re.I
)
# The file-type badge drawn inside some links (".pdf", "pdf").
_BADGE = re.compile(r"^\.?(?:pdf|docx?)\s+|\s+\.?(?:pdf|docx?)$", re.I)
_MONTH = re.compile(
    r"(?<![a-z])(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?[\s_-]+"
    r"(\d{1,2})(?:st|nd|rd|th)?,?[\s_-]*(\d{4})(?!\d)",
    re.I,
)
_MONTHS = {
    m: i
    for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1
    )
}
_NUMERIC = re.compile(r"(?<!\d)(\d{1,2})[-_./](\d{1,2})[-_./](\d{4}|\d{2})(?!\d)")


@dataclass(frozen=True)
class Link:
    url: str
    site: str
    title: str
    # The text around the link: its document item, or the widest table row,
    # cell or list item that holds no other document link.
    row: str
    # Labels over the link, nearest first: its accordion or tab label, its
    # component's header, the page title.
    context: tuple[str, ...]
    posted_at: datetime | None = None


def _text(el: Tag | None) -> str:
    return squash(el.get_text(" ")) if el is not None else ""


def _is_heading(el: Tag) -> bool:
    return el.name in ("h1", "h2", "h3", "h4", "h5")


def _context(a: Tag, page_title: str) -> tuple[str, ...]:
    """The labels over a link, nearest first."""
    out: list[str] = []
    panel = a.find_parent(class_=re.compile(r"ss-(?:accordion|tab)-panel"))
    if panel is not None and panel.get("aria-labelledby"):
        out.append(_text(panel.find_previous(id=panel["aria-labelledby"])))
    section = a.find_parent("section", class_="ss-component")
    header = section.find(class_="ss-component-header-title") if section else None
    if header is None:
        header = a.find_previous(_is_heading)
    out.append(_text(header))
    out.append(page_title)
    return tuple(t for t in out if t)


def _row(a: Tag, base: str) -> str:
    item = a.find_parent("li", class_="ss-document-item")
    if item is not None:
        return squash(item.get("data-searchtext", "")) or _text(item)
    out = ""
    for el in a.parents:
        if el.name in ("table", "ul", "ol", "section", "body"):
            break
        if el.name not in ("li", "td", "th", "tr"):
            continue
        links = {urljoin(base, x["href"].strip()) for x in el.find_all("a", href=True)}
        if sum(1 for u in links if _FILE.match(u)) > 1:
            break
        out = _text(el)
    return out


def page_links(page: str, base: str) -> list[Link]:
    """Every document link on a SmartSites page, in page order, once each."""
    soup = BeautifulSoup(page, "html.parser")
    page_title = _text(soup.find(class_="page_title"))
    out: list[Link] = []
    seen: set[str] = set()
    for a in soup.find_all("a", href=True):
        url = urljoin(base, a["href"].strip())
        m = _FILE.match(url)
        if not m or url in seen:
            continue
        seen.add(url)
        title, posted = _BADGE.sub("", _text(a)), None
        added = _ADDED.match(squash(a.get("aria-label") or ""))
        if added:
            title = added.group(1)
            posted = datetime.fromisoformat(added.group(2)) if added.group(2) else None
        out.append(
            Link(
                url=url,
                site=m.group(1),
                title=title,
                row=_row(a, base),
                context=_context(a, page_title),
                posted_at=posted,
            )
        )
    return out


def file_name(url: str) -> str:
    return unquote(urlsplit(url).path.rsplit("/", 1)[-1]).rsplit(".", 1)[0]


def file_stem(url: str) -> str:
    """ "board_minutes_-_august_10_2026_1.docx" -> "board minutes august 10 2026 1"."""
    return squash(re.sub(r"[_\-]+", " ", file_name(url)))


def role_of(link: Link, page_role: str | None) -> str | None:
    """agenda, minutes, packet or None. The link's own words first (title,
    file name, row), then the labels over it, then the page's role. A link
    whose title, file name or nearest label names another body or a calendar
    is left out."""
    stem = file_stem(link.url)
    if any(_NOT_BOARD.search(t) for t in (link.title, stem, *link.context[:1])):
        return None
    for i, text in enumerate((link.title, stem, link.row, *link.context)):
        minutes, agenda, packet = (bool(r.search(text)) for r in (_MINUTES, _AGENDA, _PACKET))
        if packet:
            return "packet"
        if minutes != agenda:
            return "minutes" if minutes else "agenda"
        if minutes and i < 2:
            # One file named for both ("2025_july_agenda_and_board_minutes")
            # holds the minutes.
            return "minutes"
    return page_role


def find_day(text: str) -> date | None:
    """A full date in a title or file name: "September 21st, 2026",
    "jan_12_2026", "8-31-2026", "9-21-26"."""
    m = _MONTH.search(text)
    if m:
        try:
            return date(int(m.group(3)), _MONTHS[m.group(1).lower()[:3]], int(m.group(2)))
        except ValueError:
            pass
    m = _NUMERIC.search(text)
    if m:
        year = int(m.group(3))
        try:
            return date(year + 2000 if year < 100 else year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    return None


_MONTH_DAY = re.compile(
    r"(?<![a-z])(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+"
    r"(\d{1,2})(?:st|nd|rd|th)?(?![\d,]*\s*\d{4})",
    re.I,
)
_YEARS = re.compile(r"(?<!\d)(20\d{2})(?:\s*[-\u2013]\s*(?:20)?(\d{2}))?(?!\d)")


def date_of(link: Link) -> date | None:
    """The meeting date the link's title, row or file name gives; else a
    title's month and day ("SEPTEMBER 15th") in the year its label gives
    ("2026" or the school year "2026-2027", July to June)."""
    for text in (link.title, link.row, file_name(link.url)):
        on = find_day(text)
        if on:
            return on
    m = _MONTH_DAY.search(link.title)
    y = _YEARS.search(link.context[0]) if link.context else None
    if not (m and y):
        return None
    month = _MONTHS[m.group(1).lower()[:3]]
    year = int(y.group(1)) + (1 if y.group(2) and month < 7 else 0)
    try:
        return date(year, month, int(m.group(2)))
    except ValueError:
        return None


def title_of(link: Link) -> str:
    if not _GENERIC.match(link.title):
        return link.title
    return link.row or file_stem(link.url)


def _before(link: Link, on: date | None, since: date) -> bool:
    """True when the link's date, or failing that every year its title and
    file name give ("2016-2017 Board Minutes"), is before ``since``."""
    if on is not None:
        return on < since
    return apptegy.before_year(f"{link.title} {file_stem(link.url)}", since.year)


def _pages(src: BodySource) -> Iterable[tuple[str, str | None]]:
    yield src.url, src.config.get("role")
    for p in src.config.get("pages") or ():
        yield p["url"], p.get("role")


def _site_of(url: str) -> str:
    return urlsplit(url).netloc.lower().removeprefix("www.")


def _same_page(url: str) -> str:
    parts = urlsplit(url)
    return f"{_site_of(url)}{parts.path.rstrip('/')}"


def board_pages(page: str, base: str, since: date | None = None) -> list[str]:
    """The same site's pages that this page links as board agendas or
    minutes, in page order, once each. Links whose words name another body,
    or only years before ``since``, are left out."""
    soup = BeautifulSoup(page, "html.parser")
    out: list[str] = []
    seen = {_same_page(base)}
    for a in soup.find_all("a", href=True):
        url = urljoin(base, a["href"].strip()).split("#", 1)[0]
        text = _text(a)
        if (
            not url.startswith(("http://", "https://"))
            or _site_of(url) != _site_of(base)
            or _FILE.match(url)
            or not (_MINUTES.search(text) or _AGENDA.search(text))
            or _NOT_BOARD.search(text)
            or (since and apptegy.before_year(text, since.year))
            or _same_page(url) in seen
        ):
            continue
        seen.add(_same_page(url))
        out.append(url)
    return out


@dataclass(frozen=True)
class FoundPages:
    """Followed pages that held board documents."""

    pages: tuple[str, ...] = ()
    listings: int = 0

    def config(self) -> dict:
        """The registry config that reads these pages without following."""
        return {"pages": [{"url": u} for u in self.pages]}


class SmartSitesAdapter:
    key = "smartsites"
    version = 2

    def __init__(self, *, delay: float = DELAY_SECONDS, budget: int = FOLLOW_BUDGET):
        self.delay = delay
        self.budget = budget
        # What the last call found on followed pages; None when it followed none.
        self.found: FoundPages | None = None

    async def list_documents(
        self, src: BodySource, since: date | None, http: httpx.AsyncClient
    ) -> list[DocRef]:
        self.found = None
        out: list[DocRef] = []
        seen: set[str] = set()
        site = str(src.config["site"]) if src.config.get("site") else None
        follow = "pages" not in src.config
        todo = list(_pages(src))
        followed: list[str] = []
        held: list[str] = []
        while todo:
            page_url, page_role = todo.pop(0)
            await asyncio.sleep(self.delay)
            if page_url in followed:
                try:
                    content, _ = await fetch(http, page_url, None)
                except httpx.HTTPStatusError:
                    continue
            else:
                content, _ = await fetch(http, page_url, None)
            page = content.decode("utf-8", "replace")
            before = len(out)
            for link in page_links(page, page_url):
                if site and link.site != site:
                    continue
                role = role_of(link, page_role)
                on = date_of(link)
                key = f"smartsites:{urlsplit(link.url).path.lstrip('/')}"
                if role is None or key in seen or (since and _before(link, on, since)):
                    continue
                seen.add(key)
                out.append(
                    DocRef(
                        url=link.url,
                        fetch_url=link.url,
                        role=role,
                        external_key=key,
                        meeting_date_hint=on,
                        title=title_of(link),
                        posted_at=link.posted_at,
                    )
                )
            if page_url in followed and len(out) > before:
                held.append(page_url)
            if follow and page_url == src.url:
                # Followed pages take their roles from their own links and labels.
                more = board_pages(page, page_url, since)[: self.budget]
                followed += more
                todo += [(u, None) for u in more]
        if followed:
            self.found = FoundPages(pages=tuple(held), listings=len(followed))
        return out
