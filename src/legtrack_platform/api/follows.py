"""Core follows: the one write path for follows and alert settings (D22).

D22 as amended 2026-10-26 (specs/legacy-app-retirement-blockers.md section 1):
follows and alert settings are core state. Every family app writes them here,
signed in through Clerk (D20), and the notifier reads them from the same
tables it always has. Nothing else an app sends is accepted: these routes
write only `tenant_watch_subscriptions`, `tenant_watch_settings`, the
baseline rows in `alert_events` that keep a follow from replaying history,
and the `watchlist_bill_added` alert rows that tell an organization's other
members a bill was put on a shared list (workers/watchlist_additions.py).
They never write a canonical legislative fact.

Owners. A follow belongs to one owner, stored as the `tenant_key`:

- `user:<clerk user id>` for a person's own follows (scope=user).
- `org:<clerk org id>` for a firm's shared follows (scope=org). The org is
  always the token's ACTIVE organization, so a member can only write the org
  they are signed in as.

Groups. An owner's follows sit in named groups (`watchlist_id` +
`watchlist_label`): a Floor client, a carried legacy watchlist. An app replaces
one group at a time, which keeps a write small and keeps two groups edited on
two devices from clobbering each other.

Item ids are deterministic (uuid5 of owner, group and the followed thing), so
re-saving an unchanged group keeps every row, its `created_at`, and so its
place in the emitters' no-backfill gate. A new follow starts alerting from the
moment it is saved; it never replays history.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import null, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .. import calendar_push as cal_push
from .. import delete_guard, entitlements, lead_provisioning, org_audit, watch_terms
from ..auth import active_org_id, get_clerk_claims, user_for_clerk_id
from ..config import get_settings
from ..db import get_session
from ..models import (
    Bill,
    Committee,
    EmailCadence,
    ScheduledMeeting,
    Session,
    TenantWatchGroup,
    TenantWatchGroupAlerts,
    TenantWatchSettings,
    TenantWatchSubscription,
)
from ..org_ai_settings import connector_denial
from ..org_roles import clerk_org_members, require_org_role, workspace_for
from ..visibility import all_hidden_refs
from ..watch_list_scope import allows, lock_owner_groups, require_assignment, visible_lists
from ..workers import watchlist_additions
from ..workers.list_alerts import STAGES, clean_names
from ..workers.notifier import SUBSCRIBABLE_EVENT_TYPES
from ._jurisdiction import resolve_jurisdiction
from .tenant_changes import FeedAuth

logger = logging.getLogger(__name__)

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]
Scope = Literal["user", "org"]

router = APIRouter(tags=["follows"])

# Fixed namespace for item ids. Never change it: every stored follow's id is
# derived from it, and a new namespace would read as "every follow is new".
FOLLOW_ID_NAMESPACE = uuid.UUID("5d7c1f0e-6a43-4b8e-9a51-0c2f6b9d4e17")

USER_PREFIX = "user:"
ORG_PREFIX = "org:"

MAX_ITEMS_PER_GROUP = 500
MAX_GROUPS_PER_OWNER = 200
MAX_TERMS_PER_TOPIC = 20
MAX_GOALS = 8
MAX_GOAL_LENGTH = 280
MAX_DISMISSED = 500
MAX_MUTED_TERMS = 50
MAX_APP_STATE_BYTES = 64_000
_GROUP_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")
_ORG_OWNER = re.compile(r"^org:org_[A-Za-z0-9]{1,100}$")


def follow_item_id(owner_key: str, group_id: str, natural_key: str) -> uuid.UUID:
    return uuid.uuid5(FOLLOW_ID_NAMESPACE, f"{owner_key}|{group_id}|{natural_key}")


def owner_for(claims: dict, scope: Scope) -> str:
    """The tenant_key a caller may write for this scope."""
    if scope == "user":
        return USER_PREFIX + claims["sub"]
    org = active_org_id(claims)
    if not org:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="scope=org needs an active organization on the session",
        )
    return ORG_PREFIX + org


def _check_group_id(group_id: str) -> None:
    if not _GROUP_ID.match(group_id):
        raise HTTPException(status_code=400, detail="invalid group id")


# ---------------------------------------------------------------------------
# Shared write helpers (also used by scripts/carry_over_legacy_follows.py)
# ---------------------------------------------------------------------------


async def insert_bill_baseline(
    db: AsyncSession, tenant_key: str, item_id: uuid.UUID, bill_id: uuid.UUID
) -> None:
    """Suppress the bill's CURRENT terminal disposition for a new follow.

    Mirror of the tenant watch PUT and track_bill in api/me.py: a follow
    added on an already-dead or enacted bill must not fire status_changed as
    news. Pending bills get no baseline; their next real transition fires.
    """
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
        {"tk": tenant_key, "sid": item_id, "bid": bill_id},
    )


async def insert_version_baselines(
    db: AsyncSession, tenant_key: str, item_id: uuid.UUID, bill_id: uuid.UUID
) -> None:
    """Mark every text already on file for the bill as seen by this follow.

    The version emitter's tenant gate only skips texts filed before the
    follow's `created_at` date, so a text with no filed date, or one filed
    today, would fire for a brand-new follow. A promoted list is not new to
    its owner, so its follows get the same baseline rows a personal watch
    gets (payload.baseline = true, already dispatched), keyed on the
    emitter's own dedupe key.
    """
    await db.execute(
        text(
            """
            INSERT INTO alert_events
                (tenant_key, subscription_item_id, bill_id, event_type, payload, dispatched_at)
            SELECT
                :tk, :sid, v.bill_id, 'version_added',
                jsonb_build_object(
                    'doc_id', v.doc_id,
                    'version_label', v.version_label,
                    'pdf_url', v.pdf_url,
                    'filed_date', v.filed_date,
                    'baseline', true
                ),
                now()
            FROM bill_versions v
            WHERE v.bill_id = :bid
              AND NOT EXISTS (
                  SELECT 1 FROM alert_events e
                  WHERE e.user_id IS NULL
                    AND e.subscription_item_id = :sid
                    AND e.bill_id = v.bill_id
                    AND e.event_type = 'version_added'
                    AND COALESCE(e.payload->>'doc_id', e.payload->>'version_label')
                        = COALESCE(v.doc_id::text, v.version_label)
              )
            """
        ),
        {"tk": tenant_key, "sid": item_id, "bid": bill_id},
    )


async def upsert_follow(db: AsyncSession, values: dict) -> None:
    """Insert or refresh one follow row, never resetting `created_at`."""
    row = dict(values)
    # SQL NULL, not JSON null: the JSONB columns' checks only admit an array.
    for k in ("topic_terms", "exclude_terms"):
        if row.get(k) is None:
            row[k] = null()
    ins = pg_insert(TenantWatchSubscription).values(**row, updated_at=text("now()"))
    await db.execute(
        ins.on_conflict_do_update(
            index_elements=["id"],
            set_={
                k: ins.excluded[k]
                for k in (
                    "watchlist_id",
                    "watchlist_label",
                    "item_type",
                    "jurisdiction",
                    "label",
                    "bill_id",
                    "committee_id",
                    "scheduled_meeting_id",
                    "topic_terms",
                    "exclude_terms",
                    "legislator_ref",
                    "updated_at",
                )
            },
        )
    )
    if values.get("bill_id") is not None:
        await insert_bill_baseline(db, values["tenant_key"], values["id"], values["bill_id"])


# ---------------------------------------------------------------------------
# Resolution: app refs to substrate rows. Read-only.
# ---------------------------------------------------------------------------


class FollowIn(BaseModel):
    type: Literal["bill", "committee", "hearing", "topic", "legislator"]
    label: str | None = Field(default=None, max_length=300)
    jurisdiction: str = "AR"
    # bill: the measure number ("HB1001"); latest session unless session_code.
    bill: str | None = Field(default=None, max_length=32)
    session_code: str | None = Field(default=None, max_length=16)
    # committee: the substrate committee uuid.
    committee_id: uuid.UUID | None = None
    # hearing: the substrate meeting uuid or the ArkLeg numeric meeting id.
    meeting_id: str | None = Field(default=None, max_length=64)
    # topic: match terms. Omitted keeps the stored terms of the same topic,
    # or starts from the label, so an app that only knows a topic's label
    # can re-save it without flattening a multi-term list.
    terms: list[str] | None = None
    exclude_terms: list[str] | None = None
    # legislator: the app's member slug. Stored, read by no detector yet.
    legislator: str | None = Field(default=None, max_length=120)


def _clean_terms(raw: list[str] | None) -> list[str]:
    out: list[str] = []
    for t in raw or []:
        if isinstance(t, str) and t.strip() and t.strip().lower() not in out:
            out.append(t.strip().lower())
    return out[:MAX_TERMS_PER_TOPIC]


async def resolve_bill(
    db: AsyncSession, measure: str, juris: str, session_code: str | None
) -> uuid.UUID | None:
    measure = re.sub(r"\s+", "", measure).upper()
    stmt = (
        select(Bill.id)
        .join(Session, Bill.session_id == Session.id)
        .where(Bill.bill_id == measure, Session.jurisdiction == juris)
    )
    if session_code:
        stmt = stmt.where(Session.code == session_code)
    else:
        stmt = stmt.order_by(Session.year.desc(), Session.code.desc())
    return (await db.execute(stmt.limit(1))).scalar_one_or_none()


async def resolve_meeting(db: AsyncSession, ref: str, juris: str) -> uuid.UUID | None:
    try:
        cond = ScheduledMeeting.id == uuid.UUID(ref)
    except ValueError:
        cond = ScheduledMeeting.arkleg_meeting_id == ref
    return (
        await db.execute(
            select(ScheduledMeeting.id)
            .where(cond, ScheduledMeeting.jurisdiction == juris)
            .limit(1)
        )
    ).scalar_one_or_none()


async def _resolve_item(
    db: AsyncSession, owner: str, group_id: str, item: FollowIn
) -> tuple[dict | None, str]:
    """Row values for one follow, or (None, reason) when it can't resolve."""
    juris = resolve_jurisdiction(item.jurisdiction) or "AR"
    values: dict = {
        "tenant_key": owner,
        "watchlist_id": group_id,
        "item_type": item.type,
        "jurisdiction": juris,
        "label": (item.label or "").strip() or None,
        "bill_id": None,
        "committee_id": None,
        "scheduled_meeting_id": None,
        "topic_terms": None,
        "exclude_terms": None,
        "legislator_ref": None,
    }
    if item.type == "bill":
        if not item.bill:
            return None, "bill: missing measure"
        bid = await resolve_bill(db, item.bill, juris, item.session_code)
        if bid is None:
            return None, f"bill/{item.bill}"
        values["bill_id"] = bid
        natural = f"bill|{bid}"
    elif item.type == "committee":
        if item.committee_id is None:
            return None, "committee: missing id"
        found = (
            await db.execute(select(Committee.id).where(Committee.id == item.committee_id))
        ).scalar_one_or_none()
        if found is None:
            return None, f"committee/{item.committee_id}"
        values["committee_id"] = found
        natural = f"committee|{found}"
    elif item.type == "hearing":
        if not item.meeting_id:
            return None, "hearing: missing id"
        mid = await resolve_meeting(db, item.meeting_id, juris)
        if mid is None:
            return None, f"hearing/{item.meeting_id}"
        values["scheduled_meeting_id"] = mid
        natural = f"hearing|{mid}"
    elif item.type == "topic":
        key = (values["label"] or " ".join(_clean_terms(item.terms))).lower()
        if not key:
            return None, "topic: missing label"
        natural = f"topic|{key}"
        values["id"] = follow_item_id(owner, group_id, natural)
        if item.terms is not None:
            terms = _clean_terms(item.terms)
        else:
            stored = (
                await db.execute(
                    select(TenantWatchSubscription.topic_terms).where(
                        TenantWatchSubscription.id == values["id"]
                    )
                )
            ).scalar_one_or_none()
            terms = stored or _clean_terms([key])
        if not terms:
            return None, f"topic/{key}"
        values["topic_terms"] = terms
        values["exclude_terms"] = _clean_terms(item.exclude_terms) or None
    else:
        ref = (item.legislator or "").strip()
        if not ref:
            return None, "legislator: missing ref"
        values["legislator_ref"] = ref
        natural = f"legislator|{ref}"
    values["id"] = follow_item_id(owner, group_id, natural)
    return values, ""


