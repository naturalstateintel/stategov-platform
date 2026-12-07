"""Cited plain-English bill summaries, one per bill text version.

Spec: specs/core-ai-content.md (Bill summaries). Ported from the legacy app's
on-demand summary (stategov-app src/server/bill-summary.ts), with its gaps
fixed:
- written once per text version and stored, not per user request;
- grounded in the version's own text, split by SECTION, so every sentence
  cites the section it came from (the legacy card cited "the bill" as a whole);
- where a section amends the Arkansas Code, the current statute and the
  deterministic change line from acalink ride along under a code citation, so
  the summary can say what changes in current law (Chase and Grant's gap);
- no status or procedural history: facts stay facts (rule 4), and a summary of
  a fixed text must not go stale when the bill moves;
- a second model pass drops any sentence its cited text does not support, on
  top of the code checks in citecheck.py;
- its own key and weekly budget, with a clean stop.

Reading side: `summary_for_bill` returns the newest version that has a
summary. When that is not the current version, the payload says so and names
the version it describes (Tal, 2026-10-26).
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

import httpx
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..acalink.client import ArkansasCodeCorpus
from ..acalink.parser import _SECTION_SPLIT, _denoise
from ..acalink.resolve import build_code_context
from ..config import get_settings
from ..models import Bill, BillSummary, BillVersion, BillVersionText, Committee, Session
from ..subjects import SUBJECT_CATALOG, classify_bill_subjects, normalize_subjects
from ..workers.version_identity import (
    mutable_arkleg_url,
    stable_link,
    trusted_version_text_sql,
    version_identity_verified,
)
from . import budget
from .citecheck import check_sentences, numbers_in
from .openrouter import OpenRouterError, chat, estimate_cost, last_json_object

log = logging.getLogger(__name__)

PROMPT_VERSION = "bs3"
CAPTION_MAX_CHARS = 140
LABEL = "AI summary"
# Grounding ceilings: they bound the prompt and so the spend.
TEXT_CAP = 36_000
MIN_SECTION_CHARS = 1_200
PREAMBLE_CHARS = 1_500
MAX_CODE_BLOCKS = 8
CODE_TEXT_CHARS = 1_500
GEN_MAX_TOKENS = 700
VERIFY_MAX_TOKENS = 400
RETRY_AFTER = timedelta(hours=6)
# Sessions before 2025R are not covered (spec, Coverage).
FIRST_COVERED_YEAR = 2025

_VERSION_PHRASE = {
    "draft": "as filed",
    "introduced": "as introduced",
    "comm sub": "as substituted in committee",
    "engrossed": "as amended",
    "enrolled": "as passed by both chambers",
    "chaptered": "as enacted",
}

SYSTEM_PROMPT = (
    "You are a neutral legislative analyst. Using ONLY the RECORD, explain in "
    "plain English what this bill does, in 2 to 5 short sentences (under 800 "
    "characters in all). Lead with the practical effect: what changes for "
    "people, businesses or agencies. Where a CODE entry shows the current law a "
    "section amends, say what changes in current law and cite both the CODE id "
    "and the bill SECTION id. Do not mention the bill's status, votes, sponsors, "
    "history or chances, and do not predict, advocate, recommend or describe "
    "anyone's motives. Every number, amount and date you state must appear in "
    "the sources you cite for that sentence. Do not use em dashes. "
    'Reply with JSON only: {"plain_caption": "...", "sentences": [{"text": "...", "cites": ["s1"]}]}. '
    f'Write plain_caption as one plain-English sentence of at most {CAPTION_MAX_CHARS} characters. '
    "Name the concrete county, city, agency, dollar amount, program or people affected and say "
    "what changes for them. Base it on the same sources as the summary. Use null if unclear. "
    'Skip legal filler such as "An act to", "An act concerning" and "and for other purposes". '
    "Each sentence lists the ids (from the RECORD, in square brackets) of the "
    "entries that support it; every sentence needs at least one. If the RECORD "
    'cannot support a plain-English summary, reply {"sentences": []}.'
)

SUBJECT_PROMPT = (
    ' Optionally include a "subjects" array of matching slugs from this list: '
    + ", ".join(SUBJECT_CATALOG)
    + ". Use only subjects supported by the RECORD."
)

VERIFY_PROMPT = (
    "You check AI-written sentences against their sources. For each numbered "
    "SENTENCE, decide whether everything it says is stated in, or directly "
    "follows from, the SOURCES it cites. A sentence that adds facts, overstates, "
    "predicts, advocates, or describes motives is unsupported. "
    'Reply with JSON only: {"unsupported": [numbers of unsupported sentences]}.'
)


# ── Grounding ───────────────────────────────────────────────────────────────


@dataclass
class Grounding:
    record: str
    sources: dict[str, str]  # cite id -> the text the model saw for it
    citations: dict[str, dict]  # cite id -> what a reader taps
    always_numbers: set[str] = field(default_factory=set)


def _clip(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[:n].rstrip() + " ..."


def split_sections(bill_text: str) -> tuple[str, list[tuple[int, str]]]:
    """(preamble, [(section_no, body)]) using the same SECTION split as
    acalink. A repeated number (a quoted SECTION inside new statutory text) is
    folded into the first block with that number."""
    parts = _SECTION_SPLIT.split(_denoise(bill_text))
    preamble = parts[0] if parts else ""
    seen: dict[int, int] = {}
    sections: list[tuple[int, str]] = []
    for i in range(1, len(parts), 2):
        no = int(parts[i])
        body = parts[i + 1] if i + 1 < len(parts) else ""
        if no in seen:
            idx = seen[no]
            sections[idx] = (no, sections[idx][1] + " " + body)
        else:
            seen[no] = len(sections)
            sections.append((no, body))
    return preamble, sections


def version_phrase(version_label: str | None) -> str:
    return _VERSION_PHRASE.get((version_label or "").strip().lower(), f"in its {version_label} text")


def _fmt_date(d: date | None) -> str | None:
    return f"{d:%b} {d.day}, {d.year}" if d else None


def build_grounding(
    *,
    bill_id: str,
    session_code: str,
    title: str | None,
    version_label: str,
    doc_id: int | None,
    pdf_url: str | None,
    version_text: str,
    code_blocks: list | None = None,
) -> Grounding:
    preamble, sections = split_sections(version_text)
    sources: dict[str, str] = {}
    citations: dict[str, dict] = {}
    rows: list[str] = [f"BILL {bill_id} ({session_code}), {version_label} text."]

    def bill_cite(cid: str, label: str, section: int | None) -> dict:
        return {
            "id": cid,
            "kind": "bill_text",
            "label": label,
            "section": section,
            "doc_id": doc_id,
            "version_label": version_label,
            "url": pdf_url,
        }

    head = _clip(" ".join(x for x in (title or "", preamble) if x), PREAMBLE_CHARS)
    if head:
        sources["p"] = head
        citations["p"] = bill_cite("p", "Title", None)
        rows.append(f"[p] TITLE AND PREAMBLE: {head}")

    per_section = max(MIN_SECTION_CHARS, TEXT_CAP // max(1, len(sections)))
    used = len(head)
    omitted = 0
    for no, body in sections:
        if used >= TEXT_CAP:
            omitted += 1
            continue
        chunk = _clip(body, min(per_section, TEXT_CAP - used + MIN_SECTION_CHARS))
        if not chunk:
            continue
        cid = f"s{no}"
        sources[cid] = chunk
        citations[cid] = bill_cite(cid, f"Section {no}", no)
        rows.append(f"[{cid}] SECTION {no}: {chunk}")
        used += len(chunk)
    if omitted:
        rows.append(f"({omitted} later sections not shown.)")

    n_code = 0
    for b in code_blocks or []:
        if n_code >= MAX_CODE_BLOCKS:
            break
        if not getattr(b, "cite_token", None) or not b.current_code_text:
            continue
        cid = f"c{b.citation}"
        if cid in sources:
            continue
        n_code += 1
        current = _clip(b.current_code_text, CODE_TEXT_CHARS)
        change = b.change_summary or ""
        sources[cid] = f"{current} {change}"
        citations[cid] = {
            "id": cid,
            "kind": "code",
            "label": f"Ark. Code § {b.citation}",
            "citation": b.citation,
            "url": b.source_url,
            "edition": b.edition,
        }
        rows.append(
            f"[{cid}] CODE: current Arkansas Code § {b.citation}"
            + (f" ({b.heading})" if b.heading else "")
            + f", which bill SECTION {b.bill_section_no} {b.operation}s. "
            + f"Current text: {current} Change: {change}"
        )

    always = numbers_in(f"{bill_id} {session_code}")
    return Grounding(record="\n".join(rows), sources=sources, citations=citations, always_numbers=always)


# ── Generation ──────────────────────────────────────────────────────────────


class BudgetSpentError(Exception):
    """The week's bill-summary budget cannot cover the next summary."""


