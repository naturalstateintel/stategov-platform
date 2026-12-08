"""The Docket collector run: boundaries, rosters, meetings, items, outcomes, video links.

    python -m legtrack_platform.docket.ingest                 # everything, once
    python -m legtrack_platform.docket.ingest --only council pc
    python -m legtrack_platform.docket.ingest --loop          # every DOCKET_INGEST_INTERVAL_HOURS

Each meeting is written in its own transaction, so one bad PDF does not stop
the run. Re-runs are cheap: a minutes PDF is only re-parsed (and re-OCRed)
when its bytes changed or the meeting has no stored outcomes yet, and an item
is only re-summarized when its posted text changed.

Nothing here invents a value. When a parser cannot read an outcome, the item
gets no outcome row and the API reports "Outcome not posted yet".
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import httpx
from sqlalchemy import delete, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..db import sessionmaker
from . import (
    boundaries,
    freshness,
    geo_spine,
    geocache,
    heartbeat,
    key_balance,
    ocr,
    participation,
    photos,
    polite,
    summarize,
)
from .adapters import thrillshare
from .collectors import apptegy, boardbook, citycorp, civicplus, pope, pope_journal, youtube
from .collectors.civicplus import ParsedItem, ParsedOutcome
from .geocode import GeocoderUnavailableError, geocode
from .models import (
    LocalAgendaItem,
    LocalBody,
    LocalBodyRegistry,
    LocalBodySource,
    LocalChangeLog,
    LocalJurisdiction,
    LocalJurisdictionRegistry,
    LocalMeeting,
    LocalMember,
    LocalOutcome,
    LocalRollCallVote,
    LocalSourceDocument,
)
from .parsing import (
    CHICAGO,
    drop_repeated_sentences,
    find_address,
    find_money,
    local_dt,
    name_key,
    squash,
    youtube_id,
)
from .registry import (
    CITY_PUBLISHER,
    CITYCORP_PUBLISHER,
    COUNTY_PUBLISHER,
    POPE_YT,
    SCHOOLS_PUBLISHER,
    body_entries,
    jurisdiction_entries,
)
from .store import (
    crawler_client,
    fetch,
    fetch_response,
    get_with_retry,
    served_from_cache,
    sha256,
    stable_html,
    upsert,
    upsert_source,
)

log = logging.getLogger("docket.ingest")

AGENDA_CENTER = "https://www.russellvillear.gov/AgendaCenter"
COUNCIL_CAT = 8
PC_CAT = 3
# The AgendaCenter page lists only the current year; earlier years (back to 2012)
# come from one POST per year. Past years are read once: a meeting already stored
# with its minutes is skipped, and each new past meeting waits a few seconds.
CITY_FROM_YEAR = int(os.environ.get("DOCKET_CITY_FROM_YEAR", "2025"))
CITY_BACKFILL_DELAY_SECONDS = float(os.environ.get("DOCKET_CITY_BACKFILL_DELAY_SECONDS", "3"))
COUNCIL_ROSTER = "https://www.russellvillearkansas.org/307/City-Council"
COUNCIL_MEMBERS = "https://www.russellvillearkansas.org/446/City-Council-Members"
PC_PAGE = "https://www.russellvillearkansas.org/214/Planning-Commission"
POPE_BASE = "https://www.popecountyar.gov"
POPE_ROSTER = f"{POPE_BASE}/justices-of-peace"
POPE_CALENDAR = f"{POPE_BASE}/calendar"
POPE_MEETINGS_AGENDAS = f"{POPE_BASE}/meetings-agendas"
POPE_FIRST_ID = 80
POPE_MISS_LIMIT = 25
# The site allows roughly 8 requests per IP before it refuses connections for
# hours (seen 2026-10-18), so a normal run reads the upcoming-meetings listing
# and only the entries it still needs. DOCKET_POPE_BACKFILL=1 walks every
# calendar id instead (about 100 requests), for a one-off history fill.
POPE_BACKFILL = os.environ.get("DOCKET_POPE_BACKFILL") == "1"
# Past meetings drop off the listing; recheck them this long for their video.
POPE_RECHECK_DAYS = 14
# The county site drops an IP that crawls fast (seen 2026-10-16 at 2 s per
# request), so every Pope request waits this long first.
POPE_DELAY_SECONDS = float(os.environ.get("DOCKET_POPE_DELAY_SECONDS", "10"))
# The polite layer sends one User-Agent to every site (docket/polite.py); there
# is no per-site override, so the county gets no extra headers.
POPE_HEADERS: dict[str, str] | None = None
# The county does not post minutes. The County Clerk provides the approved
# Journals of Proceedings, which we publish on stategov.io with a manifest
# (meeting date, kind, url, sha256). One request reads the manifest; a journal
# PDF is downloaded only when it is new or its checksum changed.
POPE_JOURNALS_MANIFEST = os.environ.get(
    "DOCKET_POPE_JOURNALS_MANIFEST",
    "https://stategov.io/docket/sources/pope-quorum-court/manifest.json",
)
# Optional mirror to download the PDFs from (a directory or URL prefix the
# file name is appended to). The stored source link stays the public url.
POPE_JOURNALS_FETCH_BASE = os.environ.get("DOCKET_POPE_JOURNALS_FETCH_BASE")
POPE_JOURNAL_PUBLISHER = "Pope County Clerk"
POPE_MEETING_TITLES = {
    "regular": "Quorum Court Meeting",
    "special": "Special Called Quorum Court Meeting",
    "organizational": "Organizational and Regular Quorum Court Meeting",
}
BOARDBOOK_ORG = f"{boardbook.BASE}/Public/Organization/2994"
CITY_SUFFIX = ", Russellville, AR"

# City Corporation (water and sewer). Board packets sit in a SharePoint folder
# shared by a guest link on the utility's site; the link sets a cookie that
# lets the folder API list and download the PDFs.
CITYCORP_ROSTER = "https://www.citycorporation.com/administration/"
CITYCORP_SP = "https://citycorp.sharepoint.com/bp"
CITYCORP_PACKETS = (
    f"{CITYCORP_SP}/_layouts/15/guestaccess.aspx"
    "?folderid=01c69b988b1a64704a3b838404bbe95d1&authkey=AUrVdkxGZlalgKUC7SXElVg"
)
CITYCORP_ROOT = "/bp/Shared Documents/Website/Board Packets"
# Earliest packet year read. 2025 covers the current board; older years are
# published back to 2017 if a deeper history is wanted.
CITYCORP_FROM_YEAR = int(os.environ.get("DOCKET_CITYCORP_FROM_YEAR", "2025"))
CITYCORP_DELAY_SECONDS = float(os.environ.get("DOCKET_CITYCORP_DELAY_SECONDS", "3"))
SP_JSON = {"Accept": "application/json;odata=nometadata"}

# School boards on Apptegy (Thrillshare), one step per board.
APPTEGY_STEPS = {
    "armorel": "armorel-school-board",
    "gosnell": "gosnell-school-board",
    "osceola": "osceola-school-board",
    "manila": "manila-school-board",
    "lakehamilton": "lake-hamilton-school-board",
}
# Earliest year read; folders and documents from before it are skipped.
APPTEGY_FROM_YEAR = int(os.environ.get("DOCKET_APPTEGY_FROM_YEAR", "2025"))
APPTEGY_DELAY_SECONDS = float(os.environ.get("DOCKET_APPTEGY_DELAY_SECONDS", "2"))

# Which body each collector step checks, for its freshness record.
STEP_BODY = {
    "council": "russellville-city-council",
    "pc": "russellville-planning-commission",
    "citycorp": "russellville-city-corporation",
    "pope": "pope-quorum-court",
    "schools": "rsd-school-board",
    "hot-springs-board": "hot-springs-board",
    "hot-springs-pc": "hot-springs-planning-commission",
    "garland-qc": "garland-quorum-court",
    "hssd": "hssd-school-board",
    "lrsd": "lrsd-school-board",
    "blytheville-council": "blytheville-city-council",
    "osceola-council": "osceola-city-council",
    **APPTEGY_STEPS,
    "little-rock-board": "little-rock-board",
    "pulaski-qc": "pulaski-quorum-court",
}
# "photos" re-checks our copies of approved member photos against their
# origins, each at most once a day (docket/photos.py).
STEPS = ["boundaries", *STEP_BODY, "photos", "summaries"]


@dataclass
class Doc:
    source: LocalSourceDocument
    content: bytes
    changed: bool
    text: str | None = None
    ocr_result: ocr.OcrResult | None = None


@dataclass
class Ctx:
    db: AsyncSession
    client: httpx.AsyncClient
    use_ocr: bool
    bodies: dict[str, LocalBody] = field(default_factory=dict)
    stats: dict[str, int] = field(default_factory=dict)
    # Set by get_doc when a document is new or its bytes changed.
    changed: bool = False
    # Plain sentences about anything a step could not check, for the body's record.
    notes: list[str] = field(default_factory=list)
    # Re-read outcomes from minutes we already hold (after a parser fix).
    reparse_outcomes: bool = False
    # Added to an address without a city before it is geocoded.
    city_suffix: str = CITY_SUFFIX
    # Documents stored for the first time, and the error that stopped the last
    # step (set by checked); the job queue records both for each check.
    new_docs: int = 0
    failure: BaseException | None = None

    def bump(self, key: str, n: int = 1) -> None:
        self.stats[key] = self.stats.get(key, 0) + n

    async def rollback(self) -> None:
        """Roll back, then reload the body rows: a rollback expires every loaded
        row, and the next step reading an expired body's id would fail."""
        await self.db.rollback()
        for body in self.bodies.values():
            await self.db.refresh(body)


# ---------------------------------------------------------------------------
# Registry rows
# ---------------------------------------------------------------------------


def _dump(model) -> dict | None:
    return None if model is None else model.model_dump(mode="json", exclude_none=True)


async def ensure_registry(db: AsyncSession) -> dict[str, LocalBody]:
    """Write the registry YAML files into the local_* tables.

    Idempotent: rows are matched by slug (sources by body and key) and only
    changed fields are written, so ids, and every follow that points at them,
    never change. Only enabled jurisdictions and bodies are written; a row
    already in the database whose YAML entry is now disabled is left as it
    is and logged. Source rows no longer in a body's YAML are deleted.

    The columns the app serves go in local_jurisdictions and local_bodies as
    before. The registry fields beyond them go in the shadow tables
    (local_jurisdiction_registry, local_body_registry, local_body_sources), so
    the served rows are rewritten only when a served value changes.
    """
    jurs: dict[str, LocalJurisdiction] = {}
    for file_name, f, j in jurisdiction_entries():
        row, _ = await upsert(
            db,
            LocalJurisdiction,
            {"slug": j.slug},
            {"level": j.level, "name": j.name, "geoid": j.geoid},
            audit=False,
        )
        jurs[j.slug] = row
        await upsert(
            db,
            LocalJurisdictionRegistry,
            {"jurisdiction_id": row.id},
            {
                "registry_file": file_name,
                "kind": j.kind,
                "county_fips": j.county_fips or (f.county.fips if f.county else None),
                "census_class": j.census_class,
                "public_contact": _dump(j.public_contact),
            },
            audit=False,
        )
    bodies: dict[str, LocalBody] = {}
    for file_name, _, b in body_entries():
        row, _ = await upsert(
            db,
            LocalBody,
            {"slug": b.slug},
            {
                "jurisdiction_id": jurs[b.jurisdiction].id,
                "level": b.level,
                "kind": b.kind,
                "name": b.name,
                "short_name": b.short_name,
                "website_url": b.website_url,
                "video_channel_url": b.video_channel_url,
                "seat_layer": b.seat_layer,
                "coverage": b.coverage.served(),
            },
            audit=False,
        )
        bodies[b.slug] = row
        await upsert(
            db,
            LocalBodyRegistry,
            {"body_id": row.id},
            {
                "registry_file": file_name,
                "tier": b.tier,
                "records_mode": b.records_mode,
                "coverage_state": b.coverage_state,
                "coverage_override": _dump(b.coverage_override),
                "cadence": b.cadence.stored() if b.cadence else None,
                "custodian": _dump(b.custodian),
                "seat_key": b.seat_key,
            },
            audit=False,
        )
        keep = set()
        for src in b.sources:
            keep.add(src.key)
            await upsert(
                db,
                LocalBodySource,
                {"body_id": row.id, "key": src.key},
                {
                    "roles": list(src.roles),
                    "platform": src.platform,
                    "adapter": src.adapter,
                    "url": src.url,
                    "config": src.config,
                    "collector": src.collector,
                    "enabled": src.enabled,
                    "registry_file": file_name,
                },
                audit=False,
            )
        stale = delete(LocalBodySource).where(LocalBodySource.body_id == row.id)
        if keep:
            stale = stale.where(LocalBodySource.key.not_in(keep))
        await db.execute(stale)
    left = (
        (await db.execute(select(LocalBody.slug).where(LocalBody.slug.not_in(list(bodies)))))
        .scalars()
        .all()
    )
    if left:
        log.warning(
            "docket registry: %d bodies in the database are not enabled in the registry"
            " and were left as they are: %s",
            len(left),
            ", ".join(sorted(left)),
        )
    await db.commit()
    return bodies


