"""Reconcile stored Arkansas bills against the official Acts register.

The action feed is how a bill normally becomes "enacted" here: ArkLeg posts
"Notification that HB1071 is now Act 159". When that row is missing, or the
feed disagrees with itself, a signed bill sits among the pending ones. The
register of Acts (see acts_register.py for the source and its URL) is the
independent record, so once a day this worker reads it and, for every Act
whose bill we hold:

- already enacted with the same Act number: nothing to do;
- no Act number on record: writes the ledger row (Act number, approval date
  from the Act itself, the status the bill had) and marks the bill enacted;
- a different Act number on record: changes nothing and records the conflict.

A bill is matched on (session code, normalized measure number) and nothing
else. The run is idempotent: a second run finds its own ledger rows.

    python -m legtrack_platform.workers.sos_acts_reconciler --session 2025R --dry-run
    python -m legtrack_platform.workers.sos_acts_reconciler --session 2025R

The ingester's full poll calls run_if_due() when SOS_ACTS_ENABLED=1. One pass a
day, kept by a `worker_leases` row, so a restart, a deploy or a second process
does not run it again. Every failure is caught there and logged; the poll goes
on. A session of a thousand Acts is 52 list pages, about a minute at one
request a second.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..acts_register import (
    ACT_NOTICE_PATTERN,
    ACTS_CONFLICT_RULE,
    ACTS_RULE,
    MAX_PAGES,
    PAGE_SIZE,
    RegisterAct,
    act_pdf_url,
    acts_in_actions,
    approval_date,
    list_url,
    normalize_bill_number,
    parse_register_page,
)
from ..config import get_settings
from ..db import session_scope
from .agenda_pdf_extractor import extract_text
from .arkleg_bill_pdf import _USER_AGENT
from .arkleg_committee_roster import biennium_param

logger = logging.getLogger(__name__)

JURISDICTION = "AR"
_HTTP_TIMEOUT = 30.0
_ATTEMPTS = 3
# Acts read for their approval date in one run. A normal day brings a handful;
# past the cap the Act is still reconciled, without the date.
MAX_APPROVAL_FETCHES = 100

# The daily gate: this lease is taken for SOS_ACTS_INTERVAL_HOURS and never
# released, so the next pass waits for it to expire. A pass that failed asks
# again sooner.
LEASE = "sos-acts-reconciler"
RETRY_SECONDS = 3600

Fetch = Callable[[str], Awaitable[bytes]]
_sleep = asyncio.sleep  # the pause between requests; tests replace it

_TAKE_LEASE = text(
    """
    INSERT INTO worker_leases (name, owner, expires_at, acquired_at)
    VALUES (:name, 'daily', now() + make_interval(secs => :ttl), now())
    ON CONFLICT (name) DO UPDATE
      SET expires_at = EXCLUDED.expires_at, acquired_at = EXCLUDED.acquired_at
      WHERE worker_leases.expires_at < now()
    RETURNING name
    """
)
_RETRY_SOONER = text(
    "UPDATE worker_leases SET expires_at = now() + make_interval(secs => :ttl) WHERE name = :name"
)


@dataclass(frozen=True)
class BillState:
    id: UUID
    bill_number: str
    disposition: str
    status: str | None
    feed_acts: frozenset[int]  # every Act number the bill's own actions name
    ledger_act: int | None  # the Act an earlier reconciliation recorded


@dataclass(frozen=True)
class Match:
    act: RegisterAct
    bill: BillState


@dataclass
class Plan:
    reconcile: list[Match] = field(default_factory=list)
    conflicts: list[tuple[Match, int]] = field(default_factory=list)  # with the Act on record
    verified: int = 0
    unmatched: int = 0


def plan_reconciliation(acts: list[RegisterAct], bills: Mapping[str, BillState]) -> Plan:
    """What the register changes, from what is stored. No I/O."""
    plan = Plan()
    claimed: dict[UUID, int] = {}
    for act in acts:
        bill = bills.get(act.bill_number)
        if bill is None:
            plan.unmatched += 1
            continue
        match = Match(act, bill)
        recorded = claimed.get(bill.id, bill.ledger_act)
        if recorded is None and bill.feed_acts and act.act_number not in bill.feed_acts:
            recorded = min(bill.feed_acts)
        if recorded is not None and recorded != act.act_number:
            plan.conflicts.append((match, recorded))
        elif recorded is not None or (
            bill.disposition == "enacted" and act.act_number in bill.feed_acts
        ):
            plan.verified += 1
        else:
            plan.reconcile.append(match)
            claimed[bill.id] = act.act_number
    return plan


async def _http_get(client: httpx.AsyncClient, url: str) -> bytes:
    last: Exception | None = None
    for attempt in range(_ATTEMPTS):
        try:
            resp = await client.get(url)
            if resp.status_code < 500:
                resp.raise_for_status()
                return resp.content
            last = httpx.HTTPStatusError("server error", request=resp.request, response=resp)
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            last = exc
        if attempt + 1 < _ATTEMPTS:
            await asyncio.sleep(2.0 * (attempt + 1))
    assert last is not None
    raise last


async def fetch_register(fetch: Fetch, biennium: str, *, pause: float) -> list[RegisterAct]:
    """Every Act on a session's list, walked page by page at one request per
    `pause` seconds. Raises on a failed page: half a register is not acted on."""
    acts: dict[int, RegisterAct] = {}
    pages = 1
    for page_no in range(MAX_PAGES):
        if page_no >= pages:
            break
        if page_no:
            await _sleep(pause)
        page = parse_register_page(
            (await fetch(list_url(biennium, page_no * PAGE_SIZE))).decode("utf-8", "replace")
        )
        if not page.acts:
            break
        for act in page.acts:
            acts.setdefault(act.act_number, act)
        pages = page.pages
    return [acts[n] for n in sorted(acts)]


async def load_bills(db: AsyncSession, session_code: str) -> dict[str, BillState]:
    rows = await db.execute(
        text(
            """
            SELECT b.id, b.bill_id, b.disposition, b.status,
                   (SELECT array_agg(a.action_description)
                    FROM bill_actions a
                    WHERE a.bill_id = b.id AND a.validation_status IN ('clean','approved')
                      AND a.action_description ~* :notice) AS notices,
                   (SELECT CAST(ar.payload->>'act_number' AS integer)
                    FROM anomalies ar
                    WHERE ar.rule = :rule AND ar.payload->>'bill_uuid' = CAST(b.id AS text)
                    ORDER BY ar.surfaced_at, ar.id LIMIT 1) AS ledger_act
            FROM bills b JOIN sessions s ON s.id = b.session_id
            WHERE s.jurisdiction = :juris AND s.code = :code
            """
        ),
        {"juris": JURISDICTION, "code": session_code, "rule": ACTS_RULE, "notice": ACT_NOTICE_PATTERN},
    )
    out: dict[str, BillState] = {}
    for bill_id, measure, disposition, status, notices, ledger_act in rows:
        number = normalize_bill_number(measure)
        if number is None:
            continue
        out[number] = BillState(
            bill_id, number, disposition, status, acts_in_actions(notices or []), ledger_act
        )
    return out


async def _approval_dates(
    fetch: Fetch, session_code: str, biennium: str, matches: list[Match], *, pause: float
) -> dict[int, date | None]:
    """The approval date of each Act about to be recorded, from the Act itself.
    A fetch or parse that fails leaves the date out; it never blocks the match."""
    out: dict[int, date | None] = {}
    for match in matches[:MAX_APPROVAL_FETCHES]:
        await _sleep(pause)
        try:
            pdf = await fetch(act_pdf_url(session_code, biennium, match.act.act_number))
            act_text = await asyncio.to_thread(extract_text, pdf)
            out[match.act.act_number] = approval_date(act_text, match.act)
        except Exception as exc:
            logger.warning(
                "sos acts reconciler %s: Act %d unreadable (%s); recorded without a date",
                session_code, match.act.act_number, type(exc).__name__,
            )
    return out


async def apply_plan(
    db: AsyncSession,
    session_code: str,
    plan: Plan,
    approvals: Mapping[int, date | None],
    *,
    source_url: str,
    act_url: Callable[[int], str],
) -> dict[str, int]:
    """Write the plan in the caller's transaction. Safe to repeat."""
    # One writer per session: the CLI and the worker can overlap.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"acts_register:{session_code}"}
    )
    wrote = {"reconciled": 0, "conflicts_recorded": 0}
    for match in plan.reconcile:
        act, bill = match.act, match.bill
        approved = approvals.get(act.act_number)
        payload = {
            "bill_uuid": str(bill.id),
            "bill_id": bill.bill_number,
            "session_code": session_code,
            "act_number": act.act_number,
            "approved_date": approved.isoformat() if approved else None,
            "previous_disposition": bill.disposition,
            "previous_status": bill.status,
            "source": "acts_register",
            "source_url": source_url,
            "act_pdf_url": act_url(act.act_number),
        }
        inserted = await db.scalar(
            text(
                """
                INSERT INTO anomalies (rule, jurisdiction, payload)
                SELECT CAST(:rule AS varchar), CAST(:juris AS varchar), CAST(:payload AS jsonb)
                WHERE NOT EXISTS (
                    SELECT 1 FROM anomalies ar
                    WHERE ar.rule = CAST(:rule AS varchar) AND ar.payload->>'bill_uuid' = :bill_uuid)
                RETURNING id
                """
            ),
            {"rule": ACTS_RULE, "juris": JURISDICTION, "payload": json.dumps(payload),
             "bill_uuid": str(bill.id)},
        )
        if inserted is None:
            continue
        await db.execute(
            text("UPDATE bills SET disposition = 'enacted' WHERE id = :id AND disposition <> 'enacted'"),
            {"id": bill.id},
        )
        wrote["reconciled"] += 1
        logger.info(
            "sos acts reconciler %s: %s is Act %d (approved %s); was %s / %r",
            session_code, bill.bill_number, act.act_number, approved or "date unknown",
            bill.disposition, bill.status,
        )
    for match, recorded in plan.conflicts:
        payload = {
            "bill_uuid": str(match.bill.id),
            "bill_id": match.bill.bill_number,
            "session_code": session_code,
            "recorded_act_number": recorded,
            "register_act_number": match.act.act_number,
            "source_url": source_url,
        }
        inserted = await db.scalar(
            text(
                """
                INSERT INTO anomalies (rule, jurisdiction, payload)
                SELECT CAST(:rule AS varchar), CAST(:juris AS varchar), CAST(:payload AS jsonb)
                WHERE NOT EXISTS (
                    SELECT 1 FROM anomalies ar
                    WHERE ar.rule = CAST(:rule AS varchar) AND ar.payload->>'bill_uuid' = :bill_uuid
                      AND ar.payload->>'register_act_number' = :act)
                RETURNING id
                """
            ),
            {"rule": ACTS_CONFLICT_RULE, "juris": JURISDICTION, "payload": json.dumps(payload),
             "bill_uuid": str(match.bill.id), "act": str(match.act.act_number)},
        )
        wrote["conflicts_recorded"] += inserted is not None
    return wrote