@dataclass
class Outcome:
    status: str  # ok | none | error
    sentences: list[dict]
    citations: list[dict]
    cost_usd: float
    error: str | None = None
    subjects: list[str] | None = None
    plain_caption: str | None = None


def clean_plain_caption(raw: object) -> str | None:
    """Keep one line of plain text, ending at a whole word within the display limit."""
    if not isinstance(raw, str):
        return None
    caption = re.sub(r"^\s*```[\w-]*[ \t]*\n|\n?```\s*$", "", raw)
    caption = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", caption)
    caption = re.sub(r"(?m)^\s*(?:#{1,6}\s+|>\s*|[-+*]\s+)", "", caption)
    caption = re.sub(r"[*`]|~~|(?<!\w)_+|_+(?!\w)", "", caption)
    caption = " ".join(caption.split()).strip(" \"'“”\u2018\u2019")
    caption, prefix_count = re.subn(r"^an act(?: to| concerning)?\b[\s:;-]*", "", caption, flags=re.I)
    caption = re.sub(r"[\s,;:.]*\b(?:and )?for other purposes\b[\s.;]*$", "", caption, flags=re.I)
    if prefix_count:
        caption = caption[:1].upper() + caption[1:]
    if len(caption) > CAPTION_MAX_CHARS:
        caption = caption[: CAPTION_MAX_CHARS + 1].rpartition(" ")[0].rstrip(",;:")
    return caption or None


