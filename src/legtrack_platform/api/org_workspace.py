"""The organization workspace: what an organization saves in StateGov.

Everything here belongs to one workspace, named by the verified session and
never by the request:

- signed in with an active Clerk organization: `org:<org id>`, shared by every
  member, written according to the member's role (org_roles.py)
- signed in with no organization: `user:<id>`, a personal workspace only that
  person sees

So a member of one organization can never name another organization's rows.
Every query below carries `tenant_key = :tk` from the session.

Routes (all signed in):

    GET    /me                                     who I am, my organization and my role
    GET    /org/settings                            organization settings (member)
    PATCH  /org/settings                            change organization settings (admin)
    GET    /org/members                            the organization's members (from Clerk)
    GET    /org/workspace                          everything, in one read
    PUT    /org/bills/{ref}                        position, status, priority, review (editor)
    DELETE /org/bills/{ref}                        (editor)
    PUT    /org/notes/{id}                         a note; personal or organization, general or scoped (editor, author only)
    DELETE /org/notes/{id}                         (author, or an admin for an organization note)
    PUT    /org/branding                           report branding and logo (admin)
    DELETE /org/branding                           (admin)
    GET    /org/{collection}                       saved-reports, feedback-requests, experts, feedback-positions
    PUT    /org/{collection}/{id}                  (editor)
    DELETE /org/{collection}/{id}                  (editor)
    PUT    /org/alert-routing/{list}               a list's amendment alert level and added people (editor)
    DELETE /org/alert-routing/{list}               (editor)
    PUT    /org/alert-routing/{list}/levels/{who}  one person's level (that person, or an editor)
    POST   /org/workspace/import                   the one-time move of a person's own data (editor)

Writes that name the `revision` they read are refused with 409 and the
current row when someone else saved first, so the app can show the newer copy
instead of overwriting it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import attribution as attr_mod
from .. import (
    delete_guard,
    entitlements,
    lead_provisioning,
    org_ai_settings,
    org_audit,
    rate_limits,
    report_access,
)
from ..auth import get_clerk_claims, get_member_claims
from ..db import get_session
from ..org_roles import (
    Workspace,
    clerk_org_members,
    clerk_org_name,
    overlay_app_roles,
    workspace_for,
)
from ..team_roles import bill_on_lists, bills_on_lists, caller_bills, require_markup, tier
from ..visibility import all_hidden_refs, hidden_refs, ref_key
from ..watch_list_scope import (
    allows,
    is_general,
    note_allowed,
    require_assignment,
    require_list_visible,
    scope_allowed,
    visible_lists,
)

logger = logging.getLogger(__name__)

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]

router = APIRouter(tags=["org-workspace"])


async def get_workspace(claims: Claims) -> Workspace:
    return await workspace_for(claims)


WS = Annotated[Workspace, Depends(get_workspace)]

_ID = re.compile(r"^[A-Za-z0-9_.:|-]{1,120}$")
_PERSON = re.compile(r"^[A-Za-z0-9_.:-]{1,90}$")
POSITIONS = ("support", "oppose", "neutral", "refer", "monitor", "amend")
STATUSES = ("new", "reviewing", "tracking", "not_relevant")
LEVELS = ("now", "digest", "app", "off")
NOTE_MAX = 8000
DOC_MAX = 64_000
REVIEW_MAX = 16_000
MAX_ROWS = 2000


async def _audit(
    db: AsyncSession, ws: Workspace, action: str, object_type: str, object_id: str | None,
    detail: dict | None = None,
) -> None:
    await org_audit.record(
        db, ws.tenant_key, ws.user_id, action, role=ws.role,
        object_type=object_type, object_id=object_id, detail=detail,
    )


def _check_id(value: str, what: str = "id") -> str:
    if not _ID.match(value or ""):
        raise HTTPException(
            status_code=400, detail={"code": "bad_id", "message": f"invalid {what}"}
        )
    return value


def _size(doc: Any, most: int) -> str:
    raw = json.dumps(doc, separators=(",", ":"))
    if len(raw) > most:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail={
                "code": "too_large",
                "message": f"This is too large to save ({len(raw)} of {most} bytes).",
            },
        )
    return raw


def _iso(v: Any) -> Any:
    return v.isoformat() if hasattr(v, "isoformat") else v


def _stale(current: dict) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": "stale", "message": "Someone else saved this first.", "current": current},
    )


async def _check_revision(
    db: AsyncSession, sql: str, params: dict, sent: int | None, out: Callable[[dict], dict]
) -> dict | None:
    """The stored row (locked), refusing a write based on an older revision."""
    row = (await db.execute(text(sql + " FOR UPDATE"), params)).mappings().first()
    if row is not None and sent is not None and row["revision"] != sent:
        raise _stale(out(dict(row)))
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Who
# ---------------------------------------------------------------------------


async def org_name(db: AsyncSession, ws: Workspace) -> str | None:
    """The organization's name: Clerk's when it answers (kept for exports), else the last one kept."""
    if not ws.is_org:
        return None
    name = await clerk_org_name(ws.org_id or "")
    if name:
        await db.execute(
            text(
                "INSERT INTO org_profiles (tenant_key, name) VALUES (:tk, :n) "
                "ON CONFLICT (tenant_key) DO UPDATE SET name = EXCLUDED.name, updated_at = now() "
                "WHERE org_profiles.name IS DISTINCT FROM EXCLUDED.name"
            ),
            {"tk": ws.tenant_key, "n": name},
        )
        await db.commit()
        return name
    return (
        await db.execute(
            text("SELECT name FROM org_profiles WHERE tenant_key = :tk"), {"tk": ws.tenant_key}
        )
    ).scalar_one_or_none()


def _me_out(ws: Workspace, name: str | None) -> dict:
    return {
        "user_id": ws.user_id,
        "workspace": ws.tenant_key,
        "role": ws.role,
        "can_write": ws.can("editor"),
        "can_admin": ws.can("admin"),
        # team_roles.py: admin, editor or team_leader. A team leader marks up,
        # notes, reviews and sends review links; never changes a list.
        "tier": tier(ws.role),
        "can_markup": ws.can("editor") or (ws.membership_verified or not ws.is_org),
        "can_priority": ws.can("editor") or (ws.membership_verified or not ws.is_org),
        "can_edit_lists": ws.can("editor"),
        "org": {"id": ws.org_id, "name": name, "role": ws.role} if ws.is_org else None,
    }


async def _member_workspace(claims: Annotated[dict, Depends(get_member_claims)]) -> Workspace:
    return await workspace_for(claims)


MemberWorkspace = Annotated[Workspace, Depends(_member_workspace)]


# Effective grants can differ for two members of the same organization.
_observed: OrderedDict[tuple[str, str], entitlements.Snapshot] = OrderedDict()
_observation_locks = [asyncio.Lock() for _ in range(64)]


async def _observe(db: AsyncSession, ws: Workspace, snapshot: entitlements.Snapshot) -> None:
    key = (ws.tenant_key, ws.user_id)
    async with _observation_locks[hash(key) % len(_observation_locks)]:
        previous = _observed.get(key)
        if previous is not None and previous != snapshot:
            await _audit(db, ws, "entitlements_changed", "entitlements", ws.user_id,
                         {"before": previous.payload(), "after": snapshot.payload()})
            await db.commit()
        _observed[key] = snapshot
        _observed.move_to_end(key)
        if len(_observed) > 4096:
            _observed.popitem(last=False)


@router.get("/me")
async def get_me(
    ws: MemberWorkspace,
    db: DbSession,
    claims: Annotated[dict, Depends(get_member_claims)],
    refresh_plan: bool = False,
) -> dict:
    if refresh_plan:
        rate_limits.hit(("refresh_plan", ws.user_id), window=60, most=12)
    me = _me_out(ws, await org_name(db, ws))
    me.update(
        pending_invites=await lead_provisioning.pending_invites(db, claims),
        claimed_orgs=[],
        refresh_session=False,
    )
    if ws.membership_verified:
        me["org"]["settings"] = await org_ai_settings.read_settings(db, ws.tenant_key)
    # Checkout can finish while this replica still has the Free snapshot.
    snapshot = (
        await entitlements.lookup(ws.org_id, ws.user_id, fresh=True)
        if refresh_plan
        else await entitlements.lookup(ws.org_id, ws.user_id)
    )
    # An organization whose plan provider did not answer is reported as before
    # tiers (no entitlements block), and an outage is not audited as a change.
    outage = snapshot is not None and snapshot.source == entitlements.SOURCE_UNAVAILABLE
    if snapshot is not None and not (outage and ws.org_id):
        me["entitlements"] = snapshot.payload()
        if ws.is_org and not outage:
            await _observe(db, ws, snapshot)
    return me


class AttributionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attribution: dict[str, Any] = Field(default_factory=dict)
    sg_acquisition: str | None = Field(default=None, max_length=64)


@router.post("/me/attribution")
async def record_my_attribution(
    body: AttributionIn,
    ws: MemberWorkspace,
    db: DbSession,
) -> dict:
    """First-touch immutable campaign attribution capture on session bootstrap.

    Untrusted analytics hint only; never authorizes access, pricing or referrals.
    Only accounts within ``MAX_BACKFILL_ACCOUNT_AGE`` are eligible so existing
    users clicking tagged links are never misattributed as first-touch signups.
    """
    clean_attr = attr_mod.sanitize_attribution(body.attribution)
    clean_acq = attr_mod.sanitize_acquisition(body.sg_acquisition)
    if not clean_attr and not clean_acq:
        return {"ok": True, "recorded": False, "source_summary": "direct"}

    existing_summary = await db.scalar(
        text("SELECT source_summary FROM user_attributions WHERE clerk_user_id = :uid"),
        {"uid": ws.user_id},
    )
    if existing_summary is not None:
        return {"ok": True, "recorded": False, "source_summary": existing_summary}

    now = datetime.now(UTC)
    user_created_at = await db.scalar(
        text("SELECT created_at FROM users WHERE clerk_user_id = :uid"),
        {"uid": ws.user_id},
    )
    if user_created_at is not None and not attr_mod.is_within_backfill_window(
        user_created_at, now=now
    ):
        return {"ok": True, "recorded": False, "source_summary": "direct"}

    clerk_profile: dict[str, Any] | None = None
    clerk_fetch_failed = False
    try:
        clerk_profile = await attr_mod.clerk_user(ws.user_id)
    except (attr_mod.ClerkError, attr_mod.ClerkNotConfiguredError) as exc:
        clerk_fetch_failed = True
        logger.debug(
            "attribution: clerk account-age check skipped for %s (%s)",
            ws.user_id,
            type(exc).__name__,
        )

    if isinstance(clerk_profile, dict):
        clerk_created_at = attr_mod.parse_clerk_timestamp(clerk_profile.get("created_at"))
        if clerk_created_at is not None and not attr_mod.is_within_backfill_window(
            clerk_created_at, now=now
        ):
            return {"ok": True, "recorded": False, "source_summary": "direct"}

    inserted, summary = await attr_mod.record_first_touch(
        db,
        ws.user_id,
        attribution=clean_attr,
        sg_acquisition=clean_acq,
        captured_via="app_bootstrap",
    )
    await db.commit()
    if inserted and not clerk_fetch_failed:
        existing_meta = (
            clerk_profile.get("public_metadata")
            if isinstance(clerk_profile, dict)
            and isinstance(clerk_profile.get("public_metadata"), dict)
            else {}
        )
        await attr_mod.sync_clerk_public_attribution(
            ws.user_id,
            attribution=clean_attr,
            sg_acquisition=clean_acq,
            existing_public_metadata=existing_meta,
        )
    return {"ok": True, "recorded": inserted, "source_summary": summary}


def _settings_member(ws: MemberWorkspace) -> Workspace:
    if not ws.membership_verified:
        raise HTTPException(status_code=403, detail={"code": "org_membership_required"})
    return ws


SettingsMember = Annotated[Workspace, Depends(_settings_member)]


class AISettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ai_summaries_enabled: StrictBool = True
    ai_connectors_enabled: StrictBool = True
    reports_admin_only: StrictBool = False

    @model_validator(mode="after")
    def require_field(self):
        if not self.model_fields_set:
            raise ValueError("Supply at least one setting.")
        return self


@router.get("/org/settings")
async def get_org_settings(ws: SettingsMember, db: DbSession) -> dict[str, bool]:
    return await org_ai_settings.read_settings(db, ws.tenant_key)


@router.patch("/org/settings")
async def patch_org_settings(
    body: AISettingsPatch, ws: SettingsMember, db: DbSession, request: Request
) -> dict[str, bool]:
    ws.require("admin")
    request_id = request.headers.get("x-request-id", "")[:200] or str(uuid.uuid4())
    return await org_ai_settings.patch_settings(db, ws, body.model_dump(exclude_unset=True), request_id)


@router.post("/org/own-moments/{moment_id}/view", status_code=204)
async def record_own_moment_view(moment_id: str, ws: WS, db: DbSession) -> Response:
    """Record a Clips client view of an own moment in the active workspace."""
    await db.execute(text("""
        INSERT INTO clip_views (tenant_key, clerk_user_id, moment_id)
        SELECT tenant_key, :uid, :moment FROM onboarding_orgs
        WHERE tenant_key = :tk AND org_type = 'legislator_office'
        ON CONFLICT DO NOTHING
    """), {"tk": ws.tenant_key, "uid": ws.user_id, "moment": _check_id(moment_id, "moment")})
    await db.commit()
    return Response(status_code=204)


@router.get("/org/members")
async def org_members(ws: WS, db: DbSession) -> dict:
    """The organization's members as Clerk lists them: id, name, email, role.

    Empty for a personal workspace, or when Clerk cannot be asked."""
    if not ws.is_org:
        return {"members": [], "known": True}
    members, known = await clerk_org_members(ws.org_id)
    return {"members": await overlay_app_roles(db, ws.org_id, members), "known": known}


# ---------------------------------------------------------------------------
# Bills: position, status, priority and review
# ---------------------------------------------------------------------------


def _bill_out(r: dict) -> dict:
    return {
        "bill_ref": r["bill_ref"],
        "position": r["position"],
        "status": r["status"],
        "priority": r["priority"],
        "review": r["review"] or {},
        "revision": r["revision"],
        "updated_at": _iso(r["updated_at"]),
        "updated_by": r["updated_by"],
    }


class BillIn(BaseModel):
    position: Literal["support", "oppose", "neutral", "refer", "monitor", "amend"] | None = None
    status: Literal["new", "reviewing", "tracking", "not_relevant"] | None = None
    # null or "" clears it
    priority: Literal["top", "high", "watch", ""] | None = None
    review: dict | None = None
    revision: int | None = None


_BILL_SQL = "SELECT bill_ref, position, status, priority, review, revision, updated_at, updated_by FROM org_bill_records WHERE tenant_key = :tk"


async def _write_bill(db: AsyncSession, ws: Workspace, ref: str, body: BillIn) -> dict:
    sent = body.model_fields_set
    cur = await _check_revision(
        db,
        _BILL_SQL + " AND bill_ref = :ref",
        {"tk": ws.tenant_key, "ref": ref},
        body.revision,
        _bill_out,
    )
    vals = {
        "position": body.position if "position" in sent else (cur or {}).get("position"),
        "status": body.status if "status" in sent else (cur or {}).get("status"),
        "priority": (body.priority or None)
        if "priority" in sent
        else (cur or {}).get("priority"),
        "review": _size(body.review or {}, REVIEW_MAX)
        if "review" in sent
        else json.dumps((cur or {}).get("review") or {}),
    }
    row = (
        (
            await db.execute(
                text(
                    """
                INSERT INTO org_bill_records
                  (tenant_key, bill_ref, position, status, priority, review, created_by, updated_by)
                VALUES (:tk, :ref, :position, :status, :priority, CAST(:review AS jsonb), :u, :u)
                ON CONFLICT (tenant_key, bill_ref) DO UPDATE SET
                  position = EXCLUDED.position, status = EXCLUDED.status,
                  priority = EXCLUDED.priority, review = EXCLUDED.review,
                  updated_by = EXCLUDED.updated_by, updated_at = now(),
                  revision = org_bill_records.revision + 1
                RETURNING bill_ref, position, status, priority, review, revision, updated_at, updated_by
                """
                ),
                {"tk": ws.tenant_key, "ref": ref, "u": ws.user_id, **vals},
            )
        )
        .mappings()
        .one()
    )
    return _bill_out(dict(row))


@router.put("/org/bills/{ref}")
async def put_bill(ref: str, body: BillIn, ws: WS, db: DbSession) -> dict:
    clean_ref = _check_id(ref, "bill")
    changed = body.model_fields_set - {"revision"}
    if not ws.can("editor"):
        if changed and changed <= {"priority"}:
            await require_markup(db, ws, clean_ref)
        else:
            ws.require("editor")
    out = await _write_bill(db, ws, clean_ref, body)
    await _audit(db, ws, "bill.set", "bill", clean_ref, {"fields": org_audit.fields(body)})
    await db.commit()
    return out


@router.delete("/org/bills/{ref}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_bill(ref: str, ws: WS, db: DbSession) -> Response:
    ws.require("editor")
    clean_ref = _check_id(ref, "bill")
    await delete_guard.guard_org_delete(
        db, tenant_key=ws.tenant_key, actor_id=ws.user_id, actor_role=ws.role,
        action="bill.delete", object_type="bill", object_id=clean_ref,
    )
    await db.execute(
        text("DELETE FROM org_bill_records WHERE tenant_key = :tk AND bill_ref = :ref"),
        {"tk": ws.tenant_key, "ref": _check_id(ref, "bill")},
    )
    await _audit(db, ws, "bill.delete", "bill", ref)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Notes: personal (the author only) or organization (every member)
# ---------------------------------------------------------------------------

_NOTE_COLS = (
    "note_id, bill_ref, author_id, author_name, visibility, body, scope, revision, created_at, "
    "updated_at"
)
# A note's scope: None is the organization's general note on the bill; a report
# scope key ("list-1", "client:c1") ties it to one watch list or client, and
# that scope's report reads it instead (api/org_reports.py). "all" is the
# app's word for the general scope.
GENERAL_NOTE_SCOPES = ("", "all")


def note_scope(value: str | None) -> str | None:
    if value is None or value.strip() in GENERAL_NOTE_SCOPES:
        return None
    return _check_id(value.strip(), "scope")


def _note_out(r: dict) -> dict:
    return {
        "id": r["note_id"],
        "bill_ref": r["bill_ref"],
        "author_id": r["author_id"],
        "author_name": r["author_name"],
        "visibility": r["visibility"],
        "body": r["body"],
        "scope": r["scope"],
        "revision": r["revision"],
        "created_at": _iso(r["created_at"]),
        "updated_at": _iso(r["updated_at"]),
    }


class NoteIn(BaseModel):
    bill_ref: str = Field(min_length=1, max_length=120)
    body: str = Field(max_length=NOTE_MAX)
    visibility: Literal["personal", "organization"] = "personal"
    author_name: str | None = Field(default=None, max_length=120)
    revision: int | None = None
    # Left out, an existing note keeps its scope and a new one is general.
    scope: str | None = Field(default=None, max_length=120)


async def _note_visible(db: AsyncSession, ws: Workspace, note_id: str) -> dict | None:
    row = (
        (
            await db.execute(
                text(
                    f"SELECT {_NOTE_COLS} FROM org_bill_notes WHERE tenant_key = :tk AND note_id = :id "
                    "AND (visibility = 'organization' OR author_id = :u) FOR UPDATE"
                ),
                {"tk": ws.tenant_key, "id": note_id, "u": ws.user_id},
            )
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


async def _write_note(db: AsyncSession, ws: Workspace, note_id: str, body: NoteIn) -> dict:
    exists = (
        await db.execute(
            text("SELECT 1 FROM org_bill_notes WHERE tenant_key = :tk AND note_id = :id"),
            {"tk": ws.tenant_key, "id": note_id},
        )
    ).scalar_one_or_none()
    cur = await _note_visible(db, ws, note_id)
    if exists and cur is None:
        # Someone else's personal note: it does not exist for this caller.
        raise HTTPException(
            status_code=404, detail={"code": "not_found", "message": "No such note."}
        )
    if cur is not None:
        if cur["author_id"] != ws.user_id:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "not_author",
                    "message": "Only the person who wrote this note can change it.",
                },
            )
        if body.revision is not None and cur["revision"] != body.revision:
            raise _stale(_note_out(cur))
    scope = note_scope(body.scope)
    row = (
        (
            await db.execute(
                text(
                    f"""
                INSERT INTO org_bill_notes
                  (tenant_key, note_id, bill_ref, author_id, author_name, visibility, body, scope,
                   created_by, updated_by)
                VALUES (:tk, :id, :ref, :u, :name, :vis, :body, :scope, :u, :u)
                ON CONFLICT (tenant_key, note_id) DO UPDATE SET
                  bill_ref = EXCLUDED.bill_ref, author_name = EXCLUDED.author_name,
                  visibility = EXCLUDED.visibility, body = EXCLUDED.body,
                  scope = CASE WHEN CAST(:keep_scope AS boolean) THEN org_bill_notes.scope ELSE EXCLUDED.scope END,
                  updated_by = EXCLUDED.updated_by, updated_at = now(),
                  revision = org_bill_notes.revision + 1
                RETURNING {_NOTE_COLS}
                """
                ),
                {
                    "tk": ws.tenant_key,
                    "id": note_id,
                    "ref": _check_id(body.bill_ref, "bill"),
                    "u": ws.user_id,
                    "name": (body.author_name or "").strip() or None,
                    "vis": body.visibility,
                    "body": body.body,
                    "scope": scope,
                    "keep_scope": "scope" not in body.model_fields_set,
                },
            )
        )
        .mappings()
        .one()
    )
    return _note_out(dict(row))


@router.put("/org/notes/{note_id}")
async def put_note(note_id: str, body: NoteIn, ws: WS, db: DbSession) -> dict:
    # Notes and mark-up (mk| notes) are open to team leaders on their own lists.
    await require_markup(db, ws, body.bill_ref)
    nid = _check_id(note_id, "note")
    prior = (
        (
            await db.execute(
                text(
                    "SELECT visibility, bill_ref, author_id, scope FROM org_bill_notes "
                    "WHERE tenant_key = :tk AND note_id = :id"
                ),
                {"tk": ws.tenant_key, "id": nid},
            )
        )
        .mappings()
        .first()
    )
    visible = await visible_lists(db, ws)
    if visible is not None:
        scope = note_scope(body.scope)
        if not is_general(scope) and not scope_allowed(visible, scope):
            raise HTTPException(
                status_code=403,
                detail={"code": "out_of_scope", "message": "This watch list is not in your scope."},
            )
        if prior and not note_allowed(
            visible,
            prior["scope"],
            on_lists=await bill_on_lists(db, ws.tenant_key, visible, prior["bill_ref"] or ""),
            own=prior["author_id"] == ws.user_id,
        ):
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "No such note."},
            )
    was = prior["visibility"] if prior else None
    # Moving a note off a bill is a change to that bill too: a team leader
    # needs both bills on their lists.
    if (
        prior
        and prior["author_id"] == ws.user_id
        and prior["bill_ref"]
        and prior["bill_ref"].lower() != body.bill_ref.lower()
    ):
        await require_markup(db, ws, prior["bill_ref"])
    out = await _write_note(db, ws, nid, body)
    # A personal note is its author's own; only notes the organization reads,
    # or read until this change, are logged.
    if "organization" in (was, body.visibility):
        await _audit(
            db, ws, "note.set", "note", note_id,
            {"bill": body.bill_ref, "visibility": body.visibility, "scope": out["scope"]},
        )
    await db.commit()
    return out


@router.delete("/org/notes/{note_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_note(note_id: str, ws: WS, db: DbSession) -> Response:
    cur = await _note_visible(db, ws, _check_id(note_id, "note"))
    if cur is None:
        raise HTTPException(
            status_code=404, detail={"code": "not_found", "message": "No such note."}
        )
    visible = await visible_lists(db, ws)
    if visible is not None and not note_allowed(
        visible,
        cur["scope"],
        on_lists=await bill_on_lists(db, ws.tenant_key, visible, cur["bill_ref"] or ""),
        own=cur["author_id"] == ws.user_id,
    ):
        raise HTTPException(
            status_code=404, detail={"code": "not_found", "message": "No such note."}
        )
    await require_markup(db, ws, cur["bill_ref"])
    if cur["author_id"] != ws.user_id and not ws.can("admin"):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "not_author",
                "message": "Only the person who wrote this note, or an admin, can delete it.",
            },
        )
    await delete_guard.guard_org_delete(
        db, tenant_key=ws.tenant_key, actor_id=ws.user_id, actor_role=ws.role,
        action="note.delete", object_type="note", object_id=note_id,
    )
    await db.execute(
        text("DELETE FROM org_bill_notes WHERE tenant_key = :tk AND note_id = :id"),
        {"tk": ws.tenant_key, "id": note_id},
    )
    if cur["visibility"] == "organization":
        await _audit(db, ws, "note.delete", "note", note_id, {"bill": cur["bill_ref"], "author": cur["author_id"]})
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Report branding
# ---------------------------------------------------------------------------

BRANDING_MAX = 700_000  # a logo kept as a data URL, plus the words


class DocIn(BaseModel):
    doc: dict
    revision: int | None = None


def _branding_out(r: dict) -> dict:
    return {
        "doc": r["doc"],
        "revision": r["revision"],
        "updated_at": _iso(r["updated_at"]),
        "updated_by": r["updated_by"],
    }


async def _write_branding(db: AsyncSession, ws: Workspace, body: DocIn) -> dict:
    raw = _size(body.doc, BRANDING_MAX)
    await _check_revision(
        db,
        "SELECT doc, revision, updated_at, updated_by FROM org_branding WHERE tenant_key = :tk",
        {"tk": ws.tenant_key},
        body.revision,
        _branding_out,
    )
    row = (
        (
            await db.execute(
                text(
                    """
                INSERT INTO org_branding (tenant_key, doc, created_by, updated_by)
                VALUES (:tk, CAST(:doc AS jsonb), :u, :u)
                ON CONFLICT (tenant_key) DO UPDATE SET doc = EXCLUDED.doc, updated_by = EXCLUDED.updated_by,
                  updated_at = now(), revision = org_branding.revision + 1
                RETURNING doc, revision, updated_at, updated_by
                """
                ),
                {"tk": ws.tenant_key, "doc": raw, "u": ws.user_id},
            )
        )
        .mappings()
        .one()
    )
    return _branding_out(dict(row))


@router.put("/org/branding", dependencies=[Depends(entitlements.require_feature("reports"))])
async def put_branding(body: DocIn, ws: WS, db: DbSession) -> dict:
    ws.require("admin")
    out = await _write_branding(db, ws, body)
    await _audit(db, ws, "branding.set", "branding", None)
    await db.commit()
    return out


@router.delete("/org/branding", dependencies=[Depends(entitlements.require_feature("reports"))], status_code=status.HTTP_204_NO_CONTENT)
async def delete_branding(ws: WS, db: DbSession) -> Response:
    ws.require("admin")
    await delete_guard.guard_org_delete(
        db, tenant_key=ws.tenant_key, actor_id=ws.user_id, actor_role=ws.role,
        action="branding.delete", object_type="branding", object_id=None,
    )
    await db.execute(text("DELETE FROM org_branding WHERE tenant_key = :tk"), {"tk": ws.tenant_key})
    await _audit(db, ws, "branding.delete", "branding", None)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Document collections: saved reports, feedback requests, experts, positions
# ---------------------------------------------------------------------------


def _txt(v: Any, most: int) -> str | None:
    return v.strip()[:most] or None if isinstance(v, str) else None


def _uuid_or_none(v: Any) -> str | None:
    try:
        return str(uuid.UUID(str(v))) if v else None
    except ValueError:
        return None


@dataclass(frozen=True)
class Collection:
    table: str
    key: str
    most: int
    cols: Callable[[dict], dict]
    # URL segment when it differs from the workspace key: /org/reports belongs to
    # the shared client reports (api/org_reports.py).
    feature: str
    path: str = ""


COLLECTIONS: dict[str, Collection] = {
    "reports": Collection(
        "org_saved_reports",
        "report_id",
        200_000,
        lambda d: {
            "title": _txt(d.get("title") or d.get("name"), 200),
            "kind": _txt(d.get("kind"), 40),
        },
        feature="reports",
        path="saved-reports",
    ),
    "feedback-requests": Collection(
        "org_feedback_requests",
        "request_id",
        DOC_MAX,
        lambda d: {
            "bill_ref": _txt(d.get("key"), 120),
            "review_id": _uuid_or_none(d.get("review_id")),
            "closed": bool(d.get("closed")),
        },
        feature="feedback",
    ),
    "experts": Collection(
        "org_experts",
        "expert_id",
        8_000,
        lambda d: {
            "name": _txt(d.get("name"), 120),
            "email": _txt(d.get("email"), 320),
            "role_label": _txt(d.get("role"), 120),
        },
        feature="feedback",
    ),
    "feedback-positions": Collection("org_feedback_positions", "bill_ref", 16_000, lambda d: {}, feature="feedback"),
}


def _row_out(c: Collection, r: dict) -> dict:
    return {
        "id": r[c.key],
        "doc": r["doc"],
        "revision": r["revision"],
        "created_by": r["created_by"],
        "updated_by": r["updated_by"],
        "updated_at": _iso(r["updated_at"]),
    }


def _coll_select(c: Collection) -> str:
    return f"SELECT {c.key}, doc, revision, created_by, updated_by, updated_at FROM {c.table} WHERE tenant_key = :tk"


def _request_ref(doc: Any) -> str | None:
    """The bill a feedback request is about."""
    if not isinstance(doc, dict):
        return None
    ref = doc.get("key") or doc.get("bill_ref")
    return ref if isinstance(ref, str) else None


async def _list_coll(
    db: AsyncSession, ws: Workspace, c: Collection, visible: frozenset[str] | None = None
) -> list[dict]:
    """A collection's rows. Left out: rows tied to operator-hidden bills and,
    for a scoped viewer, saved reports on any scope they do not read
    (doc.scopes / doc.scope, see sources.report_scopes and
    watch_list_scope.scope_allowed), feedback on bills outside their lists, and
    reviewers they did not add who were never asked about one of their bills."""
    extra_where = (
        " AND NOT bill_ref_is_hidden(bill_ref)"
        if c.table in ("org_feedback_requests", "org_feedback_positions")
        else ""
    )
    rows = (
        (
            await db.execute(
                text(_coll_select(c) + extra_where + f" ORDER BY updated_at DESC LIMIT {MAX_ROWS}"),
                {"tk": ws.tenant_key},
            )
        )
        .mappings()
        .all()
    )
    out = [_row_out(c, dict(r)) for r in rows]
    if c.table == "org_saved_reports" and not ws.can("editor"):
        # A dated meeting summary can span every list. Preserve the live view's staff boundary.
        out = [r for r in out if not (isinstance(r["doc"].get("edition"), dict)
                                     and r["doc"]["edition"].get("meeting"))]
    if c.table == "org_saved_reports" and visible is not None:
        from ..org_mail import sources

        out = [
            r
            for r in out
            if all(scope_allowed(visible, s) for s in sources.report_scopes(r["doc"]))
        ]
    elif c.table == "org_feedback_requests" and out:
        refs = [
            v
            for r in out
            if isinstance(r["doc"], dict)
            for v in (r["doc"].get("key"), r["doc"].get("bill_ref"))
            if isinstance(v, str) and v.strip()
        ]
        hidden = await hidden_refs(db, refs)
        if hidden:
            out = [
                r
                for r in out
                if not isinstance(r["doc"], dict)
                or (r["doc"].get("key") not in hidden and r["doc"].get("bill_ref") not in hidden)
            ]
    elif c.table == "org_feedback_positions" and out:
        hidden = await hidden_refs(db, [r["id"] for r in out])
        if hidden:
            out = [r for r in out if r["id"] not in hidden]
    if visible is not None and c.table in ("org_feedback_requests", "org_feedback_positions"):
        # Reviewer feedback on a bill that is on none of a scoped viewer's lists stays out.
        on_lists = await bills_on_lists(db, ws.tenant_key, visible)
        by_request = c.table == "org_feedback_requests"
        out = [
            r
            for r in out
            if ref_key(_request_ref(r["doc"]) if by_request else r["id"]) in on_lists
        ]
    if visible is not None and c.table == "org_experts" and out:
        asked = await _asked_on(db, ws)
        out = [
            r
            for r, row in zip(out, rows, strict=True)
            if row["created_by"] == ws.user_id
            or str((r["doc"] or {}).get("email") or "").strip().lower() in asked
        ]
    return out


async def _asked_on(db: AsyncSession, ws: Workspace) -> set[str]:
    """Emails the organization asked to review a bill on the caller's lists."""
    rows = await db.execute(
        text(
            """
            SELECT DISTINCT lower(rr.email)
            FROM review_recipients rr
            JOIN review_requests r ON r.id = rr.request_id
            JOIN bills b ON b.id = r.bill_id
            JOIN sessions s ON s.id = b.session_id
            WHERE r.sender_tenant_key = :tk AND upper(s.code || ':' || b.bill_id) = ANY(:bills)
            """
        ),
        {"tk": ws.tenant_key, "bills": sorted(await caller_bills(db, ws) or ())},
    )
    return set(rows.scalars())


