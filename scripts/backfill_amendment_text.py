"""Backfill extracted amendment text into `amendment_texts`.

Defaults to DRY RUN: queries pending amendments, resolves their ArkLeg PDF
URLs, prints a summary, and exits without fetching PDFs or mutating Postgres
or object storage. Pass `--apply` to fetch, archive, and upsert.

Never sends mail (`RESEND_API_KEY` is cleared unconditionally at import time).

Usage (from apps/platform-api):

    BACKFILL_DATABASE_URL="postgresql://..." \\
        uv run python scripts/backfill_amendment_text.py \\
            --sessions 2025R,2026F,2026S1,2027R --limit 250 [--apply]
"""

from __future__ import annotations

import argparse
import asyncio
import os
from collections import Counter
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

# Safety guard: this script must never send mail, whatever the environment holds.
os.environ["RESEND_API_KEY"] = ""

import httpx
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from legtrack_platform.workers import followup_lock
from legtrack_platform.workers.amendment_text_ingester import (
    _HTTP_TIMEOUT,
    _USER_AGENT,
    AMENDMENT_TEXT_LEASE,
    MAX_PER_PASS,
    _select_pending,
    extract_pending_amendments,
    resolve_amendment_pdf_url,
)

DEFAULT_SESSIONS = ("2025R", "2026F", "2026S1", "2027R")


def _database_url() -> str:
    url = os.environ.get("BACKFILL_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "Set BACKFILL_DATABASE_URL or DATABASE_URL before running this script."
        )
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]
    return url


def parse_sessions(raw: str | None) -> list[str]:
    """Parse a comma-separated session list into deduplicated session codes."""
    if not raw or not raw.strip():
        return []
    seen: set[str] = set()
    out: list[str] = []
    for part in raw.split(","):
        code = part.strip()
        if code and code not in seen:
            seen.add(code)
            out.append(code)
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Backfill extracted amendment text into amendment_texts (dry-run by default)."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Fetch PDFs and write extracted text to Postgres/S3 (default: dry-run).",
    )
    parser.add_argument(
        "--sessions",
        type=str,
        default=",".join(DEFAULT_SESSIONS),
        help="Comma-separated session codes (default: 2025R,2026F,2026S1,2027R).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=MAX_PER_PASS,
        help=f"Maximum amendments to process in this run (default: {MAX_PER_PASS}).",
    )
    parser.add_argument(
        "--retry-errors",
        action="store_true",
        default=False,
        help="Immediately retry rows currently in extract_status='error'.",
    )
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    args = build_parser().parse_args(argv)
    if args.limit < 1:
        raise SystemExit("--limit must be >= 1")
    args.session_list = parse_sessions(args.sessions)
    return args


async def run(
    *,
    apply: bool = False,
    sessions: Sequence[str] | None = None,
    limit: int = MAX_PER_PASS,
    retry_errors: bool = False,
    database_url: str | None = None,
) -> dict[str, int]:
    """Execute dry-run inspection or bounded extraction passes."""
    url = database_url or _database_url()
    engine = create_async_engine(
        url,
        connect_args={
            "server_settings": {
                "statement_timeout": "120000",
                "lock_timeout": "5000",
            }
        },
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def _scope() -> AsyncIterator[AsyncSession]:
        async with session_factory() as db:
            try:
                yield db
                if apply:
                    await db.commit()
                else:
                    await db.rollback()
            except Exception:
                await db.rollback()
                raise

    try:
        if not apply:
            async with _scope() as db:
                pending = await _select_pending(
                    db, limit, sessions=sessions, retry_errors=retry_errors
                )
            by_session: Counter[str] = Counter()
            resolvable = 0
            unresolvable = 0
            samples: list[str] = []
            for _aid, explicit_url, chamber, number, bill_id, sess_code, juris in pending:
                by_session[sess_code] += 1
                resolved = resolve_amendment_pdf_url(
                    explicit_url,
                    session_code=sess_code,
                    bill_id=bill_id,
                    chamber=chamber,
                    amendment_number=number,
                    jurisdiction=juris,
                )
                if resolved:
                    resolvable += 1
                    if len(samples) < 5:
                        samples.append(f"{sess_code}/{bill_id} {chamber or '?'}{number} -> {resolved}")
                else:
                    unresolvable += 1

            print(
                f"DRY RUN: pending={len(pending)} resolvable={resolvable} "
                f"unresolvable={unresolvable} by_session={dict(by_session)}"
            )
            for sample in samples:
                print(f"  sample: {sample}")
            print("DRY RUN: nothing fetched or written (pass --apply to execute)")
            return {
                "pending": len(pending),
                "resolvable": resolvable,
                "unresolvable": unresolvable,
                "processed": 0,
                "ok": 0,
                "empty": 0,
                "error": 0,
                "archived": 0,
            }

        totals = {"processed": 0, "ok": 0, "empty": 0, "error": 0, "archived": 0}
        remaining = limit
        attempted_ids: set[object] = set()
        async with followup_lock.exclusive(AMENDMENT_TEXT_LEASE, scope=_scope) as lease:
            if lease is None:
                print(
                    "SKIPPED: another process holds the amendment-text lease; "
                    "nothing fetched or written"
                )
                return totals
            async with httpx.AsyncClient(
                timeout=_HTTP_TIMEOUT,
                headers={"User-Agent": _USER_AGENT},
                follow_redirects=True,
            ) as client:
                try:
                    while remaining > 0:
                        batch_limit = min(remaining, MAX_PER_PASS)
                        stats = await extract_pending_amendments(
                            client,
                            limit=batch_limit,
                            sessions=sessions,
                            retry_errors=retry_errors,
                            exclude_ids=attempted_ids,
                            attempted_ids=attempted_ids,
                            lease=lease,
                            scope=_scope,
                        )
                        for key in totals:
                            totals[key] += stats[key]
                        if stats["processed"] < batch_limit:
                            break
                        remaining -= stats["processed"]
                except followup_lock.LeaseLostError:
                    print(
                        "STOPPED: lost amendment-text lease mid-backfill; "
                        "remaining batches skipped"
                    )

        print(
            f"APPLIED: processed={totals['processed']} ok={totals['ok']} "
            f"empty={totals['empty']} error={totals['error']} "
            f"archived={totals['archived']}"
        )
        return totals
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    asyncio.run(
        run(
            apply=args.apply,
            sessions=args.session_list or None,
            limit=args.limit,
            retry_errors=args.retry_errors,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
