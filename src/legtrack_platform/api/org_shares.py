"""Sharing a bill with teammates, and telling a watch list's people about a new bill.

    POST /api/org/shares                          member: email a bill to teammates, keep a record
    GET  /api/org/shares                          member: the organization's shares (?ref=, newest first)
    POST /api/org/lists/{list_id}/notify-added    editor: email a list's people about a bill just added

Always the session's active organization; a personal workspace, or a session
whose membership Clerk cannot confirm, gets 403 org_required. Reads and writes
are scoped to that organization's workspace key and nothing else.

Every message goes through org_mail's send path (send.deliver) with every gate
on it: kill switch, suppressions, dry run, ORG_MAIL_ONLY_TO. Anyone walled off
from the organization (org_restricted_users) gets nothing. Links into the app
are `?go=/bill/<key>`: enterprise link rewriters mangle "#".

Who hears about a bill added to a watch list: the people the request names
(the list's leads), the people added to the list's routing
(org_alert_routing.added) and the members with their own level on the list
(org_alert_levels), each only at an email level (now or digest; never app or
off). Never the person who added it. One email per person, list, bill and
UTC day.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import rate_limits
from ..auth import get_clerk_claims
from ..db import get_session
from ..email_links import normalize_email
from ..org_mail import recipients, sources, templates
from ..org_mail.recipients import RecipientIn
from ..org_mail.send import DELIVERED, Message, deliver
from ..org_mail.send import mode as mail_mode
from ..org_roles import Workspace, workspace_for

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]

NO_STORE = {"Cache-Control": "private, no-store"}


def _no_store(response: Response) -> None:
    response.headers.update(NO_STORE)


router = APIRouter(tags=["org-shares"], dependencies=[Depends(_no_store)])

MAX_SHARE_RECIPIENTS = 25
MAX_NOTIFY_RECIPIENTS = 50
SHARE_WINDOW_S, SHARES_PER_WINDOW = 600.0, 20
NOTIFY_WINDOW_S, NOTIFIES_PER_WINDOW = 600.0, 60
REF_RE = re.compile(r"^[a-z][a-z_]{0,30}:[A-Za-z0-9:_.\-]{1,160}$")
LIST_ID = r"^[A-Za-z0-9_.:-]{1,160}$"
EMAIL_LEVELS = ("now", "digest")


def _err(code: int, key: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=code, detail={"code": key, "message": message}, headers=NO_STORE
    )


async def _member(claims: Claims) -> Workspace:
    ws = await workspace_for(claims)
    if not ws.is_org or not ws.membership_verified:
        raise _err(403, "org_required", "Sharing with teammates needs an organization.")
    return ws


async def _editor(claims: Claims) -> Workspace:
    ws = await _member(claims)
    ws.require("editor")
    return ws


Member = Annotated[Workspace, Depends(_member)]
Editor = Annotated[Workspace, Depends(_editor)]


def bill_key(ref: str) -> str | None:
    """'2027R:HB1001' for 'bill:2027R:HB1001' or '2027r:hb1001'; None when not a bill."""
    raw = ref.strip()
    if raw.lower().startswith("bill:"):
        raw = raw[5:]
    key = raw.upper()
    return key if sources.KEY_RE.match(key) else None


def bill_link(key: str | None) -> str:
    return templates.app_url(f"#/bill/{quote(key, safe=':')}") if key else templates.app_url()


async def bill_title(db: AsyncSession, key: str | None) -> str | None:
    if not key:
        return None
    session, bill_id = key.split(":")
    row = (
        await db.execute(
            text(
                "SELECT coalesce(b.plain_caption, b.title) FROM bills b "
                "JOIN sessions s ON s.id = b.session_id WHERE s.code = :s AND b.bill_id = :b"
            ),
            {"s": session, "b": bill_id},
        )
    ).scalar()
    return recipients.clean_line(row, 400)


def _roster_id(o: sources.Owner, email: str, user_id: str | None) -> str | None:
    """The recipient's Clerk user id: the one given if it is on the roster, else matched by address."""
    ids = {str(m.get("user_id")): m for m in o.members}
    if user_id and user_id in ids:
        return user_id
    for m in o.members:
        if normalize_email(str(m.get("email") or "")) == email:
            return str(m.get("user_id"))
    return None


