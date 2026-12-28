"""Client reports an organization shares: draft, edit, approve, history, export.

A report belongs to the caller's ACTIVE organization (tenant_key
`org:<clerk org id>`, the owner key the follows use), so everyone on staff sees
one history for a client or watch list. The app sends the report as text
sections; this service keeps every version, who saved it and who approved it,
and turns an approved report into a Word file (on the organization's own
template when it has uploaded one) or plain text.

Ported from the earlier app's client reports (earlier app
apps/api/src/client-reports.ts and firm-book.ts, /api/firm/clients/:id/reports*
and /api/firm/report-template). AI drafting is not here yet.

Routes (all signed in, all need an active organization):

    GET    /api/org/report-template              the template's name, or null
    PUT    /api/org/report-template              upload a .docx (organization admins)
    DELETE /api/org/report-template              remove it (organization admins)
    GET    /api/org/reports?scope=<key>          history, newest first (one scope, or all)
    POST   /api/org/reports                      save a draft, or save and approve
    GET    /api/org/reports/{id}                 one report with every saved version
    PUT    /api/org/reports/{id}                 edit, approve or reopen (revision must match)
    GET    /api/org/reports/{id}/export?format=  docx | text, approved reports only
    GET    /api/org/report-notes?scope=<key>     the organization's bill notes for one scope

Bill notes for a report: a note the organization wrote for this report's scope
(a watch list or client, org_bill_notes.scope) stands in for the general note
on that bill; a bill with no scoped note gets the general notes (scope NULL).
Another scope's note is never read into a report. Only notes the whole
organization reads are used; a personal note never goes into a report.

A viewer an admin scoped to some watch lists (watch_list_scope.py) never reads
a report or notes for another list: the list is left out of the history, and
asking for it by scope or id answers 404 as a missing one does.

Roles (org_roles.py): any member reads and exports approved reports; editors
and above save, approve and reopen; admins and owners change the template.
An organization that keeps reports with its admins (report_access.py) refuses
everyone else on every route here.
Every write and export is written to the organization's audit log.

Rules carried over: an edit clears the approval, an empty report cannot be
approved, a save names the revision it started from and a stale one gets 409,
and nothing exports before approval.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
import uuid
from datetime import UTC, date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import email_layout, org_audit
from ..auth import active_org_id, get_clerk_claims
from ..bill_sponsor_view import sponsor_summaries
from ..db import get_session
from ..entitlements import require_feature
from ..org_roles import Workspace, workspace_for
from ..report_access import require_report_access
from ..report_docx import (
    TEMPLATE_MAX_BYTES,
    ReportDoc,
    TemplateError,
    check_template,
    fill_template,
    plain_docx,
    report_text,
)
from ..team_roles import bills_on_lists
from ..visibility import hidden_refs, ref_key
from ..watch_list_scope import is_general, scope_allowed, visible_lists

logger = logging.getLogger(__name__)

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]

router = APIRouter(
    tags=["org-reports"],
    dependencies=[Depends(require_feature("reports")), Depends(require_report_access)],
)

ORG_PREFIX = "org:"
MAX_SECTIONS = 40
MAX_HEADING = 120
MAX_TEXT_TOTAL = 120_000
MAX_TITLE = 200
MAX_NAME = 80
MAX_REPORTS_PER_SCOPE = 300
HISTORY_LIMIT = 100
_SCOPE = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")
_FILENAME_BAD = re.compile(r"[^A-Za-z0-9 ._()-]+")
DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


# The app's word for the report on every bill; its notes are the general ones.
GENERAL_SCOPE = "all"


def _err(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


# ---------------------------------------------------------------------------
# Who is calling
# ---------------------------------------------------------------------------


def org_owner(claims: dict) -> str:
    org = active_org_id(claims)
    if not org:
        raise _err(
            403, "org_required", "Shared reports belong to an organization. Join or pick one first."
        )
    return ORG_PREFIX + org


async def _member(claims: dict, need: str = "viewer") -> Workspace:
    """The caller's place in the active organization; 403 below `need`."""
    org_owner(claims)
    ws = await workspace_for(claims)
    ws.require(need)
    return ws


def _not_found() -> HTTPException:
    return _err(404, "not_found", "Report not found.")


