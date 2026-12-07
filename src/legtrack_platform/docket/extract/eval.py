"""Shadow eval: run the grounded extractor over stored documents and compare
it with what the hand parsers wrote.

Reads the database in a read-only transaction and writes files only:

  records.jsonl   one MeetingRecord per document read (checked facts only)
  review.jsonl    every fact the checker refused
  compare.jsonl   per parser outcome: what the extractor showed for that item
  metrics.json    the numbers

    DOCKET_EXTRACT_SHADOW=1 DOCKET_EXTRACT_BASE_URL=http://127.0.0.1:8080/v1 \\
    DOCKET_EXTRACT_MODEL=local-smart \\
    uv run python -m legtrack_platform.docket.extract.eval --dsn ... --out /tmp/ws6

``--metrics-only`` recomputes metrics.json from the files without a model.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import httpx
from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import create_async_engine

from ..parsing import name_key
from .checker import audit
from .grounded import (
    BodyContext,
    Extractor,
    GroundedExtractor,
    KnownItem,
    ModelClient,
    ModelConfig,
    StoredDoc,
)
from .schema import MeetingRecord

# OpenRouter list prices in dollars per million tokens (input, output), read
# from the public /api/v1/models listing. Update with the date when they move.
PRICES_READ_ON = "2026-10-27"
PRICES = {
    "z-ai/glm-4.6": (0.55, 2.20),
    "anthropic/claude-haiku-5.5": (0.10, 0.50),
    # The model the free local eval ran (Qwen3.8 27B), at its hosted price.
    "qwen/qwen3.8-27b": (0.20, 2.50),
}


@dataclass
class ParserOutcome:
    item_key: str
    status: str
    label: str
    vote_kind: str | None
    yes: int | None
    no: int | None
    roll: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class Case:
    doc: StoredDoc
    ctx: BodyContext
    parser: dict[str, ParserOutcome]  # outcomes the parsers read from this document


async def load_corpus(
    dsn: str, since: date, until: date, bodies: list[str] | None = None
) -> tuple[list[Case], dict]:
    """Every (document, meeting) pair in the window that a parser read outcomes
    from, plus every meeting's own minutes. Read-only."""
    engine = create_async_engine(dsn)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("set transaction read only"))
            q = lambda sql, **kw: conn.execute(text(sql), kw)  # noqa: E731
            body_rows = {
                str(r.id): r
                for r in await q("select id, slug, name, kind, seat_count from local_bodies")
            }
            roster = defaultdict(list)
            for r in await q(
                "select body_id, full_name from local_members where active order by full_name"
            ):
                roster[str(r.body_id)].append(r.full_name)
            meetings = {
                str(r.id): r
                for r in await q(
                    "select id, body_id, meeting_date, minutes_source_id from local_meetings"
                    " where meeting_date between :a and :b",
                    a=since,
                    b=until,
                )
            }
            if bodies:
                meetings = {
                    k: m for k, m in meetings.items() if body_rows[str(m.body_id)].slug in bodies
                }
            ids = list(meetings)
            items = defaultdict(list)
            item_meeting = {}
            if ids:
                stmt = text(
                    "select id, meeting_id, item_key, number, title_as_posted from local_agenda_items"
                    " where meeting_id in :ids order by meeting_id, ordinal"
                ).bindparams(bindparam("ids", expanding=True))
                for r in await conn.execute(stmt, {"ids": ids}):
                    items[str(r.meeting_id)].append(r)
                    item_meeting[str(r.id)] = r
            outcomes = []
            rolls = defaultdict(list)
            if item_meeting:
                stmt = text(
                    "select item_id, status, label, vote_kind, yes, no, source_id from local_outcomes"
                    " where item_id in :ids"
                ).bindparams(bindparam("ids", expanding=True))
                outcomes = list(await conn.execute(stmt, {"ids": list(item_meeting)}))
                stmt = text(
                    "select item_id, name, position from local_roll_call_votes where item_id in :ids"
                ).bindparams(bindparam("ids", expanding=True))
                for r in await conn.execute(stmt, {"ids": list(item_meeting)}):
                    rolls[str(r.item_id)].append((r.name, r.position))

            pairs: dict[tuple[str, str], dict[str, ParserOutcome]] = defaultdict(dict)
            for m in meetings.values():
                if m.minutes_source_id:
                    pairs[(str(m.minutes_source_id), str(m.id))]
            for o in outcomes:
                it = item_meeting[str(o.item_id)]
                if o.source_id is None:
                    continue
                pairs[(str(o.source_id), str(it.meeting_id))][it.item_key] = ParserOutcome(
                    item_key=it.item_key,
                    status=o.status,
                    label=o.label,
                    vote_kind=o.vote_kind,
                    yes=o.yes,
                    no=o.no,
                    roll=rolls.get(str(o.item_id), []),
                )
            doc_ids = sorted({d for d, _ in pairs})
            docs = {}
            if doc_ids:
                stmt = text(
                    "select id, sha256, kind, url, text from local_source_documents where id in :ids"
                ).bindparams(bindparam("ids", expanding=True))
                docs = {str(r.id): r for r in await conn.execute(stmt, {"ids": doc_ids})}
            await conn.rollback()
    finally:
        await engine.dispose()

    cases: list[Case] = []
    skipped = Counter()
    for (doc_id, meeting_id), parsed in sorted(
        pairs.items(), key=lambda kv: (str(meetings[kv[0][1]].meeting_date), kv[0])
    ):
        d = docs.get(doc_id)
        m = meetings[meeting_id]
        if d is None or not (d.text or "").strip():
            skipped["no_stored_text"] += 1
            skipped["no_stored_text_outcomes"] += len(parsed)
            continue
        b = body_rows[str(m.body_id)]
        ctx = BodyContext(
            slug=b.slug,
            name=b.name,
            kind=b.kind,
            seat_count=b.seat_count,
            roster=tuple(roster.get(str(b.id), [])),
            meeting_id=meeting_id,
            meeting_date=m.meeting_date.isoformat(),
            items=tuple(
                KnownItem(key=r.item_key, number=r.number, title=r.title_as_posted or "")
                for r in items.get(meeting_id, [])
            ),
        )
        cases.append(
            Case(
                doc=StoredDoc(id=doc_id, sha256=d.sha256, kind=d.kind, url=d.url, text=d.text),
                ctx=ctx,
                parser=parsed,
            )
        )
    return cases, dict(skipped)


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------


