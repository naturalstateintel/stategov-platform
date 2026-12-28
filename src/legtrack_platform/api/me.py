"""Per-user endpoints — tracked bills + alert subscriptions.

All endpoints require a valid Clerk JWT in `Authorization: Bearer ...`.
The auth dep resolves the JWT to an internal `users` row, creating it
on first sight.
"""

from __future__ import annotations

import types
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .. import calendar_push as cal_push
from .. import rate_limits
from ..alert_policy import (
    NEW_BILLS_TENANT_KEY,
    OFF,
    POLICY_ROUTED_EVENT_TYPES,
    resolve_alert_policy,
)
from ..auth import (
    CurrentUser,
    active_org_id,
    get_member_claims,
    get_optional_claims,
    request_user,
)
from ..db import get_session
from ..email_subscribers import (
    cadences_to_legacy,
    legacy_to_cadences,
    validate_event_cadences,
)
from ..entitlements import has_feature, not_entitled
from ..models import (
    Bill,
    Committee,
    EmailCadence,
    Legislator,
    Session,
    TrackedBill,
    TrackedCommittee,
    User,
)
from ..org_roles import workspace_for
from ..team_roles import bills_on_lists
from ..visibility import bill_visible
from ..watch_list_scope import allows, visible_lists
from ..workers.list_alerts import ListAlertGate
from ..workers.notifier import SUBSCRIBABLE_EVENT_TYPES
from ._jurisdiction import resolve_jurisdiction
from .alert_policy import load_member_row, load_org_policy, member_doc, sync_legacy_email_change
from .reviews import list_comment_alerts

DbSession = Annotated[AsyncSession, Depends(get_session)]
# Verified session claims, organization dropped for a restricted member
# (auth.drop_restricted_org), including one whose email is only learned on
# this request (auth.recheck_restricted_org).
Claims = Annotated[dict, Depends(get_member_claims)]
# The claims a CurrentUser route already verified, or None (auth.get_optional_claims).
OptionalClaims = Annotated[dict | None, Depends(get_optional_claims)]

router = APIRouter(tags=["me"])


class TrackedBillOut(BaseModel):
    bill_id: str
    title: str | None
    last_action_date: datetime | None
    status: str | None
    disposition: str
    session_code: str
    # State provenance — lets the UI render "MS · HB1234" once a second
    # state's bills are trackable. Session codes alone are ambiguous
    # (AR and MS both have 2025R).
    jurisdiction: str
    tracked_at: datetime
    tag: str


class TrackBillIn(BaseModel):
    bill_id: str
    session_code: str | None = None
    # State scope for the measure-number lookup (default AR). Measure
    # numbers and session codes collide across states.
    jurisdiction: str | None = None
    tag: Literal["for", "against", "monitor"] = "monitor"


@router.get("/me/tracked-bills", response_model=list[TrackedBillOut])
async def list_tracked_bills(
    db: DbSession,
    user: CurrentUser,
) -> list[TrackedBillOut]:
    stmt = (
        select(Bill, Session, TrackedBill.created_at, TrackedBill.tag)
        .join(TrackedBill, TrackedBill.bill_id == Bill.id)
        .join(Session, Bill.session_id == Session.id)
        .where(TrackedBill.user_id == user.id, bill_visible(Bill.id))
        .order_by(TrackedBill.created_at.desc())
    )
    rows = (await db.execute(stmt)).all()
    return [
        TrackedBillOut(
            bill_id=b.bill_id,
            title=b.title,
            last_action_date=b.last_action_date,
            status=b.status,
            disposition=b.disposition,
            session_code=s.code,
            jurisdiction=s.jurisdiction,
            tracked_at=tracked_at,
            tag=tag,
        )
        for b, s, tracked_at, tag in rows
    ]


async def _resolve_bill_uuid(
    db: AsyncSession,
    bill_id: str,
    session_code: str | None,
    jurisdiction: str | None = None,
) -> tuple[Bill, Session]:
    """Look up a bill by its measure number (HB1234), optionally filtered
    by session code. Jurisdiction-scoped (default AR) — measure numbers
    and session codes collide across states, and the year-desc fallback
    would otherwise silently pick the wrong state's bill. Returns
    (Bill, Session)."""
    stmt = select(Bill, Session).join(Session, Bill.session_id == Session.id)
    stmt = stmt.where(Bill.bill_id == bill_id)
    juris = resolve_jurisdiction(jurisdiction)
    if juris is not None:
        stmt = stmt.where(Session.jurisdiction == juris)
    if session_code:
        stmt = stmt.where(Session.code == session_code)
    else:
        stmt = stmt.order_by(Session.year.desc())
    result = (await db.execute(stmt.limit(1))).first()
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Bill {bill_id} not found",
        )
    return result[0], result[1]