async def _readable(db: AsyncSession, ws: Workspace, scope: str | None) -> None:
    """404 for a report scope on a watch list a scoped viewer was not given."""
    if not scope_allowed(await visible_lists(db, ws), scope):
        raise _not_found()


def _admin_only(ws: Workspace) -> None:
    if not ws.can("admin"):
        raise _err(403, "admin_only", "Only an organization admin can change the report template.")


def _name(value: str | None) -> str | None:
    if value is None:
        return None
    out = re.sub(r"\s+", " ", str(value)).strip()[:MAX_NAME]
    return out or None


# ---------------------------------------------------------------------------
# Bodies
# ---------------------------------------------------------------------------


class Section(BaseModel):
    heading: str = Field(max_length=MAX_HEADING)
    text: str = Field(max_length=MAX_TEXT_TOTAL)


class Period(BaseModel):
    start: date
    end: date


class ReportIn(BaseModel):
    scope: str
    scope_label: str | None = Field(default=None, max_length=200)
    kind: str | None = Field(default=None, max_length=40)
    title: str = Field(max_length=MAX_TITLE)
    period: Period | None = None
    sections: list[Section]
    approve: bool = False
    author: str | None = Field(default=None, max_length=200)


class ReportEdit(BaseModel):
    revision: int
    title: str | None = Field(default=None, max_length=MAX_TITLE)
    sections: list[Section] | None = None
    # true approves this revision; false reopens an approved report.
    approve: bool | None = None
    author: str | None = Field(default=None, max_length=200)


class TemplateIn(BaseModel):
    name: str = Field(max_length=200)
    filename: str = Field(default="template.docx", max_length=200)
    docx_base64: str


def _sections(raw: list[Section]) -> list[dict]:
    if not 1 <= len(raw) <= MAX_SECTIONS:
        raise _err(400, "bad_sections", f"A report needs 1 to {MAX_SECTIONS} sections.")
    total = 0
    out = []
    for s in raw:
        heading = re.sub(r"\s+", " ", s.heading).strip()
        if not heading:
            raise _err(400, "bad_sections", "Every section needs a heading.")
        body = s.text.replace("\r\n", "\n").replace("\r", "\n")
        total += len(body)
        if total > MAX_TEXT_TOTAL:
            raise _err(400, "too_long", "This report is too long to save.")
        out.append({"heading": heading, "text": body})
    return out


def _has_text(sections: list[dict]) -> bool:
    return any(s["text"].strip() for s in sections)


def _title(value: str) -> str:
    t = re.sub(r"\s+", " ", value).strip()
    if not t:
        raise _err(400, "bad_title", "A report needs a title.")
    return t


# ---------------------------------------------------------------------------
# Reading rows
# ---------------------------------------------------------------------------

_COLS = (
    "id, scope_key, scope_label, kind, title, period_start, period_end, sections, status, "
    "revision, created_by, created_by_name, created_at, updated_by, updated_by_name, updated_at, "
    "approved_by, approved_by_name, approved_at"
)


def _iso(v: Any) -> str | None:
    return v.isoformat() if v is not None else None


def _wire(row: Any, with_sections: bool = True) -> dict:
    out = {
        "id": str(row.id),
        "scope": row.scope_key,
        "scope_label": row.scope_label,
        "kind": row.kind,
        "title": row.title,
        "period": (
            {"start": row.period_start.isoformat(), "end": row.period_end.isoformat()}
            if row.period_start and row.period_end
            else None
        ),
        "status": row.status,
        "revision": row.revision,
        "created": {"by": row.created_by, "name": row.created_by_name, "at": _iso(row.created_at)},
        "updated": {"by": row.updated_by, "name": row.updated_by_name, "at": _iso(row.updated_at)},
        "approved": (
            {"by": row.approved_by, "name": row.approved_by_name, "at": _iso(row.approved_at)}
            if row.approved_at
            else None
        ),
    }
    if with_sections:
        out["sections"] = row.sections
    return out


async def _one(db: AsyncSession, owner: str, report_id: str, lock: bool = False) -> Any:
    try:
        rid = uuid.UUID(report_id)
    except ValueError:
        raise _not_found() from None
    row = (
        await db.execute(
            text(
                f"SELECT {_COLS} FROM org_reports WHERE id = :id AND tenant_key = :tk"
                + (" FOR UPDATE" if lock else "")
            ),
            {"id": rid, "tk": owner},
        )
    ).first()
    if row is None:
        raise _not_found()
    return row


