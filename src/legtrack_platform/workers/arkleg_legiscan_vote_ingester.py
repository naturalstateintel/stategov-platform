"""Arkansas roll-call VOTE backfill via LegiScan datasets (feedback#23).

The ArkLeg pipeline gets bills + actions from the ArkLeg FTPS feed and versions
from `legiscan_versions_ingester`. Its roll-call votes come from the ArkLeg HTML
vote pages (`arkleg_vote_ingester`) — but those pages only ever populated the
2025 regular session. Verified prod gap 2026-07-07: the 2026 fiscal session
(2026F) and the 2026 extraordinary session (2026S1) each have enacted Acts
(SB1 -> Act 2, HB1001 -> Act 1) yet ZERO recorded roll calls.

LegiScan already ships every AR session's roll calls inside the same weekly
dataset ZIP the AR versions ingester and the MS ingester both read, and writes
them into the exact `roll_call_votes` + `legislator_votes` tables. So this
worker is a THIN, VOTES-ONLY pass over the AR dataset:

  1. Match each of OUR existing AR sessions (created by the ArkLeg FTP feed)
     to its LegiScan dataset by (year, special) — never derive/create sessions,
     the FTP feed owns those rows and its codes ("2026F"/"2026S1") don't match
     LegiScan's derived "{year}R"/"{year}S{id}".
  2. Build a people_id -> AR legislator crosswalk from the dataset's people
     files by (chamber, district) then (chamber, last name). AR legislators
     come from ArkLeg with `arkleg_member_id` = the ArkLeg member id, NOT the
     LegiScan people_id — so we must reconcile, never create duplicate rows.
  3. Insert roll_call_votes + legislator_votes, insert-only on the
     (bill_id, chamber, arkleg_rcs) natural key (arkleg_rcs holds the LegiScan
     roll_call_id here). Bills are matched to already-ingested AR bills;
     anything not in our DB is skipped, never faked.

DELIBERATELY NOT DONE here (the AR HTML path owns them for fresh votes):
emit_vote_recorded_events, the anomaly detectors, and alert dispatch. This is a
BACKFILL of months-old votes — firing "a bill you track just voted" alerts for
May 2026 roll calls would be noise. The real-time HTML path keeps handling live
alerts.

COLLISION GUARD: the 2025 regular session's roll calls already exist from the
ArkLeg HTML path, keyed by the ArkLeg RCS number — a different natural key than
LegiScan's roll_call_id, so re-pulling 2025R from LegiScan would double-record
the same physical vote. Two defenses: (a) the year floor defaults to 2026, so
2025R is out of scope; (b) any (bill, chamber) that already carries a
non-LegiScan (ArkLeg-sourced) roll call is skipped, so lowering the floor to
fill 2025R holes later stays safe.

CAVEATS baked into the source, honestly: LegiScan has no "Present" concept, so a
member's real 'P' vote arrives as 'NV' (see VOTE_POSITION) and its `absent`
count lands in `excused`; source_url points to legiscan.com/AR/... not the
ArkLeg vote page. That is why LegiScan is a backfill/fallback for AR, not a
replacement for the HTML path where the HTML path has coverage.

KILL-SWITCH: no-op unless `AR_LEGISCAN_VOTES_ENABLED=1`. The first poll IS the
backfill (it pulls the AR dataset ZIP), so run it deliberately:

    AR_LEGISCAN_VOTES_ENABLED=1 uv run python -c "import asyncio; \
      from legtrack_platform.workers.arkleg_legiscan_vote_ingester import \
      poll_once; asyncio.run(poll_once())"
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import signal
import zipfile
from typing import Any

import httpx
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.sql import func

from ..config import get_settings
from ..db import session_scope
from ..log_redaction import configure_secure_logging
from ..models import (
    LegiscanDatasetSync,
    LegislatorVote,
    RollCallVote,
    Session,
)
from .legiscan_usage import drain_usage
from .legiscan_versions_ingester import (
    _HTTP_TIMEOUT,
    _USER_AGENT,
    _get_dataset,
    _get_dataset_list,
    _parse_legiscan_date,
    _session_is_special,
)
from .ms_legiscan_dataset import (
    measure_number,
    member_vote_rows,
    parse_dataset_zip,
    roll_call_header_row,
    select_dataset_sessions,
)
from .ms_legiscan_ingester import _bill_id_map, _chamber_from_role

logger = logging.getLogger(__name__)

JURISDICTION = "AR"

# LegiScan regenerates datasets weekly; a daily poll costs one getDatasetList
# query and almost always finds unchanged hashes.
POLL_INTERVAL_SECONDS = 24 * 60 * 60


# ---------------------------------------------------------------------------
# Member reconciliation — the one genuinely AR-specific piece
# ---------------------------------------------------------------------------

_DISTRICT_DIGITS = re.compile(r"(\d+)")


def _norm_district(value: Any) -> str | None:
    """Trailing integer of a district string, zero-stripped.

    AR legislators store bare numbers ("45", "7"); LegiScan people carry forms
    like "HD-045" / "SD-7". Reducing both to the integer makes the crosswalk
    robust to the formatting difference.
    """
    m = _DISTRICT_DIGITS.search(str(value or ""))
    return str(int(m.group(1))) if m else None


def build_people_crosswalk(
    legislators: list[dict[str, Any]], people: list[dict[str, Any]]
) -> tuple[dict[str, Any], list[str]]:
    """str(LegiScan people_id) -> AR legislator UUID.

    Matches on (chamber, district) first — the strongest key, since AR stores
    both cleanly — then falls back to (chamber, last name). Never creates a
    legislator; unmatched people are returned for logging so their votes are
    skipped, not faked.

    `legislators` rows: {id, chamber, district, last_name}.
    `people` entries: LegiScan getPerson payloads (people_id, role, district,
    last_name, name).
    """
    by_district: dict[tuple[str, str], Any] = {}
    by_last: dict[tuple[str, str], Any] = {}
    for row in legislators:
        chamber = (row.get("chamber") or "").strip().upper()
        dist = _norm_district(row.get("district"))
        last = (row.get("last_name") or "").strip().lower()
        if chamber and dist:
            by_district.setdefault((chamber, dist), row["id"])
        if chamber and last:
            # First writer wins; a duplicate last name in a chamber falls back
            # to the district match above, so this only serves unique surnames.
            by_last.setdefault((chamber, last), row["id"])

    crosswalk: dict[str, Any] = {}
    unmatched: list[str] = []
    for p in people:
        pid = str(p.get("people_id") or "").strip()
        if not pid:
            continue
        chamber = _chamber_from_role(p.get("role") or "")
        if not chamber:
            unmatched.append(pid)
            continue
        dist = _norm_district(p.get("district"))
        last = (p.get("last_name") or "").strip().lower()
        lid = None
        if dist:
            lid = by_district.get((chamber, dist))
        if lid is None and last:
            lid = by_last.get((chamber, last))
        if lid is None:
            unmatched.append(p.get("name") or pid)
            continue
        crosswalk[pid] = lid
    return crosswalk, unmatched


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------


async def _ar_sessions(db: Any, year_floor: int) -> list[dict[str, Any]]:
    """Our existing AR sessions at or above the floor: {id, code, year}."""
    rows = (
        await db.execute(
            select(Session.id, Session.code, Session.year).where(
                Session.jurisdiction == JURISDICTION,
                Session.year >= year_floor,
            )
        )
    ).all()
    return [{"id": sid, "code": code, "year": year} for sid, code, year in rows]


async def _ar_legislators(db: Any) -> list[dict[str, Any]]:
    from ..models import Legislator

    rows = (
        await db.execute(
            select(
                Legislator.id,
                Legislator.chamber,
                Legislator.district,
                Legislator.last_name,
            ).where(Legislator.jurisdiction == JURISDICTION)
        )
    ).all()
    return [
        {"id": lid, "chamber": ch, "district": dist, "last_name": ln}
        for lid, ch, dist, ln in rows
    ]


async def _arkleg_owned_votes(db: Any, session_id: Any) -> set[tuple[Any, str]]:
    """(bill_id, chamber) pairs in this session already carrying an
    ArkLeg-sourced roll call — the collision guard. ArkLeg rows link to
    arkleg.state.ar.us; anything not from legiscan.com counts as ArkLeg-owned
    (fail-safe: an unknown source is treated as not-ours-to-overwrite)."""
    sql = text(
        """
        SELECT rcv.bill_id, rcv.chamber
        FROM roll_call_votes rcv
        JOIN bills b ON b.id = rcv.bill_id
        WHERE b.session_id = :sid
          AND coalesce(rcv.source_url, '') NOT LIKE '%legiscan.com%'
        """
    )
    rows = (await db.execute(sql, {"sid": session_id})).all()
    return {(bid, ch) for bid, ch in rows}


def _match_dataset(
    our_session: dict[str, Any], datasetlist: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Find the unique LegiScan dataset entry for one of our AR sessions.

    Matches on (year_start, special) using the session-code suffix as the
    special discriminator (same rule the versions ingester uses — LegiScan flags
    fiscal sessions special=0 like regular ones). Ambiguous or absent -> None
    (skip, never guess)."""
    want_special = _session_is_special(our_session["code"])
    matches = [
        d
        for d in datasetlist
        if int(d.get("year_start") or 0) == int(our_session["year"])
        and bool(d.get("special")) == want_special
    ]
    return matches[0] if len(matches) == 1 else None