# ---------------------------------------------------------------------------
# Fetch helpers
# ---------------------------------------------------------------------------

# Posted documents: once unchanged for 30 days they are rechecked weekly, not
# every run. Rosters and listings are always asked for.
DOCUMENT_KINDS = frozenset({"agenda", "minutes", "agenda_packet", "rules"})


async def get_doc(
    ctx: Ctx,
    url: str,
    *,
    kind: str,
    title: str | None,
    publisher: str,
    published_at: datetime | None = None,
    pdf: bool = True,
    force_ocr: bool = False,
    headers: dict[str, str] | None = None,
    fetch_url: str | None = None,
    content: bytes | None = None,
    file_date: bool = True,
    read_text: Callable[[bytes], tuple[str | None, str | None]] | None = None,
    lane: str | None = None,
) -> Doc:
    """Fetch a source and store it. PDFs get a text layer (pdftotext, else OCR).

    ``fetch_url`` is where the bytes come from when that differs from the
    public link stored as the source (a SharePoint download behind a guest link).
    ``content`` skips the fetch when the caller already holds the bytes.
    ``file_date=False`` leaves the PDF's creation date out, for scans whose
    date says when the paper was scanned, not when the document was posted.
    ``read_text`` reads a document get_doc does not know how to (a Word file,
    or only the first pages of a long packet); it returns (text, method).

    Posted documents (agendas, minutes, packets, rules) are fetched as
    documents: the polite layer may answer from its copy when one has not
    changed in 30 days. Rosters are asked for every run. ``lane="backfill"``
    puts the request behind the run's normal ones.
    """
    old = (
        await ctx.db.execute(select(LocalSourceDocument).where(LocalSourceDocument.url == url))
    ).scalar_one_or_none()
    retrieved = True
    if content is None:
        mode = polite.DIGEST_RAW if pdf or read_text else polite.DIGEST_STABLE_HTML
        ext = polite.extensions(
            polite.DOCUMENT if kind in DOCUMENT_KINDS else polite.LISTING,
            digest=mode,
            sha256=old.sha256 if old else None,
            changed_at=old.changed_at if old else None,
            lane=lane,
        )
        resp = await fetch_response(ctx.client, fetch_url or url, headers, extensions=ext)
        content, ctype = resp.content, resp.headers.get("content-type", "")
        retrieved = not served_from_cache(resp)
    else:
        ctype = "application/pdf" if pdf else "text/html"
    digest = sha256(content if pdf or read_text else stable_html(content))
    changed = old is None or old.sha256 != digest
    if old is None:
        ctx.new_docs += 1
    text = None
    method = None
    result = None
    created = None
    if changed:
        ctx.changed = True
    if read_text is not None:
        if not changed and old.text:
            text, method = old.text, old.text_method
        else:
            text, method = await asyncio.to_thread(read_text, content)
    elif pdf:
        if file_date:
            created = ocr.pdf_created_at(content) if changed or not old.file_created_at else None
        if not changed and old.text and not force_ocr:
            text, method = old.text, old.text_method
        else:
            text = ocr.pdf_text(content)
            method = "pdf_text"
            if (force_ocr or not ocr.has_text_layer(text)) and ctx.use_ocr and ocr.ocr_available():
                result = await asyncio.to_thread(ocr.ocr_pdf, content)
                text, method = result.text, "ocr"
            elif not ocr.has_text_layer(text):
                text, method = None, None
    else:
        method = "html"
    src = await upsert_source(
        ctx.db,
        url=url,
        kind=kind,
        title=title,
        publisher=publisher,
        published_at=published_at,
        content=content,
        content_type=ctype.split(";")[0] or None,
        text=text,
        text_method=method,
        file_created_at=created,
        digest=digest,
        retrieved=retrieved,
    )
    return Doc(source=src, content=content, changed=changed, text=text, ocr_result=result)


async def geocode_location(
    ctx: Ctx, address: str | None, name: str | None, source_id, suffix: str | None = None
) -> dict | None:
    """``suffix`` completes an address that does not name the state (the city
    the body sits in); without one, ``ctx.city_suffix`` is used."""
    if not address:
        return None
    loc = {
        "name": name,
        "address": address,
        "lat": None,
        "lng": None,
        "geocoded": False,
        "source_id": str(source_id) if source_id else None,
    }
    query = (
        address if re.search(r"\bAR\b|Arkansas", address) else address + (suffix or ctx.city_suffix)
    )
    hit = await geocache.lookup(ctx.db, query)
    if hit is not None:
        ctx.bump("geocode_cache_hits")
        if hit.matched:
            loc.update(lat=round(hit.lat, 6), lng=round(hit.lng, 6), geocoded=True)
        return loc
    try:
        m = await geocode(ctx.client, query)
    except GeocoderUnavailableError:
        log.warning("geocoder unavailable; storing address without a pin")
        return loc
    ctx.bump("geocode_requests")
    await geocache.remember(ctx.db, query, m)
    if m is not None:
        loc.update(lat=round(m.lat, 6), lng=round(m.lng, 6), geocoded=True)
    return loc


async def video_from_link(ctx: Ctx, url: str, publisher: str) -> tuple[dict, uuid.UUID] | None:
    """Video object for a YouTube link the body published on its own agenda page."""
    vid = youtube_id(url)
    if not vid:
        return None
    watch = f"https://www.youtube.com/watch?v={vid}"
    title = None
    try:
        resp = await ctx.client.get(
            "https://www.youtube.com/oembed",
            params={"url": watch, "format": "json"},
            extensions=polite.extensions(polite.REFERENCE),
        )
        if resp.status_code == 200:
            title = resp.json().get("title")
    except (httpx.HTTPError, ValueError):
        pass
    if not title:
        return None
    src = await upsert_source(ctx.db, url=watch, kind="video", title=title, publisher=publisher)
    return _video(vid, watch, title, None), src.id


def _video(vid: str, url: str, title: str, published_at: datetime | None) -> dict:
    return {
        "provider": "youtube",
        "url": url,
        "video_id": vid,
        "title_as_posted": title,
        "published_at": published_at.isoformat() if published_at else None,
        "transcript_status": "none",
        "recap": None,
    }


TRANSCRIPT_KEYS = ("transcript_status", "recap", "pipeline")


def keep_transcript(old: dict | None, new: tuple[dict, uuid.UUID]) -> tuple[dict, uuid.UUID]:
    """A re-ingest of the same video keeps its transcript and recap (docket/video.py)."""
    video, source_id = new
    if old and old.get("video_id") == video.get("video_id"):
        video = {**video, **{k: old[k] for k in TRANSCRIPT_KEYS if k in old}}
    return video, source_id


# ---------------------------------------------------------------------------
# Generic writers
# ---------------------------------------------------------------------------


async def store_meeting(
    ctx: Ctx,
    body: LocalBody,
    *,
    external_key: str,
    title: str,
    meeting_date: date,
    start: time | None,
    status: str | None,
    location: dict | None,
    agenda_source_id,
    minutes_source_id,
    video: tuple[dict, uuid.UUID] | None,
) -> LocalMeeting:
    values = {
        "title_as_posted": title,
        "meeting_date": meeting_date,
        "starts_at": local_dt(meeting_date, start) if start else None,
        "time_known": start is not None,
        "status": status,
        "location": location,
        "agenda_source_id": agenda_source_id,
    }
    if minutes_source_id is not None:
        values["minutes_source_id"] = minutes_source_id
    if video is not None:
        values["video"], values["video_source_id"] = keep_transcript(
            await ctx.db.scalar(
                select(LocalMeeting.video).where(
                    LocalMeeting.body_id == body.id, LocalMeeting.external_key == external_key
                )
            ),
            video,
        )
    row, created = await upsert(
        ctx.db,
        LocalMeeting,
        {"body_id": body.id, "external_key": external_key},
        values,
        source_id=agenda_source_id or minutes_source_id,
    )
    ctx.bump("meetings_new" if created else "meetings_seen")
    return row


async def store_items(
    ctx: Ctx,
    meeting: LocalMeeting,
    items: list[ParsedItem],
    source_id,
    item_sources: dict[str, uuid.UUID] | None = None,
    suffix: str | None = None,
) -> dict[str, LocalAgendaItem]:
    """item_sources names a different source for some items (by item_key).
    suffix completes item addresses for the geocoder (see geocode_location)."""
    out: dict[str, LocalAgendaItem] = {}
    default_source = source_id
    for it in items:
        source_id = (item_sources or {}).get(it.item_key, default_source)
        text = squash(it.text) if it.text else None
        money = [
            {"amount_cents": m.amount_cents, "as_written": m.as_written, "context": m.context}
            for m in find_money(it.text or it.title)
        ]
        existing = (
            await ctx.db.execute(
                select(LocalAgendaItem).where(
                    LocalAgendaItem.meeting_id == meeting.id,
                    LocalAgendaItem.item_key == it.item_key,
                )
            )
        ).scalar_one_or_none()
        addr = find_address(it.text or it.title) if it.kind != "procedural" else None
        if existing is not None and existing.location and existing.location.get("address") == addr:
            location = existing.location
        else:
            location = await geocode_location(ctx, addr, None, source_id, suffix)
        row, created = await upsert(
            ctx.db,
            LocalAgendaItem,
            {"meeting_id": meeting.id, "item_key": it.item_key},
            {
                "ordinal": it.ordinal,
                "section": it.section,
                "number": it.number,
                "kind": it.kind,
                "title_as_posted": it.title,
                "text_as_posted": text,
                "sponsor_as_written": it.sponsor,
                "case_numbers": list(it.case_numbers or []),
                "money": money,
                "location": location,
                "source_id": source_id,
            },
            source_id=source_id,
        )
        ctx.bump("items_new" if created else "items_seen")
        out[it.item_key] = row
    # Items the agenda no longer lists are removed, with a change-log entry.
    stale = (
        (
            await ctx.db.execute(
                select(LocalAgendaItem).where(
                    LocalAgendaItem.meeting_id == meeting.id,
                    LocalAgendaItem.item_key.not_in(list(out) or [""]),
                )
            )
        )
        .scalars()
        .all()
    )
    for row in stale:
        ctx.db.add(
            LocalChangeLog(
                table_name="local_agenda_items",
                row_id=str(row.id),
                field="deleted",
                old_value={"item_key": row.item_key, "title_as_posted": row.title_as_posted},
                new_value=None,
                source_id=default_source,
            )
        )
        await ctx.db.delete(row)
        ctx.bump("items_removed")
    await ctx.db.flush()
    return out


async def members_by_key(db: AsyncSession, body: LocalBody) -> dict[str, LocalMember]:
    rows = (await db.execute(select(LocalMember).where(LocalMember.body_id == body.id))).scalars()
    return {m.name_key: m for m in rows}


DECISIVE_STATUSES = ("passed", "failed")


async def store_outcome(
    ctx: Ctx,
    item: LocalAgendaItem,
    oc: ParsedOutcome,
    *,
    source_kind: str,
    source_id,
    decided_on: date | None,
    members: dict[str, LocalMember],
) -> None:
    yes, no, abstain, absent = oc.yes, oc.no, oc.abstain, oc.absent
    if oc.roll and oc.vote_kind == "named" and yes is None and no is None:
        yes = sum(1 for _, p in oc.roll if p == "yes")
        no = sum(1 for _, p in oc.roll if p == "no")
    # Names are stored only for the vote that decided the item. A roll call on
    # a procedural motion (pull for discussion, table, a reading) is not a
    # member's position on the item; its text stays in as_written.
    roll = oc.roll if oc.status in DECISIVE_STATUSES else None
    vote_kind = "tally" if oc.vote_kind == "named" and not roll else oc.vote_kind
    await upsert(
        ctx.db,
        LocalOutcome,
        {"item_id": item.id},
        {
            "status": oc.status,
            "label": oc.label,
            "vote_kind": vote_kind,
            "yes": yes,
            "no": no,
            "abstain": abstain,
            "absent": absent,
            "decided_on": decided_on,
            "as_written": oc.as_written,
            "source_kind": source_kind,
            "source_id": source_id,
        },
        source_id=source_id,
    )
    await ctx.db.execute(delete(LocalRollCallVote).where(LocalRollCallVote.item_id == item.id))
    seen: set[str] = set()
    for name, position in roll or []:
        # A misread vote list can hand over a paragraph; the column holds a name.
        if name in seen or len(name) > 160:
            continue
        seen.add(name)
        m = members.get(name_key(name))
        ctx.db.add(
            LocalRollCallVote(
                item_id=item.id,
                member_id=m.id if m else None,
                name=name,
                position=position,
                source_id=source_id,
            )
        )
    ctx.bump("outcomes")
    await ctx.db.flush()


async def has_outcomes(db: AsyncSession, meeting: LocalMeeting) -> bool:
    n = await db.scalar(
        select(func.count())
        .select_from(LocalOutcome)
        .join(LocalAgendaItem, LocalAgendaItem.id == LocalOutcome.item_id)
        .where(LocalAgendaItem.meeting_id == meeting.id)
    )
    return bool(n)