# ---------------------------------------------------------------------------
# Recipients
# ---------------------------------------------------------------------------


async def clerk_org_member_ids(org_id: str) -> set[str] | None:
    """Current members of a Clerk org, or None when Clerk can't say."""
    settings = get_settings()
    if not settings.clerk_secret_key:
        return None
    members: set[str] = set()
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            offset = 0
            while True:
                r = await client.get(
                    f"{settings.clerk_api_url}/v1/organizations/{org_id}/memberships",
                    params={"limit": 100, "offset": offset},
                    headers={"Authorization": f"Bearer {settings.clerk_secret_key}"},
                )
                if r.status_code != 200:
                    logger.warning("clerk org members %s -> %d", org_id, r.status_code)
                    return None
                data = r.json().get("data") or []
                for m in data:
                    uid = (m.get("public_user_data") or {}).get("user_id")
                    if isinstance(uid, str) and uid:
                        members.add(uid)
                if len(data) < 100:
                    return members
                offset += 100
    except Exception:
        logger.exception("clerk org member lookup failed for %s", org_id)
        return None


async def ensure_settings(db: AsyncSession, owner: str, writer: str) -> None:
    """Make sure the owner has a settings row that routes to the right people.

    A person's own follows go to that person. A firm's follows go to the
    members already on its list plus whoever is writing, trimmed to the org's
    current members when Clerk can say who they are, so someone who left the
    firm stops getting its alerts. Nobody is added just for being a member:
    the list grows as people use the firm's follows, and email still goes out
    only to accounts that opted in (users.email_enabled).
    """
    row = (
        await db.execute(
            select(TenantWatchSettings).where(TenantWatchSettings.tenant_key == owner)
        )
    ).scalar_one_or_none()
    if owner.startswith(USER_PREFIX):
        wanted = [owner[len(USER_PREFIX):]]
    else:
        current = [
            c for c in (row.notify_clerk_user_ids if row else []) if isinstance(c, str)
        ]
        wanted = current + ([writer] if writer not in current else [])
        members = await clerk_org_member_ids(owner[len(ORG_PREFIX):])
        if members is not None:
            wanted = [c for c in wanted if c in members]
    if row is None:
        db.add(TenantWatchSettings(tenant_key=owner, notify_clerk_user_ids=wanted))
    elif list(row.notify_clerk_user_ids or []) != wanted:
        row.notify_clerk_user_ids = wanted


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