def _verify_input(sentences: list[dict], g: Grounding) -> str:
    ids: list[str] = []
    for s in sentences:
        for c in s["cites"]:
            if c not in ids:
                ids.append(c)
    src = "\n".join(f"[{c}] {g.sources[c]}" for c in ids)
    sents = "\n".join(
        f"{i + 1}. {s['text']} (cites: {', '.join(s['cites'])})" for i, s in enumerate(sentences)
    )
    return f"SOURCES:\n{src}\n\nSENTENCES:\n{sents}"


_UNSUPPORTED_RE = re.compile(r'"unsupported"\s*:\s*\[([^\]]*)\]')


def parse_unsupported(content: str) -> set[int] | None:
    """The sentence numbers the verify pass rejected, or None when its reply
    cannot be read (the summary is then not published). Tolerates prose
    around the JSON and items written as {"sentence": 2, ...} or "2"."""
    try:
        raw = last_json_object(content).get("unsupported")
    except ValueError:
        m = _UNSUPPORTED_RE.search(content or "")
        if not m:
            return None
        raw = [x for x in re.findall(r"\d+", m.group(1))]
    if raw is None:
        return None
    if not isinstance(raw, list):
        return None
    out: set[int] = set()
    for item in raw:
        if isinstance(item, dict):
            item = next((v for v in item.values() if isinstance(v, int | str)), None)
        try:
            out.add(int(str(item).strip()))
        except (TypeError, ValueError):
            return None
    return out


