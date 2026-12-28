"""Admin-managed publications of one organization's watch list."""

from __future__ import annotations

from typing import Annotated, Self
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import org_audit
from ..ai.bill_summary import latest_summary_query, summary_texts
from ..bill_outcome import outcome_sql
from ..config import get_settings
from ..models import Bill, BillSummary, BillVersion
from ..org_roles import Workspace
from ..subjects import SUBJECT_CATALOG
from ..watch_list_scope import allows, visible_lists
from .org_workspace import POSITIONS, WS, DbSession

router = APIRouter(tags=["public-trackers"])
Slug = Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=200)]
PublicName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
ListID = Annotated[str, Field(min_length=1, max_length=100)]
NO_STORE = {"Cache-Control": "private, no-store"}


class TrackerCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    org_slug: Slug
    slug: Slug
    organization_name: PublicName
    title: PublicName
    watch_list_id: ListID
    enabled: bool = True
    show_positions: bool = True

    @field_validator("org_slug")
    @classmethod
    def reserved_slug(cls, value: str) -> str:
        if value == "demo":
            raise ValueError("demo is reserved")
        return value


class TrackerPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: PublicName | None = None
    watch_list_id: ListID | None = None
    enabled: bool | None = None
    show_positions: bool | None = None

    @model_validator(mode="after")
    def require_changes(self) -> Self:
        if not self.model_fields_set or None in self.model_dump(exclude_unset=True).values():
            raise ValueError("provide at least one field and a value for each field")
        return self


def _member(ws: WS) -> Workspace:
    if not ws.is_org:
        raise HTTPException(403, "An active organization is required.")
    return ws


Member = Annotated[Workspace, Depends(_member)]


def _admin(ws: Member) -> Workspace:
    ws.require("admin")
    return ws


Admin = Annotated[Workspace, Depends(_admin)]


async def _entitled(db: DbSession, tenant_key: str) -> bool:
    """An explicit module decision overrides the deployment's exact tenant allowlist."""
    if not tenant_key.startswith("org:"):
        return False
    enabled = await db.scalar(
        text("""
            SELECT m.enabled FROM org_modules m JOIN tenants t ON t.id = m.tenant_id
            WHERE t.clerk_org_id = :org AND m.module_name = 'public_tracker'
        """),
        {"org": tenant_key.removeprefix("org:")},
    )
    return enabled if enabled is not None else tenant_key in get_settings().public_tracker_tenants


def _entitlement_required() -> JSONResponse:
    return JSONResponse(
        {"code": "entitlement_required", "feature": "public_tracker"},
        status_code=403,
        headers=NO_STORE,
    )


async def _require_list(db: DbSession, tenant_key: str, list_id: str) -> None:
    params = {"tk": tenant_key, "list_id": list_id}
    existing = text("""
        SELECT 1 FROM tenant_watch_groups WHERE tenant_key = :tk AND watchlist_id = :list_id
        FOR KEY SHARE
    """)
    if await db.scalar(existing, params):
        return
    # A legacy list can exist solely through its follows. Keep its label and give
    # the tracker a stable FK so deleting and recreating the list revokes publication.
    await db.execute(
        text("""
            INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label)
            SELECT tenant_key, :list_id, watchlist_label FROM tenant_watch_subscriptions
            WHERE tenant_key = :tk AND coalesce(watchlist_id, 'default') = :list_id
            ORDER BY created_at, id LIMIT 1 FOR SHARE
            ON CONFLICT (tenant_key, watchlist_id) DO NOTHING
        """),
        params,
    )
    if not await db.scalar(existing, params):
        raise HTTPException(422, "Unknown watch list.")


async def _record(db: DbSession, ws: Workspace, action: str, tracker_id: UUID) -> None:
    await org_audit.record(
        db,
        ws.tenant_key,
        ws.user_id,
        action,
        role=ws.role,
        object_type="public_tracker",
        object_id=tracker_id,
    )
    await db.commit()


