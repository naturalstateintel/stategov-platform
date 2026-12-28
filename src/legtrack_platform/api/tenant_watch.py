"""Tenant watch-subscription endpoints — the stage-2 watchlists contract.

Server-to-server only, authenticated by `x-stateleg-service-token`
(settings.app_sync_token). This full-set writer is for legacy app tenant
IDs only. It has no Clerk identity, list revision or Undo receipt.

- PUT /api/tenants/{tenant_key}/watch-subscriptions — declarative FULL-SET
  sync: the payload is the tenant's entire subscription set; rows missing
  from it are deleted. Missed syncs self-heal on the next PUT. Bill refs are
  resolved to bill uuids here; unresolvable refs are skipped and reported.
- GET /api/tenants/{tenant_key}/alerts — the tenant-keyed alert feed
  (topic_match, committee events), newest first, with subscription_item_id
  and watchlist_id so the app can chip rows by list.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..db import get_session
from ..email_subscribers import SUBSCRIBER_TENANT_PREFIX
from ..models import (
    Bill,
    Committee,
    EmailCadence,
    ScheduledMeeting,
    Session,
    TenantWatchSettings,
    TenantWatchSubscription,
    TrackedBill,
    User,
)
from ..watch_list_scope import lock_owner_groups
from ..workers.notifier import SUBSCRIBABLE_EVENT_TYPES
from ._jurisdiction import resolve_jurisdiction
from .follows import ORG_PREFIX, USER_PREFIX, TopicTerm
from .reviews import list_comment_alerts

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["tenant-watch"])


def require_service_token(
    x_stateleg_service_token: Annotated[str | None, Header()] = None,
) -> None:
    """Shared-secret gate for app→substrate calls. 503 when unconfigured so a
    missing env reads as 'feature off', not 'bad credentials'."""
    expected = get_settings().app_sync_token
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="watch-subscription sync is not configured",
        )
    if x_stateleg_service_token != expected:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="invalid service token"
        )


ServiceAuth = Annotated[None, Depends(require_service_token)]


# ---------------------------------------------------------------------------
# PUT /api/tenants/{tenant_key}/watch-subscriptions
# ---------------------------------------------------------------------------


class SubscriptionItemIn(BaseModel):
    """One app watchlist_item. `id` is the app's item uuid — it becomes the
    subscription_item_id on every event this subscription fires."""

    id: UUID
    watchlist_id: str | None = None
    item_type: str  # 'bill' | 'committee' | 'topic' | 'hearing'
    jurisdiction: str = "AR"
    # bill items: measure ref, resolved server-side
    bill_id: str | None = None
    session_code: str | None = None
    # committee items: the substrate committee uuid (the app already holds it)
    committee_id: UUID | None = None
    # topic items
    topic_terms: list[TopicTerm] | None = None
    # hearing items: scheduled_meetings ref — the substrate uuid or the
    # ArkLeg numeric meeting id, resolved server-side
    meeting_id: str | None = None


class SubscriptionSyncIn(BaseModel):
    items: list[SubscriptionItemIn] = Field(default_factory=list)
    # Explicit recipient emails (app-computed). Prefer notify_clerk_user_ids —
    # the notifier resolves those against users.email/email_enabled at send
    # time, so opt-in stays enforced substrate-side.
    #
    # None (omitted) means "leave recipients unchanged" — NOT "clear them". The
    # app omits both when its Clerk member lookup FAILED, so a blind daily
    # re-sync during a Clerk hiccup can't zero out a tenant's alert routing
    # (which the notifier would then permanently retire as zero-recipient).
    notify_emails: list[str] | None = None
    notify_clerk_user_ids: list[str] | None = None
    # Same "None = leave unchanged" convention as the two fields above.
    # notify_cadence sets this tenant's delivery timing: `immediate` fans each
    # event out as it happens, while `daily`/`weekly` withhold them and send
    # everything owed as one digest per recipient once that window has elapsed
    # since the tenant's last digest. notify_event_types narrows which
    # event types email for this tenant; unset means all emailable types.
    notify_cadence: EmailCadence | None = None
    notify_event_types: list[str] | None = None


class SubscriptionSyncOut(BaseModel):
    accepted: int
    removed: int
    # Bill refs that didn't resolve (wrong measure / not ingested yet). The
    # app surfaces or retries; nothing is fabricated server-side.
    unresolved: list[str]


MAX_ITEMS = 500
MAX_TERMS_PER_TOPIC = 20


@router.put(
    "/tenants/{tenant_key}/watch-subscriptions",
    response_model=SubscriptionSyncOut,
)
async def sync_watch_subscriptions(
    tenant_key: str,
    body: SubscriptionSyncIn,
    db: DbSession,
    _auth: ServiceAuth,
) -> SubscriptionSyncOut:
    # Never allow a full-set write to replace current follows or change their
    # recipients. This applies even before the first list and after deletion.
    if tenant_key.startswith((USER_PREFIX, ORG_PREFIX, SUBSCRIBER_TENANT_PREFIX)):
        raise HTTPException(status_code=403, detail="reserved_watch_owner")

    await lock_owner_groups(db, tenant_key)
    # A tenant whose follows were carried into the core's Clerk-keyed list
    # (scripts/carry_over_legacy_follows.py) is frozen: a late sync from the
    # retiring app must not quietly rewrite rows nobody reads any more.
    superseded = (
        await db.execute(
            select(TenantWatchSettings.superseded_by).where(
                TenantWatchSettings.tenant_key == tenant_key,
                TenantWatchSettings.superseded_at.is_not(None),
            )
        )
    ).scalar_one_or_none()
    if superseded is not None:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail=f"follows moved to {superseded}; write them through /api/follows",
        )
    if len(body.items) > MAX_ITEMS:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"subscription set exceeds {MAX_ITEMS} items",
        )
    # Validate BEFORE any write. The item sync below is destructive (full-set
    # DELETE + baseline event inserts); rejecting a bad allowlist afterwards
    # would leave the caller's subscriptions riding on an implicit rollback.
    if body.notify_event_types:
        unknown = sorted(
            {t for t in body.notify_event_types if t not in SUBSCRIBABLE_EVENT_TYPES}
        )
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"unknown event type(s): {', '.join(unknown)}",
            )

    unresolved: list[str] = []
    keep_ids: list[UUID] = []

    for item in body.items:
        juris = resolve_jurisdiction(item.jurisdiction) or "AR"
        values: dict = {
            "id": item.id,
            "tenant_key": tenant_key,
            "watchlist_id": item.watchlist_id,
            "item_type": item.item_type,
            "jurisdiction": juris,
            "bill_id": None,
            "committee_id": None,
            "scheduled_meeting_id": None,
            "topic_terms": None,
            "updated_at": text("now()"),
        }

        if item.item_type == "bill":
            if not item.bill_id:
                unresolved.append(str(item.id))
                continue
            stmt = (
                select(Bill.id)
                .join(Session, Bill.session_id == Session.id)
                .where(Bill.bill_id == item.bill_id, Session.jurisdiction == juris)
            )
            if item.session_code:
                stmt = stmt.where(Session.code == item.session_code)
            else:
                stmt = stmt.order_by(Session.year.desc())
            bill_uuid = (await db.execute(stmt.limit(1))).scalar_one_or_none()
            if bill_uuid is None:
                unresolved.append(f"{juris}/{item.bill_id}")
                continue
            values["bill_id"] = bill_uuid
        elif item.item_type == "committee":
            if item.committee_id is None:
                unresolved.append(str(item.id))
                continue
            exists = (
                await db.execute(
                    select(Committee.id).where(Committee.id == item.committee_id)
                )
            ).scalar_one_or_none()
            if exists is None:
                unresolved.append(f"committee/{item.committee_id}")
                continue
            values["committee_id"] = item.committee_id
        elif item.item_type == "topic":
            terms = [
                t.strip().lower()
                for t in (item.topic_terms or [])
                if isinstance(t, str) and t.strip()
            ][:MAX_TERMS_PER_TOPIC]
            if not terms:
                unresolved.append(str(item.id))
                continue
            values["topic_terms"] = terms
        elif item.item_type == "hearing":
            if not item.meeting_id:
                unresolved.append(str(item.id))
                continue
            # Accept the substrate uuid or the ArkLeg numeric meeting id.
            try:
                meeting_filter = ScheduledMeeting.id == UUID(item.meeting_id)
            except ValueError:
                meeting_filter = (
                    ScheduledMeeting.arkleg_meeting_id == item.meeting_id
                )
            meeting_uuid = (
                await db.execute(
                    select(ScheduledMeeting.id)
                    .where(
                        meeting_filter,
                        ScheduledMeeting.jurisdiction == juris,
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if meeting_uuid is None:
                unresolved.append(f"hearing/{item.meeting_id}")
                continue
            values["scheduled_meeting_id"] = meeting_uuid
        else:
            unresolved.append(str(item.id))
            continue

        ins = pg_insert(TenantWatchSubscription).values(**values)
        # IDs are global and supplied by the caller. Check ownership in the
        # UPSERT itself, including when another writer wins a concurrent insert.
        saved = await db.scalar(
            ins.on_conflict_do_update(
                index_elements=["id"],
                where=TenantWatchSubscription.tenant_key == ins.excluded.tenant_key,
                set_={
                    k: ins.excluded[k]
                    for k in (
                        "watchlist_id",
                        "item_type",
                        "jurisdiction",
                        "bill_id",
                        "committee_id",
                        "scheduled_meeting_id",
                        "topic_terms",
                        "updated_at",
                    )
                },
            ).returning(TenantWatchSubscription.id)
        )
        if saved is None:
            raise HTTPException(status_code=409, detail="subscription_id_conflict")
        keep_ids.append(item.id)

        # Baseline-suppress the bill's CURRENT terminal disposition (mirror of
        # track_bill in api/me.py): a subscription registered on an already-
        # dead/enacted bill must not fire status_changed as news — the user
        # saw that state when they added it. Pending bills get no baseline;
        # the next real transition still fires. Date-gated emitters
        # (amendments/votes/actions) are covered by bill_watchers.watcher_since.
        if values["bill_id"] is not None:
            await db.execute(
                text(
                    """
                    INSERT INTO alert_events
                        (tenant_key, subscription_item_id, bill_id, event_type, payload, dispatched_at)
                    SELECT
                        :tk, :sid, b.id, 'status_changed',
                        jsonb_build_object(
                            'new_disposition', b.disposition,
                            'status', b.status,
                            'last_action_date', b.last_action_date,
                            'baseline', true
                        ),
                        now()
                    FROM bills b
                    WHERE b.id = :bid
                      AND b.disposition != 'pending'
                      AND NOT EXISTS (
                          SELECT 1 FROM alert_events e
                          WHERE e.subscription_item_id = :sid
                            AND e.bill_id = b.id
                            AND e.event_type = 'status_changed'
                            AND e.payload->>'new_disposition' = b.disposition
                      )
                    """
                ),
                {"tk": tenant_key, "sid": item.id, "bid": values["bill_id"]},
            )

    # Declarative full-set semantics: anything of this tenant's not in the
    # payload is gone. (Events it fired keep their history — FK is SET NULL.)
    removed = (
        await db.execute(
            text(
                "DELETE FROM tenant_watch_subscriptions "
                "WHERE tenant_key = :tk AND id != ALL(:keep)"
            ),
            {"tk": tenant_key, "keep": keep_ids or [UUID(int=0)]},
        )
    ).rowcount or 0

    # Notification settings upsert — the notifier fans tenant events out to
    # these (clerk ids resolved against email_enabled at send time). Skip
    # entirely when the caller omitted BOTH notify fields (None) so existing
    # recipients are preserved — the item full-set sync still proceeds.
    recipients_given = (
        body.notify_emails is not None or body.notify_clerk_user_ids is not None
    )
    # notify_event_types uses model_fields_set (like /me/preferences): ABSENT
    # means leave alone, explicit null RESETS to all-types. Without the reset
    # path an allowlist would be write-once-narrow with no way back.
    types_given = "notify_event_types" in body.model_fields_set
    if recipients_given or body.notify_cadence is not None or types_given:
        values: dict = {"tenant_key": tenant_key, "updated_at": text("now()")}
        # Recipients move as a PAIR (existing contract): either both are
        # rewritten or neither is touched.
        if recipients_given:
            values["notify_emails"] = [
                e.strip() for e in (body.notify_emails or []) if e.strip()
            ][:50]
            values["notify_clerk_user_ids"] = [
                c.strip() for c in (body.notify_clerk_user_ids or []) if c.strip()
            ][:50]
        if body.notify_cadence is not None:
            values["notify_cadence"] = body.notify_cadence
        if types_given:
            values["notify_event_types"] = (
                None
                if body.notify_event_types is None
                else sorted(set(body.notify_event_types))
            )
        settings_ins = pg_insert(TenantWatchSettings).values(**values)
        await db.execute(
            settings_ins.on_conflict_do_update(
                index_elements=["tenant_key"],
                # Only the keys the caller actually sent are overwritten;
                # everything else on an existing row is left alone.
                set_={k: settings_ins.excluded[k] for k in values if k != "tenant_key"},
            )
        )

    await db.commit()
    return SubscriptionSyncOut(
        accepted=len(keep_ids), removed=removed, unresolved=unresolved
    )


# ---------------------------------------------------------------------------
# GET /api/tenants/{tenant_key}/alerts
# ---------------------------------------------------------------------------


class TenantAlertOut(BaseModel):
    """Mirrors /me/alerts AlertOut + the subscription provenance the app uses
    to chip rows by watchlist."""

    id: UUID
    event_type: str
    bill_id: str | None
    title: str | None
    session_code: str | None
    jurisdiction: str | None
    committee_id: str | None
    committee_name: str | None
    committee_chamber: str | None
    payload: dict
    created_at: datetime
    dispatched_at: datetime | None
    subscription_item_id: UUID | None
    watchlist_id: str | None


@router.get(
    "/tenants/{tenant_key}/alerts", response_model=list[TenantAlertOut]
)
async def list_tenant_alerts(
    tenant_key: str,
    db: DbSession,
    _auth: ServiceAuth,
    limit: int = 50,
) -> list[TenantAlertOut]:
    """Tenant-keyed alert feed, newest first. Baseline-suppression rows are
    hidden (same rule as /me/alerts)."""
    limit = max(1, min(limit, 200))
    rows = (
        await db.execute(
            text(
                """
                SELECT
                    e.id,
                    e.event_type,
                    b.bill_id   AS bill_number,
                    b.title,
                    s.code      AS session_code,
                    s.jurisdiction,
                    e.committee_id,
                    c.name      AS committee_name,
                    c.chamber   AS committee_chamber,
                    e.payload,
                    e.created_at,
                    e.dispatched_at,
                    e.subscription_item_id,
                    tws.watchlist_id
                FROM alert_events e
                LEFT JOIN bills b       ON b.id = e.bill_id
                LEFT JOIN sessions s    ON s.id = b.session_id
                LEFT JOIN committees c  ON c.id = e.committee_id
                LEFT JOIN tenant_watch_subscriptions tws
                       ON tws.id = e.subscription_item_id
                WHERE e.tenant_key = :tk
                  AND coalesce(e.payload->>'baseline', 'false') != 'true'
                  AND (e.bill_id IS NULL OR NOT bill_is_hidden(e.bill_id))
                ORDER BY e.created_at DESC, e.seq DESC
                LIMIT :limit
                """
            ),
            {"tk": tenant_key, "limit": limit},
        )
    ).all()

    alerts = [
        TenantAlertOut(
            id=r.id,
            event_type=r.event_type,
            bill_id=r.bill_number,
            title=r.title,
            session_code=r.session_code,
            jurisdiction=r.jurisdiction,
            committee_id=str(r.committee_id) if r.committee_id else None,
            committee_name=r.committee_name,
            committee_chamber=r.committee_chamber,
            payload=r.payload if isinstance(r.payload, dict) else {},
            created_at=r.created_at,
            dispatched_at=r.dispatched_at,
            subscription_item_id=r.subscription_item_id,
            watchlist_id=r.watchlist_id,
        )
        for r in rows
    ]
    comments = await list_comment_alerts(db, [tenant_key], limit)
    alerts.extend(
        TenantAlertOut(**comment, subscription_item_id=None, watchlist_id=None)
        for comment in comments
    )
    alerts.sort(key=lambda alert: alert.created_at, reverse=True)
    return alerts[:limit]


# ---------------------------------------------------------------------------
# POST /api/tenants/tracked-bills-by-users
# ---------------------------------------------------------------------------
#
# One-time backfill helper: the app reads each tenant's members' PRE-watchlists
# per-user tracked bills (grouped by Clerk user id) to seed a default watchlist.
# Service-token only; read-only. `tracked_bills.user_id` is the internal user
# uuid, so we resolve through `users.clerk_user_id` — the only identifier the
# app holds (org-ignorance rule: tenant_key is opaque, Clerk ids are the join).
#
# SECURITY: this is a deliberate ORG-IGNORANT primitive — it does NOT scope by
# tenant_key (tracked_bills has no tenant column), so tenant isolation is the
# caller's responsibility (the app passes one tenant's member ids per call).
# Like the sibling watch-subscription endpoints it trusts the shared service
# token; a leaked token already exposes cross-tenant read/write there, so this
# read-only, low-sensitivity feed adds no new isolation boundary. Covered by the
# vault APP_SYNC_TOKEN rotation plan.


class TrackedBillsByUsersIn(BaseModel):
    clerk_user_ids: list[str] = Field(default_factory=list)


class BackfillTrackedBill(BaseModel):
    """The minimum a default watchlist item needs. jurisdiction is REQUIRED —
    measure numbers and session codes collide across states (AR/MS both 2025R),
    so the app must carry it into the watchlist item to avoid a wrong-state pick
    on re-resolution."""

    bill_id: str  # measure number, e.g. HB1234
    session_code: str
    jurisdiction: str
    title: str | None
    tag: str
    tracked_at: datetime


class TrackedBillsByUsersOut(BaseModel):
    # clerk_user_id → that user's tracked bills (newest first). Users with no
    # tracked bills are omitted; unknown clerk ids simply don't appear.
    by_user: dict[str, list[BackfillTrackedBill]]


MAX_BACKFILL_USERS = 500


@router.post(
    "/tenants/tracked-bills-by-users",
    response_model=TrackedBillsByUsersOut,
)
async def tracked_bills_by_users(
    body: TrackedBillsByUsersIn,
    db: DbSession,
    _auth: ServiceAuth,
) -> TrackedBillsByUsersOut:
    clerk_ids = [c.strip() for c in body.clerk_user_ids if isinstance(c, str) and c.strip()]
    # Dedupe while preserving the caller's order.
    clerk_ids = list(dict.fromkeys(clerk_ids))
    if not clerk_ids:
        return TrackedBillsByUsersOut(by_user={})
    if len(clerk_ids) > MAX_BACKFILL_USERS:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"too many user ids (max {MAX_BACKFILL_USERS})",
        )

    stmt = (
        select(
            User.clerk_user_id,
            Bill.bill_id,
            Session.code,
            Session.jurisdiction,
            Bill.title,
            TrackedBill.tag,
            TrackedBill.created_at,
        )
        .join(TrackedBill, TrackedBill.user_id == User.id)
        .join(Bill, Bill.id == TrackedBill.bill_id)
        .join(Session, Session.id == Bill.session_id)
        .where(User.clerk_user_id.in_(clerk_ids))
        .order_by(TrackedBill.created_at.desc())
    )
    rows = (await db.execute(stmt)).all()

    by_user: dict[str, list[BackfillTrackedBill]] = {}
    for clerk_user_id, bill_number, code, jurisdiction, title, tag, tracked_at in rows:
        by_user.setdefault(clerk_user_id, []).append(
            BackfillTrackedBill(
                bill_id=bill_number,
                session_code=code,
                jurisdiction=jurisdiction,
                title=title,
                tag=tag,
                tracked_at=tracked_at,
            )
        )
    return TrackedBillsByUsersOut(by_user=by_user)
