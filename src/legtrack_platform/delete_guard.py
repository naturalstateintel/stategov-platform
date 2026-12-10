"""Server-side guardrails for destructive organization operations.

Protects customer organizations against runaway client sync wipes or accidental
bulk deletes:

1. Sets Postgres session-local `app.actor_id` and `app.delete_reason` so the
   `BEFORE DELETE` trigger (`archive_deleted_tenant_row`) records full
   provenance on every archived row.
2. Tracks `X-SG-Delete-Reason` (`manual`, `promote`, `operator`). Logs missing
   headers immediately and enforces them once `REQUIRE_DELETE_REASON_HEADER=1`.
3. Velocity circuit breaker backed by `org_audit_events` (multi-replica safe,
   no Redis required):
   - Watch lists (`list.delete`): blocks on >= 3 deletes in 10s, >= 6 in 60s,
     or a >= 40% wipe of an org with >= 4 lists in 60s (after at least 2 recent
     deletes so normal single-list cleanup never trips).
   - Other org objects (`*.delete`): blocks on >= 6 deletes in 10s or >= 15 in
     60s for the same `(tenant_key, actor_id, action)`.
4. When tripped, commits a `guard.bulk_delete_blocked` audit event, sends a
   rate-limited Resend red alert to the operator, and raises HTTP 429 so the
   caller aborts its delete loop without touching any rows.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from html import escape
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from . import org_audit
from .config import Settings, get_settings
from .workers.feedback_digest import Post, recipients, resend_post

logger = logging.getLogger(__name__)

ALLOWED_REASONS = frozenset({"manual", "promote", "operator"})

# Watch-list burst thresholds.
LIST_LIMIT_10S = 3
LIST_LIMIT_60S = 6
LIST_WIPE_MIN_TOTAL = 4
LIST_WIPE_MIN_PRIOR = 2
LIST_WIPE_FRACTION = 0.40

# Other org resource burst thresholds (saved reports, notes, bills, routing, etc.).
OBJ_LIMIT_10S = 6
OBJ_LIMIT_60S = 15

# Suppress duplicate operator emails for the same (org, actor) within 10 minutes.
ALERT_COOLDOWN_MINUTES = 10


async def set_archive_context(
    db: AsyncSession, *, actor_id: str | None, delete_reason: str | None
) -> None:
    """Attach actor and reason to the current transaction for BEFORE DELETE triggers."""
    await db.execute(
        text("SELECT set_config('app.actor_id', :actor, true)"),
        {"actor": (actor_id or "")[:120]},
    )
    await db.execute(
        text("SELECT set_config('app.delete_reason', :reason, true)"),
        {"reason": (delete_reason or "")[:40]},
    )


async def _send_block_alert(
    db: AsyncSession,
    settings: Settings,
    *,
    tenant_key: str,
    actor_id: str,
    action: str,
    reason_msg: str,
    detail: dict[str, Any],
    post: Post | None = None,
) -> bool:
    """Send a best-effort, rate-limited red alert email when the circuit breaker trips."""
    recent_alert = (
        await db.execute(
            text(
                "SELECT count(*) FROM org_audit_events "
                "WHERE tenant_key = :tk AND actor_id = :actor "
                "AND action = 'guard.bulk_delete_blocked' "
                "AND at >= now() - make_interval(mins => :mins)"
            ),
            {"tk": tenant_key, "actor": actor_id, "mins": ALERT_COOLDOWN_MINUTES},
        )
    ).scalar_one()
    # Caller just inserted the current guard.bulk_delete_blocked event (count == 1).
    if int(recent_alert) > 1:
        return False

    to = recipients(settings.data_watchdog_alert_to or settings.ops_alert_email)
    if not to or not settings.resend_api_key:
        return False

    org_name = (
        await db.execute(
            text("SELECT name FROM org_profiles WHERE tenant_key = :tk"),
            {"tk": tenant_key},
        )
    ).scalar_one_or_none() or tenant_key

    actor_email = (
        await db.execute(
            text("SELECT email FROM users WHERE clerk_user_id = :u"),
            {"u": actor_id},
        )
    ).scalar_one_or_none() or actor_id

    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    subject = f"[RED ALERT] Bulk delete blocked for {org_name} ({action})"
    text_body = (
        f"StateGov delete circuit breaker tripped.\n\n"
        f"Organization: {org_name} ({tenant_key})\n"
        f"Actor: {actor_email} ({actor_id})\n"
        f"Action: {action}\n"
        f"Reason: {reason_msg}\n"
        f"Detail: {detail}\n"
        f"Time (UTC): {now_iso}\n\n"
        f"Rollback command (if earlier deletes need undoing):\n"
        f"python scripts/restore_from_archive.py --tenant {tenant_key} --since {now_iso} --dry-run\n"
    )
    html_body = (
        f"<h3>StateGov Delete Circuit Breaker Tripped</h3>"
        f"<p><b>Organization:</b> {escape(org_name)} (<code>{escape(tenant_key)}</code>)<br>"
        f"<b>Actor:</b> {escape(actor_email)} (<code>{escape(actor_id)}</code>)<br>"
        f"<b>Action:</b> <code>{escape(action)}</code><br>"
        f"<b>Reason:</b> {escape(reason_msg)}<br>"
        f"<b>Detail:</b> <code>{escape(str(detail))}</code><br>"
        f"<b>Time (UTC):</b> {escape(now_iso)}</p>"
        f"<p><b>Check archive:</b><br>"
        f"<code>python scripts/restore_from_archive.py --tenant {escape(tenant_key)} --since {escape(now_iso)} --dry-run</code></p>"
    )
    sender = post or resend_post
    try:
        await sender(
            settings,
            to,
            subject,
            text_body,
            html_body,
            f"delete-guard:{tenant_key}:{actor_id}:{now_iso[:16]}",
        )
        return True
    except Exception:
        logger.exception("delete_guard: failed sending operator alert for %s", tenant_key)
        return False


async def guard_org_delete(
    db: AsyncSession,
    *,
    tenant_key: str,
    actor_id: str,
    actor_role: str | None,
    action: str,
    object_type: str,
    object_id: str | None,
    remaining_before: int | None = None,
    settings: Settings | None = None,
    post: Post | None = None,
) -> str | None:
    """Enforce delete guardrails before executing an org-scoped DELETE.

    Must be called BEFORE any DELETE statements run in the transaction so that
    if the breaker trips, committing the `guard.bulk_delete_blocked` audit row
    does not commit any partial deletion.
    """
    reason = org_audit.delete_reason()
    await set_archive_context(db, actor_id=actor_id, delete_reason=reason)

    if not tenant_key.startswith("org:"):
        return reason

    cfg = settings or get_settings()

    if reason not in ALLOWED_REASONS:
        if cfg.require_delete_reason_header:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "delete_reason_required",
                    "message": "Explicit X-SG-Delete-Reason header is required for organization deletes.",
                },
            )
        logger.warning(
            "org delete missing X-SG-Delete-Reason: tenant=%s actor=%s action=%s object=%s",
            tenant_key,
            actor_id,
            action,
            object_id,
        )

    if not cfg.delete_guard_enabled:
        return reason

    row = (
        await db.execute(
            text(
                """
                SELECT
                    count(*) FILTER (WHERE at >= now() - interval '10 seconds') AS c10,
                    count(*) FILTER (WHERE at >= now() - interval '60 seconds') AS c60
                FROM org_audit_events
                WHERE tenant_key = :tk
                  AND actor_id = :actor
                  AND action = :action
                  AND at >= now() - interval '60 seconds'
                """
            ),
            {"tk": tenant_key, "actor": actor_id, "action": action},
        )
    ).mappings().one()
    c10 = int(row["c10"] or 0)
    c60 = int(row["c60"] or 0)

    tripped_reason: str | None = None
    if action == "list.delete":
        if c10 >= LIST_LIMIT_10S:
            tripped_reason = f"{c10} list deletes in 10s (limit {LIST_LIMIT_10S})"
        elif c60 >= LIST_LIMIT_60S:
            tripped_reason = f"{c60} list deletes in 60s (limit {LIST_LIMIT_60S})"
        elif remaining_before is not None and c60 >= LIST_WIPE_MIN_PRIOR:
            starting_total = c60 + max(remaining_before, 0)
            if starting_total >= LIST_WIPE_MIN_TOTAL and (c60 + 1) / starting_total > LIST_WIPE_FRACTION:
                tripped_reason = (
                    f"would delete {c60 + 1}/{starting_total} org watch lists in 60s "
                    f"(>{int(LIST_WIPE_FRACTION * 100)}%)"
                )
    else:
        if c10 >= OBJ_LIMIT_10S:
            tripped_reason = f"{c10} {action} calls in 10s (limit {OBJ_LIMIT_10S})"
        elif c60 >= OBJ_LIMIT_60S:
            tripped_reason = f"{c60} {action} calls in 60s (limit {OBJ_LIMIT_60S})"

    if not tripped_reason:
        return reason

    detail = {
        "blocked_action": action,
        "count_10s": c10,
        "count_60s": c60,
        "remaining_before": remaining_before,
        "delete_reason": reason,
        "trigger": tripped_reason,
    }
    logger.error(
        "delete_guard TRIPPED: tenant=%s actor=%s action=%s object=%s trigger=%s",
        tenant_key,
        actor_id,
        action,
        object_id,
        tripped_reason,
    )
    await org_audit.record(
        db,
        tenant_key,
        actor_id,
        "guard.bulk_delete_blocked",
        role=actor_role,
        object_type=object_type,
        object_id=object_id,
        detail=detail,
    )
    await db.commit()
    await _send_block_alert(
        db,
        cfg,
        tenant_key=tenant_key,
        actor_id=actor_id,
        action=action,
        reason_msg=tripped_reason,
        detail=detail,
        post=post,
    )
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail={
            "code": "bulk_delete_blocked",
            "message": (
                "Too many deletions in a short period. Remaining deletions were paused "
                "to protect your organization's data."
            ),
        },
    )
