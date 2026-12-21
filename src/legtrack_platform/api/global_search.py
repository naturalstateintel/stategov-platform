"""Global search — one endpoint over bills, agendas, transcripts and clips.

GET /api/search/global (contract: specs/global-search.md). The Floor, The Clip
and later the MCP call this instead of each rebuilding search.

Shape of one request:
  1. Exact-measure fast path: bill numbers in the query ("SB 1", "hb1001")
     resolve to those bills, pinned first.
  2. The query is embedded ONCE. If that fails or is slow, the response is
     keyword-only with `degraded: true` — never a 503.
  3. Per type, a keyword list (every query term present, exact phrase first,
     then newest) and a semantic list (pgvector cosine). Transcripts and
     moments come from media-api's /internal/search: one keyword-only call
     at once, one semantic-only call with the vector already computed.
     Every stage runs concurrently on its own DB session under one request
     budget; see global_search() for what a late stage does.
  4. Reciprocal rank fusion (k=60) over every list; transcript hits inside a
     returned clip's segment span are dropped (the clip wins). RRF ignores
     absolute similarity, so a semantic candidate must first clear its type's
     cosine floor (SEMANTIC_FLOORS); otherwise the nearest junk chunk of an
     unrelated agenda still gets fused in.

Trust: every hit cites a real record and every title/snippet is substrate
text (agenda snippets are cut from the source text, never from the
case-normalized embedding chunk).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
from datetime import date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import Date, cast, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import rate_limits
from ..citation_index import matching_bill_ids
from ..code_citations import CodeLocation, parse_code_query
from ..config import get_settings
from ..db import get_session
from ..models import Bill, Session
from ..semsearch.client import EmbedUnavailableError, embed_query, http_client
from ..semsearch.spec import agenda_content, to_vector_literal
from ..visibility import bill_visible
from ._jurisdiction import resolve_jurisdiction
from .embeddings_sync import _AGENDA_SOURCES
from .semantic_search import widen_vector_scan

log = logging.getLogger(__name__)

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["global-search"])

ALL_TYPES = ("bills", "agendas", "transcripts", "moments")
LOCAL = "LOCAL"
RRF_K = 60
# Cosine floors per semantic list, calibrated 2026-11-19 on live arctic-embed2
# scores: on-topic hits sit at 0.28+ (bills 0.25+, titles are terse), the
# nearest unrelated rows at 0.18-0.25.
SEMANTIC_FLOORS = {"bills": 0.25, "agendas": 0.28, "transcripts": 0.28, "moments": 0.28}
# A bill card (title row) edges out a text chunk of similar score: the card
# names the whole bill, a chunk one provision.
TITLE_BONUS = 0.02
# budget_ms bounds (the palette asks for more than the default budget).
MIN_BUDGET_MS, MAX_BUDGET_MS = 300, 3000
SNIPPET_CHARS = 280
MAX_TERMS = 8
MAX_EXACT = 5
MEDIA_TIMEOUT_S = 4.0
# Time kept back after the embed for the vector stages (pgvector scans take
# ~0.1 s); the embed gets the rest of the request budget.
VECTOR_RESERVE_S = 0.3

# Longest prefixes first so "HJR 1" is not read as "HR".
_MEASURE_RE = re.compile(
    r"\b(HCMR|HJR|SJR|HCR|SCR|HMR|SMR|HB|SB|HR|SR|HC|SC|JR)\s*-?\s*0*(\d{1,6})\b",
    re.IGNORECASE,
)


class GlobalHit(BaseModel):
    type: Literal["bill", "agenda", "transcript", "moment"]
    id: str
    title: str | None
    snippet: str | None = None
    date: dt.date | None = None
    score: float
    matched: Literal["keyword", "semantic", "both"]
    exact: bool = False
    cite: dict[str, Any]


class GlobalSearchOut(BaseModel):
    query: str
    model: str
    degraded: bool
    degraded_reason: str | None = None
    unavailable: list[str]
    # Echoes the speaker filter that was applied, so a client can tell a
    # filtered answer from a server that ignored the parameter.
    speaker: str | None = None
    hits: list[GlobalHit]


# ── Query parsing ──────────────────────────────────────────────────────────


def measure_ids(q: str) -> list[str]:
    """Bill numbers named in the query, normalized to stored form ('SB1')."""
    out: list[str] = []
    for prefix, number in _MEASURE_RE.findall(q):
        mid = f"{prefix.upper()}{int(number)}"
        if mid not in out:
            out.append(mid)
    return out


def query_terms(q: str) -> list[str]:
    """Words of 2+ chars, de-duplicated, capped. Mirrors media-api's
    internal_search.query_terms so keyword semantics match across sources."""
    seen: list[str] = []
    for word in re.findall(r"[\w'.-]+", q.lower()):
        word = word.strip(".'-")
        if len(word) >= 2 and word not in seen:
            seen.append(word)
    return seen[:MAX_TERMS]


def like_pattern(s: str) -> str:
    escaped = s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _terms_sql(hay: str, terms: list[str], params: dict) -> str:
    """`hay ILIKE :t0 AND hay ILIKE :t1 ...` with the patterns bound."""
    clauses = []
    for i, term in enumerate(terms):
        params[f"t{i}"] = like_pattern(term)
        clauses.append(f"{hay} ILIKE :t{i}")
    return " AND ".join(clauses)


def _excerpt_sql(col: str) -> str:
    """Verbatim window of `col` around the first query term (SQL-side, so a
    500k-char document never leaves the database)."""
    return (
        f"substr({col}, greatest(strpos(lower({col}), :first_term) - 80, 1), "
        f"{SNIPPET_CHARS})"
    )


# ── Bills ──────────────────────────────────────────────────────────────────

_BILL_FILTERS = """
      AND NOT bill_is_hidden(b.id)
      AND (CAST(:jurisdiction AS text) IS NULL OR s.jurisdiction = :jurisdiction)
      AND (CAST(:session_code AS text) IS NULL OR s.code = :session_code)
      AND (CAST(:d_from AS date) IS NULL
           OR (b.last_action_date AT TIME ZONE 'America/Chicago')::date >= CAST(:d_from AS date))
      AND (CAST(:d_to AS date) IS NULL
           OR (b.last_action_date AT TIME ZONE 'America/Chicago')::date <= CAST(:d_to AS date))
