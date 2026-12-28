"""How many texts StateGov sends: per person a day and a month, and in total a month.

Days and months are Central. Codes, the opt-in confirmation and alerts all count.
The person's limits stop all three. The StateGov-wide limit (SMS_TOTAL_MONTHLY_CAP)
stops alerts only, so someone can still finish adding a number. STOP, START, HELP
and opting out never come here.

A text over a limit is suppressed, never queued. Email and in-app rows are separate
and are not affected.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings

logger = logging.getLogger(__name__)

CENTRAL = ZoneInfo("America/Chicago")

DAILY_CAP = "sms_daily_cap"
MONTHLY_CAP = "sms_monthly_cap"
SERVICE_CAP = "sms_service_cap"

# Twilio toll-free plus the dearest carrier fee, per segment, November 2026.
SEGMENT_COST_USD = 0.0133


def central_day(now: datetime) -> date:
    return now.astimezone(CENTRAL).date()


def central_month(now: datetime) -> date:
    return central_day(now).replace(day=1)


def next_month(day: date) -> date:
    return (day.replace(day=1) + timedelta(days=32)).replace(day=1)


async def claim_sms_slot(
    db: AsyncSession,
    user_id: uuid.UUID,
    now: datetime,
    *,
    alert: bool = False,
    segments: int = 1,
) -> str | None:
    """Count one text. None when it may go, else the limit that refused it.

    Each count is one guarded statement, so two senders cannot both take the last
    slot. A text the StateGov-wide limit refuses does not use up the person's own.
    The caller commits, and must do so before calling Twilio: the month's row stays
    locked until then. An account with no user_sms_channels row has no slot.
    """
    s = get_settings()
    day, month = central_day(now), central_month(now)
    params = {"uid": user_id, "day": day, "month": month}
    async with db.begin_nested() as nested:
        mine = (
            await db.execute(
                text(
                    """
                    UPDATE user_sms_channels
                    SET daily_sms_count = CASE WHEN daily_sms_date = :day
                                               THEN daily_sms_count + 1 ELSE 1 END,
                        daily_sms_date = :day,
                        monthly_sms_count = CASE WHEN monthly_sms_month = :month
                                                 THEN monthly_sms_count + 1 ELSE 1 END,
                        monthly_sms_month = :month
                    WHERE user_id = :uid
                      AND (daily_sms_date IS DISTINCT FROM :day OR daily_sms_count < :daily)
                      AND (monthly_sms_month IS DISTINCT FROM :month
                           OR monthly_sms_count < :monthly)
                    RETURNING 1
                    """
                ),
                {**params, "daily": s.sms_daily_cap, "monthly": s.sms_monthly_cap},
            )
        ).first()
        if mine is None:
            spent = await db.scalar(
                text(
                    "SELECT monthly_sms_count FROM user_sms_channels "
                    "WHERE user_id = :uid AND monthly_sms_month = :month"
                ),
                {"uid": user_id, "month": month},
            )
            return MONTHLY_CAP if (spent or 0) >= s.sms_monthly_cap else DAILY_CAP
        total = (
            await db.execute(
                text(
                    """
                    INSERT INTO sms_monthly_usage AS u (month, texts, segments)
                    VALUES (:month, 1, :segments)
                    ON CONFLICT (month) DO UPDATE
                    SET texts = u.texts + 1, segments = u.segments + :segments
                    WHERE NOT :alert OR u.texts < :cap
                    RETURNING 1
                    """
                ),
                {
                    "month": month,
                    "segments": segments,
                    "alert": alert,
                    "cap": s.sms_total_monthly_cap,
                },
            )
        ).first()
        if total is None:
            await nested.rollback()
            return SERVICE_CAP
    return None


async def limit_reached(db: AsyncSession, user_id: uuid.UUID, now: datetime) -> dict | None:
    """The limit holding this person's texts now, the longest one first, or None."""
    s = get_settings()
    day, month = central_day(now), central_month(now)
    row = (
        (
            await db.execute(
                text(
                    """
                    SELECT (SELECT texts FROM sms_monthly_usage WHERE month = :month) AS total,
                           (SELECT monthly_sms_count FROM user_sms_channels
                            WHERE user_id = :uid AND monthly_sms_month = :month) AS month_count,
                           (SELECT daily_sms_count FROM user_sms_channels
                            WHERE user_id = :uid AND daily_sms_date = :day) AS day_count
                    """
                ),
                {"uid": user_id, "day": day, "month": month},
            )
        )
        .mappings()
        .one()
    )
    resumes = next_month(month).isoformat()
    if (row["month_count"] or 0) >= s.sms_monthly_cap:
        return {"reached": "month", "cap": s.sms_monthly_cap, "resumes_on": resumes}
    if (row["total"] or 0) >= s.sms_total_monthly_cap:
        return {"reached": "service", "cap": None, "resumes_on": resumes}
    if (row["day_count"] or 0) >= s.sms_daily_cap:
        tomorrow = (day + timedelta(days=1)).isoformat()
        return {"reached": "day", "cap": s.sms_daily_cap, "resumes_on": tomorrow}
    return None


