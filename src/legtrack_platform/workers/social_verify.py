"""Daily legislator-social job: find X handles, check them, hold the unsure.

specs/legacy-feature-port.md section 3. Replaces the legacy app's social job
(stategov-app run-social-agent.ts on the Vultr box). One run:

1. Wikidata (free) proposes handles for legislators with no live account.
2. The AI search proposes handles for up to SOCIAL_MAX_SEARCHES_PER_RUN more.
3. The AI check judges every `candidate`: verified, rejected or held.

Budget: OPENROUTER_SOCIAL_API_KEY only, $2 a week (Monday 00:00 UTC reset).
Before each paid call the job checks that the week's spend plus the most that
call can cost stays under the budget; if not, it stops cleanly with status
`stopped_budget`. Spend is written after every call, so a crash still counts.

    python -m legtrack_platform.workers.social_verify          # one run (Railway cron)
    python -m legtrack_platform.workers.social_verify --dry-run  # show what it would do
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings, get_settings
from ..db import session_scope
from ..social import store
from ..social.discovery import recognize, wikidata_handles
from ..social.judge import (
    JudgeError,
    Legislator,
    decide,
    search_accounts,
    verify_account,
)

log = logging.getLogger("social_verify")

# The most one call can cost, used by the pre-call budget check. Measured on
# 2026-10-26: a Sonnet 5.5 check with one web search cost about $0.05, a Haiku
# 5.5 search with three results about $0.012. The caps leave room for several
# searches per call.
MAX_VERIFY_CALL_USD = Decimal("0.20")
MAX_SEARCH_CALL_USD = Decimal("0.08")
WIKIDATA_PER_RUN = 40


@dataclass
class Summary:
    status: str = "ok"
    searched: int = 0
    discovered: int = 0
    judged: int = 0
    verified: int = 0
    rejected: int = 0
    held: int = 0
    errors: int = 0
    cost: Decimal = Decimal(0)
    notes: list[str] = field(default_factory=list)


class BudgetReachedError(Exception):
    pass


async def run_once(
    db: AsyncSession,
    settings: Settings,
    client: httpx.AsyncClient,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    dry_run: bool = False,
) -> Summary:
    s = Summary()
    run_id = await store.start_run(db)
    await db.commit()

    async def save(**extra: object) -> None:
        await store.update_run(
            db,
            run_id,
            searched=s.searched,
            discovered=s.discovered,
            judged=s.judged,
            verified=s.verified,
            rejected=s.rejected,
            held=s.held,
            errors=s.errors,
            cost_usd=s.cost,
            **extra,
        )
        await db.commit()

    if not settings.social_enabled:
        s.status = "disabled"
        await save(status=s.status, finished_at=now())
        return s
    if not settings.openrouter_social_api_key:
        s.status = "no_key"
        log.error("social: OPENROUTER_SOCIAL_API_KEY is not set; nothing ran")
        await save(status=s.status, error="OPENROUTER_SOCIAL_API_KEY not set", finished_at=now())
        return s

    budget = Decimal(str(settings.social_weekly_budget_usd))
    # The week's spend before this run (this run's row is still at $0).
    spent_before = await store.week_spend(db, now())

    def guard(max_call: Decimal) -> None:
        if spent_before + s.cost + max_call > budget:
            raise BudgetReachedError

    jurs = [j.upper() for j in settings.social_jurisdictions]
    platforms = [p for p in settings.social_platforms if p in store.PLATFORMS]
    key = settings.openrouter_social_api_key

    try:
        for platform in platforms:
            # 1. Wikidata, free.
            since = now() - timedelta(days=settings.social_research_days)
            for row in await store.legislators_to_search(
                db, platform=platform, source="wikidata", jurisdictions=jurs, since=since,
                limit=WIKIDATA_PER_RUN,
            ):
                leg = _leg(row)
                try:
                    found = await wikidata_handles(client, leg, platform)
                except (httpx.HTTPError, ValueError) as e:
                    s.errors += 1
                    log.warning("social: wikidata failed for %s: %s", leg.full_name, type(e).__name__)
                    continue
                if dry_run:
                    s.notes.append(f"wikidata {leg.full_name}: {[h.handle for h in found]}")
                    continue
                for h in found:
                    if await store.upsert_candidate(
                        db, legislator_id=row["id"], platform=platform, handle=h.handle,
                        url=h.url, source="wikidata", confidence=0.8,
                    ):
                        s.discovered += 1
                await store.record_search(db, row["id"], platform, "wikidata", len(found))
                await db.commit()

            # 2. AI search, paid.
            for row in await store.legislators_to_search(
                db, platform=platform, source="search", jurisdictions=jurs, since=since,
                limit=settings.social_max_searches_per_run,
            ):
                leg = _leg(row)
                if dry_run:
                    s.notes.append(f"would search {platform} for {leg.full_name}")
                    continue
                guard(MAX_SEARCH_CALL_USD)
                s.searched += 1
                try:
                    urls, res = await search_accounts(
                        client, key, settings.social_search_model, leg, platform
                    )
                    s.cost += Decimal(str(res.cost_usd))
                except JudgeError as e:
                    s.cost += Decimal(str(e.cost_usd))
                    s.errors += 1
                    log.warning("social: search failed for %s: %s", leg.full_name, e)
                    await save()
                    continue
                handles = {h.handle: h for u in urls if (h := recognize(u)) and h.platform == platform}
                for h in handles.values():
                    if await store.upsert_candidate(
                        db, legislator_id=row["id"], platform=platform, handle=h.handle,
                        url=h.url, source="search", confidence=0.5,
                    ):
                        s.discovered += 1
                await store.record_search(db, row["id"], platform, "search", len(handles))
                await save()

        # 3. The AI check.
        for c in await store.pending_candidates(db, platforms, jurs, settings.social_max_judged_per_run):
            leg = Legislator(c.full_name, c.chamber, c.district, c.party, c.jurisdiction)
            if dry_run:
                s.notes.append(f"would check {c.platform} @{c.handle} for {c.full_name}")
                continue
            guard(MAX_VERIFY_CALL_USD)
            s.judged += 1
            try:
                verdict, res = await verify_account(
                    client, key, settings.social_verify_model, leg, c.platform, c.handle, c.url
                )
                s.cost += Decimal(str(res.cost_usd))
            except JudgeError as e:
                # A failed check is not a verdict: the account stays a candidate.
                s.cost += Decimal(str(e.cost_usd))
                s.errors += 1
                log.warning("social: check failed for @%s: %s", c.handle, e)
                await save()
                continue
            status = decide(verdict)
            evidence = {
                "belongs": verdict.belongs,
                "confidence": verdict.confidence,
                "reason": verdict.evidence,
                "sources": verdict.sources,
                "search_citations": res.citations,
                "model": settings.social_verify_model,
                "checked_at": now().isoformat(),
            }
            if await store.record_agent_verdict(
                db, c.id, status=status, account_type=verdict.account_type, evidence=evidence
            ):
                setattr(s, status, getattr(s, status) + 1)
            await save()
    except BudgetReachedError:
        s.status = "stopped_budget"
        log.warning(
            "social: weekly budget reached (spent %s of %s); stopping until Monday",
            spent_before + s.cost, budget,
        )

    if dry_run:
        s.status = "dry_run"
    await save(status=s.status, finished_at=now(), notes={"lines": s.notes[:200]} if s.notes else None)
    return s


def _leg(row: dict) -> Legislator:
    return Legislator(row["full_name"], row["chamber"], row["district"], row["party"], row["jurisdiction"])


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = get_settings()
    async with session_scope() as db, httpx.AsyncClient() as client:
        s = await run_once(db, settings, client, dry_run=args.dry_run)
    log.info(
        "social: %s searched=%d discovered=%d judged=%d verified=%d rejected=%d held=%d errors=%d cost=$%s",
        s.status, s.searched, s.discovered, s.judged, s.verified, s.rejected, s.held, s.errors,
        s.cost,
    )
    for line in s.notes:
        log.info("  %s", line)
    # Loud to us: a missing key, or a run where every paid call failed, fails the cron.
    calls = s.searched + s.judged
    if s.status == "no_key" or (calls and s.errors >= calls):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
