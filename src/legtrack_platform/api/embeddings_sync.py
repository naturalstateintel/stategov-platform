"""Indexer sync endpoints — the Samson GPU indexer's pull/push contract.

The indexer (infrastructure/samson-indexer/) polls:

  GET  /api/internal/embeddings/pending  → work items (content to embed)
  POST /api/internal/embeddings          → validated vectors, upserted

Both are gated by `x-stateleg-indexer-token` (settings.embed_indexer_token) —
a dedicated secret so the indexer never holds the app-sync token (least
privilege; same 503-when-unconfigured convention as tenant_watch).

Work-item shape is deliberately dumb: the SERVER decides what needs
embedding (missing rows, changed titles, new bill versions) and does all
chunking, so the indexer stays a stateless embed loop. A version-text doc's
chunks are never split across `limit` batches — the push handler writes a
batch in one transaction, so a doc is either fully indexed or not yet.

Agenda kinds (global search, specs/global-search.md) ride the same two
endpoints into `search_embeddings`: 'meeting_agenda' (scheduled meeting +
agenda PDF text), 'meeting_document' (exhibits/attachments text) and
'local_agenda_item' (Docket items). They carry `ref_id` (the source row) and
`source_sha256` (sha of the full pre-chunk text, computed in SQL) instead of
`bill_id`; the indexer passes every item through verbatim, so it needs no
change for new kinds.

Re-embed switch (settings.embed_requeue_before): when set, pending also hands
out existing bill vectors embedded before that time, AFTER all new or changed
content, so a model refresh never starves fresh work. A push rewrites each
row with created_at=now(), which drains it from the requeue set.

Batch size: a pull returns at most `limit` items, except that the first whole
doc of a section may overflow it so a doc longer than the leftover room still
makes progress. Every pull stays within PUSH_MAX_ITEMS, the push cap, so the
indexer can always push back exactly what it pulled.
"""

from __future__ import annotations

import math
import time
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..ai.bill_summary import summary_texts
from ..config import get_settings
from ..db import get_session
from ..semsearch.spec import (
    EMBED_DIMS,
    MAX_CHUNKS_PER_DOC,
    agenda_content,
    bill_title_content,
    chunk_bill_text,
    chunk_text,
    content_sha,
    to_vector_literal,
)

DbSession = Annotated[AsyncSession, Depends(get_session)]


def require_indexer_token(
    x_stateleg_indexer_token: Annotated[str | None, Header()] = None,
) -> None:
    expected = get_settings().embed_indexer_token
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="embedding sync is not configured",
        )
    if x_stateleg_indexer_token != expected:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="invalid indexer token"
        )


router = APIRouter(
    tags=["embeddings-sync"], dependencies=[Depends(require_indexer_token)]
)


BILL_KINDS = ("bill_title", "bill_text")
AGENDA_KINDS = ("meeting_agenda", "meeting_document", "local_agenda_item")

# The push endpoint accepts at most this many items; no pull may exceed it.
PUSH_MAX_ITEMS = 512
assert MAX_CHUNKS_PER_DOC <= PUSH_MAX_ITEMS // 4

# Agendas shorter than this are skipped (same noise floor as version text):
# a near-empty extraction embeds as noise. Keyword search still sees them.
MIN_AGENDA_CHARS = 200

# Change sweep: finding an EDITED agenda source means hashing every source
# text (~20M chars, ~0.25 s of Postgres CPU), so pending does it at most once
# per CHANGE_SWEEP_S per process. Rows with no vector at all are found every
# poll by a cheap anti-join that hashes only the rows it returns. An edited
# agenda re-indexes within this interval instead of within one poll.
CHANGE_SWEEP_S = 900.0
_last_sweep: dict[str, float] = {}


def sweep_due(key: str) -> bool:
    last = _last_sweep.get(key)
    return last is None or time.monotonic() - last >= CHANGE_SWEEP_S


def sweep_done(key: str) -> None:
    _last_sweep[key] = time.monotonic()


class PendingItem(BaseModel):
    kind: str  # BILL_KINDS | AGENDA_KINDS
    bill_id: UUID | None = None
    # Agenda kinds: the source row id + the sha of its full source text.
    ref_id: UUID | None = None
    source_sha256: str | None = None
    doc_id: int | None = None
    chunk_idx: int = 0
    chunk_total: int = 1
    content: str
    content_sha256: str