@router.post(
    "/me/tracked-bills",
    response_model=TrackedBillOut,
    status_code=status.HTTP_201_CREATED,
)
async def track_bill(
    body: TrackBillIn,
    db: DbSession,
    user: CurrentUser,
    background_tasks: BackgroundTasks,
) -> TrackedBillOut:
    bill, session = await _resolve_bill_uuid(
        db, body.bill_id, body.session_code, body.jurisdiction
    )

    # Idempotent insert — repeated track of the same bill is a no-op.
    stmt = (
        pg_insert(TrackedBill)
        .values(user_id=user.id, bill_id=bill.id, tag=body.tag)
        .on_conflict_do_nothing(index_elements=["user_id", "bill_id"])
    )
    await db.execute(stmt)

    # The database trigger baselines every new watch, including direct SQL.
    await db.commit()
    background_tasks.add_task(cal_push.sync_clerk_user_if_enabled, user.clerk_user_id)

    result = await db.execute(
        select(TrackedBill.created_at, TrackedBill.tag).where(
            TrackedBill.user_id == user.id, TrackedBill.bill_id == bill.id
        )
    )
    row = result.first()
    tracked_at = row.created_at
    tag = row.tag

    return TrackedBillOut(
        bill_id=bill.bill_id,
        title=bill.title,
        last_action_date=bill.last_action_date,
        status=bill.status,
        disposition=bill.disposition,
        session_code=session.code,
        jurisdiction=session.jurisdiction,
        tracked_at=tracked_at,
        tag=tag,
    )


class RetagIn(BaseModel):
    tag: Literal["for", "against", "monitor"]


@router.patch(
    "/me/tracked-bills/{bill_id}",
    response_model=TrackedBillOut,
)
async def retag_bill(
    bill_id: str,
    body: RetagIn,
    db: DbSession,
    user: CurrentUser,
    session_code: str | None = None,
    jurisdiction: str | None = None,
) -> TrackedBillOut:
    bill, session = await _resolve_bill_uuid(db, bill_id, session_code, jurisdiction)
    result = await db.execute(
        text(
            """
            UPDATE tracked_bills SET tag = :tag
            WHERE user_id = :uid AND bill_id = :bid
            RETURNING created_at
            """
        ),
        {"tag": body.tag, "uid": user.id, "bid": bill.id},
    )
    row = result.first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Not tracking {bill_id}",
        )
    await db.commit()
    return TrackedBillOut(
        bill_id=bill.bill_id,
        title=bill.title,
        last_action_date=bill.last_action_date,
        status=bill.status,
        disposition=bill.disposition,
        session_code=session.code,
        jurisdiction=session.jurisdiction,
        tracked_at=row.created_at,
        tag=body.tag,
    )


@router.delete(
    "/me/tracked-bills/{bill_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def untrack_bill(
    bill_id: str,
    db: DbSession,
    user: CurrentUser,
    background_tasks: BackgroundTasks,
    session_code: str | None = None,
    jurisdiction: str | None = None,
) -> None:
    bill, _ = await _resolve_bill_uuid(db, bill_id, session_code, jurisdiction)
    await db.execute(
        delete(TrackedBill).where(
            TrackedBill.user_id == user.id, TrackedBill.bill_id == bill.id
        )
    )
    await db.commit()
    background_tasks.add_task(cal_push.sync_clerk_user_if_enabled, user.clerk_user_id)


# ---------------------------------------------------------------------------
# Tracked committees — parallel to tracked bills. Per the stakeholder
# panel, every wedge persona tracks committees as standing interests
# ("every time Senate Education meets, notify me") rather than
# individual meeting instances.
# ---------------------------------------------------------------------------


class TrackedCommitteeOut(BaseModel):
    committee_id: str
    arkleg_committee_id: str | None
    name: str
    chamber: str | None
    tracked_at: datetime


class TrackCommitteeIn(BaseModel):
    committee_id: str  # UUID


@router.get("/me/tracked-committees", response_model=list[TrackedCommitteeOut])
async def list_tracked_committees(
    db: DbSession,
    user: CurrentUser,
) -> list[TrackedCommitteeOut]:
    stmt = (
        select(Committee, TrackedCommittee.created_at)
        .join(TrackedCommittee, TrackedCommittee.committee_id == Committee.id)
        .where(TrackedCommittee.user_id == user.id)
        .order_by(TrackedCommittee.created_at.desc())
    )
    rows = (await db.execute(stmt)).all()
    return [
        TrackedCommitteeOut(
            committee_id=str(c.id),
            arkleg_committee_id=c.arkleg_committee_id,
            name=c.name,
            chamber=c.chamber,
            tracked_at=tracked_at,
        )
        for c, tracked_at in rows
    ]


