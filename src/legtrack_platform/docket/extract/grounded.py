"""The grounded LLM extractor (plan 2.3): one stored document in, one
``MeetingRecord`` of checked facts out.

Dark. Nothing in ingest calls it, and it makes no model call unless
``DOCKET_EXTRACT_SHADOW=1``. Its only key on OpenRouter is the extract lane
(``OPENROUTER_DOCKET_EXTRACT_API_KEY``); it refuses the production key. A
local OpenAI-compatible server (``DOCKET_EXTRACT_BASE_URL``) needs no key.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import httpx
from pydantic import ValidationError

from .checker import (
    CheckContext,
    ChunkCheck,
    TextIndex,
    check_chunk,
    motion_result_problem,
    vote_problems,
)
from .prompt import PROMPT_SHA, SYSTEM, USER
from .schema import CheckedItem, MeetingRecord, RawExtraction, ReviewItem, Usage, output_schema

log = logging.getLogger(__name__)

OPENROUTER_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "anthropic/claude-haiku-5.5"

# A document longer than this is cut to the pages that read like minutes.
SELECT_OVER_CHARS = 40_000
# Text per model call. About 6,000 tokens; small enough for a 32k local model.
CHUNK_CHARS = 24_000
# Pages that record a decision.
MINUTES_MARK = re.compile(
    r"\b(motion|moved|second(?:ed)?|roll call|carri(?:ed|es)|yeas?|ayes?|nays?|voted?|unanimous\w*)\b",
    re.I,
)


@dataclass(frozen=True)
class StoredDoc:
    id: str
    sha256: str | None
    kind: str
    url: str
    text: str


@dataclass(frozen=True)
class KnownItem:
    key: str
    number: str | None
    title: str


@dataclass(frozen=True)
class BodyContext:
    slug: str
    name: str
    kind: str
    seat_count: int | None
    roster: tuple[str, ...]
    meeting_id: str | None
    meeting_date: str | None
    items: tuple[KnownItem, ...] = ()


class Extractor(Protocol):
    """Reads one stored document for one meeting. ``method`` is written on
    every fact: ``parser:<name>@<version>`` or ``llm:<model>@<prompt sha>``."""

    method: str

    async def extract(self, doc: StoredDoc, ctx: BodyContext) -> MeetingRecord: ...


# ---------------------------------------------------------------------------
# Pages and chunks
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Unit:
    """A page (``page`` set) or, for text with no page breaks, a slice."""

    page: int | None
    start: int
    end: int


def units(index: TextIndex) -> list[Unit]:
    text = index.text
    if index.pages > 1:
        return [Unit(p, *index.page_span(p)) for p in range(1, index.pages + 1)]
    out, start = [], 0
    while start < len(text):
        end = min(len(text), start + CHUNK_CHARS // 4)
        if end < len(text):
            nl = text.rfind("\n", start + CHUNK_CHARS // 8, end)
            end = nl + 1 if nl != -1 else end
        out.append(Unit(None, start, end))
        start = end
    return out


def plan_chunks(index: TextIndex) -> list[list[Unit]]:
    """The units to read, grouped into model calls. A long document (a whole
    packet) keeps only units that read like minutes; a short one is read whole."""
    all_units = [u for u in units(index) if index.text[u.start : u.end].strip()]
    if len(index.text) > SELECT_OVER_CHARS:
        all_units = [u for u in all_units if MINUTES_MARK.search(index.text[u.start : u.end])]
    chunks: list[list[Unit]] = []
    size = 0
    for u in all_units:
        n = u.end - u.start
        if chunks and size + n <= CHUNK_CHARS:
            chunks[-1].append(u)
            size += n
        else:
            chunks.append([u])
            size = n
    return chunks


def render_text(index: TextIndex, chunk: list[Unit]) -> str:
    parts = []
    for u in chunk:
        body = index.text[u.start : u.end]
        parts.append(f"[[page {u.page}]]\n{body}" if u.page is not None else body)
    return "\n".join(parts)


def render_user(ctx: BodyContext, index: TextIndex, chunk: list[Unit]) -> str:
    items = "\n".join(
        f"{it.key} | {it.number or ''} | {' '.join(it.title.split())[:220]}" for it in ctx.items
    )
    pages = [u.page for u in chunk if u.page is not None]
    if pages:
        note = f", pages {pages[0]} to {pages[-1]} of {index.pages}"
        if len(pages) != pages[-1] - pages[0] + 1:
            note += " (pages that record no motion or vote are left out)"
    else:
        note = ""
    return USER.format(
        body_name=ctx.name,
        body_kind=ctx.kind,
        seats=ctx.seat_count if ctx.seat_count is not None else "unknown",
        roster=", ".join(ctx.roster) or "(none on file)",
        meeting_date=ctx.meeting_date or "unknown date",
        items=items or "(none; give item_key null and copy each title)",
        page_note=note,
        text=render_text(index, chunk),
    )


# ---------------------------------------------------------------------------
# Model client
# ---------------------------------------------------------------------------


class ExtractDisabledError(RuntimeError):
    """DOCKET_EXTRACT_SHADOW is not 1, or the only key on offer is not the
    extract lane's."""


