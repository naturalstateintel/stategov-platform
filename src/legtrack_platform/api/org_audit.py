"""The organization's audit log and its full export, for its admins
(org_audit.py writes the log; org_export.py reads the export).

    GET /api/org/audit?limit=&before=&action=   newest first, 100 a page (admin)
    GET /api/org/audit.csv?action=              the whole log as CSV (admin)
    GET /api/org/export                         everything, as a zip of JSON and CSV (admin)

Always the session's active organization; a personal workspace has no log,
and its owner may export it.
Names come from Clerk's member list when Clerk answers; a person who has left
shows by id.
"""

from __future__ import annotations

import csv
import io
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from .. import org_audit
from ..auth import get_clerk_claims
from ..db import get_session
from ..org_export import export_files, export_parts, export_workspace, zip_parts
from ..org_roles import Workspace, clerk_org_members, workspace_for

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]

router = APIRouter(tags=["org-audit"])

NO_STORE = {"Cache-Control": "private, no-store"}
CSV_MAX = 50_000
COLUMNS = ("id", "at", "actor_id", "actor_name", "actor_role", "action", "object_type",
           "object_id", "detail", "ip", "user_agent")


async def _admin(claims: Claims) -> Workspace:
    ws = await workspace_for(claims)
    if not ws.is_org:
        raise HTTPException(
            status_code=403,
            detail={"code": "org_required", "message": "The audit log belongs to an organization."},
        )
    ws.require("admin")
    return ws


Admin = Annotated[Workspace, Depends(_admin)]


async def _names(ws: Workspace) -> dict[str, str]:
    people, _ = await clerk_org_members(ws.org_id or "")
    return {p["user_id"]: p["name"] or p["email"] for p in people if p.get("name") or p.get("email")}


def _out(e: dict, names: dict[str, str]) -> dict:
    return {
        **e,
        "at": e["at"].isoformat(),
        "actor_name": names.get(e["actor_id"]),
    }


@router.get("/org/audit")
async def get_audit(
    ws: Admin,
    db: DbSession,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    before: int | None = None,
    action: Annotated[str | None, Query(max_length=60, pattern=r"^[a-z_.]+$")] = None,
) -> dict:
    response.headers.update(NO_STORE)
    events = await org_audit.read_events(db, ws.tenant_key, limit=limit, before=before, action=action)
    names = await _names(ws)
    return {
        "events": [_out(e, names) for e in events],
        "next_before": events[-1]["id"] if len(events) == limit else None,
    }


@router.get("/org/audit.csv")
async def get_audit_csv(
    ws: Admin,
    db: DbSession,
    action: Annotated[str | None, Query(max_length=60, pattern=r"^[a-z_.]+$")] = None,
) -> Response:
    events = await org_audit.read_events(db, ws.tenant_key, limit=CSV_MAX, action=action)
    names = await _names(ws)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=COLUMNS, extrasaction="ignore")
    w.writeheader()
    for e in events:
        row = _out(e, names)
        row["detail"] = json.dumps(row["detail"])
        w.writerow(row)
    await org_audit.record(
        db, ws.tenant_key, ws.user_id, "audit.export", role=ws.role, detail={"rows": len(events)}
    )
    await db.commit()
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={**NO_STORE, "Content-Disposition": 'attachment; filename="stategov-audit-log.csv"'},
    )


@router.get("/org/export")
async def get_export(claims: Claims, db: DbSession) -> Response:
    ws = await workspace_for(claims)
    ws.require("admin")
    data = await export_workspace(db, ws.tenant_key, viewer_id=ws.user_id)
    meta, parts = export_parts(data, ws.tenant_key, await export_files(db, ws.tenant_key))
    blob = zip_parts(parts)
    await org_audit.record(
        db, ws.tenant_key, ws.user_id, "org.export", role=ws.role,
        detail={"tables": sum(1 for n in meta["counts"].values() if n), "bytes": len(blob)},
    )
    await db.commit()
    stamp = meta["exported_at"][:10]
    return Response(
        content=blob,
        media_type="application/zip",
        headers={**NO_STORE, "Content-Disposition": f'attachment; filename="stategov-export-{stamp}.zip"'},
    )