async def _write_coll(
    db: AsyncSession, ws: Workspace, c: Collection, item_id: str, body: DocIn
) -> dict:
    raw = _size(body.doc, c.most)
    await _check_revision(
        db,
        _coll_select(c) + f" AND {c.key} = :id",
        {"tk": ws.tenant_key, "id": item_id},
        body.revision,
        lambda r: _row_out(c, r),
    )
    extra = c.cols(body.doc)
    names = ", ".join(extra)
    binds = ", ".join(f":x_{k}" for k in extra)
    sets = "".join(f", {k} = EXCLUDED.{k}" for k in extra)
    row = (
        (
            await db.execute(
                text(
                    f"""
                INSERT INTO {c.table} (tenant_key, {c.key}, doc, created_by, updated_by{", " + names if extra else ""})
                VALUES (:tk, :id, CAST(:doc AS jsonb), :u, :u{", " + binds if extra else ""})
                ON CONFLICT (tenant_key, {c.key}) DO UPDATE SET doc = EXCLUDED.doc,
                  updated_by = EXCLUDED.updated_by, updated_at = now(), revision = {c.table}.revision + 1{sets}
                RETURNING {c.key}, doc, revision, created_by, updated_by, updated_at
                """
                ),
                {
                    "tk": ws.tenant_key,
                    "id": item_id,
                    "doc": raw,
                    "u": ws.user_id,
                    **{f"x_{k}": v for k, v in extra.items()},
                },
            )
        )
        .mappings()
        .one()
    )
    return _row_out(c, dict(row))