async def run_session(
    session_code: str,
    *,
    dry_run: bool = False,
    fetch: Fetch | None = None,
    pause: float | None = None,
) -> dict[str, Any]:
    """Reconcile one session. Network work holds no database connection."""
    stats: dict[str, Any] = {
        "session": session_code, "dry_run": dry_run, "register_acts": 0, "verified": 0,
        "unmatched": 0, "to_reconcile": [], "conflicts": [], "reconciled": 0,
        "conflicts_recorded": 0,
    }
    biennium = biennium_param(session_code)
    if biennium is None:
        logger.warning("sos acts reconciler: %r is not an ArkLeg session code", session_code)
        return stats
    if pause is None:
        pause = get_settings().sos_acts_request_interval_seconds
    client: httpx.AsyncClient | None = None
    if fetch is None:
        client = httpx.AsyncClient(
            timeout=_HTTP_TIMEOUT, headers={"User-Agent": _USER_AGENT}, follow_redirects=True
        )
        http = client

        async def fetch(url: str) -> bytes:
            return await _http_get(http, url)

    try:
        acts = await fetch_register(fetch, biennium, pause=pause)
        stats["register_acts"] = len(acts)
        if not acts:
            return stats
        async with session_scope() as db:
            plan = plan_reconciliation(acts, await load_bills(db, session_code))
        stats["verified"], stats["unmatched"] = plan.verified, plan.unmatched
        for match, recorded in plan.conflicts:
            logger.warning(
                "sos acts reconciler %s: %s is Act %d on record but Act %d in the register; "
                "left unchanged",
                session_code, match.bill.bill_number, recorded, match.act.act_number,
            )
            stats["conflicts"].append({
                "bill": match.bill.bill_number, "recorded_act": recorded,
                "register_act": match.act.act_number,
            })
        approvals = await _approval_dates(fetch, session_code, biennium, plan.reconcile, pause=pause)
        stats["to_reconcile"] = [
            {
                "bill": m.bill.bill_number, "act": m.act.act_number,
                "approved": (d := approvals.get(m.act.act_number)) and d.isoformat(),
                "was": m.bill.disposition,
            }
            for m in plan.reconcile
        ]
        if not dry_run and (plan.reconcile or plan.conflicts):
            async with session_scope() as db:
                stats.update(await apply_plan(
                    db, session_code, plan, approvals,
                    source_url=list_url(biennium),
                    act_url=lambda n: act_pdf_url(session_code, biennium, n),
                ))
    finally:
        if client is not None:
            await client.aclose()
    logger.info(
        "sos acts reconciler %s%s: register=%d verified=%d unmatched=%d to_reconcile=%d "
        "reconciled=%d conflicts=%d",
        session_code, " (dry run)" if dry_run else "", stats["register_acts"], stats["verified"],
        stats["unmatched"], len(stats["to_reconcile"]), stats["reconciled"], len(stats["conflicts"]),
    )
    return stats


