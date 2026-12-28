"""Organization mail routes.

    GET  /api/org-mail/status                                 signed in: mode (live, dry_run, killed)
    GET  /api/me/org-mail/log                                 signed in: the send log (an org admin sees the org's)
    POST /api/me/reviews/{review_id}/recipients/{rid}/nudge   signed in: send one reminder
    GET  /api/me/org-mail/reports/{report_id}/preview         signed in: this week's report email, not sent
    GET  /api/me/digest/preview                               signed in: my evening digest as of now, not sent

The evening digest setting itself (GET and PUT /api/me/digest) is in api/me.py.

The expert-feedback request itself is sent from POST /api/reviews with
purpose "feedback" (api/reviews.py calls feedback_requests below).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import report_access
from ..auth import active_org_id, get_clerk_claims, get_member_claims
from ..config import get_settings
from ..db import get_session
from ..entitlements import has_feature, not_entitled, require_feature
from ..org_roles import require_tenant_role, workspace_for
from ..review_tokens import unseal
from ..watch_list_scope import scope_allowed, visible_lists
from . import evening, jobs, sources, templates
from .send import Message, deliver, new_kinds_state
from .send import mode as _mode

router = APIRouter(tags=["org-mail"])
DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]
# For the report and digest previews, which show organization data to the caller.
MemberClaims = Annotated[dict, Depends(get_member_claims)]


def mode() -> str:
    return _mode()


def is_org_admin(claims: dict) -> bool:
    """The token's role in its active organization is admin (session token v1 or v2)."""
    role = claims.get("org_role")
    if not isinstance(role, str):
        o = claims.get("o")
        role = o.get("rol") if isinstance(o, dict) else None
    return isinstance(role, str) and role.split(":")[-1] == "admin"


def _first(name: str | None) -> str | None:
    """A greeting's first name. Never an email address: a recipient saved with
    only an address in the name field is greeted "Hi," instead."""
    w = (name or "").strip().split()
    if not w or "@" in w[0]:
        return None
    return w[0].strip(",;:")[:40] or None


def _day(dt: datetime) -> str:
    return f"{dt.strftime('%b')} {dt.day}, {dt.year}"


def _link(token: str) -> str:
    base = get_settings().review_page_url
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}t={quote(token, safe='')}"


async def _who(db: AsyncSession, claims: dict) -> tuple[str, sources.Owner]:
    """The sender's owner key (their own) and identity, the org taken from the token when active."""
    o = await sources.owner(db, f"user:{claims['sub']}")
    org = active_org_id(claims)
    if org:
        o.org_id = org
        # Mail sent from an organization goes out under that organization's
        # name (its report branding, else its tenant or Clerk name), never the
        # sender's own personal brand or None.
        o.org_name = await sources.org_display_name(db, org) or o.org_name
    return o.key, o


async def feedback_requests(
    db: AsyncSession,
    claims: dict,
    rows: list[dict[str, Any]],
    bill: dict[str, Any],
    *,
    due_text: str | None,
) -> dict[str, str]:
    """Send each expert their request. {recipient id: status}."""
    owner_key, o = await _who(db, claims)
    out: dict[str, str] = {}
    for row in rows:
        r = templates.feedback_email(
            "request",
            to=row["email"],
            first_name=_first(row.get("name")),
            sender_name=row["sender_name"],
            org_name=o.org_name,
            bill_id=bill["bill_id"],
            bill_title=bill.get("title"),
            question=row.get("question"),
            note=row.get("note"),
            due_text=due_text,
            link=_link(row["token"]),
            expires_text=_day(row["expires_at"]),
            pdf_url=bill.get("pdf_url"),
        )
        st = await deliver(
            db,
            Message(
                kind="feedback_request",
                dedupe_key=f"feedback_request:{row['id']}",
                to=row["email"],
                subject=r.subject,
                html=r.html,
                text=r.text,
                owner_key=owner_key,
                org_id=o.org_id,
                org_name=o.org_name,
                reply_to=o.email,
                from_person=row["sender_name"],
                items=[str(row["id"])],
                meta={"bill": bill["bill_id"]},
            ),
        )
        if st == "sent":
            await db.execute(
                text(
                    "UPDATE review_recipients SET emailed_at = now(), updated_at = now() WHERE id = :id"
                ),
                {"id": row["id"]},
            )
            await db.commit()
        out[str(row["id"])] = st
    return out


