"""Connect an organization's Constant Contact, and make draft campaigns from approved reports.

Routes (signed in, active organization, unless noted):

    GET    /api/org/constant-contact                     enabled? connected? confirmed senders
    POST   /api/org/constant-contact/connect             the authorize address (organization admins)
    DELETE /api/org/constant-contact                     disconnect (organization admins)
    GET    /api/constant-contact/callback                no login: Constant Contact sends the browser here
    GET    /api/org/reports/{id}/constant-contact        drafts already made from this report
    POST   /api/org/reports/{id}/constant-contact        make a draft from an approved report

Draft only. Nothing here sends, schedules or test-sends, and nothing reads or
writes contacts; see constant_contact.guard_request. A person opens Constant
Contact, picks the recipients and sends it there.
"""

from __future__ import annotations

import logging
import re
import secrets
from datetime import UTC, datetime
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import constant_contact as cc
from .. import email_layout, org_audit
from ..auth import active_org_id, drop_restricted_org, get_clerk_claims
from ..config import get_settings
from ..db import get_session
from ..org_roles import RANK, clerk_member_role
from ..report_access import require_report_access
from .org_reports import ORG_PREFIX, _doc, _member, _name, _one, _readable, org_owner

logger = logging.getLogger(__name__)

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]

router = APIRouter(tags=["constant-contact"])

_EMAIL = re.compile(r"^[^\s@,]+@[^\s@,]+\.[^\s@,]+$")


def http_client() -> httpx.AsyncClient:
    """Constant Contact's HTTP client. Tests replace it with a mock transport."""
    return httpx.AsyncClient()


def _config(owner: str | None = None) -> cc.Config:
    """The setup, or 404 when it is off, or off for this organization (CONSTANT_CONTACT_ORGS)."""
    config = cc.config_from(get_settings())
    if config is None or (owner is not None and not config.allows(owner)):
        raise HTTPException(
            404, {"code": "cc_off", "message": "Constant Contact is not set up on this server."}
        )
    return config


def _fail(e: cc.ConstantContactError) -> HTTPException:
    return HTTPException(e.status, {"code": e.code, "message": e.message})


async def _access(db: AsyncSession, config: cc.Config, owner: str, http: httpx.AsyncClient) -> str:
    """A live access token, refreshed under a row lock.

    Constant Contact rotates refresh tokens, so two refreshes at once would
    leave one holding a dead token; the lock makes the second wait and reuse.
    """
    row = (
        await db.execute(
            text(
                "SELECT access_token_enc, refresh_token_enc, expires_at FROM org_constant_contact "
                "WHERE tenant_key = :tk FOR UPDATE"
            ),
            {"tk": owner},
        )
    ).first()
    if row is None:
        await db.rollback()
        raise cc.ConstantContactError(409, "cc_not_connected", "Connect Constant Contact first.")
    try:
        if row.expires_at - datetime.now(UTC) > cc.REFRESH_EARLY:
            token = cc.unseal(config, owner, row.access_token_enc)
            await db.commit()
            return token
        refresh_token = cc.unseal(config, owner, row.refresh_token_enc)
    except Exception:
        await db.rollback()
        logger.warning("constant contact token could not be read; reconnect needed")
        raise cc.ConstantContactError(
            409, "cc_reconnect", "Constant Contact access ended. Connect again."
        ) from None
    try:
        t = await cc.refresh(config, refresh_token, http)
    except cc.ConstantContactError:
        await db.rollback()
        raise
    await db.execute(
        text(
            "UPDATE org_constant_contact SET access_token_enc = :a, refresh_token_enc = :r, "
            "expires_at = :e, updated_at = now() WHERE tenant_key = :tk"
        ),
        {
            "a": cc.seal(config, owner, t.access_token),
            "r": cc.seal(config, owner, t.refresh_token),
            "e": t.expires_at,
            "tk": owner,
        },
    )
    await db.commit()
    return t.access_token


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------


@router.get("/org/constant-contact")
async def status(claims: Claims, db: DbSession) -> dict:
    owner = org_owner(claims)
    ws = await _member(claims)
    config = cc.config_from(get_settings())
    if config is None or not config.allows(owner):
        return {"enabled": False}
    row = (
        await db.execute(
            text("SELECT connected_at FROM org_constant_contact WHERE tenant_key = :tk"),
            {"tk": owner},
        )
    ).first()
    out: dict[str, Any] = {
        "enabled": True,
        "can_connect": ws.can("admin"),
        "connected": row is not None,
    }
    if row is None:
        return out
    out["connected_at"] = row.connected_at.isoformat()
    async with http_client() as http:
        try:
            out["senders"] = await cc.senders(http, await _access(db, config, owner, http))
        except cc.ConstantContactError as e:
            # Still connected as far as we know; say what is wrong instead of failing the page.
            out["senders"] = None
            out["problem"] = {"code": e.code, "message": e.message}
    return out


