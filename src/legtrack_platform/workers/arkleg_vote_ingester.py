"""ArkLeg roll-call vote ingester.

Discovers roll-call votes via `bill_actions.arkleg_rcs` (populated by
the FTP ingester from ChamberActions.txt), fetches each per-vote HTML
page from `/Bills/Votes`, parses it, and persists into
`roll_call_votes` + `legislator_votes`.

Runs as a separate Railway service so vote-page traffic doesn't share
a process with the FTP poller. Every 5 minutes in the day and 15 at
night (idempotent: pages already in `roll_call_votes` are skipped).

Member resolution: ArkLeg's vote pages reference each member by their
"short name" (e.g. "F. Allen", "Achor") — the same form stored on
`legislators.sponsor_name`. Direct map covers ~all members. Fallback
chain through `entity_aliases` would handle renames / drift; not
needed today, plumbed for the future.

Voice votes are filtered out by description (`Sounding of the Ballot`)
because they carry an RCS but no per-member breakdown.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import time
from collections import defaultdict
from typing import Any

import httpx
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import session_scope
from ..models import Legislator, LegislatorVote, RollCallVote
from . import arkleg_votes, cadence
from .alert_events import emit_vote_recorded_events
from .anomaly_detect import (
    detect_voted_against_own_bill,
    detect_voted_against_own_caucus,
)
from .notification_router import run_router_if_owned
from .notifier import dispatch_pending_alerts

logger = logging.getLogger(__name__)

# A roll call the FTP ingester discovers gets its tally within minutes in the
# day (6 AM to 11 PM Central), when the chambers vote. Pages already stored are
# skipped, so each pass fetches only new or still-empty pages.
POLL_DAY_SECONDS = cadence.env_seconds("ARKLEG_VOTES_DAY_SECONDS", 5 * 60)
POLL_NIGHT_SECONDS = cadence.env_seconds("ARKLEG_VOTES_NIGHT_SECONDS", 15 * 60)
# Re-check incomplete roll calls newer than this on every pass. Older partial
# roll calls (e.g. departed members unresolved against the active roster) wait
# for a roster change or the periodic repair window instead of re-scraping on
# every 5-minute cycle.
INCOMPLETE_RETRY_DAYS = max(0, int(cadence.env_seconds("ARKLEG_VOTES_RETRY_DAYS", 14)))
REPAIR_INTERVAL_SECONDS = cadence.env_seconds("ARKLEG_VOTES_REPAIR_INTERVAL_SECONDS", 24 * 60 * 60)

_last_roster_fingerprint: str | None = None
_last_repair_monotonic: float = -float("inf")

# Page-fetch concurrency. ArkLeg is a single shared origin — keep this
# small to be a good citizen.
FETCH_CONCURRENCY = 4

# Voice-vote markers. RCS numbers can attach to these in the FTP feed
# but the vote page has no per-member rows.
_VOICE_MARKERS = ("sounding of the ballot",)


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


async def _roster_fingerprint(db: AsyncSession) -> str:
    """Stable digest of AR legislator name keys so roster updates trigger repair."""
    rows = (
        await db.execute(
            select(Legislator.id, Legislator.chamber, Legislator.sponsor_name, Legislator.last_name)
            .where(Legislator.jurisdiction == "AR")
            .order_by(Legislator.id)
        )
    ).all()
    h = hashlib.sha256()
    for lid, chamber, sn, ln in rows:
        h.update(f"{lid}|{chamber or ''}|{sn or ''}|{ln or ''}\n".encode())
    return h.hexdigest()[:16]


def _should_repair_stale_incomplete(
    fingerprint: str, *, now_monotonic: float | None = None, repair_interval: float = REPAIR_INTERVAL_SECONDS
) -> bool:
    """Return True once per repair_interval or whenever the AR legislator roster changes."""
    now = time.monotonic() if now_monotonic is None else now_monotonic
    if _last_roster_fingerprint is None:
        return False
    if fingerprint != _last_roster_fingerprint:
        return True
    return (now - _last_repair_monotonic) >= repair_interval


async def _discover_pending(
    db: AsyncSession,
    *,
    include_stale_incomplete: bool = True,
    recent_days: int = INCOMPLETE_RETRY_DAYS,
) -> list[dict[str, Any]]:
    """Return (bill_id, bill_number, chamber, rcs, session_code) tuples
    for actions with an RCS that we haven't yet ingested.

    When ``include_stale_incomplete`` is False, already-ingested roll calls with
    at least one ``legislator_votes`` row and ``action_date`` older than
    ``recent_days`` are skipped so historical votes with permanently departed
    unresolved members are not re-scraped on every 5-minute poll.
    """
    sql = text(
        """
        SELECT
            ba.bill_id AS bill_uuid,
            b.bill_id AS bill_number,
            ba.chamber AS chamber,
            ba.action_date,
            ba.arkleg_rcs AS rcs,
            s.code AS session_code
        FROM bill_actions ba
        JOIN bills b ON b.id = ba.bill_id
        JOIN sessions s ON s.id = b.session_id
        WHERE ba.arkleg_rcs IS NOT NULL
          AND ba.arkleg_rcs <> ''
          AND (ba.chamber IN ('H', 'S') OR ba.chamber IS NULL)
          -- A BLR-withheld row may carry another bill's RCS.
          AND ba.validation_status IN ('clean', 'approved')
          AND lower(coalesce(ba.action_description, '')) NOT LIKE '%sounding of the ballot%'
          AND NOT EXISTS (
              SELECT 1 FROM roll_call_votes rcv
              WHERE rcv.bill_id = ba.bill_id
                AND (rcv.chamber = ba.chamber OR
                     (ba.chamber IS NULL AND rcv.vote_date = ba.action_date))
                AND rcv.arkleg_rcs = ba.arkleg_rcs
                AND (
                    (SELECT count(*) FROM legislator_votes lv WHERE lv.vote_id = rcv.id)
                        >= coalesce(rcv.yeas, 0) + coalesce(rcv.nays, 0)
                         + coalesce(rcv.present, 0) + coalesce(rcv.non_voting, 0)
                         + coalesce(rcv.excused, 0)
                    OR (
                        NOT :include_stale_incomplete
                        AND (ba.action_date IS NULL OR ba.action_date < CURRENT_DATE - make_interval(days => :recent_days))
                        AND EXISTS (SELECT 1 FROM legislator_votes lv WHERE lv.vote_id = rcv.id)
                    )
                )
          )
        ORDER BY ba.action_date DESC
        """
    )
    rows = (
        await db.execute(
            sql,
            {"include_stale_incomplete": include_stale_incomplete, "recent_days": recent_days},
        )
    ).mappings().all()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Member resolution
# ---------------------------------------------------------------------------


async def _build_short_name_index(db: AsyncSession, chamber: str | None = None) -> dict[str, Any]:
    """short_name → legislator_id, lowercased for tolerant matching.

    Primary surface is `legislators.sponsor_name`. We also throw in the
    last_name as a fallback bucket — ArkLeg's per-vote anchors usually
    use the sponsor-name form, but the fallback covers cases where a
    member doesn't have a sponsor_name set.
    """
    query = select(Legislator.id, Legislator.sponsor_name, Legislator.last_name).where(
        Legislator.jurisdiction == "AR"
    )
    if chamber is not None:
        query = query.where(Legislator.chamber == chamber)
    rows = (await db.execute(query)).all()
    exact: dict[str, set[Any]] = defaultdict(set)
    surnames: dict[str, set[Any]] = defaultdict(set)
    for lid, sn, ln in rows:
        if sn:
            exact[sn.strip().lower()].add(lid)
        if ln:
            surnames[ln.strip().lower()].add(lid)
    # Exact source names win over a surname fallback. Ambiguous names stay
    # unresolved, never assigned according to database row order.
    idx = {name: next(iter(ids)) for name, ids in exact.items() if len(ids) == 1}
    idx.update({name: next(iter(ids)) for name, ids in surnames.items()
                if name not in exact and len(ids) == 1})
    return idx


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


async def _persist_vote(
    db: AsyncSession,
    *,
    bill_uuid: Any,
    chamber: str,
    rcs: str,
    parsed: arkleg_votes.ParsedVote,
    legislator_index: dict[str, Any],
) -> tuple[int, int]:
    """Insert a roll_call_votes header + per-member rows.

    Idempotent on (bill_id, chamber, arkleg_rcs). An existing incomplete
    header can gain missing member joins after roster repair. Returns
    (headers_inserted, member_rows_inserted). This is not source-correction
    reconciliation: changed tallies require separate review.
    """
    stmt = (
        pg_insert(RollCallVote.__table__)
        .values(
            bill_id=bill_uuid,
            chamber=chamber,
            arkleg_rcs=rcs,
            vote_date=parsed.vote_date,
            motion=parsed.motion,
            yeas=parsed.yeas,
            nays=parsed.nays,
            present=parsed.present,
            non_voting=parsed.non_voting,
            excused=parsed.excused,
            source_url=parsed.source_url,
        )
        .on_conflict_do_nothing(
            index_elements=["bill_id", "chamber", "arkleg_rcs"]
        )
        .returning(RollCallVote.__table__.c.id)
    )
    result = (await db.execute(stmt)).scalar_one_or_none()
    inserted = int(result is not None)
    if result is None:
        existing = (await db.execute(select(RollCallVote).where(
            RollCallVote.bill_id == bill_uuid, RollCallVote.chamber == chamber,
            RollCallVote.arkleg_rcs == rcs,
        ).with_for_update())).scalar_one()
        fields = ("yeas", "nays", "present", "non_voting", "excused", "vote_date")
        if any(getattr(existing, field) != getattr(parsed, field) for field in fields):
            logger.warning("rcs %s/%s: source changed; refusing partial member repair", chamber, rcs)
            return (0, 0)
        vote_id = existing.id
    else:
        vote_id = result

    member_rows: list[dict[str, Any]] = []
    unresolved: list[str] = []
    seen_legislators: set[Any] = set()
    for m in parsed.members:
        key = m.short_name.strip().lower()
        lid = legislator_index.get(key)
        if lid is None:
            unresolved.append(m.short_name)
            continue
        if lid in seen_legislators:
            # Same legislator listed twice — defensive against
            # duplicate anchor markup. Keep the first.
            continue
        seen_legislators.add(lid)
        member_rows.append(
            {
                "vote_id": vote_id,
                "legislator_id": lid,
                "position": m.position,
            }
        )
    written = 0
    if member_rows:
        written = len((await db.execute(
            pg_insert(LegislatorVote.__table__).values(member_rows)
            .on_conflict_do_nothing(index_elements=["vote_id", "legislator_id"])
            .returning(LegislatorVote.legislator_id)
        )).all())
    if unresolved:
        logger.warning(
            "rcs %s/%s: %d members unresolved (e.g. %s)",
            chamber,
            rcs,
            len(unresolved),
            unresolved[:3],
        )
    return (inserted, written)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


async def _fetch_pending_vote(item: dict[str, Any], *, client: httpx.AsyncClient):
    """A ten-column export omits action chamber. Resolve from the vote page,
    never the bill's originating chamber. RCS numbers can collide across
    chambers, so require the exact event instant and one unambiguous match.
    """
    matches = []
    for chamber in ([item["chamber"]] if item["chamber"] else ["H", "S"]):
        parsed = await arkleg_votes.fetch_vote(
            bill_id=item["bill_number"], rcs=item["rcs"], chamber=chamber,
            session_code=item["session_code"], client=client,
        )
        if (parsed is not None and parsed.chamber == {"H": "House", "S": "Senate"}[chamber]
                and parsed.vote_date == item["action_date"]):
            # BLR-03: header bill and chamber must match the action, and the
            # tally must fit the chamber.
            mismatch = arkleg_votes.vote_page_mismatch(
                parsed, bill_id=item["bill_number"], chamber=chamber,
            )
            if mismatch:
                logger.warning("rcs %s/%s: BLR-03 %s; not recorded", chamber, item["rcs"], mismatch)
                continue
            matches.append((dict(item, chamber=chamber), parsed))
    if len(matches) == 1:
        return matches[0]
    logger.warning("rcs %s: %d matching chamber pages; leaving unresolved", item["rcs"], len(matches))
    return item, None


async def _run_router_if_owned() -> None:
    """Route this poll's vote alerts now when the notification router owns
    delivery, rather than leaving them for the ArkLeg ingester's next poll.
    Its own session, fail-isolated like the ArkLeg ingester's router pass."""
    try:
        async with session_scope() as rdb:
            await run_router_if_owned(rdb)
    except Exception:
        logger.exception("notification router failed; continuing")


