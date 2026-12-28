"""Reports outside the app: the public snapshot page and "Send via email".

    GET  /api/reports/public/{token}                        no login: one report snapshot
    POST /api/me/org-mail/reports/{report_id}/send          signed in: email a report now
    POST /api/me/org-mail/reports/{report_id}/links/revoke  signed in: close its public links

The public read answers 404 for a token that is unknown, expired or revoked,
alike, and is never cached. It shows the snapshot only (snapshots.py): never
the workspace's ids, its other notes or anyone's address.

Sending a report now needs the reports feature and, in an organization, the
editor role (admin when the organization keeps reports with its admins,
report_access.py). The report is the bills the app sends (what the sender sees), or
when none are sent, the saved report's scope read from the record as the
weekly email reads it. Each send stores one snapshot; every recipient's email
links to it with report.html?t=<token>, which survives enterprise link
rewriters and needs no StateGov login. Mail goes through send.deliver as kind
report_send, with every gate on it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import rate_limits
from ..auth import get_clerk_claims
from ..db import get_session
from ..entitlements import require_feature
from ..org_roles import Workspace, require_org_role
from ..report_access import require_report_access
from . import jobs, recipients, snapshots, sources, templates
from .recipients import RecipientIn
from .send import DELIVERED, Message, deliver
from .send import mode as mail_mode

router = APIRouter(tags=["reports"])
DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]

REPORT_ID = r"^[A-Za-z0-9_.:-]{1,160}$"
ReportId = Annotated[str, Path(pattern=REPORT_ID)]
NO_STORE = {"Cache-Control": "no-store"}

MAX_RECIPIENTS = 50
MAX_BILLS = 400
PAGE_WINDOW_S, PAGES_PER_IP = 60.0, 60
SEND_WINDOW_S, SENDS_PER_WINDOW = 600.0, 10


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=404,
        detail={"code": "not_found", "message": "This report link is not available."},
        headers=NO_STORE,
    )


@router.get("/reports/public/{token}")
async def public_report(token: str, request: Request, response: Response, db: DbSession) -> dict:
    rate_limits.hit(("report_page", rate_limits.client_ip(request)), PAGE_WINDOW_S, PAGES_PER_IP)
    out = await snapshots.read_public(db, token)
    if out is None:
        raise _not_found()
    response.headers.update(NO_STORE)
    response.headers["Referrer-Policy"] = "no-referrer"
    return out


# ---------------------------------------------------------------------------
# Send a report now
# ---------------------------------------------------------------------------


class MoveIn(BaseModel):
    day: str = Field(max_length=40)
    text: str = Field(max_length=600)


class AmendmentIn(BaseModel):
    name: str = Field(max_length=120)
    status: str | None = Field(default=None, max_length=80)
    pdf: str | None = Field(default=None, max_length=600)


class BillIn(BaseModel):
    bill_id: str = Field(min_length=1, max_length=20)
    session: str | None = Field(default=None, max_length=12)
    title: str | None = Field(default=None, max_length=1000)
    status: str | None = Field(default=None, max_length=300)
    priority: str | None = Field(default=None, max_length=20)
    position: str | None = Field(default=None, max_length=60)
    note: str | None = Field(default=None, max_length=2000)
    moved: bool | None = None
    moves: list[MoveIn] = Field(default_factory=list, max_length=20)
    amendments: list[AmendmentIn] = Field(default_factory=list, max_length=20)
    arkleg_url: str | None = Field(default=None, max_length=600)


class SendIn(BaseModel):
    recipients: list[RecipientIn] = Field(max_length=200)
    subject: str | None = Field(default=None, max_length=300)
    note: str | None = Field(default=None, max_length=4000)
    title: str | None = Field(default=None, max_length=300)
    kind: str | None = Field(default=None, max_length=20)
    week_label: str | None = Field(default=None, max_length=80)
    statement: str | None = Field(default=None, max_length=4000)
    bills: list[BillIn] | None = Field(default=None, max_length=MAX_BILLS * 2)


def _bill(b: BillIn) -> tuple[templates.ReportBill, dict[str, Any], bool]:
    """A bill from the app as the email row, its public snapshot entry, and whether it moved."""
    bill_id = recipients.clean_line(b.bill_id, 20) or "?"
    session = recipients.clean_line(b.session, 12)
    key = f"{session}:{bill_id}" if session and sources.KEY_RE.match(f"{session}:{bill_id}") else None
    moves = [
        (d, t)
        for m in b.moves
        if (d := recipients.clean_line(m.day, 40)) and (t := recipients.clean_line(m.text, 300))
    ]
    ams = [
        (
            n,
            recipients.clean_line(a.status, 60) or "Filed",
            snapshots.safe_link(a.pdf) or "",
        )
        for a in b.amendments
        if (n := recipients.clean_line(a.name, 80))
    ]
    arkleg = snapshots.safe_link(b.arkleg_url)
    rb = templates.ReportBill(
        bill_id=bill_id,
        title=recipients.clean_line(b.title, 400),
        url=templates.app_url(f"#/bill/{key}") if key else (arkleg or templates.app_url()),
        status=recipients.clean_line(b.status, 200),
        priority=b.priority if b.priority in templates.PRIORITY_LABEL else None,
        moves=moves,
        amendments=ams,
        key=key,
    )
    moved = bool(b.moved) if b.moved is not None else bool(moves or ams)
    out = snapshots.bill_out(
        rb,
        session,
        position=recipients.clean_line(b.position, 60),
        note=recipients.clean(b.note, 1000),
        arkleg_url=arkleg,
    )
    return rb, out, moved


async def _drop_hidden(
    rows: list[tuple[templates.ReportBill, dict[str, Any], bool]], db: AsyncSession
) -> list[tuple[templates.ReportBill, dict[str, Any], bool]]:
    """The app-supplied bills minus every operator-hidden one (`hide_bill`).

    A bill sent with its session is checked by reference. One sent without a
    session is dropped when any hidden bill has its measure number: the client
    list cannot say which session it meant, and a leak costs more than a gap."""
    from ..visibility import all_hidden_refs

    hidden = {r.upper() for r in await all_hidden_refs(db)}
    if not hidden:
        return rows
    hidden_measures = {r.split(":", 1)[1] for r in hidden if ":" in r}

    def visible(rb: templates.ReportBill) -> bool:
        if rb.key:
            return rb.key.upper() not in hidden
        return rb.bill_id.replace(" ", "").upper() not in hidden_measures

    return [row for row in rows if visible(row[0])]


async def _saved_doc(db: AsyncSession, ws: Workspace, report_id: str) -> dict | None:
    """The saved report, with the organization row's title when the document has none."""
    if ws.is_org:
        row = (
            await db.execute(
                text(
                    "SELECT doc, title FROM org_saved_reports WHERE tenant_key = :k AND report_id = :r"
                ),
                {"k": ws.tenant_key, "r": report_id},
            )
        ).first()
        doc = dict(row[0]) if row and isinstance(row[0], dict) else None
        if doc is not None and not doc.get("title") and row[1]:
            doc["title"] = row[1]
    else:
        doc = (
            await db.execute(
                text(
                    "SELECT app_state -> 'doc' FROM tenant_watch_groups "
                    "WHERE tenant_key = :k AND watchlist_id = :g"
                ),
                {"k": ws.tenant_key, "g": f"sg1-{report_id}"},
            )
        ).scalar()
    return doc if isinstance(doc, dict) else None