# ---------------------------------------------------------------------------
# Amendment alert routing
# ---------------------------------------------------------------------------


class AddedPerson(BaseModel):
    id: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=80)
    email: str = Field(default="", max_length=160)


class RoutingIn(BaseModel):
    default_level: Literal["now", "digest", "app"] = "digest"
    added: list[AddedPerson] = Field(default_factory=list, max_length=50)
    revision: int | None = None


class LevelIn(BaseModel):
    # null removes the person's own level, so the list's level applies.
    level: Literal["now", "digest", "app", "off"] | None = None


def _routing_out(r: dict, levels: dict[str, str]) -> dict:
    return {
        "list_id": r["list_id"],
        "default_level": r["default_level"],
        "added": r["added"] or [],
        "levels": levels,
        "revision": r["revision"],
        "updated_at": _iso(r["updated_at"]),
        "updated_by": r["updated_by"],
    }


_ROUTING_SQL = "SELECT list_id, default_level, added, revision, updated_at, updated_by FROM org_alert_routing WHERE tenant_key = :tk"


async def _levels(
    db: AsyncSession, ws: Workspace, list_id: str | None = None
) -> dict[str, dict[str, str]]:
    rows = (
        await db.execute(
            text(
                "SELECT list_id, person_key, level FROM org_alert_levels WHERE tenant_key = :tk"
                + (" AND list_id = :l" if list_id else "")
            ),
            {"tk": ws.tenant_key, **({"l": list_id} if list_id else {})},
        )
    ).all()
    out: dict[str, dict[str, str]] = {}
    for lid, who, lv in rows:
        out.setdefault(lid, {})[who] = lv
    return out