async def store_members(
    ctx: Ctx,
    body: LocalBody,
    people: list[dict],
    source_id,
    *,
    retire_missing: bool = True,
) -> None:
    """people: [{full_name, role, seat_kind, seat_number, seat_label}], each with
    an optional source_id when it comes from a different page than the rest."""
    keys: list[str] = []
    for p in people:
        key = name_key(p["full_name"])
        if key in keys:
            key = squash(p["full_name"]).lower()[:64]
        keys.append(key)
        await upsert(
            ctx.db,
            LocalMember,
            {"body_id": body.id, "name_key": key},
            {**p, "active": True, "source_id": p.get("source_id") or source_id},
            source_id=p.get("source_id") or source_id,
        )
    if retire_missing and keys:
        for m in (
            await ctx.db.execute(
                select(LocalMember).where(
                    LocalMember.body_id == body.id, LocalMember.name_key.not_in(keys)
                )
            )
        ).scalars():
            m.active = False
    ctx.bump(f"members_{body.slug}", len(people))
    await ctx.db.flush()


def _status_from_title(title: str) -> str | None:
    return "cancelled" if re.search(r"\bcancel", title, re.I) else None


# ---------------------------------------------------------------------------
# City of Russellville (AgendaCenter)
# ---------------------------------------------------------------------------


async def store_council_roster(
    ctx: Ctx, body: LocalBody, roster_html: str, roster_sid, members_html: str, members_sid
) -> str | None:
    """Council members from the council page plus the mayor from the members
    page. The mayor presides and is listed with the council there, but does not
    count toward the council's seats. Returns the schedule line."""
    schedule, members = civicplus.parse_council_roster(roster_html)
    if not members:
        return schedule
    people = [
        {
            "full_name": m.full_name,
            "role": m.role,
            "seat_kind": m.seat_kind,
            "seat_number": m.seat_number,
            "seat_label": m.seat_label,
        }
        for m in members
    ]
    mayor = civicplus.parse_mayor(members_html)
    if mayor:
        people.append(
            {
                "full_name": mayor,
                "role": "Mayor",
                "seat_kind": "mayor",
                "seat_number": None,
                "seat_label": "Mayor",
                "source_id": members_sid,
            }
        )
    await store_members(ctx, body, people, roster_sid)
    body.seat_count = len(members)
    body.roster_source_id = roster_sid
    return schedule


async def run_council_roster(ctx: Ctx) -> None:
    body = ctx.bodies["russellville-city-council"]
    doc = await get_doc(
        ctx,
        COUNCIL_ROSTER,
        kind="roster",
        title="City Council",
        publisher=CITY_PUBLISHER,
        pdf=False,
    )
    page = await get_doc(
        ctx,
        COUNCIL_MEMBERS,
        kind="roster",
        title="City Council Members",
        publisher=CITY_PUBLISHER,
        pdf=False,
    )
    schedule = await store_council_roster(
        ctx,
        body,
        doc.content.decode("utf-8", "replace"),
        doc.source.id,
        page.content.decode("utf-8", "replace"),
        page.source.id,
    )
    if schedule:
        body.schedule_text = schedule
    await ctx.db.commit()

    async def facts() -> list[dict]:
        rules = await get_doc(
            ctx,
            participation.COUNCIL_RULES,
            kind="rules",
            title=participation.COUNCIL_RULES_TITLE,
            publisher=CITY_PUBLISHER,
        )
        return participation.council_rules(rules.text or "") + participation.council_page(
            page.content.decode("utf-8", "replace"), COUNCIL_MEMBERS
        )

    await refresh_participation(ctx, body, facts)


async def refresh_participation(ctx: Ctx, body: LocalBody, facts) -> None:
    """Replace a body's how-to-take-part facts. If a source cannot be fetched,
    the facts already stored stay as they are."""
    try:
        found = await facts()
    except (httpx.HTTPError, OSError) as exc:
        await ctx.rollback()
        log.warning("%s: participation sources unavailable (%s)", body.slug, type(exc).__name__)
        ctx.bump("errors")
        ctx.notes.append("The page with the public comment rules could not be read.")
        return
    body.participation = found
    await ctx.db.commit()


async def agenda_center_rows(
    ctx: Ctx, cat: int, base: str = AGENDA_CENTER, from_year: int = CITY_FROM_YEAR
) -> list[civicplus.AgendaRow]:
    """One CivicPlus AgendaCenter category: this year's page plus one POST per past year.

    Some CivicPlus sites (Hot Springs, Garland County) answer the year POST with
    400 unless it comes with the fields and header their own page script sends.
    """
    content, _ = await fetch(ctx.client, base)
    rows = civicplus.parse_agenda_center(content.decode("utf-8", "replace"), cat, base)
    current = max((r.meeting_date.year for r in rows), default=datetime.now(CHICAGO).year)
    for year in range(from_year, current):
        await asyncio.sleep(CITY_BACKFILL_DELAY_SECONDS)
        resp = await ctx.client.post(
            f"{base}/UpdateCategoryList",
            data={
                "year": year,
                "catID": cat,
                "startDate": "",
                "endDate": "",
                "term": "",
                "prevVersionScreen": "false",
            },
            headers={"X-Requested-With": "XMLHttpRequest"},
            extensions=polite.extensions(lane="backfill"),
        )
        resp.raise_for_status()
        rows += civicplus.parse_agenda_center(resp.text, cat, base)
    return rows


async def stored_with_minutes(ctx: Ctx, body: LocalBody) -> set[str]:
    return set(
        (
            await ctx.db.execute(
                select(LocalMeeting.external_key).where(
                    LocalMeeting.body_id == body.id,
                    LocalMeeting.minutes_source_id.is_not(None),
                )
            )
        ).scalars()
    )


async def run_city_body(ctx: Ctx, slug: str) -> None:
    body = ctx.bodies[slug]
    is_council = slug == "russellville-city-council"
    rows = await agenda_center_rows(ctx, COUNCIL_CAT if is_council else PC_CAT)
    log.info("%s: %d AgendaCenter rows", slug, len(rows))
    latest_pc_minutes: tuple[date, str, uuid.UUID] | None = None
    current = max((r.meeting_date.year for r in rows), default=0)
    done = await stored_with_minutes(ctx, body)
    for row in rows:
        past = row.meeting_date.year < current
        if past and row.file_key in done and not ctx.reparse_outcomes:
            continue
        try:
            if past:
                await asyncio.sleep(CITY_BACKFILL_DELAY_SECONDS)
            agenda = await get_doc(
                ctx,
                row.agenda_url,
                kind="agenda",
                title=row.agenda_title,
                publisher=CITY_PUBLISHER,
                published_at=row.posted_at,
            )
            parsed = (civicplus.parse_council_agenda if is_council else civicplus.parse_pc_agenda)(
                agenda.text or ""
            )
            minutes = None
            if row.minutes_url:
                minutes = await get_doc(
                    ctx,
                    row.minutes_url,
                    kind="minutes",
                    title=f"{body.short_name} Minutes {row.meeting_date:%B} {row.meeting_date.day}, {row.meeting_date.year}",
                    publisher=CITY_PUBLISHER,
                )
            video = (
                await video_from_link(ctx, row.media_url, CITY_PUBLISHER) if row.media_url else None
            )
            status = _status_from_title(row.agenda_title) or (
                "held" if (minutes or video) else None
            )
            loc = await geocode_location(ctx, parsed.location_text, None, agenda.source.id)
            meeting = await store_meeting(
                ctx,
                body,
                external_key=row.file_key,
                title=row.agenda_title,
                meeting_date=row.meeting_date,
                start=parsed.start_time,
                status=status,
                location=loc,
                agenda_source_id=agenda.source.id,
                minutes_source_id=minutes.source.id if minutes else None,
                video=video,
            )
            items = await store_items(ctx, meeting, parsed.items, agenda.source.id)
            if minutes is not None:
                if not is_council and minutes.text:
                    present, absent, _ = civicplus.parse_pc_minutes(minutes.text)
                    if present and (
                        latest_pc_minutes is None or row.meeting_date > latest_pc_minutes[0]
                    ):
                        latest_pc_minutes = (row.meeting_date, minutes.text, minutes.source.id)
                if (
                    ctx.reparse_outcomes
                    or minutes.changed
                    or not await has_outcomes(ctx.db, meeting)
                ):
                    await apply_city_minutes(
                        ctx, body, is_council, minutes, parsed.items, items, row.meeting_date
                    )
            await ctx.db.commit()
        except Exception:
            await ctx.rollback()
            log.exception("%s %s failed", slug, row.file_key)
            ctx.bump("errors")
    if latest_pc_minutes is not None:
        present, absent, _ = civicplus.parse_pc_minutes(latest_pc_minutes[1])
        await store_members(
            ctx,
            body,
            [
                {
                    "full_name": n,
                    "role": r or "Commissioner",
                    "seat_kind": "at_large",
                    "seat_number": None,
                    "seat_label": "At large",
                }
                for n, r in present + absent
            ],
            latest_pc_minutes[2],
        )
        body.seat_count = len(present) + len(absent)
        body.roster_source_id = latest_pc_minutes[2]
        await ctx.db.commit()
    if not is_council:

        async def facts() -> list[dict]:
            page = await get_doc(
                ctx,
                PC_PAGE,
                kind="roster",
                title="Planning Commission",
                publisher=CITY_PUBLISHER,
                pdf=False,
            )
            return participation.pc_page(page.content.decode("utf-8", "replace"), PC_PAGE)

        await refresh_participation(ctx, body, facts)


async def apply_city_minutes(
    ctx: Ctx,
    body: LocalBody,
    is_council: bool,
    minutes: Doc,
    parsed_items: list[ParsedItem],
    rows: dict[str, LocalAgendaItem],
    meeting_date: date,
) -> None:
    if is_council:
        result = minutes.ocr_result
        if result is None:
            if not (ctx.use_ocr and ocr.ocr_available()):
                log.info("council minutes need OCR; skipped (%s)", minutes.source.url)
                return
            result = await asyncio.to_thread(ocr.ocr_pdf, minutes.content)
            await upsert_source(
                ctx.db, url=minutes.source.url, kind="minutes", text=result.text, text_method="ocr"
            )
        blocks = civicplus.parse_council_minutes(result.lines, result.pages)
    else:
        if not minutes.text:
            return
        _, _, blocks = civicplus.parse_pc_minutes(minutes.text)
    matched = civicplus.match_blocks(parsed_items, blocks)
    members = await members_by_key(ctx.db, body)
    for key, block in matched.items():
        if block.outcome is None or key not in rows:
            continue
        await store_outcome(
            ctx,
            rows[key],
            block.outcome,
            source_kind="minutes",
            source_id=minutes.source.id,
            decided_on=meeting_date,
            members=members,
        )


# ---------------------------------------------------------------------------
# Pope County Quorum Court
# ---------------------------------------------------------------------------


async def run_pope(ctx: Ctx) -> None:
    body = ctx.bodies["pope-quorum-court"]
    # The journals come from stategov.io, not the county, so they load even
    # when the county site refuses us.
    await run_pope_journals(ctx, body)
    try:
        await run_pope_county(ctx, body)
    except httpx.HTTPError as exc:
        await ctx.rollback()
        log.warning("Pope county site check stopped: %s", type(exc).__name__)
        ctx.bump("errors")
        ctx.notes.append(f"{check_note(exc)} Upcoming meetings and agendas were not checked.")
    await relink_roll_calls(ctx, body)


async def read_source_bytes(ctx: Ctx, url: str) -> bytes:
    """Bytes from an http(s) URL, a file:// URL or a local path (tests, mirrors)."""
    if url.startswith(("http://", "https://")):
        content, _ = await fetch(ctx.client, url)
        return content
    path = unquote(urlparse(url).path) if url.startswith("file://") else url
    return await asyncio.to_thread(Path(path).read_bytes)


async def run_pope_journals(ctx: Ctx, body: LocalBody) -> None:
    try:
        manifest = json.loads(await read_source_bytes(ctx, POPE_JOURNALS_MANIFEST))
    except (httpx.HTTPError, OSError, ValueError) as exc:
        log.warning("Pope journals manifest unavailable: %s", exc)
        ctx.bump("errors")
        ctx.notes.append("The list of Journals of Proceedings could not be read.")
        return
    entries = [e for e in manifest.get("journals", []) if not e.get("superseded_by")]
    for entry in sorted(entries, key=lambda e: e["meeting_date"]):
        try:
            await store_pope_journal(ctx, body, entry)
            await ctx.db.commit()
        except Exception:
            await ctx.rollback()
            log.exception("pope journal %s failed", entry.get("url"))
            ctx.bump("errors")
            ctx.notes.append(f"The journal for {entry.get('meeting_date')} could not be read.")