class FollowOut(BaseModel):
    id: uuid.UUID
    type: str
    label: str | None
    jurisdiction: str
    bill: str | None = None
    session_code: str | None = None
    bill_title: str | None = None
    committee_id: uuid.UUID | None = None
    committee_name: str | None = None
    meeting_id: uuid.UUID | None = None
    terms: list[str] | None = None
    exclude_terms: list[str] | None = None
    legislator: str | None = None
    created_at: datetime


class GroupAlertsOut(BaseModel):
    mode: Literal["all", "stages", "off"]
    stages: list[str]
    campuses: list[str]
    excluded: list[str]


class GroupOut(BaseModel):
    assigned: bool = False
    id: str
    label: str | None
    items: list[FollowOut]
    # This group's alert setting; null means every update (no setting saved).
    alerts: GroupAlertsOut | None = None
    # The group's own fields (tenant_watch_groups). Empty when none were saved.
    goals: list[str] = Field(default_factory=list)
    dismissed: list[str] = Field(default_factory=list)
    muted_terms: list[str] = Field(default_factory=list)
    # The app's own copy of the group, returned exactly as it was saved.
    app_state: Any | None = None
    # When the group's own fields last changed; null when it has none.
    updated_at: datetime | None = None


class FollowSettingsOut(BaseModel):
    cadence: str
    event_types: list[str] | None


class FollowsOut(BaseModel):
    session_starts: dict[str, str] = Field(default_factory=dict)
    owner: str
    groups: list[GroupOut]
    settings: FollowSettingsOut
    # Every operator-hidden bill ('2027R:SB1'). A group's app_state is returned
    # exactly as saved, so the app drops these from it when it shows the list.
    hidden_bills: list[str] = Field(default_factory=list)


def _alerts_out(row: TenantWatchGroupAlerts) -> GroupAlertsOut:
    return GroupAlertsOut(
        mode=row.mode,  # type: ignore[arg-type]
        stages=list(row.stages or []),
        campuses=list(row.campuses or []),
        excluded=list(row.excluded or []),
    )


async def _read_follows(db: AsyncSession, owner: str) -> FollowsOut:
    rows = (
        await db.execute(
            text(
                """
                SELECT s.id, s.item_type, s.label, s.jurisdiction, s.watchlist_id,
                       s.watchlist_label, s.committee_id, s.scheduled_meeting_id,
                       s.topic_terms, s.exclude_terms, s.legislator_ref, s.created_at,
                       b.bill_id AS measure, b.title AS bill_title, se.code AS session_code,
                       c.name AS committee_name
                FROM tenant_watch_subscriptions s
                LEFT JOIN bills b ON b.id = s.bill_id
                LEFT JOIN sessions se ON se.id = b.session_id
                LEFT JOIN committees c ON c.id = s.committee_id
                WHERE s.tenant_key = :tk
                  -- an operator-hidden bill (hide_bill) is not read back; its
                  -- follow stays, and a group save keeps it (put_group)
                  AND (s.bill_id IS NULL OR NOT bill_is_hidden(s.bill_id))
                ORDER BY s.watchlist_id NULLS FIRST, s.created_at, s.id
                """
            ),
            {"tk": owner},
        )
    ).all()
    groups: dict[str, GroupOut] = {}
    for r in rows:
        gid = r.watchlist_id or "default"
        g = groups.get(gid)
        if g is None:
            g = groups[gid] = GroupOut(id=gid, label=r.watchlist_label, items=[])
        elif g.label is None and r.watchlist_label:
            g.label = r.watchlist_label
        g.items.append(
            FollowOut(
                id=r.id,
                type=r.item_type,
                label=r.label,
                jurisdiction=r.jurisdiction,
                bill=r.measure,
                session_code=r.session_code,
                bill_title=r.bill_title,
                committee_id=r.committee_id,
                committee_name=r.committee_name,
                meeting_id=r.scheduled_meeting_id,
                terms=r.topic_terms,
                exclude_terms=r.exclude_terms,
                legislator=r.legislator_ref,
                created_at=r.created_at,
            )
        )
    for meta in (
        await db.execute(
            select(TenantWatchGroup)
            .where(TenantWatchGroup.tenant_key == owner)
            .order_by(TenantWatchGroup.created_at, TenantWatchGroup.watchlist_id)
        )
    ).scalars():
        g = groups.get(meta.watchlist_id)
        if g is None:
            # A group with its own fields and no follows yet (a new watch list).
            g = groups[meta.watchlist_id] = GroupOut(id=meta.watchlist_id, label=meta.label, items=[])
        elif meta.label:
            g.label = meta.label
        g.goals = list(meta.goals or [])
        g.dismissed = list(meta.dismissed or [])
        g.muted_terms = list(meta.muted_terms or [])
        g.app_state = meta.app_state
        g.updated_at = meta.updated_at
    for ga in (
        await db.execute(
            select(TenantWatchGroupAlerts).where(TenantWatchGroupAlerts.tenant_key == owner)
        )
    ).scalars():
        if ga.watchlist_id in groups:
            groups[ga.watchlist_id].alerts = _alerts_out(ga)
    st = (
        await db.execute(
            select(TenantWatchSettings).where(TenantWatchSettings.tenant_key == owner)
        )
    ).scalar_one_or_none()
    return FollowsOut(
        owner=owner,
        groups=list(groups.values()),
        hidden_bills=await all_hidden_refs(db),
        settings=FollowSettingsOut(
            cadence=st.notify_cadence if st else "immediate",
            event_types=st.notify_event_types if st else None,
        ),
    )


