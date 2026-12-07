"""Scrape arkleg.state.ar.us calendar HTML to discover agenda PDF URLs.

The FTP `CommitteeAgendas.txt` feed only includes detailed agenda items
for a handful of committees (Joint Budget, Revenue & Tax, House Mgmt,
House Rules). For everyone else — Public Health, Education, etc. — the
agenda lives only as a PDF linked off the public calendar.

This module fetches `/Calendars/Meetings?meetingStartDate=...&meetingEndDate=...`
and extracts `(arkleg_meeting_id, agenda_pdf_url)` pairs. PDF download +
parsing + bill resolution happens downstream in `agenda_pdf_extractor`
and the ingester's `_ingest_html_agendas` pass.

Distilled from v1 `stateleg-api/arkleg_discover_hearings.py` (lines
127-159). Keep this module narrow: it ONLY does discovery, not download.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import date
from urllib.parse import unquote

import httpx
from bs4 import BeautifulSoup, Tag
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

_BASE_URL = "https://www.arkleg.state.ar.us"
_CALENDAR_PATH = "/Calendars/Meetings"
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# Match `id=NNNNN` or `id=NNNNNCCC` in any AddToCalendar / MeetingRoster /
# Attachments href. Some rows use one path, some another. The trailing
# CCC (when present) is the 3-digit committee code we strip in
# `_normalize_meeting_id` to match the FTP's 5-digit meeting_id.
_ID_PARAM_RE = re.compile(r"\bid=(\d+)\b")
_COMMITTEE_CODE_RE = re.compile(r"\bcode=(\d{1,3})\b")
_VIDEO_URL_ID_RE = re.compile(r"^videoURL(\d+)$")
# Agenda PDF paths embed the committee code as the first path segment
# after "Meeting Attachments". URL-encoded form: `Meeting+Attachments%2F500%2F...`.
_AGENDA_PATH_CODE_RE = re.compile(r"Meeting(?:\+|\s)Attachments(?:%2F|/)(\d{1,3})(?:%2F|/)")


@dataclass(frozen=True)
class DocumentDiscovery:
    """One file from a meeting's attachments modal (exhibits, agency
    letters, reports, draft minutes — everything except the agenda)."""

    label: str
    url: str
    file_type: str | None
    item_order: int


@dataclass(frozen=True)
class AgendaDiscovery:
    arkleg_meeting_id: str
    # None for rows that expose an attachments modal but no Agenda link —
    # exhibits are often posted before the agenda, or without one.
    agenda_pdf_url: str | None
    documents: tuple[DocumentDiscovery, ...] = ()


def _normalize_meeting_id(raw_id: str, committee_code: str | None) -> str:
    """Strip the trailing 3-digit committee_code if it's suffixed.

    ArkLeg's calendar HTML composes its hidden-input/link IDs as
    `<meeting_id><committee_code>` for committee rows (e.g. `57451005`
    = meeting 57451 + committee 005), and just `<meeting_id>` for
    floor-session rows. The FTP feed only uses the bare meeting_id.
    """
    if committee_code and len(raw_id) > len(committee_code) and raw_id.endswith(committee_code):
        return raw_id[: -len(committee_code)]
    return raw_id


def _filename_from_url(url: str) -> str:
    """Last path segment of an FTPDocument url, decoded, extension dropped."""
    tail = unquote(unquote(url)).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return tail.rsplit(".", 1)[0].strip() or url


def _parse_attachments_modal(row: Tag, agenda_url: str | None) -> tuple[DocumentDiscovery, ...]:
    """Extract the meeting's document list from its attachments modal.

    Each calendar row embeds `<div class="attachmentsModal">` with
    `attachmentsModalList > ul > li` entries shaped like
    `<a href="/Home/FTPDocument?path=...">LABEL</a> <img alt="pdf"/> PDF`.
    The agenda PDF lives in the same FTP folder and is captured separately
    (scheduled_meetings.agenda_pdf_url), so it's deduped out here.
    """
    modal = row.select_one("div.attachmentsModal")
    if modal is None:
        return ()
    docs: list[DocumentDiscovery] = []
    seen_urls: set[str] = set()
    for li in modal.select("div.attachmentsModalList li"):
        a = li.find("a", href=True)
        if not isinstance(a, Tag):
            continue
        href = str(a.get("href", "")).strip()
        if not href or "FTPDocument" not in href:
            continue
        url = f"{_BASE_URL}{href}" if href.startswith("/") else href
        if url in seen_urls or (agenda_url is not None and url == agenda_url):
            continue
        seen_urls.add(url)
        label = a.get_text(strip=True) or _filename_from_url(url)
        # File type is the trailing text after the anchor ("PDF"); fall
        # back to the URL extension.
        tail = " ".join(s.strip() for s in a.find_next_siblings(string=True) if s.strip())
        if not tail:
            tail = "".join(li.find_all(string=True, recursive=False)).strip()
        file_type = tail.split()[-1].upper() if tail else None
        if file_type is None:
            ext = unquote(url).rsplit(".", 1)
            file_type = ext[-1].upper() if len(ext) == 2 and len(ext[-1]) <= 5 else None
        docs.append(
            DocumentDiscovery(
                label=label,
                url=url,
                file_type=file_type,
                item_order=len(docs) + 1,
            )
        )
    return tuple(docs)


# Agenda button on a calendar row. ArkLeg has shipped two shapes:
#   old: <a aria-label="Agenda" href="...">
#   new (Nov 2026): <a id="calendarAgenda56068020"
#        aria-label="Agenda PDF for the ALC - PEER meeting on 11/17/2026" href="...">
# Match either the id prefix or a label that starts with the word "Agenda".
# "Supplemental Agenda" and other attachments live in the modal list with
# no aria-label, and the attachments button's label starts with "Open the
# list of meeting attachments", so neither matches.
_AGENDA_LABEL_RE = re.compile(r"^\s*agenda\b", re.IGNORECASE)
_AGENDA_ID_PREFIX = "calendarAgenda"


def _find_agenda_link(row: Tag) -> Tag | None:
    """The row's agenda PDF anchor, or None. Skips anchors inside the
    attachments modal so a modal entry can never stand in for the agenda."""
    for a in row.find_all("a", href=True):
        if a.find_parent("div", class_="attachmentsModal") is not None:
            continue
        if str(a.get("id", "")).startswith(_AGENDA_ID_PREFIX):
            return a
        if _AGENDA_LABEL_RE.match(str(a.get("aria-label", ""))):
            return a
    return None


def _parse_calendar_html(html: str) -> list[AgendaDiscovery]:
    soup = BeautifulSoup(html, "html.parser")
    out: list[AgendaDiscovery] = []
    seen: set[str] = set()
    # ArkLeg renders meetings in a CSS grid where each meeting is a div
    # with role="row" + class="row tableRow"/"tableRowAlt". Cell layout:
    #   [0] time, [1] committee (link → /Committees/Detail?code=NNN
    #        OR /Calendars/MeetingRoster?id=NNNNNCCC), [2] resources
    #        (Agenda + Video + Add-to-cal links + attachments modal).
    # The bare meeting_id only appears reliably on AddToCalendar /
    # MeetingRoster / Attachments hrefs, optionally suffixed with the
    # committee code — see `_normalize_meeting_id`.
    for row in soup.select('div[role="row"]'):
        agenda_link = _find_agenda_link(row)
        href = ""
        if agenda_link is not None:
            href = str(agenda_link.get("href", "")).strip()
        # A row is interesting if it has an Agenda link OR an attachments
        # modal — exhibits are often posted before (or without) an agenda.
        has_modal = row.select_one("div.attachmentsModal") is not None
        if not href and not has_modal:
            continue

        # Committee code (3-digit, used to strip the meeting_id suffix).
        # Sources in order: `code=NNN` in the committee detail link, the
        # first path segment of the agenda PDF URL, or the same segment
        # of any attachment href (same "Meeting Attachments" folder).
        committee_code: str | None = None
        for a in row.find_all("a", href=True):
            m = _COMMITTEE_CODE_RE.search(str(a.get("href", "")))
            if m:
                committee_code = m.group(1).zfill(3)
                break
        if committee_code is None:
            for candidate in [
                href,
                *(str(a.get("href", "")) for a in row.find_all("a", href=True)),
            ]:
                m = _AGENDA_PATH_CODE_RE.search(candidate)
                if m:
                    committee_code = m.group(1).zfill(3)
                    break

        # Meeting id: prefer the bare `id=` in any AddToCalendar /
        # MeetingRoster / Attachments href. Some rows (notably ones
        # that have an Agenda but no calendar/roster link) only expose
        # the id via a `<input id="videoURL...">` hidden element, so
        # we fall back to that.
        raw_meeting_id: str | None = None
        for a in row.find_all("a", href=True):
            href_val = str(a.get("href", ""))
            if not any(
                key in href_val for key in ("AddToCalendar", "MeetingRoster", "Attachments")
            ):
                continue
            m = _ID_PARAM_RE.search(href_val)
            if m:
                raw_meeting_id = m.group(1)
                break
        if raw_meeting_id is None:
            for inp in row.find_all("input", id=True):
                m = _VIDEO_URL_ID_RE.match(str(inp.get("id", "")))
                if m:
                    raw_meeting_id = m.group(1)
                    break
        if raw_meeting_id is None:
            continue

        meeting_id = _normalize_meeting_id(raw_meeting_id, committee_code)
        if meeting_id in seen:
            continue
        seen.add(meeting_id)
        url: str | None = None
        if href:
            url = f"{_BASE_URL}{href}" if href.startswith("/") else href
        out.append(
            AgendaDiscovery(
                arkleg_meeting_id=meeting_id,
                agenda_pdf_url=url,
                documents=_parse_attachments_modal(row, url),
            )
        )
    return out


# The calendar's "Play Video" link carries SLIQ's date and content id:
# https://sg001-harmony.sliq.net/00284/Harmony/en/PowerBrowser/PowerBrowserV2/20260504/-1/31396?viewMode=1
_PBV2_RE = re.compile(
    r"^https://sg001-harmony\.sliq\.net/00284/Harmony/en/PowerBrowser/"
    r"PowerBrowserV2/(\d{4}-?\d{2}-?\d{2})/-1/(\d+)\b"
)


@dataclass(frozen=True)
class VideoLink:
    """One calendar row's SLIQ video link (the live and archive player page)."""

    arkleg_meeting_id: str
    sliq_content_id: str
    page_url: str


