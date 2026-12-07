"""Anomaly detectors — surface the *weird*, not the calendar.

Runs at the end of each ingester poll. One function per rule.
Idempotent: each rule defines its own freshness window and uses
NOT EXISTS to avoid double-surfacing.

v1 ships a single rule: `sponsor_surge` — a legislator filing
disproportionately many bills *for them* in a 7-day window.

Why baseline-relative, not absolute:
  Stakeholder panel (2026-05-07, second round, unanimous) flagged that
  an absolute threshold ("≥4 bills/week") false-positives on every
  leadership member and committee chair during normal filing weeks
  because BLR drafts come back in batches. The journalist would quote
  the false-positive in print; the staffer marks the product
  untrustworthy; the lobbyist tier never adopts. Member-baseline
  normalization (compare each legislator to their own historical
  active-week median) subsumes leadership exclusion — heavy filers
  have high baselines, so their normal weeks don't surge — and gives
  freshmen a sensitive trigger via a fallback baseline.
"""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Absolute floor — surge must clear this before baseline math kicks in,
# so a member with baseline 0 isn't surfaced for filing 1 bill.
SPONSOR_SURGE_FLOOR = 4

# Window for "recent" filings. ISO week dedup key uses the same window
# implicitly (one row per legislator per week).
SPONSOR_SURGE_WINDOW_DAYS = 7

# Multiplier and additive cushion against a member's own baseline.
# Surge fires when count >= max(BASELINE * MULT, BASELINE + ADD).
# The ADD prevents tiny baselines (a member who files once a year)
# from triggering on near-zero increases.
SPONSOR_SURGE_BASELINE_MULT = 2.0
SPONSOR_SURGE_BASELINE_ADD = 2

# Fallback baseline used for legislators with no historical filing
# data (freshmen, or members whose first bill is in this poll's data).
# Picked at the chamber-typical median of ~1-2 bills per active week.
SPONSOR_SURGE_FALLBACK_BASELINE = 1.5


async def detect_sponsor_surge(
    db: AsyncSession, jurisdiction: str = "AR"
) -> int:
    """Surface legislators whose 7-day filing count is unusually high
    *relative to their own historical active-week median*.

    Baseline is computed from each legislator's `active weeks` —
    weeks in which they primary-sponsored ≥1 bill. Recess and other
    zero-weeks don't drag the median down. Members with no history
    use a fallback baseline so freshmen still trigger.

    Jurisdiction-scoped via the bills→sessions join — one state's
    filings never feed another state's baselines or anomalies.

    Idempotent on (legislator_id, ISO week). Re-runs within the same
    week insert nothing.
    """
    sql = f"""
        WITH active_weeks AS (
            -- Per-legislator weekly filing counts, only weeks where
            -- they actually filed something. Recess weeks excluded.
            SELECT
                bs.legislator_id,
                date_trunc('week', b.introduced_date) AS wk,
                count(DISTINCT b.id) AS cnt
            FROM bill_sponsors bs
            JOIN bills b ON b.id = bs.bill_id
            JOIN sessions s ON s.id = b.session_id AND s.jurisdiction = :juris
            WHERE bs.sponsor_type = 'primary'
              AND b.introduced_date IS NOT NULL
              -- Exclude the current 7-day window so today's filings
              -- don't get folded back into their own baseline.
              AND b.introduced_date < current_date - interval '{int(SPONSOR_SURGE_WINDOW_DAYS)} days'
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
            -- This poll's 7-day filing window per legislator.
            SELECT
                bs.legislator_id,
                count(DISTINCT bs.bill_id) AS cnt,
                array_agg(DISTINCT b.bill_id ORDER BY b.bill_id) AS bill_ids
            FROM bill_sponsors bs
            JOIN bills b ON b.id = bs.bill_id
            JOIN sessions s ON s.id = b.session_id AND s.jurisdiction = :juris
            WHERE b.introduced_date >= current_date - interval '{int(SPONSOR_SURGE_WINDOW_DAYS)} days'
              AND b.introduced_date <= current_date
              AND bs.sponsor_type = 'primary'
            GROUP BY bs.legislator_id
        )
        INSERT INTO anomalies (rule, jurisdiction, payload)
        SELECT
            'sponsor_surge',
            :juris,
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
                'week', to_char(now(), 'IYYY-"W"IW')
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
                AND a.jurisdiction = :juris
                AND a.payload->>'legislator_id' = r.legislator_id::text
                AND a.payload->>'week' = to_char(now(), 'IYYY-"W"IW')
          )
    """
    result = await db.execute(text(sql), {"juris": jurisdiction})
    return result.rowcount


# ---------------------------------------------------------------------------
# Rule: cosponsor_cluster
# ---------------------------------------------------------------------------
#
# Surfaces a *recurring set* of cosponsors — same group of legislators
# attached as cosponsors (not primary) to multiple bills inside a short
# window. Captures the lobbyist panel's literal ask: "five bills with the
# same four cosponsors in a week is a coalition forming."
#
# v1 is exact-set matching: cosponsor lists must be identical. Approximate
# matching (subset / overlap ≥ N) is a fast-follow if exact misses too
# many real coalitions in live data.

