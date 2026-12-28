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
UTC day. An optional `note` on the request (the adder's reason) is trimmed and
shown in the email as a callout under the bill line.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import lead_provisioning, org_audit, rate_limits, report_access
from ..auth import get_clerk_claims
from ..config import get_settings
from ..db import get_session
from ..email_links import normalize_email
from ..org_mail import recipients, sources, templates
from ..org_mail.recipients import RecipientIn
from ..org_mail.send import DELIVERED, Message, deliver
from ..org_mail.send import mode as mail_mode
from ..org_roles import Workspace, workspace_for
from ..team_roles import caller_bills
from ..visibility import hidden_refs

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]

logger = logging.getLogger(__name__)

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


NOTE_REFUSED = "Your organization keeps notes in email with its admins. Send it without the note."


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
                "JOIN sessions s ON s.id = b.session_id "
                "WHERE s.code = :s AND b.bill_id = :b AND NOT bill_is_hidden(b.id)"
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
        if await hidden_refs(db, [key]):
            raise _err(404, "not_found", "That bill is not in the record.")
    to = recipients.parse(body.recipients, MAX_SHARE_RECIPIENTS)
    rate_limits.hit(
        ("org_share", ws.user_id),
        SHARE_WINDOW_S,
        SHARES_PER_WINDOW,
        "You shared several times just now. Try again in a few minutes.",
    )
    note = recipients.clean(body.note, 2000)
    # Reports kept with the admins: a member still points a teammate to a bill,
    # with the record's own title and no words of their own.
    held = await report_access.restricted(db, ws)
    if held and note:
        raise report_access.refusal(NOTE_REFUSED)
    title = (None if held else recipients.clean_line(body.bill_title, 400)) or await bill_title(
        db, key
    )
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
    """The organization's shares, newest first. A viewer an admin scoped to some
    lists gets those on their bills, and those they sent or were sent."""
    params: dict[str, Any] = {"tk": ws.tenant_key, "n": limit}
    where = "tenant_key = :tk AND (lower(ref) NOT LIKE 'bill:%' OR NOT bill_ref_is_hidden(ref))"
    if ref:
        ref = ref.strip()
        key = bill_key(ref) if ref.lower().startswith("bill:") else None
        params["ref"] = f"bill:{key}" if key else ref
        where += " AND ref = :ref"
    bills = await caller_bills(db, ws)
    if bills is not None:
        params |= {"bills": sorted(bills), "me": ws.user_id}
        where += (
            " AND (sender_user_id = :me OR recipient_user_id = :me "
            "OR (lower(ref) LIKE 'bill:%' AND upper(substr(ref, 6)) = ANY(:bills)))"
        )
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
    # Who put the bill on the list: a person ("manual"), a person accepting a
    # suggestion ("suggestion"), or the app by itself ("ai", "system",
    # "import"), which never emails anyone.
    origin: Literal["manual", "suggestion", "ai", "system", "import"] = "manual"
    # Why the admin added it, for the list's people. Trimmed to NOTIFY_NOTE_MAX
    # and shown as a callout in the email; blank is the same as none.
    note: str | None = Field(default=None, max_length=4000)


# The most of an add's note the email carries.
NOTIFY_NOTE_MAX = 1000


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


async def _list_label(db: AsyncSession, tenant_key: str, list_id: str) -> str | None:
    """The list's name as the workspace saved it."""
    return await db.scalar(
        text(
            "SELECT coalesce("
            "(SELECT label FROM tenant_watch_groups WHERE tenant_key = :tk AND watchlist_id = :l), "
            "(SELECT max(watchlist_label) FROM tenant_watch_subscriptions "
            " WHERE tenant_key = :tk AND watchlist_id = :l))"
        ),
        {"tk": tenant_key, "l": list_id},
    )


# Who put a bill on a list. Only a person's add, or a person accepting a
# suggestion, ever emails anyone; an AI or system add never does.
HUMAN_ORIGINS = ("manual", "suggestion")
ORIGINS = (*HUMAN_ORIGINS, "ai", "system", "import")