@router.get("/follows", response_model=FollowsOut)
async def get_follows(
    claims: Claims, db: DbSession, scope: Scope = "user"
) -> FollowsOut:
    out = await _read_follows(db, owner_for(claims, scope))
    if scope == "org":
        # A viewer an admin scoped reads only the lists granted to them.
        ws = await workspace_for(claims)
        visible = await visible_lists(db, ws)
        if visible is not None:
            out.groups = [g for g in out.groups if allows(visible, g.id)]
            for group in out.groups:
                group.assigned = ws.membership_verified and group.id in visible
    else:
        dates = await db.execute(select(Session.code, Session.start_date).where(
            Session.jurisdiction == "AR", Session.start_date.is_not(None)
        ))
        out.session_starts = {code: day.isoformat() for code, day in dates}
    return out


MAX_LABEL_IDS = 200


@router.get("/follows/labels", response_model=dict[str, str | None])
async def get_group_labels(
    _auth: FeedAuth, db: DbSession, tenant: str, ids: str
) -> dict[str, str | None] | Response:
    """Group names for a firm, for the paid MCP (feed token).

    `tenant` is either a firm's `org:<clerk org id>` owner key (an MCP
    credential issued to a Clerk org) or a carried legacy app tenant id. The
    carry-over kept each legacy watchlist id as the group id and recorded the
    new owner in `superseded_by`. Either way this answers `{group id: label}`
    for that owner's groups among `ids`, and nothing else: no follows, no
    settings. Like the change feed, the caller derives the tenant from its own
    credential. An unknown tenant and ids outside its owner are left out,
    never an error.
    """
    wanted = [i for i in (s.strip() for s in ids.split(",")) if i]
    if not wanted or len(wanted) > MAX_LABEL_IDS:
        raise HTTPException(status_code=400, detail=f"ids needs 1 to {MAX_LABEL_IDS} group ids")
    for gid in wanted:
        _check_group_id(gid)
    owner: str | None
    if _ORG_OWNER.match(tenant):
        owner = tenant
    else:
        try:
            legacy = uuid.UUID(tenant)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="tenant is an org key or a uuid") from exc
        tenant = str(legacy)
        owner = (
            await db.execute(
                select(TenantWatchSettings.superseded_by).where(
                    TenantWatchSettings.tenant_key == str(legacy),
                    TenantWatchSettings.superseded_at.is_not(None),
                )
            )
        ).scalar_one_or_none()
    denial = await connector_denial(db, owner or tenant)
    if denial is not None:
        return denial
    if owner is None:
        return {}
    rows = (
        await db.execute(
            text(
                "SELECT watchlist_id, max(watchlist_label) FROM tenant_watch_subscriptions "
                "WHERE tenant_key = :o AND watchlist_id = ANY(:ids) GROUP BY watchlist_id"
            ),
            {"o": owner, "ids": wanted},
        )
    ).all()
    return {gid: label for gid, label in rows}


class GroupIn(BaseModel):
    label: str | None = Field(default=None, max_length=200)
    items: list[FollowIn] = Field(default_factory=list)
    # The group's own fields. Absent leaves what is stored; sending any of
    # them keeps the group (and its label) even when it holds no follows.
    goals: list[str] | None = Field(default=None, max_length=MAX_GOALS)
    dismissed: list[str] | None = Field(default=None, max_length=MAX_DISMISSED)
    muted_terms: list[str] | None = Field(default=None, max_length=MAX_MUTED_TERMS)
    app_state: Any | None = None
    # Who made this change: the signed-in person ("manual", the default) or
    # the app by itself ("ai", "system", "import"). A change the app made is
    # logged under the system, never under the person whose session carried it.
    origin: Literal["manual", "suggestion", "ai", "system", "import"] = "manual"


META_FIELDS = ("goals", "dismissed", "muted_terms", "app_state")


def audit_actor(writer: str, origin: str) -> tuple[str, dict]:
    """The audit actor for a list write and the detail to add: a person's own
    change is theirs; an AI or system change is the system's, with the session
    that carried it kept apart."""
    if origin in ("ai", "system", "import"):
        return f"system:{origin}", {"origin": origin, "session_user": writer}
    return writer, ({"origin": origin} if origin != "manual" else {})


def _clean_texts(raw: list[str] | None, limit: int, max_len: int) -> list[str]:
    out: list[str] = []
    for t in raw or []:
        if not isinstance(t, str):
            continue
        v = re.sub(r"\s+", " ", t).strip()[:max_len]
        if v and v not in out:
            out.append(v)
    return out[:limit]


async def _write_group_meta(
    db: AsyncSession, owner: str, group_id: str, label: str | None, body: GroupIn, writer: str, role: str | None
) -> None:
    """Upsert the group's own fields when the app sent any, or refresh the
    label of a group that already has them. A group that never had its own
    fields (a Floor client) is left exactly as before."""
    sent = [f for f in META_FIELDS if f in body.model_fields_set]
    existing = (
        await db.execute(
            select(TenantWatchGroup).where(
                TenantWatchGroup.tenant_key == owner, TenantWatchGroup.watchlist_id == group_id
            )
        )
    ).scalar_one_or_none()
    if not sent and existing is None:
        return
    values: dict[str, Any] = {"label": label, "updated_by": writer}
    if "goals" in sent:
        values["goals"] = _clean_texts(body.goals, MAX_GOALS, MAX_GOAL_LENGTH)
    if "dismissed" in sent:
        values["dismissed"] = _clean_texts(body.dismissed, MAX_DISMISSED, 64)
    if "muted_terms" in sent:
        values["muted_terms"] = _clean_texts(body.muted_terms, MAX_MUTED_TERMS, 80)
    if "app_state" in sent:
        if len(json.dumps(body.app_state)) > MAX_APP_STATE_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"app_state holds at most {MAX_APP_STATE_BYTES} bytes",
            )
        if owner.startswith(ORG_PREFIX):
            await lead_provisioning.list_saved(
                db, owner[4:], group_id, writer, role in ("owner", "admin"),
                existing.app_state if existing else None, body.app_state,
            )
        values["app_state"] = body.app_state
    if existing is None:
        db.add(TenantWatchGroup(tenant_key=owner, watchlist_id=group_id, created_by=writer, **values))
    else:
        for k, v in values.items():
            setattr(existing, k, v)
        existing.updated_at = text("now()")  # type: ignore[assignment]


class GroupWriteOut(BaseModel):
    accepted: int
    removed: int
    # Refs that didn't resolve. Nothing is invented for them; the app keeps
    # showing what the user picked and can retry.
    unresolved: list[str]


async def _member_name(owner: str, clerk_user_id: str) -> str | None:
    """The display name of one member of the organization `owner`, or None when
    the roster cannot say (it is only ever shown, never used to decide anything)."""
    try:
        members, _known = await clerk_org_members(owner[len(ORG_PREFIX):])
    except Exception:
        logger.exception("org roster lookup failed for %s", owner)
        return None
    for m in members:
        if m.get("user_id") == clerk_user_id:
            return (m.get("name") or "").strip() or None
    return None