async def _resolve_committee_uuid(
    db: AsyncSession, committee_id: str
) -> Committee:
    try:
        cid = UUID(committee_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="committee_id must be a UUID",
        ) from exc
    result = (
        await db.execute(select(Committee).where(Committee.id == cid))
    ).scalar_one_or_none()
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Committee {committee_id} not found",
        )
    return result


@router.post(
    "/me/tracked-committees",
    response_model=TrackedCommitteeOut,
    status_code=status.HTTP_201_CREATED,
)
async def track_committee(
    body: TrackCommitteeIn,
    db: DbSession,
    user: CurrentUser,
    background_tasks: BackgroundTasks,
) -> TrackedCommitteeOut:
    committee = await _resolve_committee_uuid(db, body.committee_id)
    stmt = (
        pg_insert(TrackedCommittee)
        .values(user_id=user.id, committee_id=committee.id)
        .on_conflict_do_nothing(index_elements=["user_id", "committee_id"])
    )
    await db.execute(stmt)
    await db.commit()
    background_tasks.add_task(cal_push.sync_clerk_user_if_enabled, user.clerk_user_id)

    tracked_at = (
        await db.execute(
            select(TrackedCommittee.created_at).where(
                TrackedCommittee.user_id == user.id,
                TrackedCommittee.committee_id == committee.id,
            )
        )
    ).scalar_one()

    return TrackedCommitteeOut(
        committee_id=str(committee.id),
        arkleg_committee_id=committee.arkleg_committee_id,
        name=committee.name,
        chamber=committee.chamber,
        tracked_at=tracked_at,
    )


@router.delete(
    "/me/tracked-committees/{committee_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def untrack_committee(
    committee_id: str,
    db: DbSession,
    user: CurrentUser,
    background_tasks: BackgroundTasks,
) -> None:
    committee = await _resolve_committee_uuid(db, committee_id)
    await db.execute(
        delete(TrackedCommittee).where(
            TrackedCommittee.user_id == user.id,
            TrackedCommittee.committee_id == committee.id,
        )
    )
    await db.commit()
    background_tasks.add_task(cal_push.sync_clerk_user_if_enabled, user.clerk_user_id)


# ---------------------------------------------------------------------------
# Test-alert — debug path for verifying the Resend pipeline when no
# organic triggers exist (off-session, no upcoming hearings). Renders
# and sends an email about the user's most-recently-tracked bill,
# bypassing the event outbox so it doesn't pollute alert state.
# ---------------------------------------------------------------------------


class AlertOut(BaseModel):
    id: UUID
    event_type: str
    bill_id: str | None
    title: str | None
    session_code: str | None
    # State provenance of the bill the event references (null for
    # committee-keyed events) — "MS · HB1234" disambiguation.
    jurisdiction: str | None
    committee_id: str | None
    committee_name: str | None
    committee_chamber: str | None
    payload: dict
    created_at: datetime
    dispatched_at: datetime | None
    # The meeting an agenda or document event is about, so an app can open it.
    meeting_id: str | None = None
    arkleg_meeting_id: str | None = None
    meeting_date: datetime | None = None
    # The follow group (watch list) a follow-keyed event came through.
    group_id: str | None = None
    group_label: str | None = None
    # Read on any device: created at or before the person's alerts_seen_at.
    read: bool = False


MAX_ALERTS = 200
_UUID_RE = "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"