@router.post("/org/lists/{list_id}/notify-added")
async def notify_added(
    list_id: Annotated[str, Path(pattern=LIST_ID)],
    body: NotifyAddedIn,
    ws: Editor,
    db: DbSession,
) -> dict:
    """Tell a list's people a person added a bill to it.

    The email waits LIST_ADD_NOTICE_DELAY_SECONDS (five minutes) and goes out
    only if the bill is still on the list then, so an add undone right away
    emails nobody. A second add of the same bill inside the wait is the same
    notice. An add the app made by itself (origin ai, system or import, such
    as a suggestion nobody accepted) emails nobody, and its audit entry names
    the system, not the signed-in person."""
    key = bill_key(body.bill_ref)
    if key is None:
        raise _err(422, "bad_ref", "That is not a bill.")
    explicit = (
        recipients.parse(body.recipients, MAX_NOTIFY_RECIPIENTS) if body.recipients else []
    )
    if not await _org_list_exists(db, ws.tenant_key, list_id):
        raise _err(404, "list_not_found", "That watch list does not exist.")
    rate_limits.hit(("list_notify", ws.user_id), NOTIFY_WINDOW_S, NOTIFIES_PER_WINDOW)
    if body.origin not in HUMAN_ORIGINS:
        await org_audit.record(
            db, ws.tenant_key, f"system:{body.origin}", "list.notice.skipped", role=None,
            object_type="list", object_id=list_id,
            detail={"bill": key, "origin": body.origin, "session_user": ws.user_id},
        )
        await db.commit()
        return {"ok": True, "mode": mail_mode(), "results": [], "sent_count": 0,
                "skipped": "not_added_by_a_person"}
    payload = {
        "list_name": body.list_name,
        "bill_id": body.bill_id,
        "bill_title": body.bill_title,
        "recipients": [
            {"email": r.email, "name": r.name, "user_id": r.user_id} for r in explicit
        ],
    }
    note = recipients.clean(body.note, NOTIFY_NOTE_MAX)
    if await report_access.restricted(db, ws):
        if note:
            raise report_access.refusal(NOTE_REFUSED)
        payload.update(
            list_name=await _list_label(db, ws.tenant_key, list_id), bill_id=None, bill_title=None
        )
    if note:
        payload["note"] = note
    if await hidden_refs(db, [key]):
        return {"ok": True, "mode": mail_mode(), "results": [], "sent_count": 0, "skipped": "hidden"}
    delay = get_settings().list_add_notice_delay_seconds
    if delay <= 0:
        if not await bill_on_list(db, ws.tenant_key, list_id, key):
            return {
                "ok": True,
                "mode": mail_mode(),
                "results": [],
                "sent_count": 0,
                "skipped": "not_on_list",
            }
        results = await _send_added(db, ws, list_id, key, payload)
        return {
            "ok": True,
            "mode": mail_mode(),
            "results": results,
            "sent_count": sum(1 for x in results if x["status"] in DELIVERED),
        }
    due = (
        await db.execute(
            text(
                """
                INSERT INTO org_list_add_notices
                    (id, tenant_key, list_id, bill_key, requested_by, origin, payload, due_at)
                VALUES (:id, :tk, :l, :k, :by, :o, CAST(:p AS jsonb),
                        now() + make_interval(secs => :d))
                ON CONFLICT (tenant_key, list_id, bill_key) WHERE status = 'pending'
                DO UPDATE SET
                    -- A second add inside the wait without a note keeps the first one's note.
                    payload = CASE WHEN EXCLUDED.payload -> 'note' IS NOT NULL THEN EXCLUDED.payload
                                   ELSE EXCLUDED.payload || jsonb_strip_nulls(jsonb_build_object(
                                        'note', org_list_add_notices.payload -> 'note')) END,
                    requested_by = EXCLUDED.requested_by,
                    origin = EXCLUDED.origin, updated_at = now()
                RETURNING due_at
                """
            ),
            {"id": uuid.uuid4(), "tk": ws.tenant_key, "l": list_id, "k": key, "by": ws.user_id,
             "o": body.origin, "p": json.dumps(payload), "d": float(delay)},
        )
    ).scalar_one()
    await db.commit()
    return {
        "ok": True,
        "mode": mail_mode(),
        "queued": True,
        "due_at": due.isoformat(),
        "results": [],
        "sent_count": 0,
    }


async def _already_announced(
    db: AsyncSession, tenant_key: str, list_id: str, key: str
) -> tuple[set[str], set[str]]:
    """Members already queued via the alert-policy watchlist_bill_added path for
    this (workspace, list, bill) in the last 24h so notify-added never double-emails."""
    rows = (
        await db.execute(
            text(
                """
                SELECT u.clerk_user_id, lower(coalesce(u.email, '')) AS email
                  FROM alert_events e
                  JOIN users u ON u.id = e.user_id
                  JOIN bills b ON b.id = e.bill_id
                  JOIN sessions se ON se.id = b.session_id
                 WHERE e.event_type = 'watchlist_bill_added'
                   AND e.payload ->> 'workspace' = :tk
                   AND e.payload ->> 'list_id' = :l
                   AND upper(se.code || ':' || b.bill_id) = :bk
                   AND e.created_at > now() - interval '24 hours'
                """
            ),
            {"tk": tenant_key, "l": list_id, "bk": key.upper()},
        )
    ).all()
    uids = {r.clerk_user_id for r in rows if r.clerk_user_id}
    emails = {r.email for r in rows if r.email}
    return uids, emails