@router.put("/follows/groups/{group_id}", response_model=GroupWriteOut)
async def put_group(
    group_id: str,
    body: GroupIn,
    claims: Claims,
    db: DbSession,
    background_tasks: BackgroundTasks,
    scope: Scope = "user",
) -> GroupWriteOut:
    """Replace one group's follows. Rows not in the payload are removed."""
    _check_group_id(group_id)
    owner = owner_for(claims, scope)
    role = (await require_org_role(claims, "editor")).role if scope == "org" else None
    writer = claims["sub"]
    # First, because creating the writer's account row commits on its own.
    await user_for_clerk_id(db, writer)
    if len(body.items) > MAX_ITEMS_PER_GROUP:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"a group holds at most {MAX_ITEMS_PER_GROUP} follows",
        )
    await lock_owner_groups(db, owner)
    # The bills on the list before this save, so the ones it adds can be
    # announced to the list's other readers (organization lists only).
    bills_before = (
        await watchlist_additions.snapshot(db, owner, group_id) if scope == "org" else None
    )
    groups = (
        await db.execute(
            text(
                "SELECT count(*) FROM ("
                " SELECT watchlist_id FROM tenant_watch_subscriptions"
                "  WHERE tenant_key = :tk AND watchlist_id IS DISTINCT FROM :g"
                " UNION"
                " SELECT watchlist_id FROM tenant_watch_groups"
                "  WHERE tenant_key = :tk AND watchlist_id <> :g"
                ") g"
            ),
            {"tk": owner, "g": group_id},
        )
    ).scalar_one()
    keeps_meta = any(f in body.model_fields_set for f in META_FIELDS)
    if groups >= MAX_GROUPS_PER_OWNER and (body.items or keeps_meta):
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"at most {MAX_GROUPS_PER_OWNER} groups",
        )

    label = (body.label or "").strip() or None
    keep: list[uuid.UUID] = []
    unresolved: list[str] = []
    for item in body.items:
        values, why = await _resolve_item(db, owner, group_id, item)
        if values is None:
            unresolved.append(why)
            continue
        if values["id"] in keep:
            continue
        values["watchlist_label"] = label
        await upsert_follow(db, values)
        keep.append(values["id"])

    removed = (
        await db.execute(
            text(
                "DELETE FROM tenant_watch_subscriptions "
                "WHERE tenant_key = :tk AND watchlist_id = :g AND id != ALL(:keep) "
                # A hidden bill's follow is not read back (_read_follows), so a
                # save that leaves it out is not removing it: keep it.
                "AND (bill_id IS NULL OR NOT bill_is_hidden(bill_id))"
            ),
            {"tk": owner, "g": group_id, "keep": keep or [uuid.UUID(int=0)]},
        )
    ).rowcount or 0

    await _write_group_meta(db, owner, group_id, label, body, writer, role)
    await ensure_settings(db, owner, writer)
    actor, extra = audit_actor(writer, body.origin)
    await org_audit.record(
        db, owner, actor, "list.set", role=role if actor == writer else None,
        object_type="list", object_id=group_id,
        detail={"follows": len(keep), "removed": removed,
                "fields": [f for f in org_audit.fields(body) if f != "origin"], **extra},
    )
    if scope == "org":
        # One watchlist_bill_added alert per bill this save added, for every
        # other member who may read the list. Never fails the save: a problem
        # is logged and the list commits without the alerts.
        await watchlist_additions.announce(
            db,
            tenant_key=owner,
            list_id=group_id,
            list_name=label,
            before=bills_before,
            actor_user_id=writer,
            actor_name=lambda: _member_name(owner, writer),
            origin=body.origin,
        )
    await db.commit()
    if scope == "org" and owner.startswith("org:"):
        background_tasks.add_task(cal_push.sync_org_if_enabled, owner[4:])
    else:
        background_tasks.add_task(cal_push.sync_clerk_user_if_enabled, writer)
    return GroupWriteOut(accepted=len(keep), removed=removed, unresolved=unresolved)


# Individual decisions on an assigned list never accept a replacement list body.
_DIGIT = re.compile(
    r"(?:hey,?\s+)?(?:(?:add|suggest|track|include)\s+)?(?:(?:all|every|each|any)\s+)?"
    r"bills?\s+(?:(?:that|which)\s+)?(?:ends?|ending)\s+(?:in|with)\s+(?:the\s+digit\s+)?([0-9])[.!]?",
    re.I,
)
_NAMED = re.compile(r"\b([HS])\.?\s*(B|JR|R|CR|MR)\.?\s*-?\s*(\d{1,9})\b", re.I)


# Mirror the browser's watch-list tokenization, including muted plural forms.
_GOAL_STOP = frozenset({
    "a", "about", "act", "acts", "affect", "affecting", "affects", "after", "against", "all", "allow",
    "allows", "also", "amend", "amended", "amending", "amendment", "amendments", "among", "an", "and",
    "any", "anything", "are", "arkansas", "around", "as", "assembly", "at", "authorize", "authorizes",
    "be", "been", "before", "between", "bill", "bills", "by", "can", "certain", "change", "changes",
    "changing", "code", "concerning", "could", "create", "creates", "creating", "did", "do", "does",
    "during", "each", "establish", "established", "establishes", "every", "everything", "eye", "eyes",
    "find", "follow", "following", "for", "from", "general", "goal", "goals", "here", "how", "i",
    "impact", "impacts", "in", "into", "is", "issue", "issues", "it", "its", "keep", "law", "laws",
    "like", "look", "looking", "made", "make", "makes", "matter", "matters", "may", "me", "might",
    "more", "most", "must", "my", "new", "no", "not", "of", "on", "only", "or", "other", "our", "over",
    "per", "plus", "provide", "provides", "providing", "purpose", "purposes", "regarding", "related",
    "relating", "require", "required", "requires", "section", "sections", "see", "shall", "should",
    "some", "state", "stuff", "such", "than", "that", "the", "their", "them", "then", "there", "these",
    "they", "thing", "things", "this", "those", "through", "title", "to", "track", "tracking", "under",
    "upon", "us", "want", "was", "watch", "we", "were", "what", "when", "where", "which", "who", "whom",
    "whose", "why", "will", "with", "within", "without", "would", "your",
})


def _goal_words(value: str) -> set[str]:
    def stem(w: str) -> str:
        if len(w) > 4 and w.endswith("ies"):
            return w[:-3] + "y"
        if len(w) > 4 and w.endswith(("xes", "ches", "shes", "sses", "zes")):
            return w[:-2]
        if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
            return w[:-1]
        return w
    clean = value.lower().replace("\u2019", "").replace("'", "")
    return {stem(w) for w in re.findall("[a-z0-9]{3,}", clean) if not w.isdigit() and w not in _GOAL_STOP}