@router.get("/me/alerts", response_model=list[AlertOut])
async def list_alerts(
    request: Request,
    db: DbSession,
    claims: Claims,
    limit: int = 50,
) -> list[AlertOut]:
    """Recent alert events for the signed-in user — newest first.
    Hides baseline-suppression rows so the activity log only shows
    real fires. Returns both bill-keyed and committee-keyed events.

    Includes the person's own follows (core follows, tenant_key
    `user:<clerk id>`): an app that writes follows through /api/follows
    gets its alerts here. A follow group whose alert setting is Off, or
    narrowed to stages, shows only what that setting lets through, the
    same rule the notifier applies at send time.

    Guest replies on reviews sent by the caller or their active workspace
    appear alongside watch alerts.

    Also includes the active organization's watch-list alerts (tenant_key
    `org:<id>`). The organization comes only from the verified session
    token, which carries an organization only for its members; a member
    walled off by `org_restricted_users` has it dropped (get_clerk_claims),
    so they see their own alerts and nothing of the organization. Switching
    organizations switches the org alerts with the token. Read state is the
    person's own `alerts_seen_at`, for org alerts as for their own.

    Two kinds follow the person's alert policy in the active workspace rather
    than a follow. "A teammate added a bill to a watch list" is the person's
    own row; it shows only inside the organization it came from, for a list
    they may still read, and not when they turned that alert off in-app.
    "Every new bill filed" shows only to someone who turned it on in-app.
    """
    limit = max(1, min(limit, MAX_ALERTS))
    user = await request_user(request, db, claims["sub"])
    tenant_keys = [f"user:{user.clerk_user_id}"]
    org = active_org_id(claims)
    if org:
        tenant_keys.append(f"org:{org}")
    workspace = f"org:{org}" if org else None
    policy = resolve_alert_policy(
        await load_org_policy(db, workspace),
        member_doc(
            await load_member_row(db, user.id, workspace), user.email_event_cadences, workspace
        ),
        None,
    )
    watchlist_adds_on = policy.cell("watchlist_additions", "in_app").cadence != OFF
    feed_keys = list(tenant_keys)
    if policy.cell("new_bills", "in_app").cadence != OFF:
        feed_keys.append(NEW_BILLS_TENANT_KEY)
    rows = (
        await db.execute(
            text(
                f"""
                SELECT
                    e.id,
                    e.event_type,
                    e.payload,
                    e.created_at,
                    e.dispatched_at,
                    e.tenant_key,
                    e.subscription_item_id,
                    e.bill_id AS bill_uuid,
                    b.bill_id AS bill_number,
                    b.title,
                    s.code AS session_code,
                    s.jurisdiction,
                    c.id AS committee_uuid,
                    c.name AS committee_name,
                    c.chamber AS committee_chamber,
                    sm.id AS meeting_uuid,
                    sm.arkleg_meeting_id,
                    sm.meeting_date,
                    ws.watchlist_id AS group_id,
                    coalesce(wg.label, ws.watchlist_label) AS group_label
                FROM alert_events e
                LEFT JOIN bills b ON b.id = e.bill_id
                LEFT JOIN sessions s ON s.id = b.session_id
                LEFT JOIN committees c ON c.id = e.committee_id
                LEFT JOIN scheduled_meetings sm ON sm.id = (
                    CASE
                        WHEN coalesce(e.payload->>'meeting_id', e.payload->>'scheduled_meeting_id') ~ '{_UUID_RE}'
                        THEN coalesce(e.payload->>'meeting_id', e.payload->>'scheduled_meeting_id')::uuid
                    END
                )
                LEFT JOIN tenant_watch_subscriptions ws ON ws.id = e.subscription_item_id
                LEFT JOIN tenant_watch_groups wg
                  ON wg.tenant_key = ws.tenant_key AND wg.watchlist_id = ws.watchlist_id
                WHERE (e.user_id = :uid OR e.tenant_key = ANY(:tks))
                  AND coalesce(e.payload->>'baseline', 'false') != 'true'
                  AND (e.bill_id IS NULL OR NOT bill_is_hidden(e.bill_id))
                  -- Defense in depth against ArkLeg sentinel meetings
                  -- (e.g. 2030-12-25 placeholder). Hide events whose
                  -- payload.meeting_date is >1 year out. Other event
                  -- types have no meeting_date or use bounded windows,
                  -- so this only filters agenda-style sentinels.
                  AND (
                      e.payload->>'meeting_date' IS NULL
                      OR (e.payload->>'meeting_date')::timestamptz
                         < now() + interval '1 year'
                  )
                ORDER BY e.created_at DESC, e.id
                LIMIT :lim
                """
            ),
            # Room for rows a group's alert setting holds back.
            {"uid": user.id, "tks": feed_keys, "lim": limit * 3},
        )
    ).all()
    gate = ListAlertGate()
    seen = await _seen_at(db, user)
    # A viewer an admin scoped to some lists sees those lists' alerts only.
    visible = await visible_lists(db, await workspace_for(claims)) if org else None
    out: list[AlertOut] = []
    for r in rows:
        if visible is not None and r.tenant_key == f"org:{org}" and not allows(visible, r.group_id):
            continue
        group_id, group_label = r.group_id, r.group_label
        if r.event_type == "watchlist_bill_added":
            added = r.payload if isinstance(r.payload, dict) else {}
            if not watchlist_adds_on or workspace is None or added.get("workspace") != workspace:
                continue
            if visible is not None and not allows(visible, added.get("list_id")):
                continue
            group_id, group_label = added.get("list_id"), added.get("list_name")
        if r.tenant_key and r.subscription_item_id is not None:
            gate_row = types.SimpleNamespace(
                tenant_key=r.tenant_key,
                subscription_item_id=r.subscription_item_id,
                bill_id=r.bill_uuid,
                event_type=r.event_type,
                payload=r.payload,
            )
            if not await gate.allows(db, gate_row):
                continue
        out.append(
            AlertOut(
                id=r.id,
                event_type=r.event_type,
                bill_id=r.bill_number,
                title=r.title,
                session_code=r.session_code,
                jurisdiction=r.jurisdiction,
                committee_id=str(r.committee_uuid) if r.committee_uuid else None,
                committee_name=r.committee_name,
                committee_chamber=r.committee_chamber,
                payload=r.payload,
                created_at=r.created_at,
                dispatched_at=r.dispatched_at,
                meeting_id=str(r.meeting_uuid) if r.meeting_uuid else None,
                arkleg_meeting_id=r.arkleg_meeting_id,
                meeting_date=r.meeting_date,
                group_id=group_id,
                group_label=group_label,
            )
        )
        if len(out) >= limit:
            break
    comments = await list_comment_alerts(
        db, tenant_keys, limit, sender_id=user.id,
        allowed_bills=None if visible is None else await bills_on_lists(db, f"org:{org}", visible),
    )
    out.extend(AlertOut(**comment) for comment in comments)
    out.sort(key=lambda alert: alert.created_at, reverse=True)
    page = out[:limit]
    for alert in page:
        alert.read = seen is not None and alert.created_at <= seen
    return page