async def summarize(
    db: AsyncSession,
    client: httpx.AsyncClient,
    g: Grounding,
    *,
    ref: str,
    arkansas: bool = True,
) -> Outcome:
    """Generate, check and verify one summary. Raises BudgetSpentError before any
    paid call when the week's budget cannot cover it."""
    s = get_settings()
    key = s.openrouter_bill_summaries_api_key
    if not key:
        raise BudgetSpentError("OPENROUTER_BILL_SUMMARIES_API_KEY unset")
    user = f"RECORD:\n{g.record}"
    prompt = SYSTEM_PROMPT + SUBJECT_PROMPT if arkansas else SYSTEM_PROMPT
    est = estimate_cost(s.bill_summary_model, len(prompt) + len(user), GEN_MAX_TOKENS)
    est += estimate_cost(s.bill_summary_verify_model, len(VERIFY_PROMPT) + len(user), VERIFY_MAX_TOKENS)
    res = await budget.reserve(db, budget.BILL_SUMMARIES, est)
    if res is None:
        raise BudgetSpentError("weekly budget reached")
    cost = 0.0
    try:
        try:
            gen = await chat(
                client,
                api_key=key,
                model=s.bill_summary_model,
                system=prompt,
                user=user,
                max_tokens=GEN_MAX_TOKENS,
            )
        except OpenRouterError as exc:
            await budget.record(db, budget.BILL_SUMMARIES, model=s.bill_summary_model, cost_usd=0, ok=False, ref=ref, error=str(exc))
            return Outcome("error", [], [], 0.0, error=str(exc))
        cost += gen.cost_usd
        await budget.record(
            db, budget.BILL_SUMMARIES, model=s.bill_summary_model, cost_usd=gen.cost_usd,
            prompt_tokens=gen.prompt_tokens, completion_tokens=gen.completion_tokens, ref=ref,
        )
        try:
            reply = last_json_object(gen.content)
        except ValueError:
            return Outcome("none", [], [], cost)
        kept = check_sentences(reply.get("sentences"), g.sources, always_numbers=g.always_numbers)
        if not kept:
            return Outcome("none", [], [], cost)

        caption = clean_plain_caption(reply.get("plain_caption"))
        # Check the caption against the same cited sources in the existing verify call.
        cites = list(dict.fromkeys(cid for sent in kept for cid in sent["cites"]))
        caption_sentences = check_sentences([{"text": caption, "cites": cites}], g.sources)
        try:
            ver = await chat(
                client,
                api_key=key,
                model=s.bill_summary_verify_model,
                system=VERIFY_PROMPT,
                user=_verify_input(kept + caption_sentences, g),
                max_tokens=VERIFY_MAX_TOKENS,
            )
        except OpenRouterError as exc:
            # Never publish an unverified summary; retry the whole thing later.
            await budget.record(db, budget.BILL_SUMMARIES, model=s.bill_summary_verify_model, cost_usd=0, ok=False, ref=ref, error=str(exc))
            return Outcome("error", [], [], cost, error=f"verify: {exc}")
        cost += ver.cost_usd
        await budget.record(
            db, budget.BILL_SUMMARIES, model=s.bill_summary_verify_model, cost_usd=ver.cost_usd,
            prompt_tokens=ver.prompt_tokens, completion_tokens=ver.completion_tokens, ref=ref,
        )
        bad = parse_unsupported(ver.content)
        if bad is None:
            return Outcome("error", [], [], cost, error="verify: unreadable reply")
        final = [sent for i, sent in enumerate(kept) if (i + 1) not in bad]
        if not final:
            return Outcome("none", [], [], cost)
        used_ids: list[str] = []
        for sent in final:
            for c in sent["cites"]:
                if c not in used_ids:
                    used_ids.append(c)
        return Outcome(
            "ok", final, [g.citations[c] for c in used_ids], cost,
            plain_caption=caption if caption_sentences and len(kept) + 1 not in bad else None,
            subjects=normalize_subjects(reply.get("subjects")) if arkansas else None,
        )
    finally:
        budget.release(res)


def text_sha(version_text: str) -> str:
    return hashlib.sha256(version_text.encode("utf-8")).hexdigest()


class WriteRefusedError(RuntimeError):
    """The writer lost its lease before saving; nothing was written."""