class PendingOut(BaseModel):
    model: str
    items: list[PendingItem]
    # True when another poll right now would yield more work (drives the
    # indexer's drain-then-sleep loop).
    more: bool


# The bill card's extra parts: the lead sponsor (own-chamber primary first,
# the same pick as api/bills.py) and the newest cited summary. A summary
# written after the card was embedded re-offers the card.
_CARD_JOINS = """
    LEFT JOIN LATERAL (
        SELECT l.full_name
        FROM bill_sponsors bs JOIN legislators l ON l.id = bs.legislator_id
        WHERE bs.bill_id = b.id AND bs.sponsor_type = 'primary'
        ORDER BY (l.chamber = b.chamber) DESC, l.full_name
        LIMIT 1
    ) sp ON true
    LEFT JOIN LATERAL (
        SELECT sm.sentences, sm.generated_at
        FROM bill_summaries sm
        WHERE sm.bill_id = b.id AND sm.status = 'ok'
        ORDER BY sm.generated_at DESC
        LIMIT 1
    ) sm ON true
"""
_CARD_COLS = "b.id, b.bill_id, b.title, b.subtitle, sp.full_name, sm.sentences"

_PENDING_TITLES_SQL = text(
    f"""
    SELECT {_CARD_COLS}
    FROM bills b
    LEFT JOIN bill_embeddings be
      ON be.bill_id = b.id AND be.model = :model
     AND be.source = 'title' AND be.chunk_idx = 0
    {_CARD_JOINS}
    WHERE b.title IS NOT NULL
      AND (be.id IS NULL OR b.updated_at > be.created_at
           OR sm.generated_at > be.created_at)
    ORDER BY b.last_action_date DESC NULLS LAST
    LIMIT :limit
    """
)

# Latest extracted version text per bill (filed_date desc, then created_at) that
# has no embeddings for that doc yet. Very short texts are skipped — the title
# row already covers them and near-empty extractions embed as noise.
_PENDING_TEXTS_SQL = text(
    """
    WITH latest AS (
        SELECT DISTINCT ON (bv.bill_id)
               bv.bill_id, bv.doc_id, bvt.text_content
        FROM bill_versions bv
        JOIN bill_version_texts bvt ON bvt.bill_version_id = bv.id
        WHERE bvt.extract_status = 'ok'
          AND bv.doc_id IS NOT NULL
          AND bvt.char_count >= 200
        ORDER BY bv.bill_id, bv.filed_date DESC NULLS LAST, bv.created_at DESC
    )
    SELECT l.bill_id, l.doc_id, l.text_content
    FROM latest l
    WHERE NOT EXISTS (
        SELECT 1 FROM bill_embeddings be
        WHERE be.bill_id = l.bill_id AND be.model = :model
          AND be.source = 'version_text' AND be.doc_id = l.doc_id
    )
    ORDER BY l.doc_id DESC
    LIMIT :limit
    """
)


# Re-embed switch: rows embedded before :before whose content is otherwise
# current (the queries above own changed content, so these never overlap).
_REQUEUE_TEXTS_SQL = text(
    """
    WITH latest AS (
        SELECT DISTINCT ON (bv.bill_id)
               bv.bill_id, bv.doc_id, bvt.text_content
        FROM bill_versions bv
        JOIN bill_version_texts bvt ON bvt.bill_version_id = bv.id
        WHERE bvt.extract_status = 'ok'
          AND bv.doc_id IS NOT NULL
          AND bvt.char_count >= 200
        ORDER BY bv.bill_id, bv.filed_date DESC NULLS LAST, bv.created_at DESC
    )
    SELECT l.bill_id, l.doc_id, l.text_content
    FROM latest l
    WHERE EXISTS (
        SELECT 1 FROM bill_embeddings be
        WHERE be.bill_id = l.bill_id AND be.model = :model
          AND be.source = 'version_text' AND be.doc_id = l.doc_id
          AND be.created_at < :before
    )
    ORDER BY l.doc_id DESC
    LIMIT :limit
    """
)