@router.get("/org-mail/status")
async def status(claims: Claims) -> dict:
    s = get_settings()
    return {
        "mode": mode(),
        "held_to_allowlist": bool(s.org_mail_only_to.strip()),
        # The pilot gate on agenda alerts, the evening digest and sign-in links: held, limited or open.
        "new_kinds": new_kinds_state(),
        "sender": s.org_mail_from_name or "StateGov",
        "admin": is_org_admin(claims),
    }


@router.get("/me/org-mail/log")
async def send_log(claims: Claims, db: DbSession, limit: int = 100) -> dict:
    limit = max(1, min(limit, 500))
    org = active_org_id(claims)
    if org and is_org_admin(claims):
        where, params, scope = "org_id = :o", {"o": org}, "org"
    else:
        where, params, scope = "owner_key = :k", {"k": f"user:{claims['sub']}"}, "you"
    rows = (
        (
            await db.execute(
                text(
                    f"""
                SELECT id, kind, to_email, subject, status, error, created_at, sent_at, attempts
                FROM org_mail_sends WHERE {where}
                ORDER BY created_at DESC LIMIT :n
                """
                ),
                {**params, "n": limit},
            )
        )
        .mappings()
        .all()
    )
    return {
        "scope": scope,
        "mode": mode(),
        "rows": [
            {
                "id": str(r["id"]),
                "kind": r["kind"],
                "to": r["to_email"],
                "subject": r["subject"],
                "status": r["status"],
                "error": r["error"],
                "attempts": r["attempts"],
                "at": r["created_at"].isoformat(),
                "sent_at": r["sent_at"].isoformat() if r["sent_at"] else None,
            }
            for r in rows
        ],
    }


def _official_pdf(session_code: str | None, bill_number: str | None, jurisdiction: str | None) -> str | None:
    from ..api.reviews import _official_pdf as official

    return official(session_code, bill_number, jurisdiction)


class NudgeIn(BaseModel):
    due_text: str | None = Field(default=None, max_length=60)