class AlertsSeenIn(BaseModel):
    # Everything created at or before this instant reads as read. Omitted
    # means now. Never moves backward, and never past now.
    at: datetime | None = None


class AlertsSeenOut(BaseModel):
    seen_at: datetime | None


async def _seen_at(db: AsyncSession, user: User) -> datetime | None:
    return (
        await db.execute(text("SELECT alerts_seen_at FROM users WHERE id = :uid"), {"uid": user.id})
    ).scalar_one_or_none()


@router.get("/me/alerts/seen", response_model=AlertsSeenOut)
async def get_alerts_seen(db: DbSession, user: CurrentUser) -> AlertsSeenOut:
    return AlertsSeenOut(seen_at=await _seen_at(db, user))


@router.post("/me/alerts/seen", response_model=AlertsSeenOut)
async def mark_alerts_seen(
    body: AlertsSeenIn,
    db: DbSession,
    user: CurrentUser,
) -> AlertsSeenOut:
    """Mark the inbox read up to an instant, for every device."""
    now = (await db.execute(text("SELECT now()"))).scalar_one()
    at = body.at or now
    if at.tzinfo is None:
        raise HTTPException(status_code=422, detail="at needs a time zone")
    at = min(at, now)
    seen = (
        await db.execute(
            text(
                "UPDATE users SET alerts_seen_at = GREATEST(coalesce(alerts_seen_at, :at), :at) "
                "WHERE id = :uid RETURNING alerts_seen_at"
            ),
            {"uid": user.id, "at": at},
        )
    ).scalar_one_or_none()
    await db.commit()
    return AlertsSeenOut(seen_at=seen)


# ---------------------------------------------------------------------------
# Evening digest preference (org_digest_prefs): one row per reader per
# workspace. The workspace is the session's active organization, else the
# person's own account, so a restricted member (organization dropped by
# get_clerk_claims) can only set their personal one. Any role may set their
# own digest; it changes nothing anyone else sees. org_mail sends it.
# ---------------------------------------------------------------------------

DIGEST_HOUR_MIN = 15
DIGEST_HOUR_MAX = 22
DIGEST_HOUR_DEFAULT = 18


class DigestIn(BaseModel):
    enabled: bool
    # Central hour at or after which the day's digest may go out. Omitted
    # keeps the saved hour (or the default for a first save).
    hour: int | None = Field(default=None, ge=DIGEST_HOUR_MIN, le=DIGEST_HOUR_MAX)


class DigestOut(BaseModel):
    workspace: str
    enabled: bool
    hour: int
    updated_at: datetime | None = None


EMAIL_PLAN_MESSAGE = "Email alerts are part of Pro. Upgrade to turn them on."


async def require_email_plan(clerk_user_id: str | None, claims: dict | None) -> None:
    """403 feature_not_entitled unless the plan includes email alerts (alerts_email).

    The session's organization decides when there is one, else the person's
    own plan. Only routes that turn email on or send it call this; turning
    email off is open on every plan.
    """
    org = active_org_id(claims) if claims else None
    user_id = (claims or {}).get("sub") or clerk_user_id
    if not await has_feature(org, user_id, "alerts_email"):
        raise not_entitled("alerts_email", EMAIL_PLAN_MESSAGE)


def _digest_workspace(claims: dict) -> str:
    org = active_org_id(claims)
    return f"org:{org}" if org else f"user:{claims['sub']}"


@router.get("/me/digest", response_model=DigestOut)
async def get_digest(db: DbSession, claims: Claims) -> DigestOut:
    tk = _digest_workspace(claims)
    row = (
        await db.execute(
            text(
                "SELECT enabled, hour, updated_at FROM org_digest_prefs "
                "WHERE tenant_key = :tk AND clerk_user_id = :sub"
            ),
            {"tk": tk, "sub": claims["sub"]},
        )
    ).first()
    if row is None:
        return DigestOut(workspace=tk, enabled=False, hour=DIGEST_HOUR_DEFAULT)
    return DigestOut(workspace=tk, enabled=row.enabled, hour=row.hour, updated_at=row.updated_at)


