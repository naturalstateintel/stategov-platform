"""Weekday onboarding pass. Day zero is the confirmed welcome, in Central time."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..email_links import normalize_email
from . import emails
from .provision import Clerk, Mailer, PgStore, deliver, recipient_allowed

CENTRAL = ZoneInfo("America/Chicago")
CHECKIN = "day14_checkin"


@dataclass(frozen=True)
class Milestones:
    last_sign_in: datetime | None
    member_count: int
    watch_items: int
    list_created: bool
    bill_followed: bool
    alert_received: bool
    report_sent: bool
    moments_viewed: bool

    @property
    def teammate_invited(self) -> bool:
        return self.member_count > 1

    def set_up(self, org_type: str) -> bool:
        last_step = self.moments_viewed if org_type == "legislator_office" else self.report_sent
        return bool(
            self.last_sign_in and self.watch_items >= 5 and self.alert_received and last_step
        )

    def at_risk(self, org_type: str, started: datetime, now: datetime, in_session: bool) -> bool:
        age = day_number(started, now)
        return (age >= 14 and not self.set_up(org_type)) or (
            in_session and now - (self.last_sign_in or started) >= timedelta(days=10)
        )


def day_number(started: datetime, now: datetime) -> int:
    return (now.astimezone(CENTRAL).date() - started.astimezone(CENTRAL).date()).days


async def milestones(db: AsyncSession, tenant_key: str, members: list[dict]) -> Milestones:
    result = await db.execute(text("""
        SELECT count(*) AS watch_items,
            EXISTS (SELECT FROM tenant_watch_groups WHERE tenant_key=:tk AND
                    (watchlist_id <> 'first-watch-list' OR created_by IS NOT NULL)) AS list_created,
            coalesce(bool_or(item_type='bill'), false) AS bill_followed,
            EXISTS (SELECT FROM alert_events e JOIN alert_email_receipts r ON r.event_id=e.id
                    JOIN alert_email_batches b ON b.id=r.batch_id
                    WHERE e.tenant_key=:tk AND b.sent_at IS NOT NULL) AS alert_received,
            (EXISTS (SELECT FROM review_requests WHERE sender_tenant_key=:tk)
             OR EXISTS (SELECT FROM org_reports WHERE tenant_key=:tk)
             OR EXISTS (SELECT FROM org_saved_reports WHERE tenant_key=:tk)) AS report_sent,
            EXISTS (SELECT FROM clip_views WHERE tenant_key=:tk) AS moments_viewed
        FROM tenant_watch_subscriptions WHERE tenant_key=:tk
    """), {"tk": tenant_key})
    row = result.mappings().one()
    return Milestones(
        max((m["last_sign_in"] for m in members if m["last_sign_in"]), default=None),
        len(members),
        **row,
    )


def due_email(age: int, org_type: str, progress: Milestones) -> str | None:
    if age >= 14:
        return CHECKIN
    if progress.set_up(org_type):
        return None
    if age >= 10 and org_type != "legislator_office" and progress.member_count == 1:
        return "day10_team"
    if age >= 7 and progress.member_count:
        if org_type == "legislator_office" and not progress.moments_viewed:
            return "day7_moments"
        if org_type != "legislator_office" and not progress.report_sent:
            return "day7_report"
    if age >= 3 and progress.member_count and progress.watch_items < 5:
        return "day3_watch"
    if age >= 2 and not progress.last_sign_in:
        return "day2_invite"
    return None


def recipients(key: str, members: list[dict], primary: str) -> set[str]:
    if key in ("day2_invite", CHECKIN):
        return {normalize_email(primary)}
    return {
        normalize_email(m["email"])
        for m in members
        if m["email"] and (key != "day10_team" or m["role"] in ("org:admin", "org:owner"))
    }


async def run_org(
    db: AsyncSession,
    settings: Settings,
    clerk: Clerk,
    mailer: Mailer,
    tenant_key: str,
    now: datetime,
    *,
    dry_run: bool = False,
) -> tuple[str | None, int]:
    """Process one organization under the worker's lock. A preview never writes."""
    p = {"tk": tenant_key}
    result = await db.execute(text("""
        SELECT * FROM onboarding_orgs WHERE tenant_key=:tk AND NOT paused
          AND started_at IS NOT NULL AND (stage='onboarding' OR (stage='nurture' AND checkin_due))
    """), p)
    org = result.mappings().first()
    if not org or settings.org_mail_kill or now.astimezone(CENTRAL).weekday() >= 5:
        return None, 0
    preview = dry_run or settings.org_mail_mode != "live"
    age = day_number(org["started_at"], now)
    if org["stage"] == "nurture" and age < 14:
        return None, 0

    org_id = tenant_key.removeprefix("org:")
    members = await clerk.members(org_id) if age < 14 else []
    progress = await milestones(db, tenant_key, members)
    org_type = org["org_type"]
    if not preview and org["stage"] == "onboarding" and (age >= 14 or progress.set_up(org_type)):
        await db.execute(
            text("""
            UPDATE onboarding_orgs SET stage='nurture', checkin_due=true
            WHERE tenant_key=:tk AND stage='onboarding' AND NOT paused
        """),
            p,
        )
        await db.commit()
    key = due_email(age, org_type, progress)
    enabled = {s.strip() for s in settings.onboarding_enabled_emails.split(",")}
    if not key or key not in enabled:
        return None, 0
    p["key"] = key
    # Do not overlap two campaigns, even after an unacknowledged request.
    last = await db.scalar(
        text("""
        SELECT max(coalesce(sent_at, attempted_at)) FROM onboarding_sends
        WHERE tenant_key=:tk AND email_key<>:key
    """),
        p,
    )
    if last and now - last < timedelta(days=2):
        return None, 0

    history = (
        await db.execute(
            text("""
        SELECT recipient, sent_at,
               (attempted_at IS NULL OR attempted_at > now() - interval '23 hours') AS can_retry
        FROM onboarding_sends WHERE tenant_key=:tk AND email_key=:key
    """),
            p,
        )
    ).all()
    targets = recipients(key, members, org["primary_contact_email"])
    if history:
        # Resume only the original audience, including a crash halfway through fan-out.
        targets &= {r.recipient for r in history if r.sent_at is None and r.can_retry}
    store = PgStore(db)
    targets = sorted(
        [
            addr
            for addr in targets
            if recipient_allowed(settings, addr) and await store.allowed(tenant_key, addr)
        ]
    )
    invite_url = ""
    if targets and key == "day2_invite":
        invites = await clerk.pending_invitations(org_id)
        invite_url = next((i["url"] for i in invites if i.get("url")
                           and i.get("role") == "org:admin"
                           and normalize_email(i["email_address"]) == targets[0]), "")
        if not invite_url:
            return None, 0
    if preview:
        return key, len(targets)

    sent = 0
    if targets:
        rendered = emails.render(
            key, org_type, {"invite_url": invite_url, "app_url": settings.org_mail_app_url}
        )
        if not history:
            # Reserve the whole audience before the first outbound call.
            await db.execute(
                text("""
                INSERT INTO onboarding_sends (tenant_key,email_key,recipient)
                VALUES (:tk,:key,:to) ON CONFLICT DO NOTHING
            """),
                [dict(p, to=addr) for addr in targets],
            )
            await db.commit()
        for addr in targets:
            # Clerk is authoritative for active membership and sign-in. Recheck
            # before delivery, including after another recipient's network call.
            members = await clerk.members(org_id) if key != CHECKIN else []
            if addr not in recipients(key, members, org["primary_contact_email"]):
                continue
            current = await milestones(db, tenant_key, members)
            if due_email(age, org_type, current) != key:
                break
            idem = hashlib.sha256(f"{tenant_key}/{key}/{addr}".encode()).hexdigest()
            if await deliver(store, mailer, settings, tenant_key, key, addr, rendered, idem):
                sent += 1
    if key == CHECKIN and (sent or any(r.sent_at for r in history)):
        await db.execute(
            text("UPDATE onboarding_orgs SET checkin_due=false WHERE tenant_key=:tk"), p
        )
        await db.commit()
    return key, sent