async def _write_routing(db: AsyncSession, ws: Workspace, list_id: str, body: RoutingIn) -> dict:
    await _check_revision(
        db,
        _ROUTING_SQL + " AND list_id = :l",
        {"tk": ws.tenant_key, "l": list_id},
        body.revision,
        lambda r: _routing_out(r, {}),
    )
    row = (
        (
            await db.execute(
                text(
                    """
                INSERT INTO org_alert_routing (tenant_key, list_id, default_level, added, created_by, updated_by)
                VALUES (:tk, :l, :lv, CAST(:added AS jsonb), :u, :u)
                ON CONFLICT (tenant_key, list_id) DO UPDATE SET default_level = EXCLUDED.default_level,
                  added = EXCLUDED.added, updated_by = EXCLUDED.updated_by, updated_at = now(),
                  revision = org_alert_routing.revision + 1
                RETURNING list_id, default_level, added, revision, updated_at, updated_by
                """
                ),
                {
                    "tk": ws.tenant_key,
                    "l": list_id,
                    "lv": body.default_level,
                    "added": json.dumps([p.model_dump() for p in body.added]),
                    "u": ws.user_id,
                },
            )
        )
        .mappings()
        .one()
    )
    return _routing_out(dict(row), (await _levels(db, ws, list_id)).get(list_id, {}))