def llm_positions(item, attendance) -> dict[str, str] | None:
    vote = item.outcome.vote if item.outcome is not None else None
    if vote is None:
        return None
    pos = {}
    for p in ("yes", "no", "abstain", "absent"):
        for n in getattr(vote, p):
            pos[name_key(n)] = p
    if attendance is not None:
        for n in attendance.absent:
            pos.setdefault(name_key(n), "absent")
    return pos


def compare(case: Case, record: MeetingRecord) -> list[dict]:
    shown = {it.item_key: it for it in record.items if it.item_key is not None}
    rows = []
    for key, p in case.parser.items():
        it = shown.get(key)
        oc = it.outcome if it is not None else None
        row = {
            "body": case.ctx.slug,
            "meeting_date": case.ctx.meeting_date,
            "document_id": case.doc.id,
            "meeting_id": case.ctx.meeting_id,
            "item_key": key,
            "parser_status": p.status,
            "parser_label": p.label,
            "llm_status": oc.status if oc is not None else None,
            "llm_quote": oc.grounding.quote if oc is not None else None,
            "status": "missing" if oc is None else ("agree" if oc.status == p.status else "differ"),
        }
        v = oc.vote if oc is not None else None
        if p.yes is not None and v is not None:
            ly = v.yes_count if v.yes_count is not None else (len(v.yes) if v.yes else None)
            ln = v.no_count if v.no_count is not None else (len(v.no) if v.yes or v.no else None)
            if ly is not None:
                row["tally"] = (
                    "agree" if (ly, ln if ln is not None else 0) == (p.yes, p.no or 0) else "differ"
                )
                row["llm_tally"] = [ly, ln]
                row["parser_tally"] = [p.yes, p.no]
        if p.roll:
            pos = (
                llm_positions(it, record.attendance) if it is not None and oc is not None else None
            )
            agree = differ = missing = 0
            diffs = []
            for name, position in p.roll:
                got = pos.get(name_key(name)) if pos is not None else None
                if got is None:
                    missing += 1
                elif got == position:
                    agree += 1
                else:
                    differ += 1
                    diffs.append([name, position, got])
            row["roll"] = {
                "rows": len(p.roll),
                "agree": agree,
                "differ": differ,
                "missing": missing,
                "diffs": diffs,
            }
        rows.append(row)
    return rows