def matches_goal(group: TenantWatchGroup, measure: str, title: str) -> bool:
    """Validate a filed measure against stored goals, never a caller-supplied reason."""
    words = _goal_words(title)
    mute = set(group.muted_terms or [])
    for goal in group.goals or []:
        digit = _DIGIT.fullmatch(goal.strip())
        if digit:
            if re.fullmatch(r"[HS](?:B|JR)\d+", measure) and measure.endswith(digit[1]):
                return True
            continue
        if any((a + b + str(int(n))).upper() == measure for a, b, n in _NAMED.findall(goal)):
            return True
        terms = _goal_words(_NAMED.sub("", goal)) - mute
        if any(watch_terms.context_ok(" ".join(words), word, terms) for word in words & terms):
            return True
    return False


class SuggestionDecision(BaseModel):
    key: str = Field(pattern=r"^\d{4}(?:R|F|S\d+):[HS](?:B|JR|R|CR|MR)\d{1,9}$")
    decision: Literal["accept", "dismiss"]


@router.post("/follows/groups/{group_id}/suggestions",
             dependencies=[Depends(entitlements.require_feature("watch_lists"))])
async def decide_suggestion(
    group_id: str, body: SuggestionDecision, claims: Claims, db: DbSession,
    background_tasks: BackgroundTasks,
) -> dict:
    _check_group_id(group_id)
    ws = await workspace_for(claims)
    owner = ws.tenant_key
    await lock_owner_groups(db, owner)
    await require_assignment(db, ws, group_id)
    group = await db.get(TenantWatchGroup, (owner, group_id), with_for_update=True)
    if not group or not isinstance(group.app_state, dict) or not isinstance(group.app_state.get("list"), dict):
        raise HTTPException(404, "Watch list unavailable.")
    session, measure = body.key.split(":")
    # Require the desk session (or the latest session with actual filings).
    row = (await db.execute(text("""
        SELECT b.title, b.subtitle FROM bills b JOIN sessions s ON s.id=b.session_id
        WHERE s.jurisdiction='AR' AND s.code=:session AND b.bill_id=:measure
          AND NOT bill_is_hidden(b.id)
          AND COALESCE(b.introduced_date, (SELECT min(a.action_date)::date
              FROM bill_actions a WHERE a.bill_id=b.id AND a.validation_status IN ('clean','approved')))
              <= (now() AT TIME ZONE 'America/Chicago')::date
          AND s.code=COALESCE((SELECT session_code FROM org_review_desks WHERE org_id=:org),
              (SELECT se.code FROM sessions se WHERE se.jurisdiction='AR'
                 AND EXISTS(SELECT 1 FROM bills x WHERE x.session_id=se.id)
                 ORDER BY se.year DESC, se.start_date DESC NULLS FIRST, se.code DESC LIMIT 1))
    """), {"session": session, "measure": measure, "org": ws.org_id})).first()
    if not row or not matches_goal(group, measure, " ".join(x for x in row if x)):
        raise HTTPException(409, "This filing does not match a current list goal.")
    data = dict(group.app_state["list"])
    before = await watchlist_additions.list_bill_keys(db, owner, group_id)
    bills = list(data.get("bills") or [])
    dismissed = list(group.dismissed or [])
    if body.key in bills or body.key in dismissed or body.key in before:
        raise HTTPException(409, "This suggestion was already reviewed.")
    if body.decision == "accept":
        count = await db.scalar(text("SELECT count(*) FROM tenant_watch_subscriptions "
                                     "WHERE tenant_key=:tk AND watchlist_id=:g"), {"tk": owner, "g": group_id})
        if max(count or 0, len(bills)) >= MAX_ITEMS_PER_GROUP:
            raise HTTPException(413, "Watch list full.")
        values, _ = await _resolve_item(db, owner, group_id,
                                        FollowIn(type="bill", bill=measure, session_code=session))
        if not values:
            raise HTTPException(409, "Filing unavailable.")
        values["watchlist_label"] = group.label
        await upsert_follow(db, values)
        data["bills"] = [body.key, *bills]
    else:
        if len(dismissed) >= MAX_DISMISSED:
            raise HTTPException(413, "Too many dismissed suggestions.")
        group.dismissed = data["dismissed"] = [*dismissed, body.key]
    group.app_state = {**group.app_state, "list": data}
    if len(json.dumps(group.app_state)) > MAX_APP_STATE_BYTES:
        raise HTTPException(413, "Watch list full.")
    group.updated_by = ws.user_id
    group.updated_at = text("now()")  # type: ignore[assignment]
    await db.flush()
    await org_audit.record(db, owner, ws.user_id, "list.suggestion." + body.decision, role=ws.role,
                           object_type="list", object_id=group_id, detail={"bill": body.key})
    if body.decision == "accept":
        await watchlist_additions.announce(
            db, tenant_key=owner, list_id=group_id, list_name=group.label, before=before,
            actor_user_id=ws.user_id, actor_name=lambda: _member_name(owner, ws.user_id), origin="suggestion",
        )
        background_tasks.add_task(cal_push.sync_org_if_enabled, ws.org_id)
    await db.commit()
    return {"key": body.key, "decision": body.decision}


@router.delete("/follows/groups/{group_id}", response_model=GroupWriteOut)
async def delete_group(
    group_id: str,
    claims: Claims,
    db: DbSession,
    background_tasks: BackgroundTasks,
    scope: Scope = "user",
) -> GroupWriteOut:
    _check_group_id(group_id)
    owner = owner_for(claims, scope)
    if scope == "org":
        ws = await require_org_role(claims, "editor")
        await lock_owner_groups(db, owner)
        made_by = (
            await db.execute(
                select(TenantWatchGroup.created_by).where(
                    TenantWatchGroup.tenant_key == owner, TenantWatchGroup.watchlist_id == group_id
                )
            )
        ).scalar_one_or_none()
        # An editor deletes the lists they made; an admin deletes any. A list
        # with no maker on record (saved before makers were kept) is open to editors.
        if made_by and made_by != claims["sub"] and not ws.can("admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "role", "message": "Only the person who made this list, or an admin, can delete it."},
            )
        remaining = int(
            (
                await db.execute(
                    text("SELECT count(*) FROM tenant_watch_groups WHERE tenant_key = :tk"),
                    {"tk": owner},
                )
            ).scalar_one()
        )
        await delete_guard.guard_org_delete(
            db,
            tenant_key=owner,
            actor_id=claims["sub"],
            actor_role=ws.role,
            action="list.delete",
            object_type="list",
            object_id=group_id,
            remaining_before=remaining,
        )
    else:
        await delete_guard.set_archive_context(db, actor_id=claims["sub"], delete_reason=org_audit.delete_reason())
    removed = (
        await db.execute(
            text(
                "DELETE FROM tenant_watch_subscriptions "
                "WHERE tenant_key = :tk AND watchlist_id = :g"
            ),
            {"tk": owner, "g": group_id},
        )
    ).rowcount or 0
    await db.execute(
        text("DELETE FROM tenant_watch_group_alerts WHERE tenant_key = :tk AND watchlist_id = :g"),
        {"tk": owner, "g": group_id},
    )
    await db.execute(
        text("DELETE FROM tenant_watch_groups WHERE tenant_key = :tk AND watchlist_id = :g"),
        {"tk": owner, "g": group_id},
    )
    if owner.startswith("org:"):
        await db.execute(
            text("DELETE FROM pending_watch_list_grants WHERE org_id = :o AND list_id = :g AND claimed_at IS NULL"),
            {"o": owner[4:], "g": group_id},
        )
        # Viewers given this list lose it with the list, so a later list that
        # reuses the id is never readable by them on an old grant.
        await db.execute(
            text("DELETE FROM watch_list_viewer_grants WHERE org_id = :o AND list_id = :g"),
            {"o": owner[4:], "g": group_id},
        )
    await org_audit.record(
        db, owner, claims["sub"], "list.delete", role=ws.role if scope == "org" else None,
        object_type="list", object_id=group_id, detail={"follows": removed},
    )
    await db.commit()
    if scope == "org" and owner.startswith("org:"):
        background_tasks.add_task(cal_push.sync_org_if_enabled, owner[4:])
    else:
        background_tasks.add_task(cal_push.sync_clerk_user_if_enabled, claims["sub"])
    return GroupWriteOut(accepted=0, removed=removed, unresolved=[])