async def _sessions() -> list[str]:
    """The current Arkansas session, then any the settings add."""
    async with session_scope() as db:
        current = await db.scalar(
            text("SELECT code FROM sessions WHERE jurisdiction = :j ORDER BY code DESC LIMIT 1"),
            {"j": JURISDICTION},
        )
    codes = [current] if current else []
    return list(dict.fromkeys([*codes, *get_settings().sos_acts_sessions]))


async def run_pass(
    sessions: list[str] | None = None, *, dry_run: bool = False, fetch: Fetch | None = None
) -> list[dict[str, Any]]:
    """Every configured session, one after another. A session that fails is
    logged and skipped; the others still run."""
    out: list[dict[str, Any]] = []
    for code in sessions if sessions is not None else await _sessions():
        try:
            out.append(await run_session(code, dry_run=dry_run, fetch=fetch))
        except Exception:
            logger.exception("sos acts reconciler %s failed; continuing", code)
            out.append({"session": code, "error": True})
    return out


async def run_if_due(*, fetch: Fetch | None = None) -> list[dict[str, Any]] | None:
    """The ingester's hook: one pass per SOS_ACTS_INTERVAL_HOURS while enabled.
    Never raises."""
    settings = get_settings()
    if not settings.sos_acts_enabled:
        return None
    try:
        async with session_scope() as db:
            due = await db.scalar(
                _TAKE_LEASE, {"name": LEASE, "ttl": settings.sos_acts_interval_hours * 3600}
            )
        if due is None:
            return None
        results = await run_pass(fetch=fetch)
        if any(r.get("error") for r in results):
            async with session_scope() as db:
                await db.execute(_RETRY_SOONER, {"name": LEASE, "ttl": RETRY_SECONDS})
        return results
    except Exception:
        logger.exception("sos acts reconciler pass failed; continuing")
        return None


async def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Reconcile bills against the official Acts register")
    ap.add_argument("--session", action="append", help="session code, e.g. 2025R (repeatable); "
                    "default: the current session plus SOS_ACTS_SESSIONS")
    ap.add_argument("--dry-run", action="store_true", help="report what would change; write nothing")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    print(json.dumps(await run_pass(args.session, dry_run=args.dry_run), indent=2, default=str))


if __name__ == "__main__":
    import sys

    asyncio.run(main(sys.argv[1:]))
