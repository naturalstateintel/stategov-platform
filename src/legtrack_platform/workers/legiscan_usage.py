"""LegiScan API usage counter + configurable budget alarm.

The quota is configuration, not a claim about the account's entitlement.
It defaults conservatively to the public 10,000-query tier; operators must
verify the account and configure every worker sharing its key consistently.
This is monitoring, not an account-wide request reservation or hard limit;
other applications using the same key may not be counted here.
Every HTTP attempt against api.legiscan.com in these workers flows
through `_legiscan_get` (versions ingester; the MS dataset client reuses it),
which calls `count_call()` per attempt — conservative on purpose: a timed-out
request may still have been served and billed by LegiScan. Counts accumulate
in-process and are flushed to the month-keyed `legiscan_api_usage` table by
`drain_usage()`, which pollers call in a try/finally (plus incrementally per
session) so a mid-poll crash can't lose the spend. Worker main()s convert
SIGTERM to task cancellation so that finally actually unwinds on a Railway
redeploy — the default disposition kills the interpreter without it.

Alarm: at >=80% of quota every drain logs at ERROR, and the single drain that
CROSSES the threshold also sends a Resend email to settings.ops_alert_email —
a log line alone on a shared prod key isn't an alarm anyone sees. Email
failure (or Resend unconfigured) degrades to the ERROR log; the counter must
never break ingestion.
"""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..db import session_scope
from .notifier import _send_via_resend

logger = logging.getLogger(__name__)

# Legacy default constants retained for callers; runtime monitoring uses
# settings below so a configured account tier never keeps the default alarm.
MONTHLY_QUOTA = 10_000
ALARM_THRESHOLD = int(MONTHLY_QUOTA * 0.8)

# In-process pending count — bumped by count_call(), flushed by drain_usage().
_pending_calls = 0


def _budget() -> tuple[int, int, int]:
    settings = get_settings()
    quota = settings.legiscan_monthly_quota
    percent = settings.legiscan_budget_alarm_percent
    # Round up: a small positive quota must never produce a zero threshold.
    return quota, percent, (quota * percent + 99) // 100


def count_call(n: int = 1) -> None:
    """Record `n` LegiScan HTTP attempts (in-process; flushed by drain_usage)."""
    global _pending_calls
    _pending_calls += n


async def _flush(db: AsyncSession, n: int) -> int:
    """Upsert `n` calls onto the current month's row; return the new total."""
    return (
        await db.execute(
            text(
                """
                INSERT INTO legiscan_api_usage AS u (month, calls)
                VALUES (to_char(now(), 'YYYY-MM'), :n)
                ON CONFLICT (month)
                DO UPDATE SET calls = u.calls + :n, updated_at = now()
                RETURNING calls
                """
            ),
            {"n": n},
        )
    ).scalar_one()


async def drain_usage(db: AsyncSession | None = None) -> int | None:
    """Flush pending counts to `legiscan_api_usage`; return the month total.

    Opens its own transaction when no session is passed (so it can run from a
    finally block after the poll's sessions are closed); tests pass their
    fixture session. On DB failure the pending count is re-queued for the
    next drain — never lost, and this never raises.
    """
    global _pending_calls
    n, _pending_calls = _pending_calls, 0
    if not n:
        return None
    try:
        if db is None:
            async with session_scope() as scoped:
                total = await _flush(scoped, n)
        else:
            total = await _flush(db, n)
    except Exception:
        _pending_calls += n
        logger.exception("legiscan usage: drain failed; %d calls re-queued", n)
        return None
    quota, percent, threshold = _budget()
    if total >= threshold:
        logger.error(
            "legiscan usage: %d/%d recorded calls this month — >=%d%% of the "
            "configured monthly quota (monitoring only; shared-key usage may be higher)",
            total,
            quota,
            percent,
        )
        # Email exactly once: only the drain that crosses the threshold.
        if total - n < threshold:
            await _send_alarm_email(total)
    else:
        logger.info("legiscan usage: %d/%d recorded calls this month", total, quota)
    return total


async def _send_alarm_email(total: int) -> None:
    settings = get_settings()
    if not settings.resend_api_key:
        logger.error(
            "legiscan usage alarm: Resend unconfigured — email NOT sent "
            "(log-only alarm)"
        )
        return
    quota, percent, _ = _budget()
    subject = f"LegiScan budget alarm: {total:,}/{quota:,} recorded calls this month"
    body = (
        f"These workers have recorded {total:,} API attempts against a configured "
        f"monthly quota of {quota:,} queries (>={percent}%).\n\n"
        "This is a monitoring threshold, not a verified account entitlement or "
        "a hard request limit. Other applications sharing the key may have used "
        "additional queries. Verify the provider account's remaining budget.\n\n"
        "Check "
        "which ingester is spending (legiscan_api_usage table + Railway "
        "logs) and whether non-essential polls should pause. Account-specific "
        "configuration and credentials belong in the project's environment secrets configuration."
    )
    html = "<p>" + body.replace("\n\n", "</p><p>").replace("\n", "<br>") + "</p>"
    ok = await _send_via_resend(
        settings.resend_api_key,
        settings.resend_from_email,
        settings.resend_from_name,
        settings.ops_alert_email,
        subject,
        html,
        body,
    )
    if not ok:
        logger.error("legiscan usage alarm: email send failed (see resend log)")