async def _log(
    db: AsyncSession,
    report_id: uuid.UUID,
    revision: int,
    action: str,
    title: str,
    sections: list[dict],
    user: str,
    name: str | None,
) -> None:
    await db.execute(
        text(
            "INSERT INTO org_report_revisions (report_id, revision, action, title, sections, by_user, by_name) "
            "VALUES (:r, :rev, :a, :t, CAST(:s AS jsonb), :u, :n)"
        ),
        {
            "r": report_id,
            "rev": revision,
            "a": action,
            "t": title,
            "s": json.dumps(sections),
            "u": user,
            "n": name,
        },
    )


# ---------------------------------------------------------------------------
# Template
# ---------------------------------------------------------------------------


@router.get("/org/report-template")
async def get_template(claims: Claims, db: DbSession) -> dict:
    owner = org_owner(claims)
    ws = await _member(claims)
    row = (
        await db.execute(
            text(
                "SELECT name, filename, uploaded_at, octet_length(docx) AS size "
                "FROM org_report_templates WHERE tenant_key = :tk"
            ),
            {"tk": owner},
        )
    ).first()
    return {
        "template": (
            {
                "name": row.name,
                "filename": row.filename,
                "uploaded_at": _iso(row.uploaded_at),
                "bytes": row.size,
            }
            if row
            else None
        ),
        "can_edit": ws.can("admin"),
    }


@router.put("/org/report-template")
async def put_template(body: TemplateIn, claims: Claims, db: DbSession) -> dict:
    owner = org_owner(claims)
    ws = await _member(claims)
    _admin_only(ws)
    name = re.sub(r"\s+", " ", body.name).strip()[:MAX_NAME]
    if not name:
        raise _err(400, "bad_name", "Give the template a name.")
    filename = _FILENAME_BAD.sub("", body.filename).strip()[:120] or "template.docx"
    if not filename.lower().endswith(".docx"):
        raise _err(400, "not_docx", "Upload a Word document (.docx).")
    if len(body.docx_base64) > (TEMPLATE_MAX_BYTES * 4) // 3 + 8:
        raise _err(413, "too_large", "Word templates must be 4 MB or smaller.")
    try:
        data = base64.b64decode(body.docx_base64, validate=True)
    except (binascii.Error, ValueError):
        raise _err(400, "not_docx", "That file is not a Word document (.docx).") from None
    try:
        # CPU work on an untrusted file: keep it off the event loop.
        await asyncio.to_thread(check_template, data)
    except TemplateError as e:
        raise _err(400, "bad_template", str(e)) from None
    await db.execute(
        text(
            "INSERT INTO org_report_templates (tenant_key, name, filename, docx, uploaded_by, uploaded_at) "
            "VALUES (:tk, :n, :f, :d, :u, now()) "
            "ON CONFLICT (tenant_key) DO UPDATE SET name = EXCLUDED.name, filename = EXCLUDED.filename, "
            "docx = EXCLUDED.docx, uploaded_by = EXCLUDED.uploaded_by, uploaded_at = now()"
        ),
        {"tk": owner, "n": name, "f": filename, "d": data, "u": claims["sub"]},
    )
    await org_audit.record(
        db, owner, ws.user_id, "report_template.set", role=ws.role, object_type="report_template",
        detail={"filename": filename, "bytes": len(data)},
    )
    await db.commit()
    return await get_template(claims, db)


@router.delete("/org/report-template")
async def delete_template(claims: Claims, db: DbSession) -> dict:
    owner = org_owner(claims)
    ws = await _member(claims)
    _admin_only(ws)
    await db.execute(text("DELETE FROM org_report_templates WHERE tenant_key = :tk"), {"tk": owner})
    await org_audit.record(
        db, owner, ws.user_id, "report_template.delete", role=ws.role, object_type="report_template"
    )
    await db.commit()
    return {"template": None, "can_edit": True}


@router.get("/org/email-layout")
async def get_email_layout(claims: Claims, db: DbSession) -> dict:
    """The organization's email layout (email_layout.py), or null for the plain column."""
    owner = org_owner(claims)
    await _member(claims)
    return {"layout": await email_layout.load(db, owner)}


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------