async def _send_added(
    db: AsyncSession, ws: Workspace, list_id: str, key: str, payload: dict
) -> list[dict]:
    """Email the list's people that `ws.user_id` added bill `key` to the list."""
    ref = f"bill:{key}"
    explicit = [
        recipients.Recipient(
            normalize_email(str(x.get("email") or "")),
            recipients.clean_line(x.get("name"), 80),
            x.get("user_id") or None,
        )
        for x in payload.get("recipients") or []
        if isinstance(x, dict) and recipients.EMAIL_RE.match(normalize_email(str(x.get("email") or "")))
    ]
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
    # A request alone cannot authorize external mail. An assigned lead can
    # sign in without an invitation ticket. Keep other external mail gated.
    pending_leads: set[str] = set()
    routed = await _list_people(db, ws, o, list_id)
    # Reports kept with the admins (report_access.py), read again as this
    # sends: the notice may have waited, and the person may have changed role.
    held = await report_access.admin_only(db, ws.tenant_key)
    by_admin = held and o.is_admin(ws.user_id)
    if held and not by_admin:
        payload = {
            "list_name": await _list_label(db, ws.tenant_key, list_id),
        }
    external = {r.email for r in [*explicit, *routed] if not _roster_id(o, r.email, None)}
    if external and not o.hold_by_address:
        pending_leads = await lead_provisioning.notice_leads(db, ws.org_id or "", list_id, external)
    verified_explicit: list[recipients.Recipient] = []
    for r in explicit:
        if r.email in me:
            continue
        uid = _roster_id(o, r.email, None)
        if uid is None and r.email not in pending_leads:
            results.append({"email": r.email, "status": "held" if o.hold_by_address else "not_member"})
            continue
        verified_explicit.append(recipients.Recipient(r.email, r.name, uid))
    for r in [*verified_explicit, *routed]:
        if r.email in me:
            continue
        prev = people.get(r.email)
        if prev is None:
            people[r.email] = r
        else:
            prev.name = prev.name or r.name
            prev.user_id = prev.user_id or r.user_id
    bill_id = recipients.clean_line(payload.get("bill_id"), 20) or key.split(":")[1]
    title = recipients.clean_line(payload.get("bill_title"), 400) or await bill_title(db, key)
    list_name = recipients.clean_line(payload.get("list_name"), 120) or "your watch list"
    link = bill_link(key)
    pdf = official_pdf_url(key)
    muted = await muted_people(db, ws.tenant_key, key)
    announced_uids, announced_emails = await _already_announced(db, ws.tenant_key, list_id, key)
    day = datetime.now(UTC).date().isoformat()
    for r in list(people.values())[: MAX_NOTIFY_RECIPIENTS * 2]:
        uid = r.user_id or _roster_id(o, r.email, None)
        if o.walled(r.email, uid):
            results.append({"email": r.email, "status": "walled"})
            continue
        if o.hold_by_address and uid is None:
            results.append({"email": r.email, "status": "held"})
            continue
        if uid and uid in muted:
            results.append({"email": r.email, "status": "muted"})
            continue
        outside = uid is None and r.email not in pending_leads
        if held and not by_admin and outside:
            results.append({"email": r.email, "status": "admins_only"})
            continue
        if (uid and uid in announced_uids) or r.email in announced_emails:
            results.append({"email": r.email, "status": "deduped_policy"})
            continue
        cta = link
        if not uid and r.email in pending_leads:
            back = quote(f"/?go=/bill/{key}", safe="")
            cta = f"https://app.stategov.io/signin.html?back={back}"
        rendered = templates.watchlist_added_email(
            to=r.email,
            first_name=recipients.first_name(r.name),
            adder_name=adder_name,
            org_name=o.org_name,
            list_name=list_name,
            bill_id=bill_id,
            bill_title=title,
            link=cta,
            pdf_url=pdf,
            settings_url=templates.app_url(f"#/amendment-alerts?list={quote(list_id, safe='')}"),
            note=None
            if held and uid is None
            else recipients.clean(payload.get("note"), NOTIFY_NOTE_MAX),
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
    return results


def official_pdf_url(key: str | None) -> str | None:
    """ArkLeg's FTPDocument PDF for '<session>:<bill>' (never Bills/Detail)."""
    if not key or ":" not in key:
        return None
    session, bill = key.split(":", 1)
    return (
        "https://www.arkleg.state.ar.us/Home/FTPDocument?path="
        + quote(f"/Bills/{session}/Public/{bill}.pdf", safe="")
    )


async def muted_people(db: AsyncSession, tenant_key: str, key: str) -> set[str]:
    """Clerk user ids who muted this bill's alerts in this workspace."""
    rows = await db.execute(
        text(
            "SELECT user_id FROM org_bill_alert_mutes WHERE tenant_key = :tk "
            "AND upper(bill_key) = upper(:k)"
        ),
        {"tk": tenant_key, "k": key},
    )
    return {r[0] for r in rows}


async def bill_on_list(db: AsyncSession, tenant_key: str, list_id: str, key: str) -> bool:
    """Whether bill `key` is on the list now: in the app's saved copy of the list
    (tenant_watch_groups.app_state.list.bills) or as a bill follow in the group."""
    row = (
        await db.execute(
            text(
                """
                SELECT EXISTS (
                    SELECT 1 FROM tenant_watch_groups g,
                         jsonb_array_elements_text(
                             CASE WHEN jsonb_typeof(g.app_state -> 'list' -> 'bills') = 'array'
                                  THEN g.app_state -> 'list' -> 'bills' ELSE '[]'::jsonb END
                         ) AS b(ref)
                    WHERE g.tenant_key = :tk AND g.watchlist_id = :l
                      AND upper(regexp_replace(b.ref, '^bill:', '', 'i')) = upper(:k)
                ) OR EXISTS (
                    SELECT 1 FROM tenant_watch_subscriptions s
                    JOIN bills b ON b.id = s.bill_id
                    JOIN sessions se ON se.id = b.session_id
                    WHERE s.tenant_key = :tk AND s.watchlist_id = :l AND s.item_type = 'bill'
                      AND upper(se.code || ':' || b.bill_id) = upper(:k)
                )
                """
            ),
            {"tk": tenant_key, "l": list_id, "k": key},
        )
    ).scalar()
    return bool(row)


async def _still_wanted(db: AsyncSession, n: Any) -> bool:
    """A waiting notice still goes out: an organization list that exists, the
    bill still on it, and the bill not hidden by an operator."""
    if not n["tenant_key"].startswith("org:"):
        return False
    if not await _org_list_exists(db, n["tenant_key"], n["list_id"]):
        return False
    if not await bill_on_list(db, n["tenant_key"], n["list_id"], n["bill_key"]):
        return False
    return not await hidden_refs(db, [n["bill_key"]])


async def flush_list_add_notices(db: AsyncSession, *, limit: int = 200) -> dict[str, int]:
    """Send the watch-list notices whose wait is over. Each is sent only when
    the bill is still on the list and not hidden; otherwise it is cancelled.
    Rows are claimed with SKIP LOCKED, so two workers never send one twice."""
    counts: dict[str, int] = {}
    rows = (
        await db.execute(
            text(
                """
                SELECT id, tenant_key, list_id, bill_key, requested_by, origin, payload
                FROM org_list_add_notices
                WHERE status = 'pending' AND due_at <= now()
                ORDER BY due_at
                LIMIT :lim
                FOR UPDATE SKIP LOCKED
                """
            ),
            {"lim": limit},
        )
    ).mappings().all()
    for n in rows:
        status, result = "sent", None
        try:
            if n["origin"] not in HUMAN_ORIGINS:
                status = "skipped"
            elif not await _still_wanted(db, n):
                status = "cancelled"
            else:
                ws = Workspace(
                    tenant_key=n["tenant_key"], user_id=n["requested_by"],
                    org_id=n["tenant_key"][4:], role="editor", membership_verified=True,
                )
                result = await _send_added(db, ws, n["list_id"], n["bill_key"], dict(n["payload"] or {}))
        except Exception:
            logger.exception("watch-list notice %s failed", n["id"])
            status = "failed"
        await db.execute(
            text(
                "UPDATE org_list_add_notices SET status = :s, result = CAST(:r AS jsonb), "
                "updated_at = now() WHERE id = :id"
            ),
            {"s": status, "r": json.dumps(result) if result is not None else None, "id": n["id"]},
        )
        counts[status] = counts.get(status, 0) + 1
    await db.commit()
    return counts