def _row_meeting_id(row: Tag) -> str | None:
    """Bare ArkLeg meeting id for one calendar row, same rules as
    `_parse_calendar_html`: AddToCalendar / MeetingRoster / Attachments
    hrefs first, then the `videoURL<id>` hidden input."""
    committee_code: str | None = None
    for a in row.find_all("a", href=True):
        m = _COMMITTEE_CODE_RE.search(str(a.get("href", "")))
        if m:
            committee_code = m.group(1).zfill(3)
            break
    if committee_code is None:
        for a in row.find_all("a", href=True):
            m = _AGENDA_PATH_CODE_RE.search(str(a.get("href", "")))
            if m:
                committee_code = m.group(1).zfill(3)
                break
    raw: str | None = None
    for a in row.find_all("a", href=True):
        href_val = str(a.get("href", ""))
        if not any(k in href_val for k in ("AddToCalendar", "MeetingRoster", "Attachments")):
            continue
        m = _ID_PARAM_RE.search(href_val)
        if m:
            raw = m.group(1)
            break
    if raw is None:
        for inp in row.find_all("input", id=True):
            m = _VIDEO_URL_ID_RE.match(str(inp.get("id", "")))
            if m:
                raw = m.group(1)
                break
    return None if raw is None else _normalize_meeting_id(raw, committee_code)