# Card change sweep: the timestamps above miss a card that changed by losing a
# part (a withdrawn sponsor, an ok summary replaced by a failed regeneration),
# so on the CHANGE_SWEEP_S cadence every embedded card is rebuilt and re-offered
# when its text no longer matches the stored sha (~10k bills, ~0.2 s).
_SWEEP_TITLES_SQL = text(
    f"""
    SELECT {_CARD_COLS}, be.content_sha256
    FROM bills b
    JOIN bill_embeddings be
      ON be.bill_id = b.id AND be.model = :model
     AND be.source = 'title' AND be.chunk_idx = 0
    {_CARD_JOINS}
    WHERE b.title IS NOT NULL
    ORDER BY b.last_action_date DESC NULLS LAST
    """
)

_REQUEUE_TITLES_SQL = text(
    f"""
    SELECT {_CARD_COLS}
    FROM bills b
    JOIN bill_embeddings be
      ON be.bill_id = b.id AND be.model = :model
     AND be.source = 'title' AND be.chunk_idx = 0
    {_CARD_JOINS}
    WHERE b.title IS NOT NULL
      AND be.created_at < :before
      AND b.updated_at <= be.created_at
      AND (sm.generated_at IS NULL OR sm.generated_at <= be.created_at)
    ORDER BY b.last_action_date DESC NULLS LAST
    LIMIT :limit
    """
)


def doc_fits(n_items: int, n_chunks: int, limit: int, first_in_section: bool) -> bool:
    """Whole-doc batching rule. A doc fits inside `limit`; the first doc of a
    section may overflow `limit` (up to the push cap) so a long doc can't
    starve behind a steady stream of other work."""
    if n_items + n_chunks <= limit:
        return True
    return first_in_section and n_items + n_chunks <= PUSH_MAX_ITEMS


def _text_items(bill_uuid, doc_id: int, chunks: list[str]) -> list[PendingItem]:
    return [
        PendingItem(
            kind="bill_text",
            bill_id=bill_uuid,
            doc_id=doc_id,
            chunk_idx=idx,
            chunk_total=len(chunks),
            content=chunk,
            content_sha256=content_sha(chunk),
        )
        for idx, chunk in enumerate(chunks)
    ]


def _title_item(
    bid, measure: str, title: str, subtitle: str | None, sponsor: str | None = None, sentences=None
) -> PendingItem:
    content = bill_title_content(measure, title, subtitle, sponsor, summary_texts(sentences))
    return PendingItem(
        kind="bill_title", bill_id=bid, content=content, content_sha256=content_sha(content)
    )


async def _changed_cards(db: AsyncSession, model: str, items: list[PendingItem], room: int) -> bool:
    """Add up to `room` embedded cards whose text changed. Returns True when
    more changed cards wait (the sweep then stays due)."""
    if room <= 0 or not sweep_due("bill_title"):
        return False
    have = {i.bill_id for i in items if i.kind == "bill_title"}
    changed = []
    for *card, sha in (await db.execute(_SWEEP_TITLES_SQL, {"model": model})).all():
        if card[0] in have:
            continue
        item = _title_item(*card)
        if item.content_sha256 != sha:
            changed.append(item)
    items.extend(changed[:room])
    if len(changed) <= room:
        sweep_done("bill_title")
        return False
    return True


async def _requeued(db: AsyncSession, model: str, before, items: list[PendingItem], limit: int) -> bool:
    """Fill leftover room with stale vectors (version text first: long chunks
    drift most). Returns True when more requeue work is waiting."""
    room = limit - len(items)
    if room <= 0:
        return True
    text_rows = (
        await db.execute(
            _REQUEUE_TEXTS_SQL, {"model": model, "before": before, "limit": room}
        )
    ).all()
    more = len(text_rows) >= room
    first = True
    for bill_uuid, doc_id, body in text_rows:
        chunks = chunk_bill_text(body)
        if not chunks:
            continue
        if not doc_fits(len(items), len(chunks), limit, first):
            return True
        items.extend(_text_items(bill_uuid, doc_id, chunks))
        first = False

    room = limit - len(items)
    if room <= 0:
        return True
    title_rows = (
        await db.execute(
            _REQUEUE_TITLES_SQL, {"model": model, "before": before, "limit": room}
        )
    ).all()
    items.extend(_title_item(*row) for row in title_rows)
    return more or len(title_rows) >= room