async def _save(
    db: AsyncSession, *, bill_id: uuid.UUID, version_id: uuid.UUID, sha: str, out: Outcome, model: str,
    may_write: Callable[[AsyncSession], Awaitable[bool]] | None = None,
) -> None:
    if may_write is not None and not await may_write(db):
        await db.rollback()
        raise WriteRefusedError(str(version_id))
    now = datetime.now(UTC)
    values = {
        "id": uuid.uuid4(),
        "bill_id": bill_id,
        "bill_version_id": version_id,
        "status": out.status,
        "source_sha256": sha,
        "sentences": out.sentences or None,
        "citations": out.citations or None,
        "model": model,
        "prompt_version": PROMPT_VERSION,
        "cost_usd": round(out.cost_usd, 6),
        "attempts": 1,
        "error": out.error,
        "retry_after": now + RETRY_AFTER if out.status == "error" else None,
        "generated_at": now,
    }
    stmt = pg_insert(BillSummary).values(**values)
    changes = {k: stmt.excluded[k] for k in values if k not in ("id", "attempts")}
    changes["attempts"] = BillSummary.attempts + 1
    changes["updated_at"] = now
    # Always the latest attempt: a summary of older text bytes must not stand
    # for re-extracted text. Until a new one is written, readers fall back to
    # the previous version's summary, labelled with the version it describes.
    await db.execute(
        stmt.on_conflict_do_update(index_elements=["bill_version_id"], set_=changes)
    )
    bill_update = update(Bill).where(Bill.id == bill_id).values(plain_caption=out.plain_caption)
    changed = Bill.plain_caption.is_distinct_from(out.plain_caption)
    if out.subjects is not None:
        bill_update = bill_update.values(subjects=out.subjects)
        changed = changed | (Bill.subjects != out.subjects)
    await db.execute(bill_update.where(changed))
    await db.commit()


# ── Work list ───────────────────────────────────────────────────────────────

# Each bill in scope, its newest version with extracted text, when that
# version has no usable summary row yet (none at all, an error past its retry
# time, or a summary of different text bytes). Order = the coverage order in
# the spec: followed bills first (any session), then AR sessions newest year
# first (2027R incl. prefiled, then the 2026 special and fiscal sessions, then
# 2025R), then the most recently active bills.
_IDENTITY_SQL = str(trusted_version_text_sql().compile(compile_kwargs={"literal_binds": True})).replace(
    "bill_versions.", "v."
).replace("bill_version_texts.", "t.")

_WORK_SQL = text(
    f"""
    WITH followed AS (
      SELECT bill_id FROM tracked_bills
      UNION
      SELECT bill_id FROM tenant_watch_subscriptions
      WHERE item_type = 'bill' AND bill_id IS NOT NULL
    ),
    scope AS (
      SELECT b.id AS bill_id, s.year, s.code, b.last_action_date,
             (b.id IN (SELECT bill_id FROM followed)) AS followed
      FROM bills b JOIN sessions s ON s.id = b.session_id
      WHERE (s.jurisdiction = 'AR' AND s.year >= :first_year)
         OR b.id IN (SELECT bill_id FROM followed)
    ),
    latest AS (
      SELECT DISTINCT ON (v.bill_id)
             v.bill_id, v.id AS version_id,
             encode(sha256(convert_to(t.text_content, 'UTF8')), 'hex') AS sha
      FROM bill_versions v
      JOIN bill_version_texts t ON t.bill_version_id = v.id AND t.extract_status = 'ok'
      WHERE v.bill_id IN (SELECT bill_id FROM scope)
        AND ({_IDENTITY_SQL})
      ORDER BY v.bill_id, v.filed_date DESC NULLS LAST, v.created_at DESC
    )
    SELECT l.bill_id, l.version_id, l.sha
    FROM latest l
    JOIN scope sc ON sc.bill_id = l.bill_id
    LEFT JOIN bill_summaries bs ON bs.bill_version_id = l.version_id
    WHERE bs.id IS NULL
       OR (bs.status = 'error' AND (bs.retry_after IS NULL OR bs.retry_after <= now()))
       OR bs.source_sha256 <> l.sha
    ORDER BY sc.followed DESC, sc.year DESC, sc.code DESC,
             sc.last_action_date DESC NULLS LAST, l.bill_id
    LIMIT :limit
    """
)


async def work_list(db: AsyncSession, limit: int) -> list[tuple[uuid.UUID, uuid.UUID, str]]:
    rows = (await db.execute(_WORK_SQL, {"first_year": FIRST_COVERED_YEAR, "limit": limit})).all()
    return [(r.bill_id, r.version_id, r.sha) for r in rows]


