"""Watch-list radar: what the list's keywords hit that the list does not hold yet.

    GET    /api/org/lists/{list_id}/radar           member: keyword hits across four sources
    POST   /api/org/lists/{list_id}/radar/ignore    editor: track or ignore one hit
    DELETE /api/org/lists/{list_id}/radar/ignore    editor: offer a dismissed hit again

Always the session's active organization (a personal workspace gets 403
org_required). A list the organization does not have, or one a scoped viewer
was not given (watch_list_scope.py), is 404 list_not_found.

The keywords are the list's topic follows (tenant_watch_subscriptions with
item_type 'topic', their topic_terms). Their exclude_terms and the list's
muted_terms drop a hit that mentions any of them. Each keyword matches as a
phrase, case-insensitive. The radar reads four sources:

- bills: bills that mention a keyword in their number, title or subtitle and
  are not on the list, acted on within `days` (default 180).
- hearings: scheduled meetings (committee, description, agenda text) and
  committee agenda items (the bill's number, title and subtitle) from `days`
  back to 60 days ahead.
- transcripts_docs: meeting documents (label and extracted text) in the same
  window, and hearing transcript lines from the media service, keyword only,
  bounded by a short timeout. When the media service does not answer,
  `unavailable` names "transcripts" and the rest still returns.
- hits: every item above in one queue, newest first, each with source_type,
  source_id, matched_term, snippet and date. That is the triage queue.

Every item carries a snippet cut from the source text, the character spans of
the keywords in it (`highlights`) and the same snippet as escaped HTML with
<mark> around them (`snippet_html`).

Track and Ignore. POST .../radar/ignore records the hit for the list as
`ignored` or `tracked` (watch_list_keyword_ignores), and the radar never offers
it again. Tracking a bill also means adding it to the list, which the app does
through PUT /api/follows/groups/{id}; a bill on the list is never offered.

Every query is bounded: `limit` rows a source (default 25, at most 100), and
date windows on everything but bills already on the list.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import org_audit
from ..auth import get_clerk_claims
from ..db import get_session
from ..org_roles import Workspace, workspace_for
from ..watch_list_scope import NO_STORE, require_list_visible
from ..watch_terms import context_ok
from . import global_search
from .watch_list_scope import LIST_ID, org_list_ids

logger = logging.getLogger(__name__)

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]

DEFAULT_LIMIT = 25
MAX_LIMIT = 100
MAX_KEYWORDS = 20
MAX_MEDIA_KEYWORDS = 5
SNIPPET_CHARS = 280
LEAD_CHARS = 80
HEARINGS_AHEAD_DAYS = 60
MEDIA_TIMEOUT_S = 3.0
SOURCE_TYPES = ("bill", "hearing", "agenda", "transcript", "document")


def _no_store(response: Response) -> None:
    response.headers.update(NO_STORE)


router = APIRouter(tags=["watch-list-radar"], dependencies=[Depends(_no_store)])

ListId = Annotated[str, Path(pattern=LIST_ID)]


def _err(code: int, key: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=code, detail={"code": key, "message": message}, headers=NO_STORE
    )


async def _member(claims: Claims) -> Workspace:
    ws = await workspace_for(claims)
    if not ws.is_org or not ws.membership_verified:
        raise _err(403, "org_required", "The radar belongs to an organization's watch lists.")
    return ws


Member = Annotated[Workspace, Depends(_member)]


async def _list(db: AsyncSession, ws: Workspace, list_id: str) -> None:
    await require_list_visible(db, ws, list_id)
    if list_id not in await org_list_ids(db, ws.tenant_key):
        raise _err(404, "list_not_found", "That watch list does not exist.")


# ---------------------------------------------------------------------------
# Keywords and snippets
# ---------------------------------------------------------------------------


def _jlist(v: Any) -> list:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return []
    return v if isinstance(v, list) else []


def _clean_terms(raw: Any, cap: int) -> list[str]:
    out: list[str] = []
    for t in raw or []:
        if not isinstance(t, str):
            continue
        v = re.sub(r"\s+", " ", t).strip().lower()[:80]
        if len(v) >= 2 and v not in out:
            out.append(v)
    return out[:cap]


async def list_keywords(
    db: AsyncSession, tenant_key: str, list_id: str
) -> tuple[list[str], list[str], set[str]]:
    """(keywords, excluded terms, bill ids on the list) for one list."""
    rows = (
        await db.execute(
            text(
                """
                SELECT item_type, topic_terms, exclude_terms, bill_id
                FROM tenant_watch_subscriptions
                WHERE tenant_key = :tk AND coalesce(watchlist_id, 'default') = :l
                ORDER BY created_at, id
                """
            ),
            {"tk": tenant_key, "l": list_id},
        )
    ).mappings().all()
    terms: list[str] = []
    excluded: list[str] = []
    bills: set[str] = set()
    for r in rows:
        if r["item_type"] == "topic":
            terms.extend(_jlist(r["topic_terms"]))
            excluded.extend(_jlist(r["exclude_terms"]))
        elif r["item_type"] == "bill" and r["bill_id"] is not None:
            bills.add(str(r["bill_id"]))
    muted = (
        await db.execute(
            text(
                "SELECT muted_terms FROM tenant_watch_groups "
                "WHERE tenant_key = :tk AND watchlist_id = :l"
            ),
            {"tk": tenant_key, "l": list_id},
        )
    ).scalar_one_or_none()
    excluded.extend(_jlist(muted))
    return _clean_terms(terms, MAX_KEYWORDS), _clean_terms(excluded, 50), bills


def _pattern(term: str) -> str:
    return global_search.like_pattern(term)


def highlight(snippet: str | None, terms: list[str]) -> tuple[list[list[int]], str]:
    """Character spans of every keyword in the snippet, merged, and the snippet
    as escaped HTML with <mark> around each span."""
    s = snippet or ""
    low = s.lower()
    spans: list[list[int]] = []
    for t in terms:
        start = low.find(t)
        while start >= 0:
            spans.append([start, start + len(t)])
            start = low.find(t, start + len(t))
    spans.sort()
    merged: list[list[int]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    out, at = [], 0
    for a, b in merged:
        out.append(html.escape(s[at:a]))
        out.append(f"<mark>{html.escape(s[a:b])}</mark>")
        at = b
    out.append(html.escape(s[at:]))
    return merged, "".join(out)


def _cut(textval: str | None, term: str | None) -> str | None:
    """A window of the text around the keyword, whitespace squeezed."""
    if not textval:
        return None
    s = re.sub(r"\s+", " ", textval).strip()
    i = s.lower().find(term) if term else -1
    start = max(i - LEAD_CHARS, 0) if i >= 0 else 0
    piece = s[start : start + SNIPPET_CHARS]
    return ("..." if start > 0 else "") + piece + ("..." if start + SNIPPET_CHARS < len(s) else "")


def _day(v: Any) -> str | None:
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    return v if isinstance(v, str) else None


def _item(
    source_type: str, source_id: str, title: str | None, term: str | None,
    snippet: str | None, when: Any, terms: list[str], **cite: Any,
) -> dict:
    spans, snippet_html = highlight(snippet, terms)
    return {
        "source_type": source_type,
        "source_id": source_id,
        "title": title,
        "matched_term": term,
        "snippet": snippet,
        "snippet_html": snippet_html,
        "highlights": spans,
        "date": _day(when),
        "cite": cite,
    }


# The first keyword (in the list's order) the haystack contains.
_MATCH = """
    CROSS JOIN LATERAL (
        SELECT u.term FROM unnest(CAST(:terms AS text[]), CAST(:pats AS text[]))
               WITH ORDINALITY AS u(term, pat, ord)
        WHERE {hay} ILIKE u.pat ORDER BY u.ord LIMIT 1
    ) m