@router.put("/org/alert-routing/{list_id}")
async def put_routing(list_id: str, body: RoutingIn, ws: WS, db: DbSession) -> dict:
    ws.require("editor")
    out = await _write_routing(db, ws, _check_id(list_id, "list"), body)
    await _audit(db, ws, "alert_routing.set", "list", list_id, {"fields": org_audit.fields(body)})
    await db.commit()
    return out


@router.delete("/org/alert-routing/{list_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_routing(list_id: str, ws: WS, db: DbSession) -> Response:
    ws.require("editor")
    clean_list = _check_id(list_id, "list")
    await delete_guard.guard_org_delete(
        db, tenant_key=ws.tenant_key, actor_id=ws.user_id, actor_role=ws.role,
        action="alert_routing.delete", object_type="list", object_id=clean_list,
    )
    for t in ("org_alert_routing", "org_alert_levels"):
        await db.execute(
            text(f"DELETE FROM {t} WHERE tenant_key = :tk AND list_id = :l"),
            {"tk": ws.tenant_key, "l": _check_id(list_id, "list")},
        )
    await _audit(db, ws, "alert_routing.delete", "list", list_id)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def own_person_key(ws: Workspace) -> str:
    return f"u:{ws.user_id}"


async def _write_level(
    db: AsyncSession, ws: Workspace, list_id: str, who: str, level: str | None
) -> None:
    if level is None:
        await db.execute(
            text(
                "DELETE FROM org_alert_levels WHERE tenant_key = :tk AND list_id = :l AND person_key = :p"
            ),
            {"tk": ws.tenant_key, "l": list_id, "p": who},
        )
        return
    await db.execute(
        text(
            """
            INSERT INTO org_alert_levels (tenant_key, list_id, person_key, level, updated_by)
            VALUES (:tk, :l, :p, :lv, :u)
            ON CONFLICT (tenant_key, list_id, person_key) DO UPDATE SET level = EXCLUDED.level,
              updated_by = EXCLUDED.updated_by, updated_at = now()
            """
        ),
        {"tk": ws.tenant_key, "l": list_id, "p": who, "lv": level, "u": ws.user_id},
    )


@router.put("/org/alert-routing/{list_id}/levels/{who}")
async def put_level(list_id: str, who: str, body: LevelIn, ws: WS, db: DbSession) -> dict:
    """One person's own level on one list. Anyone may set their own; an editor may set anyone's."""
    _check_id(list_id, "list")
    if not _PERSON.match(who or ""):
        raise HTTPException(status_code=400, detail={"code": "bad_id", "message": "invalid person"})
    if who != own_person_key(ws):
        ws.require("editor")
    # A viewer an admin scoped sets levels on their own lists only; another
    # list answers 404, the same as one that does not exist.
    await require_list_visible(db, ws, list_id)
    await _write_level(db, ws, list_id, who, body.level)
    await _audit(db, ws, "alert_level.set", "list", list_id, {"person": who, "level": body.level})
    await db.commit()
    return {"list_id": list_id, "person_key": who, "level": body.level}


# ---------------------------------------------------------------------------
# The whole workspace, in one read
# ---------------------------------------------------------------------------


async def _allowed_features(ws: Workspace) -> frozenset[str]:
    if entitlements.enforced():
        snapshot = await entitlements.lookup(ws.org_id, ws.user_id)
        # During an organization's plan outage the workspace still lists what
        # it had; each paid route checks the plan itself and fails closed.
        if snapshot is not None and not (
            ws.org_id and snapshot.source == entitlements.SOURCE_UNAVAILABLE
        ):
            return snapshot.allowed
    return entitlements.KEYS


async def read_workspace(db: AsyncSession, ws: Workspace) -> dict:
    """Everything in the workspace the caller reads. For a viewer an admin
    scoped to some lists, nothing tied to another list: its alert routing and
    levels, notes and saved reports scoped to it, and nothing on a bill that
    is on none of their lists except their own notes and notes filed under one
    of those lists."""
    allowed = await _allowed_features(ws)
    visible = await visible_lists(db, ws)
    on_lists = None if visible is None else await bills_on_lists(db, ws.tenant_key, visible)

    def readable(ref: str | None) -> bool:
        return on_lists is None or ref_key(ref) in on_lists

    notes = (
        (
            await db.execute(
                text(
                    f"SELECT {_NOTE_COLS} FROM org_bill_notes WHERE tenant_key = :tk "
                    "AND (visibility = 'organization' OR author_id = :u) ORDER BY updated_at DESC"
                ),
                {"tk": ws.tenant_key, "u": ws.user_id},
            )
        )
        .mappings()
        .all()
    )
    # A bill an operator hid (hide_bill) is left out of every read here; its rows
    # stay untouched and come back when the bill is restored.
    hidden = await hidden_refs(db, [r["bill_ref"] for r in notes])
    out: dict[str, Any] = {
        "workspace": ws.tenant_key,
        "role": ws.role,
        "notes": [
            _note_out(dict(r))
            for r in notes
            if r["bill_ref"] not in hidden
            and note_allowed(
                visible,
                r["scope"],
                on_lists=readable(r["bill_ref"]),
                own=r["author_id"] == ws.user_id,
            )
        ],
    }
    if "bills" in allowed:
        bills = (
            (
                await db.execute(
                    text(_BILL_SQL + f" ORDER BY updated_at DESC LIMIT {MAX_ROWS * 5}"),
                    {"tk": ws.tenant_key},
                )
            )
            .mappings()
            .all()
        )
        hidden_bills = await hidden_refs(db, [r["bill_ref"] for r in bills])
        out["bills"] = [
            _bill_out(dict(r))
            for r in bills
            if r["bill_ref"] not in hidden_bills and readable(r["bill_ref"])
        ]
    if "reports" in allowed:
        brand = (
            (
                await db.execute(
                    text(
                        "SELECT doc, revision, updated_at, updated_by FROM org_branding WHERE tenant_key = :tk"
                    ),
                    {"tk": ws.tenant_key},
                )
            )
            .mappings()
            .first()
        )
        out["branding"] = _branding_out(dict(brand)) if brand else None
    if "alerts" in allowed:
        routing = (await db.execute(text(_ROUTING_SQL), {"tk": ws.tenant_key})).mappings().all()
        levels = await _levels(db, ws)
        out["alert_routing"] = [
            _routing_out(dict(r), levels.get(r["list_id"], {}))
            for r in routing
            if allows(visible, r["list_id"])
        ]
        out["alert_levels"] = {k: v for k, v in levels.items() if allows(visible, k)}
    for name, c in COLLECTIONS.items():
        if c.feature not in allowed:
            continue
        # The app drops the copies it kept of reports that are no longer listed.
        held = name == "reports" and await report_access.restricted(db, ws)
        out[name.replace("-", "_")] = [] if held else await _list_coll(db, ws, c, visible)
    # Every hidden bill, so the app drops them from lists it keeps itself
    # (a watch list's saved copy, Yours, Today).
    out["hidden_bills"] = await all_hidden_refs(db)
    return out


@router.get("/org/workspace")
async def get_workspace_all(ws: WS, db: DbSession) -> dict:
    out = await read_workspace(db, ws)
    out["me"] = _me_out(ws, await org_name(db, ws))
    return out


# ---------------------------------------------------------------------------
# The one-time move into the workspace
# ---------------------------------------------------------------------------

POSITION_WORD = {p: p.capitalize() for p in POSITIONS}


class ImportNote(BaseModel):
    id: str
    bill_ref: str
    body: str = Field(max_length=NOTE_MAX)
    visibility: Literal["personal", "organization"] = "personal"
    scope: str | None = Field(default=None, max_length=120)


class ImportRouting(BaseModel):
    default_level: Literal["now", "digest", "app"] = "digest"
    added: list[AddedPerson] = Field(default_factory=list, max_length=50)
    levels: dict[str, Literal["now", "digest", "app", "off"]] = Field(default_factory=dict)


class ImportIn(BaseModel):
    # "device" (this browser's copy) or "account" (the person's own server copy)
    source: Literal["device", "account"] = "device"
    author_name: str | None = Field(default=None, max_length=120)
    bills: dict[str, BillIn] = Field(default_factory=dict)
    notes: list[ImportNote] = Field(default_factory=list, max_length=MAX_ROWS)
    branding: dict | None = None
    reports: dict[str, dict] = Field(default_factory=dict)
    feedback_requests: dict[str, dict] = Field(default_factory=dict)
    experts: dict[str, dict] = Field(default_factory=dict)
    feedback_positions: dict[str, dict] = Field(default_factory=dict)
    alert_routing: dict[str, ImportRouting] = Field(default_factory=dict)


async def _exists(
    db: AsyncSession, table: str, key: str | None, ws: Workspace, value: str | None
) -> bool:
    sql = f"SELECT 1 FROM {table} WHERE tenant_key = :tk" + (f" AND {key} = :v" if key else "")
    return (await db.execute(text(sql), {"tk": ws.tenant_key, "v": value})).first() is not None


@router.post("/org/workspace/import")
async def import_workspace(body: ImportIn, ws: WS, db: DbSession) -> dict:
    """Add what a person kept on their own (this device, or their personal
    account copy) to the workspace, without ever overwriting what is there.

    Running it twice changes nothing the second time:
    - a bill the workspace already has a position on keeps it; the person's
      different position becomes their personal note ("My earlier position: Support")
    - a note, report, feedback request, expert or routing the workspace already
      has (same id) is left alone
    - branding is added only when the workspace has none and the person is an admin
    - reports are left alone when the workspace keeps them with its admins
    """
    ws.require("editor")
    added: dict[str, int] = {}
    kept: dict[str, int] = {}

    def bump(d: dict, k: str) -> None:
        d[k] = d.get(k, 0) + 1

    allowed = await _allowed_features(ws)
    bills = body.bills if "bills" in allowed else {}
    for ref, b in bills.items():
        _check_id(ref, "bill")
        cur = (
            (
                await db.execute(
                    text(_BILL_SQL + " AND bill_ref = :ref"), {"tk": ws.tenant_key, "ref": ref}
                )
            )
            .mappings()
            .first()
        )
        if cur is None:
            await _write_bill(
                db, ws, ref, BillIn(**b.model_dump(exclude={"revision"}, exclude_unset=True))
            )
            bump(added, "bills")
            continue
        bump(kept, "bills")
        if b.position and cur["position"] and b.position != cur["position"]:
            nid = f"moved-{uuid.uuid5(uuid.NAMESPACE_URL, f'{ws.user_id}|{ref}').hex[:20]}"
            if not await _exists(db, "org_bill_notes", "note_id", ws, nid):
                await _write_note(
                    db,
                    ws,
                    nid,
                    NoteIn(
                        bill_ref=ref,
                        body=f"My earlier position: {POSITION_WORD[b.position]}",
                        visibility="personal",
                        author_name=body.author_name,
                    ),
                )
                bump(added, "notes")
    for n in body.notes:
        _check_id(n.id, "note")
        if await _exists(db, "org_bill_notes", "note_id", ws, n.id):
            bump(kept, "notes")
            continue
        await _write_note(
            db,
            ws,
            n.id,
            NoteIn(
                bill_ref=n.bill_ref,
                body=n.body,
                visibility=n.visibility,
                author_name=body.author_name,
                scope=n.scope,
            ),
        )
        bump(added, "notes")
    if body.branding and "reports" in allowed:
        if ws.can("admin") and not await _exists(db, "org_branding", None, ws, None):
            await _write_branding(db, ws, DocIn(doc=body.branding))
            bump(added, "branding")
        else:
            bump(kept, "branding")
    for name, c in COLLECTIONS.items():
        if c.feature not in allowed:
            continue
        rule = name in ("reports", "feedback-requests") and await report_access.restricted(db, ws)
        for item_id, doc in getattr(body, name.replace("-", "_")).items():
            _check_id(item_id)
            held = rule and (name == "reports" or _asks_outside(doc) is not None)
            if held or await _exists(db, c.table, c.key, ws, item_id):
                bump(kept, name)
                continue
            await _write_coll(db, ws, c, item_id, DocIn(doc=doc))
            bump(added, name)
    routing = body.alert_routing if "alerts" in allowed else {}
    for list_id, r in routing.items():
        _check_id(list_id, "list")
        if not await _exists(db, "org_alert_routing", "list_id", ws, list_id):
            await _write_routing(
                db, ws, list_id, RoutingIn(default_level=r.default_level, added=r.added)
            )
            bump(added, "alert_routing")
        else:
            bump(kept, "alert_routing")
        have = (await _levels(db, ws, list_id)).get(list_id, {})
        for who, lv in r.levels.items():
            if _PERSON.match(who) and who not in have:
                await _write_level(db, ws, list_id, who, lv)
    await db.execute(
        text(
            "INSERT INTO org_moves (tenant_key, clerk_user_id, source, counts) VALUES (:tk, :u, :s, CAST(:c AS jsonb))"
        ),
        {
            "tk": ws.tenant_key,
            "u": ws.user_id,
            "s": body.source,
            "c": json.dumps({"added": added, "kept": kept}),
        },
    )
    await _audit(db, ws, "workspace.import", "workspace", None, {"source": body.source, "added": added})
    await db.commit()
    return {"added": added, "kept": kept}


class MemberEdition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    list_id: str = Field(min_length=1, max_length=100)
    content: str = Field(min_length=1, max_length=150000)
    count: int = Field(default=0, ge=0, le=500)


@router.post(
    "/org/saved-reports/edition",
    dependencies=[
        Depends(entitlements.require_feature("reports")),
        Depends(report_access.require_report_access),
    ],
)
async def save_member_edition(body: MemberEdition, ws: WS, db: DbSession) -> dict:
    """Create a plain, single-list snapshot. No template, schedule, recipients or overwrite."""
    await require_assignment(db, ws, body.list_id)
    label = await db.scalar(text("SELECT label FROM tenant_watch_groups "
                                 "WHERE tenant_key=:tk AND watchlist_id=:id"),
                            {"tk": ws.tenant_key, "id": body.list_id})
    if label is None:
        raise HTTPException(404, "Unknown list.")
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:tk))"), {"tk": ws.tenant_key})
    if await db.scalar(text("SELECT count(*) FROM org_saved_reports WHERE tenant_key=:tk"),
                       {"tk": ws.tenant_key}) >= 200:
        raise HTTPException(413, "Saved reports is full.")
    now = datetime.now(UTC)
    day = now.astimezone(ZoneInfo("America/Chicago")).date()
    friday = day + timedelta(days=(4 - day.weekday()) % 7)
    item_id = "rpt-" + uuid.uuid4().hex
    doc = {
        "id": item_id, "kind": "weekly", "committee": True, "scope": body.list_id,
        "scopes": [body.list_id], "created": now.isoformat(), "at": now.isoformat(),
        "name": f"{label[:120]} · Member · Week ending {friday:%b %d, %Y}",
        "member": True,
        "edition": {"date": f"{day:%b %d, %Y}", "text": body.content, "count": body.count},
    }
    out = await _write_coll(db, ws, COLLECTIONS["reports"], item_id, DocIn(doc=doc))
    await _audit(db, ws, "saved_report.set", "saved_report", item_id, {"list": body.list_id})
    await db.commit()
    return out


