"""Resolve the reader's desk and project its assertions onto response values."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import literal, text
from sqlalchemy.ext.asyncio import AsyncSession

from . import auth
from .admin_auth import require_admin
from .config import get_settings

Target = Literal["bill", "meeting", "agenda_item", "bill_action"]
Kind = Literal[
    "status_override",
    "manual_event",
    "field_override",
    "editorial_note",
    "suppress_action",
    "approve_quarantined",
    "hide_bill",
]
# Platform moderation, not desk presentation: these act on every reader,
# rollup and alert, so only a platform admin may create or revoke them.
MODERATION_KINDS = frozenset({"suppress_action", "approve_quarantined", "hide_bill"})
MODERATION_TARGETS = {
    "suppress_action": "bill_action",
    "approve_quarantined": "bill_action",
    "hide_bill": "bill",
}
Status = Literal["active", "revoked", "reconciled", "expired"]
PRIVATE = {"Cache-Control": "private, no-store"}


@dataclass(frozen=True)
class Desk:
    operator_id: str
    name: str
    state: str | None = None
    actor: str | None = None


def local_desk() -> Desk | None:
    settings = get_settings()
    if settings.editorial_operator_states is None:
        return Desk("local", settings.editorial_operator_name)
    return None


async def resolve_desk(request: Request, db: AsyncSession, *, write: bool) -> Desk | None:
    authorization = request.headers.get("authorization")
    if local := local_desk():
        if not write:
            return local
        actor = await require_admin(authorization, request.headers.get("x-admin-token"))
        return Desk(local.operator_id, local.name, actor=actor)
    if authorization:
        claims = await auth.get_clerk_claims(db, request, authorization)
        claims = await auth.get_member_claims(request, db, claims)
        org = auth.active_org_id(claims)
        state = (get_settings().editorial_operator_states or {}).get(org)
        if org and state:
            org_claim = claims.get("o") or {}
            role = claims.get("org_role") or org_claim.get("rol")
            if not write or role in ("operator_admin", "org:operator_admin"):
                name = (
                    claims.get("org_name") or org_claim.get("slg") or claims.get("org_slug") or org
                )
                return Desk(f"org:{org}", name, state.upper(), claims["sub"])
    if write:
        raise HTTPException(403, "Editorial operator required")
    return None


async def reader(request: Request, response: Response, db: auth.DbSession) -> Desk | None:
    response.headers.update(PRIVATE)
    return await resolve_desk(request, db, write=False)


async def editor(request: Request, db: auth.DbSession) -> Desk:
    return await resolve_desk(request, db, write=True)


Reader = Annotated[Desk | None, Depends(reader)]
Editor = Annotated[Desk, Depends(editor)]


class Provenance(BaseModel):
    id: UUID
    operator_name: str
    updated_at: datetime
    field: str
    value: Any
    official_value: Any
    note: str | None
    status: Status


class EditorialView(BaseModel):
    model_config = ConfigDict(extra="allow")
    editorial_overlay: Provenance | None = None
    editorial_overlays: list[Provenance] = Field(default_factory=list)


def field_value(kind: Kind, payload: dict) -> tuple[str, Any]:
    if kind in MODERATION_KINDS:
        return kind, payload.get("reason")
    if kind == "manual_event":
        return "manual_event", payload
    if kind == "editorial_note":
        return "editorial_note", payload["note"]
    if kind == "field_override":
        return payload["field"], payload["value"]
    field = next(k for k in payload if k != "meeting_id")
    return field, payload[field]


def event_date(stamp: datetime, jurisdiction: str) -> date:
    # ArkLeg publishes local chamber times. Midnight UTC is still the prior
    # legislative day in Little Rock. Other sources may specify a payload date.
    return (
        stamp.astimezone(ZoneInfo("America/Chicago")).date()
        if jurisdiction == "AR"
        else stamp.date()
    )


def canonical_event_key(kind: Kind, payload: dict, on_date: date) -> str | None:
    if kind == "status_override":
        field, value = field_value(kind, payload)
        if field == "is_deferred":
            return f"{'deferred' if value else 'undeferred'}:{payload['meeting_id']}"
        return f"{field}:{str(value).lower()}"
    if kind != "manual_event":
        return None
    event = payload.get("event_type", "committee_vote")
    if event.startswith("amendment_"):
        return f"{event}:{payload['designation']}"
    day = payload.get("date", on_date.isoformat())
    if event == "committee_vote":
        motion = payload["motion_type"]
        outcome = payload["outcome"]
        return f"{event}:{day}:{motion}" + ("" if outcome == "passed" else f":{outcome}")
    return f"{event}:{day}"


def checked_payload(target: Target, kind: Kind, data: dict) -> dict:
    """Validate and normalize before computing the slot/key or projecting any value."""
    p = dict(data)
    if target == "bill_action" and kind not in MODERATION_KINDS:
        raise HTTPException(422, f"{kind} does not apply to a bill_action")
    if kind in MODERATION_KINDS:
        if target != MODERATION_TARGETS[kind]:
            raise HTTPException(422, f"{kind} applies to a {MODERATION_TARGETS[kind]}")
        if not p.keys() - {"reason"} and (
            "reason" not in p or (isinstance(p["reason"], str) and p["reason"].strip())
        ):
            return {"reason": p["reason"].strip()} if "reason" in p else {}
    elif kind == "editorial_note":
        if set(p) == {"note"} and isinstance(p["note"], str) and p["note"].strip():
            return p
    elif kind == "field_override":
        if "field" not in p and len(p) == 1:
            field, value = next(iter(p.items()))
            p = {"field": field, "value": value}
        field, value = p.get("field"), p.get("value")
        if set(p) == {"field", "value"} and isinstance(field, str):
            if field == "caption" and isinstance(value, str):
                return p
            if target == "bill" and field == "summary" and isinstance(value, str):
                return p
            if (
                target == "bill"
                and field in ("subjects", "code_citations")
                and isinstance(value, list)
                and all(isinstance(v, str) for v in value)
            ):
                return p
    elif kind == "status_override":
        if (
            target == "bill"
            and set(p) == {"disposition"}
            and isinstance(p["disposition"], str)
            and p["disposition"].strip()
        ):
            return p
        if (
            target == "meeting"
            and set(p) == {"is_cancelled"}
            and isinstance(p["is_cancelled"], bool)
        ):
            return p
        if (
            target != "meeting"
            and set(p) == {"is_deferred", "meeting_id"}
            and isinstance(p["is_deferred"], bool)
        ):
            try:
                p["meeting_id"] = str(UUID(str(p["meeting_id"])))
                return p
            except ValueError:
                pass
    elif kind == "manual_event":
        event = p.setdefault("event_type", "committee_vote")
        allowed = {"event_type", "date"}
        if target == "meeting":
            allowed.add("bill_id")
            try:
                p["bill_id"] = str(UUID(str(p.get("bill_id"))))
            except ValueError as exc:
                raise HTTPException(422, "A meeting event must identify its bill") from exc
        if event == "committee_vote":
            allowed.update(("motion_type", "outcome", "yeas", "nays", "named_nays"))
        elif isinstance(event, str) and event.startswith("amendment_"):
            allowed.add("designation")
        if p.keys() - allowed:
            raise HTTPException(422, "Unknown event fields")
        if event in (
            "amendment_adopted",
            "amendment_filed",
            "amendment_rejected",
            "amendment_withdrawn",
        ):
            designation = str(p.get("designation", "")).upper()
            if re.fullmatch(r"[HS][1-9][0-9]*", designation):
                p["designation"] = designation
                return p
        if "date" in p:
            try:
                p["date"] = date.fromisoformat(str(p["date"])).isoformat()
            except ValueError as exc:
                raise HTTPException(422, "Invalid event date") from exc
        if event == "floor_pickup":
            return p
        if (
            event == "committee_vote"
            and p.get("motion_type") in ("do_pass", "do_not_pass", "do_pass_as_amended")
            and p.get("outcome") in ("passed", "failed")
            and all(type(p[k]) is int and p[k] >= 0 for k in ("yeas", "nays") if k in p)
            and isinstance(p.get("named_nays", []), list)
            and all(isinstance(n, str) for n in p.get("named_nays", []))
        ):
            return p
    raise HTTPException(422, f"Invalid {kind} payload for {target}")


def has_active(desk):
    """Probe once in the existing page query so an empty desk costs no round trip."""
    if desk is None:
        return literal(False)
    return text("""EXISTS (SELECT 1 FROM editorial_overlays WHERE status='active'
        AND operator_id=:probe_operator AND (CAST(:probe_state AS text) IS NULL OR jurisdiction=:probe_state)
        AND (expires_at IS NULL OR expires_at > now()))""").bindparams(
        probe_operator=desk.operator_id, probe_state=desk.state
    )


async def load_active(db: AsyncSession, desk: Desk | None, ids: list[UUID]) -> dict:
    if not desk or not ids:
        return {}
    rows = (
        await db.execute(
            text("""
        SELECT * FROM editorial_overlays WHERE operator_id = :operator
          AND (CAST(:state AS text) IS NULL OR jurisdiction = :state)
          AND target_id = ANY(CAST(:ids AS uuid[])) AND status = 'active'
          AND overlay_kind NOT IN ('suppress_action','approve_quarantined','hide_bill')
          AND (expires_at IS NULL OR expires_at > now())
        ORDER BY updated_at, id
    """),
            {"operator": desk.operator_id, "state": desk.state, "ids": ids},
        )
    ).mappings()
    result = defaultdict(list)
    for row in rows:
        result[row["jurisdiction"], row["target_type"], row["target_id"]].append(row)
    return result


def merge_view(
    view: EditorialView, rows, *, caption: str = "title", meeting_id=None, official_values=None
):
    """Return a new response when a matching overlay contributes, keeping raw values for every diff."""
    if not rows:
        return view
    changes = {}
    provenance = []
    for row in sorted(rows, key=lambda r: (r["updated_at"], r["id"])):
        payload = row["payload"]
        if meeting_id and "meeting_id" in payload and payload["meeting_id"] != str(meeting_id):
            continue
        field, value = field_value(row["overlay_kind"], payload)
        attr = caption if field == "caption" else field
        provenance.append(
            Provenance(
                id=row["id"],
                operator_name=row["operator_name"],
                updated_at=row["updated_at"],
                field=field,
                value=value,
                official_value=(official_values or {}).get(row["id"], getattr(view, attr, None)),
                note=row["note"],
                status=row["status"],
            )
        )
        changes[attr] = value
    if not provenance:
        return view
    return view.model_copy(
        update={**changes, "editorial_overlay": provenance[-1], "editorial_overlays": provenance}
    )