async def store_pope_journal(ctx: Ctx, body: LocalBody, entry: dict) -> None:
    url = entry["url"]
    meeting_date = date.fromisoformat(entry["meeting_date"])
    kind = entry.get("meeting_kind") or "regular"
    old_src = (
        await ctx.db.execute(select(LocalSourceDocument).where(LocalSourceDocument.url == url))
    ).scalar_one_or_none()
    if old_src is not None and old_src.sha256 == entry["sha256"] and not ctx.reparse_outcomes:
        held = (
            await ctx.db.execute(
                select(LocalMeeting).where(
                    LocalMeeting.body_id == body.id, LocalMeeting.minutes_source_id == old_src.id
                )
            )
        ).scalar_one_or_none()
        if held is not None and await has_outcomes(ctx.db, held):
            ctx.bump("journals_unchanged")
            return
    fetch_url = url
    if POPE_JOURNALS_FETCH_BASE:
        fetch_url = POPE_JOURNALS_FETCH_BASE.rstrip("/") + "/" + url.rsplit("/", 1)[-1]
    content = await read_source_bytes(ctx, fetch_url)
    if sha256(content) != entry["sha256"]:
        log.warning("pope journal %s does not match its manifest checksum; skipped", url)
        ctx.bump("errors")
        ctx.notes.append(
            f"The journal for {meeting_date.isoformat()} did not match its published checksum,"
            " so it was not read."
        )
        return
    received = entry.get("received_on")
    doc = await get_doc(
        ctx,
        url,
        kind="minutes",
        title=(
            f"Journal of Proceedings, {POPE_MEETING_TITLES.get(kind, 'Quorum Court Meeting')},"
            f" {meeting_date.strftime('%B')} {meeting_date.day}, {meeting_date.year}"
        ),
        publisher=entry.get("provided_by") or POPE_JOURNAL_PUBLISHER,
        published_at=(
            datetime.combine(date.fromisoformat(received), time(12), tzinfo=CHICAGO)
            if received
            else None
        ),
        content=content,
        file_date=False,
    )
    if not doc.text:
        log.info("pope journal %s needs OCR; skipped", url)
        ctx.notes.append("A scanned journal could not be read because OCR is not available.")
        ctx.bump("errors")
        return
    members = await members_by_key(ctx.db, body)
    roster = [m.full_name for m in members.values() if m.active]
    parsed = pope_journal.parse_journal(doc.text, roster)
    if parsed.meeting_date != meeting_date:
        log.warning(
            "pope journal %s reads as %s, manifest says %s; skipped",
            url,
            parsed.meeting_date,
            meeting_date,
        )
        ctx.bump("errors")
        ctx.notes.append(
            f"The journal listed for {meeting_date.isoformat()} carries a different date,"
            " so it was not read."
        )
        return
    for note in parsed.notes:
        log.info("pope journal %s: %s", meeting_date, note)

    meeting = await pope_meeting_for(ctx, body, meeting_date, kind, doc.source.id)
    start = parsed.start_time
    if meeting is not None and start is None and meeting.starts_at and meeting.time_known:
        start = meeting.starts_at.astimezone(CHICAGO).time()
    meeting = await store_meeting(
        ctx,
        body,
        external_key=(meeting.external_key if meeting else pope_journal_key(meeting_date, kind)),
        title=(meeting.title_as_posted if meeting else POPE_MEETING_TITLES.get(kind, kind)),
        meeting_date=meeting_date,
        start=start,
        status="held",
        location=meeting.location if meeting else None,
        agenda_source_id=meeting.agenda_source_id if meeting else None,
        minutes_source_id=doc.source.id,
        video=None,
    )
    rows = await store_items(ctx, meeting, [j.item for j in parsed.items], doc.source.id)
    for j in parsed.items:
        row = rows[j.item.item_key]
        if j.outcome is None:
            # A re-read that no longer finds a result removes the old one.
            await ctx.db.execute(
                delete(LocalRollCallVote).where(LocalRollCallVote.item_id == row.id)
            )
            await ctx.db.execute(delete(LocalOutcome).where(LocalOutcome.item_id == row.id))
            continue
        await store_outcome(
            ctx,
            row,
            j.outcome,
            source_kind="minutes",
            source_id=doc.source.id,
            decided_on=meeting_date,
            members=members,
        )
        # Before the roster first loads every name is unmatched; relink fixes those.
        for name, _ in j.outcome.roll if members else []:
            if name_key(name) not in members:
                ctx.bump("roll_names_unmatched")
                log.info(
                    "pope journal %s item %s: %s is not on the current roster",
                    meeting_date,
                    j.item.item_key,
                    name,
                )
    ctx.bump("journals_read")


def pope_journal_key(d: date, kind: str) -> str:
    return f"journal:{d.isoformat()}" + ("" if kind == "regular" else f":{kind}")


def _pope_kind(title: str) -> str:
    if re.search(r"special", title or "", re.I):
        return "special"
    if re.search(r"organizational", title or "", re.I):
        return "organizational"
    return "regular"


async def pope_meeting_for(
    ctx: Ctx, body: LocalBody, d: date, kind: str, minutes_source_id
) -> LocalMeeting | None:
    """The stored meeting a journal belongs to: the one already holding it, else
    the county-listed meeting of the same date and kind."""
    rows = (
        (
            await ctx.db.execute(
                select(LocalMeeting).where(
                    LocalMeeting.body_id == body.id, LocalMeeting.meeting_date == d
                )
            )
        )
        .scalars()
        .all()
    )
    for m in rows:
        if m.minutes_source_id == minutes_source_id:
            return m
    for m in rows:
        if m.status != "cancelled" and (
            m.external_key == pope_journal_key(d, kind) or _pope_kind(m.title_as_posted) == kind
        ):
            return m
    return None


async def run_pope_county(ctx: Ctx, body: LocalBody) -> None:
    roster = await get_doc(
        ctx,
        POPE_ROSTER,
        kind="roster",
        title="Justices of the Peace",
        publisher=COUNTY_PUBLISHER,
        pdf=False,
        headers=POPE_HEADERS,
    )
    jps = pope.parse_jp_roster(roster.content.decode("utf-8", "replace"))
    if jps:
        await store_members(
            ctx,
            body,
            [
                {
                    "full_name": j.full_name,
                    "role": j.role or "Justice of the Peace",
                    "seat_kind": "jp_district",
                    "seat_number": j.district,
                    "seat_label": f"District {j.district}",
                }
                for j in jps
            ],
            roster.source.id,
        )
        body.seat_count = len(jps)
        body.roster_source_id = roster.source.id
    await ctx.db.commit()

    videos: list[youtube.FeedVideo] = []
    try:
        content, _ = await fetch(ctx.client, youtube.feed_url(POPE_YT))
        videos = youtube.parse_feed(content)
    except httpx.HTTPError:
        log.warning("Pope YouTube feed unavailable")

    if POPE_BACKFILL:
        await walk_pope_calendar(ctx, body, videos)
        return
    await asyncio.sleep(POPE_DELAY_SECONDS)
    content, _ = await fetch(ctx.client, POPE_CALENDAR, headers=POPE_HEADERS)
    listed = pope.parse_calendar_listing(content.decode("utf-8", "replace"))
    for cid in await pope_ids_to_read(ctx, body, listed):
        url = f"{POPE_BASE}/calendar-view?id={cid}"
        await asyncio.sleep(POPE_DELAY_SECONDS)
        resp = await get_with_retry(ctx.client, url, headers=POPE_HEADERS)
        if resp.status_code != 200:
            continue
        entry = pope.parse_calendar_entry(resp.text, cid, POPE_BASE)
        if entry is not None:
            await store_pope_meeting(ctx, body, entry, url, resp.text, videos)
    # The listing drops a meeting once it has passed. The meetings page keeps
    # the current agenda by hand, so it catches a meeting we never saw listed.
    await asyncio.sleep(POPE_DELAY_SECONDS)
    content, _ = await fetch(ctx.client, POPE_MEETINGS_AGENDAS, headers=POPE_HEADERS)
    html = content.decode("utf-8", "replace")
    for post in pope.parse_meetings_agendas(html, POPE_BASE):
        if await pope_post_is_new(ctx, body, post):
            await store_pope_meeting(
                ctx, body, post, POPE_MEETINGS_AGENDAS, html, videos, key=pope_post_key(post)
            )


def pope_post_key(post: pope.PopeAgendaPost | pope.PopeCalendarEntry) -> str:
    kind = _pope_kind(post.title)
    return f"agenda:{post.meeting_date.isoformat()}" + ("" if kind == "regular" else f":{kind}")


async def pope_post_is_new(ctx: Ctx, body: LocalBody, post: pope.PopeAgendaPost) -> bool:
    """Whether a meetings-page post needs storing. A calendar entry or journal
    already holding that meeting is the better record, so the post is skipped.
    A row stored from the page is read again for POPE_RECHECK_DAYS until its
    recording attaches, the same as a calendar entry."""
    kind = _pope_kind(post.title)
    key = pope_post_key(post)
    rows = (
        (
            await ctx.db.execute(
                select(LocalMeeting).where(
                    LocalMeeting.body_id == body.id, LocalMeeting.meeting_date == post.meeting_date
                )
            )
        )
        .scalars()
        .all()
    )
    today = datetime.now(CHICAGO).date()
    for m in rows:
        if m.external_key == key:
            return m.video is None and 0 <= (today - post.meeting_date).days <= POPE_RECHECK_DAYS
        if m.status != "cancelled" and (
            m.external_key == pope_journal_key(post.meeting_date, kind)
            or _pope_kind(m.title_as_posted) == kind
        ):
            return False
    return True


async def pope_ids_to_read(ctx: Ctx, body: LocalBody, listed: list[int]) -> list[int]:
    """Which calendar entries a normal run reads, to stay inside the site's budget.

    A listed meeting is read until its agenda items are stored. A stored
    meeting from the last POPE_RECHECK_DAYS without a video is read again so
    the recording can attach after it leaves the listing.
    """
    rows = (
        await ctx.db.execute(
            select(
                LocalMeeting.external_key,
                LocalMeeting.meeting_date,
                LocalMeeting.video,
                func.count(LocalAgendaItem.id),
            )
            .outerjoin(LocalAgendaItem, LocalAgendaItem.meeting_id == LocalMeeting.id)
            .where(LocalMeeting.body_id == body.id)
            .group_by(LocalMeeting.id)
        )
    ).all()
    stored = {k: (d, v, n) for k, d, v, n in rows}
    today = datetime.now(CHICAGO).date()
    ids = [c for c in listed if str(c) not in stored or stored[str(c)][2] == 0]
    for k, (d, v, _) in sorted(stored.items(), key=lambda kv: kv[1][0]):
        recent = 0 <= (today - d).days <= POPE_RECHECK_DAYS
        if k.isdigit() and recent and not v and int(k) not in ids:
            ids.append(int(k))
    return ids


async def walk_pope_calendar(ctx: Ctx, body: LocalBody, videos) -> None:
    """Read every calendar id from the last known one (backfill only)."""
    known = [
        int(k)
        for k in (
            await ctx.db.execute(
                select(LocalMeeting.external_key).where(LocalMeeting.body_id == body.id)
            )
        ).scalars()
        if k.isdigit()
    ]
    cid = max(POPE_FIRST_ID, max(known) - 40) if known else POPE_FIRST_ID
    highest_hit = cid
    while cid - highest_hit <= POPE_MISS_LIMIT:
        url = f"{POPE_BASE}/calendar-view?id={cid}"
        await asyncio.sleep(POPE_DELAY_SECONDS)
        try:
            resp = await get_with_retry(
                ctx.client,
                url,
                headers=POPE_HEADERS,
                extensions=polite.extensions(lane="backfill"),
            )
            html = resp.text if resp.status_code == 200 else ""
        except httpx.TransportError as exc:
            # The county site refuses connections when crawled too fast. Stop
            # rather than read refusals as "no more meetings".
            log.warning(
                "Pope site unreachable at id %s (%s); stopping crawl", cid, type(exc).__name__
            )
            ctx.bump("errors")
            ctx.notes.append(
                "The county website refused the connection, so its meeting calendar"
                " was not checked."
            )
            break
        if "Pope County Arkansas" in html and "<title>" in html and "Page Not Found" not in html:
            highest_hit = cid
            entry = pope.parse_calendar_entry(html, cid, POPE_BASE)
            if entry is not None:
                await store_pope_meeting(ctx, body, entry, url, html, videos)
        cid += 1