def metrics(records: list[dict], compares: list[dict], skipped: dict, audit_failures: int) -> dict:
    outcome = Counter(r["status"] for r in compares if r["parser_status"] != "see_source")
    see_source = sum(1 for r in compares if r["parser_status"] == "see_source")
    n_out = sum(outcome.values())
    rolls = [r["roll"] for r in compares if "roll" in r]
    roll_rows = sum(x["rows"] for x in rolls)
    roll_agree = sum(x["agree"] for x in rolls)
    tallies = Counter(r["tally"] for r in compares if "tally" in r)
    proposed, rejected, reasons = Counter(), Counter(), Counter()
    tokens, prompt_t, completion_t, secs = [], [], [], []
    errors = Counter()
    shown = Counter()
    for rec in records:
        proposed.update(rec["proposed"])
        rejected.update(rec["rejected"])
        for rv in rec["review"]:
            reasons[f"{rv['fact']}:{rv['reason'].split(':')[0]}"] += 1
        u = rec["usage"]
        tokens.append(u["prompt_tokens"] + u["completion_tokens"])
        prompt_t.append(u["prompt_tokens"])
        completion_t.append(u["completion_tokens"])
        secs.append(u["seconds"])
        errors.update(e.split(":")[0] for e in rec["errors"])
        for it in rec["items"]:
            shown["item"] += 1
            if it["title"]:
                shown["item_title"] += 1
            shown["motion"] += len(it["motions"])
            shown["vote"] += sum(1 for m in it["motions"] if m["vote"])
            if it["outcome"]:
                shown["outcome"] += 1
        shown["date"] += 1 if rec["meeting_date"] else 0
        shown["attendance"] += 1 if rec["attendance"] else 0
    by_body = defaultdict(Counter)
    for r in compares:
        if r["parser_status"] != "see_source":
            by_body[r["body"]][r["status"]] += 1
        if "roll" in r:
            by_body[r["body"]]["roll_rows"] += r["roll"]["rows"]
            by_body[r["body"]]["roll_agree"] += r["roll"]["agree"]

    def pct(a: int, b: int) -> float | None:
        return round(100 * a / b, 1) if b else None

    def dist(xs: list[float]) -> dict:
        if not xs:
            return {}
        xs = sorted(xs)
        return {
            "mean": round(statistics.mean(xs)),
            "median": round(statistics.median(xs)),
            "p90": round(xs[int(0.9 * (len(xs) - 1))]),
            "max": round(xs[-1]),
            "total": round(sum(xs)),
        }

    mean_in = statistics.mean(prompt_t) if prompt_t else 0
    mean_out = statistics.mean(completion_t) if completion_t else 0
    cost = {
        m: round((mean_in * pin + mean_out * pout) / 1e6, 4) for m, (pin, pout) in PRICES.items()
    }
    total_proposed = sum(v for k, v in proposed.items())
    total_rejected = sum(v for k, v in rejected.items() if k != "call")
    return {
        "documents_read": len(records),
        "skipped": skipped,
        "outcomes": {
            "parser_outcomes": n_out,
            "agree": outcome["agree"],
            "differ": outcome["differ"],
            "missing": outcome["missing"],
            "agreement_pct": pct(outcome["agree"], n_out),
            "agreement_where_shown_pct": pct(
                outcome["agree"], outcome["agree"] + outcome["differ"]
            ),
            "parser_see_source_excluded": see_source,
        },
        "tallies": {
            "agree": tallies["agree"],
            "differ": tallies["differ"],
            "agreement_pct": pct(tallies["agree"], sum(tallies.values())),
        },
        "named_votes": {
            "items": len(rolls),
            "items_exact": sum(1 for x in rolls if x["agree"] == x["rows"]),
            "rows": roll_rows,
            "agree": roll_agree,
            "differ": sum(x["differ"] for x in rolls),
            "missing": sum(x["missing"] for x in rolls),
            "agreement_pct": pct(roll_agree, roll_rows),
            "agreement_where_shown_pct": pct(
                roll_agree, roll_agree + sum(x["differ"] for x in rolls)
            ),
        },
        "by_body": {
            b: {
                "outcomes": sum(c[k] for k in ("agree", "differ", "missing")),
                "agree": c["agree"],
                "roll_rows": c["roll_rows"],
                "roll_agree": c["roll_agree"],
            }
            for b, c in sorted(by_body.items())
        },
        "checker": {
            "facts_proposed": total_proposed,
            "facts_rejected": total_rejected,
            "rejection_pct": pct(total_rejected, total_proposed),
            "proposed": dict(proposed),
            "rejected": dict(rejected),
            "reasons": dict(reasons.most_common()),
            "facts_shown": dict(shown),
            "shown_facts_failing_audit": audit_failures,
            "failed_calls": dict(errors),
        },
        "tokens_per_document": {
            "all": dist(tokens),
            "prompt": dist(prompt_t),
            "completion": dist(completion_t),
            "seconds": dist(secs),
            "calls": sum(r["usage"]["calls"] for r in records),
        },
        "paid_cost_per_document_usd": cost,
        "prices_read_on": PRICES_READ_ON,
    }


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