@router.get("/org/reports")
async def list_reports(
    claims: Claims,
    db: DbSession,
    scope: Annotated[str | None, Query(max_length=100)] = None,
) -> dict:
    owner = org_owner(claims)
    ws = await _member(claims)
    if scope is not None and not _SCOPE.match(scope):
        raise _err(400, "bad_scope", "Unknown report scope.")
    visible = await visible_lists(db, ws)
    if scope and not scope_allowed(visible, scope):
        raise _not_found()
    # A scoped viewer's scopes go into the query, so the limit counts only
    # reports they can read.
    allowed = None
    if visible is not None:
        keys = await db.execute(
            text("SELECT DISTINCT scope_key FROM org_reports WHERE tenant_key = :tk"), {"tk": owner}
        )
        allowed = [k for k in keys.scalars() if scope_allowed(visible, k)]
    rows = (
        await db.execute(
            text(
                f"SELECT {_COLS} FROM org_reports WHERE tenant_key = :tk"
                + (" AND scope_key = :sc" if scope else "")
                + (" AND scope_key = ANY(:allowed)" if allowed is not None else "")
                + " ORDER BY created_at DESC, id LIMIT :lim"
            ),
            {"tk": owner, "sc": scope, "lim": HISTORY_LIMIT, "allowed": allowed},
        )
    ).all()
    return {"reports": [_wire(r, with_sections=False) for r in rows]}


@router.post("/org/reports", status_code=201)
async def create_report(body: ReportIn, claims: Claims, db: DbSession) -> dict:
    owner = org_owner(claims)
    ws = await _member(claims, "editor")
    if not _SCOPE.match(body.scope):
        raise _err(400, "bad_scope", "Unknown report scope.")
    sections = _sections(body.sections)
    title = _title(body.title)
    if body.approve and not _has_text(sections):
        raise _err(400, "empty", "An empty report cannot be approved.")
    if body.period and body.period.start > body.period.end:
        raise _err(400, "bad_period", "The report's dates are out of order.")
    count = (
        await db.execute(
            text("SELECT count(*) FROM org_reports WHERE tenant_key = :tk AND scope_key = :sc"),
            {"tk": owner, "sc": body.scope},
        )
    ).scalar_one()
    if count >= MAX_REPORTS_PER_SCOPE:
        raise _err(
            409,
            "history_full",
            "This report history is full. Contact support to archive older reports.",
        )
    user, name = claims["sub"], _name(body.author)
    rid = uuid.uuid4()
    status = "approved" if body.approve else "draft"
    await db.execute(
        text(
            "INSERT INTO org_reports (id, tenant_key, scope_key, scope_label, kind, title, period_start, period_end, "
            " sections, status, revision, created_by, created_by_name, updated_by, updated_by_name, "
            " approved_by, approved_by_name, approved_at) "
            "VALUES (:id, :tk, :sc, :sl, :k, :t, :ps, :pe, CAST(:s AS jsonb), :st, 1, :u, :n, :u, :n, "
            " :ab, :an, CASE WHEN :ap THEN now() END)"
        ),
        {
            "id": rid,
            "tk": owner,
            "sc": body.scope,
            "sl": _name(body.scope_label) if body.scope_label else None,
            "k": body.kind,
            "t": title,
            "ps": body.period.start if body.period else None,
            "pe": body.period.end if body.period else None,
            "s": json.dumps(sections),
            "st": status,
            "u": user,
            "n": name,
            "ab": user if body.approve else None,
            "an": name if body.approve else None,
            "ap": body.approve,
        },
    )
    await _log(db, rid, 1, "approved" if body.approve else "drafted", title, sections, user, name)
    await org_audit.record(
        db, owner, user, "report.approve" if body.approve else "report.create", role=ws.role,
        object_type="report", object_id=rid, detail={"scope": body.scope, "revision": 1},
    )
    await db.commit()
    return {"report": _wire(await _one(db, owner, str(rid)))}