def _too_large() -> HTTPException:
    return HTTPException(
        status_code=413,
        detail={"code": "payload_too_large", "message": "This report is too large to send."},
    )


@router.post(
    "/me/org-mail/reports/{report_id}/send",
    dependencies=[Depends(require_feature("reports")), Depends(require_report_access)],
)
async def send_report(report_id: ReportId, body: SendIn, claims: Claims, db: DbSession) -> dict:
    ws = await require_org_role(claims, "editor")
    to = recipients.parse(body.recipients, MAX_RECIPIENTS)
    if body.bills is not None and len(body.bills) > MAX_BILLS:
        raise _too_large()
    doc = await _saved_doc(db, ws, report_id)
    if body.bills is None and doc is None:
        raise HTTPException(
            status_code=404, detail={"code": "not_found", "message": "No such report."}
        )
    rate_limits.hit(
        ("report_send", ws.user_id),
        SEND_WINDOW_S,
        SENDS_PER_WINDOW,
        "You sent several reports just now. Try again in a few minutes.",
    )
    o = await sources.owner(db, ws.tenant_key)
    sender_name, sender_email = await recipients.sender(db, ws, o)
    end = datetime.now(UTC).astimezone(jobs.CENTRAL).date()
    send_doc = (doc or {}).get("send") if isinstance((doc or {}).get("send"), dict) else {}

    if body.bills is not None:
        rows = await _drop_hidden([_bill(b) for b in body.bills], db)
        moved = [rb for rb, _o, m in rows if m]
        quiet_n = sum(1 for _rb, _o, m in rows if not m)
        data = snapshots.payload([x for _rb, x, m in rows if m], [x for _rb, x, m in rows if not m])
    else:
        assert doc is not None
        keys, _name = await jobs.report_bills(db, ws.tenant_key, sources.report_scopes(doc))
        moved, quiet_bills = await jobs.week_report(
            db, keys, end - timedelta(days=6), end, ws.tenant_key
        )
        quiet_n = len(quiet_bills)
        data = jobs.report_snapshot_data(moved, quiet_bills)
    if snapshots.payload_size(data) > snapshots.PAYLOAD_MAX_BYTES:
        raise _too_large()

    title = (
        recipients.clean_line(body.title, 200)
        or recipients.clean_line((doc or {}).get("title"), 200)
        or recipients.clean_line(send_doc.get("title"), 200)
        or "Legislative report"
    )
    statement = recipients.clean(body.statement, 4000)
    if statement is None and isinstance((doc or {}).get("statement"), str):
        statement = recipients.clean(doc["statement"], 4000)
    kind = body.kind if body.kind in snapshots.KINDS else ("weekly" if doc and doc.get("kind") == "weekly" else "ad_hoc")
    week_label = recipients.clean_line(body.week_label, 80)
    if week_label is None and kind == "weekly":
        week_label = f"{end.strftime('%B')} {end.day}"
    note = recipients.clean(body.note, 4000)

    _token, report_url, expires = await snapshots.create(
        db,
        tenant_key=ws.tenant_key,
        report_id=report_id,
        title=title,
        data=data,
        org_name=o.org_name,
        kind=kind,
        week_label=week_label,
        statement=statement,
        created_by=ws.user_id,
    )
    send_id = uuid.uuid4().hex
    expires_text = f"{expires.strftime('%b')} {expires.day}, {expires.year}"
    results: list[dict[str, str]] = []
    for r in to:
        if o.hold_by_address:
            results.append({"email": r.email, "status": "held"})
            continue
        if o.walled(r.email, r.user_id):
            results.append({"email": r.email, "status": "walled"})
            continue
        rendered = templates.report_send_email(
            to=r.email,
            first_name=recipients.first_name(r.name),
            sender_name=sender_name,
            org_name=o.org_name,
            title=title,
            subject=recipients.clean_line(body.subject, 200),
            note=note,
            week_label=week_label,
            statement=statement,
            moved=moved,
            quiet=quiet_n,
            report_url=report_url,
            expires_text=expires_text,
        )
        st = await deliver(
            db,
            Message(
                kind="report_send",
                dedupe_key=f"report_send:{ws.tenant_key}:{report_id}:{send_id}:{r.email}",
                to=r.email,
                subject=rendered.subject,
                html=rendered.html,
                text=rendered.text,
                owner_key=ws.tenant_key,
                org_id=ws.org_id,
                org_name=o.org_name,
                reply_to=sender_email,
                items=[report_id],
                meta={"report": report_id, "send": send_id, "by": ws.user_id},
            ),
        )
        results.append({"email": r.email, "status": st})
    return {
        "ok": True,
        "report_url": report_url,
        "expires_at": expires.isoformat(),
        "mode": mail_mode(),
        "results": results,
        "sent_count": sum(1 for x in results if x["status"] in DELIVERED),
    }


@router.post(
    "/me/org-mail/reports/{report_id}/links/revoke",
    dependencies=[Depends(require_feature("reports")), Depends(require_report_access)],
)
async def revoke_report_links(report_id: ReportId, claims: Claims, db: DbSession) -> dict:
    """Close every public link to this report the workspace sent."""
    ws = await require_org_role(claims, "editor")
    n = await snapshots.revoke(db, ws.tenant_key, report_id)
    return {"ok": True, "revoked": n}