# ── Telling the owner ─────────────────────────────────────────────────────


def _owner_email(kind: str, month: date, texts: int, segments: int) -> tuple[str, str]:
    s = get_settings()
    resumes = f"{next_month(month):%B} 1"
    cost = f"${segments * SEGMENT_COST_USD:,.2f}"
    if kind == "stop":
        subject = f"StateGov text alerts stopped at {texts:,} for {month:%B}"
        lead = (
            f"StateGov sent {texts:,} texts in {month:%B}, so text alerts are off until "
            f"{resumes}. Email and in-app alerts still go out, and so do sign-up codes."
        )
        act = "To turn them back on sooner, raise SMS_TOTAL_MONTHLY_CAP on both API services."
    else:
        subject = f"StateGov has sent {texts:,} texts in {month:%B}"
        lead = (
            f"StateGov has sent {texts:,} texts in {month:%B}. Text alerts stop at "
            f"{s.sms_total_monthly_cap:,} and start again {resumes}."
        )
        act = "To change that, set SMS_TOTAL_MONTHLY_CAP on both API services."
    return subject, f"{lead}\n\nCost so far: about {cost} at most.\n\n{act}"


async def tell_owner(db: AsyncSession, now: datetime) -> str | None:
    """Email the owner when the month's texts reach the notice or the stop.

    Once per threshold per month; raising a setting arms it again. A failed send is
    tried on the next pass. Returns what was sent.
    """
    from .workers.notifier import _send_via_resend

    s = get_settings()
    month = central_month(now)
    row = (
        (
            await db.execute(
                text("SELECT * FROM sms_monthly_usage WHERE month = :month"), {"month": month}
            )
        )
        .mappings()
        .first()
    )
    await db.commit()
    if row is None:
        return None
    cap, notice = s.sms_total_monthly_cap, s.sms_total_monthly_notice
    if row["texts"] >= cap:
        kind, column, threshold = "stop", "stop_sent_for", cap
    elif row["texts"] >= notice:
        kind, column, threshold = "notice", "notice_sent_for", notice
    else:
        return None
    if (row[column] or 0) >= threshold:
        return None
    logger.error("sms limits: %s reached, %d texts this month", kind, row["texts"])
    if not s.resend_api_key:
        logger.error("sms limits: Resend unconfigured; the owner was not told")
        return None
    subject, body = _owner_email(kind, month, row["texts"], row["segments"])
    sent = await _send_via_resend(
        s.resend_api_key,
        s.resend_from_email,
        s.resend_from_name,
        s.ops_alert_email,
        subject,
        "<p>" + body.replace("\n\n", "</p><p>") + "</p>",
        body,
        # Two services may both see it; the same totals make the same email.
        idempotency_key=f"sms-{kind}-{month}-{threshold}-{row['texts']}-{row['segments']}",
    )
    if not sent:
        return None
    await db.execute(
        text(f"UPDATE sms_monthly_usage SET {column} = :n WHERE month = :month"),
        {"n": threshold, "month": month},
    )
    await db.commit()
    return kind