@router.post("/me/reviews/{review_id}/recipients/{rid}/nudge")
async def nudge(review_id: str, rid: str, body: NudgeIn, claims: Claims, db: DbSession) -> dict:
    try:
        req, rec = uuid.UUID(review_id), uuid.UUID(rid)
    except ValueError:
        raise HTTPException(
            status_code=404, detail={"code": "not_found", "message": "No such request."}
        ) from None
    row = (
        (
            await db.execute(
                text(
                    """
                SELECT rr.id, rr.token_sealed, rr.email, rr.name, rr.status, rr.expires_at, rr.revoked_at,
                       r.sender_name, r.sender_tenant_key, b.bill_id AS bill_number, b.title,
                       s.code AS session_code, s.jurisdiction
                FROM review_recipients rr
                JOIN review_requests r ON r.id = rr.request_id
                JOIN users u ON u.id = r.sender_user_id
                JOIN bills b ON b.id = r.bill_id
                JOIN sessions s ON s.id = b.session_id
                WHERE rr.id = :rid AND r.id = :req AND u.clerk_user_id = :sub
                  AND NOT bill_is_hidden(b.id)
                """
                ),
                {"rid": rec, "req": req, "sub": claims["sub"]},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise HTTPException(
            status_code=404, detail={"code": "not_found", "message": "No such request."}
        )
    # A nudge mails someone for the workspace: an organization viewer may not.
    ws = await require_tenant_role(claims, row["sender_tenant_key"], "editor")
    await report_access.require(db, ws)
    if row["revoked_at"] is not None or row["expires_at"] < datetime.now(UTC):
        raise HTTPException(
            status_code=409, detail={"code": "closed", "message": "That link is closed."}
        )
    token = unseal(row["token_sealed"])
    if token is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "link_unavailable", "message": "This link can no longer be resent. Send a new request."},
        )
    owner_key, o = await _who(db, claims)
    r = templates.feedback_email(
        "nudge",
        to=row["email"],
        first_name=_first(row["name"]),
        sender_name=row["sender_name"],
        org_name=o.org_name,
        bill_id=row["bill_number"],
        bill_title=row["title"],
        question=None,
        note=None,
        due_text=(body.due_text or "").strip() or None,
        link=_link(token),
        expires_text=None,
        pdf_url=_official_pdf(row["session_code"], row["bill_number"], row["jurisdiction"]),
    )
    st = await deliver(
        db,
        Message(
            kind="feedback_nudge",
            dedupe_key=f"feedback_nudge:{rec}:{datetime.now(UTC).astimezone(jobs.CENTRAL).date()}",
            to=row["email"],
            subject=r.subject,
            html=r.html,
            text=r.text,
            owner_key=owner_key,
            org_id=o.org_id,
            org_name=o.org_name,
            reply_to=o.email,
            from_person=row["sender_name"],
            items=[str(rec)],
            meta={"bill": row["bill_number"]},
        ),
    )
    return {"status": st, "mode": mode()}


@router.get(
    "/me/org-mail/reports/{report_id}/preview",
    dependencies=[Depends(require_feature("reports")), Depends(report_access.require_report_access)],
)
async def report_preview(report_id: str, claims: MemberClaims, db: DbSession) -> dict:
    """This week's email for one of the reader's weekly reports, as it would go out. Not sent."""
    ws = await workspace_for(claims)
    owner_key = ws.tenant_key
    if ws.is_org:
        doc = (
            await db.execute(
                text("SELECT doc FROM org_saved_reports WHERE tenant_key = :k AND report_id = :r"),
                {"k": owner_key, "r": report_id},
            )
        ).scalar()
    else:
        doc = (
            await db.execute(
                text(
                    "SELECT app_state -> 'doc' FROM tenant_watch_groups "
                    "WHERE tenant_key = :k AND watchlist_id = :g"
                ),
                {"k": owner_key, "g": f"sg1-{report_id}"},
            )
        ).scalar()
    if not isinstance(doc, dict):
        raise HTTPException(
            status_code=404, detail={"code": "not_found", "message": "No such report."}
        )
    # The same reports the workspace lists for this person (org_workspace._list_coll).
    visible = await visible_lists(db, ws)
    edition = doc.get("edition")
    meeting = isinstance(edition, dict) and bool(edition.get("meeting"))
    if (ws.is_org and meeting and not ws.can("editor")) or not all(
        scope_allowed(visible, s) for s in sources.report_scopes(doc)
    ):
        raise HTTPException(
            status_code=404, detail={"code": "not_found", "message": "No such report."}
        )
    o = await sources.owner(db, owner_key)
    send = doc.get("send") or {}
    keys, _name = await jobs.report_bills(db, owner_key, sources.report_scopes(doc))
    end = datetime.now(UTC).astimezone(jobs.CENTRAL).date()
    moved, quiet = await jobs.week_of(db, keys, end - timedelta(days=6), end, None, owner_key)
    to = (send.get("to") or [o.email or "you@example.com"])[0]
    r = templates.weekly_report_email(
        to=to,
        org_name=o.org_name,
        report_name=str(send.get("title") or "your watch lists"),
        week_label=f"{end.strftime('%B')} {end.day}",
        statement=doc.get("statement") if isinstance(doc.get("statement"), str) else None,
        moved=moved,
        quiet=quiet,
        report_url=templates.app_url(f"#/reports/{quote(report_id, safe='')}"),
        owner_email=o.email,
        preview=True,
    )
    return {"subject": r.subject, "html": r.html, "text": r.text, "mode": mode()}


# ---------------------------------------------------------------------------
# The evening digest: the reader's own setting and a preview
# ---------------------------------------------------------------------------


@router.get("/me/digest/preview")
async def digest_preview(
    claims: MemberClaims,
    db: DbSession,
    days: Annotated[int | None, Query(ge=1, le=evening.MAX_DAYS)] = None,
) -> dict:
    """The caller's evening digest as it would go out now. Not sent.

    Covers today since Central midnight, or the last `days` days when given.
    """
    if not await has_feature(active_org_id(claims), claims["sub"], "alerts_email"):
        raise not_entitled(
            "alerts_email", "Email alerts are part of Pro. Upgrade to turn them on."
        )
    ws = await workspace_for(claims)
    now = datetime.now(UTC)
    fallback = (
        await db.execute(
            text("SELECT lower(email) FROM users WHERE clerk_user_id = :c"), {"c": ws.user_id}
        )
    ).scalar()
    d = await evening.build(
        db,
        ws.tenant_key,
        ws.user_id,
        now,
        await evening.college_cached(),
        since=now - timedelta(days=days) if days else evening.midnight(now),
        fallback_email=fallback,
    )
    if d is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "no_reader", "message": "This account has no email address for the digest."},
        )
    r = d.render(preview=True)
    pref = await evening.get_pref(db, ws.tenant_key, ws.user_id)
    return {
        "subject": r.subject,
        "html": r.html,
        "text": r.text,
        "empty": d.empty,
        "bills": len(d.bills),
        "matches": len(d.matches),
        "since": d.since.isoformat(),
        "until": d.until.isoformat(),
        "to": d.to,
        "enabled": pref["enabled"],
        "hour": pref["hour"],
        "mode": mode(),
        "new_kinds": new_kinds_state(),
    }