async def scope_notes(
    db: AsyncSession,
    owner: str,
    scope: str | None,
    bill_refs: list[str] | None = None,
    *,
    visible: frozenset[str] | None = None,
) -> list[dict]:
    """The organization's notes a report for `scope` reads, by bill.

    For each bill, the notes written for this scope when there are any, else
    its general notes. `scope` None or "all" reads general notes only. When
    `visible` is set (a scoped team leader), only bills on those lists are
    returned."""
    allowed_bills = await bills_on_lists(db, owner, visible) if visible is not None else None
    if allowed_bills is not None and not allowed_bills:
        return []
    scoped = None if scope in (None, "", GENERAL_SCOPE) else scope
    rows = (
        await db.execute(
            text(
                """
                SELECT note_id, bill_ref, author_name, body, scope, updated_at
                FROM org_bill_notes n
                WHERE n.tenant_key = :tk AND n.visibility = 'organization'
                  AND (CAST(:refs AS text[]) IS NULL OR n.bill_ref = ANY(CAST(:refs AS text[])))
                  AND (
                    n.scope = CAST(:sc AS text)
                    OR (
                      n.scope IS NULL
                      AND NOT EXISTS (
                        SELECT 1 FROM org_bill_notes o
                        WHERE o.tenant_key = n.tenant_key AND o.bill_ref = n.bill_ref
                          AND o.visibility = 'organization' AND o.scope = CAST(:sc AS text)
                      )
                    )
                  )
                ORDER BY n.bill_ref, n.created_at, n.note_id
                """
            ),
            {"tk": owner, "sc": scoped, "refs": bill_refs},
        )
    ).all()
    out = [
        {
            "id": r.note_id,
            "bill_ref": r.bill_ref,
            "body": r.body,
            "scope": r.scope,
            "visibility": "organization",
            "author_name": r.author_name,
            "updated_at": _iso(r.updated_at),
            "source": "note",
        }
        for r in rows
    ]
    if allowed_bills is not None:
        out = [n for n in out if ref_key(n["bill_ref"]) in allowed_bills]
    # The team note a member writes on a bill's page is their review-desk note
    # (org_review_entries.note, PUT /org/review/bills/.../review), not an
    # org_bill_notes row, so a report read only org_bill_notes showed that bill
    # blank ("Add a note") beside bills whose notes came from the other store.
    # Desk notes are general notes: they show wherever general notes show, and
    # for a scoped report on a bill with no note written for that scope.
    covered = {ref_key(n["bill_ref"]) for n in out if scoped and n["scope"] == scoped}
    out += await _desk_notes(db, owner, bill_refs, covered, allowed_bills=allowed_bills)
    hidden = await hidden_refs(db, [n["bill_ref"] for n in out])
    return [n for n in out if n["bill_ref"] not in hidden]


async def _desk_notes(
    db: AsyncSession,
    owner: str,
    bill_refs: list[str] | None,
    covered: set[str],
    *,
    allowed_bills: set[str] | None = None,
) -> list[dict]:
    """Review-desk notes as report notes, one per member and bill, oldest first.
    `covered` names bills that already have a note written for the report's own
    scope; a scoped note wins there, the same rule general org notes follow."""
    if not owner.startswith("org:"):
        return []
    if allowed_bills is not None and not allowed_bills:
        return []
    wanted = {ref_key(r) for r in bill_refs} if bill_refs else None
    rows = (
        await db.execute(
            text(
                """
                SELECT bill_key, user_id, by_name, note, updated_at
                FROM org_review_entries
                WHERE org_id = :o AND note IS NOT NULL AND btrim(note) <> ''
                ORDER BY bill_key, updated_at, user_id
                """
            ),
            {"o": owner[4:]},
        )
    ).all()
    out = []
    for r in rows:
        key = ref_key(r.bill_key)
        if (wanted is not None and key not in wanted) or key in covered:
            continue
        if allowed_bills is not None and key not in allowed_bills:
            continue
        out.append(
            {
                "id": f"desk|{r.user_id}|{r.bill_key}",
                "bill_ref": f"bill:{r.bill_key}",
                "body": r.note,
                "scope": None,
                "visibility": "organization",
                "author_name": r.by_name,
                "updated_at": _iso(r.updated_at),
                "source": "review_desk",
            }
        )
    return out


