"""Backfill anomalies for a historical date — dev/demo unblocking.

Runs the anomaly detectors with `current_date` swapped for a chosen
historical date, using the same baseline-relative logic as the live
detector. Surfaces realistic anomaly rows from active-session data
so the off-season `/feed` isn't empty during development and demos.

Usage:
    uv run python -m legtrack_platform.scripts.backfill_anomalies \\
        --as-of 2025-03-15

You can run this multiple times against different historical weeks
to stack realistic data into the feed. Each run is idempotent within
its own ISO week (the detector's natural dedup key).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import date, datetime

from sqlalchemy import text

from ..db import session_scope
from ..workers.anomaly_detect import (
    CAUCUS_MARGIN_THRESHOLD,
    CAUCUS_MIN_VOTERS,
    CAUCUS_UNIFIED_THRESHOLD,
    COSPONSOR_CLUSTER_MAX_COSPONSORS,
    COSPONSOR_CLUSTER_MIN_BILLS,
    COSPONSOR_CLUSTER_MIN_COSPONSORS,
    COSPONSOR_CLUSTER_WINDOW_DAYS,
    SPONSOR_SURGE_BASELINE_ADD,
    SPONSOR_SURGE_BASELINE_MULT,
    SPONSOR_SURGE_FALLBACK_BASELINE,
    SPONSOR_SURGE_FLOOR,
    SPONSOR_SURGE_WINDOW_DAYS,
)

logger = logging.getLogger(__name__)


async def backfill_sponsor_surge(as_of: date) -> int:
    """Replay sponsor_surge detection as if today were `as_of`.

    Mirrors detect_sponsor_surge() exactly; only difference is
    current_date → :as_of, baseline window excludes the as_of's 7-day
    window, and the surfaced_at + week key reflect the historical date.
    """
    sql = f"""
        WITH active_weeks AS (
            SELECT
                bs.legislator_id,
                date_trunc('week', b.introduced_date) AS wk,
                count(DISTINCT b.id) AS cnt
            FROM bill_sponsors bs
            JOIN bills b ON b.id = bs.bill_id
            WHERE bs.sponsor_type = 'primary'
              AND b.introduced_date IS NOT NULL
              AND b.introduced_date < cast(:as_of as date) - interval '{int(SPONSOR_SURGE_WINDOW_DAYS)} days'
            GROUP BY bs.legislator_id, date_trunc('week', b.introduced_date)
        ),
        baseline AS (
            SELECT
                legislator_id,
                percentile_cont(0.5) WITHIN GROUP (ORDER BY cnt) AS median_weekly,
                count(*) AS active_weeks_observed
            FROM active_weeks
            GROUP BY legislator_id
        ),
        recent AS (
            SELECT
                bs.legislator_id,
                count(DISTINCT bs.bill_id) AS cnt,
                array_agg(DISTINCT b.bill_id ORDER BY b.bill_id) AS bill_ids
            FROM bill_sponsors bs
            JOIN bills b ON b.id = bs.bill_id
            WHERE b.introduced_date >= cast(:as_of as date) - interval '{int(SPONSOR_SURGE_WINDOW_DAYS)} days'
              AND b.introduced_date <= cast(:as_of as date)
              AND bs.sponsor_type = 'primary'
            GROUP BY bs.legislator_id
        )
        INSERT INTO anomalies (rule, surfaced_at, payload)
        SELECT
            'sponsor_surge',
            (cast(:as_of as date))::timestamptz,
            jsonb_build_object(
                'legislator_id', r.legislator_id::text,
                'count', r.cnt,
                'bill_ids', r.bill_ids,
                'window_days', {int(SPONSOR_SURGE_WINDOW_DAYS)},
                'baseline_weekly', round(coalesce(b.median_weekly, {float(SPONSOR_SURGE_FALLBACK_BASELINE)})::numeric, 1),
                'baseline_observed_weeks', coalesce(b.active_weeks_observed, 0),
                'threshold_used', round(GREATEST(
                    coalesce(b.median_weekly, {float(SPONSOR_SURGE_FALLBACK_BASELINE)}) * {float(SPONSOR_SURGE_BASELINE_MULT)},
                    coalesce(b.median_weekly, {float(SPONSOR_SURGE_FALLBACK_BASELINE)}) + {int(SPONSOR_SURGE_BASELINE_ADD)},
                    {float(SPONSOR_SURGE_FLOOR)}
                )::numeric, 1),
                'week', to_char(cast(:as_of as date), 'IYYY-"W"IW'),
                'backfilled', true
            )
        FROM recent r
        LEFT JOIN baseline b ON b.legislator_id = r.legislator_id
        WHERE r.cnt >= {int(SPONSOR_SURGE_FLOOR)}
          AND r.cnt >= GREATEST(
              coalesce(b.median_weekly, {float(SPONSOR_SURGE_FALLBACK_BASELINE)}) * {float(SPONSOR_SURGE_BASELINE_MULT)},
              coalesce(b.median_weekly, {float(SPONSOR_SURGE_FALLBACK_BASELINE)}) + {int(SPONSOR_SURGE_BASELINE_ADD)}
          )
          AND NOT EXISTS (
              SELECT 1 FROM anomalies a
              WHERE a.rule = 'sponsor_surge'
                AND a.payload->>'legislator_id' = r.legislator_id::text
                AND a.payload->>'week' = to_char(cast(:as_of as date), 'IYYY-"W"IW')
          )
    """
    async with session_scope() as db:
        result = await db.execute(text(sql), {"as_of": as_of})
        count = result.rowcount
        await db.commit()
    return count


async def backfill_cosponsor_cluster(as_of: date) -> int:
    sql = f"""
        WITH eligible AS (
            SELECT b.id AS bill_uuid, b.bill_id AS bill_measure
            FROM bills b
            JOIN bill_sponsors bs ON bs.bill_id = b.id
            WHERE b.introduced_date >= cast(:as_of as date) - interval '{int(COSPONSOR_CLUSTER_WINDOW_DAYS)} days'
              AND b.introduced_date <= cast(:as_of as date)
              AND bs.sponsor_type <> 'primary'
            GROUP BY b.id, b.bill_id
            HAVING count(*) BETWEEN {int(COSPONSOR_CLUSTER_MIN_COSPONSORS)} AND {int(COSPONSOR_CLUSTER_MAX_COSPONSORS)}
        ),
        triples AS (
            SELECT
                bs1.legislator_id AS a,
                bs2.legislator_id AS b,
                bs3.legislator_id AS c,
                e.bill_measure
            FROM eligible e
            JOIN bill_sponsors bs1 ON bs1.bill_id = e.bill_uuid AND bs1.sponsor_type <> 'primary'
            JOIN bill_sponsors bs2 ON bs2.bill_id = e.bill_uuid AND bs2.sponsor_type <> 'primary'
                                 AND bs2.legislator_id > bs1.legislator_id
            JOIN bill_sponsors bs3 ON bs3.bill_id = e.bill_uuid AND bs3.sponsor_type <> 'primary'
                                 AND bs3.legislator_id > bs2.legislator_id
        ),
        recurring AS (
            SELECT
                a, b, c,
                array_agg(DISTINCT bill_measure ORDER BY bill_measure) AS bill_measures,
                count(DISTINCT bill_measure) AS bill_count
            FROM triples
            GROUP BY a, b, c
            HAVING count(DISTINCT bill_measure) >= {int(COSPONSOR_CLUSTER_MIN_BILLS)}
        )
        INSERT INTO anomalies (rule, surfaced_at, payload)
        SELECT
            'cosponsor_cluster',
            (cast(:as_of as date))::timestamptz,
            jsonb_build_object(
                'legislator_ids', jsonb_build_array(r.a::text, r.b::text, r.c::text),
                'cluster_size', 3,
                'bill_ids', r.bill_measures,
                'bill_count', r.bill_count,
                'window_days', {int(COSPONSOR_CLUSTER_WINDOW_DAYS)},
                'week', to_char(cast(:as_of as date), 'IYYY-"W"IW'),
                'backfilled', true
            )
        FROM recurring r
        WHERE NOT EXISTS (
            SELECT 1 FROM anomalies a
            WHERE a.rule = 'cosponsor_cluster'
              AND a.payload->>'week' = to_char(cast(:as_of as date), 'IYYY-"W"IW')
              AND a.payload->'legislator_ids' @> to_jsonb(r.a::text)
              AND a.payload->'legislator_ids' @> to_jsonb(r.b::text)
              AND a.payload->'legislator_ids' @> to_jsonb(r.c::text)
              AND jsonb_array_length(a.payload->'legislator_ids') = 3
        )
    """
    async with session_scope() as db:
        result = await db.execute(text(sql), {"as_of": as_of})
        count = result.rowcount
        await db.commit()
    return count


async def backfill_voted_against_own_bill(as_of: date | None) -> int:
    """Surface primary sponsors who didn't vote yea on their own bill,
    for votes up to and including `as_of` (or all votes if None).

    `surfaced_at` is set to the vote_date so the feed orders rows
    chronologically with the actual event.
    """
    sql = """
        INSERT INTO anomalies (rule, surfaced_at, payload)
        SELECT
            'voted_against_own_bill',
            COALESCE(rcv.vote_date, now()),
            jsonb_build_object(
                'legislator_id', lv.legislator_id::text,
                'bill_id', b.bill_id,
                'vote_id', rcv.id::text,
                'chamber', rcv.chamber,
                'arkleg_rcs', rcv.arkleg_rcs,
                'vote_date', rcv.vote_date,
                'position', lv.position,
                'yeas', rcv.yeas,
                'nays', rcv.nays,
                'source_url', rcv.source_url,
                'backfilled', true
            )
        FROM roll_call_votes rcv
        JOIN bills b ON b.id = rcv.bill_id
        JOIN bill_sponsors bs
            ON bs.bill_id = rcv.bill_id AND bs.sponsor_type = 'primary'
        JOIN legislator_votes lv
            ON lv.vote_id = rcv.id AND lv.legislator_id = bs.legislator_id
        WHERE lv.position <> 'Y'
          AND (cast(:as_of as date) IS NULL OR rcv.vote_date <= cast(:as_of as date) + interval '1 day')
          AND NOT EXISTS (
              SELECT 1 FROM anomalies a
              WHERE a.rule = 'voted_against_own_bill'
                AND (a.payload->>'vote_id')::uuid = rcv.id
                AND (a.payload->>'legislator_id')::uuid = lv.legislator_id
          )
    """
    async with session_scope() as db:
        result = await db.execute(text(sql), {"as_of": as_of})
        count = result.rowcount
        await db.commit()
    return count


async def backfill_voted_against_own_caucus(as_of: date | None) -> int:
    sql = f"""
        WITH party_votes AS (
            SELECT
                lv.vote_id,
                l.party,
                lv.legislator_id,
                lv.position
            FROM legislator_votes lv
            JOIN legislators l ON l.id = lv.legislator_id
            JOIN roll_call_votes rcv ON rcv.id = lv.vote_id
            WHERE l.party IN ('R', 'D')
              AND lv.position IN ('Y', 'N')
              AND (cast(:as_of as date) IS NULL OR rcv.vote_date <= cast(:as_of as date) + interval '1 day')
        ),
        caucus_tally AS (
            SELECT
                vote_id,
                party,
                count(*) FILTER (WHERE position = 'Y') AS yeas,
                count(*) FILTER (WHERE position = 'N') AS nays,
                count(*) AS total
            FROM party_votes
            GROUP BY vote_id, party
        ),
        caucus_position AS (
            SELECT
                vote_id,
                party,
                CASE
                    WHEN yeas > nays THEN 'Y'
                    WHEN nays > yeas THEN 'N'
                    ELSE NULL
                END AS majority_position,
                yeas AS caucus_yeas,
                nays AS caucus_nays,
                total AS caucus_size,
                GREATEST(yeas, nays)::float / NULLIF(total, 0) AS unified_share
            FROM caucus_tally
            WHERE total >= {int(CAUCUS_MIN_VOTERS)}
        )
        INSERT INTO anomalies (rule, surfaced_at, payload)
        SELECT
            'voted_against_own_caucus',
            COALESCE(rcv.vote_date, now()),
            jsonb_build_object(
                'legislator_id', pv.legislator_id::text,
                'bill_id', b.bill_id,
                'vote_id', rcv.id::text,
                'chamber', rcv.chamber,
                'arkleg_rcs', rcv.arkleg_rcs,
                'vote_date', rcv.vote_date,
                'party', pv.party,
                'member_position', pv.position,
                'caucus_majority', cp.majority_position,
                'caucus_yeas', cp.caucus_yeas,
                'caucus_nays', cp.caucus_nays,
                'caucus_size', cp.caucus_size,
                'caucus_unified_share', round(cp.unified_share::numeric, 2),
                'chamber_margin', abs(rcv.yeas - rcv.nays),
                'source_url', rcv.source_url,
                'backfilled', true
            )
        FROM party_votes pv
        JOIN caucus_position cp
            ON cp.vote_id = pv.vote_id AND cp.party = pv.party
        JOIN roll_call_votes rcv ON rcv.id = pv.vote_id
        JOIN bills b ON b.id = rcv.bill_id
        WHERE cp.majority_position IS NOT NULL
          AND pv.position <> cp.majority_position
          AND (
              abs(rcv.yeas - rcv.nays) < {int(CAUCUS_MARGIN_THRESHOLD)}
              OR cp.unified_share < {float(CAUCUS_UNIFIED_THRESHOLD)}
          )
          AND NOT EXISTS (
              SELECT 1 FROM anomalies a
              WHERE a.rule = 'voted_against_own_caucus'
                AND (a.payload->>'vote_id')::uuid = rcv.id
                AND (a.payload->>'legislator_id')::uuid = pv.legislator_id
          )
    """
    async with session_scope() as db:
        result = await db.execute(text(sql), {"as_of": as_of})
        count = result.rowcount
        await db.commit()
    return count


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--as-of",
        help="Date to treat as today (YYYY-MM-DD). Required for sponsor "
        "rules; for vote rules, restricts to votes on/before this date "
        "(omit to backfill all historical votes).",
    )
    p.add_argument(
        "--vote-rules-only",
        action="store_true",
        help="Skip sponsor_surge / cosponsor_cluster; run only the "
        "vote-based rules (no --as-of needed).",
    )
    args = p.parse_args()

    as_of: date | None = None
    if args.as_of:
        try:
            as_of = datetime.strptime(args.as_of, "%Y-%m-%d").date()
        except ValueError as exc:
            raise SystemExit(f"--as-of must be YYYY-MM-DD: {exc}") from None

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    surge = cluster = 0
    if not args.vote_rules_only:
        if as_of is None:
            raise SystemExit("--as-of required unless --vote-rules-only")
        surge = await backfill_sponsor_surge(as_of)
        cluster = await backfill_cosponsor_cluster(as_of)

    against_bill = await backfill_voted_against_own_bill(as_of)
    against_caucus = await backfill_voted_against_own_caucus(as_of)

    if args.vote_rules_only:
        print(
            f"vote rules: voted_against_own_bill={against_bill} "
            f"voted_against_own_caucus={against_caucus}"
        )
    else:
        print(
            f"week of {as_of}: sponsor_surge={surge} "
            f"cosponsor_cluster={cluster} "
            f"voted_against_own_bill={against_bill} "
            f"voted_against_own_caucus={against_caucus}"
        )


if __name__ == "__main__":
    asyncio.run(main())