@router.post("/org/constant-contact/connect")
async def connect(claims: Claims) -> dict:
    owner = org_owner(claims)
    await _member(claims, "admin")
    config = _config(owner)
    return {"url": cc.authorize_url(config, cc.connect_state(config, owner, claims["sub"]))}


@router.delete("/org/constant-contact")
async def disconnect(claims: Claims, db: DbSession) -> dict:
    owner = org_owner(claims)
    ws = await _member(claims, "admin")
    config = _config()
    row = (
        await db.execute(
            text(
                "DELETE FROM org_constant_contact WHERE tenant_key = :tk RETURNING refresh_token_enc"
            ),
            {"tk": owner},
        )
    ).first()
    if row is not None:
        await org_audit.record(db, owner, ws.user_id, "constant_contact.disconnect", role=ws.role)
    await db.commit()
    if row is not None:
        try:
            refresh_token = cc.unseal(config, owner, row.refresh_token_enc)
        except Exception:
            refresh_token = None
        if refresh_token:
            async with http_client() as http:
                await cc.revoke(config, refresh_token, http)
    return {"enabled": True, "connected": False, "can_connect": True}


@router.get("/constant-contact/callback", include_in_schema=False)
async def callback(
    db: DbSession,
    code: Annotated[str | None, Query(max_length=2048)] = None,
    state: Annotated[str | None, Query(max_length=2048)] = None,
    error: Annotated[str | None, Query(max_length=200)] = None,
) -> RedirectResponse:
    config = _config()
    sep = "&" if "?" in config.return_url else "?"

    def back(result: str) -> RedirectResponse:
        r = RedirectResponse(f"{config.return_url}{sep}constantContact={result}", status_code=302)
        r.headers["cache-control"] = "private, no-store"
        return r

    try:
        owner, user, issued = cc.read_state(config, state)
    except cc.ConstantContactError:
        return back("error")
    if not config.allows(owner):
        return back("error")
    if error or not code:
        return back("declined")
    # The person who started must still be an admin there, and not walled off from it.
    org = owner.removeprefix(ORG_PREFIX)
    role = None
    if active_org_id(await drop_restricted_org(db, {"sub": user, "org_id": org})):
        role = await clerk_member_role(org, user)
    if role is None or RANK[role] < RANK["admin"]:
        return back("error")
    # A state is good for one connection: refuse it once a connect has finished after it was issued.
    done = (
        await db.execute(
            text(
                "SELECT 1 FROM org_constant_contact WHERE tenant_key = :tk "
                "AND connected_at >= to_timestamp(:at)"
            ),
            {"tk": owner, "at": issued},
        )
    ).first()
    if done is not None:
        return back("error")
    try:
        async with http_client() as http:
            t = await cc.exchange_code(config, code, http)
    except cc.ConstantContactError:
        return back("error")
    saved = await db.execute(
        text(
            "INSERT INTO org_constant_contact (tenant_key, access_token_enc, refresh_token_enc, expires_at, "
            " connected_by, connected_at, updated_at) VALUES (:tk, :a, :r, :e, :u, now(), now()) "
            "ON CONFLICT (tenant_key) DO UPDATE SET access_token_enc = EXCLUDED.access_token_enc, "
            " refresh_token_enc = EXCLUDED.refresh_token_enc, expires_at = EXCLUDED.expires_at, "
            " connected_by = EXCLUDED.connected_by, connected_at = now(), updated_at = now() "
            "WHERE org_constant_contact.connected_at < to_timestamp(:at) RETURNING tenant_key"
        ),
        {
            "tk": owner,
            "a": cc.seal(config, owner, t.access_token),
            "r": cc.seal(config, owner, t.refresh_token),
            "e": t.expires_at,
            "u": user,
            "at": issued,
        },
    )
    if saved.first() is None:
        # Another callback with this state got there first.
        await db.rollback()
        return back("error")
    await org_audit.record(db, owner, user, "constant_contact.connect")
    await db.commit()
    return back("connected")


# ---------------------------------------------------------------------------
# Drafts from reports
# ---------------------------------------------------------------------------


class DraftIn(BaseModel):
    from_email: str = Field(max_length=254)
    from_name: str = Field(max_length=100)
    subject: str | None = Field(default=None, max_length=200)
    author: str | None = Field(default=None, max_length=200)
    # Make another draft even though this revision already has one.
    again: bool = False


