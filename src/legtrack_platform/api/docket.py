"""The Docket public read API (contract: specs/plans/docket-build-contract.md).

Public, no auth. Every fact in a response links to a source document listed in
that response's ``sources``. Missing facts are null, never guessed.

Privacy: an address or a point (lat, lng) is never stored or logged. The
access-log filter below strips ``address``, ``lat`` and ``lng`` from every
docket URL and drops the client address from docket access lines. ``/locate``,
``/reps`` and ``/bodies/{id}`` also take those fields in a POST body so they
stay out of URLs (and so out of proxy and platform request logs); GET still
works. Responses that depend on a point are never cached.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..docket import contract, for_you, geo, geo_spine, history
from ..docket.geocode import GeocoderUnavailableError, geocode
from ..docket.models import (
    LocalAgendaItem,
    LocalBody,
    LocalBoundary,
    LocalJurisdiction,
    LocalMeeting,
    LocalMember,
    LocalOutcome,
    LocalRollCallVote,
    LocalSourceDocument,
    LocalZipCoverage,
)
from ..docket.parsing import CHICAGO, drop_repeated_sentences
from ..docket.photos import arkleg_photo_url, copy_url
from ..docket.registry import (
    APPOINTED,
    COVERED_ZIPS,
    MIN_SHARE,
    PLACES,
    SEAT_LAYERS,
    STATE_PUBLISHER,
    seat_body,
)
from ..docket.registry import FILES as REGISTRY_FILES
from ..docket.store import http_client
from ..models import Bill, Legislator, LegislatorVote, RollCallVote
from ..party import party_code

DbSession = Annotated[AsyncSession, Depends(get_session)]

# ---------------------------------------------------------------------------
# Rate limiting (contract 1.1) and privacy
# ---------------------------------------------------------------------------

_WINDOW = 60.0
# A page of members loads a photo per face, so photos get their own bucket.
_LIMITS = {"locate": 20, "devices": 30, "photos": 600, "default": 120}
_hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        parts = [p.strip() for p in fwd.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else "unknown"


def reset_rate_limits() -> None:
    _hits.clear()


async def rate_limit(request: Request) -> None:
    path = request.url.path
    if path.endswith("/docket/locate"):
        bucket = "locate"
    elif "/docket/devices" in path:
        bucket = "devices"
    elif "/docket/photos/" in path:
        bucket = "photos"
    else:
        bucket = "default"
    key = (_client_ip(request), bucket)
    now = time.monotonic()
    q = _hits[key]
    while q and now - q[0] >= _WINDOW:
        q.popleft()
    if len(q) >= _LIMITS[bucket]:
        retry = max(1, int(_WINDOW - (now - q[0])) + 1)
        raise HTTPException(
            status_code=429,
            detail={"code": "rate_limited", "message": "Too many requests. Try again in a minute."},
            headers={"Retry-After": str(retry)},
        )
    q.append(now)
    if len(_hits) > 50_000:  # drop idle clients so memory stays bounded
        for k in [k for k, v in _hits.items() if not v or now - v[-1] >= _WINDOW]:
            _hits.pop(k, None)


PRIVATE_PARAMS = frozenset({"address", "lat", "lng"})


def redact_url(path: str) -> str:
    """A docket URL without address, lat or lng in its query string."""
    base, _, query = path.partition("?")
    if not query:
        return path
    kept = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k not in PRIVATE_PARAMS]
    return f"{base}?{urlencode(kept)}" if kept else base


class _RedactDocket(logging.Filter):
    """Uvicorn access lines are (client, method, path, http version, status).
    On docket routes, drop the client address and any address or point."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if (
            isinstance(args, tuple)
            and len(args) >= 3
            and isinstance(args[2], str)
            and args[2].startswith("/api/docket")
        ):
            record.args = ("-", args[1], redact_url(args[2]), *args[3:])
        return True


class _RedactGeocoder(logging.Filter):
    """httpx logs each request URL at INFO; the geocoder URL holds the address."""

    def filter(self, record: logging.LogRecord) -> bool:
        if "geocoding.geo.census.gov" in record.getMessage():
            record.msg, record.args = "HTTP Request: Census geocoder (address redacted)", ()
        return True


logging.getLogger("uvicorn.access").addFilter(_RedactDocket())
logging.getLogger("httpx").addFilter(_RedactGeocoder())


async def _json_fields(request: Request, allowed: tuple[str, ...]) -> dict[str, str | None]:
    """Fields from a POST body as strings, so they go through the same checks as
    query parameters. A body that is not a JSON object is 400."""
    raw = await request.body()
    if not raw.strip():
        return dict.fromkeys(allowed)
    try:
        data = json.loads(raw)
    except ValueError:
        raise _bad("The request body must be JSON.") from None
    if not isinstance(data, dict):
        raise _bad("The request body must be a JSON object.")
    out: dict[str, str | None] = {}
    for k in allowed:
        v = data.get(k)
        if v is None:
            out[k] = None
        elif isinstance(v, bool) or not isinstance(v, (str, int, float)):
            raise _bad(f"{k} must be a string or a number.")
        else:
            out[k] = str(v)
    return out


router = APIRouter(prefix="/docket", tags=["docket"], dependencies=[Depends(rate_limit)])

CACHE = "public, max-age=300"