# ---------------------------------------------------------------------------
# Per-session ingest
# ---------------------------------------------------------------------------


async def _ingest_session_votes(
    zf: zipfile.ZipFile, *, our_session_id: Any, session_code: str
) -> dict[str, int]:
    """Insert roll calls + member votes for one AR session's dataset ZIP."""
    counters = {
        "roll_calls_inserted": 0,
        "member_votes": 0,
        "skipped_no_bill": 0,
        "skipped_arkleg_owned": 0,
        "members_unresolved": 0,
    }

    # People crosswalk + collision guard + our bill map (one read txn).
    people = [p for _, p in parse_dataset_zip(zf, kinds=("people",))]
    async with session_scope() as db:
        legislators = await _ar_legislators(db)
        crosswalk, unmatched = build_people_crosswalk(legislators, people)
        arkleg_owned = await _arkleg_owned_votes(db, our_session_id)
        id_map = await _bill_id_map(db, our_session_id)
    if unmatched:
        logger.warning(
            "ar legiscan votes: %s — %d LegiScan members unmatched to AR "
            "legislators (e.g. %s); their votes are skipped",
            session_code,
            len(unmatched),
            unmatched[:3],
        )

    # LegiScan bill_id -> our measure number (from the bill files). Votes
    # reference bills by LegiScan id; this is the only reason we touch bill
    # files at all — no bill writes happen in this worker.
    lid_to_number: dict[int, str] = {}
    for _, bill in parse_dataset_zip(zf, kinds=("bill",)):
        blid = bill.get("bill_id")
        number = measure_number(bill)
        if blid is not None and number:
            lid_to_number[int(blid)] = number

    async with session_scope() as db:
        for _, vote in parse_dataset_zip(zf, kinds=("vote",)):
            v_lid = vote.get("bill_id")
            number = lid_to_number.get(int(v_lid)) if v_lid is not None else None
            our_bid = id_map.get(number) if number else None
            if our_bid is None:
                counters["skipped_no_bill"] += 1
                continue
            header = roll_call_header_row(our_bid, number, vote, state="AR")
            if header is None:
                counters["skipped_no_bill"] += 1
                continue
            if (our_bid, header["chamber"]) in arkleg_owned:
                # ArkLeg already recorded this bill+chamber — don't double-record
                # the same vote under LegiScan's different natural key.
                counters["skipped_arkleg_owned"] += 1
                continue
            stmt = (
                pg_insert(RollCallVote.__table__)
                .values(**header)
                .on_conflict_do_nothing(
                    index_elements=["bill_id", "chamber", "arkleg_rcs"]
                )
                .returning(RollCallVote.__table__.c.id)
            )
            vote_uuid = (await db.execute(stmt)).scalar_one_or_none()
            if vote_uuid is None:
                continue  # already ingested — insert-only
            m_rows, skipped = member_vote_rows(vote.get("votes") or [], crosswalk)
            if m_rows:
                await db.execute(
                    pg_insert(LegislatorVote.__table__).values(
                        [{"vote_id": vote_uuid, **m} for m in m_rows]
                    )
                )
                counters["member_votes"] += len(m_rows)
            counters["members_unresolved"] += len(skipped)
            counters["roll_calls_inserted"] += 1

    logger.info(
        "ar legiscan votes: %s — %d roll calls inserted, %d member votes "
        "(%d members unresolved, %d votes without a matching AR bill, "
        "%d skipped as ArkLeg-owned)",
        session_code,
        counters["roll_calls_inserted"],
        counters["member_votes"],
        counters["members_unresolved"],
        counters["skipped_no_bill"],
        counters["skipped_arkleg_owned"],
    )
    return counters


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _blocked(settings: Any) -> bool:
    if not settings.ar_legiscan_votes_enabled:
        logger.warning(
            "ar legiscan votes: AR_LEGISCAN_VOTES_ENABLED is off (kill-switch) "
            "— skipping. Flip it at the explicit go-live step."
        )
        return True
    if not settings.legiscan_api_key:
        logger.warning("ar legiscan votes: LEGISCAN_API_KEY unset; skipping")
        return True
    return False