async def run(cases: list[Case], extractor: Extractor, out: Path, skipped: dict) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    rec_path, cmp_path, rev_path = (
        out / "records.jsonl",
        out / "compare.jsonl",
        out / "review.jsonl",
    )
    # A rerun skips documents this method already read, except those where a
    # model call failed (server down, timeout): their lines are dropped from
    # all three files and the document is read again.
    done = set()
    if rec_path.exists():
        for line in rec_path.read_text().splitlines():
            r = json.loads(line)
            failed = any(e.startswith("call_failed") for e in r["errors"])
            if r["method"] == extractor.method and not failed:
                done.add((r["document_id"], r["meeting_id"]))
        for path in (rec_path, cmp_path, rev_path):
            if path.exists():
                keep = [
                    line
                    for line in path.read_text().splitlines()
                    if (json.loads(line)["document_id"], json.loads(line)["meeting_id"]) in done
                ]
                path.write_text("".join(f"{line}\n" for line in keep))
    for n, case in enumerate(cases, 1):
        if (case.doc.id, case.ctx.meeting_id) in done:
            continue
        record = await extractor.extract(case.doc, case.ctx)
        with rec_path.open("a") as f:
            f.write(record.model_dump_json() + "\n")
        with rev_path.open("a") as f:
            for rv in record.review:
                f.write(
                    json.dumps(
                        {
                            **rv.model_dump(),
                            "document_id": case.doc.id,
                            "meeting_id": case.ctx.meeting_id,
                        }
                    )
                    + "\n"
                )
        with cmp_path.open("a") as f:
            for row in compare(case, record):
                f.write(json.dumps(row) + "\n")
        print(
            f"[{n}/{len(cases)}] {case.ctx.slug} {case.ctx.meeting_date} {case.doc.kind}"
            f" items={len(record.items)} rejected={sum(record.rejected.values())}"
            f" tokens={record.usage.prompt_tokens}+{record.usage.completion_tokens}"
            f" {record.usage.seconds:.0f}s {','.join(record.errors)}",
            flush=True,
        )
    return finish(out, cases, skipped)


def finish(out: Path, cases: list[Case], skipped: dict) -> dict:
    """Metrics from the files, with every shown fact audited against its text."""
    texts = {c.doc.id: c.doc.text for c in cases}
    seats = {c.ctx.slug: c.ctx.seat_count for c in cases}
    keep = {(c.doc.id, c.ctx.meeting_id) for c in cases}
    records, failures = [], []
    unread = []  # a model call failed: not counted for or against the model
    for line in (out / "records.jsonl").read_text().splitlines():
        rec = MeetingRecord.model_validate_json(line)
        if (rec.document_id, rec.meeting_id) not in keep:
            continue
        if any(e.startswith("call_failed") for e in rec.errors):
            unread.append((rec.document_id, rec.meeting_id))
            keep.discard((rec.document_id, rec.meeting_id))
            continue
        records.append(json.loads(line))
        for f in audit(rec, texts[rec.document_id], seat_count=seats[rec.body_slug]):
            failures.append(f"{rec.document_id}: {f}")
    compares = [json.loads(x) for x in (out / "compare.jsonl").read_text().splitlines()]
    compares = [c for c in compares if (c["document_id"], c["meeting_id"]) in keep]
    m = metrics(records, compares, skipped, len(failures))
    m["documents_in_window"] = len(cases)
    m["documents_unread_call_failed"] = len(unread)
    m["model"] = records[0]["method"] if records else None
    (out / "metrics.json").write_text(json.dumps(m, indent=2) + "\n")
    if failures:
        (out / "audit_failures.txt").write_text("\n".join(failures) + "\n")
    return m


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--dsn", help="database URL (default DATABASE_URL); read in a read-only transaction"
    )
    ap.add_argument("--until", type=date.fromisoformat, default=date.today())
    ap.add_argument("--days", type=int, default=183)
    ap.add_argument("--body", action="append", help="limit to these body slugs")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--cache", type=Path, help="keep model replies here; a rerun reuses them")
    ap.add_argument("--metrics-only", action="store_true")
    args = ap.parse_args()

    from ...config import get_settings

    settings = get_settings()
    dsn = args.dsn or settings.database_url
    since = args.until - timedelta(days=args.days)
    cases, skipped = asyncio.run(load_corpus(dsn, since, args.until, args.body))
    if args.limit:
        cases = cases[: args.limit]
    print(
        f"{len(cases)} documents to read ({since} to {args.until}); skipped {skipped}", flush=True
    )
    if args.metrics_only:
        m = finish(args.out, cases, skipped)
    else:
        cfg = ModelConfig.from_env(settings)

        async def go() -> dict:
            async with httpx.AsyncClient() as http:
                ex = GroundedExtractor(ModelClient(cfg, http, args.cache))
                return await run(cases, ex, args.out, skipped)

        m = asyncio.run(go())
    print(
        json.dumps(
            {
                k: m[k]
                for k in (
                    "outcomes",
                    "named_votes",
                    "tallies",
                    "checker",
                    "tokens_per_document",
                    "paid_cost_per_document_usd",
                )
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