async def store_pope_meeting(
    ctx,
    body,
    entry: pope.PopeCalendarEntry | pope.PopeAgendaPost,
    url: str,
    html: str,
    videos,
    *,
    key: str | None = None,
) -> None:
    """Store one meeting from a calendar entry (keyed by its calendar id) or a
    meetings-page post (keyed by ``key``)."""
    key = key or str(entry.calendar_id)
    try:
        page = await upsert_source(
            ctx.db,
            url=url,
            kind="agenda",
            title=entry.title,
            publisher=COUNTY_PUBLISHER,
            content=html.encode(),
            content_type="text/html",
            text_method="html",
        )
        agenda_doc = None
        parsed = None
        for a_url in entry.agenda_urls:
            await asyncio.sleep(POPE_DELAY_SECONDS)
            doc = await get_doc(
                ctx,
                a_url,
                kind="agenda",
                title=f"{entry.title} agenda",
                publisher=COUNTY_PUBLISHER,
                headers=POPE_HEADERS,
            )
            if doc.text:
                p = pope.parse_pope_agenda(doc.text)
                if p.items:
                    agenda_doc, parsed = doc, p
                    break
        match = youtube.match_video(videos, entry.meeting_date, "Quorum Court Meeting", "Committee")
        video = None
        if match:
            vsrc = await upsert_source(
                ctx.db,
                url=match.url,
                kind="video",
                title=match.title,
                publisher=COUNTY_PUBLISHER,
                published_at=match.published_at,
            )
            video = (_video(match.video_id, match.url, match.title, match.published_at), vsrc.id)
        start = entry.start_time or (parsed.start_time if parsed else None)
        # A meeting first stored from its journal or the meetings page takes the
        # calendar id, so the sources share one row.
        journal_meeting = (
            await ctx.db.execute(
                select(LocalMeeting).where(
                    LocalMeeting.body_id == body.id,
                    LocalMeeting.external_key.in_(
                        [
                            pope_journal_key(entry.meeting_date, _pope_kind(entry.title)),
                            pope_post_key(entry),
                        ]
                    ),
                )
            )
        ).scalar_one_or_none()
        if journal_meeting is not None:
            journal_meeting.external_key = key
            await ctx.db.flush()
        stored = (
            await ctx.db.execute(
                select(LocalMeeting).where(
                    LocalMeeting.body_id == body.id,
                    LocalMeeting.external_key == key,
                )
            )
        ).scalar_one_or_none()
        has_journal = stored is not None and stored.minutes_source_id is not None
        status = _status_from_title(entry.title) or ("held" if video or has_journal else None)
        meeting = await store_meeting(
            ctx,
            body,
            external_key=key,
            title=entry.title,
            meeting_date=entry.meeting_date,
            start=start,
            status=status,
            location=None,
            agenda_source_id=(agenda_doc.source.id if agenda_doc else page.id),
            minutes_source_id=None,
            video=video,
        )
        # Once the journal is in, its items are the record of the meeting.
        if parsed is not None and not has_journal:
            await store_items(ctx, meeting, parsed.items, agenda_doc.source.id)
        await ctx.db.commit()
    except Exception:
        await ctx.rollback()
        log.exception("pope %s failed", key)
        ctx.bump("errors")


# ---------------------------------------------------------------------------
# Russellville School District (BoardBook)
# ---------------------------------------------------------------------------


async def run_schools(ctx: Ctx) -> None:
    body = ctx.bodies["rsd-school-board"]
    content, _ = await fetch(ctx.client, BOARDBOOK_ORG)
    meetings = boardbook.parse_org_page(content.decode("utf-8", "replace"))
    log.info("BoardBook: %d meetings", len(meetings))
    latest: tuple[date, list, uuid.UUID] | None = None
    for m in meetings:
        try:
            agenda_doc = parsed = None
            if m.agenda_url:
                agenda_doc = await get_doc(
                    ctx,
                    m.agenda_url,
                    kind="agenda",
                    title=f"{m.title} agenda",
                    publisher=SCHOOLS_PUBLISHER,
                    pdf=False,
                )
                parsed = boardbook.parse_agenda_page(agenda_doc.content.decode("utf-8", "replace"))
            minutes_doc = minutes = None
            if m.minutes_url:
                page, _ = await fetch(ctx.client, m.minutes_url, role=polite.DOCUMENT)
                pdf_url = boardbook.minutes_pdf_url(page.decode("utf-8", "replace"))
                if pdf_url:
                    minutes_doc = await get_doc(
                        ctx,
                        pdf_url,
                        kind="minutes",
                        title=f"{m.title} minutes",
                        publisher=SCHOOLS_PUBLISHER,
                    )
                    if minutes_doc.text:
                        minutes = boardbook.parse_board_minutes(minutes_doc.text)
            items = (
                parsed.items
                if parsed and parsed.items
                else (boardbook.minutes_items_as_agenda(minutes) if minutes else [])
            )
            item_src = (
                agenda_doc.source.id
                if (parsed and parsed.items)
                else (minutes_doc.source.id if minutes_doc else None)
            )
            video = (
                await video_from_link(ctx, m.stream_url, SCHOOLS_PUBLISHER)
                if m.stream_url
                else None
            )
            loc = None
            if m.location:
                loc = await geocode_location(
                    ctx,
                    m.location.get("address"),
                    m.location.get("name"),
                    agenda_doc.source.id if agenda_doc else None,
                )
            status = _status_from_title(m.title) or ("held" if (minutes_doc or video) else None)
            meeting = await store_meeting(
                ctx,
                body,
                external_key=m.meeting_id,
                title=m.title,
                meeting_date=m.meeting_date,
                start=m.start_time,
                status=status,
                location=loc,
                agenda_source_id=agenda_doc.source.id if agenda_doc else None,
                minutes_source_id=minutes_doc.source.id if minutes_doc else None,
                video=video,
            )
            rows = await store_items(ctx, meeting, items, item_src) if items else {}
            if minutes is not None:
                if minutes.attendance and (latest is None or m.meeting_date > latest[0]):
                    latest = (m.meeting_date, minutes.attendance, minutes_doc.source.id)
                if (
                    ctx.reparse_outcomes
                    or minutes_doc.changed
                    or not await has_outcomes(ctx.db, meeting)
                ):
                    members = await members_by_key(ctx.db, body)
                    for key, oc in boardbook.match_board_items(items, minutes).items():
                        if key in rows:
                            await store_outcome(
                                ctx,
                                rows[key],
                                oc,
                                source_kind="minutes",
                                source_id=minutes_doc.source.id,
                                decided_on=m.meeting_date,
                                members=members,
                            )
            await ctx.db.commit()
        except Exception:
            await ctx.rollback()
            log.exception("boardbook %s failed", m.meeting_id)
            ctx.bump("errors")
    if latest is not None:
        await store_members(
            ctx,
            body,
            [
                {
                    "full_name": n,
                    "role": None,
                    "seat_kind": None,
                    "seat_number": None,
                    "seat_label": None,
                }
                for n, _ in latest[1]
            ],
            latest[2],
        )
        body.seat_count = len(latest[1])
        body.roster_source_id = latest[2]
        await ctx.db.commit()
        await relink_roll_calls(ctx, body)

    async def facts() -> list[dict]:
        doc = await get_doc(
            ctx,
            participation.SCHOOL_COMMENT,
            kind="rules",
            title=participation.SCHOOL_COMMENT_TITLE,
            publisher=SCHOOLS_PUBLISHER,
        )
        return participation.school_comment(doc.text or "")

    await refresh_participation(ctx, body, facts)


# ---------------------------------------------------------------------------
# City Corporation (water and sewer)
# ---------------------------------------------------------------------------


@dataclass
class _CcMeeting:
    # Source ids are kept as values: a rollback expires the ORM rows.
    agenda: citycorp.CcAgenda | None = None
    agenda_sid: uuid.UUID | None = None
    memos: dict[str, str] = field(default_factory=dict)
    minutes: citycorp.CcMinutes | None = None
    minutes_sid: uuid.UUID | None = None
    minutes_changed: bool = False


def citycorp_key(d: date, t: time | None) -> str:
    # Two meetings can share a day (a 3:00 workshop and the 4:00 meeting).
    return f"{d.isoformat()}T{t:%H:%M}" if t else d.isoformat()


async def citycorp_files(ctx: Ctx) -> list[citycorp.PacketFile]:
    """Packet PDFs from CITYCORP_FROM_YEAR on, oldest first."""
    await asyncio.sleep(CITYCORP_DELAY_SECONDS)
    resp = await get_with_retry(ctx.client, CITYCORP_PACKETS)
    resp.raise_for_status()

    async def listing(path: str) -> tuple[list[citycorp.PacketFile], list[str]]:
        await asyncio.sleep(CITYCORP_DELAY_SECONDS)
        api = f"{CITYCORP_SP}/_api/web/GetFolderByServerRelativeUrl('{_sp_path(path)}')"
        content, _ = await fetch(ctx.client, f"{api}?$expand=Files,Folders", SP_JSON)
        return citycorp.parse_folder(json.loads(content))

    _, years = await listing(CITYCORP_ROOT)
    out: list[citycorp.PacketFile] = []
    todo = [y for y in years if re.search(r"/(\d{4})$", y) and int(y[-4:]) >= CITYCORP_FROM_YEAR]
    while todo:
        files, sub = await listing(todo.pop(0))
        out += files
        todo += sub
    return sorted(out, key=lambda f: f.created or datetime.min.replace(tzinfo=UTC))


def _sp_path(path: str) -> str:
    return quote(path.replace("'", "''"), safe="/")


def citycorp_public_url(f: citycorp.PacketFile) -> str:
    """The guest link to the packet folder, with the file's path as the anchor
    so each packet is its own source. The file itself needs the guest cookie."""
    return f"{CITYCORP_PACKETS}#{quote(f.path, safe='/')}"


def citycorp_title(f: citycorp.PacketFile) -> str:
    year = re.search(r"/Board Packets/(\d{4})/", f.path)
    name = re.sub(r"\.pdf$", "", f.name, flags=re.I)
    return f"{name} ({year.group(1)})" if year and year.group(1) not in name else name


async def citycorp_packet(ctx: Ctx, f: citycorp.PacketFile) -> Doc | None:
    """The packet's stored text when the file has not changed since we read
    it, else a fresh download."""
    url = citycorp_public_url(f)
    old = (
        await ctx.db.execute(select(LocalSourceDocument).where(LocalSourceDocument.url == url))
    ).scalar_one_or_none()
    if old is not None and old.text and f.modified and old.retrieved_at >= f.modified:
        return Doc(source=old, content=b"", changed=False, text=old.text)
    await asyncio.sleep(CITYCORP_DELAY_SECONDS)
    doc = await get_doc(
        ctx,
        url,
        kind="agenda_packet",
        title=citycorp_title(f),
        publisher=CITYCORP_PUBLISHER,
        published_at=f.created,
        fetch_url=f"{CITYCORP_SP}/_api/web/GetFileByServerRelativeUrl('{_sp_path(f.path)}')/$value",
    )
    await ctx.db.commit()
    return doc


async def run_citycorp(ctx: Ctx) -> None:
    body = ctx.bodies["russellville-city-corporation"]
    roster = await get_doc(
        ctx,
        CITYCORP_ROSTER,
        kind="roster",
        title="City Corporation Administration",
        publisher=CITYCORP_PUBLISHER,
        pdf=False,
    )
    html = roster.content.decode("utf-8", "replace")
    directors = citycorp.parse_board_roster(html)
    if directors:
        # The page says the board "is an appointed commission of the City of Russellville".
        appointed = "appointed commission" in html
        await store_members(
            ctx,
            body,
            [
                {
                    "full_name": name,
                    "role": role,
                    "seat_kind": "at_large",
                    "seat_number": None,
                    "seat_label": "Director",
                    "selection": "appointed" if appointed else None,
                }
                for name, role in directors
            ],
            roster.source.id,
        )
        body.seat_count = len(directors)
        body.roster_source_id = roster.source.id
    await ctx.db.commit()

    meetings: dict[str, _CcMeeting] = {}
    for f in await citycorp_files(ctx):
        try:
            doc = await citycorp_packet(ctx, f)
        except httpx.HTTPError:
            await ctx.rollback()
            log.exception("City Corporation packet %s failed", f.path)
            ctx.bump("errors")
            continue
        if doc is None or not doc.text:
            continue
        agenda = citycorp.parse_packet_agenda(doc.text)
        if agenda is not None:
            m = meetings.setdefault(
                citycorp_key(agenda.meeting_date, agenda.start_time), _CcMeeting()
            )
            m.agenda, m.agenda_sid = agenda, doc.source.id
            m.memos = citycorp.parse_item_memos(doc.text)
        for mins in citycorp.parse_packet_minutes(doc.text):
            m = meetings.setdefault(citycorp_key(mins.meeting_date, mins.start_time), _CcMeeting())
            # A later packet sometimes reprints the same minutes; the first one stands.
            if m.minutes is None:
                m.minutes, m.minutes_sid, m.minutes_changed = mins, doc.source.id, doc.changed
    log.info("City Corporation: %d meetings in packets", len(meetings))
    members = await members_by_key(ctx.db, body)
    for key, m in sorted(meetings.items()):
        try:
            await store_citycorp_meeting(ctx, body, key, m, members)
            await ctx.db.commit()
        except Exception:
            await ctx.rollback()
            log.exception("City Corporation meeting %s failed", key)
            ctx.bump("errors")
            members = await members_by_key(ctx.db, body)