@router.get("/org/report-notes")
async def get_report_notes(
    claims: Claims,
    db: DbSession,
    scope: Annotated[str | None, Query(max_length=100)] = None,
    bill: Annotated[list[str] | None, Query()] = None,
) -> dict:
    """The bill notes a report for one scope shows (see scope_notes)."""
    owner = org_owner(claims)
    ws = await _member(claims)
    if scope is not None and not _SCOPE.match(scope):
        raise _err(400, "bad_scope", "Unknown report scope.")
    # General notes are open to a scoped viewer on the bills of their lists.
    if not is_general(scope):
        await _readable(db, ws, scope)
    visible = await visible_lists(db, ws)
    refs = [b[:120] for b in (bill or [])[:500] if b] or None
    return {
        "scope": scope or GENERAL_SCOPE,
        "notes": await scope_notes(db, owner, scope, refs, visible=visible),
    }


MAX_SPONSOR_REFS = 200
_BILL_REF = re.compile(r"^([0-9]{4}[A-Z0-9]{0,8}):([A-Z]{1,4}[0-9]{1,6})$")


@router.get("/org/report-sponsors")
async def get_report_sponsors(
    claims: Claims,
    db: DbSession,
    response: Response,
    refs: Annotated[str, Query(max_length=MAX_SPONSOR_REFS * 24)],
) -> dict:
    """Each bill's sponsors for a report, from the record.

    `refs` is a comma list of `<session>:<bill>` keys ("2025R:HB1001"), up to
    MAX_SPONSOR_REFS. A bill with no member sponsor rows shows its filer
    (bills.filed_by, such as "Joint Budget Committee") as the primary sponsor.
    A ref that names no stored bill, or a hidden one, is left out."""
    response.headers["Cache-Control"] = "private, no-store"
    await _member(claims)
    wanted: list[tuple[str, str]] = []
    for raw in refs.split(","):
        ref = raw.strip().upper()
        if not ref:
            continue
        m = _BILL_REF.match(ref)
        if not m:
            raise _err(400, "bad_ref", "Each ref is a session and bill, like 2025R:HB1001.")
        if (m.group(1), m.group(2)) not in wanted:
            wanted.append((m.group(1), m.group(2)))
    if not wanted or len(wanted) > MAX_SPONSOR_REFS:
        raise _err(400, "bad_refs", f"Send 1 to {MAX_SPONSOR_REFS} bill refs.")
    rows = (
        await db.execute(
            text(
                """
                SELECT b.id, s.code || ':' || b.bill_id AS ref
                FROM bills b JOIN sessions s ON s.id = b.session_id
                WHERE s.jurisdiction = 'AR'
                  AND upper(s.code || ':' || b.bill_id) = ANY(:refs)
                  AND NOT bill_is_hidden(b.id)
                """
            ),
            {"refs": [f"{a}:{b}" for a, b in wanted]},
        )
    ).all()
    summaries = await sponsor_summaries(db, [r.id for r in rows])
    return {"sponsors": {r.ref: summaries[r.id] for r in rows if r.id in summaries}}


@router.get("/org/reports/{report_id}")
async def get_report(report_id: str, claims: Claims, db: DbSession) -> dict:
    owner = org_owner(claims)
    ws = await _member(claims)
    row = await _one(db, owner, report_id)
    await _readable(db, ws, row.scope_key)
    visible = await visible_lists(db, ws)
    revs = (
        await db.execute(
            text(
                "SELECT revision, action, title, by_user, by_name, at FROM org_report_revisions "
                "WHERE report_id = :r ORDER BY revision DESC"
            ),
            {"r": row.id},
        )
    ).all()
    return {
        "report": _wire(row),
        # The organization's notes for this report's scope as they stand now.
        "bill_notes": await scope_notes(db, owner, row.scope_key, visible=visible),
        "history": [
            {
                "revision": r.revision,
                "action": r.action,
                "title": r.title,
                "by": r.by_user,
                "name": r.by_name,
                "at": _iso(r.at),
            }
            for r in revs
        ],
    }