class PromoteIn(BaseModel):
    delete_source: bool = False
    new_label: str | None = Field(default=None, max_length=200)


class PromoteOut(BaseModel):
    group_id: str
    label: str | None
    item_count: int
    scope: Literal["org"] = "org"
    deleted_source: bool


def _natural_key(row: Any) -> str:
    """The followed thing's key, the same one `_resolve_item` derives."""
    if row.item_type == "bill":
        return f"bill|{row.bill_id}"
    if row.item_type == "committee":
        return f"committee|{row.committee_id}"
    if row.item_type == "hearing":
        return f"hearing|{row.scheduled_meeting_id}"
    if row.item_type == "topic":
        key = ((row.label or "").strip() or " ".join(row.topic_terms or [])).lower()
        return f"topic|{key}"
    return f"legislator|{row.legislator_ref}"


async def _new_org_group_id(db: AsyncSession, owner: str) -> str:
    """A group id no list of this owner uses yet."""
    for _ in range(5):
        gid = f"list-{uuid.uuid4().hex[:16]}"
        taken = (
            await db.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM tenant_watch_subscriptions"
                    "  WHERE tenant_key = :tk AND watchlist_id = :g)"
                    " OR EXISTS (SELECT 1 FROM tenant_watch_groups"
                    "  WHERE tenant_key = :tk AND watchlist_id = :g)"
                    " OR EXISTS (SELECT 1 FROM tenant_watch_group_alerts"
                    "  WHERE tenant_key = :tk AND watchlist_id = :g)"
                ),
                {"tk": owner, "g": gid},
            )
        ).scalar_one()
        if not taken:
            return gid
    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="could not allocate a list id")


@router.post("/follows/groups/{group_id}/promote", response_model=PromoteOut)
async def promote_group(
    group_id: str,
    body: PromoteIn,
    claims: Claims,
    db: DbSession,
    background_tasks: BackgroundTasks,
) -> PromoteOut:
    """Copy one of the caller's own lists into their active organization.

    The source is always the caller's personal workspace (`user:<sub>`); the
    target is always the token's active organization, and the caller must be
    an editor there. The copy gets a new group id. Its follows get new item
    ids under the org owner, so they start alerting from now and never replay
    history the person already saw. The list's alert setting is copied; who
    receives the org's alerts follows the org's own settings, never the
    person's. With `delete_source` the personal list is removed in the same
    transaction, so a failed promote leaves both workspaces as they were.
    """
    _check_group_id(group_id)
    org = active_org_id(claims)
    if not org:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="promoting a list needs an active organization on the session",
        )
    ws = await require_org_role(claims, "editor")
    writer = claims["sub"]
    source = USER_PREFIX + writer
    target = ORG_PREFIX + org
    # First, because creating the writer's account row commits on its own.
    await user_for_clerk_id(db, writer)

    # The personal "default" group is the follows saved with no group id.
    sub_match = (
        TenantWatchSubscription.watchlist_id.is_(None)
        | (TenantWatchSubscription.watchlist_id == group_id)
        if group_id == "default"
        else TenantWatchSubscription.watchlist_id == group_id
    )
    subs = (
        await db.execute(
            select(TenantWatchSubscription)
            .where(TenantWatchSubscription.tenant_key == source, sub_match)
            .order_by(TenantWatchSubscription.created_at, TenantWatchSubscription.id)
        )
    ).scalars().all()
    meta = (
        await db.execute(
            select(TenantWatchGroup).where(
                TenantWatchGroup.tenant_key == source, TenantWatchGroup.watchlist_id == group_id
            )
        )
    ).scalar_one_or_none()
    if not subs and meta is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="list not found")
    alerts = (
        await db.execute(
            select(TenantWatchGroupAlerts).where(
                TenantWatchGroupAlerts.tenant_key == source,
                TenantWatchGroupAlerts.watchlist_id == group_id,
            )
        )
    ).scalar_one_or_none()

    await lock_owner_groups(db, target)
    groups = (
        await db.execute(
            text(
                "SELECT count(*) FROM ("
                " SELECT watchlist_id FROM tenant_watch_subscriptions WHERE tenant_key = :tk"
                " UNION"
                " SELECT watchlist_id FROM tenant_watch_groups WHERE tenant_key = :tk"
                ") g"
            ),
            {"tk": target},
        )
    ).scalar_one()
    if groups >= MAX_GROUPS_PER_OWNER:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"at most {MAX_GROUPS_PER_OWNER} groups",
        )

    new_gid = await _new_org_group_id(db, target)
    if meta is not None:
        await lead_provisioning.list_saved(
            db, org, new_gid, writer, ws.can("admin"), None, meta.app_state,
        )
    src_label = (meta.label if meta is not None else None) or next(
        (r.watchlist_label for r in subs if r.watchlist_label), None
    )
    label = (body.new_label or "").strip() or src_label

    copied: set[uuid.UUID] = set()
    for r in subs:
        values = {
            "id": follow_item_id(target, new_gid, _natural_key(r)),
            "tenant_key": target,
            "watchlist_id": new_gid,
            "watchlist_label": label,
            "item_type": r.item_type,
            "jurisdiction": r.jurisdiction,
            "label": r.label,
            "bill_id": r.bill_id,
            "committee_id": r.committee_id,
            "scheduled_meeting_id": r.scheduled_meeting_id,
            "topic_terms": r.topic_terms,
            "exclude_terms": r.exclude_terms,
            "legislator_ref": r.legislator_ref,
        }
        if values["id"] in copied:
            continue
        # New rows: created_at is now, so the emitters' no-backfill gate
        # holds, and a bill already enacted or dead gets its baseline row.
        await upsert_follow(db, values)
        if values["bill_id"] is not None:
            await insert_version_baselines(db, target, values["id"], values["bill_id"])
        copied.add(values["id"])

    db.add(
        TenantWatchGroup(
            tenant_key=target,
            watchlist_id=new_gid,
            label=label,
            goals=list(meta.goals or []) if meta is not None else [],
            dismissed=list(meta.dismissed or []) if meta is not None else [],
            muted_terms=list(meta.muted_terms or []) if meta is not None else [],
            app_state=meta.app_state if meta is not None else None,
            created_by=writer,
            updated_by=writer,
        )
    )
    if alerts is not None:
        db.add(
            TenantWatchGroupAlerts(
                tenant_key=target,
                watchlist_id=new_gid,
                mode=alerts.mode,
                stages=list(alerts.stages or []),
                campuses=list(alerts.campuses or []),
                excluded=list(alerts.excluded or []),
                updated_by=writer,
            )
        )

    if body.delete_source:
        await db.execute(
            text(
                "DELETE FROM tenant_watch_subscriptions WHERE tenant_key = :tk AND id = ANY(:ids)"
            ),
            {"tk": source, "ids": [r.id for r in subs] or [uuid.UUID(int=0)]},
        )
        await db.execute(
            text(
                "DELETE FROM tenant_watch_group_alerts WHERE tenant_key = :tk AND watchlist_id = :g"
            ),
            {"tk": source, "g": group_id},
        )
        await db.execute(
            text("DELETE FROM tenant_watch_groups WHERE tenant_key = :tk AND watchlist_id = :g"),
            {"tk": source, "g": group_id},
        )

    await ensure_settings(db, target, writer)
    await org_audit.record(
        db, target, writer, "list.promote", role=ws.role, object_type="list", object_id=new_gid,
        detail={
            "source_group_id": group_id,
            "target_group_id": new_gid,
            "follows": len(copied),
            "deleted_source": body.delete_source,
        },
    )
    # The bills on the new shared list are news to the organization's other
    # members, the same as an add to an existing list (and, like it, never a
    # reason for the promote to fail).
    await watchlist_additions.announce(
        db,
        tenant_key=target,
        list_id=new_gid,
        list_name=label,
        before=set(),
        actor_user_id=writer,
        actor_name=lambda: _member_name(target, writer),
    )
    await db.commit()
    background_tasks.add_task(cal_push.sync_clerk_user_if_enabled, writer)
    if target.startswith("org:"):
        background_tasks.add_task(cal_push.sync_org_if_enabled, target[4:])
    return PromoteOut(
        group_id=new_gid, label=label, item_count=len(copied), deleted_source=body.delete_source
    )