"""

_BILL_COLS = """
    b.id, b.bill_id, b.title, b.introduced_date, b.last_action_date,
    s.code AS session_code, s.jurisdiction
"""


def _bill_hit(row, *, snippet: str | None = None) -> dict:
    when = row["last_action_date"] or row["introduced_date"]
    return {
        "type": "bill",
        "id": f"bill:{row['id']}",
        "title": f"{row['bill_id']}: {row['title']}" if row["title"] else row["bill_id"],
        "snippet": snippet,
        "date": when.date() if isinstance(when, datetime) else when,
        "cite": {
            "bill_uuid": str(row["id"]),
            "bill_id": row["bill_id"],
            "session_code": row["session_code"],
            "jurisdiction": row["jurisdiction"],
        },
    }


async def _exact_bills(db, measures: list[str], base: dict) -> list[dict]:
    if not measures:
        return []
    rows = (
        await db.execute(
            text(
                f"""
                SELECT {_BILL_COLS}
                FROM bills b JOIN sessions s ON s.id = b.session_id
                WHERE b.bill_id = ANY(CAST(:measures AS text[]))
                  AND NOT bill_is_hidden(b.id)
                  AND (CAST(:jurisdiction AS text) IS NULL OR s.jurisdiction = :jurisdiction)
                  AND (CAST(:session_code AS text) IS NULL OR s.code = :session_code)
                ORDER BY array_position(CAST(:measures AS text[]), b.bill_id::text),
                         s.year DESC, s.start_date DESC NULLS LAST
                LIMIT :n
                """
            ),
            {
                "measures": measures,
                "jurisdiction": base["jurisdiction"],
                "session_code": base["session_code"],
                "n": MAX_EXACT,
            },
        )
    ).mappings().all()
    return [_bill_hit(r) for r in rows]


async def _code_bills(db, location: CodeLocation, base: dict, limit: int) -> list[dict]:
    stmt = (
        select(Bill.id, Bill.bill_id, Bill.title, Bill.introduced_date, Bill.last_action_date,
               Session.code.label("session_code"), Session.jurisdiction)
        .join(Session, Session.id == Bill.session_id)
        .where(Bill.id.in_(matching_bill_ids(location)), Session.jurisdiction == "AR",
               bill_visible(Bill.id))
        .order_by(Bill.last_action_date.desc().nullslast(), Bill.bill_id, Bill.id)
        .limit(limit)
    )
    if base["jurisdiction"]:
        stmt = stmt.where(Session.jurisdiction == base["jurisdiction"])
    if base["session_code"]:
        stmt = stmt.where(Session.code == base["session_code"])
    action_day = cast(func.timezone("America/Chicago", Bill.last_action_date), Date)
    if base["d_from"]:
        stmt = stmt.where(action_day >= base["d_from"])
    if base["d_to"]:
        stmt = stmt.where(action_day <= base["d_to"])
    rows = (await db.execute(stmt)).mappings()
    return [_bill_hit(row, snippet=location.citation) for row in rows]


async def _keyword_bills(db, q: str, terms: list[str], base: dict, limit: int) -> list[dict]:
    if not terms:
        return []
    params = {**base, "phrase": like_pattern(q.strip()), "limit": limit}
    hay = "concat_ws(' ', b.bill_id, b.title, b.subtitle)"
    rows = (
        await db.execute(
            text(
                f"""
                SELECT {_BILL_COLS}
                FROM bills b JOIN sessions s ON s.id = b.session_id
                WHERE {_terms_sql(hay, terms, params)} {_BILL_FILTERS}
                ORDER BY ({hay} ILIKE :phrase) DESC,
                         b.last_action_date DESC NULLS LAST, b.bill_id
                LIMIT :limit
                """
            ),
            params,
        )
    ).mappings().all()
    return [_bill_hit(r) for r in rows]


async def _semantic_bills(db, qvec: str, model: str, base: dict, limit: int) -> list[dict]:
    """Best row per bill, cards first among near ties, above the bill floor.
    Section chunks make several rows per bill likely, hence the deep probe."""
    rows = (
        await db.execute(
            text(
                f"""
                SELECT {_BILL_COLS}, be.source, be.content,
                       1 - (be.embedding <=> CAST(:qvec AS vector)) AS score
                FROM bill_embeddings be
                JOIN bills b ON b.id = be.bill_id
                JOIN sessions s ON s.id = b.session_id
                WHERE be.model = :model {_BILL_FILTERS}
                ORDER BY be.embedding <=> CAST(:qvec AS vector)
                LIMIT :probe
                """
            ),
            {**base, "qvec": qvec, "model": model, "probe": limit * 10},
        )
    ).mappings().all()

    def ranked(row) -> float:
        return float(row["score"]) + (TITLE_BONUS if row["source"] == "title" else 0.0)

    rows = sorted(
        (r for r in rows if float(r["score"]) >= SEMANTIC_FLOORS["bills"]),
        key=ranked,
        reverse=True,
    )
    hits, seen = [], set()
    for row in rows:
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        # version_text chunks are verbatim bill text; a title match carries no
        # snippet (the title IS the hit).
        snippet = row["content"][:SNIPPET_CHARS] if row["source"] == "version_text" else None
        hits.append(_bill_hit(row, snippet=snippet))
        if len(hits) >= limit:
            break
    return hits


# ── Agendas ────────────────────────────────────────────────────────────────

# Meeting date as an Arkansas calendar day (meeting_date is timestamptz).
_SM_DAY = "(sm.meeting_date AT TIME ZONE 'America/Chicago')::date"

_MEETING_FILTERS = f"""
      AND (CAST(:jurisdiction AS text) IS NULL OR sm.jurisdiction = :jurisdiction)
      AND (CAST(:d_from AS date) IS NULL OR {_SM_DAY} >= CAST(:d_from AS date))
      AND (CAST(:d_to AS date) IS NULL OR {_SM_DAY} <= CAST(:d_to AS date))