def _share_out(r: Any) -> dict:
    return {
        "id": str(r["id"]),
        "ref": r["ref"],
        "bill_title": r["bill_title"],
        "note": r["note"],
        "sender_user_id": r["sender_user_id"],
        "sender_name": r["sender_name"],
        "recipient_email": r["recipient_email"],
        "recipient_name": r["recipient_name"],
        "recipient_user_id": r["recipient_user_id"],
        "mail_status": r["mail_status"],
        "created_at": r["created_at"].isoformat(),
    }


# ---------------------------------------------------------------------------
# Shares
# ---------------------------------------------------------------------------


class ShareIn(BaseModel):
    ref: str = Field(min_length=1, max_length=200)
    bill_title: str | None = Field(default=None, max_length=1000)
    recipients: list[RecipientIn] = Field(max_length=200)
    note: str | None = Field(default=None, max_length=4000)


@router.post("/org/shares")
async def create_shares(body: ShareIn, ws: Member, db: DbSession) -> dict:
    ref = body.ref.strip()
    if not REF_RE.match(ref):
        raise _err(422, "bad_ref", "That is not something that can be shared.")
    key = bill_key(ref) if ref.lower().startswith("bill:") else None
    if ref.lower().startswith("bill:"):
        if key is None:
            raise _err(422, "bad_ref", "That is not a bill.")
        ref = f"bill:{key}"
    to = recipients.parse(body.recipients, MAX_SHARE_RECIPIENTS)
    rate_limits.hit(
        ("org_share", ws.user_id),
        SHARE_WINDOW_S,
        SHARES_PER_WINDOW,
        "You shared several times just now. Try again in a few minutes.",
    )
    title = recipients.clean_line(body.bill_title, 400) or await bill_title(db, key)
    note = recipients.clean(body.note, 2000)
    o = await sources.owner(db, ws.tenant_key)
    sender_name, sender_email = await recipients.sender(db, ws, o)
    label = key.split(":")[1] if key else "an item"
    link = bill_link(key)
    shares: list[dict] = []
    results: list[dict] = []
    for r in to:
        uid = _roster_id(o, r.email, r.user_id)
        if o.walled(r.email, uid):
            results.append({"email": r.email, "status": "walled"})
            continue
        if uid is None:
            results.append({"email": r.email, "status": "held" if o.hold_by_address else "not_member"})
            continue
        sid = uuid.uuid4()
        if False:
            st = "held"
        else:
            rendered = templates.teammate_share_email(
                to=r.email,
                first_name=recipients.first_name(r.name),
                sender_name=sender_name,
                org_name=o.org_name,
                label=label,
                bill_title=title,
                note=note,
                link=link,
            )
            st = await deliver(
                db,
                Message(
                    kind="teammate_share",
                    dedupe_key=f"teammate_share:{ws.tenant_key}:{sid}",
                    to=r.email,
                    subject=rendered.subject,
                    html=rendered.html,
                    text=rendered.text,
                    owner_key=ws.tenant_key,
                    org_id=ws.org_id,
                    org_name=o.org_name,
                    reply_to=sender_email,
                    items=[ref],
                    meta={"ref": ref, "share": str(sid), "by": ws.user_id},
                ),
            )
        row = (
            (
                await db.execute(
                    text(
                        """
                        INSERT INTO org_shares
                          (id, tenant_key, sender_user_id, sender_name, recipient_email,
                           recipient_name, recipient_user_id, ref, bill_title, note, mail_status)
                        VALUES (:id, :tk, :sender, :sname, :email, :rname, :ruid, :ref, :title,
                                :note, :st)
                        RETURNING *
                        """
                    ),
                    {
                        "id": sid,
                        "tk": ws.tenant_key,
                        "sender": ws.user_id,
                        "sname": sender_name,
                        "email": r.email,
                        "rname": r.name,
                        "ruid": uid,
                        "ref": ref,
                        "title": title,
                        "note": note,
                        "st": st,
                    },
                )
            )
            .mappings()
            .one()
        )
        await db.commit()
        shares.append(_share_out(row))
        results.append({"email": r.email, "status": st})
    return {
        "ok": True,
        "mode": mail_mode(),
        "shares": shares,
        "results": results,
        "sent_count": sum(1 for x in results if x["status"] in DELIVERED),
    }