# Window for cosponsor co-occurrence detection. Wider than sponsor_surge
# because coalitions form over weeks, not days — and exact-match cosponsor
# sets in a 7-day window are essentially never observed in real AR data.
COSPONSOR_CLUSTER_WINDOW_DAYS = 30

# Minimum bills the same triple of cosponsors must appear on together
# inside the window. 3+ is where "coincidence" stops being a plausible
# explanation.
COSPONSOR_CLUSTER_MIN_BILLS = 3

# Cap the cosponsor count per eligible bill: too few (<3) can't form a
# triple; too many (>15) tend to be ceremonial/bipartisan blanket bills
# whose cosponsor lists are noise, not coalition signal.
COSPONSOR_CLUSTER_MIN_COSPONSORS = 3
COSPONSOR_CLUSTER_MAX_COSPONSORS = 15


async def detect_cosponsor_cluster(
    db: AsyncSession, jurisdiction: str = "AR"
) -> int:
    """Surface triples of legislators who cosponsor 3+ of the same bills
    inside a 30-day window. Jurisdiction-scoped via bills→sessions.

    Triples (not full sets) because exact-set matching is essentially never
    observed in real AR data — coalitions form via partial overlap.
    Triples are the smallest unit where co-occurrence stops being
    explainable as coincidence (every pair of legislators on the same
    chamber routinely shares one or two bills; three together repeatedly
    is intent).

    Idempotent on (sorted triple, ISO week).
    """
    sql = f"""
        WITH eligible AS (
            -- Bills introduced in the window with a manageable cosponsor
            -- count. Excludes ceremonial blanket bills.
            SELECT b.id AS bill_uuid, b.bill_id AS bill_measure
            FROM bills b
            JOIN sessions s ON s.id = b.session_id AND s.jurisdiction = :juris
            JOIN bill_sponsors bs ON bs.bill_id = b.id
            WHERE b.introduced_date >= current_date - interval '{int(COSPONSOR_CLUSTER_WINDOW_DAYS)} days'
              AND b.introduced_date <= current_date
              AND bs.sponsor_type <> 'primary'
            GROUP BY b.id, b.bill_id
            HAVING count(*) BETWEEN {int(COSPONSOR_CLUSTER_MIN_COSPONSORS)} AND {int(COSPONSOR_CLUSTER_MAX_COSPONSORS)}
        ),
        triples AS (
            -- Ordered triples (a < b < c) of cosponsor UUIDs per bill.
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
        INSERT INTO anomalies (rule, jurisdiction, payload)
        SELECT
            'cosponsor_cluster',
            :juris,
            jsonb_build_object(
                'legislator_ids', jsonb_build_array(r.a::text, r.b::text, r.c::text),
                'cluster_size', 3,
                'bill_ids', r.bill_measures,
                'bill_count', r.bill_count,
                'window_days', {int(COSPONSOR_CLUSTER_WINDOW_DAYS)},
                'week', to_char(now(), 'IYYY-"W"IW')
            )
        FROM recurring r
        WHERE NOT EXISTS (
            SELECT 1 FROM anomalies a
            WHERE a.rule = 'cosponsor_cluster'
              AND a.jurisdiction = :juris
              AND a.payload->>'week' = to_char(now(), 'IYYY-"W"IW')
              AND a.payload->'legislator_ids' @> to_jsonb(r.a::text)
              AND a.payload->'legislator_ids' @> to_jsonb(r.b::text)
              AND a.payload->'legislator_ids' @> to_jsonb(r.c::text)
              AND jsonb_array_length(a.payload->'legislator_ids') = 3
        )
    """
    result = await db.execute(text(sql), {"juris": jurisdiction})
    return result.rowcount


async def run_anomaly_detectors(
    db: AsyncSession, jurisdiction: str = "AR"
) -> None:
    """Run every detector scoped to one jurisdiction.

    Detectors stay AR-only this milestone — MS is in interim, and its
    baselines/caucus math need their own calibration pass before the
    rules are credible there. Enabling a state later = one more call
    with its code.
    """
    surge = await detect_sponsor_surge(db, jurisdiction)
    cluster = await detect_cosponsor_cluster(db, jurisdiction)
    against_bill = await detect_voted_against_own_bill(db, jurisdiction)
    against_caucus = await detect_voted_against_own_caucus(db, jurisdiction)
    await db.commit()
    if surge or cluster or against_bill or against_caucus:
        logger.info(
            "anomalies surfaced: sponsor_surge=%d cosponsor_cluster=%d "
            "voted_against_own_bill=%d voted_against_own_caucus=%d",
            surge,
            cluster,
            against_bill,
            against_caucus,
        )