"""
_EXCLUDE = "AND NOT ({hay} ILIKE ANY(CAST(:ex AS text[])))"


def _params(terms: list[str], excluded: list[str], limit: int, **extra: Any) -> dict:
    return {
        "terms": terms,
        "pats": [_pattern(t) for t in terms],
        "ex": [_pattern(t) for t in excluded],
        "limit": limit,
        **extra,
    }


async def _bills(
    db: AsyncSession, terms: list[str], excluded: list[str], on_list: set[str],
    skip: set[str], since: date, limit: int,
) -> list[dict]:
    hay = "concat_ws(' ', b.bill_id, b.title, b.subtitle)"
    rows = (
        await db.execute(
            text(
                f"""
                SELECT b.id, b.bill_id, b.title, b.subtitle, b.last_action_date,
                       b.introduced_date, s.code AS session_code, s.jurisdiction, m.term
                FROM bills b JOIN sessions s ON s.id = b.session_id
                {_MATCH.format(hay=hay)}
                WHERE NOT (CAST(b.id AS text) = ANY(CAST(:skip AS text[])))
                  AND coalesce(b.last_action_date::date, b.introduced_date::date) >= :since
                  AND NOT bill_is_hidden(b.id)
                  {_EXCLUDE.format(hay=hay)}
                ORDER BY b.last_action_date DESC NULLS LAST, b.bill_id
                LIMIT :limit
                """
            ),
            _params(terms, excluded, limit, skip=sorted(on_list | skip), since=since),
        )
    ).mappings().all()
    out = []
    for r in rows:
        # A generic keyword ("exemptions") needs a specific one beside it.
        if not context_ok(f"{r['title'] or ''} {r['subtitle'] or ''}", r["term"], terms):
            continue
        source = r["title"] if r["term"] in (r["title"] or "").lower() else r["subtitle"]
        out.append(
            _item(
                "bill", str(r["id"]), f"{r['bill_id']}: {r['title']}" if r["title"] else r["bill_id"],
                r["term"], _cut(source or r["title"], r["term"]),
                r["last_action_date"] or r["introduced_date"], terms,
                bill_id=r["bill_id"], session_code=r["session_code"],
                jurisdiction=r["jurisdiction"], ref=f"bill:{r['session_code']}:{r['bill_id']}",
            )
        )
    return out


async def _meetings(
    db: AsyncSession, terms: list[str], excluded: list[str], skip: set[str],
    since: date, until: date, limit: int,
) -> list[dict]:
    hay = "concat_ws(' ', c.name, sm.description, sm.agenda_text)"
    rows = (
        await db.execute(
            text(
                f"""
                SELECT sm.id, sm.arkleg_meeting_id, sm.meeting_date, sm.description,
                       coalesce(c.name, sm.description) AS committee, sm.agenda_pdf_url, m.term,
                       substr(sm.agenda_text,
                              greatest(strpos(lower(sm.agenda_text), m.term) - {LEAD_CHARS}, 1),
                              {SNIPPET_CHARS}) AS excerpt
                FROM scheduled_meetings sm
                LEFT JOIN committees c ON c.id = sm.committee_id
                {_MATCH.format(hay=hay)}
                WHERE sm.meeting_date >= :since AND sm.meeting_date < :until
                  AND NOT (CAST(sm.id AS text) = ANY(CAST(:skip AS text[])))
                  {_EXCLUDE.format(hay=hay)}
                ORDER BY sm.meeting_date DESC
                LIMIT :limit
                """
            ),
            _params(terms, excluded, limit, skip=sorted(skip), since=since, until=until),
        )
    ).mappings().all()
    out = []
    for r in rows:
        snippet = _cut(r["excerpt"], r["term"]) if r["excerpt"] and r["term"] in r["excerpt"].lower() else _cut(r["description"] or r["committee"], r["term"])
        out.append(
            _item(
                "hearing", str(r["id"]), r["committee"], r["term"], snippet, r["meeting_date"],
                terms, meeting_id=str(r["id"]), arkleg_meeting_id=r["arkleg_meeting_id"],
                agenda_pdf_url=r["agenda_pdf_url"],
            )
        )
    return out


async def _agenda_items(
    db: AsyncSession, terms: list[str], excluded: list[str], on_list: set[str],
    skip: set[str], since: date, until: date, limit: int,
) -> list[dict]:
    hay = "concat_ws(' ', b.bill_id, b.title, ca.bill_subtitle)"
    rows = (
        await db.execute(
            text(
                f"""
                SELECT ca.id, ca.meeting_date, ca.bill_subtitle, c.name AS committee,
                       b.id AS bill_uuid, b.bill_id, b.title, s.code AS session_code, m.term
                FROM committee_agendas ca
                JOIN committees c ON c.id = ca.committee_id
                LEFT JOIN bills b ON b.id = ca.bill_id
                LEFT JOIN sessions s ON s.id = b.session_id
                {_MATCH.format(hay=hay)}
                WHERE ca.meeting_date >= :since AND ca.meeting_date < :until
                  AND NOT (CAST(ca.id AS text) = ANY(CAST(:skip AS text[])))
                  AND (ca.bill_id IS NULL OR NOT (CAST(ca.bill_id AS text) = ANY(CAST(:on_list AS text[]))))
                  {_EXCLUDE.format(hay=hay)}
                ORDER BY ca.meeting_date DESC, ca.item_order
                LIMIT :limit
                """
            ),
            _params(terms, excluded, limit, skip=sorted(skip), on_list=sorted(on_list),
                    since=since, until=until),
        )
    ).mappings().all()
    out = []
    for r in rows:
        body = r["bill_subtitle"] if r["term"] in (r["bill_subtitle"] or "").lower() else r["title"]
        label = f"{r['committee']}: {r['bill_id']}" if r["bill_id"] else r["committee"]
        out.append(
            _item(
                "agenda", str(r["id"]), label, r["term"], _cut(body or r["title"], r["term"]),
                r["meeting_date"], terms, committee=r["committee"], bill_id=r["bill_id"],
                session_code=r["session_code"],
                ref=f"bill:{r['session_code']}:{r['bill_id']}" if r["bill_id"] else None,
            )
        )
    return out


async def _documents(
    db: AsyncSession, terms: list[str], excluded: list[str], skip: set[str],
    since: date, until: date, limit: int,
) -> list[dict]:
    hay = "concat_ws(' ', md.label, md.text_content)"
    rows = (
        await db.execute(
            text(
                f"""
                SELECT md.id, md.label, md.url, sm.id AS meeting_id, sm.meeting_date,
                       coalesce(c.name, sm.description) AS committee, m.term,
                       substr(md.text_content,
                              greatest(strpos(lower(md.text_content), m.term) - {LEAD_CHARS}, 1),
                              {SNIPPET_CHARS}) AS excerpt
                FROM meeting_documents md
                JOIN scheduled_meetings sm ON sm.id = md.meeting_id
                LEFT JOIN committees c ON c.id = sm.committee_id
                {_MATCH.format(hay=hay)}
                WHERE sm.meeting_date >= :since AND sm.meeting_date < :until
                  AND NOT (CAST(md.id AS text) = ANY(CAST(:skip AS text[])))
                  {_EXCLUDE.format(hay=hay)}
                ORDER BY sm.meeting_date DESC, md.item_order
                LIMIT :limit
                """
            ),
            _params(terms, excluded, limit, skip=sorted(skip), since=since, until=until),
        )
    ).mappings().all()
    return [
        _item(
            "document", str(r["id"]), r["label"], r["term"],
            _cut(r["excerpt"], r["term"]) if r["excerpt"] else _cut(r["label"], r["term"]),
            r["meeting_date"], terms, meeting_id=str(r["meeting_id"]), committee=r["committee"],
            document_url=r["url"],
        )
        for r in rows
    ]


async def _transcripts(
    terms: list[str], excluded: list[str], skip: set[str], since: date, limit: int,
) -> list[dict]:
    """Hearing transcript lines from the media service, keyword only. Raises
    when the service is not configured or does not answer in time."""

    async def one(term: str) -> list[tuple[str, dict]]:
        body = await global_search._media_search({
            "q": term, "types": ["transcripts"], "jurisdiction": None,
            "date_from": since.isoformat(), "date_to": None, "limit": limit,
            "speaker": None, "embedding": None, "model": None,
        })
        block = (body or {}).get("transcripts") or {}
        return [(term, c) for c in (block.get("keyword") or [])]

    batches = await asyncio.wait_for(
        asyncio.gather(*(one(t) for t in terms[:MAX_MEDIA_KEYWORDS])), timeout=MEDIA_TIMEOUT_S
    )
    out: dict[str, dict] = {}
    for batch in batches:
        for term, c in batch:
            sid = f"{c.get('hearing_id')}:{c.get('segment_idx')}"
            line = c.get("text") or ""
            if sid in out or sid in skip or any(x in line.lower() for x in excluded):
                continue
            out[sid] = _item(
                "transcript", sid, c.get("hearing_title"), term, _cut(line, term),
                c.get("hearing_date"), terms, hearing_id=c.get("hearing_id"),
                segment_idx=c.get("segment_idx"), start_ms=c.get("start_ms"),
                end_ms=c.get("end_ms"),
                platform_scheduled_meeting_id=c.get("platform_scheduled_meeting_id"),
            )
    return sorted(out.values(), key=lambda h: h["date"] or "", reverse=True)[:limit]


async def _dismissed(db: AsyncSession, tenant_key: str, list_id: str) -> dict[str, set[str]]:
    rows = (
        await db.execute(
            text(
                "SELECT source_type, source_id FROM watch_list_keyword_ignores "
                "WHERE tenant_key = :tk AND list_id = :l"
            ),
            {"tk": tenant_key, "l": list_id},
        )
    ).all()
    out: dict[str, set[str]] = {t: set() for t in SOURCE_TYPES}
    for t, sid in rows:
        out.setdefault(t, set()).add(sid)
    return out


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/org/lists/{list_id}/radar")
async def get_radar(
    list_id: ListId,
    ws: Member,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    days: Annotated[int, Query(ge=1, le=730)] = 180,
) -> dict:
    await _list(db, ws, list_id)
    terms, excluded, on_list = await list_keywords(db, ws.tenant_key, list_id)
    out: dict[str, Any] = {
        "list_id": list_id,
        "keywords": terms,
        "excluded_terms": excluded,
        "generated_at": datetime.now(UTC).isoformat(),
        "unavailable": [],
        "bills": [],
        "hearings": [],
        "transcripts_docs": [],
        "hits": [],
        "dismissed": 0,
    }
    if not terms:
        return out
    gone = await _dismissed(db, ws.tenant_key, list_id)
    out["dismissed"] = sum(len(v) for v in gone.values())
    today = datetime.now(UTC).date()
    since = today - timedelta(days=days)
    until = today + timedelta(days=HEARINGS_AHEAD_DAYS + 1)
    out["bills"] = await _bills(db, terms, excluded, on_list, gone["bill"], since, limit)
    hearings = await _meetings(db, terms, excluded, gone["hearing"], since, until, limit)
    hearings += await _agenda_items(db, terms, excluded, on_list, gone["agenda"], since, until, limit)
    out["hearings"] = _newest(hearings)[:limit]
    docs = await _documents(db, terms, excluded, gone["document"], since, until, limit)
    try:
        docs += await _transcripts(terms, excluded, gone["transcript"], since, limit)
    except Exception as exc:
        logger.info("radar: transcripts unavailable: %s", type(exc).__name__)
        out["unavailable"].append("transcripts")
    out["transcripts_docs"] = _newest(docs)[:limit]
    out["hits"] = _newest([*out["bills"], *out["hearings"], *out["transcripts_docs"]])
    return out


def _newest(items: list[dict]) -> list[dict]:
    return sorted(items, key=lambda h: (h["date"] or "", h["source_id"]), reverse=True)


class DismissIn(BaseModel):
    source_type: Literal["bill", "hearing", "agenda", "transcript", "document"]
    source_id: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9_.:-]+$")
    action: Literal["ignore", "track"] = "ignore"
    matched_term: str | None = Field(default=None, max_length=80)


@router.post("/org/lists/{list_id}/radar/ignore")
async def dismiss(list_id: ListId, body: DismissIn, ws: Member, db: DbSession) -> dict:
    ws.require("editor")
    await _list(db, ws, list_id)
    action = "tracked" if body.action == "track" else "ignored"
    await db.execute(
        text(
            """
            INSERT INTO watch_list_keyword_ignores
                (tenant_key, list_id, source_type, source_id, action, matched_term, created_by)
            VALUES (:tk, :l, :t, :s, :a, :m, :by)
            ON CONFLICT (tenant_key, list_id, source_type, source_id) DO UPDATE
               SET action = EXCLUDED.action, matched_term = EXCLUDED.matched_term,
                   created_by = EXCLUDED.created_by, created_at = now()
            """
        ),
        {"tk": ws.tenant_key, "l": list_id, "t": body.source_type, "s": body.source_id,
         "a": action, "m": body.matched_term, "by": ws.user_id},
    )
    await org_audit.record(
        db, ws.tenant_key, ws.user_id, "list.radar.dismiss", role=ws.role,
        object_type="list", object_id=list_id,
        detail={"source_type": body.source_type, "source_id": body.source_id, "action": action},
    )
    await db.commit()
    return {"ok": True, "list_id": list_id, "source_type": body.source_type,
            "source_id": body.source_id, "action": action}


@router.delete("/org/lists/{list_id}/radar/ignore")
async def restore(
    list_id: ListId,
    ws: Member,
    db: DbSession,
    source_type: Annotated[Literal["bill", "hearing", "agenda", "transcript", "document"], Query()],
    source_id: Annotated[str, Query(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9_.:-]+$")],
) -> dict:
    ws.require("editor")
    await _list(db, ws, list_id)
    gone = (
        await db.execute(
            text(
                "DELETE FROM watch_list_keyword_ignores WHERE tenant_key = :tk AND list_id = :l "
                "AND source_type = :t AND source_id = :s"
            ),
            {"tk": ws.tenant_key, "l": list_id, "t": source_type, "s": source_id},
        )
    ).rowcount
    if gone:
        await org_audit.record(
            db, ws.tenant_key, ws.user_id, "list.radar.restore", role=ws.role,
            object_type="list", object_id=list_id,
            detail={"source_type": source_type, "source_id": source_id},
        )
    await db.commit()
    return {"ok": True, "restored": bool(gone)}
