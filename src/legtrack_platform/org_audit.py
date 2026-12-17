"""The organization audit log (table org_audit_events): who did what, and when.

`record` writes one event in the caller's transaction, so an event commits
with the change it describes and a refused or failed write leaves none. Only
organization workspaces (`org:<id>`) are logged; a personal workspace has one
reader, who is also its only writer.

An event names the actor, their role, the action, the object and the fields
touched. It never holds what was written: no note text, report text, review
comments or email bodies. The request's IP address and user agent come from
AuditContextMiddleware.

Actions, by area:

    workspace   bill.set bill.delete note.set note.delete branding.set
                branding.delete saved_report.set saved_report.delete
                feedback_request.set feedback_request.delete expert.set
                expert.delete feedback_position.set feedback_position.delete
                alert_routing.set alert_routing.delete alert_level.set
                workspace.import
    lists       list.set list.delete list.alerts.set list.settings.set
                list.promote list.radar.dismiss list.radar.restore
    reviews     review.send review.revoke review_reminders.set
    reports     report.create report.edit report.approve report.reopen
                report.export report_template.set report_template.delete
                constant_contact.connect constant_contact.disconnect
                constant_contact.draft
    review desk desk.config.set desk.sections.set desk.lane.set
                desk.review.set desk.position.set desk.referral.set
                desk.annotation.add desk.annotation.delete
                desk.routing_rule.set desk.routing_rule.delete
    members     member.added member.role_changed member.removed
                member.signin_link_sent (never the link or its token)
                member.watch_lists_scoped
                invitation.created invitation.accepted invitation.revoked
    org         org.export org.deleted audit.export
    alerts      org.alerts.policy_updated org.alerts.member_policy_updated

Retention: kept for the organization's contract term, and deleted one year
after the organization is deleted (`sweep_retention`, run daily by the
ingester). The table refuses updates, and deletes outside that sweep.
"""

from __future__ import annotations

import json
import logging
from contextvars import ContextVar
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

RETENTION_AFTER_DELETION = "1 year"
UA_MAX = 300

_request: ContextVar[dict[str, str | None] | None] = ContextVar("org_audit_request", default=None)


def client_ip(headers: dict[str, str], peer: str | None) -> str | None:
    fwd = headers.get("x-forwarded-for")
    if fwd:
        parts = [p.strip() for p in fwd.split(",") if p.strip()]
        if parts:
            return parts[-1][:64] or None
    return peer


class AuditContextMiddleware:
    """Keeps the request's IP address and user agent where `record` can read them."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope.get("headers") or []}
        peer = (scope.get("client") or (None,))[0]
        token = _request.set(
            {
                "ip": client_ip(headers, peer),
                "ua": (headers.get("user-agent") or "")[:UA_MAX] or None,
                "delete_reason": (headers.get("x-sg-delete-reason") or "").strip().lower()[:40] or None,
            }
        )
        try:
            return await self.app(scope, receive, send)
        finally:
            _request.reset(token)


def delete_reason() -> str | None:
    ctx = _request.get() or {}
    return ctx.get("delete_reason")


async def record(
    db: AsyncSession,
    tenant_key: str,
    actor_id: str,
    action: str,
    *,
    role: str | None = None,
    object_type: str | None = None,
    object_id: Any = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """Add one event to the caller's transaction. The caller commits."""
    if not tenant_key.startswith("org:"):
        return
    ctx = _request.get() or {}
    await db.execute(
        text(
            """
            INSERT INTO org_audit_events
                (tenant_key, actor_id, actor_role, action, object_type, object_id, detail, ip, user_agent)
            VALUES (:tk, :actor, :role, :action, :otype, :oid, CAST(:detail AS jsonb), :ip, :ua)
            """
        ),
        {
            "tk": tenant_key,
            "actor": actor_id,
            "role": role,
            "action": action,
            "otype": object_type,
            "oid": None if object_id is None else str(object_id)[:200],
            "detail": json.dumps(detail or {}, default=str),
            "ip": ctx.get("ip"),
            "ua": ctx.get("ua"),
        },
    )


def fields(body: Any) -> list[str]:
    """The names of the fields a request set, for an event's detail (never values)."""
    if hasattr(body, "model_dump"):
        body = body.model_dump(exclude_unset=True)
    return sorted(k for k in body) if isinstance(body, dict) else []


async def read_events(
    db: AsyncSession, tenant_key: str, *, limit: int = 100, before: int | None = None,
    action: str | None = None,
) -> list[dict]:
    rows = (
        await db.execute(
            text(
                """
                SELECT id, at, actor_id, actor_role, action, object_type, object_id, detail, ip, user_agent
                FROM org_audit_events
                WHERE tenant_key = :tk
                  AND (CAST(:before AS bigint) IS NULL OR id < :before)
                  AND (CAST(:action AS text) IS NULL OR action = :action OR action LIKE :prefix)
                ORDER BY id DESC
                LIMIT :n
                """
            ),
            {
                "tk": tenant_key,
                "before": before,
                "action": action,
                "prefix": f"{action}.%" if action else None,
                "n": limit,
            },
        )
    ).mappings().all()
    return [dict(r) for r in rows]


async def sweep_retention(db: AsyncSession) -> int:
    """Delete the events of organizations deleted more than a year ago. The caller commits."""
    await db.execute(text("SET LOCAL stategov.audit_purge = 'on'"))
    n = (
        await db.execute(
            text(
                f"""
                DELETE FROM org_audit_events e
                USING (
                    SELECT tenant_key, max(at) AS gone FROM org_audit_events
                    WHERE action = 'org.deleted' GROUP BY tenant_key
                ) d
                WHERE e.tenant_key = d.tenant_key
                  AND d.gone < now() - interval '{RETENTION_AFTER_DELETION}'
                """
            )
        )
    ).rowcount or 0
    await db.execute(text("SET LOCAL stategov.audit_purge = 'off'"))
    if n:
        logger.info("audit retention: deleted %d events of organizations deleted over a year ago", n)
    return n