"""


def _meeting_cite(row) -> dict:
    return {
        "meeting_id": str(row["meeting_id"]),
        "arkleg_meeting_id": row["arkleg_meeting_id"],
        "meeting_date": row["meeting_day"].isoformat() if row["meeting_day"] else None,
        "committee": row["committee"],
        "agenda_pdf_url": row["agenda_pdf_url"],
    }


_MEETING_COLS = f"""
    sm.id AS meeting_id, sm.arkleg_meeting_id, sm.agenda_pdf_url,
    {_SM_DAY} AS meeting_day, coalesce(c.name, sm.description) AS committee
"""


def _agenda_meeting_hit(row, snippet: str | None) -> dict:
    return {
        "type": "agenda",
        "id": f"meeting:{row['meeting_id']}",
        "title": row["committee"],
        "snippet": snippet,
        "date": row["meeting_day"],
        "cite": {"agenda_kind": "meeting", **_meeting_cite(row)},
    }


def _agenda_document_hit(row, snippet: str | None) -> dict:
    return {
        "type": "agenda",
        "id": f"document:{row['document_id']}",
        "title": row["label"],
        "snippet": snippet,
        "date": row["meeting_day"],
        "cite": {
            "agenda_kind": "document",
            **_meeting_cite(row),
            "document_id": str(row["document_id"]),
            "document_label": row["label"],
            "document_url": row["url"],
        },
    }


def _agenda_local_hit(row, snippet: str | None) -> dict:
    return {
        "type": "agenda",
        "id": f"local_item:{row['item_id']}",
        "title": row["title_as_posted"],
        "snippet": snippet,
        "date": row["meeting_date"],
        "cite": {
            "agenda_kind": "local_item",
            "local_item_id": str(row["item_id"]),
            "local_meeting_id": str(row["local_meeting_id"]),
            "meeting_date": row["meeting_date"].isoformat(),
            "body": row["body"],
        },
    }


_LOCAL_COLS = """
    li.id AS item_id, li.title_as_posted, li.text_as_posted,
    lm.id AS local_meeting_id, lm.meeting_date, lb.name AS body
"""
_LOCAL_FROM = """
    FROM local_agenda_items li
    JOIN local_meetings lm ON lm.id = li.meeting_id
    JOIN local_bodies lb ON lb.id = lm.body_id
"""
_LOCAL_FILTERS = """
      AND li.kind <> 'procedural'
      AND (CAST(:d_from AS date) IS NULL OR lm.meeting_date >= CAST(:d_from AS date))
      AND (CAST(:d_to AS date) IS NULL OR lm.meeting_date <= CAST(:d_to AS date))