_REMAINING_SQL = text(
    f"""
    WITH latest AS (
      SELECT DISTINCT ON (v.bill_id) v.bill_id, v.id AS version_id
      FROM bill_versions v
      JOIN bill_version_texts t ON t.bill_version_id = v.id AND t.extract_status = 'ok'
      WHERE ({_IDENTITY_SQL})
      ORDER BY v.bill_id, v.filed_date DESC NULLS LAST, v.created_at DESC
    )
    SELECT s.code,
           count(*) AS bills_with_text,
           count(bs.id) FILTER (WHERE bs.status = 'ok') AS ok,
           count(bs.id) FILTER (WHERE bs.status = 'none') AS none,
           count(bs.id) FILTER (WHERE bs.status = 'error') AS error,
           count(*) FILTER (WHERE bs.id IS NULL) AS missing
    FROM latest l
    JOIN bills b ON b.id = l.bill_id
    JOIN sessions s ON s.id = b.session_id
    LEFT JOIN bill_summaries bs ON bs.bill_version_id = l.version_id
    WHERE s.jurisdiction = 'AR' AND s.year >= :first_year
    GROUP BY s.code, s.year
    ORDER BY s.year DESC, s.code DESC
    """
)


async def coverage(db: AsyncSession) -> list[dict]:
    """Backfill progress per covered session (for the CLI and docs)."""
    rows = (await db.execute(_REMAINING_SQL, {"first_year": FIRST_COVERED_YEAR})).mappings().all()
    return [dict(r) for r in rows]


async def generate_one(
    db: AsyncSession,
    client: httpx.AsyncClient,
    corpus: ArkansasCodeCorpus | None,
    bill_uuid: uuid.UUID,
    version_id: uuid.UUID,
    sha: str,
    may_write: Callable[[AsyncSession], Awaitable[bool]] | None = None,
) -> Outcome:
    row = (
        await db.execute(
            select(Bill, Session, BillVersion, BillVersionText, Committee.name)
            .outerjoin(Committee, Committee.id == Bill.current_committee_id)
            .join(Session, Session.id == Bill.session_id)
            .join(BillVersion, BillVersion.bill_id == Bill.id)
            .join(BillVersionText, BillVersionText.bill_version_id == BillVersion.id)
            .where(BillVersion.id == version_id, Bill.id == bill_uuid)
        )
    ).first()
    if row is None:
        return Outcome("error", [], [], 0.0, error="version vanished")
    bill, session, version, vtext, committee_name = row
    if vtext.extract_status != "ok" or not version_identity_verified(
        version.pdf_url, version.version_label, vtext.source_url, vtext.source_resolution
    ):
        return Outcome("error", [], [], 0.0, error="version identity unverified")
    if text_sha(vtext.text_content) != sha:
        return Outcome("error", [], [], 0.0, error="version text changed")
    blocks = []
    if session.jurisdiction == "AR" and corpus is not None:
        try:
            blocks, _meta = await build_code_context(vtext.text_content, corpus)
        except Exception as exc:  # code context is an enrichment, never a blocker
            log.warning("bill summary: code context failed for %s: %s", bill.bill_id, type(exc).__name__)
    g = build_grounding(
        bill_id=bill.bill_id,
        session_code=session.code,
        title=bill.title,
        version_label=version.version_label,
        doc_id=version.doc_id,
        pdf_url=vtext.source_url or version.pdf_url,
        version_text=vtext.text_content,
        code_blocks=blocks,
    )
    if not g.sources:
        out = Outcome("none", [], [], 0.0)
    else:
        arkansas = session.jurisdiction == "AR"
        out = await summarize(db, client, g, ref=f"bill_version:{version.id}", arkansas=arkansas)
        if arkansas and out.status == "ok" and not out.subjects:
            out.subjects = classify_bill_subjects(
                bill.title, bill.subtitle, "\n".join(summary_texts(out.sentences)), committee_name
            )
    await _save(
        db, bill_id=bill.id, version_id=version.id, sha=sha, out=out,
        model=get_settings().bill_summary_model, may_write=may_write,
    )
    return out