@router.get("/org/public-trackers")
async def list_trackers(ws: Member, db: DbSession, response: Response) -> dict:
    response.headers.update(NO_STORE)
    rows = await db.execute(
        text("""
            SELECT * FROM org_public_trackers WHERE tenant_key = :tk ORDER BY org_slug, slug
        """),
        {"tk": ws.tenant_key},
    )
    visible = await visible_lists(db, ws)
    return {
        "trackers": [dict(r) for r in rows.mappings() if allows(visible, r["watch_list_id"])]
    }


@router.post("/org/public-trackers", status_code=201, response_model=dict)
async def create_tracker(body: TrackerCreate, ws: Admin, db: DbSession) -> dict | JSONResponse:
    if not await _entitled(db, ws.tenant_key):
        return _entitlement_required()
    await _require_list(db, ws.tenant_key, body.watch_list_id)
    result = await db.execute(
        text("""
            INSERT INTO org_public_trackers
                (tenant_key, org_slug, slug, organization_name, title, watch_list_id, enabled, show_positions, created_by)
            VALUES (:tk, :org_slug, :slug, :organization_name, :title, :watch_list_id, :enabled, :show_positions, :actor)
            ON CONFLICT (org_slug, slug) DO NOTHING RETURNING *
        """),
        {**body.model_dump(), "tk": ws.tenant_key, "actor": ws.user_id},
    )
    row = result.mappings().first()
    if row is None:
        raise HTTPException(409, "Tracker address is already in use.")
    await _record(db, ws, "public_tracker.created", row.id)
    return dict(row)


@router.patch("/org/public-trackers/{tracker_id}", response_model=dict)
async def update_tracker(
    tracker_id: UUID, body: TrackerPatch, ws: Admin, db: DbSession
) -> dict | JSONResponse:
    if not await _entitled(db, ws.tenant_key):
        return _entitlement_required()
    if body.watch_list_id is not None:
        await _require_list(db, ws.tenant_key, body.watch_list_id)
    result = await db.execute(
        text("""
            UPDATE org_public_trackers SET title = coalesce(:title, title),
                enabled = coalesce(:enabled, enabled), show_positions = coalesce(:show_positions, show_positions),
                watch_list_id = coalesce(:watch_list_id, watch_list_id), published_at = clock_timestamp(), updated_at = clock_timestamp()
            WHERE tenant_key = :tk AND id = :id RETURNING *
        """),
        {**body.model_dump(), "tk": ws.tenant_key, "id": tracker_id},
    )
    row = result.mappings().first()
    if row is None:
        raise HTTPException(404, "Unknown tracker.")
    await _record(db, ws, "public_tracker.updated", tracker_id)
    return dict(row)


@router.delete("/org/public-trackers/{tracker_id}", status_code=204)
async def delete_tracker(tracker_id: UUID, ws: Admin, db: DbSession) -> Response:
    removed = await db.scalar(
        text("""
            DELETE FROM org_public_trackers WHERE tenant_key = :tk AND id = :id RETURNING id
        """),
        {"tk": ws.tenant_key, "id": tracker_id},
    )
    if removed is None:
        raise HTTPException(404, "Unknown tracker.")
    await _record(db, ws, "public_tracker.deleted", tracker_id)
    return Response(status_code=204)