def _asks_outside(doc: Any) -> tuple[str, str, set[str]] | None:
    """The part of a feedback request the reminder job mails from: the review,
    the due day and the people. None when it mails no one."""
    if not isinstance(doc, dict) or doc.get("closed") or not doc.get("review_id"):
        return None
    people = doc.get("people")
    rids = {
        str(p["rid"]).lower()
        for p in (people if isinstance(people, list) else [])
        if isinstance(p, dict) and p.get("rid")
    }
    return str(doc["review_id"]).lower(), str(doc.get("due") or ""), rids


async def _hold_requests(db: AsyncSession, ws: Workspace, c: Collection, item_id: str, doc: Any) -> None:
    """Reports kept with the admins: a member still logs answers and closes a
    request, but does not start one or change its due day or people."""
    new = _asks_outside(doc)
    if new is None or not await report_access.restricted(db, ws):
        return
    old = _asks_outside(
        await db.scalar(
            text(f"SELECT doc FROM {c.table} WHERE tenant_key = :tk AND {c.key} = :id"),
            {"tk": ws.tenant_key, "id": item_id},
        )
    )
    if old is None or new[:2] != old[:2] or not new[2] <= old[2]:
        raise report_access.refusal()


def _collection_routes(name: str, c: Collection) -> None:
    """GET /org/<path>, PUT and DELETE /org/<path>/{item_id}: one explicit path per collection."""
    deps = [Depends(entitlements.require_feature(c.feature))]
    if name == "reports":
        deps.append(Depends(report_access.require_report_access))
    seg = c.path or name
    # saved_report, feedback_request, expert, feedback_position
    event = (c.path or name).removesuffix("s").replace("-", "_")

    async def list_items(ws: WS, db: DbSession) -> dict:
        return {"items": await _list_coll(db, ws, c, await visible_lists(db, ws))}

    async def put_item(item_id: str, body: DocIn, ws: WS, db: DbSession) -> dict:
        ws.require("editor")
        if name == "feedback-requests":
            await _hold_requests(db, ws, c, _check_id(item_id), body.doc)
        out = await _write_coll(db, ws, c, _check_id(item_id), body)
        await _audit(db, ws, f"{event}.set", event, item_id)
        await db.commit()
        return out

    async def delete_item(item_id: str, ws: WS, db: DbSession) -> Response:
        ws.require("editor")
        clean_id = _check_id(item_id)
        await delete_guard.guard_org_delete(
            db, tenant_key=ws.tenant_key, actor_id=ws.user_id, actor_role=ws.role,
            action=f"{event}.delete", object_type=event, object_id=clean_id,
        )
        await db.execute(
            text(f"DELETE FROM {c.table} WHERE tenant_key = :tk AND {c.key} = :id"),
            {"tk": ws.tenant_key, "id": clean_id},
        )
        await _audit(db, ws, f"{event}.delete", event, item_id)
        await db.commit()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    router.add_api_route(f"/org/{seg}", list_items, dependencies=deps, methods=["GET"], name=f"list_{name}")
    router.add_api_route(f"/org/{seg}/{{item_id}}", put_item, dependencies=deps, methods=["PUT"], name=f"put_{name}")
    router.add_api_route(
        f"/org/{seg}/{{item_id}}",
        delete_item,
        dependencies=deps,
        methods=["DELETE"],
        name=f"delete_{name}",
        status_code=status.HTTP_204_NO_CONTENT,
    )


for _name, _c in COLLECTIONS.items():
    _collection_routes(_name, _c)
