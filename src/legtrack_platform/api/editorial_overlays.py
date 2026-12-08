"""Operator-owned editorial overlays, undo and portable exports."""

from __future__ import annotations

import csv
import io
import json
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AliasChoices, AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import text

from ..admin_auth import require_admin
from ..auth import DbSession
from ..editorial_overlays import (
    MODERATION_KINDS,
    Desk,
    Editor,
    Kind,
    Status,
    Target,
    canonical_event_key,
    checked_payload,
    event_date,
    field_value,
)
from ..workers.blr_validator import apply_moderation
from ..workers.editorial_events import emit_editorial_alert, lock_event_publication

router = APIRouter(tags=["editorial overlays"])
State = Annotated[str, Field(pattern="^[A-Z]{2}$")]


class Create(BaseModel):
    model_config = ConfigDict(extra="forbid")
    jurisdiction: State
    target_type: Target = Field(validation_alias=AliasChoices("target_type", "entity_type"))
    target_id: UUID = Field(validation_alias=AliasChoices("target_id", "entity_id"))
    overlay_kind: Kind
    payload: dict
    note: str | None = None
    expires_at: AwareDatetime | None = None


class Patch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payload: dict | None = None
    note: str | None = None
    expires_at: AwareDatetime | None = None
    status: Literal["revoked"] | None = None


_SCOPE = "operator_id = :operator AND (CAST(:state AS text) IS NULL OR jurisdiction = :state)"
_EFFECTIVE = "CASE WHEN status='active' AND expires_at <= now() THEN 'expired' ELSE status END"


def scope(desk: Desk, state=None) -> dict:
    if desk.state and state and state != desk.state:
        raise HTTPException(403, "Outside operator jurisdiction")
    return {"operator": desk.operator_id, "state": state or desk.state}


async def records(db, desk, jurisdiction, entity_type=None, entity_id=None, status=None):
    return (
        (
            await db.execute(
                text(f"""
        SELECT o.*, {_EFFECTIVE} AS effective_status FROM editorial_overlays o WHERE {_SCOPE}
        AND (CAST(:type AS text) IS NULL OR target_type = :type)
        AND (CAST(:id AS uuid) IS NULL OR target_id = :id)
        AND (CAST(:status AS text) IS NULL OR {_EFFECTIVE} = :status)
        ORDER BY created_at, id
    """),
                {
                    **scope(desk, jurisdiction),
                    "type": entity_type,
                    "id": entity_id,
                    "status": status,
                },
            )
        )
        .mappings()
        .all()
    )


def record(row):
    data = dict(row)
    data["status"] = data.pop("effective_status", data["status"])
    return data


@router.get("")
async def list_overlays(
    db: DbSession,
    desk: Editor,
    jurisdiction: State | None = None,
    entity_type: Target | None = None,
    entity_id: UUID | None = None,
    status: Status | None = None,
):
    rows = await records(db, desk, jurisdiction, entity_type, entity_id, status)
    return [record(r) for r in rows]


@router.get("/export")
async def export(
    db: DbSession,
    desk: Editor,
    format: Literal["json", "csv"] = "json",
    jurisdiction: State | None = None,
):
    params = scope(desk, jurisdiction)
    # All exported rows, including the export receipt, describe one MVCC snapshot.
    params.update(actor=desk.actor, fmt=format)
    data = await db.scalar(
        text(f"""
        WITH owned AS MATERIALIZED (
            SELECT o.*, {_EFFECTIVE} AS effective_status FROM editorial_overlays o WHERE {_SCOPE}
        ), states AS (
            SELECT DISTINCT jurisdiction FROM owned
            UNION ALL SELECT coalesce(CAST(:state AS text), 'ALL') WHERE NOT EXISTS (SELECT FROM owned)
        ), receipts AS (
            INSERT INTO editorial_overlay_audit (jurisdiction,operator_id,actor_id,action,after_json)
            SELECT jurisdiction,:operator,:actor,'export',jsonb_build_object('format',CAST(:fmt AS text))
            FROM states RETURNING *
        ), history AS (
            SELECT * FROM editorial_overlay_audit WHERE {_SCOPE}
            UNION ALL SELECT * FROM receipts
        )
        SELECT jsonb_build_object(
            'overlays',coalesce((SELECT jsonb_agg((to_jsonb(o)-'effective_status') ||
                jsonb_build_object('status',effective_status) ORDER BY created_at,id) FROM owned o),'[]'),
            'audit',coalesce((SELECT jsonb_agg(to_jsonb(a) ORDER BY id) FROM history a),'[]'))
    """),
        params,
    )
    await db.commit()
    if format == "json":
        return data
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    # The record type distinguishes audit entries from overlays. Nested JSON
    # stays lossless, including field types, Unicode and embedded newlines.
    keys = list(dict.fromkeys(k for table in data.values() for row in table for k in row))
    writer.writerow(["record_type", *keys])
    for table, entries in data.items():
        for entry in entries:
            writer.writerow(
                [
                    table,
                    *(
                        json.dumps(entry[k], ensure_ascii=False)
                        if isinstance(entry.get(k), (list, dict))
                        else entry.get(k)
                        for k in keys
                    ),
                ]
            )
    return Response(
        stream.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="editorial-overlays.csv"'},
    )