async def poll_once(*, include_stale_incomplete: bool | None = None) -> None:
    global _last_roster_fingerprint, _last_repair_monotonic
    now_mono = time.monotonic()
    async with session_scope() as db:
        fp = await _roster_fingerprint(db)
        if include_stale_incomplete is None:
            repair = _should_repair_stale_incomplete(fp, now_monotonic=now_mono)
        else:
            repair = include_stale_incomplete
        if _last_roster_fingerprint is None or repair:
            _last_roster_fingerprint = fp
            _last_repair_monotonic = now_mono
        pending = await _discover_pending(db, include_stale_incomplete=repair)
        if not pending:
            logger.info("vote ingester: nothing to fetch")
            return
        legislator_indexes = {chamber: await _build_short_name_index(db, chamber)
                              for chamber in ("H", "S")}

    logger.info("vote ingester: %d roll calls to fetch", len(pending))

    semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)
    headers = {"User-Agent": arkleg_votes._USER_AGENT}
    async with httpx.AsyncClient(
        timeout=15.0, headers=headers, follow_redirects=True
    ) as client:

        async def fetch_with_limit(item: dict[str, Any]) -> tuple[
            dict[str, Any], arkleg_votes.ParsedVote | None
        ]:
            async with semaphore:
                return await _fetch_pending_vote(item, client=client)

        results = await asyncio.gather(
            *(fetch_with_limit(item) for item in pending)
        )

    inserted = 0
    skipped_empty = 0
    members_inserted = 0
    async with session_scope() as db:
        for item, parsed in results:
            if parsed is None:
                continue
            # Empty pages: zero totals AND no members → no recorded vote
            # at this RCS. Don't persist a hollow header; let the next
            # poll retry in case the page hadn't published yet.
            if not parsed.members and (
                parsed.yeas + parsed.nays + parsed.present + parsed.non_voting + parsed.excused
                == 0
            ):
                skipped_empty += 1
                continue
            ins, mem = await _persist_vote(
                db,
                bill_uuid=item["bill_uuid"],
                chamber=item["chamber"],
                rcs=item["rcs"],
                parsed=parsed,
                legislator_index=legislator_indexes[item["chamber"]],
            )
            inserted += ins
            members_inserted += mem
        if inserted:
            await emit_vote_recorded_events(db)
            # Vote-based anomaly rules. Run only when there's new data;
            # the FTP ingester runs sponsor_surge / cosponsor_cluster on
            # every poll.
            against_bill = await detect_voted_against_own_bill(db)
            against_caucus = await detect_voted_against_own_caucus(db)
            if against_bill or against_caucus:
                logger.info(
                    "vote anomalies surfaced: voted_against_own_bill=%d "
                    "voted_against_own_caucus=%d",
                    against_bill,
                    against_caucus,
                )
        await db.commit()
        if inserted:
            # The legacy notifier mails only what it owns (events outside
            # every router window); it reads the windows, not this service's
            # environment, so nothing needs setting here for the cutover.
            await dispatch_pending_alerts(db)
            await _run_router_if_owned()

    logger.info(
        "vote ingester: inserted=%d members=%d skipped_empty=%d",
        inserted,
        members_inserted,
        skipped_empty,
    )


async def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="ArkLeg roll-call vote ingester")
    ap.add_argument("--once", action="store_true", help="run one poll pass and exit (for Railway cron)")
    ap.add_argument("--repair-incomplete", action="store_true", help="re-check historical partial roll calls")
    args = ap.parse_args([] if argv is None else argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.once:
        await poll_once(include_stale_incomplete=bool(args.repair_incomplete))
        return
    logger.info(
        "arkleg vote ingester starting; poll every %ss by day and %ss at night",
        POLL_DAY_SECONDS, POLL_NIGHT_SECONDS,
    )
    while True:
        try:
            if args.repair_incomplete:
                await poll_once(include_stale_incomplete=True)
            else:
                await poll_once()
        except Exception:
            logger.exception("arkleg vote ingester poll failed")
        await asyncio.sleep(cadence.interval(POLL_DAY_SECONDS, POLL_NIGHT_SECONDS))


if __name__ == "__main__":
    import sys

    asyncio.run(main(sys.argv[1:]))