@router.put("/me/digest", response_model=DigestOut)
async def put_digest(body: DigestIn, db: DbSession, claims: Claims) -> DigestOut:
    if body.enabled:
        await require_email_plan(claims["sub"], claims)
    tk = _digest_workspace(claims)
    row = (
        await db.execute(
            text(
                """
                INSERT INTO org_digest_prefs (tenant_key, clerk_user_id, enabled, hour, updated_at)
                VALUES (:tk, :sub, :enabled, coalesce(CAST(:hour AS smallint), :default_hour), now())
                ON CONFLICT (tenant_key, clerk_user_id) DO UPDATE SET
                    enabled = EXCLUDED.enabled,
                    hour = coalesce(CAST(:hour AS smallint), org_digest_prefs.hour),
                    updated_at = now()
                RETURNING enabled, hour, updated_at
                """
            ),
            {
                "tk": tk,
                "sub": claims["sub"],
                "enabled": body.enabled,
                "hour": body.hour,
                "default_hour": DIGEST_HOUR_DEFAULT,
            },
        )
    ).one()
    await db.commit()
    return DigestOut(workspace=tk, enabled=row.enabled, hour=row.hour, updated_at=row.updated_at)


class TestAlertOut(BaseModel):
    sent: bool
    to: str | None
    bill_id: str | None
    detail: str


TEST_ALERT_WINDOW_S = 300.0
TEST_ALERT_PER_USER = 5


@router.post("/me/test-alert", response_model=TestAlertOut)
async def send_test_alert(
    db: DbSession,
    user: CurrentUser,
    claims: OptionalClaims,
) -> TestAlertOut:
    from ..config import get_settings
    from ..workers.notifier import _render_email, _send_alert_email, is_suppressed

    await require_email_plan(user.clerk_user_id, claims)
    rate_limits.hit(
        ("test_alert", str(user.id)),
        TEST_ALERT_WINDOW_S,
        TEST_ALERT_PER_USER,
        message="Too many test alerts. Try again in a few minutes.",
    )

    if not user.email:
        return TestAlertOut(
            sent=False, to=None, bill_id=None,
            detail="user has no email on file",
        )

    # A test send is still a send. If this address has unsubscribed, this
    # endpoint must not become the escape hatch around it.
    if await is_suppressed(db, user.email):
        return TestAlertOut(
            sent=False, to=user.email, bill_id=None,
            detail="this address has unsubscribed from email",
        )

    row = (
        await db.execute(
            text(
                """
                SELECT
                    b.bill_id AS bill_number,
                    b.chamber,
                    b.title,
                    b.status,
                    b.last_action_date,
                    b.disposition,
                    s.code AS session_code
                FROM tracked_bills tb
                JOIN bills b ON b.id = tb.bill_id
                JOIN sessions s ON s.id = b.session_id
                WHERE tb.user_id = :uid AND NOT bill_is_hidden(b.id)
                ORDER BY tb.created_at DESC
                LIMIT 1
                """
            ),
            {"uid": user.id},
        )
    ).first()

    if row is None:
        return TestAlertOut(
            sent=False, to=user.email, bill_id=None,
            detail="track at least one bill first",
        )

    fake_event = type(
        "E",
        (),
        {
            "event_type": "status_changed",
            "payload": {
                "new_disposition": row.disposition,
                "status": row.status,
                "last_action_date": row.last_action_date.isoformat()
                if row.last_action_date
                else None,
            },
            "bill_number": row.bill_number,
            "chamber": row.chamber,
            "title": row.title,
            "status": row.status,
            "last_action_date": row.last_action_date,
            "session_code": row.session_code,
        },
    )

    settings = get_settings()
    if not settings.resend_api_key:
        return TestAlertOut(
            sent=False, to=user.email, bill_id=row.bill_number,
            detail="RESEND_API_KEY unset on the API server",
        )
    # Same compliance gate as the notifier: the footer's unsubscribe link is
    # only real if we can sign it, so with no key we do not send.
    if not settings.email_link_secret:
        return TestAlertOut(
            sent=False, to=user.email, bill_id=row.bill_number,
            detail="EMAIL_LINK_SECRET unset on the API server",
        )

    # Rendered AFTER the key checks: the renderer signs the footer links, so it
    # cannot run without a key.
    subject, html_body, text_body = _render_email(fake_event, user.email)
    subject = "[TEST] " + subject

    ok = await _send_alert_email(
        settings, user.email, subject, html_body, text_body
    )
    return TestAlertOut(
        sent=ok,
        to=user.email,
        bill_id=row.bill_number,
        detail="sent" if ok else "Resend rejected — check Railway logs",
    )