async def store_citycorp_meeting(
    ctx: Ctx, body: LocalBody, key: str, m: _CcMeeting, members: dict[str, LocalMember]
) -> None:
    a, mins = m.agenda, m.minutes
    meeting_date = a.meeting_date if a else mins.meeting_date
    start = a.start_time if a else mins.start_time
    first_sid = m.agenda_sid or m.minutes_sid
    if a and a.location_address:
        loc = await geocode_location(ctx, a.location_address, a.location_name, first_sid)
    else:
        name = (a.location_name if a else None) or (mins.location_text if mins else None)
        loc = (
            {"name": name, "address": None, "lat": None, "lng": None, "geocoded": False}
            | {"source_id": str(first_sid)}
            if name
            else None
        )
    meeting = await store_meeting(
        ctx,
        body,
        external_key=key,
        title=a.title if a else "City Corporation Board of Directors Meeting",
        meeting_date=meeting_date,
        start=start,
        status="held" if mins else None,
        location=loc,
        agenda_source_id=m.agenda_sid,
        minutes_source_id=m.minutes_sid,
        video=None,
    )
    agenda_items = [
        replace(it, text=m.memos.get(it.number or "", it.text)) for it in (a.items if a else [])
    ]
    matched: dict[str, str] = {}
    extra: list[ParsedItem] = []
    if mins:
        matched = citycorp.match_minutes(agenda_items, mins.items) if a else {}
        # Decisions the agenda did not list (taken under "Other New Business"),
        # or every minutes item when no agenda was posted.
        extra = [
            replace(it, ordinal=len(agenda_items) + n + 1)
            for n, it in enumerate(
                x for x in mins.items if x.item_key not in matched and (x.kind == "action" or not a)
            )
        ]
    rows = await store_items(
        ctx,
        meeting,
        agenda_items + extra,
        m.agenda_sid,
        item_sources={it.item_key: m.minutes_sid for it in extra},
    )
    if mins is None:
        return
    if not (ctx.reparse_outcomes or m.minutes_changed or not await has_outcomes(ctx.db, meeting)):
        return
    for mkey, oc in mins.outcomes.items():
        row = rows.get(matched.get(mkey, mkey))
        if row is None:
            continue
        await store_outcome(
            ctx,
            row,
            oc,
            source_kind="minutes",
            source_id=m.minutes_sid,
            decided_on=mins.meeting_date,
            members=members,
        )


# ---------------------------------------------------------------------------
# School boards on Apptegy (Thrillshare)
# ---------------------------------------------------------------------------


async def apptegy_files(
    ctx: Ctx, board: apptegy.Board, roots: tuple[int, ...]
) -> list[apptegy.ApFile]:
    """PDFs under the board's folders, skipping years before APPTEGY_FROM_YEAR."""
    return await thrillshare.walk(
        ctx.client,
        board.section,
        roots,
        from_year=APPTEGY_FROM_YEAR,
        skip=board.skip,
        delay=APPTEGY_DELAY_SECONDS,
    )


async def apptegy_doc(ctx: Ctx, board: apptegy.Board, f: apptegy.ApFile, kind: str) -> Doc:
    """The stored text when we already read this file, else a fresh download.
    Each upload gets its own URL, so a stored URL is the same file."""
    old = (
        await ctx.db.execute(select(LocalSourceDocument).where(LocalSourceDocument.url == f.url))
    ).scalar_one_or_none()
    if old is not None and old.text:
        return Doc(source=old, content=b"", changed=False, text=old.text)
    await asyncio.sleep(APPTEGY_DELAY_SECONDS)
    # Most of these are scans, whose PDF date says when the paper was scanned.
    doc = await get_doc(
        ctx, f.url, kind=kind, title=f.name, publisher=board.publisher, file_date=False
    )
    await ctx.db.commit()
    return doc


async def run_apptegy(ctx: Ctx, slug: str) -> None:
    board = apptegy.BOARDS[slug]
    body = ctx.bodies[slug]
    names: list[str] = []
    roster = None
    if board.roster_url:
        try:
            roster = await get_doc(
                ctx,
                board.roster_url,
                kind="roster",
                title=f"{body.name} members",
                publisher=board.publisher,
                pdf=False,
            )
        except httpx.HTTPError as exc:
            # The district page can refuse us while the document API still answers;
            # the board then keeps the members read on an earlier run.
            await ctx.rollback()
            log.warning("%s: roster unavailable (%s)", slug, check_note(exc))
            ctx.bump("errors")
            ctx.notes.append("The board member page could not be read.")
            names = [m.full_name for m in (await members_by_key(ctx.db, body)).values()]
    if roster is not None:
        people = apptegy.parse_roster(apptegy.page_text(roster.content.decode("utf-8", "replace")))
        if people:
            # Seats are published only when the roster gives every member's zone.
            zoned = body.seat_layer is not None and all(p.zone for p in people)
            await store_members(
                ctx,
                body,
                [
                    {
                        "full_name": p.full_name,
                        "role": p.role,
                        "seat_kind": body.seat_layer if zoned else None,
                        "seat_number": p.zone if zoned else None,
                        "seat_label": f"Zone {p.zone}" if zoned else None,
                    }
                    for p in people
                ],
                roster.source.id,
            )
            body.seat_count = len(people)
            body.roster_source_id = roster.source.id
            names = [p.full_name for p in people]
        await ctx.db.commit()

    earliest = date(APPTEGY_FROM_YEAR, 1, 1)
    # Source ids by parsed document; ids are kept as values because a
    # rollback expires the ORM rows.
    sids: dict[int, tuple[uuid.UUID, bool]] = {}
    agendas: list[apptegy.ApAgenda] = []
    minutes: list[apptegy.ApMinutes] = []
    for kind, roots in (("agenda", board.agenda_folders), ("minutes", board.minutes_folders)):
        for f in await apptegy_files(ctx, board, roots):
            try:
                doc = await apptegy_doc(ctx, board, f, kind)
            except Exception:
                await ctx.rollback()
                log.exception("%s: %s %s failed", slug, kind, f.name)
                ctx.bump("errors")
                continue
            if not doc.text:
                continue
            on = apptegy.name_date(f.name)
            if kind == "agenda":
                parsed = apptegy.parse_agenda(doc.text, on)
            else:
                parsed = apptegy.parse_minutes(doc.text, names, on)
            if parsed is None or parsed.meeting_date < earliest:
                continue
            sids[id(parsed)] = (doc.source.id, doc.changed)
            (agendas if kind == "agenda" else minutes).append(parsed)

    pairs = apptegy.pair_meetings(agendas, minutes)
    per_day: dict[date, int] = {}
    for a, m in pairs:
        d = (a or m).meeting_date
        per_day[d] = per_day.get(d, 0) + 1
    log.info(
        "%s: %d meetings from %d agendas, %d minutes", slug, len(pairs), len(agendas), len(minutes)
    )
    members = await members_by_key(ctx.db, body)
    for a, m in pairs:
        key = apptegy.meeting_key(a, m, per_day[(a or m).meeting_date])
        try:
            await store_apptegy_meeting(ctx, body, key, a, m, sids, members)
            await ctx.db.commit()
        except Exception:
            await ctx.rollback()
            log.exception("%s meeting %s failed", slug, key)
            ctx.bump("errors")
            members = await members_by_key(ctx.db, body)
    await relink_roll_calls(ctx, body)


async def store_apptegy_meeting(
    ctx: Ctx,
    body: LocalBody,
    key: str,
    a: apptegy.ApAgenda | None,
    mins: apptegy.ApMinutes | None,
    sids: dict[int, tuple[uuid.UUID, bool]],
    members: dict[str, LocalMember],
) -> None:
    agenda_sid = sids[id(a)][0] if a else None
    minutes_sid, minutes_changed = sids[id(mins)] if mins else (None, False)
    # The minutes often name the kind of meeting when the agenda does not.
    title = a.title if a else mins.title
    if mins and title == "Board Meeting":
        title = mins.title
    meeting = await store_meeting(
        ctx,
        body,
        external_key=key,
        title=title,
        meeting_date=(a or mins).meeting_date,
        start=(a.start_time if a else None) or (mins.start_time if mins else None),
        status="held" if mins else None,
        location=None,
        agenda_source_id=agenda_sid,
        minutes_source_id=minutes_sid,
        video=None,
    )
    agenda_items = list(a.items) if a else []
    matched: dict[str, str] = {}
    extra: list[ParsedItem] = []
    if mins:
        matched = citycorp.match_minutes(agenda_items, mins.items) if a else {}
        # Decisions the agenda did not list, or every motion when no agenda
        # was posted.
        extra = [
            replace(it, ordinal=len(agenda_items) + n + 1)
            for n, it in enumerate(
                x for x in mins.items if x.item_key not in matched and (x.kind == "action" or not a)
            )
        ]
    rows = await store_items(
        ctx,
        meeting,
        agenda_items + extra,
        agenda_sid,
        item_sources={it.item_key: minutes_sid for it in extra},
    )
    if mins is None:
        return
    if not (ctx.reparse_outcomes or minutes_changed or not await has_outcomes(ctx.db, meeting)):
        return
    for mkey, oc in mins.outcomes.items():
        row = rows.get(matched.get(mkey, mkey))
        if row is None:
            continue
        await store_outcome(
            ctx,
            row,
            oc,
            source_kind="minutes",
            source_id=minutes_sid,
            decided_on=mins.meeting_date,
            members=members,
        )


async def relink_roll_calls(ctx: Ctx, body: LocalBody) -> None:
    """Attach member ids to roll-call rows written before the roster was known."""
    members = await members_by_key(ctx.db, body)
    rows = (
        await ctx.db.execute(
            select(LocalRollCallVote)
            .join(LocalAgendaItem, LocalAgendaItem.id == LocalRollCallVote.item_id)
            .join(LocalMeeting, LocalMeeting.id == LocalAgendaItem.meeting_id)
            .where(LocalMeeting.body_id == body.id, LocalRollCallVote.member_id.is_(None))
        )
    ).scalars()
    for r in rows:
        m = members.get(name_key(r.name))
        if m:
            r.member_id = m.id
    await ctx.db.commit()


# ---------------------------------------------------------------------------
# Plain-language summaries
# ---------------------------------------------------------------------------


def needs_rewrite(r: LocalAgendaItem) -> bool:
    """Never written, last attempt failed (empty sha), the posted text changed,
    a rewrite repeats a known misspelling in the source, a rewritten title is
    over the word limit, or a long posted title has not had its short-title try
    (an as_posted row with no model)."""
    return (
        r.plain_method is None
        or not r.plain_input_sha
        or r.plain_source_sha != summarize.source_sha(r.title_as_posted, r.text_as_posted)
        or (
            r.plain_method == "ai_from_source"
            and (
                summarize.repeats_source_typo(f"{r.plain_title} {r.plain_summary or ''}")
                or summarize.is_long_title(r.plain_title or "")
                or summarize.title_rule_problems(r.plain_title or "", r.title_as_posted)
            )
        )
        or (
            r.plain_method in ("as_posted", "derived")
            and r.plain_model is None
            and r.kind != "procedural"
            and summarize.is_long_title(r.title_as_posted)
        )
    )


# Items are summarized 50 at a time with a commit after each batch, so a crash
# or a deploy mid-run keeps the work already paid for.
SUMMARY_BATCH = 50
# Clean meetings re-read per run (oldest check first), so a stricter rule still
# reaches every stored item within days without reading all of them each run.
SUMMARY_RECHECK_MEETINGS = int(os.environ.get("DOCKET_SUMMARY_RECHECK_MEETINGS", "25"))
# The lane is chosen by when an item reached us, not by its meeting date. Items
# of recent and upcoming meetings, and items of older meetings that entered our
# database (or whose posted text changed) in the last SUMMARY_BACKFILL_DAYS,
# use the production key: Pope journals, records-fed batches and late minutes
# arrive for meetings that are months old. Items that have sat in the database
# longer than that, and every item of a --backfill or --rewrite-titles run, use
# the backfill key.
SUMMARY_BACKFILL_DAYS = int(os.environ.get("DOCKET_SUMMARY_BACKFILL_DAYS", "45"))
# At most this many backfill items per run, after the production lane.
SUMMARY_BACKFILL_LIMIT = int(os.environ.get("DOCKET_SUMMARY_BACKFILL_LIMIT", "200"))
# At most this many production items of older meetings per run (late arrivals),
# after the recent ones, so a bulk load that forgot --backfill cannot drain the
# production key in one run.
SUMMARY_LATE_LIMIT = int(os.environ.get("DOCKET_SUMMARY_LATE_LIMIT", "200"))
# An item whose last call failed waits this long before it is tried again.
SUMMARY_RETRY_HOURS = float(os.environ.get("DOCKET_SUMMARY_RETRY_HOURS", "20"))


def _old_lane_sql(cutoff: date, arrived_cutoff: datetime):
    """SQL for items the backfill lane takes on a normal run: an older meeting
    and an item that has been in the database longer than the window. (An old
    item whose posted text changed is production; that needs the hash, so it
    is decided in Python. This filter only decides what is skipped.)"""
    return (LocalMeeting.meeting_date < cutoff) & (LocalAgendaItem.created_at < arrived_cutoff)