class GroupAlertsIn(BaseModel):
    mode: Literal["all", "stages", "off"]
    stages: list[str] = Field(default_factory=list, max_length=len(STAGES))
    campuses: list[str] = Field(default_factory=list, max_length=60)
    excluded: list[str] = Field(default_factory=list, max_length=60)


@router.put("/follows/groups/{group_id}/alerts", response_model=GroupAlertsOut)
async def put_group_alerts(
    group_id: str,
    body: GroupAlertsIn,
    claims: Claims,
    db: DbSession,
    scope: Scope = "user",
) -> GroupAlertsOut:
    """One group's alert setting: every update, chosen stages, or off, with
    optional campus names. Read by the notifier at send time
    (workers/list_alerts.py). Saving 'all' with no campuses removes the row,
    which is the same as never having set one.
    """
    _check_group_id(group_id)
    owner = owner_for(claims, scope)
    role = (await require_org_role(claims, "editor")).role if scope == "org" else None
    unknown = sorted({s for s in body.stages if s not in STAGES})
    if unknown:
        raise HTTPException(status_code=400, detail=f"unknown stage(s): {', '.join(unknown)}")
    stages = [s for s in STAGES if s in set(body.stages)] if body.mode == "stages" else []
    if body.mode == "stages" and not stages:
        raise HTTPException(status_code=400, detail="choose at least one stage, or turn alerts off")
    campuses = clean_names(body.campuses) if body.mode != "off" else []
    excluded = clean_names(body.excluded) if campuses else []
    writer = claims["sub"]
    await user_for_clerk_id(db, writer)
    if body.mode == "all" and not campuses:
        await db.execute(
            text("DELETE FROM tenant_watch_group_alerts WHERE tenant_key = :tk AND watchlist_id = :g"),
            {"tk": owner, "g": group_id},
        )
    else:
        values = {
            "tenant_key": owner,
            "watchlist_id": group_id,
            "mode": body.mode,
            "stages": stages,
            "campuses": campuses,
            "excluded": excluded,
            "updated_by": writer,
        }
        stmt = pg_insert(TenantWatchGroupAlerts).values(**values)
        await db.execute(
            stmt.on_conflict_do_update(
                index_elements=["tenant_key", "watchlist_id"],
                set_={**{k: stmt.excluded[k] for k in ("mode", "stages", "campuses", "excluded", "updated_by")}, "updated_at": text("now()")},
            )
        )
    await org_audit.record(
        db, owner, writer, "list.alerts.set", role=role, object_type="list", object_id=group_id,
        detail={"mode": body.mode, "stages": stages},
    )
    await db.commit()
    return GroupAlertsOut(mode=body.mode, stages=stages, campuses=campuses, excluded=excluded)


class FollowSettingsIn(BaseModel):
    # Absent leaves a field alone; event_types=null resets to every type.
    cadence: EmailCadence | None = None
    event_types: list[str] | None = None


@router.patch("/follows/settings", response_model=FollowSettingsOut)
async def patch_settings(
    body: FollowSettingsIn,
    claims: Claims,
    db: DbSession,
    scope: Scope = "user",
) -> FollowSettingsOut:
    """Alert timing and event types for this owner's follows.

    Whether a person gets email at all stays their own switch on
    /api/me/preferences (users.email_enabled), never a firm's.
    """
    owner = owner_for(claims, scope)
    role = (await require_org_role(claims, "editor")).role if scope == "org" else None
    if body.event_types:
        unknown = sorted({t for t in body.event_types if t not in SUBSCRIBABLE_EVENT_TYPES})
        if unknown:
            raise HTTPException(
                status_code=400, detail=f"unknown event type(s): {', '.join(unknown)}"
            )
    writer = claims["sub"]
    await user_for_clerk_id(db, writer)
    await ensure_settings(db, owner, writer)
    await db.flush()
    row = (
        await db.execute(
            select(TenantWatchSettings).where(TenantWatchSettings.tenant_key == owner)
        )
    ).scalar_one()
    if body.cadence is not None:
        row.notify_cadence = body.cadence
    if "event_types" in body.model_fields_set:
        row.notify_event_types = (
            None if body.event_types is None else sorted(set(body.event_types))
        )
    await org_audit.record(
        db, owner, writer, "list.settings.set", role=role, object_type="settings",
        detail={"fields": org_audit.fields(body)},
    )
    await db.commit()
    return FollowSettingsOut(cadence=row.notify_cadence, event_types=row.notify_event_types)
