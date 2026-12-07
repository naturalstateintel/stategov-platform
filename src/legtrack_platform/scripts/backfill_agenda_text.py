"""Backfill scheduled_meetings.agenda_pdf_url and agenda_text for past meetings.

Two passes:

1. Discovery (only with --from): scrape the arkleg calendar for the given
   date range, a week at a time, and set agenda_pdf_url on matching AR
   meetings. The ingester only discovers from today forward, so a meeting
   whose agenda link was missed (for example while the calendar markup
   changed) never gets its URL without this pass.
2. Text: re-download the agenda PDF for meetings that have a URL but no
   stored text and fill agenda_text (also recording the content hash if it
   was missing). Idempotent: only touches rows where agenda_text IS NULL.

Without --from, the text pass covers meetings from `--days` ago onward,
future included. With --from/--to, both passes cover that range of meeting
dates and the text pass stops at now(): meetings still ahead belong to the
ingester's Stage 2, which also pulls the agenda's bills. If this script
recorded their content hash first, Stage 2 would see unchanged bytes and
skip that extraction.

Usage:
    uv run python -m legtrack_platform.scripts.backfill_agenda_text
    uv run python -m legtrack_platform.scripts.backfill_agenda_text --days 365
    uv run python -m legtrack_platform.scripts.backfill_agenda_text --dry-run
    uv run python -m legtrack_platform.scripts.backfill_agenda_text \\
        --from 2026-11-01 --to 2026-11-18 --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text

from ..db import session_scope
from ..workers.agenda_pdf_extractor import clean_agenda_text, extract_text
from ..workers.arkleg_html_calendar import discover_agendas, download_pdf

logger = logging.getLogger(__name__)

_AR_TZ = ZoneInfo("America/Chicago")
# Pause between arkleg requests. The calendar and FTPDocument endpoints are
# slow and time out under bursts; one request at a time with a short gap
# keeps a backfill polite.
_REQUEST_GAP_SECONDS = 1.0


def _ar_midnight(d: date) -> datetime:
    return datetime.combine(d, time.min, tzinfo=_AR_TZ)


async def discover_agenda_urls(
    start: date, end: date, *, dry_run: bool, gap_seconds: float = _REQUEST_GAP_SECONDS
) -> dict[str, int]:
    """Scrape the calendar for [start, end] and set agenda_pdf_url on the
    matching AR meetings whose URL is missing or different."""
    discovered: dict[str, str] = {}
    failed_chunks = 0
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(chunk_start + timedelta(days=6), end)
        try:
            for d in await discover_agendas(chunk_start, chunk_end):
                if d.agenda_pdf_url:
                    discovered[d.arkleg_meeting_id] = d.agenda_pdf_url
        except Exception:
            logger.exception("calendar discovery failed for %s..%s", chunk_start, chunk_end)
            failed_chunks += 1
        chunk_start = chunk_end + timedelta(days=1)
        if chunk_start <= end:
            await asyncio.sleep(gap_seconds)

    logger.info("discovered %d agenda links for %s..%s", len(discovered), start, end)
    updated = 0
    async with session_scope() as db:
        for mid, url in sorted(discovered.items()):
            row = (
                await db.execute(
                    text(
                        "SELECT id, agenda_pdf_url FROM scheduled_meetings "
                        "WHERE jurisdiction = 'AR' AND arkleg_meeting_id = :mid"
                    ),
                    {"mid": mid},
                )
            ).first()
            if row is None:
                logger.info("  %s: no scheduled_meetings row, skipping", mid)
                continue
            if row.agenda_pdf_url == url:
                continue
            logger.info("  %s: agenda_pdf_url %s -> %s", mid, row.agenda_pdf_url, url)
            updated += 1
            if dry_run:
                continue
            await db.execute(
                text("UPDATE scheduled_meetings SET agenda_pdf_url = :url WHERE id = :id"),
                {"url": url, "id": row.id},
            )
        if not dry_run:
            await db.commit()
    return {"discovered": len(discovered), "url_updated": updated, "failed_chunks": failed_chunks}


async def backfill_agenda_text(
    *,
    days: int,
    limit: int | None,
    dry_run: bool,
    start: date | None = None,
    end: date | None = None,
    gap_seconds: float = 0.0,
) -> dict[str, int]:
    params: dict[str, object] = {}
    if start is not None:
        last = end or datetime.now(_AR_TZ).date()
        window_sql = "meeting_date >= :start AND meeting_date < LEAST(:end_excl, now())"
        params["start"] = _ar_midnight(start)
        params["end_excl"] = _ar_midnight(last + timedelta(days=1))
        window_desc = f"{start}..{last}, past only"
    else:
        window_sql = "meeting_date >= now() - make_interval(days => :days)"
        params["days"] = days
        window_desc = f"last {days}d"
    select_sql = f"""
        SELECT id, arkleg_meeting_id, agenda_pdf_url, agenda_pdf_content_hash
        FROM scheduled_meetings
        WHERE agenda_pdf_url IS NOT NULL
          AND agenda_text IS NULL
          AND {window_sql}
        ORDER BY meeting_date DESC
    """
    if limit is not None:
        select_sql += "\n        LIMIT :limit"
        params["limit"] = limit

    async with session_scope() as db:
        rows = (await db.execute(text(select_sql), params)).all()

    logger.info(
        "candidates (agenda_pdf_url set, agenda_text null, %s): %d", window_desc, len(rows)
    )
    if dry_run:
        for r in rows[:50]:
            logger.info("  would fetch %s -> %s", r.arkleg_meeting_id, r.agenda_pdf_url)
        return {"candidates": len(rows), "filled": 0, "empty": 0, "failed": 0}

    filled = empty = failed = 0
    for i, r in enumerate(rows):
        if i and gap_seconds:
            await asyncio.sleep(gap_seconds)
        try:
            pdf_bytes = await download_pdf(r.agenda_pdf_url)
        except Exception as exc:
            logger.warning("fetch failed for %s (%s): %s", r.arkleg_meeting_id, r.agenda_pdf_url, exc)
            failed += 1
            continue
        agenda_text = clean_agenda_text(extract_text(pdf_bytes))
        content_hash = r.agenda_pdf_content_hash or hashlib.sha256(pdf_bytes).hexdigest()
        # Each row in its own transaction so one bad PDF / commit doesn't
        # roll back the whole batch.
        async with session_scope() as db:
            await db.execute(
                text(
                    "UPDATE scheduled_meetings "
                    "SET agenda_text = :agenda_text, "
                    "    agenda_pdf_content_hash = :hash "
                    "WHERE id = :id AND agenda_text IS NULL"
                ),
                {"id": r.id, "agenda_text": agenda_text, "hash": content_hash},
            )
            await db.commit()
        if agenda_text:
            filled += 1
        else:
            # PDF parsed to nothing (scanned/image PDF, or an empty doc) —
            # leave hash recorded but text stays NULL.
            empty += 1
        if (filled + empty + failed) % 25 == 0:
            logger.info("  progress: filled=%d empty=%d failed=%d", filled, empty, failed)

    return {"candidates": len(rows), "filled": filled, "empty": empty, "failed": failed}


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--days", type=int, default=120, help="Lookback window in days when --from is not given (default 120; future always included).")
    p.add_argument("--from", dest="start", type=date.fromisoformat, default=None, help="First meeting date (YYYY-MM-DD). Turns on calendar discovery for the range.")
    p.add_argument("--to", dest="end", type=date.fromisoformat, default=None, help="Last meeting date, inclusive (default today, AR time). Requires --from.")
    p.add_argument("--limit", type=int, default=None, help="Cap rows processed in the text pass (default all).")
    p.add_argument("--dry-run", action="store_true", help="Report what would change without writing (discovery still reads the arkleg calendar).")
    args = p.parse_args()
    if args.end is not None and args.start is None:
        p.error("--to requires --from")
    if args.start is not None and args.end is not None and args.end < args.start:
        p.error("--to is before --from")

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.start is not None:
        end = args.end or datetime.now(_AR_TZ).date()
        d = await discover_agenda_urls(args.start, end, dry_run=args.dry_run)
        print(
            f"agenda_pdf_url discovery: discovered={d['discovered']} "
            f"url_updated={d['url_updated']} failed_chunks={d['failed_chunks']}"
        )
    stats = await backfill_agenda_text(
        days=args.days,
        limit=args.limit,
        dry_run=args.dry_run,
        start=args.start,
        end=args.end,
        gap_seconds=_REQUEST_GAP_SECONDS if args.start is not None else 0.0,
    )
    print(
        f"agenda_text backfill: candidates={stats['candidates']} "
        f"filled={stats['filled']} empty={stats['empty']} failed={stats['failed']}"
    )


if __name__ == "__main__":
    asyncio.run(main())