@router.put("/org/reports/{report_id}")
async def edit_report(report_id: str, body: ReportEdit, claims: Claims, db: DbSession) -> dict:
    owner = org_owner(claims)
    ws = await _member(claims, "editor")
    row = await _one(db, owner, report_id, lock=True)
    if body.revision != row.revision:
        raise _err(409, "stale", "Someone changed this report. Reload it before saving.")
    sections = _sections(body.sections) if body.sections is not None else row.sections
    title = _title(body.title) if body.title is not None else row.title
    changed = sections != row.sections or title != row.title
    if not changed and body.approve is None:
        return {"report": _wire(row)}
    # An edit clears the approval unless this same save approves it.
    approve = body.approve is True
    if not changed and approve == (row.status == "approved"):
        return {"report": _wire(row)}
    if approve and not _has_text(sections):
        raise _err(400, "empty", "An empty report cannot be approved.")
    status = "approved" if approve else "edited"
    action = "approved" if approve else ("edited" if changed else "reopened")
    user, name = claims["sub"], _name(body.author)
    revision = row.revision + 1
    await db.execute(
        text(
            "UPDATE org_reports SET title = :t, sections = CAST(:s AS jsonb), status = :st, revision = :rev, "
            " updated_by = :u, updated_by_name = :n, updated_at = now(), "
            " approved_by = :ab, approved_by_name = :an, approved_at = CASE WHEN :ap THEN now() END "
            "WHERE id = :id AND tenant_key = :tk AND revision = :old"
        ),
        {
            "t": title,
            "s": json.dumps(sections),
            "st": status,
            "rev": revision,
            "u": user,
            "n": name,
            "ab": user if approve else None,
            "an": name if approve else None,
            "ap": approve,
            "id": row.id,
            "tk": owner,
            "old": row.revision,
        },
    )
    await _log(db, row.id, revision, action, title, sections, user, name)
    await org_audit.record(
        db, owner, user, {"approved": "report.approve", "edited": "report.edit"}.get(action, "report.reopen"),
        role=ws.role, object_type="report", object_id=row.id,
        detail={"scope": row.scope_key, "revision": revision},
    )
    await db.commit()
    return {"report": _wire(await _one(db, owner, report_id))}


def _doc(row: Any) -> ReportDoc:
    bits = []
    if row.scope_label and row.scope_label != row.title:
        bits.append(row.scope_label)
    if row.period_start and row.period_end:
        bits.append(f"{_day(row.period_start)} to {_day(row.period_end)}")
    if row.approved_at:
        bits.append(f"Approved {_day(row.approved_at.astimezone(UTC).date())}")
    return ReportDoc(
        title=row.title, subtitle=". ".join(bits) + ("." if bits else ""), sections=row.sections
    )


def _day(d: date) -> str:
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def _file_stem(row: Any) -> str:
    stem = re.sub(r"[^a-z0-9]+", "-", f"{row.title} {row.period_end or ''}".lower()).strip("-")
    return (stem or "report")[:80]


@router.get("/org/reports/{report_id}/export")
async def export_report(
    report_id: str,
    claims: Claims,
    db: DbSession,
    format: Annotated[Literal["docx", "text"], Query()] = "docx",
) -> Response:
    owner = org_owner(claims)
    ws = await _member(claims)
    row = await _one(db, owner, report_id)
    await _readable(db, ws, row.scope_key)
    if row.status != "approved":
        raise _err(409, "not_approved", "Approve the report before exporting it.")
    doc = _doc(row)
    stem = _file_stem(row)
    await org_audit.record(
        db, owner, ws.user_id, "report.export", role=ws.role, object_type="report",
        object_id=row.id, detail={"format": format, "revision": row.revision},
    )
    await db.commit()
    if format == "text":
        return Response(
            report_text(doc),
            media_type="text/plain; charset=utf-8",
            headers={
                "content-disposition": f'attachment; filename="{stem}.txt"',
                "cache-control": "private, no-store",
            },
        )
    tpl = (
        await db.execute(
            text("SELECT docx FROM org_report_templates WHERE tenant_key = :tk"), {"tk": owner}
        )
    ).first()
    try:
        # Build first: a broken template must answer with an error, never a broken Word file.
        data = (
            await asyncio.to_thread(fill_template, bytes(tpl.docx), doc) if tpl else plain_docx(doc)
        )
    except (TemplateError, UnicodeDecodeError, KeyError):
        logger.warning("org report template unusable for export")
        raise _err(
            503,
            "template_unusable",
            "Your organization's Word template could not be used. Upload it again.",
        ) from None
    return Response(
        data,
        media_type=DOCX_TYPE,
        headers={
            "content-disposition": f'attachment; filename="{stem}.docx"',
            "cache-control": "private, no-store",
            "x-report-template": "organization" if tpl else "plain",
        },
    )