async def summary_rows(ctx: Ctx, everything: bool, no_key: frozenset[str] = frozenset()) -> list:
    """(item, body_id, meeting_date, created_at) for every item of the meetings
    this run reads: meetings with a dirty item, plus the clean meetings checked
    longest ago. Whole meetings are read so the repeat check and derived titles
    see the same neighbours they always did.

    ``no_key`` names lanes whose key is empty. A dirty item of such a lane that
    a run has already looked at is not a reason to read its meeting: nothing can
    change for it until the key is set, and the filter goes away the run after
    it is. Such meetings still take their turn in the rotating recheck."""
    q = (
        select(
            LocalAgendaItem,
            LocalMeeting.body_id,
            LocalMeeting.meeting_date,
            LocalAgendaItem.created_at,
        )
        .join(LocalMeeting, LocalMeeting.id == LocalAgendaItem.meeting_id)
        .order_by(LocalMeeting.meeting_date.desc(), LocalAgendaItem.ordinal)
    )
    if not everything:
        # An item is parked while its lane has no key and a run has already
        # looked at it (plain_checked_at is set; a change to its posted text
        # clears it): nothing can change for it until the key is set.
        parked = false()
        if no_key:
            now = datetime.now(UTC)
            old = _old_lane_sql(
                datetime.now(CHICAGO).date() - timedelta(days=SUMMARY_BACKFILL_DAYS),
                now - timedelta(days=SUMMARY_BACKFILL_DAYS),
            )
            lanes = []
            if "backfill" in no_key:
                lanes.append(old)
            if "production" in no_key:
                lanes.append(~old)
            parked = LocalAgendaItem.plain_checked_at.is_not(None) & or_(*lanes)
        dirty = (
            select(LocalAgendaItem.meeting_id)
            .join(LocalMeeting, LocalMeeting.id == LocalAgendaItem.meeting_id)
            .where(LocalAgendaItem.plain_dirty & ~parked)
            .distinct()
        )
        # Meetings with nothing to do now (clean, or only parked items) take
        # turns in the rotating recheck, oldest check first.
        oldest = (
            select(LocalAgendaItem.meeting_id)
            .join(LocalMeeting, LocalMeeting.id == LocalAgendaItem.meeting_id)
            .group_by(LocalAgendaItem.meeting_id)
            .having(func.bool_and(LocalAgendaItem.plain_dirty.is_(False) | parked))
            .order_by(
                func.min(
                    func.coalesce(
                        LocalAgendaItem.plain_checked_at, datetime(1970, 1, 1, tzinfo=UTC)
                    )
                ),
                LocalAgendaItem.meeting_id,
            )
            .limit(SUMMARY_RECHECK_MEETINGS)
        )
        ids = set((await ctx.db.execute(dirty)).scalars()) | set(
            (await ctx.db.execute(oldest)).scalars()
        )
        if not ids:
            return []
        q = q.where(LocalAgendaItem.meeting_id.in_(ids))
    return list((await ctx.db.execute(q)).all())


async def run_summaries(
    ctx: Ctx,
    limit: int | None = None,
    rewrite_titles: bool = False,
    recheck_all: bool = False,
    backfill: bool = False,
) -> None:
    """Plain titles and summaries for changed items.

    Reads only meetings with a changed (dirty) item plus a rotating sample of
    clean ones (``recheck_all`` reads every item). The production key writes
    items of recent and upcoming meetings, and items of older meetings that
    reached our database, or whose posted text changed, in the last
    SUMMARY_BACKFILL_DAYS (late arrivals, at most SUMMARY_LATE_LIMIT a run).
    The backfill key writes older items that have sat in the database longer,
    and every item of a ``backfill`` run (a bulk history load) or a
    ``rewrite_titles`` run (rewrite even unchanged items, after a change to the
    title rules). A lane whose key is empty, or whose key OpenRouter refuses,
    makes no calls: its items keep their posted titles, and an AI title written
    from posted text that has since changed is withdrawn.
    """
    settings = get_settings()
    model = settings.docket_summary_model
    verify_model = settings.docket_verify_model
    names = {b.id: b.name for b in ctx.bodies.values()}
    all_backfill = rewrite_titles or backfill
    keys = {lane: settings.docket_key(lane) for lane in ("production", "backfill")}
    no_key = frozenset(lane for lane, k in keys.items() if not k)
    if all_backfill:
        no_key = frozenset(("production", "backfill")) if "backfill" in no_key else frozenset()
    loaded = await summary_rows(ctx, everything=rewrite_titles or recheck_all, no_key=no_key)
    rows = [(r, body_id) for r, body_id, _, _ in loaded]
    meeting_day = {r.id: d for r, _, d, _ in loaded}
    arrived = {r.id: c for r, _, _, c in loaded}
    ctx.bump("plain_items_read", len(rows))
    # Plain text is frozen once written: it is rewritten only when the posted
    # title or text changes, or when the last attempt failed (empty sha). A new
    # model or prompt never replaces a title that passed its checks.
    for r, _ in rows:
        if r.plain_source_sha is None and r.plain_method and r.plain_input_sha:
            # Written before plain_source_sha existed; the ingest is idempotent,
            # so the posted text it was written from is the text we hold now.
            r.plain_source_sha = summarize.source_sha(r.title_as_posted, r.text_as_posted)
    now = datetime.now(UTC)
    retry_after = now - timedelta(hours=SUMMARY_RETRY_HOURS)

    def waiting(r: LocalAgendaItem) -> bool:
        """The last call for this item failed a short while ago (a failed call
        stores an empty sha; an item parked for a missing key has none)."""
        return (
            r.plain_method is not None
            and r.plain_input_sha == ""
            and r.plain_checked_at is not None
            and r.plain_checked_at > retry_after
        )

    todo = [
        (r, names.get(body_id, ""))
        for r, body_id in rows
        if (needs_rewrite(r) and not waiting(r))
        or (rewrite_titles and not summarize.is_thin(r.kind, r.title_as_posted, r.text_as_posted))
    ]
    # Cached rewrites are re-checked whenever they are read, so a stricter
    # check also withdraws text that was written before it existed.
    todo_ids = {r.id for r, _ in todo}
    for r, body_id in rows:
        if r.id in todo_ids or r.plain_method != "ai_from_source":
            continue
        source = summarize.source_text(r.title_as_posted, r.text_as_posted)
        bad = summarize.problems(
            f"{r.plain_title}. {r.plain_summary or ''}", source, names.get(body_id, "")
        )
        if bad:
            log.info("withdrawing cached summary for %s (%s)", r.id, "; ".join(bad[:3]))
            r.plain_title, r.plain_summary = r.title_as_posted, None
            r.plain_method, r.plain_model = "as_posted", None
            r.plain_generated_at = datetime.now(CHICAGO)
            ctx.bump("plain_withdrawn")

    cutoff = datetime.now(CHICAGO).date() - timedelta(days=SUMMARY_BACKFILL_DAYS)
    arrived_cutoff = now - timedelta(days=SUMMARY_BACKFILL_DAYS)

    def late(r: LocalAgendaItem) -> bool:
        """An item of an older meeting."""
        day = meeting_day.get(r.id)
        return day is not None and day < cutoff

    def lane_of(r: LocalAgendaItem) -> str:
        if all_backfill:
            return "backfill"
        if not late(r):
            return "production"
        came = arrived.get(r.id)
        if came is not None and came >= arrived_cutoff:
            return "production"  # reached us recently (a journal, a records batch)
        changed = r.plain_source_sha is not None and r.plain_source_sha != summarize.source_sha(
            r.title_as_posted, r.text_as_posted
        )
        return "production" if changed else "backfill"

    lanes = {
        "production": [t for t in todo if lane_of(t[0]) == "production"],
        "backfill": [t for t in todo if lane_of(t[0]) == "backfill"],
    }
    # Per-run limits bound what a key spends. A lane with no key spends
    # nothing, so all of its items are parked at once rather than a slice a run.
    if keys["production"]:
        # Recent meetings first, then at most SUMMARY_LATE_LIMIT late arrivals.
        fresh = [t for t in lanes["production"] if not late(t[0])]
        lanes["production"] = (
            fresh + [t for t in lanes["production"] if late(t[0])][:SUMMARY_LATE_LIMIT]
        )
        if limit:
            lanes["production"] = lanes["production"][:limit]
    if keys["backfill"]:
        lanes["backfill"] = lanes["backfill"][: limit or SUMMARY_BACKFILL_LIMIT]
    sem = asyncio.Semaphore(4)
    attempted: set[uuid.UUID] = set()

    def apply(r: LocalAgendaItem, p: summarize.PlainText) -> None:
        attempted.add(r.id)
        same_source = r.plain_source_sha == summarize.source_sha(
            r.title_as_posted, r.text_as_posted
        )
        if not p.input_sha and r.plain_method == "ai_from_source" and same_source:
            # The call failed; keep the checked text we already have.
            ctx.bump("plain_kept")
            return
        r.plain_source_sha = (
            summarize.source_sha(r.title_as_posted, r.text_as_posted) if p.input_sha else None
        )
        r.plain_title = p.title
        r.plain_summary = p.summary
        r.plain_method = p.method
        r.plain_model = p.model
        r.plain_input_sha = p.input_sha
        r.plain_generated_at = datetime.now(CHICAGO)
        ctx.bump(f"plain_{p.method}")

    async def batches(lane: str, key: str, work: list) -> None:
        """Rewrite ``work`` with ``key``, committing every SUMMARY_BATCH items."""

        async def one(r: LocalAgendaItem, body_name: str, avoid: frozenset[str] = frozenset()):
            async with sem:
                return r, await summarize.rewrite(
                    ctx.client,
                    api_key=key,
                    model=model,
                    kind=r.kind,
                    title=r.title_as_posted,
                    text=r.text_as_posted,
                    body_name=body_name,
                    verify_model=verify_model,
                    avoid=avoid,
                )

        with summarize.guarded(summarize.KeyGuard(lane=lane)) as guard:
            for i in range(0, len(work), SUMMARY_BATCH):
                if guard.dead:
                    break
                for r, p in await asyncio.gather(*(one(*t) for t in work[i : i + SUMMARY_BATCH])):
                    apply(r, p)
                await ctx.db.commit()
                ctx.bump("plain_batches")
        if guard.dead:
            ctx.bump(f"plain_{lane}_key_refused")
            ctx.bump("plain_calls_skipped", guard.skipped)
            ctx.notes.append(f"The {lane} summary key was refused; items keep posted titles.")

    parked: set[uuid.UUID] = set()
    for lane, work in lanes.items():
        if not work:
            continue
        if not keys[lane]:
            # Thin items never reach the model, so they need no key.
            thin = [
                t
                for t in work
                if summarize.is_thin(t[0].kind, t[0].title_as_posted, t[0].text_as_posted)
            ]
            if thin:
                await batches(lane, "", thin)
            waiting_for_key = len(work) - len(thin)
            parked.update(t[0].id for t in work if t[0].id not in attempted)
            if waiting_for_key:
                log.warning(
                    "no %s summary key set; %d items keep their posted titles",
                    lane,
                    waiting_for_key,
                )
                ctx.bump(f"plain_{lane}_no_key", waiting_for_key)
            continue
        await batches(lane, keys[lane], work)

    # No two items at one meeting may share a plain title. Each repeat after the
    # first is rewritten once, told the titles already taken; a rewrite that
    # still repeats one keeps its posted title.
    by_meeting: dict[uuid.UUID, list[tuple[LocalAgendaItem, uuid.UUID]]] = {}
    for r, body_id in rows:
        by_meeting.setdefault(r.meeting_id, []).append((r, body_id))
    redo: dict[str, list] = {"production": [], "backfill": []}
    for items in by_meeting.values():
        seen: set[str] = set()
        for r, body_id in items:
            if r.plain_method != "ai_from_source" or not r.plain_title:
                continue
            key = summarize.title_key(r.plain_title)
            if key in seen:
                taken = frozenset(
                    o.plain_title
                    for o, _ in items
                    if o is not r and o.plain_title and o.kind != "procedural"
                )
                redo[lane_of(r)].append((r, names.get(body_id, ""), taken))
            seen.add(key)
    ctx.bump("plain_repeats", sum(len(v) for v in redo.values()))
    for lane, work in redo.items():
        if work and keys[lane]:
            await batches(lane, keys[lane], work)
    # An AI title is shown only while it matches the posted text it was written
    # from. An item that was not rewritten this run (its lane has no key, or it
    # is past a per-run limit) falls back to its posted title until it is.
    for r, _ in todo:
        if r.id in attempted or r.plain_method != "ai_from_source":
            continue
        if r.plain_source_sha != summarize.source_sha(r.title_as_posted, r.text_as_posted):
            log.info("withdrawing summary of changed posted text for %s", r.id)
            r.plain_title, r.plain_summary = r.title_as_posted, None
            r.plain_method, r.plain_model = "as_posted", None
            r.plain_generated_at = datetime.now(CHICAGO)
            ctx.bump("plain_withdrawn_stale")
    derive_titles(rows)
    # An item is clean once its plain text is final. An item still waiting (a
    # failed call, or no key) stays dirty; a failed one is tried again after
    # SUMMARY_RETRY_HOURS, and one parked for a missing key is not read again
    # until its key is set (or its meeting's turn in the rotating recheck).
    for r, _ in rows:
        if not needs_rewrite(r):
            r.plain_dirty = False
            r.plain_checked_at = now
        elif r.id in attempted or r.id in parked:
            r.plain_checked_at = now
    await ctx.db.commit()