# Only bill identities come from the list. Labels, app_state, notes and reviews
# are private. The sole workspace field eligible for publication is position.
_PUBLIC_BILLS = text("""
    SELECT b.id AS bill_uuid, b.bill_id AS id, s.code AS session, b.title,
           b.subjects[1] AS subject, to_jsonb(b)->>'plain_caption' AS plain_caption,
           b.subtitle AS summary, b.status AS stage,
           """ + outcome_sql("b.disposition") + """ AS state,
           coalesce((
               SELECT l.full_name FROM bill_sponsors sp JOIN legislators l ON l.id = sp.legislator_id
               WHERE sp.bill_id = b.id AND sp.sponsor_type = 'primary' ORDER BY l.full_name LIMIT 1
           ), b.filed_by) AS sponsor,
           (SELECT jsonb_agg(jsonb_build_object('at', a.action_date, 'text', a.action_description)
                             ORDER BY a.action_date, a.sequence, a.id)
            FROM bill_actions a WHERE a.bill_id = b.id AND a.action_description IS NOT NULL
              AND a.validation_status IN ('clean', 'approved')) AS actions,
           (SELECT r.position FROM org_bill_records r
            WHERE :show_positions AND r.tenant_key = :tk
              AND r.bill_ref IN ('bill:' || s.code || ':' || b.bill_id, s.code || ':' || b.bill_id)
            ORDER BY r.updated_at DESC, r.bill_ref LIMIT 1) AS position
    FROM bills b JOIN sessions s ON s.id = b.session_id
    WHERE b.id IN (SELECT bill_id FROM tenant_watch_subscriptions
                   WHERE tenant_key = :tk AND coalesce(watchlist_id, 'default') = :list_id AND item_type = 'bill')
      AND NOT bill_is_hidden(b.id)
    ORDER BY s.code, b.bill_type, b.bill_number, b.id
""")


async def _current_summaries(db: DbSession, bill_ids: list[UUID]) -> dict:
    """The public tracker has no field for an older version's attribution."""
    current_version = (
        select(BillVersion.id)
        .where(BillVersion.bill_id == Bill.id)
        .order_by(BillVersion.filed_date.desc().nullslast(), BillVersion.created_at.desc())
        .limit(1)
        .correlate(Bill)
        .scalar_subquery()
    )
    summary = (
        latest_summary_query(Bill.id)
        .with_only_columns(BillSummary.sentences)
        .where(BillSummary.bill_version_id == current_version, BillSummary.citations != [])
        .correlate(Bill)
        .scalar_subquery()
    )
    rows = await db.execute(select(Bill.id, summary).where(Bill.id.in_(bill_ids)))
    return {bill_id: " ".join(summary_texts(sentences)) for bill_id, sentences in rows}


async def _snapshot_session(db: DbSession) -> AsyncSession:
    # The publication settings, entitlement, list contents and summaries describe
    # one committed instant, even while an admin edits or disables the tracker.
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    return db


SnapshotSession = Annotated[AsyncSession, Depends(_snapshot_session)]


@router.get("/public/trackers/{org_slug}/{slug}")
async def public_tracker(org_slug: str, slug: str, db: SnapshotSession, response: Response) -> dict:
    result = await db.execute(
        text("""
            SELECT organization_name, title, published_at, tenant_key, watch_list_id, show_positions
            FROM org_public_trackers WHERE org_slug = :org_slug AND slug = :slug
                AND enabled AND published_at <= statement_timestamp()
        """),
        {"org_slug": org_slug, "slug": slug},
    )
    tracker = result.mappings().first()
    if tracker is None or not await _entitled(db, tracker.tenant_key):
        raise HTTPException(404, "Unknown tracker.", headers=NO_STORE)
    result = await db.execute(
        _PUBLIC_BILLS,
        {
            "tk": tracker.tenant_key,
            "list_id": tracker.watch_list_id,
            "show_positions": tracker.show_positions,
        },
    )
    bills = result.mappings().all()
    summaries = await _current_summaries(db, [row.bill_uuid for row in bills]) if bills else {}
    categories: dict[str, list[dict]] = {}
    for row in bills:
        bill = {
            "id": row.id,
            "session": row.session,
            "title": row.title,
            "plain_caption": row.plain_caption,
            "sponsor": row.sponsor,
            "stage": row.stage,
            "state": row.state,
            "summary": summaries.get(row.bill_uuid) or row.summary,
            "actions": row.actions or [],
        }
        if tracker.show_positions and row.position in POSITIONS:
            bill["position"] = row.position
        category = SUBJECT_CATALOG.get(row.subject, row.subject or "General")
        categories.setdefault(category, []).append(bill)
    response.headers["Cache-Control"] = "public, max-age=300"
    return {
        "organization": tracker.organization_name,
        "title": tracker.title,
        "public_tracker": True,
        "published_at": tracker.published_at,
        "categories": [{"name": name, "bills": categories[name]} for name in sorted(categories)],
    }