async def run_pass(
    limit: int = 500,
    before_each: Callable[[], Awaitable[bool]] | None = None,
    may_write: Callable[[AsyncSession], Awaitable[bool]] | None = None,
) -> dict:
    """Summarize up to `limit` bills from the work list, stopping cleanly at
    the weekly budget. Safe to stop and resume at any point: progress is the
    bill_summaries table itself. `before_each` (a lease renewal) runs before
    every bill; False stops the pass. `may_write` (the lease's owns()) runs in
    the transaction that saves each summary; False drops it and stops."""
    from ..db import sessionmaker

    stats = {"ok": 0, "none": 0, "error": 0, "stopped": None, "cost_usd": 0.0}
    if not get_settings().openrouter_bill_summaries_api_key:
        stats["stopped"] = "no key"
        return stats
    corpus = ArkansasCodeCorpus()  # per pass, so its title cache is freed after
    async with sessionmaker()() as db, httpx.AsyncClient() as client:
        work = await work_list(db, limit)
        await db.commit()
        for bill_uuid, version_id, sha in work:
            if before_each is not None and not await before_each():
                stats["stopped"] = "lease lost"
                break
            try:
                out = await generate_one(
                    db, client, corpus, bill_uuid, version_id, sha, may_write=may_write
                )
            except WriteRefusedError:
                stats["stopped"] = "lease lost"
                break
            except BudgetSpentError as exc:
                await db.rollback()
                stats["stopped"] = str(exc)
                break
            stats[out.status] += 1
            stats["cost_usd"] += out.cost_usd
            if out.status == "error":
                log.warning("bill summary failed for version %s: %s", version_id, out.error)
    stats["cost_usd"] = round(stats["cost_usd"], 4)
    return stats


# ── Reading ─────────────────────────────────────────────────────────────────


def _version_out(v: BillVersion, source_url: str | None = None) -> dict:
    return {
        "doc_id": v.doc_id,
        "version_label": v.version_label,
        "filed_date": v.filed_date.isoformat() if v.filed_date else None,
        "pdf_url": source_url or (None if mutable_arkleg_url(v.pdf_url) else v.pdf_url),
    }


def version_note(v: BillVersion, current: bool) -> str:
    when = _fmt_date(v.filed_date)
    note = f"Describes the bill {version_phrase(v.version_label)}"
    note += f" ({v.version_label} text, {when})." if when else f" ({v.version_label} text)."
    if not current:
        note += " A newer version of the bill has been posted since."
    return note


def summary_texts(sentences) -> list[str]:
    """The sentence strings of a bill_summaries.sentences value."""
    if not isinstance(sentences, list):
        return []
    return [s["text"] for s in sentences if isinstance(s, dict) and isinstance(s.get("text"), str)]


def latest_summary_query(bill_id):
    """Newest published summary whose text still matches its verified source."""
    return (
        select(BillSummary, BillVersion, BillVersionText)
        .select_from(BillSummary)
        .join(BillVersion, BillVersion.id == BillSummary.bill_version_id)
        .join(BillVersionText, BillVersionText.bill_version_id == BillVersion.id)
        .where(
            BillSummary.bill_id == bill_id, BillSummary.status == "ok",
            BillVersionText.extract_status == "ok", trusted_version_text_sql(),
            BillSummary.source_sha256 == func.encode(
                func.sha256(func.convert_to(BillVersionText.text_content, "UTF8")), "hex"
            ),
        )
        .order_by(BillVersion.filed_date.desc().nullslast(), BillVersion.created_at.desc())
        .limit(1)
    )


async def summary_for_bill(db: AsyncSession, bill: Bill) -> dict | None:
    """The payload apps show, or None (show nothing)."""
    current = (
        await db.execute(
            select(BillVersion)
            .where(BillVersion.bill_id == bill.id)
            .order_by(BillVersion.filed_date.desc().nullslast(), BillVersion.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    row = (await db.execute(latest_summary_query(bill.id))).first()
    if row is None or current is None:
        return None
    summary, version, vtext = row
    if not summary.sentences or not summary.citations:
        return None
    is_current = version.id == current.id
    return {
        "label": LABEL,
        "generated_at": summary.generated_at.isoformat(),
        "model": summary.model,
        "version": _version_out(version, stable_link(vtext.source_url)),
        "current_version": _version_out(current),
        "describes_current_version": is_current,
        "version_note": version_note(version, is_current),
        "sentences": summary.sentences,
        # The matched text hash proves these quotations use the same text.
        # Link bill-text citations to the exact retained source, not a mutable
        # vendor URL embedded by an older generator.
        "citations": [
            {**cite, "url": stable_link(vtext.source_url)} if cite.get("kind") == "bill_text" and vtext.source_url else cite
            for cite in summary.citations
        ],
    }