def _row_video_url(row: Tag) -> re.Match[str] | None:
    """The row's SLIQ PowerBrowserV2 link: the "Play Video of ..." anchor
    when present, else the `videoURL<id>` hidden input (some rows carry only
    the input)."""
    for a in row.find_all("a", href=True):
        m = _PBV2_RE.match(str(a.get("href", "")).strip())
        if m:
            return m
    for inp in row.find_all("input", id=True):
        if _VIDEO_URL_ID_RE.match(str(inp.get("id", ""))):
            m = _PBV2_RE.match(str(inp.get("value", "")).strip())
            if m:
                return m
    return None


def _parse_video_links(html: str) -> list[VideoLink]:
    """Every calendar row with a SLIQ video link, floor sessions included
    (those rows often carry no agenda, so `_parse_calendar_html` skips
    them)."""
    soup = BeautifulSoup(html, "html.parser")
    out: list[VideoLink] = []
    seen: set[str] = set()
    for row in soup.select('div[role="row"]'):
        m = _row_video_url(row)
        if m is None:
            continue
        meeting_id = _row_meeting_id(row)
        if meeting_id is None or meeting_id in seen:
            continue
        seen.add(meeting_id)
        day, content_id = m.group(1).replace("-", ""), m.group(2)
        out.append(
            VideoLink(
                arkleg_meeting_id=meeting_id,
                sliq_content_id=content_id,
                page_url=(
                    "https://sg001-harmony.sliq.net/00284/Harmony/en/PowerBrowser/"
                    f"PowerBrowserV2/{day}/-1/{content_id}?viewMode=1"
                ),
            )
        )
    return out