def derive_titles(rows) -> None:
    """Titles written by fixed rules from the posted text, for items with no AI
    title (plain_method "derived"; title_as_posted is kept)."""
    tidy_posted_titles(rows)
    name_public_hearings(rows)
    name_no_reports(rows)


def tidy_posted_titles(rows) -> None:
    for r, _ in rows:
        if r.kind == "procedural" or r.plain_method not in (None, "as_posted", "derived"):
            continue
        posted = drop_repeated_sentences(r.title_as_posted)
        amounts = tuple(x["as_written"] for x in (r.money or []) if x.get("as_written"))
        tidy = summarize.tidy_posted(posted, r.kind, amounts)
        derived = tidy != r.title_as_posted
        r.plain_title, r.plain_summary = tidy, None
        # plain_model is left alone: on a long posted title it records the
        # short-title try, so the next run does not try again.
        r.plain_method = "derived" if derived else "as_posted"


def name_public_hearings(rows) -> None:
    """A council agenda posts "Public Hearing" as its own numbered item with the
    matter it is about as the next sub-item ("1. Public Hearing", "1a. Ordinance
    Vacating ..."). The plain title names that matter; title_as_posted is kept."""
    by_meeting: dict[uuid.UUID, list[LocalAgendaItem]] = {}
    for r, _ in rows:
        by_meeting.setdefault(r.meeting_id, []).append(r)
    for items in by_meeting.values():
        items.sort(key=lambda r: r.ordinal)
        for i, r in enumerate(items):
            if (
                r.kind != "public_hearing"
                or summarize.title_key(r.title_as_posted) != "public hearing"
            ):
                continue
            child = next(
                (
                    c
                    for c in items[i + 1 :]
                    if r.number
                    and c.number
                    and c.number.startswith(r.number)
                    and c.number[len(r.number) :].isalpha()
                ),
                None,
            )
            if child is None:
                title = "Public hearing (the agenda does not say on what)"
            else:
                shown = (
                    child.plain_title
                    if child.plain_method in ("ai_from_source", "derived") and child.plain_title
                    else drop_repeated_sentences(child.title_as_posted)
                )
                # A matter too long to name in a title keeps the posted title;
                # the matter is the next item on the page.
                title = (
                    f"Public hearing: {shown}"
                    if len(shown.split()) <= summarize.MAX_TITLE_WORDS
                    and not summarize.refers_to_item(shown)
                    else r.title_as_posted
                )
            r.plain_title, r.plain_summary = title, None
            r.plain_method = "derived" if title != r.title_as_posted else "as_posted"
            r.plain_model = None


def name_no_reports(rows) -> None:
    """Agendas post "No Report" under each section with nothing to report
    (Mayor's Report, Personnel Committee), so one meeting can show it several
    times. The plain title says whose section it is; title_as_posted is kept."""
    for r, _ in rows:
        if summarize.title_key(r.title_as_posted) == "no report" and r.section:
            r.plain_title, r.plain_summary = f"{r.section}: no report", None
            r.plain_method, r.plain_model = "derived", None


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def check_note(exc: BaseException) -> str:
    """A plain sentence for why a check did not finish."""
    if isinstance(exc, polite.PoliteRefusal):
        host = exc.request.url.host
        return {
            "paused": f"Reading {host} is paused.",
            "robots": f"{host} asks crawlers not to read this page (robots.txt).",
            "breaker": f"{host} kept failing, so we stopped asking it for a while.",
            "daily_cap": f"We reached today's request limit for {host}.",
        }.get(exc.reason, f"{host} was not read.")
    if isinstance(exc, httpx.HTTPStatusError):
        host = exc.request.url.host
        return f"{host} answered with an error (HTTP {exc.response.status_code})."
    if isinstance(exc, httpx.TransportError):
        return f"{exc.request.url.host} could not be reached."
    return "The check stopped on an unexpected error."


async def checked(ctx: Ctx, step: str, run) -> None:
    """Run one collector step and record the body's freshness, whatever happens.

    A failing step is logged and recorded; it never stops the other steps.
    """
    body = ctx.bodies[STEP_BODY[step]]
    errors_before = ctx.stats.get("errors", 0)
    ctx.changed = False
    ctx.notes = []
    ctx.failure = None
    status, note = "ok", None
    started = datetime.now(UTC)
    try:
        await run()
    except Exception as exc:
        ctx.failure = exc
        await ctx.rollback()
        log.exception("docket step %s failed", step)
        ctx.bump("errors")
        ctx.bump("steps_failed")
        status, note = "failed", check_note(exc)
    else:
        failed = ctx.stats.get("errors", 0) - errors_before
        if failed:
            status = "partial"
            note = " ".join(ctx.notes) or (
                f"{failed} document{'s' if failed != 1 else ''} could not be read."
            )
    body.checked_at = datetime.now(UTC)
    body.check_status = status
    body.check_note = note
    if status in heartbeat.SUCCESS:
        body.last_success_at = body.checked_at
    if ctx.changed:
        body.changed_at = body.checked_at
    body.typical_lags = await freshness.typical_lags(ctx.db, body, datetime.now(CHICAGO).date())
    await heartbeat.beat(
        ctx.db,
        heartbeat.STEP_PREFIX + step,
        started_at=started,
        finished_at=body.checked_at,
        status=status,
        note=note,
        stats={"errors": ctx.stats.get("errors", 0) - errors_before},
    )
    await ctx.db.commit()
    log.info(
        "docket health: step=%s body=%s status=%s changed=%s seconds=%.1f errors=%d note=%s",
        step,
        body.slug,
        status,
        ctx.changed,
        (body.checked_at - started).total_seconds(),
        ctx.stats.get("errors", 0) - errors_before,
        note,
    )


def step_runner(ctx: Ctx, step: str) -> Callable[[], Awaitable[None]]:
    """The collector one step runs, for ``checked``. The serial loop
    (``run_once``) and the job queue (``jobs.py``) both run steps through it."""
    if step == "council":

        async def council() -> None:
            await run_council_roster(ctx)
            await run_city_body(ctx, "russellville-city-council")

        return council
    if step == "pc":
        return lambda: run_city_body(ctx, "russellville-planning-commission")
    if step == "citycorp":
        return lambda: run_citycorp(ctx)
    if step == "pope":
        return lambda: run_pope(ctx)
    if step == "schools":
        return lambda: run_schools(ctx)
    if step in ("hot-springs-board", "hot-springs-pc", "garland-qc"):
        # Imported here: the Garland County runners import this module.
        from . import garland

        return {
            "hot-springs-board": lambda: garland.run_board(ctx),
            "hot-springs-pc": lambda: garland.run_pc(ctx),
            "garland-qc": lambda: garland.run_quorum_court(ctx),
        }[step]
    if step in ("hssd", "lrsd"):
        from .ingest_diligent import run_diligent

        return lambda: run_diligent(ctx, STEP_BODY[step])
    if step in ("blytheville-council", "osceola-council"):
        from . import mscouncils

        if step == "blytheville-council":
            return lambda: mscouncils.run_blytheville(ctx)
        return lambda: mscouncils.run_osceola(ctx)
    if step in APPTEGY_STEPS:
        return lambda: run_apptegy(ctx, APPTEGY_STEPS[step])
    if step in ("little-rock-board", "pulaski-qc"):
        from . import ingest_littlerock as lr

        if step == "little-rock-board":
            return lambda: lr.run_little_rock(ctx)
        return lambda: lr.run_pulaski(ctx)
    raise KeyError(f"no collector for step {step!r}")


async def run_boundaries(ctx: Ctx) -> None:
    ctx.stats.update(
        {f"boundary_{k}": v for k, v in (await boundaries.load_all(ctx.db, ctx.client)).items()}
    )
    await ctx.db.commit()


async def recheck_photos(ctx: Ctx) -> None:
    """Re-check our copies of approved member photos; a failure is logged and
    counted, never raised."""
    try:
        checked_photos = await photos.recheck_copies(ctx.db, ctx.client, datetime.now(UTC))
        await ctx.db.commit()
    except Exception:
        await ctx.rollback()
        log.exception("docket photo re-check failed")
        ctx.bump("errors")
    else:
        ctx.stats.update({f"photo_{k}": v for k, v in checked_photos.items()})


async def load_bodies(db: AsyncSession) -> dict[str, LocalBody]:
    """Every body row by slug, without writing the registry (the job queue
    writes it once when it starts, as each serial run does)."""
    return {b.slug: b for b in (await db.execute(select(LocalBody))).scalars().all()}


async def run_once(
    only: list[str] | None = None,
    use_ocr: bool = True,
    summaries: bool = True,
    summary_limit: int | None = None,
    reparse_outcomes: bool = False,
    rewrite_titles: bool = False,
    recheck_all: bool = False,
    backfill: bool = False,
) -> dict[str, int]:
    steps = only or STEPS
    # The geography spine (shadow tables, WS3): loads only when the packaged
    # build is newer than the loaded one. Its own session, so a failure there
    # never touches this run's writes.
    async with sessionmaker()() as spine_db:
        spine = await geo_spine.ensure_loaded(spine_db)
        log.info("geo spine: %s", spine)
    async with sessionmaker()() as db, crawler_client() as client:
        ctx = Ctx(db=db, client=client, use_ocr=use_ocr, reparse_outcomes=reparse_outcomes)
        ctx.bodies = await ensure_registry(db)
        if "boundaries" in steps:
            await run_boundaries(ctx)
        for step in STEP_BODY:
            if step in steps:
                await checked(ctx, step, step_runner(ctx, step))
        if "photos" in steps:
            await recheck_photos(ctx)
        if summaries and "summaries" in steps:
            await run_summaries(ctx, summary_limit, rewrite_titles, recheck_all, backfill)
        ctx.stats.update(polite.run_stats(client))
        return ctx.stats


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", nargs="+", choices=STEPS)
    ap.add_argument("--no-ocr", action="store_true")
    ap.add_argument("--no-summaries", action="store_true")
    ap.add_argument("--summary-limit", type=int)
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--cron", action="store_true", help="single scheduled run that records next_due_at for /api/docket/health")
    ap.add_argument(
        "--reparse-outcomes",
        action="store_true",
        help="re-read outcomes from stored minutes (after an outcome parser change)",
    )
    ap.add_argument(
        "--rewrite-titles",
        action="store_true",
        help="rewrite every plain title and summary (after a change to the title rules);"
        " uses the backfill key",
    )
    ap.add_argument(
        "--backfill",
        action="store_true",
        help="a bulk history load (BoardBook history, past-year walks): this run's"
        " summaries use the backfill key, never the production key",
    )
    ap.add_argument(
        "--recheck-all",
        action="store_true",
        help="check every item's plain text against the current rules, not only changed"
        " items and the rotating sample",
    )
    args = ap.parse_args()
    if args.loop and not args.only and os.environ.get("DOCKET_JOB_QUEUE") == "1":
        # The job queue (statewide WS4): due times live in local_jobs, so this
        # start runs only what is due. Off by default; the loop below is unchanged.
        from . import jobs

        await jobs.serve(use_ocr=not args.no_ocr, summaries=not args.no_summaries)
        return
    interval = float(os.environ.get("DOCKET_INGEST_INTERVAL_HOURS", "6")) * 3600
    # The web service holds no key, so the balance alarm reads what this job
    # saw: at the start of each run (so a restart shows a balance at once) and
    # after it (the money the run spent). Stale after two intervals, so a
    # stopped loop shows.
    stale_after = int(2 * interval)
    while True:
        started = datetime.now(UTC)
        await key_balance.record(started, stale_after)
        try:
            stats = await run_once(
                args.only,
                not args.no_ocr,
                not args.no_summaries,
                args.summary_limit,
                args.reparse_outcomes,
                args.rewrite_titles,
                args.recheck_all,
                args.backfill,
            )
        except Exception as exc:
            await heartbeat.record(
                heartbeat.INGESTER,
                started_at=started,
                finished_at=datetime.now(UTC),
                status="failed",
                note=check_note(exc),
            )
            raise
        finally:
            await key_balance.record(datetime.now(UTC), stale_after)
        log.info("docket ingest done: %s", stats)
        # A partial run (--only) is not the scheduled job, so it leaves the
        # ingester's heartbeat alone; its steps still beat.
        if not args.only:
            finished = datetime.now(UTC)
            await heartbeat.record(
                heartbeat.INGESTER,
                started_at=started,
                finished_at=finished,
                status="partial" if stats.get("steps_failed") else "ok",
                stats=stats,
                next_due_at=finished + timedelta(seconds=interval) if (args.loop or args.cron) else None,
            )
        if not args.loop:
            break
        await asyncio.sleep(interval)


if __name__ == "__main__":
    asyncio.run(main())
