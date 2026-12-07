"""Thrillshare (Apptegy) discovery: any district's board agendas and minutes.

About two thirds of Arkansas school districts run their sites on Apptegy. The
documents behind every such site come from one content API
(``collectors/apptegy.py`` has the listing format), so one adapter reaches all
of them. A source needs either its ids or a page to find them from:

- ``config.section``: the site's document section id. When missing, it is read
  from the site's mirror page (``https://<slug>.sites.thrillshare.com/...``,
  the source URL), which names its API sections in the page data. District
  domains sit behind a bot challenge, so the mirror is the page to give.
- ``config.agenda_folders`` / ``config.minutes_folders``: root folders, walked
  down through year and month folders. When both are missing, the adapter
  looks for the board's folders from the top of the section (see
  ``find_board_folders``), at most ``DISCOVERY_BUDGET`` listings.
- ``config.skip``: a regular expression for file names that are not meeting
  documents.

After a search, ``ThrillshareAdapter.found`` holds what it found, so the
ids can be written into the registry and later checks skip the search.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date

import httpx

from ..collectors import apptegy
from ..store import fetch
from . import BodySource, DocRef

DISCOVERY_BUDGET = 30
DELAY_SECONDS = 0.0


async def walk(
    http: httpx.AsyncClient,
    section: int,
    roots: Sequence[int],
    *,
    from_year: int,
    skip: str | None = None,
    delay: float = DELAY_SECONDS,
) -> list[apptegy.ApFile]:
    """PDFs under the given folders, skipping years before ``from_year``.

    Breadth first: a folder's own files (every page), then its subfolders in
    the order the API lists them. ``path`` holds the folder names from the
    root down to the file."""
    out: list[apptegy.ApFile] = []
    todo: list[tuple[int, tuple[str, ...]]] = [(r, ()) for r in roots]
    while todo:
        folder, path = todo.pop(0)
        page, pages = 1, 1
        while page <= pages:
            await asyncio.sleep(delay)
            content, _ = await fetch(http, apptegy.folder_url(section, folder, page), None)
            files, subs, pages = apptegy.parse_folder(json.loads(content))
            out += [
                replace(f, path=path)
                for f in files
                if not apptegy.before_year(f.name, from_year)
                and not (skip and re.search(skip, f.name, re.I))
            ]
            if page == 1:
                todo += [
                    (sub.id, (*path, sub.name))
                    for sub in subs
                    if not apptegy.before_year(sub.name, from_year)
                ]
            page += 1
    return out


# ---------------------------------------------------------------------------
# Finding a site's section and the board's folders
# ---------------------------------------------------------------------------

_SECTION = re.compile(r"/api/v2/s/(\d+)/documents\b")


def section_from_page(page: str) -> int | None:
    """The document section a Thrillshare page names. A page that names more
    than one (a district page that also carries a school's) gives None."""
    found = set(_SECTION.findall(page))
    return int(found.pop()) if len(found) == 1 else None


def root_url(section: int) -> str:
    return f"{apptegy.API}/{section}/documents"


# A folder that holds the board's minutes or agendas, by its own name.
_MINUTES = re.compile(r"\bminutes?\b", re.I)
_AGENDA = re.compile(r"\bagendas?\b", re.I)
# Names that put a folder in the board's part of the site.
_BOARD = re.compile(r"\bboard\b|\bb\.?o\.?e\b|\bregular\b.*\bmeetings?\b", re.I)
# Folders worth opening on the way down to the board's folders. Arkansas
# districts must post board minutes, and most file them under a "State
# Required Information" folder.
_OPEN = re.compile(
    r"\bboard\b|\bstate\s+required\b|\brequired\b.*\b(?:information|documents?)\b"
    r"|\bpolicy,?\s+data\b|\bdistrict\b|\bmeetings?\b|\bgovernance\b",
    re.I,
)
# Other bodies' minutes and agendas that sit beside the board's.
_NOT_BOARD = re.compile(
    r"\bppc\b|personnel\s+polic|\bcommittee\b|\bwellness\b|\bpto\b|\bpta\b"
    r"|\bbooster|\bstudent\s+council\b|\bparent\b|\bfoundation\b|\bpolicies\b",
    re.I,
)


@dataclass(frozen=True)
class BoardFolders:
    section: int
    agenda_folders: tuple[int, ...] = ()
    minutes_folders: tuple[int, ...] = ()
    # Folders whose name says both (or neither, under the board): each file's
    # own name decides.
    mixed_folders: tuple[int, ...] = ()
    listings: int = 0

    def config(self) -> dict:
        """The registry config that makes a later check skip the search."""
        out: dict = {"section": self.section}
        for name in ("agenda_folders", "minutes_folders", "mixed_folders"):
            if getattr(self, name):
                out[name] = list(getattr(self, name))
        return out


def folder_role(name: str, path: Sequence[str]) -> str | None:
    """ "agenda", "minutes", "mixed" or None for one folder, given the names of
    the folders above it."""
    if _NOT_BOARD.search(name):
        return None
    minutes, agenda = bool(_MINUTES.search(name)), bool(_AGENDA.search(name))
    if not (minutes or agenda):
        return None
    if not (_BOARD.search(name) or any(_BOARD.search(p) for p in path)):
        return None
    if minutes and agenda:
        return "mixed"
    return "minutes" if minutes else "agenda"


async def find_board_folders(
    http: httpx.AsyncClient,
    section: int,
    *,
    from_year: int = 0,
    budget: int = DISCOVERY_BUDGET,
    delay: float = DELAY_SECONDS,
) -> BoardFolders:
    """The board's agenda and minutes folders, searched breadth first from the
    top of the section. Only folders whose names lead toward the board are
    opened; a folder found to hold agendas or minutes is not opened further
    (the walk reads below it)."""
    roles: dict[str, list[int]] = {"agenda": [], "minutes": [], "mixed": []}
    todo: list[tuple[int | None, tuple[str, ...]]] = [(None, ())]
    listings = 0
    while todo and listings < budget:
        folder, path = todo.pop(0)
        await asyncio.sleep(delay)
        url = root_url(section) if folder is None else apptegy.folder_url(section, folder)
        content, _ = await fetch(http, url, None)
        listings += 1
        _, subs, _ = apptegy.parse_folder(json.loads(content))
        for sub in subs:
            if apptegy.before_year(sub.name, from_year):
                continue
            role = folder_role(sub.name, path)
            if role:
                roles[role].append(sub.id)
            elif _OPEN.search(sub.name) and not _NOT_BOARD.search(sub.name):
                todo.append((sub.id, (*path, sub.name)))
            elif path and _OPEN.search(path[-1]) and re.search(r"\b20\d{2}\b", sub.name):
                # Year folders ("2025-26 State Required Information").
                todo.append((sub.id, (*path, sub.name)))
    return BoardFolders(
        section=section,
        agenda_folders=tuple(roles["agenda"]),
        minutes_folders=tuple(roles["minutes"]),
        mixed_folders=tuple(roles["mixed"]),
        listings=listings,
    )


# ---------------------------------------------------------------------------
# The adapter
# ---------------------------------------------------------------------------

_FILE_ID = re.compile(
    r"/uploaded_file/(?:[^/]+/)*?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/"
)


def file_key(url: str) -> str:
    """The upload's id in a files-backend URL; every upload gets its own."""
    m = _FILE_ID.search(url)
    return f"thrillshare:{m.group(1) if m else url.split('?')[0]}"


def file_role(name: str, folder_role: str) -> str | None:
    """A file name that names one role wins ("Agenda 9-1-25" filed under
    "Meetings & Minutes"); otherwise the folder decides, and a mixed folder's
    file that names neither is left out."""
    minutes, agenda = bool(_MINUTES.search(name)), bool(_AGENDA.search(name))
    if minutes != agenda:
        return "minutes" if minutes else "agenda"
    return None if folder_role == "mixed" else folder_role


def _ids(value) -> tuple[int, ...]:
    return tuple(int(v) for v in value or ())


class ThrillshareAdapter:
    key = "thrillshare"
    version = 1

    def __init__(self, *, delay: float = DELAY_SECONDS, budget: int = DISCOVERY_BUDGET):
        self.delay = delay
        self.budget = budget
        # What the last call found when the source gave no folder ids.
        self.found: BoardFolders | None = None

    async def section(self, src: BodySource, http: httpx.AsyncClient) -> int:
        if src.config.get("section"):
            return int(src.config["section"])
        await asyncio.sleep(self.delay)
        content, _ = await fetch(http, src.url, None)
        section = section_from_page(content.decode("utf-8", "replace"))
        if section is None:
            raise LookupError(f"{src.body}: no single document section on {src.url}")
        return section

    async def list_documents(
        self, src: BodySource, since: date | None, http: httpx.AsyncClient
    ) -> list[DocRef]:
        self.found = None
        section = await self.section(src, http)
        from_year = since.year if since else 0
        roots = [
            *((f, "agenda") for f in _ids(src.config.get("agenda_folders"))),
            *((f, "minutes") for f in _ids(src.config.get("minutes_folders"))),
            *((f, "mixed") for f in _ids(src.config.get("mixed_folders"))),
        ]
        if not roots:
            self.found = await find_board_folders(
                http, section, from_year=from_year, budget=self.budget, delay=self.delay
            )
            roots = [
                *((f, "agenda") for f in self.found.agenda_folders),
                *((f, "minutes") for f in self.found.minutes_folders),
                *((f, "mixed") for f in self.found.mixed_folders),
            ]
        skip = src.config.get("skip")
        out: list[DocRef] = []
        seen: set[str] = set()
        for folder, role in roots:
            for f in await walk(
                http, section, (folder,), from_year=from_year, skip=skip, delay=self.delay
            ):
                kind = file_role(f.name, role)
                key = file_key(f.url)
                on = apptegy.name_date(f.name)
                if kind is None or key in seen or (since and on and on < since):
                    continue
                seen.add(key)
                out.append(
                    DocRef(
                        url=f.url,
                        fetch_url=f.url,
                        role=kind,
                        external_key=key,
                        meeting_date_hint=on,
                        title=" / ".join((*f.path, f.name)),
                    )
                )
        return out