@router.get("/org/shares")
async def list_shares(
    ws: Member,
    db: DbSession,
    ref: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
) -> dict:
    params: dict[str, Any] = {"tk": ws.tenant_key, "n": limit}
    where = "tenant_key = :tk"
    if ref:
        ref = ref.strip()
        key = bill_key(ref) if ref.lower().startswith("bill:") else None
        params["ref"] = f"bill:{key}" if key else ref
        where += " AND ref = :ref"
    rows = (
        (
            await db.execute(
                text(
                    f"SELECT * FROM org_shares WHERE {where} ORDER BY created_at DESC, id LIMIT :n"
                ),
                params,
            )
        )
        .mappings()
        .all()
    )
    return {"shares": [_share_out(r) for r in rows]}


# ---------------------------------------------------------------------------
# A bill added to a watch list
# ---------------------------------------------------------------------------


class NotifyAddedIn(BaseModel):
    list_name: str = Field(min_length=1, max_length=300)
    bill_ref: str = Field(min_length=1, max_length=200)
    bill_id: str | None = Field(default=None, max_length=20)
    bill_title: str | None = Field(default=None, max_length=1000)
    recipients: list[RecipientIn] | None = Field(default=None, max_length=200)


async def _list_people(
    db: AsyncSession, ws: Workspace, o: sources.Owner, list_id: str
) -> list[recipients.Recipient]:
    """The list's routed people and members at an email level."""
    routing = (
        (
            await db.execute(
                text(
                    "SELECT default_level, added FROM org_alert_routing "
                    "WHERE tenant_key = :tk AND list_id = :l"
                ),
                {"tk": ws.tenant_key, "l": list_id},
            )
        )
        .mappings()
        .first()
    )
    levels = {
        r[0]: r[1]
        for r in (
            await db.execute(
                text(
                    "SELECT person_key, level FROM org_alert_levels "
                    "WHERE tenant_key = :tk AND list_id = :l"
                ),
                {"tk": ws.tenant_key, "l": list_id},
            )
        ).all()
    }
    out: list[recipients.Recipient] = []
    if routing:
        default = routing["default_level"] or sources.LIST_DEF
        for p in routing["added"] if isinstance(routing["added"], list) else []:
            if not isinstance(p, dict):
                continue
            email = normalize_email(str(p.get("email") or ""))
            if not recipients.EMAIL_RE.match(email):
                continue
            if levels.get(str(p.get("id") or ""), default) in EMAIL_LEVELS:
                out.append(recipients.Recipient(email, recipients.clean_line(p.get("name"), 80)))
    for m in o.members:
        uid = str(m.get("user_id") or "")
        email = normalize_email(str(m.get("email") or ""))
        if uid and recipients.EMAIL_RE.match(email) and levels.get(f"u:{uid}") in EMAIL_LEVELS:
            out.append(recipients.Recipient(email, recipients.clean_line(m.get("name"), 80), uid))
    return out


async def _org_list_exists(db: AsyncSession, tenant_key: str, list_id: str) -> bool:
    row = (
        await db.execute(
            text(
                """
                SELECT 1 FROM tenant_watch_groups WHERE tenant_key = :tk AND watchlist_id = :l
                UNION ALL
                SELECT 1 FROM tenant_watch_subscriptions WHERE tenant_key = :tk AND watchlist_id = :l
                UNION ALL
                SELECT 1 FROM org_alert_routing WHERE tenant_key = :tk AND list_id = :l
                LIMIT 1
                """
            ),
            {"tk": tenant_key, "l": list_id},
        )
    ).first()
    return row is not None