@dataclass
class ModelConfig:
    base_url: str
    model: str
    api_key: str
    response_format: str  # json_schema | json_object
    max_tokens: int = 12_000
    timeout: float = 600.0

    @property
    def openrouter(self) -> bool:
        return "openrouter.ai" in self.base_url

    @classmethod
    def from_env(cls, settings) -> ModelConfig:
        if os.environ.get("DOCKET_EXTRACT_SHADOW") != "1":
            raise ExtractDisabledError("set DOCKET_EXTRACT_SHADOW=1 to run the grounded extractor")
        base = os.environ.get("DOCKET_EXTRACT_BASE_URL", OPENROUTER_URL).rstrip("/")
        model = os.environ.get("DOCKET_EXTRACT_MODEL", DEFAULT_MODEL)
        if "openrouter.ai" in base:
            key = settings.docket_key("extract")
            if not key:
                raise ExtractDisabledError("OPENROUTER_DOCKET_EXTRACT_API_KEY is not set")
            shared = {settings.openrouter_docket_api_key, settings.openrouter_api_key} - {""}
            if key in shared:
                raise ExtractDisabledError(
                    "the extract key must not be the production or shared key"
                )
        else:
            key = os.environ.get("DOCKET_EXTRACT_API_KEY", "local")
        fmt = os.environ.get(
            "DOCKET_EXTRACT_RESPONSE_FORMAT",
            "json_object" if "openrouter.ai" in base else "json_schema",
        )
        return cls(base_url=base, model=model, api_key=key, response_format=fmt)


@dataclass
class Reply:
    obj: dict | None
    content: str
    usage: Usage
    error: str | None = None


def last_object(content: str) -> dict | None:
    decoder = json.JSONDecoder()
    found = None
    i = content.find("{")
    while i != -1:
        try:
            obj, end = decoder.raw_decode(content, i)
        except ValueError:
            i = content.find("{", i + 1)
            continue
        if isinstance(obj, dict):
            found = obj
        i = content.find("{", end)
    return found


class ModelClient:
    def __init__(
        self, cfg: ModelConfig, http: httpx.AsyncClient, cache_dir: Path | None = None
    ) -> None:
        self.cfg = cfg
        self.http = http
        self.cache_dir = cache_dir

    def _payload(self, system: str, user: str) -> dict:
        payload: dict = {
            "model": self.cfg.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0,
            "max_tokens": self.cfg.max_tokens,
        }
        if self.cfg.response_format == "json_schema":
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "meeting_record", "schema": output_schema()},
            }
        else:
            payload["response_format"] = {"type": "json_object"}
        if self.cfg.openrouter:
            payload["reasoning"] = {"enabled": False}
            payload["provider"] = {"data_collection": "deny"}
        else:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        return payload

    async def complete(self, system: str, user: str) -> Reply:
        payload = self._payload(system, user)
        cache = None
        if self.cache_dir is not None:
            h = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
            cache = self.cache_dir / f"{h}.json"
            if cache.exists():
                return _reply(json.loads(cache.read_text()), 0.0)
        t0 = time.monotonic()
        try:
            resp = await self.http.post(
                f"{self.cfg.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self.cfg.api_key}"},
                json=payload,
                timeout=httpx.Timeout(self.cfg.timeout, connect=15.0),
            )
            resp.raise_for_status()
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            return Reply(
                None,
                "",
                Usage(calls=1, seconds=time.monotonic() - t0),
                f"call_failed:{type(exc).__name__}",
            )
        if cache is not None:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(body))
        return _reply(body, time.monotonic() - t0)


def _reply(body: dict, seconds: float) -> Reply:
    u = body.get("usage") or {}
    details = u.get("completion_tokens_details") or {}
    usage = Usage(
        calls=1,
        prompt_tokens=int(u.get("prompt_tokens") or 0),
        completion_tokens=int(u.get("completion_tokens") or 0),
        reasoning_tokens=int(details.get("reasoning_tokens") or 0),
        seconds=seconds,
    )
    try:
        choice = body["choices"][0]
        content = choice["message"].get("content") or ""
    except (KeyError, IndexError, TypeError):
        return Reply(None, "", usage, "no_choice")
    if choice.get("finish_reason") == "length":
        return Reply(None, content, usage, "cut_off")
    obj = last_object(content)
    return Reply(obj, content, usage, None if obj is not None else "no_json")


# ---------------------------------------------------------------------------
# The extractor
# ---------------------------------------------------------------------------


@dataclass
class _Merge:
    items: list[CheckedItem] = field(default_factory=list)
    review: list[ReviewItem] = field(default_factory=list)
    proposed: Counter = field(default_factory=Counter)
    rejected: Counter = field(default_factory=Counter)