class PreferencesOut(BaseModel):
    email_enabled: bool
    # The live model: `{event_type: off | immediate | daily | weekly}`, one
    # cadence per alert type (Tal's decision D17d). A missing key means `off`,
    # and `off` IS the opt-out, so this one field answers both "do you want
    # this type" and "how loudly". `immediate` types mail per event;
    # `daily`/`weekly` types are withheld and drained into one digest once that
    # bucket's window elapses. None of it affects mail sent on an
    # organization's own cadence — that timing belongs to the tenant.
    email_event_cadences: dict[str, str]
    # DERIVED from the map above, for clients written against the older shape.
    # Lossy: a map with two different cadences cannot be one scalar, so this
    # reports the most common one. Read `email_event_cadences` instead.
    email_cadence: EmailCadence
    # DERIVED: every type that is not `off`. Exact, unlike the scalar above,
    # but no longer carries NULL — an explicit map has no "all types" state.
    email_event_types: list[str]
    # "I am Rep./Sen. ___": the legislator this account belongs to, or null.
    # Drives "Your committee" in the reader's calendar.
    legislator_id: UUID | None = None


class PreferencesIn(BaseModel):
    """Every field optional so a partial PATCH leaves the others alone.

    Omitted (absent from the request body) and explicit null are different:
    omitted means "don't touch", while an explicit `email_event_types: null`
    turns every type back on. `model_fields_set` is what distinguishes them.

    `email_event_cadences` is the field to write. The other two are the older
    scalar pair, kept working because the StateGov app and the mobile client
    both send them and neither ships in lockstep with this service. They are
    translated into the map on the way in:

    - `email_cadence` alone re-times every type that is currently ON, and
      leaves which types are on alone.
    - `email_event_types` alone chooses which types are on, at the cadence
      currently in use; null turns every type on.

    Sending `email_event_cadences` together with either legacy field is a 422
    rather than a guess. They can express contradictory things, and silently
    picking a winner is how someone's alerts get quietly rewritten.

    `legislator_id` follows the same omitted/null split: omitted leaves it
    alone, explicit null clears it, and an id that names no legislator is a
    422 with detail code `unknown_legislator`.
    """

    email_enabled: bool | None = None
    email_event_cadences: dict[str, str] | None = None
    email_cadence: EmailCadence | None = None
    email_event_types: list[str] | None = None
    legislator_id: UUID | None = None


def _preferences_out(user: User) -> PreferencesOut:
    cadence, types = cadences_to_legacy(user.email_event_cadences or {})
    return PreferencesOut(
        email_enabled=user.email_enabled,
        email_event_cadences=user.email_event_cadences or {},
        email_cadence=cadence,
        email_event_types=types,
        legislator_id=user.legislator_id,
    )


@router.get("/me/preferences", response_model=PreferencesOut)
async def get_preferences(user: CurrentUser) -> PreferencesOut:
    """Account-level notification preferences for the signed-in user."""
    return _preferences_out(user)