"""


Ranked = list[tuple[bool, date | None, dict]]


def _agenda_params(q: str, terms: list[str], base: dict, limit: int) -> dict:
    return {
        **base,
        "phrase": like_pattern(q.strip()),
        "first_term": terms[0],
        "limit": limit,
    }


async def _keyword_local_items(db, q: str, terms: list[str], base: dict, limit: int) -> Ranked:
    """Docket items, ranked phrase-first then newest."""
    if not terms:
        return []
    params = _agenda_params(q, terms, base, limit)
    hay = "concat_ws(' ', li.section, li.title_as_posted, li.text_as_posted)"
    rows = (
        await db.execute(
            text(
                f"""
                SELECT {_LOCAL_COLS}, ({hay} ILIKE :phrase) AS phrase_hit,
                       {_excerpt_sql('li.text_as_posted')} AS excerpt
                {_LOCAL_FROM}
                WHERE {_terms_sql(hay, terms, params)} {_LOCAL_FILTERS}
                ORDER BY phrase_hit DESC, lm.meeting_date DESC, li.ordinal
                LIMIT :limit
                """
            ),
            params,
        )
    ).mappings().all()
    return [(r["phrase_hit"], r["meeting_date"], _agenda_local_hit(r, r["excerpt"])) for r in rows]


async def _keyword_meetings(db, q: str, terms: list[str], base: dict, limit: int) -> Ranked:
    """Meetings (committee + agenda PDF text), ranked phrase-first then newest."""
    if not terms:
        return []
    params = _agenda_params(q, terms, base, limit)
    hay = "concat_ws(' ', c.name, sm.description, sm.agenda_text)"
    rows = (
        await db.execute(
            text(
                f"""
                SELECT {_MEETING_COLS}, ({hay} ILIKE :phrase) AS phrase_hit,
                       {_excerpt_sql('sm.agenda_text')} AS excerpt
                FROM scheduled_meetings sm
                LEFT JOIN committees c ON c.id = sm.committee_id
                WHERE {_terms_sql(hay, terms, params)} {_MEETING_FILTERS}
                ORDER BY phrase_hit DESC, sm.meeting_date DESC
                LIMIT :limit
                """
            ),
            params,
        )
    ).mappings().all()
    return [(r["phrase_hit"], r["meeting_day"], _agenda_meeting_hit(r, r["excerpt"])) for r in rows]


async def _keyword_documents(db, q: str, terms: list[str], base: dict, limit: int) -> Ranked:
    """Meeting documents (exhibits), ranked phrase-first then newest. The
    slowest keyword stage (a sequential ILIKE over ~20M chars), so it runs in
    its own session alongside everything else."""
    if not terms:
        return []
    params = _agenda_params(q, terms, base, limit)
    hay = "concat_ws(' ', md.label, md.text_content)"
    rows = (
        await db.execute(
            text(
                f"""
                SELECT {_MEETING_COLS}, md.id AS document_id, md.label, md.url,
                       ({hay} ILIKE :phrase) AS phrase_hit,
                       {_excerpt_sql('md.text_content')} AS excerpt
                FROM meeting_documents md
                JOIN scheduled_meetings sm ON sm.id = md.meeting_id
                LEFT JOIN committees c ON c.id = sm.committee_id
                WHERE {_terms_sql(hay, terms, params)} {_MEETING_FILTERS}
                ORDER BY phrase_hit DESC, sm.meeting_date DESC, md.item_order
                LIMIT :limit
                """
            ),
            params,
        )
    ).mappings().all()
    return [
        (r["phrase_hit"], r["meeting_day"], _agenda_document_hit(r, r["excerpt"] or None))
        for r in rows
    ]


def merge_ranked(parts: list[Ranked], limit: int) -> list[dict]:
    """One keyword list from per-source lists: phrase hits first, then newest,
    across every source."""
    ranked = [t for part in parts for t in part]
    ranked.sort(key=lambda t: (not t[0], -(t[1].toordinal() if t[1] else 0)))
    return [hit for _, _, hit in ranked[:limit]]


_AGENDA_SCAN_SQL = text(
    f"""
    SELECT se.kind, se.ref_id, se.content,
           1 - (se.embedding <=> CAST(:qvec AS vector)) AS score
    FROM search_embeddings se
    LEFT JOIN scheduled_meetings sm
      ON se.kind = 'meeting_agenda' AND sm.id = se.ref_id
    LEFT JOIN meeting_documents md
      ON se.kind = 'meeting_document' AND md.id = se.ref_id
    LEFT JOIN scheduled_meetings smd ON smd.id = md.meeting_id
    LEFT JOIN local_agenda_items li
      ON se.kind = 'local_agenda_item' AND li.id = se.ref_id
    LEFT JOIN local_meetings lm ON lm.id = li.meeting_id
    WHERE se.model = :model
      AND se.kind = ANY(:kinds)
      AND coalesce(sm.id, md.id, li.id) IS NOT NULL
      AND (CAST(:jurisdiction AS text) IS NULL OR se.kind = 'local_agenda_item'
           OR coalesce(sm.jurisdiction, smd.jurisdiction) = :jurisdiction)
      AND (CAST(:d_from AS date) IS NULL OR coalesce(
            (coalesce(sm.meeting_date, smd.meeting_date) AT TIME ZONE 'America/Chicago')::date,
            lm.meeting_date) >= CAST(:d_from AS date))
      AND (CAST(:d_to AS date) IS NULL OR coalesce(
            (coalesce(sm.meeting_date, smd.meeting_date) AT TIME ZONE 'America/Chicago')::date,
            lm.meeting_date) <= CAST(:d_to AS date))
    ORDER BY se.embedding <=> CAST(:qvec AS vector)
    LIMIT :probe
    """
)


def verbatim_snippet(body: str, chunk: str) -> str | None:
    """Cut the snippet for a semantic agenda hit from the SOURCE text at the
    matched chunk's offset. agenda_content() only re-cases whole ALL-CAPS
    lines, which keeps length, so offsets line up; if they ever don't (an
    exotic Unicode case change), return no snippet rather than altered text."""
    source = body.strip()
    transformed = agenda_content(body)
    if len(source) != len(transformed):
        return None
    off = transformed.find(chunk)
    if off < 0:
        return None
    return source[off : off + SNIPPET_CHARS]


async def _source_bodies(db, kind: str, ids: list[UUID]) -> dict[UUID, str]:
    if not ids:
        return {}
    rows = (
        await db.execute(
            text(
                f"SELECT ref_id, body FROM ({_AGENDA_SOURCES[kind]}) src "
                "WHERE ref_id = ANY(:ids)"
            ),
            {"ids": ids, "minc": 0},
        )
    ).all()
    return {ref_id: body for ref_id, body in rows}


async def _semantic_agendas(
    db, qvec: str, model: str, base: dict, local: bool, limit: int
) -> list[dict]:
    kinds = ["local_agenda_item"] if local else ["meeting_agenda", "meeting_document"]
    rows = (
        await db.execute(
            _AGENDA_SCAN_SQL,
            {
                "qvec": qvec,
                "model": model,
                "kinds": kinds,
                "jurisdiction": None if local else base["jurisdiction"],
                "d_from": base["d_from"],
                "d_to": base["d_to"],
                "probe": limit * 4,
            },
        )
    ).mappings().all()
    # Best chunk per record, in score order, above the floor.
    best: dict[tuple[str, UUID], str] = {}
    for row in rows:
        if float(row["score"]) < SEMANTIC_FLOORS["agendas"]:
            break
        key = (row["kind"], row["ref_id"])
        if key not in best:
            best[key] = row["content"]
        if len(best) >= limit:
            break
    if not best:
        return []

    by_kind: dict[str, list[UUID]] = {}
    for kind, ref_id in best:
        by_kind.setdefault(kind, []).append(ref_id)

    hydrated: dict[tuple[str, UUID], dict] = {}
    if ids := by_kind.get("meeting_agenda"):
        bodies = await _source_bodies(db, "meeting_agenda", ids)
        for r in (
            await db.execute(
                text(
                    f"""SELECT {_MEETING_COLS} FROM scheduled_meetings sm
                    LEFT JOIN committees c ON c.id = sm.committee_id
                    WHERE sm.id = ANY(:ids)"""
                ),
                {"ids": ids},
            )
        ).mappings():
            key = ("meeting_agenda", r["meeting_id"])
            snippet = verbatim_snippet(bodies.get(r["meeting_id"], ""), best[key])
            hydrated[key] = _agenda_meeting_hit(r, snippet)
    if ids := by_kind.get("meeting_document"):
        bodies = await _source_bodies(db, "meeting_document", ids)
        for r in (
            await db.execute(
                text(
                    f"""SELECT {_MEETING_COLS}, md.id AS document_id, md.label, md.url
                    FROM meeting_documents md
                    JOIN scheduled_meetings sm ON sm.id = md.meeting_id
                    LEFT JOIN committees c ON c.id = sm.committee_id
                    WHERE md.id = ANY(:ids)"""
                ),
                {"ids": ids},
            )
        ).mappings():
            key = ("meeting_document", r["document_id"])
            snippet = verbatim_snippet(bodies.get(r["document_id"], ""), best[key])
            hydrated[key] = _agenda_document_hit(r, snippet)
    if ids := by_kind.get("local_agenda_item"):
        bodies = await _source_bodies(db, "local_agenda_item", ids)
        for r in (
            await db.execute(
                text(f"SELECT {_LOCAL_COLS} {_LOCAL_FROM} WHERE li.id = ANY(:ids)"),
                {"ids": ids},
            )
        ).mappings():
            key = ("local_agenda_item", r["item_id"])
            snippet = verbatim_snippet(bodies.get(r["item_id"], ""), best[key])
            hydrated[key] = _agenda_local_hit(r, snippet)

    return [hydrated[key] for key in best if key in hydrated]


# ── Media (transcripts + moments) ──────────────────────────────────────────


def _transcript_hit(c: dict) -> dict:
    return {
        "type": "transcript",
        "id": f"transcript:{c['hearing_id']}:{c['segment_idx']}",
        "title": c.get("hearing_title"),
        "snippet": c.get("text"),
        "date": c.get("hearing_date"),
        "cite": {
            "hearing_id": c["hearing_id"],
            "segment_idx": c["segment_idx"],
            "start_ms": c["start_ms"],
            "end_ms": c["end_ms"],
            "hearing_date": c.get("hearing_date"),
            "platform_scheduled_meeting_id": c.get("platform_scheduled_meeting_id"),
        },
    }


def _moment_hit(c: dict) -> dict:
    return {
        "type": "moment",
        "id": f"moment:{c['moment_id']}",
        "title": c.get("title"),
        "snippet": c.get("quote"),
        "date": c.get("hearing_date"),
        "cite": {
            "moment_id": c["moment_id"],
            "hearing_id": c["hearing_id"],
            "moment_idx": c["idx"],
            "start_ms": c["start_ms"],
            "end_ms": c["end_ms"],
            "seg_start_idx": c["seg_start_idx"],
            "seg_end_idx": c["seg_end_idx"],
            # The title is model-written and can name a person; a client that
            # must not attribute speech labels the clip by its hearing instead.
            "hearing_title": c.get("hearing_title"),
            "hearing_date": c.get("hearing_date"),
            "platform_scheduled_meeting_id": c.get("platform_scheduled_meeting_id"),
            "video_url": c.get("video_url"),
        },
    }


async def _media_search(payload: dict) -> dict:
    """POST media-api /internal/search over the shared keep-alive client.
    Raises on any failure; the caller marks the media types unavailable."""
    settings = get_settings()
    if not settings.media_api_url or not settings.media_api_internal_token:
        raise RuntimeError("media api not configured")
    resp = await http_client().post(
        f"{settings.media_api_url.rstrip('/')}/internal/search",
        json=payload,
        headers={"Authorization": f"Bearer {settings.media_api_internal_token}"},
        timeout=MEDIA_TIMEOUT_S,
    )
    resp.raise_for_status()
    return resp.json()


# ── Fusion ─────────────────────────────────────────────────────────────────


def fuse(lists: list[tuple[str, list[dict]]]) -> list[dict]:
    """Reciprocal rank fusion over (arm, hits) lists, arm = 'keyword' |
    'semantic'. A hit's score is the sum of 1/(k + rank) over every list it
    appears in. The first-seen payload wins, except that a snippet found by
    another list is grafted onto a snippet-less hit (real substrate text)."""
    merged: dict[str, dict] = {}
    for arm, hits in lists:
        for rank, hit in enumerate(hits, start=1):
            cur = merged.get(hit["id"])
            if cur is None:
                cur = merged[hit["id"]] = {**hit, "score": 0.0, "_arms": set()}
            elif not cur.get("snippet") and hit.get("snippet"):
                cur["snippet"] = hit["snippet"]
            cur["score"] += 1.0 / (RRF_K + rank)
            cur["_arms"].add(arm)
    out = sorted(merged.values(), key=lambda h: (-h["score"], h["id"]))
    for hit in out:
        arms = hit.pop("_arms")
        hit["matched"] = "both" if len(arms) > 1 else next(iter(arms))
    return out


def drop_transcripts_inside_clips(hits: list[dict]) -> list[dict]:
    """A moment IS a span of transcript segments: when the clip is in the
    results, a transcript hit inside its span is the same testimony twice."""
    spans = [
        (h["cite"]["hearing_id"], h["cite"]["seg_start_idx"], h["cite"]["seg_end_idx"])
        for h in hits
        if h["type"] == "moment"
    ]
    if not spans:
        return hits
    return [
        h
        for h in hits
        if h["type"] != "transcript"
        or not any(
            h["cite"]["hearing_id"] == hid and lo <= h["cite"]["segment_idx"] <= hi
            for hid, lo, hi in spans
        )
    ]


def _parse_types(types: str | None) -> list[str]:
    if not types:
        return list(ALL_TYPES)
    wanted = [t.strip().lower() for t in types.split(",") if t.strip()]
    bad = [t for t in wanted if t not in ALL_TYPES]
    if bad or not wanted:
        raise HTTPException(
            status_code=422,
            detail=f"unknown types {bad}; allowed: {','.join(ALL_TYPES)}",
        )
    return [t for t in ALL_TYPES if t in wanted]


async def _embed_or_reason(q: str, budget_s: float) -> tuple[list[float] | None, str | None]:
    settings = get_settings()
    try:
        vec = await asyncio.wait_for(
            embed_query(q), timeout=min(settings.embed_query_timeout_s + 0.5, budget_s)
        )
        return vec, None
    except EmbedUnavailableError as exc:
        if "not configured" in str(exc):
            return None, "semantic search is not configured; keyword results only"
        log.warning("global search: embed failed: %s", exc)
        return None, "semantic search unavailable right now; keyword results only"
    except asyncio.TimeoutError:
        log.warning("global search: embed timed out")
        return None, "semantic search timed out; keyword results only"


async def _in_session(bind, fn, *args, vector: bool = False):
    """Run one stage on its own session (a session runs one query at a time,
    and the stages run concurrently). Vector stages widen the HNSW scan in
    their own transaction first."""
    async with AsyncSession(bind=bind, expire_on_commit=False) as db:
        if vector:
            await widen_vector_scan(db)
        return await fn(db, *args)


def _media_lists(media: dict, arm: str) -> list[tuple[str, list[dict]]]:
    out = []
    for key, build in (("transcripts", _transcript_hit), ("moments", _moment_hit)):
        block = media.get(key)
        if block is not None:
            cands = block.get(arm) or []
            if arm == "semantic":
                cands = [c for c in cands if (c.get("score") or 0.0) >= SEMANTIC_FLOORS[key]]
            out.append((arm, [build(c) for c in cands]))
    return out


GLOBAL_SEARCH_WINDOW_S = 60.0
GLOBAL_SEARCH_PER_IP = 120


def _rate_limit_global_search(request: Request) -> None:
    rate_limits.hit(
        ("global_search", rate_limits.client_ip(request)),
        GLOBAL_SEARCH_WINDOW_S,
        GLOBAL_SEARCH_PER_IP,
        message="Too many searches. Try again in a minute.",
    )


@router.get(
    "/search/global",
    response_model=GlobalSearchOut,
    dependencies=[Depends(_rate_limit_global_search)],
)
async def global_search(
    db: DbSession,
    q: str = Query(..., min_length=2, max_length=500),
    types: str | None = Query(
        None, description="Comma list of bills,agendas,transcripts,moments (default all)."
    ),
    jurisdiction: str | None = Query(
        None,
        description=(
            "Two-letter state (default 'AR'); 'ALL' spans states; 'LOCAL' = "
            "The Docket's local-government records only."
        ),
    ),
    session_code: str | None = Query(None, description="e.g. '2025R'; bills only"),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    limit: int = Query(20, ge=1, le=50),
    budget_ms: int | None = Query(
        None,
        description=(
            f"Request budget in ms ({MIN_BUDGET_MS}-{MAX_BUDGET_MS}); default "
            "settings.global_search_budget_s. Out-of-range values are clamped."
        ),
    ),
    speaker: UUID | None = Query(
        None,
        description=(
            "Legislator id: only transcript lines that person said, under the "
            "public speaker-name bar. Limits the search to transcripts."
        ),
    ),
) -> GlobalSearchOut:
    """Every stage runs concurrently under one budget
    (settings.global_search_budget_s). Keyword stages and the media keyword
    call start at once; the query embeds in parallel, and the vector stages
    start the moment it lands. A stage still running at the deadline is
    cancelled: its type is listed in `unavailable` when nothing else answered
    for it, otherwise the response is `degraded` with the reason."""
    settings = get_settings()
    loop = asyncio.get_running_loop()
    budget_s = settings.global_search_budget_s
    if budget_ms is not None:
        budget_s = min(max(budget_ms, MIN_BUDGET_MS), MAX_BUDGET_MS) / 1000
    deadline = loop.time() + budget_s
    wanted = _parse_types(types)
    if speaker is not None:
        # A clip spans several voices, and bills and agendas have no speaker.
        wanted = ["transcripts"]
    juris = resolve_jurisdiction(jurisdiction)
    local = juris == LOCAL
    terms = query_terms(q)
    model = settings.embed_model
    base = {
        "jurisdiction": juris,
        "session_code": session_code,
        "d_from": date_from,
        "d_to": date_to,
    }
    bind = db.bind
    media_types = [t for t in ("transcripts", "moments") if t in wanted]
    media_base = {
        "q": q,
        "types": media_types,
        "jurisdiction": jurisdiction,
        "date_from": date_from.isoformat() if date_from else None,
        "date_to": date_to.isoformat() if date_to else None,
        "limit": limit,
        "speaker": str(speaker) if speaker else None,
    }

    # (type, arm) -> task. Exact-measure bills ride under ("bills", "exact").
    tasks: dict[tuple[str, str], asyncio.Task] = {}

    def start(key: tuple[str, str], coro) -> None:
        tasks[key] = asyncio.create_task(coro)

    embed_task = asyncio.create_task(_embed_or_reason(q, budget_s - VECTOR_RESERVE_S))
    try:
        if "bills" in wanted and not local:
            if location := parse_code_query(q):
                start(("bills", "code"), _in_session(bind, _code_bills, location, base, limit))
            else:
                start(("bills", "exact"), _in_session(bind, _exact_bills, measure_ids(q), base))
            start(("bills", "keyword"), _in_session(bind, _keyword_bills, q, terms, base, limit))
        if "agendas" in wanted:
            if local:
                start(("agendas", "keyword"), _in_session(bind, _keyword_local_items, q, terms, base, limit))
            else:
                start(("agendas", "keyword"), _in_session(bind, _keyword_meetings, q, terms, base, limit))
                start(("agendas", "keyword_documents"), _in_session(bind, _keyword_documents, q, terms, base, limit))
        if media_types:
            start(("media", "keyword"), _media_search({**media_base, "embedding": None, "model": None}))

        vec, degraded_reason = await embed_task
        if vec is not None:
            qvec = to_vector_literal(vec)
            if "bills" in wanted and not local:
                start(("bills", "semantic"), _in_session(bind, _semantic_bills, qvec, model, base, limit, vector=True))
            if "agendas" in wanted:
                start(("agendas", "semantic"), _in_session(bind, _semantic_agendas, qvec, model, base, local, limit, vector=True))
            if media_types:
                start(
                    ("media", "semantic"),
                    _media_search({**media_base, "embedding": vec, "model": model, "keyword": False}),
                )

        if tasks:
            await asyncio.wait(tasks.values(), timeout=max(0.0, deadline - loop.time()))
    except BaseException:
        embed_task.cancel()
        for t in tasks.values():
            t.cancel()
        raise

    results: dict[tuple[str, str], Any] = {}
    late: list[tuple[str, str]] = []
    failure: BaseException | None = None
    for key, task in tasks.items():
        if not task.done():
            task.cancel()
            late.append(key)
        elif (exc := task.exception()) is not None:
            if key[0] == "media":  # degrade, never 5xx
                log.warning("global search: media-api %s failed: %s", key[1], type(exc).__name__)
                late.append(key)
            else:
                failure = failure or exc
        else:
            results[key] = task.result()
    if failure is not None:
        raise failure
    if late:
        log.warning("global search: past budget or failed: %s", late)

    exact = results.get(("bills", "code"), []) or results.get(("bills", "exact"), [])
    lists: list[tuple[str, list[dict]]] = []
    for arm in ("keyword", "semantic"):
        if ("bills", arm) in results:
            lists.append((arm, results[("bills", arm)]))
    agenda_kw = [results[k] for k in (("agendas", "keyword"), ("agendas", "keyword_documents")) if k in results]
    if agenda_kw:
        lists.append(("keyword", merge_ranked(agenda_kw, limit)))
    if ("agendas", "semantic") in results:
        lists.append(("semantic", results[("agendas", "semantic")]))
    applied = False  # some media arm confirmed the speaker filter
    for arm in ("keyword", "semantic"):
        media = results.get(("media", arm))
        if media is None:
            continue
        if speaker is not None and media.get("speaker") != str(speaker):
            # A media API that predates the filter returns everyone's lines.
            log.warning("global search: media-api ignored the speaker filter (%s)", arm)
            late.append(("media", arm))
            continue
        applied = applied or speaker is not None
        lists.extend(_media_lists(media, arm))
        if arm == "semantic" and media.get("semantic_skipped"):
            log.warning("global search: media skipped semantic: %s", media["semantic_skipped"])
            degraded_reason = "transcript semantic search unavailable; keyword results for transcripts"

    # A type nobody answered for is unavailable; a type that lost only some of
    # its lists is served with what arrived, and the response says so.
    unavailable: list[str] = []
    partial: list[str] = []
    for t in wanted:
        group = "media" if t in media_types else t
        mine = [k for k in tasks if k[0] == group and k[1] != "exact"]
        if not mine:
            continue
        missing = [k for k in mine if k in late]
        if len(missing) == len(mine):
            unavailable.append(t)
        elif missing:
            partial.append(t)
    if partial and degraded_reason is None:
        degraded_reason = f"some {', '.join(partial)} results were too slow and left out"

    fused = fuse(lists)
    exact_ids = {h["id"] for h in exact}
    pinned = []
    for hit in exact:
        twin = next((f for f in fused if f["id"] == hit["id"]), None)
        pinned.append(
            {
                **hit,
                "score": twin["score"] if twin else 0.0,
                "matched": twin["matched"] if twin else "keyword",
                "exact": True,
            }
        )
    rest = [h for h in fused if h["id"] not in exact_ids]
    hits = drop_transcripts_inside_clips(pinned + rest[: limit * 2])[:limit]

    return GlobalSearchOut(
        query=q,
        model=model,
        degraded=degraded_reason is not None,
        degraded_reason=degraded_reason,
        unavailable=unavailable,
        speaker=str(speaker) if applied else None,
        hits=[GlobalHit(**h) for h in hits],
    )