@router.get("/internal/embeddings/pending", response_model=PendingOut)
async def pending_embeddings(
    db: DbSession,
    limit: int = Query(128, ge=1, le=512),
) -> PendingOut:
    model = get_settings().embed_model
    items: list[PendingItem] = []
    # Bills may fill at most 3/4 of the batch so a bill backlog can never
    # starve agenda indexing; agendas take whatever room bills leave.
    bill_cap = limit - limit // 4

    # Titles get at most half the batch so a large title backlog (e.g. the
    # initial backfill) can never starve version-text indexing entirely.
    title_budget = max(1, limit // 2)
    title_rows = (
        await db.execute(
            _PENDING_TITLES_SQL, {"model": model, "limit": title_budget}
        )
    ).all()
    items.extend(_title_item(*row) for row in title_rows)
    more_cards = await _changed_cards(db, model, items, title_budget - len(title_rows))

    # Fill the remainder with version-text docs, whole docs only (atomicity:
    # a doc's chunks always travel in one batch). Always take at least one
    # doc if there's room-zero, so giant docs can't starve forever.
    text_rows = (
        await db.execute(
            _PENDING_TEXTS_SQL, {"model": model, "limit": max(1, limit // 2)}
        )
    ).all()
    more_texts = False
    first = True
    for bill_uuid, doc_id, body in text_rows:
        chunks = chunk_bill_text(body)
        if not chunks:
            continue
        if not doc_fits(len(items), len(chunks), bill_cap, first):
            more_texts = True
            break
        items.extend(_text_items(bill_uuid, doc_id, chunks))
        first = False

    more_agendas = await _pending_agendas(db, model, items, limit)
    more = (
        more_texts
        or more_cards
        or more_agendas
        or len(title_rows) >= title_budget
        or len(text_rows) >= max(1, limit // 2)
    )
    before = get_settings().embed_requeue_before
    if before is not None:
        more = await _requeued(db, model, before, items, limit) or more
    return PendingOut(model=model, items=items, more=more)


# One source query per agenda kind: (ref_id, body, sort key). The body is the
# full source text exactly as composed here; its sha is the change key, so an
# edited agenda PDF, a re-extracted document or a re-posted Docket item
# re-offers on the next poll. Newest first so fresh agendas index first.
_AGENDA_SOURCES: dict[str, str] = {
    "meeting_agenda": """
        SELECT sm.id AS ref_id,
               concat_ws(E'\n',
                   coalesce(c.name, sm.description),
                   to_char(sm.meeting_date AT TIME ZONE 'America/Chicago',
                           'FMMonth FMDD, YYYY'),
                   sm.agenda_text) AS body,
               sm.meeting_date AS sort_at
        FROM scheduled_meetings sm
        LEFT JOIN committees c ON c.id = sm.committee_id
        WHERE sm.agenda_text IS NOT NULL
          AND length(sm.agenda_text) >= :minc
    """,
    "meeting_document": """
        SELECT md.id AS ref_id,
               concat_ws(E'\n', md.label, md.text_content) AS body,
               sm.meeting_date AS sort_at
        FROM meeting_documents md
        JOIN scheduled_meetings sm ON sm.id = md.meeting_id
        WHERE md.extract_status = 'ok' AND md.char_count >= :minc
    """,
    # Procedural items (call to order, prayer, adjourn) are excluded: they are
    # identical across every meeting and only add noise. Docket items are
    # short, so no length floor.
    "local_agenda_item": """
        SELECT li.id AS ref_id,
               concat_ws(E'\n', li.section, li.title_as_posted,
                         li.text_as_posted) AS body,
               lm.meeting_date::timestamptz AS sort_at
        FROM local_agenda_items li
        JOIN local_meetings lm ON lm.id = li.meeting_id
        WHERE li.kind <> 'procedural'
    """,
}


def _pending_agenda_sql(kind: str):
    """Full change check: every source row whose vector is missing or whose
    text hash moved. Hashes the whole source table; see CHANGE_SWEEP_S."""
    return text(
        f"""
        WITH src AS ({_AGENDA_SOURCES[kind]}),
        hashed AS (
            SELECT ref_id, body, sort_at,
                   encode(sha256(convert_to(body, 'UTF8')), 'hex') AS sha
            FROM src
        )
        SELECT h.ref_id, h.body, h.sha
        FROM hashed h
        WHERE NOT EXISTS (
            SELECT 1 FROM search_embeddings se
            WHERE se.kind = :kind AND se.ref_id = h.ref_id
              AND se.model = :model AND se.chunk_idx = 0
              AND se.source_sha256 = h.sha
        )
        ORDER BY h.sort_at DESC NULLS LAST, h.ref_id
        LIMIT :limit
        """
    )


def _missing_agenda_sql(kind: str):
    """Cheap per-poll check: source rows with no vector at all. Only the rows
    returned are hashed."""
    return text(
        f"""
        WITH src AS ({_AGENDA_SOURCES[kind]}),
        cand AS (
            SELECT ref_id, body, sort_at FROM src
            WHERE NOT EXISTS (
                SELECT 1 FROM search_embeddings se
                WHERE se.kind = :kind AND se.ref_id = src.ref_id
                  AND se.model = :model AND se.chunk_idx = 0
            )
            ORDER BY sort_at DESC NULLS LAST, ref_id
            LIMIT :limit
        )
        SELECT ref_id, body, encode(sha256(convert_to(body, 'UTF8')), 'hex') AS sha
        FROM cand
        ORDER BY sort_at DESC NULLS LAST, ref_id
        """
    )


async def _agenda_rows(db: AsyncSession, model: str, kind: str, room: int) -> tuple[list, bool]:
    """Missing rows every poll; edited rows when the change sweep is due.
    Returns (rows, more waiting)."""
    params = {"kind": kind, "model": model, "minc": MIN_AGENDA_CHARS, "limit": room}
    rows = list((await db.execute(_missing_agenda_sql(kind), params)).all())
    if len(rows) >= room:
        return rows, True
    if not sweep_due(kind):
        return rows, False
    full = (await db.execute(_pending_agenda_sql(kind), params)).all()
    seen = {r[0] for r in rows}
    rows += [r for r in full if r[0] not in seen][: room - len(rows)]
    if len(full) < room:
        # The sweep saw every changed row; a full page means more may wait,
        # so the sweep stays due until a poll drains it.
        sweep_done(kind)
        return rows, False
    return rows, True


async def _pending_agendas(
    db: AsyncSession, model: str, items: list[PendingItem], limit: int
) -> bool:
    """Append agenda work items into whatever room `items` leaves (whole docs
    only, same atomicity rule as version text). Returns True when more agenda
    work is waiting."""
    more = False
    for kind in ("local_agenda_item", "meeting_agenda", "meeting_document"):
        room = limit - len(items)
        if room <= 0:
            return True
        rows, kind_more = await _agenda_rows(db, model, kind, room)
        more = more or kind_more
        first = True
        for ref_id, body, sha in rows:
            chunks = chunk_text(agenda_content(body))
            if not chunks:
                continue
            if not doc_fits(len(items), len(chunks), limit, first):
                return True
            first = False
            for idx, chunk in enumerate(chunks):
                items.append(
                    PendingItem(
                        kind=kind,
                        ref_id=ref_id,
                        source_sha256=sha,
                        chunk_idx=idx,
                        chunk_total=len(chunks),
                        content=chunk,
                        content_sha256=content_sha(chunk),
                    )
                )
    return more


class PushItem(BaseModel):
    kind: str
    bill_id: UUID | None = None
    ref_id: UUID | None = None
    source_sha256: str | None = None
    doc_id: int | None = None
    chunk_idx: int = 0
    chunk_total: int = 1
    content: str
    content_sha256: str
    embedding: list[float] = Field(..., min_length=EMBED_DIMS, max_length=EMBED_DIMS)


class PushIn(BaseModel):
    model: str
    items: list[PushItem] = Field(..., max_length=PUSH_MAX_ITEMS)


class PushOut(BaseModel):
    written: int


_UPSERT_SQL = text(
    """
    INSERT INTO bill_embeddings
        (bill_id, source, doc_id, chunk_idx, chunk_total, content,
         content_sha256, model, embedding)
    VALUES
        (:bill_id, :source, :doc_id, :chunk_idx, :chunk_total, :content,
         :sha, :model, CAST(:emb AS vector))
    ON CONFLICT ON CONSTRAINT uq_bill_embeddings_key DO UPDATE SET
        doc_id = EXCLUDED.doc_id,
        chunk_total = EXCLUDED.chunk_total,
        content = EXCLUDED.content,
        content_sha256 = EXCLUDED.content_sha256,
        embedding = EXCLUDED.embedding,
        created_at = now()
    """
)

_PRUNE_STALE_SQL = text(
    """
    DELETE FROM bill_embeddings
    WHERE bill_id = :bill_id AND model = :model AND source = 'version_text'
      AND (doc_id IS DISTINCT FROM :doc_id OR chunk_idx >= :chunk_total)
    """
)


_SEARCH_UPSERT_SQL = text(
    """
    INSERT INTO search_embeddings
        (kind, ref_id, chunk_idx, chunk_total, content, content_sha256,
         source_sha256, model, embedding)
    VALUES
        (:kind, :ref_id, :chunk_idx, :chunk_total, :content, :sha,
         :source_sha, :model, CAST(:emb AS vector))
    ON CONFLICT ON CONSTRAINT uq_search_embeddings_key DO UPDATE SET
        chunk_total = EXCLUDED.chunk_total,
        content = EXCLUDED.content,
        content_sha256 = EXCLUDED.content_sha256,
        source_sha256 = EXCLUDED.source_sha256,
        embedding = EXCLUDED.embedding,
        created_at = now()
    """
)

# A re-chunk that shrinks the doc leaves higher-idx rows behind; drop them.
_SEARCH_PRUNE_SQL = text(
    """
    DELETE FROM search_embeddings
    WHERE kind = :kind AND ref_id = :ref_id AND model = :model
      AND chunk_idx >= :chunk_total
    """
)


@router.post("/internal/embeddings", response_model=PushOut)
async def push_embeddings(payload: PushIn, db: DbSession) -> PushOut:
    for item in payload.items:
        if item.kind not in BILL_KINDS + AGENDA_KINDS:
            raise HTTPException(status_code=422, detail=f"unknown kind {item.kind!r}")
        if item.kind in BILL_KINDS and item.bill_id is None:
            raise HTTPException(status_code=422, detail=f"{item.kind} requires bill_id")
        if item.kind in AGENDA_KINDS and (
            item.ref_id is None or not item.source_sha256
        ):
            raise HTTPException(
                status_code=422,
                detail=f"{item.kind} requires ref_id and source_sha256",
            )
        if item.kind == "bill_text" and item.doc_id is None:
            raise HTTPException(status_code=422, detail="bill_text requires doc_id")
        if not all(math.isfinite(x) for x in item.embedding):
            raise HTTPException(
                status_code=422, detail="embedding contains non-finite values"
            )

    # Prune stale version chunks once per (bill, doc) in the batch, then upsert.
    pruned: set[tuple[UUID, int, int]] = set()
    pruned_search: set[tuple[str, UUID, int]] = set()
    written = 0
    for item in payload.items:
        if item.kind in AGENDA_KINDS:
            skey = (item.kind, item.ref_id, item.chunk_total)
            if skey not in pruned_search:
                pruned_search.add(skey)
                await db.execute(
                    _SEARCH_PRUNE_SQL,
                    {
                        "kind": item.kind,
                        "ref_id": item.ref_id,
                        "model": payload.model,
                        "chunk_total": item.chunk_total,
                    },
                )
            await db.execute(
                _SEARCH_UPSERT_SQL,
                {
                    "kind": item.kind,
                    "ref_id": item.ref_id,
                    "chunk_idx": item.chunk_idx,
                    "chunk_total": item.chunk_total,
                    "content": item.content,
                    "sha": item.content_sha256,
                    "source_sha": item.source_sha256,
                    "model": payload.model,
                    "emb": to_vector_literal(item.embedding),
                },
            )
            written += 1
            continue
        if item.kind == "bill_text":
            key = (item.bill_id, item.doc_id or 0, item.chunk_total)
            if key not in pruned:
                pruned.add(key)
                await db.execute(
                    _PRUNE_STALE_SQL,
                    {
                        "bill_id": item.bill_id,
                        "model": payload.model,
                        "doc_id": item.doc_id,
                        "chunk_total": item.chunk_total,
                    },
                )
        await db.execute(
            _UPSERT_SQL,
            {
                "bill_id": item.bill_id,
                "source": "title" if item.kind == "bill_title" else "version_text",
                "doc_id": item.doc_id,
                "chunk_idx": item.chunk_idx,
                "chunk_total": item.chunk_total,
                "content": item.content,
                "sha": item.content_sha256,
                "model": payload.model,
                "emb": to_vector_literal(item.embedding),
            },
        )
        written += 1
    await db.commit()
    return PushOut(written=written)
