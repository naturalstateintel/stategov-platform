"""Read-only verification of the MS data spine after a dataset backfill.

Run against prod right after the first `poll_once_dataset()` (Phase 4 of the
spine plan) — every check is a SELECT; nothing is written. Expected shape for
the locked backfill scope (2025R + 2025 1st Special + 2026R):

    bills ≈ 3707 / a handful / ≈ 4006 per session
    >99% of bills carry actions; sponsor + vote people-resolution ≈ 100%
    dispositions mostly died_* / enacted (sine-die sessions), pending only
      for enrolled-awaiting-governor stragglers
    bill_version_texts MS count == 0 (full-text extraction is AR-only)
    zero anomalies created after the backfill started (detectors are AR-scoped)

Usage (vault [stateleg-v2] DATABASE_URL, or Railway `railway run`):
    uv run python -m legtrack_platform.scripts.verify_ms_spine \\
        [--since 2026-06-10T00:00:00+00:00]

`--since` is the pre-backfill cutoff for the anomaly-silence check; defaults
to 24h ago.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from ..db import session_scope

logger = logging.getLogger(__name__)


async def run(since: datetime) -> None:
    async with session_scope() as db:
        print("== MS sessions / bills ==")
        rows = (
            await db.execute(
                text(
                    """
                    SELECT s.code, s.name, COUNT(b.id) AS bills,
                           COUNT(b.id) FILTER (WHERE b.status IS NOT NULL) AS with_status
                    FROM sessions s
                    LEFT JOIN bills b ON b.session_id = s.id
                    WHERE s.jurisdiction = 'MS'
                    GROUP BY s.code, s.name ORDER BY s.code
                    """
                )
            )
        ).all()
        for r in rows:
            print(f"  {r.code:8} {r.bills:5} bills ({r.with_status} with status)  {r.name}")

        print("== action coverage (bills with >=1 action) ==")
        r = (
            await db.execute(
                text(
                    """
                    SELECT COUNT(DISTINCT b.id) AS bills,
                           COUNT(DISTINCT ba.bill_id) AS with_actions
                    FROM bills b
                    JOIN sessions s ON s.id = b.session_id AND s.jurisdiction = 'MS'
                    LEFT JOIN bill_actions ba ON ba.bill_id = b.id
                    """
                )
            )
        ).one()
        pct = 100.0 * r.with_actions / r.bills if r.bills else 0.0
        print(f"  {r.with_actions}/{r.bills} ({pct:.1f}%) — expect >99%")

        print("== disposition distribution ==")
        for r in (
            await db.execute(
                text(
                    """
                    SELECT b.disposition, COUNT(*) AS n
                    FROM bills b
                    JOIN sessions s ON s.id = b.session_id AND s.jurisdiction = 'MS'
                    GROUP BY b.disposition ORDER BY n DESC
                    """
                )
            )
        ).all():
            print(f"  {r.disposition:20} {r.n}")

        print("== sponsors ==")
        r = (
            await db.execute(
                text(
                    """
                    SELECT COUNT(*) AS rows,
                           COUNT(DISTINCT bs.bill_id) AS bills_with_sponsors
                    FROM bill_sponsors bs
                    JOIN bills b ON b.id = bs.bill_id
                    JOIN sessions s ON s.id = b.session_id AND s.jurisdiction = 'MS'
                    """
                )
            )
        ).one()
        print(f"  {r.rows} sponsor rows across {r.bills_with_sponsors} bills")

        print("== roll calls ==")
        r = (
            await db.execute(
                text(
                    """
                    SELECT COUNT(DISTINCT rcv.id) AS headers,
                           COUNT(lv.vote_id) AS member_rows
                    FROM roll_call_votes rcv
                    JOIN bills b ON b.id = rcv.bill_id
                    JOIN sessions s ON s.id = b.session_id AND s.jurisdiction = 'MS'
                    LEFT JOIN legislator_votes lv ON lv.vote_id = rcv.id
                    """
                )
            )
        ).one()
        print(f"  {r.headers} headers, {r.member_rows} member votes")

        print("== member-position sum check (5 sample roll calls) ==")
        for r in (
            await db.execute(
                text(
                    """
                    SELECT rcv.arkleg_rcs, rcv.yeas + rcv.nays + rcv.non_voting
                             + rcv.excused AS header_total,
                           COUNT(lv.vote_id) AS member_rows, rcv.source_url
                    FROM roll_call_votes rcv
                    JOIN bills b ON b.id = rcv.bill_id
                    JOIN sessions s ON s.id = b.session_id AND s.jurisdiction = 'MS'
                    LEFT JOIN legislator_votes lv ON lv.vote_id = rcv.id
                    GROUP BY rcv.id ORDER BY rcv.vote_date DESC NULLS LAST LIMIT 5
                    """
                )
            )
        ).all():
            flag = "" if r.header_total == r.member_rows else "  <-- MISMATCH"
            print(
                f"  rcs {r.arkleg_rcs}: header {r.header_total} vs "
                f"{r.member_rows} member rows{flag}\n    {r.source_url}"
            )

        print("== version full-text leak check (must be 0) ==")
        r = (
            await db.execute(
                text(
                    """
                    SELECT COUNT(*) AS n
                    FROM bill_version_texts bvt
                    JOIN bill_versions bv ON bv.id = bvt.bill_version_id
                    JOIN bills b ON b.id = bv.bill_id
                    JOIN sessions s ON s.id = b.session_id AND s.jurisdiction = 'MS'
                    """
                )
            )
        ).one()
        print(f"  MS bill_version_texts: {r.n}")

        print(f"== anomaly silence since {since.isoformat()} (must be 0) ==")
        r = (
            await db.execute(
                text("SELECT COUNT(*) AS n FROM anomalies WHERE surfaced_at >= :t"),
                {"t": since},
            )
        ).one()
        print(f"  anomalies surfaced since cutoff: {r.n}")

        print("== legiscan usage ==")
        for r in (
            await db.execute(
                text(
                    "SELECT month, calls FROM legiscan_api_usage ORDER BY month DESC LIMIT 2"
                )
            )
        ).all():
            print(f"  {r.month}: {r.calls} calls")


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--since",
        type=datetime.fromisoformat,
        default=datetime.now(UTC) - timedelta(hours=24),
        help="pre-backfill cutoff for the anomaly-silence check (ISO 8601)",
    )
    args = parser.parse_args()
    since = args.since
    if since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    asyncio.run(run(since))


if __name__ == "__main__":
    main()