async def _get_with_retry(
    url: str, *, params: dict[str, str] | None = None, timeout: float, attempts: int
) -> httpx.Response:
    """GET with bounded retry. arkleg.state.ar.us frequently times out
    on the first connection from a cold path; a second attempt usually
    succeeds. We don't retry on 4xx — those are bugs, not flakes.
    """
    headers = {"User-Agent": _USER_AGENT}
    last_exc: Exception | None = None
    for i in range(attempts):
        try:
            async with httpx.AsyncClient(
                timeout=timeout, headers=headers, follow_redirects=True
            ) as client:
                resp = await client.get(url, params=params)
                resp.raise_for_status()
                return resp
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            last_exc = exc
            backoff = 1.5 * (i + 1)
            logger.info(
                "arkleg GET %s: %s; retry %d/%d in %.1fs",
                url,
                type(exc).__name__,
                i + 1,
                attempts,
                backoff,
            )
            await asyncio.sleep(backoff)
    assert last_exc is not None
    raise last_exc


async def write_agenda_snapshot(
    db: AsyncSession,
    meeting_id: uuid.UUID,
    bill_ids: list,
    source: str = "html_calendar",
) -> None:
    """Capture the current agenda's bill list for diff comparison.

    Called after the scraper finishes writing the agenda for a meeting
    (after the DELETE+INSERT into committee_agendas). The emitter
    emit_agenda_changed_events reads from agenda_snapshots to diff the two
    most recent captures per meeting.

    Idempotent: skip if the most-recent snapshot for this meeting has an
    identical bill_ids array (no need to write duplicates).
    """
    prior = (
        await db.execute(
            text("""
        SELECT bill_ids FROM agenda_snapshots
        WHERE meeting_id = :m
        ORDER BY captured_at DESC LIMIT 1
    """),
            {"m": str(meeting_id)},
        )
    ).first()
    # Normalize to JSON string for comparison
    new_ids_json = json.dumps([str(b) for b in bill_ids])
    if prior:
        prior_bill_ids = prior.bill_ids
        prior_json = (
            json.dumps(prior_bill_ids) if isinstance(prior_bill_ids, list) else prior_bill_ids
        )
        if prior_json == new_ids_json:
            return
    await db.execute(
        text("""
        INSERT INTO agenda_snapshots (meeting_id, bill_ids, source)
        VALUES (:m, CAST(:ids AS jsonb), :src)
    """),
        {"m": str(meeting_id), "ids": new_ids_json, "src": source},
    )