@router.post("/org/lists/{list_id}/notify-added")
async def notify_added(
    list_id: Annotated[str, Path(pattern=LIST_ID)],
    body: NotifyAddedIn,
    ws: Editor,
    db: DbSession,
) -> dict:
    key = bill_key(body.bill_ref)
    if key is None:
        raise _err(422, "bad_ref", "That is not a bill.")
    ref = f"bill:{key}"
    explicit = (
        recipients.parse(body.recipients, MAX_NOTIFY_RECIPIENTS) if body.recipients else []
    )
    if not await _org_list_exists(db, ws.tenant_key, list_id):
        raise _err(404, "list_not_found", "That watch list does not exist.")
    rate_limits.hit(("list_notify", ws.user_id), NOTIFY_WINDOW_S, NOTIFIES_PER_WINDOW)
    o = await sources.owner(db, ws.tenant_key)
    adder_name, adder_email = await recipients.sender(db, ws, o)
    me = {normalize_email(adder_email or "")} | {
        normalize_email(str(m.get("email") or ""))
        for m in o.members
        if m.get("user_id") == ws.user_id
    }
    me.discard("")
    people: dict[str, recipients.Recipient] = {}
    results: list[dict] = []
    # Explicit request recipients must be on the org roster (prevents open-relay spam to arbitrary
    # external addresses; configured external contacts arrive via saved org_alert_routing.added).
    verified_explicit: list[recipients.Recipient] = []
    for r in explicit:
        if r.email in me:
            continue
        uid = _roster_id(o, r.email, r.user_id)
        if uid is None:
            results.append({"email": r.email, "status": "held" if o.hold_by_address else "not_member"})
            continue
        verified_explicit.append(recipients.Recipient(r.email, r.name, uid))
    for r in [*verified_explicit, *await _list_people(db, ws, o, list_id)]:
        if r.email in me:
            continue
        prev = people.get(r.email)
        if prev is None:
            people[r.email] = r
        else:
            prev.name = prev.name or r.name
            prev.user_id = prev.user_id or r.user_id
    bill_id = recipients.clean_line(body.bill_id, 20) or key.split(":")[1]
    title = recipients.clean_line(body.bill_title, 400) or await bill_title(db, key)
    list_name = recipients.clean_line(body.list_name, 120) or "your watch list"
    link = bill_link(key)
    day = datetime.now(UTC).date().isoformat()
    for r in list(people.values())[: MAX_NOTIFY_RECIPIENTS * 2]:
        uid = r.user_id or _roster_id(o, r.email, None)
        if o.walled(r.email, uid):
            results.append({"email": r.email, "status": "walled"})
            continue
        if o.hold_by_address and uid is None:
            results.append({"email": r.email, "status": "held"})
            continue
        rendered = templates.watchlist_added_email(
            to=r.email,
            first_name=recipients.first_name(r.name),
            adder_name=adder_name,
            org_name=o.org_name,
            list_name=list_name,
            bill_id=bill_id,
            bill_title=title,
            link=link,
        )
        st = await deliver(
            db,
            Message(
                kind="watchlist_bill_added",
                dedupe_key=f"watchlist_bill_added:{ws.tenant_key}:{list_id}:{ref}:{r.email}:{day}",
                to=r.email,
                subject=rendered.subject,
                html=rendered.html,
                text=rendered.text,
                owner_key=ws.tenant_key,
                org_id=ws.org_id,
                org_name=o.org_name,
                reply_to=adder_email,
                items=[ref],
                meta={"list": list_id, "ref": ref, "by": ws.user_id},
            ),
        )
        results.append({"email": r.email, "status": st})
    return {
        "ok": True,
        "mode": mail_mode(),
        "results": results,
        "sent_count": sum(1 for x in results if x["status"] in DELIVERED),
    }