def _draft_wire(r: Any) -> dict:
    return {
        "campaign_id": r.campaign_id,
        "activity_id": r.activity_id,
        "name": r.campaign_name,
        "revision": r.revision,
        "made": {"by": r.made_by, "name": r.made_by_name, "at": r.made_at.isoformat()},
    }


async def _drafts(db: AsyncSession, owner: str, report_id: Any) -> list[dict]:
    rows = (
        await db.execute(
            text(
                "SELECT campaign_id, activity_id, campaign_name, revision, made_by, made_by_name, made_at "
                "FROM org_constant_contact_drafts WHERE tenant_key = :tk AND report_id = :r "
                "ORDER BY made_at DESC LIMIT 20"
            ),
            {"tk": owner, "r": report_id},
        )
    ).all()
    return [_draft_wire(r) for r in rows]


@router.get(
    "/org/reports/{report_id}/constant-contact", dependencies=[Depends(require_report_access)]
)
async def report_drafts(report_id: str, claims: Claims, db: DbSession) -> dict:
    owner = org_owner(claims)
    ws = await _member(claims)
    _config(owner)
    row = await _one(db, owner, report_id)
    await _readable(db, ws, row.scope_key)
    return {"drafts": await _drafts(db, owner, row.id)}


@router.post(
    "/org/reports/{report_id}/constant-contact",
    status_code=201,
    dependencies=[Depends(require_report_access)],
)
async def make_draft(report_id: str, body: DraftIn, claims: Claims, db: DbSession) -> Any:
    owner = org_owner(claims)
    ws = await _member(claims, "editor")
    config = _config(owner)
    row = await _one(db, owner, report_id)
    if row.status != "approved":
        raise HTTPException(
            409, {"code": "not_approved", "message": "Approve the report before making a draft."}
        )
    from_email = body.from_email.strip()
    from_name = re.sub(r"\s+", " ", body.from_name).strip()
    if not _EMAIL.match(from_email):
        raise HTTPException(
            400, {"code": "bad_sender", "message": "Choose a confirmed sender address."}
        )
    if not from_name:
        raise HTTPException(
            400, {"code": "bad_from_name", "message": "Add the name the email comes from."}
        )
    if not body.again:
        existing = [d for d in await _drafts(db, owner, row.id) if d["revision"] == row.revision]
        if existing:
            return {"draft": existing[0], "existing": True}
    doc = _doc(row)
    when = (row.period_end or row.approved_at.astimezone(UTC).date()).isoformat()
    # Constant Contact wants unique campaign names (80 characters at most): the report, its
    # revision and a random tag keep each one apart.
    name = f"{row.title[:48]} {when} ({str(row.id)[:6]}.{row.revision}.{secrets.token_hex(3)})"
    subject = re.sub(r"\s+", " ", body.subject or "").strip() or row.title
    layout = await email_layout.load(db, owner)
    try:
        async with http_client() as http:
            token = await _access(db, config, owner, http)
            confirmed = await cc.senders(http, token)
            # A Campaign Creator cannot list senders; Constant Contact still refuses an unconfirmed one on create.
            if confirmed is not None and from_email.lower() not in {s.lower() for s in confirmed}:
                raise cc.ConstantContactError(
                    400, "bad_sender", "That sender is not confirmed in Constant Contact."
                )
            campaign, activity = await cc.create_draft(
                http,
                token,
                name=name,
                subject=subject,
                from_name=from_name,
                from_email=from_email,
                body_html=cc.report_email_html(doc, layout),
                head_html=email_layout.HEAD if layout else "",
            )
    except cc.ConstantContactError as e:
        raise _fail(e) from None
    saved = await db.execute(
        text(
            "INSERT INTO org_constant_contact_drafts (tenant_key, report_id, revision, campaign_id, activity_id, "
            " campaign_name, made_by, made_by_name) VALUES (:tk, :r, :rev, :c, :a, :n, :u, :un) "
            "RETURNING campaign_id, activity_id, campaign_name, revision, made_by, made_by_name, made_at"
        ),
        {
            "tk": owner,
            "r": row.id,
            "rev": row.revision,
            "c": campaign,
            "a": activity,
            "n": name,
            "u": ws.user_id,
            "un": _name(body.author),
        },
    )
    draft = _draft_wire(saved.one())
    await org_audit.record(
        db,
        owner,
        ws.user_id,
        "constant_contact.draft",
        role=ws.role,
        object_type="report",
        object_id=row.id,
        detail={"revision": row.revision, "campaign_id": campaign},
    )
    await db.commit()
    return {"draft": draft, "existing": False}
