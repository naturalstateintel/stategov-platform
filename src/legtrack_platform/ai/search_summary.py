"""Cited AI summary for a global search, served apart from the results.

Spec: specs/core-ai-content.md (Search summary). Ported from the legacy app's
omni-search summary (stategov-app src/server/omni-search/summary.ts):
- built ONLY from the results of the same search, so nothing in it is
  something the user could not click on below it;
- every sentence cites the result it came from, checked in code
  (citecheck.py), and a result the summary cites is returned with it;
- cached in the core, so the same search asked again within the TTL costs
  nothing, and a hard weekly cap plus a per-minute ceiling;
- its own key (OPENROUTER_SEARCH_SUMMARY_API_KEY), no fallback.

Latency: this runs on its own endpoint (GET /api/search/global/summary). The
plain results endpoint never waits for it; apps ask for the summary after (or
alongside) the results and show the card only when it arrives.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..models import SearchSummary
from . import budget
from .citecheck import check_sentences
from .openrouter import OpenRouterError, chat, estimate_cost, last_json_object

log = logging.getLogger(__name__)

LABEL = "AI summary"
MAX_HITS = 8
MIN_HITS = 2
SNIPPET_CHARS = 320
MAX_TOKENS = 450

SYSTEM_PROMPT = (
    "You are a neutral legislative analyst. Using ONLY the RESULTS, summarize "
    "what they show about the user's search in 2 to 4 short sentences (under "
    "700 characters in all). No outside knowledge, no guesses, no advocacy, no "
    "predictions, no recommendations, and never describe anyone's motives or "
    "tone. Prefer the most substantive results; do not list everything. Quote "
    "only words that appear in a result. Every number and date you state must "
    "appear in the results you cite. Do not use em dashes. "
    'Reply with JSON only: {"sentences": [{"text": "...", "cites": ["r1"]}]}. '
    "Each sentence lists the ids (in square brackets) of the results that "
    "support it; every sentence needs at least one. If the RESULTS do not "
    'support a meaningful summary, reply {"sentences": []}.'
)

_TYPE_WORD = {"bill": "BILL", "agenda": "MEETING", "transcript": "TRANSCRIPT", "moment": "CLIP"}


def cache_key(
    q: str,
    types: str | None,
    jurisdiction: str | None,
    session_code: str | None,
    date_from: date | None,
    date_to: date | None,
) -> str:
    norm = {
        "q": " ".join(q.lower().split()),
        "types": ",".join(sorted(t.strip() for t in (types or "").split(",") if t.strip())),
        "j": (jurisdiction or "").upper(),
        "s": session_code or "",
        "f": date_from.isoformat() if date_from else "",
        "t": date_to.isoformat() if date_to else "",
    }
    return hashlib.sha256(json.dumps(norm, sort_keys=True).encode()).hexdigest()


def build_grounding(hits: list[dict]) -> tuple[str, dict[str, str], dict[str, dict]]:
    """(record, sources, citations) from the top hits that carry text."""
    rows: list[str] = []
    sources: dict[str, str] = {}
    citations: dict[str, dict] = {}
    n = 0
    for hit in hits:
        if n >= MAX_HITS:
            break
        title = (hit.get("title") or "").strip()
        snippet = " ".join((hit.get("snippet") or "").split())[:SNIPPET_CHARS]
        if not title and not snippet:
            continue
        n += 1
        rid = f"r{n}"
        when = hit.get("date")
        when_s = when.isoformat() if isinstance(when, date) else (str(when) if when else "")
        body = " ".join(x for x in (title, f"({when_s})" if when_s else "", f'"{snippet}"' if snippet else "") if x)
        sources[rid] = " ".join(x for x in (title, when_s, snippet) if x)
        citations[rid] = {
            "id": rid,
            "type": hit["type"],
            "hit_id": hit["id"],
            "title": hit.get("title"),
            "date": when_s or None,
            "cite": hit.get("cite"),
        }
        rows.append(f"[{rid}] {_TYPE_WORD.get(hit['type'], hit['type'].upper())}: {body}")
    return "\n".join(rows), sources, citations


# Process-wide ceiling on new generations per minute (cache hits are free).
_recent: deque[float] = deque()
_inflight: dict[str, asyncio.Lock] = {}


def _rate_ok() -> bool:
    limit = get_settings().search_summary_max_per_minute
    now = time.monotonic()
    while _recent and now - _recent[0] > 60:
        _recent.popleft()
    if len(_recent) >= limit:
        return False
    _recent.append(now)
    return True


async def _cached(db: AsyncSession, key: str) -> SearchSummary | None:
    return (
        await db.execute(
            select(SearchSummary).where(
                SearchSummary.cache_key == key,
                SearchSummary.expires_at > datetime.now(UTC),
            )
        )
    ).scalar_one_or_none()


async def _store(db: AsyncSession, key: str, q: str, status: str, payload: dict | None, model: str) -> None:
    now = datetime.now(UTC)
    values = {
        "cache_key": key,
        "query": q[:500],
        "status": status,
        "payload": payload,
        "model": model,
        "created_at": now,
        "expires_at": now + timedelta(seconds=get_settings().search_summary_ttl_s),
    }
    stmt = pg_insert(SearchSummary).values(**values)
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=["cache_key"], set_={k: stmt.excluded[k] for k in values if k != "cache_key"}
        )
    )
    # Expired rows are dead weight; clear a few on every write.
    await db.execute(
        delete(SearchSummary).where(SearchSummary.expires_at < now - timedelta(days=1))
    )
    await db.commit()


SearchFn = Callable[[], Awaitable[list[dict]]]


async def summary_for_search(
    db: AsyncSession,
    *,
    key: str,
    q: str,
    run_search: SearchFn,
    client: httpx.AsyncClient | None = None,
) -> tuple[dict | None, str | None]:
    """(payload, reason). payload None means show no card; reason says why
    (for logs and tests, never shown as content)."""
    s = get_settings()
    if not s.openrouter_search_summary_api_key:
        return None, "off"
    hit = await _cached(db, key)
    if hit is not None:
        return (hit.payload if hit.status == "ok" else None), ("cached" if hit.status == "ok" else "no_summary")

    # Give the pooled connection back before waiting on a twin request's
    # generation; the session reconnects when the lock holder is done.
    await db.rollback()
    lock = _inflight.setdefault(key, asyncio.Lock())
    try:
        async with lock:
            return await _generate(db, key=key, q=q, run_search=run_search, client=client)
    finally:
        if _inflight.get(key) is lock and not lock.locked():
            _inflight.pop(key, None)


async def _generate(
    db: AsyncSession,
    *,
    key: str,
    q: str,
    run_search: SearchFn,
    client: httpx.AsyncClient | None,
) -> tuple[dict | None, str | None]:
    s = get_settings()
    hit = await _cached(db, key)  # a twin request may have just made it
    if hit is not None:
        return (hit.payload if hit.status == "ok" else None), "cached"
    hits = await run_search()
    record, sources, citations = build_grounding(hits)
    if len(sources) < MIN_HITS:
        return None, "thin"
    if not _rate_ok():
        return None, "rate_limited"
    user = f'SEARCH: "{q}"\n\nRESULTS:\n{record}'
    est = estimate_cost(s.search_summary_model, len(SYSTEM_PROMPT) + len(user), MAX_TOKENS)
    res = await budget.reserve(db, budget.SEARCH_SUMMARY, est)
    if res is None:
        return None, "budget"
    # Everything above only read. Hold no pooled connection across the model
    # call, which can take up to its 30 s timeout.
    await db.rollback()
    try:
        own_client = client is None
        c = client or httpx.AsyncClient()
        try:
            out = await chat(
                c,
                api_key=s.openrouter_search_summary_api_key,
                model=s.search_summary_model,
                system=SYSTEM_PROMPT,
                user=user,
                max_tokens=MAX_TOKENS,
                timeout_s=30.0,
            )
        finally:
            if own_client:
                await c.aclose()
    except OpenRouterError as exc:
        log.warning("search summary: model call failed: %s", exc)
        await budget.record(db, budget.SEARCH_SUMMARY, model=s.search_summary_model, cost_usd=0, ok=False, ref=f"search:{key[:16]}", error=str(exc))
        return None, "error"
    finally:
        budget.release(res)
    await budget.record(
        db, budget.SEARCH_SUMMARY, model=s.search_summary_model, cost_usd=out.cost_usd,
        prompt_tokens=out.prompt_tokens, completion_tokens=out.completion_tokens, ref=f"search:{key[:16]}",
    )
    try:
        raw = last_json_object(out.content).get("sentences")
    except ValueError:
        raw = []
    kept = check_sentences(raw, sources, max_sentences=4, max_chars=800)
    if not kept:
        await _store(db, key, q, "none", None, s.search_summary_model)
        return None, "no_summary"
    used: list[str] = []
    for sent in kept:
        for cid in sent["cites"]:
            if cid not in used:
                used.append(cid)
    payload: dict[str, Any] = {
        "label": LABEL,
        "generated_at": datetime.now(UTC).isoformat(),
        "model": s.search_summary_model,
        "sentences": kept,
        "citations": [citations[c] for c in used],
    }
    await _store(db, key, q, "ok", payload, s.search_summary_model)
    return payload, None