class GroundedExtractor:
    def __init__(self, client: ModelClient) -> None:
        self.client = client
        self.method = f"llm:{client.cfg.model}@{PROMPT_SHA}"

    async def extract(self, doc: StoredDoc, ctx: BodyContext) -> MeetingRecord:
        index = TextIndex(doc.text)
        chunks = plan_chunks(index)
        check_ctx = CheckContext(
            body_slug=ctx.slug,
            document_sha256=doc.sha256,
            known_keys={it.key for it in ctx.items},
            seat_count=ctx.seat_count,
            method=self.method,
        )
        usage = Usage()
        errors: list[str] = []
        merged = _Merge()
        meeting_date = attendance = None
        by_key: dict[str, int] = {}
        for chunk in chunks:
            spans = [(u.start, u.end) for u in chunk]
            reply = await self.client.complete(SYSTEM, render_user(ctx, index, chunk))
            for f in ("calls", "prompt_tokens", "completion_tokens", "reasoning_tokens", "seconds"):
                setattr(usage, f, getattr(usage, f) + getattr(reply.usage, f))
            if reply.obj is None:
                errors.append(reply.error or "no_json")
                merged.rejected["call"] += 1
                continue
            try:
                raw = RawExtraction.model_validate(reply.obj)
            except ValidationError as exc:
                errors.append(f"schema:{exc.errors()[0]['type']}:{exc.errors()[0]['loc']}")
                merged.rejected["call"] += 1
                merged.review.append(
                    ReviewItem(
                        body_slug=ctx.slug,
                        document_sha256=doc.sha256,
                        fact="call",
                        item_key=None,
                        reason="schema_invalid",
                        payload={"error": str(exc)[:2000], "pages": [u.page for u in chunk]},
                    )
                )
                continue
            present = (
                len(attendance.present) if attendance is not None and attendance.present else None
            )
            got: ChunkCheck = check_chunk(raw, index, spans, check_ctx, present_hint=present)
            merged.proposed.update(got.proposed)
            merged.rejected.update(got.rejected)
            merged.review.extend(got.review)
            meeting_date = meeting_date or got.meeting_date
            attendance = attendance or got.attendance
            for it in got.items:
                if it.item_key is not None and it.item_key in by_key:
                    held = merged.items[by_key[it.item_key]]
                    if held.outcome is None and it.outcome is not None:
                        merged.items[by_key[it.item_key]] = it
                    continue
                if it.item_key is not None:
                    by_key[it.item_key] = len(merged.items)
                merged.items.append(it)
        self._recheck_votes(merged, attendance, ctx, doc)
        return MeetingRecord(
            body_slug=ctx.slug,
            document_id=doc.id,
            document_sha256=doc.sha256,
            meeting_id=ctx.meeting_id,
            meeting_date=meeting_date,
            attendance=attendance,
            items=merged.items,
            review=merged.review,
            method=self.method,
            pages_read=sorted({u.page for c in chunks for u in c if u.page is not None}),
            pages_total=index.pages,
            proposed=dict(merged.proposed),
            rejected=dict(merged.rejected),
            usage=usage,
            errors=errors,
        )

    def _recheck_votes(self, merged: _Merge, attendance, ctx: BodyContext, doc: StoredDoc) -> None:
        """A chunk read before the attendance was found could not test its votes
        against the members present. Test every kept vote once more. A motion
        whose result stood on a vote that is now refused loses that result too."""
        present = len(attendance.present) if attendance is not None and attendance.present else None
        if present is None:
            return
        for i, it in enumerate(merged.items):
            changed = False
            motions = []
            for mo in it.motions:
                if mo.vote is not None and vote_problems(
                    mo.vote, mo.vote.grounding.quote, seat_count=ctx.seat_count, present=present
                ):
                    merged.rejected["vote"] += 1
                    merged.review.append(
                        ReviewItem(
                            body_slug=ctx.slug,
                            document_sha256=doc.sha256,
                            fact="vote",
                            item_key=it.item_key,
                            reason=f"more_votes_than_present:{present}",
                            payload=mo.vote.model_dump(),
                        )
                    )
                    update: dict = {"vote": None}
                    if mo.result is not None and motion_result_problem(
                        mo.result, mo.grounding.quote, None
                    ):
                        merged.rejected["motion_result"] += 1
                        merged.review.append(
                            ReviewItem(
                                body_slug=ctx.slug,
                                document_sha256=doc.sha256,
                                fact="motion_result",
                                item_key=it.item_key,
                                reason="result_stood_on_refused_vote",
                                payload={"result": mo.result, "quote": mo.grounding.quote},
                            )
                        )
                        update["result"] = None
                    mo = mo.model_copy(update=update)
                    changed = True
                motions.append(mo)
            outcome = it.outcome
            if (
                outcome is not None
                and outcome.vote is not None
                and vote_problems(
                    outcome.vote,
                    outcome.vote.grounding.quote,
                    seat_count=ctx.seat_count,
                    present=present,
                )
            ):
                outcome = outcome.model_copy(update={"vote": None})
                changed = True
            if changed:
                merged.items[i] = it.model_copy(update={"motions": motions, "outcome": outcome})