async def write_document_snapshot(
    db: AsyncSession,
    meeting_id: uuid.UUID,
    documents: list[DocumentDiscovery],
) -> None:
    """Capture the meeting's current document list for diff comparison.

    Called by the ingester's document upsert each poll; consumed by
    emit_document_change_events, which diffs the two most recent captures
    per meeting (by url) to detect added/removed documents.

    Idempotent: skip if the most-recent snapshot has an identical url set
    — so a meeting only accrues a second snapshot when something actually
    changed, which is exactly when the emitter should fire.
    """
    docs_sorted = sorted(documents, key=lambda d: d.url)
    new_json = json.dumps(
        [{"label": d.label, "url": d.url, "file_type": d.file_type} for d in docs_sorted]
    )
    prior = (
        await db.execute(
            text("""
        SELECT documents FROM meeting_document_snapshots
        WHERE meeting_id = :m
        ORDER BY captured_at DESC LIMIT 1
    """),
            {"m": str(meeting_id)},
        )
    ).first()
    if prior:
        prior_docs = prior.documents
        prior_urls = sorted(
            d.get("url") for d in (prior_docs if isinstance(prior_docs, list) else [])
        )
        if prior_urls == [d.url for d in docs_sorted]:
            return
    await db.execute(
        text("""
        INSERT INTO meeting_document_snapshots (meeting_id, documents)
        VALUES (:m, CAST(:docs AS jsonb))
    """),
        {"m": str(meeting_id), "docs": new_json},
    )


async def discover_agendas(
    start: date,
    end: date,
    *,
    timeout: float = 60.0,
    attempts: int = 3,
) -> list[AgendaDiscovery]:
    """Fetch the calendar HTML for [start, end] and extract agenda links.

    ArkLeg's calendar page accepts an inclusive date range. We keep the
    range short (one week at a time) so the response stays small and a
    single failure doesn't lose much. Re-discovery is cheap and idempotent.
    """
    params = {
        "meetingStartDate": start.isoformat(),
        "meetingEndDate": end.isoformat(),
    }
    resp = await _get_with_retry(
        f"{_BASE_URL}{_CALENDAR_PATH}",
        params=params,
        timeout=timeout,
        attempts=attempts,
    )
    return _parse_calendar_html(resp.text)


async def download_pdf(
    url: str,
    *,
    timeout: float = 60.0,
    max_bytes: int = 5_000_000,
    attempts: int = 3,
) -> bytes:
    """Download a PDF from arkleg. Caps size so a misrouted HTML page
    doesn't pull a multi-MB payload into memory.
    """
    resp = await _get_with_retry(url, timeout=timeout, attempts=attempts)
    content = resp.content
    if len(content) > max_bytes:
        raise ValueError(f"PDF {url} exceeds {max_bytes}-byte cap ({len(content)} bytes)")
    return content


async def discover_video_links(
    day: date, *, timeout: float = 20.0, attempts: int = 2
) -> list[VideoLink]:
    """Fetch one day of the calendar and extract its SLIQ video links."""
    params = {"meetingStartDate": day.isoformat(), "meetingEndDate": day.isoformat()}
    resp = await _get_with_retry(
        f"{_BASE_URL}{_CALENDAR_PATH}", params=params, timeout=timeout, attempts=attempts
    )
    return _parse_video_links(resp.text)
