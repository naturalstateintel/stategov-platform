"""Core AI content routes that are not tied to one record type.

GET /api/search/global/summary  cited summary of a global search, apart from
                                the results so they never wait for it
GET /api/ai/status              per-feature budget state for the ops board

The bill summary route lives with the other bill routes
(GET /api/bills/{bill_id}/summary). Spec: specs/core-ai-content.md.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from .. import rate_limits
from ..ai import budget
from ..ai.search_summary import cache_key, summary_for_search
from ..db import get_session
from .global_search import global_search

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["ai-content"])

# Hits the summary is built from; the grounding uses the top few with text.
SUMMARY_SEARCH_LIMIT = 12


SEARCH_SUMMARY_WINDOW_S = 60.0
SEARCH_SUMMARY_READ_PER_IP = 60
SEARCH_SUMMARY_PER_IP = 10


def _rate_limit_search_summary_read(request: Request) -> None:
    rate_limits.hit(
        ("search_summary_read", rate_limits.client_ip(request)),
        SEARCH_SUMMARY_WINDOW_S,
        SEARCH_SUMMARY_READ_PER_IP,
        message="Too many search summary requests. Try again in a minute.",
    )


@router.get(
    "/search/global/summary",
    dependencies=[Depends(_rate_limit_search_summary_read)],
)
async def global_search_summary(
    request: Request,
    db: DbSession,
    q: str = Query(..., min_length=2, max_length=500),
    types: str | None = Query(None),
    jurisdiction: str | None = Query(None),
    session_code: str | None = Query(None),
    date_from: date | None = Query(None),  # noqa: B008
    date_to: date | None = Query(None),  # noqa: B008
) -> dict:
    """Same filters as /api/search/global. `summary` is null whenever there is
    nothing to show (too few results, nothing survived the citation check, the
    week's cap is spent, or the model failed); the results stand alone.
    Each citation carries the `hit_id`, `type` and `cite` of the result it
    points at, so an app can link it like the result row itself."""
    key = cache_key(q, types, jurisdiction, session_code, date_from, date_to)
    ip = rate_limits.client_ip(request)

    async def run_search() -> list[dict]:
        # Charge the tighter uncached generation cap only on cache miss, before
        # running the global-search fan-out or calling OpenRouter.
        rate_limits.hit(
            ("search_summary", ip),
            SEARCH_SUMMARY_WINDOW_S,
            SEARCH_SUMMARY_PER_IP,
            message="Too many search summaries. Try again in a minute.",
        )
        out = await global_search(
            db,
            q=q,
            types=types,
            jurisdiction=jurisdiction,
            session_code=session_code,
            date_from=date_from,
            date_to=date_to,
            limit=SUMMARY_SEARCH_LIMIT,
            # A direct call gets no FastAPI defaults: pass every Query param.
            budget_ms=None,
            speaker=None,
        )
        return [h.model_dump(mode="json") for h in out.hits]

    payload, _reason = await summary_for_search(db, key=key, q=q, run_search=run_search)
    return {"query": q, "summary": payload}


@router.get("/ai/status")
async def ai_status(db: DbSession) -> dict:
    """Budget and failure flags per feature (no dollar amounts). Watched by
    stategov-ops: `near` at 80% of the week's budget, `reached` once
    generation stopped at it, `failing` when most recent calls failed."""
    return await budget.status(db)