@router.patch("/me/preferences", response_model=PreferencesOut)
async def update_preferences(
    body: PreferencesIn,
    db: DbSession,
    user: CurrentUser,
    claims: OptionalClaims,
    background_tasks: BackgroundTasks,
) -> PreferencesOut:
    """Set the account email opt-in and the per-type cadence map.

    Tracked-bill alerts always appear in-app; email_enabled only governs
    whether they're ALSO emailed (default ON with the Daily Brief cadence map).
    Turning it on still won't replay history — the notifier's recency floor
    only emails recent events.

    Cadence is chosen per alert type: each type is `off`, `immediate` (mails
    per event), `daily` or `weekly` (withheld and delivered as one digest once
    that type's window has elapsed). A type absent from the map is `off`.
    None of this changes mail sent on an organization's own cadence, except
    that a type set to `off` drops this user from that organization's fan-out
    for that type — exactly as the old allowlist did.

    This is also a shim over the unified alert policy (api/alert_policy.py):
    every alert row whose cadence changes here is mirrored onto the `email`
    channel of the caller's policy, and a change to a row the organization
    (or an admin, for this member) has locked is refused whole with
    403 `rule_locked_by_org` before anything is written.
    """
    fields = body.model_fields_set
    # Explicit null is only meaningful for the allowlist (it turns every type
    # back on). On the others it would be a silent no-op the caller reads as
    # success, so say so instead.
    nulled = [
        f
        for f in ("email_enabled", "email_cadence", "email_event_cadences")
        if f in fields and getattr(body, f) is None
    ]
    if nulled:
        raise HTTPException(
            status_code=422,
            detail=f"null not allowed for: {', '.join(sorted(nulled))}",
        )
    legacy_sent = sorted(
        f for f in ("email_cadence", "email_event_types") if f in fields
    )
    if "email_event_cadences" in fields and legacy_sent:
        raise HTTPException(
            status_code=422,
            detail=(
                "email_event_cadences cannot be combined with "
                f"{', '.join(legacy_sent)} — they can contradict each other. "
                "Send the map alone."
            ),
        )
    new_cadences: dict[str, str] | None = None
    if "email_event_cadences" in fields:
        try:
            # Validated, not trusted: an unknown KEY would let a preference
            # turn on the clerk firehose the notifier excludes on purpose, and
            # an unknown VALUE is read by the notifier's SQL CASE branches as
            # zero hours — "always due" — which silently converts a weekly
            # subscriber to per-poll mail. Keys set to `off` are dropped,
            # because a missing key already reads as off.
            new_cadences = validate_event_cadences(body.email_event_cadences)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        # The legacy scalar pair, translated into the map. Read the CURRENT
        # map first so each field only changes what it used to change: cadence
        # re-times the types that are on, and the type list re-chooses which
        # are on at the cadence already in use.
        current = dict(user.email_event_cadences or {})
        cadence, types = cadences_to_legacy(current)
        if "email_cadence" in fields:
            cadence = body.email_cadence
        if "email_event_types" in fields:
            if body.email_event_types is None:
                # The old NULL: every emailable type.
                types = None
            else:
                unknown = [
                    t
                    for t in body.email_event_types
                    if t not in SUBSCRIBABLE_EVENT_TYPES
                ]
                if unknown:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "unknown event type(s): "
                            f"{', '.join(sorted(set(unknown)))}"
                        ),
                    )
                types = sorted(set(body.email_event_types))
        if legacy_sent:
            new_cadences = legacy_to_cadences(cadence, types)
    if new_cadences is not None:
        # A client that predates the policy-routed types (every bill filed, a
        # bill added to a watch list) rewrites the whole map without them.
        # That is not turning them off: keep what is stored unless the request
        # named the type itself.
        named = set(body.email_event_cadences or {}) | set(body.email_event_types or [])
        for event_type in POLICY_ROUTED_EVENT_TYPES:
            stored = (user.email_event_cadences or {}).get(event_type)
            if event_type not in named and stored and stored != "off":
                new_cadences[event_type] = stored
    # Turning email on, or turning a type on (or onto a new cadence), needs a
    # plan with email alerts. Turning things off, and every other field, never does.
    widened = new_cadences is not None and any(
        cadence != "off" and (user.email_event_cadences or {}).get(key) != cadence
        for key, cadence in new_cadences.items()
    )
    if widened or (body.email_enabled is True and not user.email_enabled):
        await require_email_plan(user.clerk_user_id, claims)
    if new_cadences is not None:
        # Refuse a locked row before anything is written, then mirror the rows
        # that changed into the unified policy (personal, plus the session's
        # organization when there is one).
        org = active_org_id(claims) if claims else None
        tenant_keys: list[str | None] = [None] + ([f"org:{org}"] if org else [])
        await sync_legacy_email_change(
            db, user, user.email_event_cadences, new_cadences, tenant_keys
        )
    if "email_enabled" in fields:
        user.email_enabled = body.email_enabled
        # Keep the two opt-out stores in agreement. `email_suppressions` is
        # address-keyed and is what the send gates actually consult, so an
        # account that turns email back on here without clearing its
        # suppression would sit permanently in a state where the API reports
        # email is on and no email ever arrives.
        #
        # Turning it ON clears the suppression: this is the same human,
        # authenticated, explicitly asking for mail, which is consent by any
        # reading.
        #
        # Turning it OFF deliberately does NOT write a suppression row. That
        # direction is not a lie. The account flag already stops this user's
        # own alerts and `GET /me/preferences` reports it accurately, and
        # writing one would newly silence a tenant notify list that happens to
        # carry the same address, which is a behaviour change this story has no
        # business making.
        if body.email_enabled and user.email:
            await db.execute(
                text("DELETE FROM email_suppressions WHERE lower(email) = lower(:e)"),
                {"e": user.email},
            )
    if new_cadences is not None:
        user.email_event_cadences = new_cadences
    if "legislator_id" in fields:
        if body.legislator_id is not None:
            found = (
                await db.execute(
                    select(Legislator.id).where(Legislator.id == body.legislator_id)
                )
            ).scalar_one_or_none()
            if found is None:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "unknown_legislator",
                        "message": "No legislator has that id.",
                    },
                )
        user.legislator_id = body.legislator_id
    await db.commit()
    await db.refresh(user)
    if "legislator_id" in fields:
        background_tasks.add_task(cal_push.sync_clerk_user_if_enabled, user.clerk_user_id)
    return _preferences_out(user)