_TARGETS = {
    "bill": "SELECT s.jurisdiction FROM bills b JOIN sessions s ON s.id=b.session_id WHERE b.id=:id",
    "meeting": "SELECT jurisdiction FROM scheduled_meetings WHERE id=:id",
    "agenda_item": """SELECT s.jurisdiction FROM committee_agendas a JOIN committees c ON c.id=a.committee_id
                      JOIN sessions s ON s.id=c.session_id WHERE a.id=:id""",
    "bill_action": """SELECT s.jurisdiction FROM bill_actions a JOIN bills b ON b.id=a.bill_id
                      JOIN sessions s ON s.id=b.session_id WHERE a.id=:id""",
}


async def require_moderator(request: Request, kind: str) -> str | None:
    """Moderation overlays act on every reader, so a desk role is not enough."""
    if kind not in MODERATION_KINDS:
        return None
    return await require_admin(
        request.headers.get("authorization"), request.headers.get("x-admin-token")
    )


async def validate_target(db, target_type, target_id, state, payload):
    if await db.scalar(text(_TARGETS[target_type]), {"id": target_id}) != state:
        raise HTTPException(404, "Editorial target not found in jurisdiction")
    if (
        target_type == "meeting"
        and "bill_id" in payload
        and await db.scalar(text(_TARGETS["bill"]), {"id": UUID(payload["bill_id"])}) != state
    ):
        raise HTTPException(404, "Meeting event bill not found in jurisdiction")
    if "is_deferred" in payload:
        belongs = await db.scalar(
            text("""
            SELECT 1 FROM scheduled_meetings m WHERE m.id=:meeting AND m.jurisdiction=:state
              AND (CAST(:type AS text)='bill' OR EXISTS (
                SELECT 1 FROM committee_agendas a WHERE a.id=:id AND a.committee_id=m.committee_id
                AND a.meeting_date::date=m.meeting_date::date))
        """),
            {
                "meeting": UUID(payload["meeting_id"]),
                "state": state,
                "type": target_type,
                "id": target_id,
            },
        )
        if not belongs:
            raise HTTPException(404, "Deferral meeting not found for target")


@router.post("")
async def create(body: Create, request: Request, db: DbSession, desk: Editor):
    await require_moderator(request, body.overlay_kind)
    params = scope(desk, body.jurisdiction)
    payload = checked_payload(body.target_type, body.overlay_kind, body.payload)
    await validate_target(db, body.target_type, body.target_id, body.jurisdiction, payload)
    if body.overlay_kind in ("manual_event", "status_override"):
        await lock_event_publication(db, desk_write=True)
    now = await db.scalar(text("SELECT statement_timestamp()"))
    key = canonical_event_key(body.overlay_kind, payload, event_date(now, body.jurisdiction))
    slot = key or field_value(body.overlay_kind, payload)[0]
    if body.overlay_kind == "status_override":
        slot = field_value(body.overlay_kind, payload)[0] + payload.get("meeting_id", "")
    if body.expires_at and body.expires_at <= now:
        raise HTTPException(422, "Expiry must be in the future")
    params.update(
        id=body.target_id,
        type=body.target_type,
        kind=body.overlay_kind,
        slot=slot,
        key=key,
        payload=json.dumps(payload),
        note=body.note,
        expiry=body.expires_at,
        actor=desk.actor,
        name=desk.name,
    )
    if key:
        confirmed = (
            (
                await db.execute(
                    text("""
            SELECT * FROM editorial_overlays WHERE operator_id=:operator AND jurisdiction=:state
              AND target_type=:type AND target_id=:id AND overlay_kind=:kind
              AND canonical_event_key=:key AND status='reconciled'
              AND coalesce(event_changed_at,created_at) >= statement_timestamp()-interval '24 hours'
            ORDER BY reconciled_at DESC LIMIT 1
        """),
                    params,
                )
            )
            .mappings()
            .first()
        )
        if confirmed:
            return dict(confirmed)
    await db.execute(
        text("""
        UPDATE editorial_overlays SET status='expired', updated_at=now(), updated_by='clock'
        WHERE operator_id=:operator AND jurisdiction=:state AND target_type=:type AND target_id=:id
        AND overlay_kind=:kind AND slot=:slot AND status='active' AND expires_at <= now()
    """),
        params,
    )
    row = (
        (
            await db.execute(
                text("""
        INSERT INTO editorial_overlays (jurisdiction,operator_id,operator_name,target_type,target_id,
            overlay_kind,slot,canonical_event_key,payload,note,expires_at,created_by,updated_by)
        VALUES (:state,:operator,:name,:type,:id,:kind,:slot,:key,CAST(:payload AS jsonb),
                :note,:expiry,:actor,:actor)
        ON CONFLICT (jurisdiction,operator_id,target_id,target_type,overlay_kind,slot)
        WHERE status='active' DO UPDATE SET payload=excluded.payload,note=excluded.note,
            event_changed_at=CASE WHEN excluded.canonical_event_key IS DISTINCT FROM editorial_overlays.canonical_event_key
                THEN statement_timestamp() ELSE editorial_overlays.event_changed_at END,
            canonical_event_key=excluded.canonical_event_key, expires_at=excluded.expires_at,
            updated_at=now(),updated_by=excluded.updated_by,operator_name=excluded.operator_name
        RETURNING *
    """),
                params,
            )
        )
        .mappings()
        .one()
    )
    await emit_editorial_alert(db, row)
    await apply_moderation(db, row["overlay_kind"], row["target_type"], row["target_id"])
    await db.commit()
    return dict(row)