def _err(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


def _bad(message: str) -> HTTPException:
    return _err(400, "bad_request", message)


def _covered_names() -> str:
    names = list(dict.fromkeys(p.name for p in PLACES))
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _check_zip(zip_code: str | None) -> str:
    if not zip_code:
        raise _bad("zip is required.")
    if zip_code not in COVERED_ZIPS:
        raise _err(
            404,
            "zip_not_covered",
            f"The Docket covers {_covered_names()} for now.",
            covered_zips=sorted(COVERED_ZIPS),
        )
    return zip_code


def _parse_point(lat: str | None, lng: str | None) -> tuple[float, float] | None:
    if lat is None and lng is None:
        return None
    if lat is None or lng is None:
        raise _bad("Give both lat and lng.")
    try:
        la, ln = float(lat), float(lng)
    except ValueError:
        raise _bad("lat and lng must be numbers.") from None
    if not (-90 <= la <= 90 and -180 <= ln <= 180):
        raise _bad("lat or lng is out of range.")
    return la, ln


def _parse_uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise _bad("That id is not valid.") from None


def _today() -> date:
    return datetime.now(CHICAGO).date()


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(CHICAGO).isoformat() if dt else None


def _sid(v: Any) -> str | None:
    return str(v) if v else None


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


class Sources:
    """Collects every source id a response references, then loads them once."""

    def __init__(self) -> None:
        self.ids: set[uuid.UUID] = set()
        self.extra: dict[str, dict] = {}
        self.wanted: list[tuple[dict, str]] = []

    def add(self, sid: Any) -> str | None:
        if not sid:
            return None
        u = sid if isinstance(sid, uuid.UUID) else uuid.UUID(str(sid))
        self.ids.add(u)
        return str(u)

    def url_into(self, obj: dict, sid: Any) -> None:
        """Fill obj["source_url"] with the source's URL when the sources load."""
        if self.add(sid):
            self.wanted.append((obj, str(sid)))

    def add_extra(self, src: dict) -> str:
        self.extra[src["id"]] = src
        return src["id"]

    async def load(self, db: AsyncSession) -> list[dict]:
        out: list[dict] = []
        if self.ids:
            rows = (
                await db.execute(
                    select(LocalSourceDocument).where(LocalSourceDocument.id.in_(self.ids))
                )
            ).scalars()
            for s in rows:
                out.append(
                    {
                        "id": str(s.id),
                        "kind": s.kind,
                        "title": s.title or s.url,
                        "url": s.url,
                        "publisher": s.publisher,
                        "published_at": _iso(s.published_at),
                        "retrieved_at": _iso(s.retrieved_at),
                        "changed_at": _iso(s.changed_at),
                        "text_method": s.text_method
                        if s.kind not in ("video", "boundary")
                        else None,
                    }
                )
        out.extend(self.extra.values())
        urls = {s["id"]: s["url"] for s in out}
        for obj, sid in self.wanted:
            obj["source_url"] = urls.get(sid)
        return sorted(out, key=lambda s: s["id"])


_NS = uuid.UUID("5f0c8a52-6c43-4b54-9b5e-7d0c2f1f4a10")
ARKLEG_ROSTER = "https://arkleg.state.ar.us/Legislators/List"


def _state_roster_source(retrieved: datetime | None) -> dict:
    return {
        "id": str(uuid.uuid5(_NS, ARKLEG_ROSTER)),
        "kind": "roster",
        "title": "Arkansas General Assembly legislators",
        "url": ARKLEG_ROSTER,
        "publisher": STATE_PUBLISHER,
        "published_at": None,
        "retrieved_at": _iso(retrieved or datetime.now(UTC)),
        "changed_at": None,
        "text_method": "html",
    }


def _state_vote_source(rcv: RollCallVote, bill: Bill) -> dict:
    url = rcv.source_url or ""
    publisher = "LegiScan" if "legiscan.com" in url else STATE_PUBLISHER
    chamber = {"H": "House", "S": "Senate"}.get(rcv.chamber, rcv.chamber)
    return {
        "id": str(uuid.uuid5(_NS, f"rcv:{rcv.id}")),
        "kind": "official_record",
        "title": f"{bill.bill_id} {chamber} roll call {rcv.arkleg_rcs}",
        "url": url,
        "publisher": publisher,
        "published_at": None,
        "retrieved_at": _iso(rcv.updated_at),
        "changed_at": None,
        "text_method": "html",
    }


# ---------------------------------------------------------------------------
# Object builders
# ---------------------------------------------------------------------------


async def _jurisdictions(db: AsyncSession) -> dict[uuid.UUID, LocalJurisdiction]:
    return {j.id: j for j in (await db.execute(select(LocalJurisdiction))).scalars()}


async def _bodies(db: AsyncSession) -> dict[uuid.UUID, LocalBody]:
    return {b.id: b for b in (await db.execute(select(LocalBody))).scalars()}


async def _zip_bodies(db: AsyncSession, zip_code: str) -> dict[uuid.UUID, LocalBody]:
    """Bodies whose government covers part of the zip (the state's always do)."""
    jur_ids = await geo_spine.zip_jurisdiction_ids(db, zip_code)
    return {i: b for i, b in (await _bodies(db)).items() if b.jurisdiction_id in jur_ids}


_LEVELS = ("city", "county", "schools", "state")

_BODY_ORDER = [
    "city_council",
    "planning_commission",
    "utility_board",
    "quorum_court",
    "school_board",
    "state_house",
    "state_senate",
]
# Within a kind, bodies follow their place in the registry YAML (file, then
# position in the file), then the slug. Not legacy_order, which keeps the old
# hand-coded list for the ingester, and never table order: rewriting a body row
# must not move it in the list.
_REGISTRY_POSITION = {
    b.slug: i for i, b in enumerate(b for f in REGISTRY_FILES.values() for b in f.bodies)
}


def _body_order(b: LocalBody) -> tuple[int, int, str]:
    return (
        _BODY_ORDER.index(b.kind),
        _REGISTRY_POSITION.get(b.slug, len(_REGISTRY_POSITION)),
        b.slug,
    )


def coverage_status(b: LocalBody) -> tuple[str, str | None]:
    """("live" | "limited" | "blocked", a plain reason or None)."""
    cov = b.coverage or {}
    if b.level == "state":
        return "live", cov.get("note")
    lags = b.typical_lags or {}
    if b.check_status == "failed":
        held = (
            f"Nothing from the {b.short_name} is on file yet."
            if not lags.get("meetings_on_file")
            else "What is shown is from earlier checks."
        )
        return "blocked", " ".join(x for x in (b.check_note, held, cov.get("note")) if x)
    if b.check_status == "partial" and b.check_note:
        # Part of the last check did not finish (one source refused us), so
        # what is shown may be missing the newest documents.
        return "limited", " ".join(x for x in (b.check_note, cov.get("note")) if x)
    if not cov.get("agendas") or not cov.get("minutes"):
        return "limited", cov.get("note")
    return "live", cov.get("note")


def body_obj(b: LocalBody, jurs: dict[uuid.UUID, LocalJurisdiction]) -> dict:
    cov = b.coverage or {}
    lags = b.typical_lags or {}
    status, reason = coverage_status(b)
    return {
        "id": str(b.id),
        "level": b.level,
        "kind": b.kind,
        "name": b.name,
        "short_name": b.short_name,
        "jurisdiction_name": jurs[b.jurisdiction_id].name if b.jurisdiction_id in jurs else None,
        "seat_count": b.seat_count,
        # members are appointed, not elected; "appointed_how" quotes where it is published
        "appointed": b.slug in APPOINTED,
        "appointed_how": APPOINTED[b.slug]["how"] if b.slug in APPOINTED else None,
        "appointed_source_url": APPOINTED[b.slug]["source_url"] if b.slug in APPOINTED else None,
        "schedule_text": b.schedule_text,
        "website_url": b.website_url,
        "video_channel_url": b.video_channel_url,
        "coverage": {
            "agendas": bool(cov.get("agendas")),
            "minutes": bool(cov.get("minutes")),
            "named_votes": bool(cov.get("named_votes")),
            "video": bool(cov.get("video")),
            "note": cov.get("note"),
            "status": status,
            "reason": reason,
            "meetings_on_file": lags.get("meetings_on_file"),
            "last_meeting_on": lags.get("last_meeting_on"),
        },
        "freshness": freshness_obj(b),
        # how to take part, quoted from the body's own published rules
        "participation": b.participation or [],
    }


def freshness_obj(b: LocalBody) -> dict:
    lags = b.typical_lags or {}
    nxt = lags.get("next_minutes")
    if nxt:
        nxt = {**nxt, "overdue": nxt["expected_on"] < _today().isoformat()}
    return {
        "last_checked_at": _iso(b.checked_at),
        "last_check": b.check_status,
        "last_check_note": b.check_note,
        "last_changed_at": _iso(b.changed_at),
        "minutes_lag": lags.get("minutes"),
        "agenda_lead": lags.get("agenda"),
        "next_minutes": nxt,
    }


def location_obj(loc: dict | None, sources: Sources) -> dict | None:
    if not loc:
        return None
    return {
        "name": loc.get("name"),
        "address": loc.get("address"),
        "lat": loc.get("lat"),
        "lng": loc.get("lng"),
        "geocoded": bool(loc.get("geocoded")),
        "source_id": sources.add(loc.get("source_id")),
    }


def _no_outcome(
    status: str, label: str | None, kind: str | None, sid: Any, sources: Sources
) -> dict:
    out = {
        "status": status,
        "label": label,
        "vote_kind": None,
        "yes": None,
        "no": None,
        "abstain": None,
        "absent": None,
        "decided_on": None,
        "as_written": None,
        "source_kind": kind if sid else None,
        "source_id": sources.add(sid),
        "source_url": None,
    }
    sources.url_into(out, sid)
    return out


def outcome_obj(o: LocalOutcome | None, m: LocalMeeting, today: date, sources: Sources) -> dict:
    if o is None and m.status == "cancelled":
        # The listing marks the meeting cancelled; nothing on it was decided.
        return _no_outcome("no_vote", "Meeting cancelled", "agenda", m.agenda_source_id, sources)
    if o is None and m.minutes_source_id and m.meeting_date < today:
        # The minutes are out but no outcome could be tied to this item, so
        # point at them instead of saying the outcome is not posted.
        return _no_outcome("see_source", "See the minutes", "minutes", m.minutes_source_id, sources)
    if o is None:
        future = m.meeting_date >= today
        return _no_outcome(
            "scheduled" if future else "not_posted",
            None if future else "Outcome not posted yet",
            None,
            None,
            sources,
        )
    out = {
        "status": o.status,
        "label": o.label,
        "vote_kind": o.vote_kind,
        "yes": o.yes,
        "no": o.no,
        "abstain": o.abstain,
        "absent": o.absent,
        "decided_on": o.decided_on.isoformat() if o.decided_on else None,
        "as_written": o.as_written,
        "source_kind": o.source_kind,
        "source_id": sources.add(o.source_id),
        "source_url": None,
    }
    sources.url_into(out, o.source_id)
    return out


def _plain_title(it: LocalAgendaItem) -> tuple[str, str]:
    if it.plain_method in ("ai_from_source", "derived") and it.plain_title:
        # "derived": written by fixed rules from the posted text (clerk lead-ins
        # removed, a bare "Public Hearing" named after its matter), no AI.
        return it.plain_title, it.plain_method
    posted = drop_repeated_sentences(it.title_as_posted)
    if it.kind == "procedural" and len(posted.split()) > 12:
        # "Finance Committee. Justin Keller, (Chair), ..." reads as its first
        # sentence; the full wording stays in title_as_posted.
        first = posted.split(". ", 1)[0].strip()
        if 0 < len(first.split()) <= 12:
            return first, "as_posted"
    return posted, "as_posted"


def _is_vote(it: LocalAgendaItem, o: LocalOutcome | None) -> bool:
    if it.kind == "action":
        return True
    return it.kind == "public_hearing" and o is not None and o.vote_kind is not None


def item_card(
    it: LocalAgendaItem,
    m: LocalMeeting,
    b: LocalBody,
    o: LocalOutcome | None,
    today: date,
    sources: Sources,
    history_count: int = 0,
) -> dict:
    title, method = _plain_title(it)
    amounts = [x.get("amount_cents") for x in (it.money or []) if x.get("amount_cents")]
    if amounts:
        sources.add(it.source_id)
    return {
        "id": str(it.id),
        "meeting_id": str(m.id),
        "body": {"id": str(b.id), "level": b.level, "short_name": b.short_name},
        "date": m.meeting_date.isoformat(),
        "starts_at": _iso(m.starts_at),
        "kind": it.kind,
        "number": it.number,
        "title": title,
        "title_as_posted": it.title_as_posted,
        "plain_method": method,
        "money_total_cents": max(amounts) if amounts else None,
        "location": location_obj(it.location, sources),
        "outcome": outcome_obj(o, m, today, sources),
        "is_today": m.meeting_date == today,
        # Earlier items linked on the same question (ItemDetail.history, at most 10).
        "history_count": history_count,
    }


def _meeting_status(m: LocalMeeting, today: date) -> str:
    if m.status in ("held", "cancelled"):
        return m.status
    return "scheduled" if m.meeting_date >= today else "held"


def video_obj(m: LocalMeeting, sources: Sources) -> dict | None:
    if not m.video or not m.video_source_id:
        return None
    # "pipeline" is the video job's own bookkeeping, not part of the contract.
    video = {k: v for k, v in m.video.items() if k != "pipeline"}
    return {**video, "source_id": sources.add(m.video_source_id)}


async def _load_items(
    db: AsyncSession, meeting_ids: list[uuid.UUID]
) -> tuple[
    dict[uuid.UUID, list[LocalAgendaItem]], dict[uuid.UUID, LocalOutcome], dict[uuid.UUID, int]
]:
    """Items by meeting, their outcomes, and each item's history_count."""
    if not meeting_ids:
        return {}, {}, {}
    items = (
        (
            await db.execute(
                select(LocalAgendaItem)
                .where(LocalAgendaItem.meeting_id.in_(meeting_ids))
                .order_by(LocalAgendaItem.meeting_id, LocalAgendaItem.ordinal)
            )
        )
        .scalars()
        .all()
    )
    by_meeting: dict[uuid.UUID, list[LocalAgendaItem]] = defaultdict(list)
    for it in items:
        by_meeting[it.meeting_id].append(it)
    outcomes = {}
    if items:
        outcomes = {
            o.item_id: o
            for o in (
                await db.execute(
                    select(LocalOutcome).where(LocalOutcome.item_id.in_([i.id for i in items]))
                )
            ).scalars()
        }
    return by_meeting, outcomes, await _history_counts(db, items)


# Match keys for every item, rebuilt only when an item or meeting changes.
_history_cache: dict[str, object] = {}


async def _history_index(db: AsyncSession) -> list[tuple[uuid.UUID, uuid.UUID, date, object]]:
    """(item id, body id, meeting date, history keys) for every item, newest first."""
    fp = tuple(
        (
            await db.execute(
                select(
                    func.count(LocalAgendaItem.id),
                    func.max(LocalAgendaItem.updated_at),
                    func.max(LocalMeeting.updated_at),
                ).join(LocalMeeting, LocalMeeting.id == LocalAgendaItem.meeting_id)
            )
        ).one()
    )
    if _history_cache.get("fp") == fp:
        return _history_cache["rows"]  # type: ignore[return-value]
    rows = [
        (
            i_id,
            body_id,
            day,
            history.item_keys(title, text, kind, cases, location),
        )
        for i_id, title, text, kind, cases, location, day, body_id in (
            await db.execute(
                select(
                    LocalAgendaItem.id,
                    LocalAgendaItem.title_as_posted,
                    LocalAgendaItem.text_as_posted,
                    LocalAgendaItem.kind,
                    LocalAgendaItem.case_numbers,
                    LocalAgendaItem.location,
                    LocalMeeting.meeting_date,
                    LocalMeeting.body_id,
                )
                .join(LocalMeeting, LocalMeeting.id == LocalAgendaItem.meeting_id)
                .order_by(LocalMeeting.meeting_date.desc(), LocalAgendaItem.ordinal)
            )
        ).all()
    ]
    _history_cache.update(fp=fp, rows=rows)
    return rows


async def _history_counts(db: AsyncSession, items: list[LocalAgendaItem]) -> dict[uuid.UUID, int]:
    """How many earlier items ItemDetail.history links for each item (same rule and
    the same cap of HISTORY_LIMIT)."""
    wanted = {i.id for i in items if i.kind != "procedural"}
    if not wanted:
        return {}
    index = await _history_index(db)
    by_id = {row[0]: row for row in index}
    counts: dict[uuid.UUID, int] = {}
    for i_id in wanted:
        _, body_id, day, keys = by_id[i_id]
        n = 0
        for o_id, o_body, o_day, o_keys in index:
            if o_day >= day or o_id == i_id:
                continue
            if history.match(keys, body_id, o_keys, o_body):
                n += 1
                if n == HISTORY_LIMIT:
                    break
        counts[i_id] = n
    return counts


def meeting_card(
    m: LocalMeeting,
    b: LocalBody,
    items: list[LocalAgendaItem],
    outcomes: dict[uuid.UUID, LocalOutcome],
    today: date,
    sources: Sources,
    hist: dict[uuid.UUID, int],
    with_items: bool = True,
) -> dict:
    business = [i for i in items if i.kind != "procedural"]
    return {
        "id": str(m.id),
        "body": {
            "id": str(b.id),
            "level": b.level,
            "kind": b.kind,
            "name": b.name,
            "short_name": b.short_name,
        },
        "title_as_posted": m.title_as_posted,
        "date": m.meeting_date.isoformat(),
        "starts_at": _iso(m.starts_at),
        "time_known": m.time_known,
        "is_today": m.meeting_date == today,
        "status": _meeting_status(m, today),
        "location": location_obj(m.location, sources),
        "item_count": len(business),
        "vote_count": sum(1 for i in business if _is_vote(i, outcomes.get(i.id))),
        "items": [
            item_card(i, m, b, outcomes.get(i.id), today, sources, hist.get(i.id, 0))
            for i in business
        ]
        if with_items
        else [],
        "agenda_source_id": sources.add(m.agenda_source_id),
        "minutes_source_id": sources.add(m.minutes_source_id),
        "video": video_obj(m, sources),
    }


async def _next_meetings(
    db: AsyncSession, body_ids: list[uuid.UUID], today: date
) -> list[LocalMeeting]:
    """Each body's soonest meeting on or after today that is not cancelled,
    however far ahead, soonest first. Bodies with none on file are left out."""
    if not body_ids:
        return []
    rows = (
        await db.execute(
            select(LocalMeeting)
            .where(
                LocalMeeting.body_id.in_(body_ids),
                LocalMeeting.meeting_date >= today,
                LocalMeeting.status.is_distinct_from("cancelled"),
            )
            .order_by(
                LocalMeeting.body_id, LocalMeeting.meeting_date, LocalMeeting.starts_at.nullslast()
            )
            .distinct(LocalMeeting.body_id)
        )
    ).scalars()
    return sorted(
        rows, key=lambda m: (m.meeting_date, m.starts_at or datetime.max.replace(tzinfo=UTC))
    )


async def _next_cards(
    db: AsyncSession,
    bodies: dict[uuid.UUID, LocalBody],
    body_ids: list[uuid.UUID],
    today: date,
    sources: Sources,
) -> list[dict]:
    """MeetingCards (counts filled, items left out) for _next_meetings."""
    ms = await _next_meetings(db, body_ids, today)
    by_meeting, outcomes, hist = await _load_items(db, [m.id for m in ms])
    return [
        meeting_card(
            m,
            bodies[m.body_id],
            by_meeting.get(m.id, []),
            outcomes,
            today,
            sources,
            hist,
            with_items=False,
        )
        for m in ms
    ]


# ---------------------------------------------------------------------------
# Boundaries helpers
# ---------------------------------------------------------------------------


def _zip_share(b: LocalBoundary, zip_code: str) -> float | None:
    return ((b.properties or {}).get("_zip_share") or {}).get(zip_code)


async def _zcta(db: AsyncSession, zip_code: str) -> LocalBoundary:
    z = (
        await db.execute(
            select(LocalBoundary).where(
                LocalBoundary.layer == "zcta", LocalBoundary.key == zip_code
            )
        )
    ).scalar_one_or_none()
    if z is None:
        raise _err(
            404,
            "zip_not_covered",
            "Map data for this zip is not loaded yet.",
            covered_zips=sorted(COVERED_ZIPS),
        )
    return z


async def _layer_features(db: AsyncSession, layer: str, zip_code: str) -> list[LocalBoundary]:
    rows = (
        (await db.execute(select(LocalBoundary).where(LocalBoundary.layer == layer)))
        .scalars()
        .all()
    )
    return [r for r in rows if (_zip_share(r, zip_code) or 0) > 0]


def _point_districts(
    feats: dict[str, list[LocalBoundary]], lat: float, lng: float
) -> dict[str, LocalBoundary | None]:
    out: dict[str, LocalBoundary | None] = {}
    for layer in SEAT_LAYERS:
        out[layer] = next(
            (
                f
                for f in feats.get(layer, [])
                if geo.bbox_contains(f.bbox, lng, lat) and geo.contains(f.geometry, lng, lat)
            ),
            None,
        )
    return out


async def _seat_features(db: AsyncSession, zip_code: str) -> dict[str, list[LocalBoundary]]:
    return {layer: await _layer_features(db, layer, zip_code) for layer in SEAT_LAYERS}


# ---------------------------------------------------------------------------
# 4.1 places
# ---------------------------------------------------------------------------


@router.get("/places")
async def list_places(response: Response) -> dict:
    """Every covered zip, for the app's place picker."""
    response.headers["Cache-Control"] = CACHE
    return {"places": [{"zip": p.zip, "name": p.name, "county": p.county} for p in PLACES]}


@router.get("/places/{zip_code}")
async def get_place(zip_code: str, db: DbSession, response: Response) -> dict:
    _check_zip(zip_code)
    response.headers["Cache-Control"] = CACHE
    sources = Sources()
    z = await _zcta(db, zip_code)
    sources.add(z.source_id)
    jurs = await _jurisdictions(db)
    cov = (
        (await db.execute(select(LocalZipCoverage).where(LocalZipCoverage.zip == zip_code)))
        .scalars()
        .all()
    )
    spine_rank, spine_rows = await _spine_jurisdictions(db, zip_code, jurs, cov)
    rows: list[_JurRow] = []
    for i, c in enumerate(cov):
        j = jurs[c.jurisdiction_id]
        by_area = c.share >= MIN_SHARE
        if not by_area and j.id not in spine_rank:
            continue
        element = {
            "id": str(j.id),
            "level": j.level,
            "name": j.name,
            "geoid": j.geoid,
            "share_of_zip": round(c.share, 3),
        }
        rows.append(_JurRow(j.level, i if by_area else None, spine_rank.get(j.id, 0), element))
    rows.extend(spine_rows)
    jur_out = order_jurisdictions(rows)
    seat = await _seat_features(db, zip_code)
    for layer, prefix in (("state_house", "State House"), ("state_senate", "State Senate")):
        for f in sorted(seat[layer], key=lambda f: int(f.number or 0)):
            sources.add(f.source_id)
            jur_out.append(
                {
                    "id": str(f.id),
                    "level": "state",
                    "name": f"{prefix} District {f.number}",
                    "geoid": f.key,
                    "share_of_zip": round(_zip_share(f, zip_code) or 0, 3),
                }
            )
    split_by = []
    for layer in SEAT_LAYERS:
        feats = seat[layer]
        if len(feats) > 1:
            split_by.append(layer)
        for f in feats:
            sources.add(f.source_id)
    bodies = sorted((await _zip_bodies(db, zip_code)).values(), key=_body_order)
    lng, lat = geo.centroid(z.geometry)
    return {
        "zip": zip_code,
        "name": COVERED_ZIPS[zip_code],
        "outline": z.geometry,
        "bbox": z.bbox,
        "center": {"lat": round(lat, 6), "lng": round(lng, 6)},
        "jurisdictions": jur_out,
        "bodies": [body_obj(b, jurs) for b in bodies],
        "split_by": split_by,
        "sources": await sources.load(db),
    }


_LEVEL_ORDER = {"city": 0, "county": 1, "schools": 2, "state": 3}


@dataclass(frozen=True)
class _JurRow:
    """One element of a place's jurisdictions[] before it is ordered.

    ``area_index`` is the row's position in the zip's coverage rows when the
    area rule (today's rule) serves it, else None (the spine admitted it).
    ``spine_rank`` is its position in the spine's links for the zip (largest
    share first); it orders the spine's elements among themselves.
    """

    level: str
    area_index: int | None
    spine_rank: int
    element: dict


def order_jurisdictions(rows: list[_JurRow]) -> list[dict]:
    """jurisdictions[] in contract order (docs/docket-contract.md section 6).

    By level; within a level every element the area rule serves keeps today's
    order, and the elements the geography spine adds follow them, largest
    share first. An added element never lands before an existing one of its
    level, so the first city an old build reads (its place_id) is unchanged
    whenever the area rule already serves a city.
    """

    def key(r: _JurRow) -> tuple:
        lvl = _LEVEL_ORDER.get(r.level, 9)
        if r.area_index is not None:
            return (lvl, 0, r.area_index)
        return (lvl, 1, r.spine_rank)

    return [r.element for r in sorted(rows, key=key)]


async def _spine_jurisdictions(
    db: AsyncSession,
    zip_code: str,
    jurs: dict[uuid.UUID, LocalJurisdiction],
    cov: list[LocalZipCoverage],
) -> tuple[dict[uuid.UUID, int], list[_JurRow]]:
    """What the geography spine adds to a zip's legacy jurisdictions[].

    Only with DOCKET_GEO_SPINE on. A government counts when at least MIN_SHARE
    of the zip's 2020 residents live in it (geo_spine.Link.counts_for_legacy).
    Returns {registry jurisdiction id: spine rank} for the registry
    jurisdictions with a coverage row that count (the caller admits the ones
    the area rule drops), and new rows for governments with no coverage row.
    A town shows as level city. Every element the area rule serves stays as
    it is; share_of_zip stays the share of the zip's area, as for every other
    element of the list.
    """
    if not geo_spine.enabled():
        return {}, []
    covered = {c.jurisdiction_id for c in cov}
    registry = list(jurs.values())
    ranks: dict[uuid.UUID, int] = {}
    out: list[_JurRow] = []
    for rank, lk in enumerate(await geo_spine.zip_links(db, zip_code)):
        if not lk.counts_for_legacy:
            continue
        area = round(lk.row.area_share or 0, 3)
        j = geo_spine.registry_match(lk, registry)
        if j is not None and j.id in covered:
            ranks[j.id] = rank
            continue
        if j is not None:
            element = {"id": str(j.id), "level": j.level, "name": j.name, "geoid": j.geoid, "share_of_zip": area}  # fmt: skip
            out.append(_JurRow(j.level, None, rank, element))
            continue
        level = lk.legacy_level
        element = {
            "id": str(lk.gov.id),
            "level": level,
            "name": lk.gov.name,
            "geoid": lk.gov.geoid,
            "share_of_zip": area,
        }
        out.append(_JurRow(level, None, rank, element))
    return ranks, out


# ---------------------------------------------------------------------------
# Spine place (shadow route, WS3; 404 unless DOCKET_GEO_SPINE is on)
# ---------------------------------------------------------------------------


def _r4(v: float | None) -> float | None:
    return None if v is None else round(v, 4)


@router.get("/place")
async def get_spine_place(db: DbSession, response: Response, zip: str | None = Query(None)) -> dict:
    """Any Arkansas zip and every government its residents live in.

    Reads only the geography spine tables. Not called by any app build yet.
    """
    if not geo_spine.enabled():
        raise _err(404, "not_found", "Not found.")
    if not zip or len(zip) != 5 or not zip.isdigit():
        raise _bad("zip must be five digits.")
    z = await db.get(geo_spine.GeoZip, zip)
    if z is None:
        raise _err(404, "zip_not_found", "That is not an Arkansas zip code.")
    response.headers["Cache-Control"] = CACHE
    version = await geo_spine.current_version(db)
    links = await geo_spine.zip_links(db, zip)
    geoids = {lk.gov.geoid for lk in links if lk.gov.geoid}
    registry = list(
        (
            await db.execute(select(LocalJurisdiction).where(LocalJurisdiction.geoid.in_(geoids)))
        ).scalars()
    )
    bodies_by_jur: dict[uuid.UUID, list[str]] = defaultdict(list)
    order = {k: i for i, k in enumerate(_BODY_ORDER)}
    jur_bodies = (
        await db.execute(
            select(LocalBody).where(LocalBody.jurisdiction_id.in_({j.id for j in registry}))
        )
    ).scalars()
    for b in sorted(jur_bodies, key=lambda b: (order.get(b.kind, len(order)), b.slug)):
        bodies_by_jur[b.jurisdiction_id].append(str(b.id))
    outline = await db.get(geo_spine.GeoBoundary, f"zcta:{z.zcta}") if z.zcta else None
    governments = []
    for lk in links:
        g, r = lk.gov, lk.row
        j = geo_spine.registry_match(lk, registry) if g.geoid else None
        governments.append(
            {
                "id": str(g.id),
                "key": g.key,
                "level": g.kind,
                "legacy_level": lk.legacy_level,
                "name": g.name,
                "short_name": g.short_name,
                "geoid": g.geoid,
                "city_class": g.city_class,
                "active": g.active,
                "valid_from": g.valid_from.isoformat() if g.valid_from else None,
                "notes": g.notes,
                "residents": r.residents,
                "pop_share": _r4(r.pop_share),
                "area_share": _r4(r.area_share),
                "share": _r4(r.share),
                "small_part": r.small_part,
                "method": r.method,
                "jurisdiction_id": str(j.id) if j else None,
                "body_ids": bodies_by_jur.get(j.id, []) if j else [],
            }
        )
    return {
        "zip": z.zip,
        "kind": z.kind,
        "mailing_name": z.mailing_name,
        "zcta": z.zcta,
        "zcta_join": z.zcta_join,
        "covered": z.zip in COVERED_ZIPS,
        # A PO box zip has no residents of its own; it carries its ZCTA.
        "population_2020": None if z.kind == "po_box" else z.pop2020,
        "housing_2020": None if z.kind == "po_box" else z.housing2020,
        "zcta_population_2020": z.pop2020,
        "zcta_housing_2020": z.housing2020,
        "incorporated_share": _r4(z.incorporated_share),
        "center": {"lat": z.lat, "lng": z.lon} if z.lat is not None and z.lon is not None else None,
        "outline": outline.geometry if outline else None,
        "bbox": outline.bbox if outline else None,
        "governments": governments,
        "spine": {
            "version": version.version if version else None,
            "rule": version.rule if version else None,
            "sources": [
                {
                    k: s.get(k)
                    for k in ("key", "name", "publisher", "url", "vintage", "retrieved", "license")
                }
                | {"reference": bool(s.get("reference"))}
                for s in (version.sources if version else [])
            ],
        },
    }


# ---------------------------------------------------------------------------
# 4.2 locate
# ---------------------------------------------------------------------------

_UNAVAILABLE = "The point is outside the published map for this layer."


@router.get("/locate")
async def locate(
    db: DbSession,
    response: Response,
    address: str | None = Query(None),
    lat: str | None = Query(None),
    lng: str | None = Query(None),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    point = _parse_point(lat, lng)
    matched = None
    geocoder_zip = None
    if point is None:
        if not address or not address.strip():
            raise _bad("Give an address, or lat and lng.")
        if len(address) > 300:
            raise _bad("That address is too long.")
        async with http_client() as client:
            try:
                m = await geocode(client, address.strip())
            except GeocoderUnavailableError:
                raise _err(
                    502,
                    "geocoder_unavailable",
                    "The address lookup service is not responding. Try again soon.",
                ) from None
        if m is None:
            raise _err(404, "address_not_found", "We could not find that address.")
        point, matched, geocoder_zip = (m.lat, m.lng), m.matched_address, m.zip
    la, ln = point
    sources = Sources()
    zip_found = None
    for zc in COVERED_ZIPS:
        z = (
            await db.execute(
                select(LocalBoundary).where(LocalBoundary.layer == "zcta", LocalBoundary.key == zc)
            )
        ).scalar_one_or_none()
        if z is not None and geo.contains(z.geometry, ln, la):
            zip_found = zc
            sources.add(z.source_id)
            break
    if zip_found is None:
        raise _err(
            422,
            "outside_coverage",
            "That place is outside the area The Docket covers.",
            zip=geocoder_zip,
        )
    bodies = {b.slug: b for b in (await _bodies(db)).values()}
    hits = _point_districts(await _seat_features(db, zip_found), la, ln)
    districts: dict[str, dict | None] = {}
    unavailable = []
    for layer in SEAT_LAYERS:
        f = hits[layer]
        if f is None:
            districts[layer] = None
            unavailable.append({"layer": layer, "reason": _UNAVAILABLE})
            continue
        body = bodies.get(seat_body(layer, f.properties) or "")
        districts[layer] = {
            "layer": layer,
            "number": f.number,
            "label": f.label,
            "body_id": str(body.id) if body else None,
            "source_id": sources.add(f.source_id),
        }
    return {
        "matched_address": matched,
        "point": {"lat": round(la, 6), "lng": round(ln, 6)},
        "zip": zip_found,
        "districts": districts,
        "unavailable": unavailable,
        "sources": await sources.load(db),
    }


@router.post("/locate")
async def locate_post(request: Request, db: DbSession, response: Response) -> dict:
    """Same as GET /locate, with address or lat and lng in a JSON body."""
    f = await _json_fields(request, ("address", "lat", "lng"))
    return await locate(db, response, address=f["address"], lat=f["lat"], lng=f["lng"])


# ---------------------------------------------------------------------------
# 4.3 week
# ---------------------------------------------------------------------------


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


@router.get("/week")
async def week(
    db: DbSession,
    response: Response,
    zip: str | None = Query(None),
    date_: str | None = Query(None, alias="date"),
    lat: str | None = Query(None),
    lng: str | None = Query(None),
    body_id: str | None = Query(None),
    level: str | None = Query(None),
) -> dict:
    zip_code = _check_zip(zip)
    _parse_point(lat, lng)  # validated; near_you is reserved in v1
    if level is not None and level not in _LEVELS:
        raise _bad("level must be one of: " + ", ".join(_LEVELS) + ".")
    bid = _parse_uuid(body_id) if body_id is not None else None
    if date_:
        try:
            today = date.fromisoformat(date_)
        except ValueError:
            raise _bad("date must be YYYY-MM-DD.") from None
    else:
        today = _today()
    response.headers["Cache-Control"] = CACHE
    end = today + timedelta(days=6)
    bodies = await _zip_bodies(db, zip_code)
    if bid is not None and bid not in bodies:
        raise _err(404, "not_found", "We could not find that body.")
    local_ids = [
        b.id
        for b in bodies.values()
        if b.level != "state"
        and (level is None or b.level == level)
        and (bid is None or b.id == bid)
    ]

    async def meetings_between(a: date, b: date) -> list[LocalMeeting]:
        return list(
            (
                await db.execute(
                    select(LocalMeeting).where(
                        LocalMeeting.body_id.in_(local_ids),
                        LocalMeeting.meeting_date >= a,
                        LocalMeeting.meeting_date <= b,
                    )
                )
            ).scalars()
        )

    upcoming = await meetings_between(today, end)
    recent_start, recent_end = today - timedelta(days=7), today - timedelta(days=1)
    recent = await meetings_between(recent_start, recent_end)
    recent_range = {"start": recent_start.isoformat(), "end": recent_end.isoformat()}
    if not recent:
        last = (
            await db.execute(
                select(LocalMeeting.meeting_date)
                .where(
                    LocalMeeting.body_id.in_(local_ids),
                    LocalMeeting.meeting_date < today,
                    LocalMeeting.meeting_date >= today - timedelta(days=45),
                )
                .order_by(LocalMeeting.meeting_date.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if last:
            recent = await meetings_between(last, last)
            recent_range = {"start": last.isoformat(), "end": last.isoformat()}
        else:
            recent_range = None

    def sort_key(m: LocalMeeting):
        return (m.meeting_date, m.starts_at or datetime.max.replace(tzinfo=UTC))

    upcoming.sort(key=sort_key)
    recent.sort(key=sort_key, reverse=True)
    by_meeting, outcomes, hist = await _load_items(db, [m.id for m in upcoming + recent])
    sources = Sources()
    up_cards = [
        meeting_card(m, bodies[m.body_id], by_meeting.get(m.id, []), outcomes, today, sources, hist)
        for m in upcoming
    ]
    rec_cards = [
        meeting_card(m, bodies[m.body_id], by_meeting.get(m.id, []), outcomes, today, sources, hist)
        for m in recent
    ]
    live = [c for c in up_cards if c["status"] != "cancelled"]
    votes = sum(c["vote_count"] for c in live)
    tonight = next((c for c in live if c["is_today"]), None)
    if live:
        text = (
            f"{_plural(votes, 'vote')} and {_plural(len(live), 'meeting')} near you this week."
            if votes
            else f"{_plural(len(live), 'meeting')} near you this week."
        )
    else:
        text = "Nothing is scheduled near you this week."
    return {
        "zip": zip_code,
        "today": today.isoformat(),
        "generated_at": datetime.now(CHICAGO).isoformat(timespec="seconds"),
        "filter": {"body_id": str(bid) if bid else None, "level": level},
        "upcoming_range": {"start": today.isoformat(), "end": end.isoformat()},
        "recent_range": recent_range,
        "headline": {
            "meetings": len(live),
            "votes": votes,
            "tonight": {
                "meeting_id": tonight["id"],
                "body_short_name": tonight["body"]["short_name"],
                "starts_at": tonight["starts_at"],
            }
            if tonight
            else None,
            "text": text,
        },
        "quiet": not up_cards,
        "upcoming": up_cards,
        "recent": rec_cards,
        "next": await _next_cards(db, bodies, local_ids, today, sources),
        "sources": await sources.load(db),
    }


# ---------------------------------------------------------------------------
# 4.4 items
# ---------------------------------------------------------------------------


HISTORY_LIMIT = 10


async def _item_history(
    db: AsyncSession,
    it: LocalAgendaItem,
    m: LocalMeeting,
    bodies: dict[uuid.UUID, LocalBody],
    today: date,
    sources: Sources,
) -> list[dict]:
    """Earlier items on the same question, newest first (see docket/history.py)."""
    keys = history.item_keys(
        it.title_as_posted, it.text_as_posted, it.kind, it.case_numbers, it.location
    )
    earlier = (
        await db.execute(
            select(LocalAgendaItem, LocalMeeting)
            .join(LocalMeeting, LocalMeeting.id == LocalAgendaItem.meeting_id)
            .where(LocalAgendaItem.id != it.id, LocalMeeting.meeting_date < m.meeting_date)
            .order_by(LocalMeeting.meeting_date.desc(), LocalAgendaItem.ordinal)
        )
    ).all()
    hits = []
    for oi, om in earlier:
        other = history.item_keys(
            oi.title_as_posted, oi.text_as_posted, oi.kind, oi.case_numbers, oi.location
        )
        found = history.match(keys, m.body_id, other, om.body_id)
        if found:
            hits.append((oi, om, found))
        if len(hits) == HISTORY_LIMIT:
            break
    if not hits:
        return []
    ids = [oi.id for oi, _, _ in hits]
    outcomes = {
        x.item_id: x
        for x in (
            await db.execute(select(LocalOutcome).where(LocalOutcome.item_id.in_(ids)))
        ).scalars()
    }
    rolls: dict[uuid.UUID, list[LocalRollCallVote]] = {}
    for r in (
        await db.execute(
            select(LocalRollCallVote)
            .where(LocalRollCallVote.item_id.in_(ids))
            .order_by(LocalRollCallVote.created_at, LocalRollCallVote.name)
        )
    ).scalars():
        rolls.setdefault(r.item_id, []).append(r)
    sitting = set(
        (
            await db.execute(
                select(LocalMember.id).where(
                    LocalMember.body_id == m.body_id, LocalMember.active.is_(True)
                )
            )
        ).scalars()
    )
    out = []
    for oi, om, found in hits:
        roll = rolls.get(oi.id)
        out.append(
            {
                "item_id": str(oi.id),
                "date": om.meeting_date.isoformat(),
                "body_id": str(om.body_id),
                "body_short_name": bodies[om.body_id].short_name,
                "title": _plain_title(oi)[0],
                "match": found,
                "outcome": outcome_obj(outcomes.get(oi.id), om, today, sources),
                "votes_then": None
                if not roll
                else {
                    "votes": [
                        {"member_id": str(r.member_id), "name": r.name, "position": r.position}
                        for r in roll
                        if r.member_id in sitting
                    ],
                    "source_id": sources.add(roll[0].source_id),
                },
            }
        )
    return out


@router.get("/items/{item_id}")
async def get_item(item_id: str, db: DbSession, response: Response) -> dict:
    iid = _parse_uuid(item_id)
    it = await db.get(LocalAgendaItem, iid)
    if it is None:
        raise _err(404, "not_found", "We could not find that item.")
    response.headers["Cache-Control"] = CACHE
    today = _today()
    m = await db.get(LocalMeeting, it.meeting_id)
    bodies = await _bodies(db)
    jurs = await _jurisdictions(db)
    b = bodies[m.body_id]
    by_meeting, outcomes, hist = await _load_items(db, [m.id])
    sources = Sources()
    card = meeting_card(
        m, b, by_meeting.get(m.id, []), outcomes, today, sources, hist, with_items=False
    )
    o = outcomes.get(it.id)
    title, method = _plain_title(it)
    roll = (
        (
            await db.execute(
                select(LocalRollCallVote)
                .where(LocalRollCallVote.item_id == it.id)
                .order_by(LocalRollCallVote.created_at, LocalRollCallVote.name)
            )
        )
        .scalars()
        .all()
    )
    roll_call = None
    if roll:
        roll_call = {
            "votes": [
                {"member_id": _sid(r.member_id), "name": r.name, "position": r.position}
                for r in roll
            ],
            "source_id": sources.add(roll[0].source_id),
        }
    hist = await _item_history(db, it, m, bodies, today, sources)
    src = sources.add(it.source_id)
    return {
        "id": str(it.id),
        "meeting": card,
        "body": body_obj(b, jurs),
        "kind": it.kind,
        "number": it.number,
        "section": it.section,
        "title_as_posted": it.title_as_posted,
        "text_as_posted": it.text_as_posted,
        "plain": {
            "title": title,
            "summary": it.plain_summary if method == "ai_from_source" else None,
            "method": method,
            "source_id": src,
        },
        "sponsor_as_written": it.sponsor_as_written,
        "case_numbers": list(it.case_numbers or []),
        "money": [
            {
                "amount_cents": x["amount_cents"],
                "as_written": x["as_written"],
                "context": x.get("context"),
                "source_id": src,
            }
            for x in (it.money or [])
        ],
        "for_you": _for_you(it, o, sources),
        "location": location_obj(it.location, sources),
        "outcome": outcome_obj(o, m, today, sources),
        "roll_call": roll_call,
        "history": hist,
        "share_url": None,
        "sources": await sources.load(db),
    }


def _for_you(it: LocalAgendaItem, o: LocalOutcome | None, sources: Sources) -> dict | None:
    """A per-home or per-person figure, only as the item or its minutes print it."""
    hit = for_you.for_you(
        [
            (f"{it.title_as_posted}. {it.text_as_posted or ''}", _sid(it.source_id)),
            (o.as_written if o else None, _sid(o.source_id) if o else None),
        ]
    )
    if hit:
        sources.add(hit["source_id"])
    return hit


# ---------------------------------------------------------------------------
# 4.5 meetings
# ---------------------------------------------------------------------------


@router.get("/meetings/{meeting_id}")
async def get_meeting(meeting_id: str, db: DbSession, response: Response) -> dict:
    mid = _parse_uuid(meeting_id)
    m = await db.get(LocalMeeting, mid)
    if m is None:
        raise _err(404, "not_found", "We could not find that meeting.")
    response.headers["Cache-Control"] = CACHE
    today = _today()
    bodies = await _bodies(db)
    jurs = await _jurisdictions(db)
    b = bodies[m.body_id]
    by_meeting, outcomes, hist = await _load_items(db, [m.id])
    items = by_meeting.get(m.id, [])
    sources = Sources()
    card = meeting_card(m, b, items, outcomes, today, sources, hist)
    card["body"] = body_obj(b, jurs)
    card["all_items"] = [
        item_card(i, m, b, outcomes.get(i.id), today, sources, hist.get(i.id, 0)) for i in items
    ]
    card["sources"] = await sources.load(db)
    return card


# ---------------------------------------------------------------------------
# 4.6 reps and 4.7 members
# ---------------------------------------------------------------------------

_STATE_POSITIONS = {"Y": "yes", "N": "no", "P": "present", "NV": "not_voting", "E": "excused"}
_SEAT_KIND_LAYER = {"ward": "city_ward", "jp_district": "jp_district", "school_zone": "school_zone"}


def _votes_note(b: LocalBody) -> str | None:
    cov = b.coverage or {}
    if cov.get("votes_note"):
        return cov["votes_note"]
    if not cov.get("minutes"):
        return None  # nothing is read from this body yet, so nothing to say about its votes
    if not cov.get("named_votes"):
        return f"The {b.short_name} records vote counts, not each member's vote."
    return None


def _member_photos(request: Request, response: Response) -> bool:
    """Whether members carry ``photo`` (capability photos-v1). The answer
    depends on the header, so caches must key on it."""
    response.headers["Vary"] = contract.CAPABILITY_HEADER
    return contract.PHOTOS_V1 in contract.client_capabilities(request.headers)


def local_member_obj(
    mem: LocalMember,
    b: LocalBody,
    represents: bool | None,
    sources: Sources,
    *,
    photos: bool = False,
) -> dict:
    obj = {
        "id": str(mem.id),
        "body_id": str(b.id),
        "name": mem.full_name,
        "role": mem.role,
        "seat": {"kind": mem.seat_kind, "number": mem.seat_number, "label": mem.seat_label},
        "selection": mem.selection or ("appointed" if b.slug in APPOINTED else None),
        "party": None,
        "represents_you": represents,
        "source_id": sources.add(mem.source_id),
    }
    if photos:
        # Set only from an approved roster review (docket/photos.py), and
        # served from our verified copy; the source stays the roster page.
        url = copy_url(mem.photo_sha256, mem.photo_content_type) if mem.photo_url else None
        obj["photo"] = (
            {"url": url, "source_id": sources.add(mem.photo_source_id)}
            if url and mem.photo_source_id
            else None
        )
    return obj


def state_member_obj(
    leg: Legislator,
    b: LocalBody,
    represents: bool | None,
    sources: Sources,
    *,
    photos: bool = False,
) -> dict:
    house = b.kind == "state_house"
    obj = {
        "id": str(leg.id),
        "body_id": str(b.id),
        "name": leg.full_name,
        "role": "Representative" if house else "Senator",
        "seat": {
            "kind": b.kind,
            "number": leg.district,
            "label": f"{'House' if house else 'Senate'} District {leg.district}",
        },
        "party": party_code(leg.party),
        "represents_you": represents,
        "source_id": sources.add_extra(_state_roster_source(leg.updated_at)),
    }
    if photos:
        # ArkLeg's portrait for the member id; the roster that lists it is the source.
        url = arkleg_photo_url(leg.arkleg_member_id, leg.chamber)
        obj["photo"] = {"url": url, "source_id": obj["source_id"]} if url else None
    return obj


def _local_represents(
    mem: LocalMember, b: LocalBody, hits: dict[str, LocalBoundary | None] | None
) -> bool | None:
    if hits is None:
        return None
    if b.seat_layer is None or mem.seat_kind == "at_large":
        return True
    if mem.seat_kind == "mayor":
        # Citywide: everyone inside the city limits, which the ward layer covers.
        ward = hits.get("city_ward")
        return ward is not None and seat_body("city_ward", ward.properties) == b.slug
    layer = _SEAT_KIND_LAYER.get(mem.seat_kind or "")
    if layer is None or mem.seat_number is None:
        return None  # seat not published, so we cannot say
    hit = hits.get(layer)
    return (
        hit is not None
        and seat_body(layer, hit.properties) == b.slug
        and hit.number == mem.seat_number
    )


async def local_recent_votes(
    db: AsyncSession, member_ids: list[uuid.UUID], limit: int, today: date, sources: Sources
) -> dict[uuid.UUID, list[dict]]:
    out: dict[uuid.UUID, list[dict]] = defaultdict(list)
    if not member_ids:
        return out
    rows = (
        await db.execute(
            select(LocalRollCallVote, LocalAgendaItem, LocalMeeting, LocalOutcome)
            .join(LocalAgendaItem, LocalAgendaItem.id == LocalRollCallVote.item_id)
            .join(LocalMeeting, LocalMeeting.id == LocalAgendaItem.meeting_id)
            .join(LocalOutcome, LocalOutcome.item_id == LocalAgendaItem.id)
            .where(
                LocalRollCallVote.member_id.in_(member_ids),
                # A position counts only on the vote that decided the item.
                LocalOutcome.status.in_(("passed", "failed")),
            )
            # Newest meeting day first, then agenda order. Two meetings on one
            # day can share an ordinal; the last keys only break that tie, so
            # the same request always gets the same answer.
            .order_by(
                LocalMeeting.meeting_date.desc(),
                LocalAgendaItem.ordinal,
                LocalMeeting.starts_at.desc().nullslast(),
                LocalMeeting.id,
                LocalRollCallVote.id,
            )
        )
    ).all()
    for r, it, m, o in rows:
        if len(out[r.member_id]) >= limit:
            continue
        out[r.member_id].append(
            {
                "item_id": str(it.id),
                "bill_id": None,
                "date": m.meeting_date.isoformat(),
                "title": _plain_title(it)[0],
                "position": r.position,
                "outcome_label": o.label if o else None,
                "source_id": sources.add(r.source_id),
            }
        )
    return out


async def state_recent_votes(
    db: AsyncSession, legislator_id: uuid.UUID, limit: int, sources: Sources
) -> list[dict]:
    rows = (
        await db.execute(
            select(RollCallVote, LegislatorVote.position, Bill)
            .join(LegislatorVote, LegislatorVote.vote_id == RollCallVote.id)
            .join(Bill, Bill.id == RollCallVote.bill_id)
            .where(
                LegislatorVote.legislator_id == legislator_id, RollCallVote.source_url.is_not(None)
            )
            # vote_date is a day, so one day's roll calls tie and the limit cut
            # among them at random. The roll call number (LegiScan's id, issued
            # in order) puts the latest first. Sorting by length, then text,
            # orders the numbers as numbers (100 above 99). The id is the last
            # tiebreak.
            .order_by(
                RollCallVote.vote_date.desc().nullslast(),
                func.length(RollCallVote.arkleg_rcs).desc(),
                RollCallVote.arkleg_rcs.desc(),
                RollCallVote.id,
            )
            .limit(limit)
        )
    ).all()
    out = []
    for rcv, position, bill in rows:
        if rcv.vote_date is None:
            continue
        out.append(
            {
                "item_id": None,
                "bill_id": bill.bill_id,
                "date": rcv.vote_date.astimezone(CHICAGO).date().isoformat(),
                "title": bill.title or bill.bill_id,
                "position": _STATE_POSITIONS.get(position, "not_voting"),
                "outcome_label": f"Yeas {rcv.yeas}, Nays {rcv.nays}",
                "source_id": sources.add_extra(_state_vote_source(rcv, bill)),
            }
        )
    return out


def _parse_limit(
    v: str | None, default: int, top: int, name: str = "votes_limit", low: int = 0
) -> int:
    if v is None:
        return default
    try:
        n = int(v)
    except ValueError:
        raise _bad(f"{name} must be a whole number.") from None
    if n < low or n > top:
        raise _bad(f"{name} must be between {low} and {top}.")
    return n


async def _state_legislators(
    db: AsyncSession, chamber: str, districts: list[str]
) -> list[Legislator]:
    if not districts:
        return []
    rows = (
        (
            await db.execute(
                select(Legislator).where(
                    Legislator.jurisdiction == "AR",
                    Legislator.chamber == chamber,
                    Legislator.district.in_(districts),
                )
            )
        )
        .scalars()
        .all()
    )
    return sorted(rows, key=lambda r: int(r.district) if (r.district or "").isdigit() else 0)


async def _body_members(
    db: AsyncSession,
    b: LocalBody,
    seat: dict[str, list[LocalBoundary]],
    hits: dict | None,
    limit: int,
    today: date,
    sources: Sources,
    *,
    photos: bool = False,
) -> list[dict]:
    """Members of one body with recent votes, as /reps and /bodies/{id} show them."""
    members_out = []
    if b.level == "state":
        chamber = "H" if b.kind == "state_house" else "S"
        districts = [f.number for f in seat.get(b.seat_layer or "", []) if f.number]
        for leg in await _state_legislators(db, chamber, districts):
            rep = None
            if hits is not None:
                hit = hits.get(b.seat_layer)
                rep = hit is not None and hit.number == leg.district
            obj = state_member_obj(leg, b, rep, sources, photos=photos)
            obj["recent_votes"] = (
                await state_recent_votes(db, leg.id, limit, sources) if limit else []
            )
            members_out.append(obj)
        return members_out
    mems = (
        (
            await db.execute(
                select(LocalMember)
                .where(LocalMember.body_id == b.id, LocalMember.active.is_(True))
                .order_by(LocalMember.seat_number.nullslast(), LocalMember.full_name)
            )
        )
        .scalars()
        .all()
    )
    votes = (
        await local_recent_votes(db, [x.id for x in mems], limit, today, sources)
        if (b.coverage or {}).get("named_votes") and limit
        else {}
    )
    for mem in sorted(mems, key=lambda x: x.seat_kind != "mayor"):
        obj = local_member_obj(mem, b, _local_represents(mem, b, hits), sources, photos=photos)
        obj["recent_votes"] = votes.get(mem.id, [])
        members_out.append(obj)
    return members_out


async def _point_hits(
    db: AsyncSession,
    zip_code: str,
    seat: dict[str, list[LocalBoundary]],
    point: tuple[float, float] | None,
) -> dict | None:
    if not point:
        return None
    z = await _zcta(db, zip_code)
    if not geo.contains(z.geometry, point[1], point[0]):
        raise _err(422, "outside_coverage", "That point is not in this zip.", zip=None)
    return _point_districts(seat, point[0], point[1])


@router.get("/reps")
async def reps(
    request: Request,
    db: DbSession,
    response: Response,
    zip: str | None = Query(None),
    lat: str | None = Query(None),
    lng: str | None = Query(None),
    votes_limit: str | None = Query(None),
) -> dict:
    zip_code = _check_zip(zip)
    point = _parse_point(lat, lng)
    limit = _parse_limit(votes_limit, 5, 20)
    response.headers["Cache-Control"] = "no-store" if point else CACHE
    photos = _member_photos(request, response)
    today = _today()
    sources = Sources()
    jurs = await _jurisdictions(db)
    bodies = sorted((await _zip_bodies(db, zip_code)).values(), key=_body_order)
    seat = await _seat_features(db, zip_code)
    hits = await _point_hits(db, zip_code, seat, point)
    groups = []
    for b in bodies:
        members_out = await _body_members(db, b, seat, hits, limit, today, sources, photos=photos)
        groups.append(
            {"body": body_obj(b, jurs), "members": members_out, "votes_note": _votes_note(b)}
        )
    return {"zip": zip_code, "groups": groups, "sources": await sources.load(db)}


@router.post("/reps")
async def reps_post(
    request: Request,
    db: DbSession,
    response: Response,
    zip: str | None = Query(None),
    votes_limit: str | None = Query(None),
) -> dict:
    """Same as GET /reps, with lat and lng in a JSON body (zip may go in either)."""
    f = await _json_fields(request, ("zip", "lat", "lng", "votes_limit"))
    return await reps(
        request,
        db,
        response,
        zip=f["zip"] or zip,
        lat=f["lat"],
        lng=f["lng"],
        votes_limit=f["votes_limit"] or votes_limit,
    )


@router.get("/members/{member_id}")
async def get_member(member_id: str, request: Request, db: DbSession, response: Response) -> dict:
    mid = _parse_uuid(member_id)
    response.headers["Cache-Control"] = CACHE
    photos = _member_photos(request, response)
    sources = Sources()
    jurs = await _jurisdictions(db)
    bodies = await _bodies(db)
    mem = await db.get(LocalMember, mid)
    if mem is not None:
        b = bodies[mem.body_id]
        obj = local_member_obj(mem, b, None, sources, photos=photos)
        named = (b.coverage or {}).get("named_votes")
        votes = await local_recent_votes(db, [mem.id], 50, _today(), sources) if named else {}
        obj["recent_votes"] = votes.get(mem.id, [])
    else:
        leg = await db.get(Legislator, mid)
        if leg is None or leg.jurisdiction != "AR" or leg.chamber not in ("H", "S"):
            raise _err(404, "not_found", "We could not find that person.")
        kind = "state_house" if leg.chamber == "H" else "state_senate"
        b = next((x for x in bodies.values() if x.kind == kind), None)
        if b is None:
            raise _err(404, "not_found", "We could not find that person.")
        obj = state_member_obj(leg, b, None, sources, photos=photos)
        obj["recent_votes"] = await state_recent_votes(db, leg.id, 50, sources)
    obj["body"] = body_obj(b, jurs)
    obj["sources"] = await sources.load(db)
    return obj


# ---------------------------------------------------------------------------
# 4.8 boundaries
# ---------------------------------------------------------------------------

LAYERS = {
    "zcta",
    "city",
    "county",
    "school_district",
    "state_house",
    "state_senate",
    "city_ward",
    "jp_district",
    "school_zone",
}


@router.get("/boundaries")
async def get_boundaries(
    db: DbSession,
    response: Response,
    zip: str | None = Query(None),
    layer: str | None = Query(None),
) -> dict:
    zip_code = _check_zip(zip)
    if not layer or layer not in LAYERS:
        raise _bad("layer must be one of: " + ", ".join(sorted(LAYERS)) + ".")
    response.headers["Cache-Control"] = CACHE
    sources = Sources()
    if layer == "zcta":
        feats = [await _zcta(db, zip_code)]
    else:
        feats = await _layer_features(db, layer, zip_code)
    feats.sort(key=lambda f: (int(f.number) if (f.number or "").isdigit() else 0, f.label))
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "id": str(f.id),
                "geometry": f.geometry,
                "properties": {
                    "layer": f.layer,
                    "number": f.number,
                    "label": f.label,
                    "source_id": sources.add(f.source_id),
                },
            }
            for f in feats
        ],
        "sources": await sources.load(db),
    }


# ---------------------------------------------------------------------------
# 4.9 bodies
# ---------------------------------------------------------------------------


@router.get("/bodies/{body_id}")
async def get_body(
    body_id: str,
    request: Request,
    db: DbSession,
    response: Response,
    zip: str | None = Query(None),
    lat: str | None = Query(None),
    lng: str | None = Query(None),
    before: str | None = Query(None),
    limit: str | None = Query(None),
    votes_limit: str | None = Query(None),
) -> dict:
    bid = _parse_uuid(body_id)
    zip_code = _check_zip(zip)
    point = _parse_point(lat, lng)
    page = _parse_limit(limit, 10, 50, name="limit", low=1)
    vlimit = _parse_limit(votes_limit, 5, 20)
    today = _today()
    if before:
        try:
            before_date = date.fromisoformat(before)
        except ValueError:
            raise _bad("before must be YYYY-MM-DD.") from None
    else:
        before_date = today
    bodies = await _bodies(db)
    b = bodies.get(bid)
    if b is None:
        raise _err(404, "not_found", "We could not find that body.")
    response.headers["Cache-Control"] = "no-store" if point else CACHE
    photos = _member_photos(request, response)
    sources = Sources()
    jurs = await _jurisdictions(db)
    seat = await _seat_features(db, zip_code)
    hits = await _point_hits(db, zip_code, seat, point)
    members = await _body_members(db, b, seat, hits, vlimit, today, sources, photos=photos)

    upcoming: list[LocalMeeting] = []
    recent: list[LocalMeeting] = []
    next_before = None
    if b.level != "state":
        upcoming = list(
            (
                await db.execute(
                    select(LocalMeeting)
                    .where(LocalMeeting.body_id == bid, LocalMeeting.meeting_date >= today)
                    .order_by(LocalMeeting.meeting_date, LocalMeeting.starts_at.nullslast())
                    .limit(10)
                )
            ).scalars()
        )
        rows = list(
            (
                await db.execute(
                    select(LocalMeeting)
                    .where(LocalMeeting.body_id == bid, LocalMeeting.meeting_date < before_date)
                    .order_by(
                        LocalMeeting.meeting_date.desc(), LocalMeeting.starts_at.desc().nullslast()
                    )
                    .limit(page + 1)
                )
            ).scalars()
        )
        recent = rows[:page]
        if len(rows) > page:
            # Pages split between days so the next page (date < next_before) skips nothing.
            cut = rows[page].meeting_date
            whole_days = [m for m in recent if m.meeting_date != cut]
            if whole_days:
                recent = whole_days
            else:
                recent = list(
                    (
                        await db.execute(
                            select(LocalMeeting).where(
                                LocalMeeting.body_id == bid, LocalMeeting.meeting_date == cut
                            )
                        )
                    ).scalars()
                )
            next_before = recent[-1].meeting_date.isoformat()

    by_meeting, outcomes, hist = await _load_items(db, [m.id for m in upcoming + recent])

    def cards(ms: list[LocalMeeting]) -> list[dict]:
        return [
            meeting_card(m, b, by_meeting.get(m.id, []), outcomes, today, sources, hist) for m in ms
        ]

    return {
        "zip": zip_code,
        "today": today.isoformat(),
        "body": body_obj(b, jurs),
        "members": members,
        "votes_note": _votes_note(b),
        "upcoming": cards(upcoming),
        "recent": cards(recent),
        "next": next(
            iter(
                await _next_cards(db, bodies, [bid] if b.level != "state" else [], today, sources)
            ),
            None,
        ),
        "before": before_date.isoformat(),
        "next_before": next_before,
        "sources": await sources.load(db),
    }


@router.post("/bodies/{body_id}")
async def get_body_post(
    body_id: str,
    request: Request,
    db: DbSession,
    response: Response,
    zip: str | None = Query(None),
    before: str | None = Query(None),
    limit: str | None = Query(None),
    votes_limit: str | None = Query(None),
) -> dict:
    """Same as GET /bodies/{body_id}, with lat and lng in a JSON body."""
    f = await _json_fields(request, ("zip", "lat", "lng"))
    return await get_body(
        body_id,
        request,
        db,
        response,
        zip=f["zip"] or zip,
        lat=f["lat"],
        lng=f["lng"],
        before=before,
        limit=limit,
        votes_limit=votes_limit,
    )