async def poll_once() -> None:
    settings = get_settings()
    if _blocked(settings):
        return
    key = settings.legiscan_api_key
    year_floor = settings.ar_legiscan_vote_year_floor
    try:
        await _poll_body(key, year_floor)
    finally:
        # Flush the shared 30k/month LegiScan budget counter even on a crash.
        await drain_usage()


async def _poll_body(key: str, year_floor: int) -> None:
    async with session_scope() as db:
        our_sessions = await _ar_sessions(db, year_floor)
    if not our_sessions:
        logger.info(
            "ar legiscan votes: no AR sessions at or above year floor %d",
            year_floor,
        )
        return

    async with httpx.AsyncClient(
        timeout=_HTTP_TIMEOUT,
        headers={"User-Agent": _USER_AGENT},
        follow_redirects=True,
    ) as client:
        datasetlist = await _get_dataset_list(client, key, state=JURISDICTION)
        # select_dataset_sessions is a floor filter shared with MS; here it only
        # trims the candidate list — the real binding is _match_dataset per
        # session below.
        datasetlist = select_dataset_sessions(datasetlist, year_floor)
        if not datasetlist:
            logger.info(
                "ar legiscan votes: no AR datasets at year>=%d", year_floor
            )
            return

        pulled = 0
        for sess in our_sessions:
            entry = _match_dataset(sess, datasetlist)
            if entry is None:
                logger.info(
                    "ar legiscan votes: %s — no unambiguous LegiScan dataset; "
                    "skipping",
                    sess["code"],
                )
                continue
            legiscan_session_id = int(entry["session_id"])
            dataset_hash = str(entry.get("dataset_hash") or "")

            async with session_scope() as db:
                stored_hash = (
                    await db.execute(
                        select(LegiscanDatasetSync.dataset_hash).where(
                            LegiscanDatasetSync.session_id == sess["id"]
                        )
                    )
                ).scalar_one_or_none()
            if dataset_hash and stored_hash == dataset_hash:
                logger.info(
                    "ar legiscan votes: %s unchanged (hash match); skipping",
                    sess["code"],
                )
                continue

            zip_bytes = await _get_dataset(
                client, key, legiscan_session_id, str(entry.get("access_key") or "")
            )
            logger.info(
                "ar legiscan votes: %s — dataset pulled (%.1f MB)",
                sess["code"],
                len(zip_bytes) / 1e6,
            )
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                await _ingest_session_votes(
                    zf, our_session_id=sess["id"], session_code=sess["code"]
                )

            # Advance the dataset watermark only after a clean ingest — a
            # partial failure re-pulls next cycle.
            async with session_scope() as db:
                await db.execute(
                    pg_insert(LegiscanDatasetSync.__table__)
                    .values(
                        session_id=sess["id"],
                        dataset_hash=dataset_hash,
                        dataset_date=_parse_legiscan_date(entry.get("dataset_date")),
                        last_pulled_at=func.now(),
                    )
                    .on_conflict_do_update(
                        index_elements=["session_id"],
                        set_={
                            "dataset_hash": dataset_hash,
                            "dataset_date": _parse_legiscan_date(
                                entry.get("dataset_date")
                            ),
                            "last_pulled_at": func.now(),
                        },
                    )
                )
            pulled += 1
            await drain_usage()

    logger.info("ar legiscan votes: poll complete — %d datasets pulled", pulled)


async def main() -> None:
    configure_secure_logging(literals=[get_settings().legiscan_api_key])
    logger.info(
        "ar legiscan vote ingester starting; poll interval=%ss",
        POLL_INTERVAL_SECONDS,
    )
    task = asyncio.current_task()
    assert task is not None
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        while True:
            try:
                await poll_once()
            except Exception:
                logger.exception("ar legiscan vote ingester poll failed")
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
    except asyncio.CancelledError:
        logger.info("ar legiscan vote ingester: SIGTERM — shut down cleanly")


if __name__ == "__main__":
    asyncio.run(main())
