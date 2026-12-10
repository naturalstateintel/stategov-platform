"""Org-state data-loss watchdog and 90-day archive retention sweep.

Runs periodically (invoked by `workers/org_mail.py` and runnable standalone via
`python -m legtrack_platform.workers.data_watchdog`). Compares live customer
counts for every organization against rolling high-water marks in
`org_state_watermarks` and emails the operator immediately if any organization
suffers an anomalous drop in watch lists, follows, or saved reports.

Alert conditions (RED ALERT):
- `lists_count` drops from >= 1 to 0
- `lists_count` drops by >= 30% AND >= 3 lists vs rolling watermark
- `follows_count` drops by >= 30% AND >= 5 follows vs rolling watermark
- `reports_count` drops by >= 50% AND >= 3 reports vs rolling watermark

Watermarks update upward immediately and decay downward only after 60 minutes
without an alert, so slow manual cleanup does not linger while sudden wipes
trigger on the very next pass.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from html import escape
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings, get_settings
from ..db import sessionmaker
from .feedback_digest import Post, recipients, resend_post

logger = logging.getLogger("data_watchdog")

LOCK_ID = 0x57A7_DA7A
ALERT_COOLDOWN_MINUTES = 30
WATERMARK_DECAY_MINUTES = 60
ARCHIVE_RETENTION_DAYS = 90


async def _live_org_counts(db: AsyncSession) -> dict[str, dict[str, int]]:
    rows = (
        await db.execute(
            text(
                """
                WITH orgs AS (
                    SELECT tenant_key FROM org_profiles WHERE tenant_key LIKE 'org:%'
                    UNION
                    SELECT DISTINCT tenant_key FROM tenant_watch_groups WHERE tenant_key LIKE 'org:%'
                    UNION
                    SELECT DISTINCT tenant_key FROM tenant_watch_subscriptions WHERE tenant_key LIKE 'org:%'
                    UNION
                    SELECT DISTINCT tenant_key FROM org_saved_reports WHERE tenant_key LIKE 'org:%'
                    UNION
                    SELECT tenant_key FROM org_state_watermarks WHERE tenant_key LIKE 'org:%'
                ),
                g AS (SELECT tenant_key, count(*)::int AS c FROM tenant_watch_groups GROUP BY tenant_key),
                s AS (SELECT tenant_key, count(*)::int AS c FROM tenant_watch_subscriptions GROUP BY tenant_key),
                r AS (SELECT tenant_key, count(*)::int AS c FROM org_saved_reports GROUP BY tenant_key),
                n AS (SELECT tenant_key, count(*)::int AS c FROM org_bill_notes GROUP BY tenant_key),
                f AS (SELECT tenant_key, count(*)::int AS c FROM org_feedback_requests GROUP BY tenant_key),
                a AS (SELECT tenant_key, count(*)::int AS c FROM org_alert_routing GROUP BY tenant_key)
                SELECT
                    o.tenant_key,
                    coalesce(g.c, 0) AS lists_count,
                    coalesce(s.c, 0) AS follows_count,
                    coalesce(r.c, 0) AS reports_count,
                    coalesce(n.c, 0) AS notes_count,
                    coalesce(f.c, 0) AS feedback_count,
                    coalesce(a.c, 0) AS alert_routing_count
                FROM orgs o
                LEFT JOIN g USING (tenant_key)
                LEFT JOIN s USING (tenant_key)
                LEFT JOIN r USING (tenant_key)
                LEFT JOIN n USING (tenant_key)
                LEFT JOIN f USING (tenant_key)
                LEFT JOIN a USING (tenant_key)
                """
            )
        )
    ).mappings().all()
    return {
        str(r["tenant_key"]): {
            "lists_count": int(r["lists_count"]),
            "follows_count": int(r["follows_count"]),
            "reports_count": int(r["reports_count"]),
            "notes_count": int(r["notes_count"]),
            "feedback_count": int(r["feedback_count"]),
            "alert_routing_count": int(r["alert_routing_count"]),
        }
        for r in rows
    }


def detect_anomalies(prev: dict[str, int], curr: dict[str, int]) -> list[str]:
    """Return human-readable anomaly descriptions comparing watermark `prev` to `curr`."""
    reasons: list[str] = []

    p_lists, c_lists = prev["lists_count"], curr["lists_count"]
    if p_lists >= 1 and c_lists == 0:
        reasons.append(f"watch lists dropped to 0 (was {p_lists})")
    elif p_lists > 0 and (p_lists - c_lists) >= 3 and (p_lists - c_lists) / p_lists >= 0.30:
        reasons.append(f"watch lists dropped {p_lists} -> {c_lists}")

    p_fol, c_fol = prev["follows_count"], curr["follows_count"]
    if p_fol > 0 and (p_fol - c_fol) >= 5 and (p_fol - c_fol) / p_fol >= 0.30:
        reasons.append(f"follows dropped {p_fol} -> {c_fol}")

    p_rep, c_rep = prev["reports_count"], curr["reports_count"]
    if p_rep > 0 and (p_rep - c_rep) >= 3 and (p_rep - c_rep) / p_rep >= 0.50:
        reasons.append(f"saved reports dropped {p_rep} -> {c_rep}")

    return reasons


async def _send_watchdog_alert(
    db: AsyncSession,
    settings: Settings,
    *,
    tenant_key: str,
    prev: dict[str, int],
    curr: dict[str, int],
    reasons: list[str],
    now: datetime,
    post: Post | None = None,
) -> bool:
    to = recipients(settings.data_watchdog_alert_to or settings.ops_alert_email)
    if not to or not settings.resend_api_key:
        return False

    org_name = (
        await db.execute(
            text("SELECT name FROM org_profiles WHERE tenant_key = :tk"),
            {"tk": tenant_key},
        )
    ).scalar_one_or_none() or tenant_key

    recent_actors = (
        await db.execute(
            text(
                """
                SELECT a.actor_id, coalesce(u.email, a.actor_id) AS email,
                       a.action, count(*)::int AS n, max(a.ip) AS ip
                FROM org_audit_events a
                LEFT JOIN users u ON u.clerk_user_id = a.actor_id
                WHERE a.tenant_key = :tk
                  AND a.action LIKE '%.delete'
                  AND a.at >= :since
                GROUP BY a.actor_id, u.email, a.action
                ORDER BY n DESC
                LIMIT 5
                """
            ),
            {"tk": tenant_key, "since": now - timedelta(minutes=60)},
        )
    ).mappings().all()

    archived_rows = int(
        (
            await db.execute(
                text(
                    "SELECT count(*) FROM tenant_row_archive "
                    "WHERE tenant_key = :tk AND archived_at >= :since"
                ),
                {"tk": tenant_key, "since": now - timedelta(minutes=60)},
            )
        ).scalar_one()
    )

    since_iso = (now - timedelta(minutes=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    actor_lines = [
        f"  - {r['email']} ({r['action']} x{r['n']}, IP {r['ip'] or 'unknown'})"
        for r in recent_actors
    ] or ["  - (no recent org_audit_events delete rows)"]

    subject = f"[RED ALERT] Data drop detected for {org_name}"
    text_body = (
        f"StateGov data-loss watchdog detected an anomalous drop.\n\n"
        f"Organization: {org_name} ({tenant_key})\n"
        f"Triggers: {'; '.join(reasons)}\n"
        f"Counts (watermark -> now):\n"
        f"  watch lists:   {prev['lists_count']} -> {curr['lists_count']}\n"
        f"  follows:       {prev['follows_count']} -> {curr['follows_count']}\n"
        f"  saved reports: {prev['reports_count']} -> {curr['reports_count']}\n"
        f"Recent deletes (last 60m):\n"
        + "\n".join(actor_lines)
        + f"\n\nArchived rows available for restore (last 60m): {archived_rows}\n"
        f"Dry-run restore:\n"
        f"  python scripts/restore_from_archive.py --tenant {tenant_key} --since {since_iso}\n"
        f"Apply restore:\n"
        f"  python scripts/restore_from_archive.py --tenant {tenant_key} --since {since_iso} --apply\n"
    )
    html_body = (
        f"<h3>StateGov Data-Loss Watchdog Alert</h3>"
        f"<p><b>Organization:</b> {escape(org_name)} (<code>{escape(tenant_key)}</code>)<br>"
        f"<b>Triggers:</b> {escape('; '.join(reasons))}</p>"
        f"<pre>{escape(text_body)}</pre>"
    )
    sender = post or resend_post
    try:
        await sender(
            settings,
            to,
            subject,
            text_body,
            html_body,
            f"data-watchdog:{tenant_key}:{now.strftime('%Y-%m-%dT%H')}:{curr['lists_count']}:{curr['follows_count']}",
        )
        return True
    except Exception:
        logger.exception("data_watchdog: failed sending alert for %s", tenant_key)
        return False


async def run_pass(
    db: AsyncSession,
    *,
    settings: Settings | None = None,
    now: datetime | None = None,
    post: Post | None = None,
) -> dict[str, Any]:
    """Run one watchdog pass + 90-day tenant_row_archive cleanup."""
    cfg = settings or get_settings()
    ts = now or datetime.now(UTC)

    got_lock = bool(
        (await db.execute(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": LOCK_ID})).scalar_one()
    )
    if not got_lock:
        return {"status": "locked"}

    live = await _live_org_counts(db)
    existing = {
        str(r["tenant_key"]): dict(r)
        for r in (
            await db.execute(
                text(
                    "SELECT tenant_key, captured_at, lists_count, follows_count, reports_count, "
                    "notes_count, feedback_count, alert_routing_count, last_alert_at "
                    "FROM org_state_watermarks"
                )
            )
        ).mappings().all()
    }

    alerted: list[str] = []
    seeded = 0
    for tk, curr in live.items():
        prev = existing.get(tk)
        if prev is None:
            await db.execute(
                text(
                    """
                    INSERT INTO org_state_watermarks
                        (tenant_key, captured_at, lists_count, follows_count, reports_count,
                         notes_count, feedback_count, alert_routing_count)
                    VALUES (:tk, :ts, :l, :f, :r, :n, :fb, :ar)
                    """
                ),
                {
                    "tk": tk,
                    "ts": ts,
                    "l": curr["lists_count"],
                    "f": curr["follows_count"],
                    "r": curr["reports_count"],
                    "n": curr["notes_count"],
                    "fb": curr["feedback_count"],
                    "ar": curr["alert_routing_count"],
                },
            )
            seeded += 1
            continue

        reasons = detect_anomalies(prev, curr)
        last_alert = prev.get("last_alert_at")
        if reasons:
            cooldown_ok = last_alert is None or (ts - last_alert) >= timedelta(minutes=ALERT_COOLDOWN_MINUTES)
            if cooldown_ok:
                logger.error("data_watchdog ALERT tenant=%s reasons=%s", tk, reasons)
                await _send_watchdog_alert(
                    db, cfg, tenant_key=tk, prev=prev, curr=curr, reasons=reasons, now=ts, post=post
                )
                await db.execute(
                    text("UPDATE org_state_watermarks SET last_alert_at = :ts WHERE tenant_key = :tk"),
                    {"tk": tk, "ts": ts},
                )
                alerted.append(tk)
            continue

        # No anomaly: raise high-water marks immediately, decay downward after 60m.
        captured_at = prev.get("captured_at")
        decayed = captured_at is not None and (ts - captured_at) >= timedelta(minutes=WATERMARK_DECAY_MINUTES)
        if decayed:
            nxt = curr
            next_ts = ts
        else:
            nxt = {k: max(int(prev[k]), int(curr[k])) for k in curr}
            next_ts = ts if any(nxt[k] > int(prev[k]) for k in curr) else captured_at

        if decayed or any(nxt[k] != int(prev[k]) for k in curr):
            await db.execute(
                text(
                    """
                    UPDATE org_state_watermarks
                    SET captured_at = :ts,
                        lists_count = :l,
                        follows_count = :f,
                        reports_count = :r,
                        notes_count = :n,
                        feedback_count = :fb,
                        alert_routing_count = :ar
                    WHERE tenant_key = :tk
                    """
                ),
                {
                    "tk": tk,
                    "ts": next_ts or ts,
                    "l": nxt["lists_count"],
                    "f": nxt["follows_count"],
                    "r": nxt["reports_count"],
                    "n": nxt["notes_count"],
                    "fb": nxt["feedback_count"],
                    "ar": nxt["alert_routing_count"],
                },
            )

    pruned = (
        await db.execute(
            text(
                "DELETE FROM tenant_row_archive "
                "WHERE archived_at < :cutoff"
            ),
            {"cutoff": ts - timedelta(days=ARCHIVE_RETENTION_DAYS)},
        )
    ).rowcount or 0

    await db.commit()
    return {
        "status": "alerted" if alerted else "ok",
        "orgs_checked": len(live),
        "seeded": seeded,
        "alerted": alerted,
        "archive_pruned": pruned,
    }


async def _main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    async with sessionmaker()() as db:
        out = await run_pass(db)
    logger.info("data_watchdog: %s", out)


if __name__ == "__main__":
    asyncio.run(_main())