# ---------------------------------------------------------------------------
# Rule: voted_against_own_bill
# ---------------------------------------------------------------------------
#
# Primary sponsor voted N (or P/NV — anything other than Y) on their own
# bill. Highest signal-to-noise vote anomaly: sponsors don't routinely
# bail on their own bills; when they do, something happened in the room
# (gut-and-amend, surprise floor amendment, last-minute coalition shift).
#
# Lobbyist + operative + journalist all named this in 2026-05-08 panel.

# Treat anything-not-yea by the primary sponsor as a defection. P/NV/E
# count too — staffer noted that "voting present on your own bill" is
# the same political signal as a no, just dressed up.
async def detect_voted_against_own_bill(
    db: AsyncSession, jurisdiction: str = "AR"
) -> int:
    """Surface primary sponsors who didn't vote yea on their own bill.
    Jurisdiction-scoped via bills→sessions.

    Idempotent on (vote_id, legislator_id).
    """
    sql = """
        INSERT INTO anomalies (rule, jurisdiction, payload)
        SELECT
            'voted_against_own_bill',
            :juris,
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
                'source_url', rcv.source_url
            )
        FROM roll_call_votes rcv
        JOIN bills b ON b.id = rcv.bill_id
        JOIN sessions s ON s.id = b.session_id AND s.jurisdiction = :juris
        JOIN bill_sponsors bs
            ON bs.bill_id = rcv.bill_id AND bs.sponsor_type = 'primary'
        JOIN legislator_votes lv
            ON lv.vote_id = rcv.id AND lv.legislator_id = bs.legislator_id
        WHERE lv.position <> 'Y'
          AND NOT EXISTS (
              SELECT 1 FROM anomalies a
              WHERE a.rule = 'voted_against_own_bill'
                AND (a.payload->>'vote_id')::uuid = rcv.id
                AND (a.payload->>'legislator_id')::uuid = lv.legislator_id
          )
    """
    result = await db.execute(text(sql), {"juris": jurisdiction})
    return result.rowcount


# ---------------------------------------------------------------------------
# Rule: voted_against_own_caucus
# ---------------------------------------------------------------------------
#
# Operative panelist's lead ask. A legislator broke from the majority of
# their party caucus on a recorded vote. Independents and caucus-of-one
# parties skipped (no caucus to break from).
#
# Panel 2026-05-08 rule-tightening: the unfiltered version produced
# ~5,263 rows on 2025R history because routine 32-1 procedural votes
# were treated as equivalent to contested floor votes. Lobbyist +
# staffer + journalist + operative all flagged this as garbage signal.
# Now gated to votes that are *contested either chamber-wide or within
# the caucus*: chamber-margin < CAUCUS_MARGIN_THRESHOLD OR
# caucus internal split below CAUCUS_UNIFIED_THRESHOLD.

# Minimum caucus size for the vote to count as "the caucus voted X" —
# below this, sample size is too small to call a majority position.
CAUCUS_MIN_VOTERS = 5

# Chamber-wide margin (|yeas - nays|) below which a caucus defection
# carries political signal. Above this, the vote was lopsided and one
# member breaking rank is noise (bathroom break, errant button, etc).
CAUCUS_MARGIN_THRESHOLD = 10

# Caucus unified-share floor: max(Y_in_caucus, N_in_caucus) / caucus_size.
# A caucus that's <80% unified is itself contested — defections from
# either side are politically meaningful even if the chamber overall
# wasn't close.
CAUCUS_UNIFIED_THRESHOLD = 0.80


async def detect_voted_against_own_caucus(
    db: AsyncSession, jurisdiction: str = "AR"
) -> int:
    """Surface legislators who voted against their party's majority on a
    contested recorded vote. See the module-level note for the
    panel-driven thresholds. Jurisdiction-scoped on both sides: the
    caucus tally only counts the state's own members (l.jurisdiction)
    and only the state's bills surface (bills→sessions).

    Idempotent on (vote_id, legislator_id).
    """
    sql = f"""
        WITH party_votes AS (
            SELECT
                lv.vote_id,
                l.party,
                lv.legislator_id,
                lv.position
            FROM legislator_votes lv
            JOIN legislators l ON l.id = lv.legislator_id
            WHERE l.party IN ('R', 'D')
              AND l.jurisdiction = :juris
              AND lv.position IN ('Y', 'N')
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
        INSERT INTO anomalies (rule, jurisdiction, payload)
        SELECT
            'voted_against_own_caucus',
            :juris,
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
                'source_url', rcv.source_url
            )
        FROM party_votes pv
        JOIN caucus_position cp
            ON cp.vote_id = pv.vote_id AND cp.party = pv.party
        JOIN roll_call_votes rcv ON rcv.id = pv.vote_id
        JOIN bills b ON b.id = rcv.bill_id
        JOIN sessions s ON s.id = b.session_id AND s.jurisdiction = :juris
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
    result = await db.execute(text(sql), {"juris": jurisdiction})
    return result.rowcount