async def change(overlay_id, body, db, desk, request=None):
    await lock_event_publication(db, desk_write=True)
    params = {**scope(desk), "id": overlay_id, "actor": desk.actor}
    row = (
        (
            await db.execute(
                text(
                    f"SELECT *, {_EFFECTIVE} AS effective_status FROM editorial_overlays WHERE id=:id AND {_SCOPE} FOR UPDATE"
                ),
                params,
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        raise HTTPException(404, "Overlay not found")
    if row["overlay_kind"] in MODERATION_KINDS:
        if request is None:
            raise HTTPException(403, "Platform admin required")
        await require_moderator(request, row["overlay_kind"])
    if row["effective_status"] == "revoked" and body.status == "revoked":
        return record(row)
    if row["effective_status"] != "active":
        raise HTTPException(409, "Overlay is no longer active")
    if body.status == "revoked":
        if body.model_fields_set != {"status"}:
            raise HTTPException(422, "Revoke takes no edits")
        update = "status='revoked',revoked_at=now(),revoked_by=:actor"
    else:
        if not body.model_fields_set or (
            "payload" in body.model_fields_set and body.payload is None
        ):
            raise HTTPException(422, "Supply an edit")
        payload = checked_payload(
            row["target_type"],
            row["overlay_kind"],
            body.payload if body.payload is not None else row["payload"],
        )
        await validate_target(
            db, row["target_type"], row["target_id"], row["jurisdiction"], payload
        )
        key = canonical_event_key(
            row["overlay_kind"], payload, event_date(row["created_at"], row["jurisdiction"])
        )
        if (
            (row["overlay_kind"] == "manual_event" and key != row["canonical_event_key"])
            or payload.get("meeting_id") != row["payload"].get("meeting_id")
            or field_value(row["overlay_kind"], payload)[0]
            != field_value(row["overlay_kind"], row["payload"])[0]
        ):
            raise HTTPException(422, "Revoke and create to change the field or event identity")
        params.update(
            key=key,
            payload=json.dumps(payload),
            note=body.note if "note" in body.model_fields_set else row["note"],
            expiry=body.expires_at if "expires_at" in body.model_fields_set else row["expires_at"],
        )
        if params["expiry"] and params["expiry"] <= await db.scalar(text("SELECT now()")):
            raise HTTPException(422, "Expiry must be in the future")
        update = """payload=CAST(:payload AS jsonb),note=:note,expires_at=:expiry,
            event_changed_at=CASE WHEN canonical_event_key IS DISTINCT FROM CAST(:key AS text)
                THEN statement_timestamp() ELSE event_changed_at END, canonical_event_key=:key"""
    changed = (
        (
            await db.execute(
                text(
                    f"UPDATE editorial_overlays SET {update},updated_by=:actor,updated_at=now() WHERE id=:id RETURNING *"
                ),
                params,
            )
        )
        .mappings()
        .one()
    )
    if changed["canonical_event_key"] != row["canonical_event_key"]:
        await emit_editorial_alert(db, changed)
    await apply_moderation(db, changed["overlay_kind"], changed["target_type"], changed["target_id"])
    await db.commit()
    return dict(changed)


@router.patch("/{overlay_id}")
async def patch(overlay_id: UUID, body: Patch, request: Request, db: DbSession, desk: Editor):
    return await change(overlay_id, body, db, desk, request)


@router.delete("/{overlay_id}")
async def revoke(overlay_id: UUID, request: Request, db: DbSession, desk: Editor):
    return await change(overlay_id, Patch(status="revoked"), db, desk, request)
