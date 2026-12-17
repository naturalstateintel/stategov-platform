"""Semantic bill search — pgvector cosine retrieval over bill_embeddings.

GET /api/search/semantic — the substrate half of the app's omni-search
VectorProvider (stategov-app docs/plans/2026-06-23-substrate-search-contract.md,
now real). Hits carry the same bill_id/session_code the app already cites
with, so `[cite:bill:…]` tokens resolve with zero app change.

Degradation contract: 503 whenever the query can't be embedded (endpoint
unconfigured OR Samson unreachable). The app's aggregator treats that as a
degraded provider and falls back to keyword — never an error page and never
fabricated results.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import rate_limits
from ..config import get_settings
from ..db import get_session
from ..semsearch.client import EmbedUnavailableError, embed_query
from ..semsearch.spec import to_vector_literal
from ._jurisdiction import resolve_jurisdiction

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["semantic-search"])

# Vector-scan overshoot: fetch extra rows so per-bill dedupe (a bill can hit on
# both its title and several text chunks) still fills `limit` distinct bills.
PROBE_MULTIPLIER = 6
SNIPPET_CHARS = 280


class SemanticBillHit(BaseModel):
    id: UUID
    bill_id: str
    session_code: str
    jurisdiction: str
    title: str | None
    status: str | None
    disposition: str
    introduced_date: date | None
    last_action_date: datetime | None
    # Cosine similarity in [0,1]-ish (1 = identical direction). Comparable
    # only within a single model — never across models or against keyword
    # scores without the app's blend pass.
    score: float
    # Which corpus row matched: 'title' | 'version_text'.
    matched_on: str
    # For version_text matches: the matched chunk excerpt (real bill text,
    # platform-owned). Title matches carry no snippet — the title IS the hit.
    snippet: str | None = None


class SemanticSearchOut(BaseModel):
    query: str
    model: str
    hits: list[SemanticBillHit]


_SEARCH_SQL = text(
    """
    SELECT b.id, b.bill_id, b.chamber, b.title, b.status, b.disposition,
           b.introduced_date, b.last_action_date,
           s.code AS session_code, s.jurisdiction,
           be.source, be.content,
           1 - (be.embedding <=> CAST(:qvec AS vector)) AS score
    FROM bill_embeddings be
    JOIN bills b ON b.id = be.bill_id
    JOIN sessions s ON s.id = b.session_id
    WHERE be.model = :model
      AND NOT bill_is_hidden(b.id)
      AND (CAST(:jurisdiction AS text) IS NULL OR s.jurisdiction = :jurisdiction)
      AND (CAST(:session_code AS text) IS NULL OR s.code = :session_code)
    ORDER BY be.embedding <=> CAST(:qvec AS vector)
    LIMIT :probe
    """
)


async def widen_vector_scan(db: AsyncSession) -> None:
    """Let a filtered HNSW scan keep going until the page is full.

    pgvector's HNSW index hands back only ef_search (default 40) candidates and
    the WHERE clause filters AFTER that, so a jurisdiction/session/date filter
    can starve the result: "school vouchers" in AR returned 1 hit because the
    40 nearest title vectors were mostly MS (2026-10-20). Iterative scan
    (pgvector 0.8+) resumes the index until enough rows pass the filter;
    strict_order keeps exact distance order. Transaction-local (SET LOCAL).
    """
    # Keep the NVMe-backed planner on the HNSW index instead of flipping to a
    # Parallel Seq Scan + full TOAST vector decompression at default rpc=4.0.
    await db.execute(text("SET LOCAL random_page_cost = 1.1"))
    await db.execute(text("SET LOCAL hnsw.ef_search = 200"))
    await db.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))


SEMANTIC_SEARCH_WINDOW_S = 60.0
SEMANTIC_SEARCH_PER_IP = 60


@router.get("/search/semantic", response_model=SemanticSearchOut)
async def semantic_bill_search(
    request: Request,
    db: DbSession,
    q: str = Query(..., min_length=2, max_length=500),
    jurisdiction: str | None = Query(
        None,
        description=(
            "Two-letter state scope (default 'AR'; 'ALL' spans states — same "
            "semantics as /api/bills)."
        ),
    ),
    session_code: str | None = Query(None, description="e.g. '2025R'"),
    limit: int = Query(10, ge=1, le=50),
) -> SemanticSearchOut:
    rate_limits.hit(
        ("semantic_search", rate_limits.client_ip(request)),
        SEMANTIC_SEARCH_WINDOW_S,
        SEMANTIC_SEARCH_PER_IP,
    )
    settings = get_settings()
    try:
        qvec = await embed_query(q)
    except EmbedUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"semantic search unavailable: {exc}",
        ) from exc

    juris = resolve_jurisdiction(jurisdiction)
    await widen_vector_scan(db)
    rows = (
        await db.execute(
            _SEARCH_SQL,
            {
                "qvec": to_vector_literal(qvec),
                "model": settings.embed_model,
                "jurisdiction": juris,
                "session_code": session_code,
                "probe": limit * PROBE_MULTIPLIER,
            },
        )
    ).mappings()

    # Rows arrive best-first; keep each bill's best-scoring match only.
    hits: list[SemanticBillHit] = []
    seen: set[UUID] = set()
    for row in rows:
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        snippet = None
        if row["source"] == "version_text":
            snippet = row["content"][:SNIPPET_CHARS]
        hits.append(
            SemanticBillHit(
                id=row["id"],
                bill_id=row["bill_id"],
                session_code=row["session_code"],
                jurisdiction=row["jurisdiction"],
                title=row["title"],
                status=row["status"],
                disposition=row["disposition"],
                introduced_date=row["introduced_date"],
                last_action_date=row["last_action_date"],
                score=float(row["score"]),
                matched_on=row["source"],
                snippet=snippet,
            )
        )
        if len(hits) >= limit:
            break

    return SemanticSearchOut(query=q, model=settings.embed_model, hits=hits)
