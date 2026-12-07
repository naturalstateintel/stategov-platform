"""Weekly budgets for core AI features, switched by the session calendar.

Rules (specs/core-ai-content.md, rules 6 and 7):
- A week runs Monday 00:00 to Monday 00:00, America/Chicago.
- The session budget applies while any Arkansas session (regular, fiscal or
  special) is meeting; the interim budget otherwise. Nobody flips it by hand.
- Before every paid call the caller reserves the call's worst-case cost. If
  spent + reserved + this call would pass the budget, the call is refused and
  the feature stops cleanly until the week resets.

"Is a session meeting" is the core's session calendar (GET
/api/sessions/calendar, api/sessions.py), the same rule the hearing-recap
budget uses: session dates when they are set, else enough recent bill actions
other than prefiling. Prefiling alone never switches to the session budget.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..models import AiSpend

CENTRAL = ZoneInfo("America/Chicago")
BILL_SUMMARIES = "bill_summaries"
SEARCH_SUMMARY = "search_summary"
FEATURES = (BILL_SUMMARIES, SEARCH_SUMMARY)
# The ops board is told at this share of the week's budget.
NEAR_SHARE = 0.8
_SEASON_TTL_S = 300.0


def week_start(now: datetime | None = None) -> datetime:
    """Monday 00:00 America/Chicago of the week containing `now`, tz-aware."""
    local = (now or datetime.now(CENTRAL)).astimezone(CENTRAL)
    monday = local.date() - timedelta(days=local.weekday())
    return datetime(monday.year, monday.month, monday.day, tzinfo=CENTRAL)


async def session_meeting(db: AsyncSession) -> bool:
    from ..api.sessions import session_calendar

    return (await session_calendar(db, jurisdiction=None)).in_session


_season_cache: tuple[float, bool] | None = None


async def in_session(db: AsyncSession) -> bool:
    """session_meeting(), cached for five minutes per process."""
    global _season_cache
    now = time.monotonic()
    if _season_cache is not None and now - _season_cache[0] < _SEASON_TTL_S:
        return _season_cache[1]
    value = await session_meeting(db)
    _season_cache = (now, value)
    return value


def weekly_limit(feature: str, meeting: bool) -> float:
    s = get_settings()
    if feature == BILL_SUMMARIES:
        return s.bill_summary_budget_session_usd if meeting else s.bill_summary_budget_interim_usd
    if feature == SEARCH_SUMMARY:
        return s.search_summary_budget_session_usd if meeting else s.search_summary_budget_interim_usd
    raise ValueError(f"unknown AI feature {feature!r}")


async def spent_this_week(db: AsyncSession, feature: str, now: datetime | None = None) -> float:
    total = (
        await db.execute(
            text(
                "SELECT coalesce(sum(cost_usd), 0) FROM ai_spend "
                "WHERE feature = :f AND created_at >= :since"
            ),
            {"f": feature, "since": week_start(now)},
        )
    ).scalar()
    return float(total or 0)


# In-flight reservations per feature (this process). A call reserves its
# worst-case cost before it starts and releases it once the real cost is in
# the ledger, so concurrent calls cannot jointly pass the budget.
_reserved: dict[str, float] = {}
_lock = asyncio.Lock()


@dataclass
class Reservation:
    feature: str
    amount: float
    released: bool = False


async def reserve(db: AsyncSession, feature: str, estimate_usd: float) -> Reservation | None:
    """Reserve `estimate_usd` of this week's budget, or None when it does not fit."""
    async with _lock:
        limit = weekly_limit(feature, await in_session(db))
        spent = await spent_this_week(db, feature)
        if spent + _reserved.get(feature, 0.0) + estimate_usd > limit:
            await _mark_stopped(db, feature)
            return None
        _reserved[feature] = _reserved.get(feature, 0.0) + estimate_usd
        return Reservation(feature, estimate_usd)


_stopped_weeks: dict[str, datetime] = {}
BUDGET_STOP = "budget_stop"


async def _mark_stopped(db: AsyncSession, feature: str) -> None:
    """Leave one marker row per feature per week (per process) saying
    generation stopped at the budget; the ops status reads it as `reached`."""
    week = week_start()
    if _stopped_weeks.get(feature) == week:
        return
    _stopped_weeks[feature] = week
    await record(db, feature, model=None, cost_usd=0.0, ref=BUDGET_STOP)


def release(res: Reservation | None) -> None:
    if res is None or res.released:
        return
    res.released = True
    _reserved[res.feature] = max(0.0, _reserved.get(res.feature, 0.0) - res.amount)


async def record(
    db: AsyncSession,
    feature: str,
    *,
    model: str | None,
    cost_usd: float,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    ok: bool = True,
    ref: str | None = None,
    error: str | None = None,
) -> None:
    """Write one ledger row and commit it at once, so spend is never lost to a
    later rollback of the caller's other work."""
    db.add(
        AiSpend(
            feature=feature,
            model=model,
            cost_usd=Decimal(str(round(cost_usd, 6))),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            ok=ok,
            ref=ref,
            error=(error or None) and error[:500],
        )
    )
    await db.commit()


async def status(db: AsyncSession) -> dict:
    """Per-feature budget state for the ops board. No dollar amounts leave the
    core; the board needs only the share used and the flags."""
    meeting = await in_session(db)
    out: dict = {"season": "session" if meeting else "interim", "week_start": week_start().isoformat()}
    features = {}
    for feature in FEATURES:
        limit = weekly_limit(feature, meeting)
        spent = await spent_this_week(db, feature)
        row = (
            await db.execute(
                text(
                    """
                    SELECT
                      count(*) FILTER (WHERE ok AND ref IS DISTINCT FROM :stop
                                       AND created_at >= now() - interval '24 hours') AS ok_calls,
                      count(*) FILTER (WHERE NOT ok
                                       AND created_at >= now() - interval '24 hours') AS failed_calls,
                      bool_or(ref = :stop AND created_at >= :since) AS stopped
                    FROM ai_spend
                    WHERE feature = :f AND created_at >= least(:since, now() - interval '24 hours')
                    """
                ),
                {"f": feature, "stop": BUDGET_STOP, "since": week_start()},
            )
        ).one()
        share = spent / limit if limit > 0 else 1.0
        # Failing = most of the last day's calls failed (and there were some).
        failing = row.failed_calls >= 3 and row.failed_calls > row.ok_calls
        features[feature] = {
            "used_share": round(share, 3),
            "near": share >= NEAR_SHARE,
            # Reached = generation was refused at the budget this week.
            "reached": bool(row.stopped) or share >= 1.0,
            "calls_24h": row.ok_calls,
            "failures_24h": row.failed_calls,
            "failing": failing,
        }
    out["features"] = features
    return out
