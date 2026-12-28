"""Bill reviews: send a bill to anyone, they comment on it without an account.

A signed-in reader sends one bill to one or more email addresses. Each
recipient gets a link with their own unguessable token. The link opens a public
page in StateGov (review.html) that shows the bill's text and takes
comments on the whole bill, a printed line, or a section. Comments come back to
the sender through GET /api/me/reviews.

Routes:

    POST   /api/reviews                          signed in: create, 1 to 20 recipients
    GET    /api/me/reviews                       signed in: what I sent, with comments
    GET    /api/me/reviews/{id}                  signed in: one send
    POST   /api/me/reviews/{id}/seen             signed in: mark its comments read
    DELETE /api/me/reviews/{id}                  signed in: close the links (editors, or
                                                 a team leader on links they sent)
    GET    /api/reviews/public/{token}           no login: the bill, the sender's name and note.
                                                 Read only: never stamps "opened"
    POST   /api/reviews/public/{token}/opened    no login: the page, once a person has it
                                                 open, records the first open (204)
    POST   /api/reviews/{token}/opened           the same, short form
    POST   /api/reviews/public/{token}/comments  no login: leave a comment

Email is behind REVIEW_EMAIL_ENABLED (default off). Off, nothing is mailed to
anyone: POST /api/reviews returns each link and the sender sends it. On, the
invitation and the sender's "new comment" notice go through organization mail
(org_mail/send.py: logged, idempotent, suppressions and its gates honored,
Reply-To the other person, and the sender notice only when their account has
email turned on). `send_email: false` on one send creates its links and emails
nobody, whatever the settings say.

Each send keeps the bill's newest version and amendment count from when it
went out (or what the sender's app says it showed). Read back, a send carries
`amended_since_review` when the bill has a newer version or more amendments
since (review_baseline.py).

What a recipient can see about the sender: the name they send under, their
note and question. Never their address, firm, other sends or other recipients.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
import uuid
from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import org_audit, report_access, review_baseline
from ..auth import active_org_id, get_clerk_claims, user_for_clerk_id
from ..config import get_settings
from ..db import get_session
from ..email_links import normalize_email
from ..entitlements import require_feature
from ..models import Bill, BillVersion, BillVersionText, Session
from ..org_mail import templates
from ..org_mail.send import UNNAMED_SENDER, Message, deliver
from ..org_roles import require_tenant_role, workspace_for
from ..review_text import bill_lines, find_line, find_section
from ..review_tokens import seal, token_hash, unseal
from ..team_roles import bills_on_lists, require_markup
from ..visibility import bill_visible
from ..watch_list_scope import visible_lists
from ..workers import notifier
from ..workers.version_identity import stable_link, version_identity_verified
from ._jurisdiction import resolve_jurisdiction

logger = logging.getLogger(__name__)

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]

router = APIRouter(tags=["reviews"])

# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------

MAX_RECIPIENTS = 20
# Recipients one account may add in any 24 hours, across every send.
DAILY_RECIPIENT_CAP = 60
# Sends one account may make in a short window (a double click, a script).
SEND_WINDOW_S = 600.0
SENDS_PER_WINDOW = 10
NOTE_MAX = 1000
QUESTION_MAX = 300
NAME_MAX = 80
COMMENT_MAX = 4000
# Comments one link may ever take, and per IP address in a short window.
COMMENTS_PER_LINK = 200
COMMENT_WINDOW_S = 600.0
COMMENTS_PER_IP_WINDOW = 30
PAGE_WINDOW_S = 60.0
PAGES_PER_IP_WINDOW = 60
# The sender is emailed about a recipient's comments at most once per window.
SENDER_NOTICE_EVERY = timedelta(minutes=30)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
_ANCHOR_LINE = re.compile(r"^line:(\d{1,4})-(\d{1,3})$")
_ANCHOR_SECTION = re.compile(r"^section:([0-9]{1,4}[A-Za-z]?)$")

_hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)


def reset_rate_limits() -> None:
    _hits.clear()


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        parts = [p.strip() for p in fwd.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else "unknown"


def _limit(key: tuple[str, str], window: float, most: int, code: str, message: str) -> None:
    """In-process sliding window. Basic on purpose: the daily cap and the
    per-link comment cap are counted in the database and hold across replicas."""
    now = time.monotonic()
    q = _hits[key]
    while q and now - q[0] >= window:
        q.popleft()
    if len(q) >= most:
        retry = max(1, int(window - (now - q[0])) + 1)
        raise HTTPException(
            status_code=429,
            detail={"code": code, "message": message},
            headers={"Retry-After": str(retry)},
        )
    q.append(now)
    if len(_hits) > 50_000:
        for k in [k for k, v in _hits.items() if not v or now - v[-1] >= window]:
            _hits.pop(k, None)


def _err(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


def _clean(value: str | None, most: int) -> str | None:
    if value is None:
        return None
    out = re.sub(r"[ \t]+", " ", str(value)).strip()
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out[:most] if out else None


def _clean_line(value: str | None, most: int) -> str | None:
    if value is None:
        return None
    out = re.sub(r"\s+", " ", str(value)).strip()
    return out[:most] if out else None


# ---------------------------------------------------------------------------
# Email (behind REVIEW_EMAIL_ENABLED)
# ---------------------------------------------------------------------------


def email_ready() -> bool:
    """Whether review mail may go out at all. Every send checks this first."""
    s = get_settings()
    return bool(s.review_email_enabled and s.resend_api_key and s.email_link_secret)


async def _deliver(db: AsyncSession, m: Message) -> str:
    """The one send call: organization mail (logged, idempotent, suppression
    and its own gates), behind ALERT_EMAIL_ONLY_TO as well. Returns its status.
    Tests replace it with a fake."""
    if not notifier._alert_email_allowed(get_settings(), m.to):
        logger.info("review mail held: not on ALERT_EMAIL_ONLY_TO")
        return "held"
    return await deliver(db, m)


def _review_link(token: str) -> str:
    base = get_settings().review_page_url
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}t={quote(token, safe='')}"


def _day(dt: datetime) -> str:
    return f"{dt.strftime('%b')} {dt.day}, {dt.year}"


async def _org_name_for(db: AsyncSession, tenant_key: str | None) -> str | None:
    """The organization a send went out from, by name, for the email's attribution."""
    if not tenant_key or not tenant_key.startswith("org:"):
        return None
    from ..org_mail import sources

    try:
        return await sources.org_display_name(db, tenant_key[4:])
    except Exception:
        logger.exception("review org name lookup failed")
        return None


async def _email_invitation(
    db: AsyncSession, row: dict[str, Any], bill: dict[str, Any], sender: dict[str, str | None]
) -> str:
    """Email one reviewer their link. Its org mail status, or "off"."""
    if not email_ready():
        return "off"
    to = normalize_email(row["email"])
    r = templates.review_invitation_email(
        to=to,
        first_name=_first_name(row.get("name")),
        sender_name=row["sender_name"],
        org_name=bill.get("org_name"),
        bill_id=bill["bill_id"],
        bill_title=bill.get("title"),
        question=row.get("question"),
        note=row.get("note"),
        link=_review_link(row["token"]),
        expires_text=_day(row["expires_at"]),
        pdf_url=bill.get("pdf_url"),
    )
    return await _deliver(
        db,
        Message(
            kind="review_invitation",
            dedupe_key=f"review_invitation:{row['id']}",
            to=to,
            subject=r.subject,
            html=r.html,
            text=r.text,
            owner_key=sender["owner_key"],
            org_id=sender["org_id"],
            org_name=bill.get("org_name"),
            reply_to=sender["email"],
            from_person=row["sender_name"],
            items=[str(row["id"])],
            meta={"bill": bill["bill_id"]},
        ),
    )


def _first_name(name: str | None) -> str | None:
    w = (name or "").strip().split()
    if not w or "@" in w[0]:
        return None
    return w[0][:40]


def _feedback_link(row: dict[str, Any]) -> str:
    """The sender's own page for one send's replies, opened at that bill's feedback."""
    route = f"#/bill/{row['session_code']}:{row['bill_number']}?feedback={row['request_id']}"
    try:
        return templates.app_url(route)
    except Exception:  # pragma: no cover - settings always load in practice
        return get_settings().review_app_url


async def _notify_sender(db: AsyncSession, recipient_id: uuid.UUID, comment: dict[str, Any]) -> bool:
    """Email the sender that a comment came back, at most once per window per
    recipient. Needs the flag, the sender's own email opt-in and an address.
    Reply-To is the address the sender typed for that reviewer, never one given
    on the public page."""
    if not email_ready():
        return False
    row = (
        await db.execute(
            text(
                """
                SELECT u.email, u.email_enabled, u.clerk_user_id, r.sender_tenant_key,
                       rr.sender_notified_at, b.bill_id AS bill_number,
                       rr.email AS recipient_email, rr.name AS recipient_name,
                       s.code AS session_code, r.id AS request_id
                FROM review_recipients rr
                JOIN review_requests r ON r.id = rr.request_id
                JOIN users u ON u.id = r.sender_user_id
                JOIN bills b ON b.id = r.bill_id
                JOIN sessions s ON s.id = b.session_id
                WHERE rr.id = :rid
                  AND NOT bill_is_hidden(b.id)
                """
            ),
            {"rid": recipient_id},
        )
    ).mappings().first()
    if row is None or not row["email_enabled"] or not row["email"]:
        return False
    last = row["sender_notified_at"]
    if last is not None and datetime.now(UTC) - last < SENDER_NOTICE_EVERY:
        return False
    to = normalize_email(row["email"])
    who = comment.get("reviewer_name") or row["recipient_name"] or row["recipient_email"]
    where = comment.get("where") or "the bill"
    r = templates.review_comment_email(
        to=to, who=who, bill_id=row["bill_number"], where=where, comment=comment["body"][:600],
        link=_feedback_link(dict(row)), settings_url=templates.app_url("#/settings?section=alerts"),
    )
    tenant = row["sender_tenant_key"] or ""
    org_id = tenant[4:] if tenant.startswith("org:") else None
    st = await _deliver(
        db,
        Message(
            kind="review_comment",
            dedupe_key=f"review_comment:{comment['id']}",
            to=to,
            subject=r.subject,
            html=r.html,
            text=r.text,
            owner_key=f"user:{row['clerk_user_id']}",
            org_id=org_id,
            reply_to=row["recipient_email"],
            items=[str(recipient_id)],
            meta={"bill": row["bill_number"]},
        ),
    )
    ok = st == "sent"
    if ok:
        await db.execute(
            text("UPDATE review_recipients SET sender_notified_at = now() WHERE id = :rid"),
            {"rid": recipient_id},
        )
    return ok


# ---------------------------------------------------------------------------
# Bills and versions
# ---------------------------------------------------------------------------


async def _resolve_bill(
    db: AsyncSession, bill_id: str, session_code: str | None, jurisdiction: str | None
) -> tuple[Bill, Session]:
    try:
        bid = uuid.UUID(bill_id)
    except ValueError:
        bid = None
    stmt = select(Bill, Session).join(Session, Bill.session_id == Session.id).where(bill_visible(Bill.id))
    if bid is not None:
        stmt = stmt.where(Bill.id == bid)
    else:
        stmt = stmt.where(Bill.bill_id == bill_id.strip().upper())
        juris = resolve_jurisdiction(jurisdiction)
        if juris is not None:
            stmt = stmt.where(Session.jurisdiction == juris)
        if session_code:
            stmt = stmt.where(Session.code == session_code)
        else:
            stmt = stmt.order_by(Session.year.desc())
    row = (await db.execute(stmt.limit(1))).first()
    if row is None:
        raise _err(404, "bill_not_found", "That bill is not in the record.")
    return row[0], row[1]


def _readable(v: BillVersion, t: BillVersionText | None) -> bool:
    return bool(
        t is not None
        and t.extract_status == "ok"
        and (t.text_content or "").strip()
        and version_identity_verified(v.pdf_url, v.version_label, t.source_url, t.source_resolution)
    )


def _pdf_url(v: BillVersion, t: BillVersionText | None) -> str | None:
    """The official PDF for this version, the same rule the versions route uses."""
    if t is not None and t.source_resolution and version_identity_verified(
        v.pdf_url, v.version_label, t.source_url, t.source_resolution
    ):
        return stable_link(t.source_url)
    return stable_link(v.pdf_url)


async def _versions(db: AsyncSession, bill_uuid: uuid.UUID) -> list[tuple[BillVersion, BillVersionText | None]]:
    rows = (
        await db.execute(
            select(BillVersion, BillVersionText)
            .outerjoin(BillVersionText, BillVersionText.bill_version_id == BillVersion.id)
            .where(BillVersion.bill_id == bill_uuid)
            .order_by(
                BillVersion.filed_date.nullslast(),
                BillVersion.created_at,
                BillVersion.doc_id.nullslast(),
                BillVersion.id,
            )
        )
    ).all()
    return [(r[0], r[1]) for r in rows]


def _pick(
    versions: list[tuple[BillVersion, BillVersionText | None]], doc_id: int | None
) -> tuple[BillVersion, BillVersionText | None] | None:
    if doc_id is not None:
        for v, t in versions:
            if v.doc_id == doc_id:
                return v, t
        raise _err(422, "version_not_found", "That version of the bill is not in the record.")
    readable = [(v, t) for v, t in versions if _readable(v, t)]
    if readable:
        return readable[-1]
    return versions[-1] if versions else None


# ---------------------------------------------------------------------------
# Sender: create
# ---------------------------------------------------------------------------


class RecipientIn(BaseModel):
    email: str = Field(max_length=320)
    name: str | None = Field(default=None, max_length=200)


class ReviewIn(BaseModel):
    bill_id: str = Field(min_length=1, max_length=64)
    session_code: str | None = Field(default=None, max_length=16)
    jurisdiction: str | None = Field(default=None, max_length=8)
    doc_id: int | None = None
    recipients: list[RecipientIn] = Field(min_length=1, max_length=MAX_RECIPIENTS)
    note: str | None = Field(default=None, max_length=NOTE_MAX * 2)
    question: str | None = Field(default=None, max_length=QUESTION_MAX * 2)
    # Used only when the account has no name on file.
    sender_name: str | None = Field(default=None, max_length=200)
    # "feedback": an expert-feedback request from the app, answered with a stance.
    # Its invitation goes out whatever REVIEW_EMAIL_ENABLED says; organization
    # mail's own mode, kill switch and allowlist still apply.
    purpose: str | None = Field(default=None, pattern="^(review|feedback)$")
    # False: create the links and email nobody. The sender passes them on.
    send_email: bool = True
    # The answer-by day as the reader sees it, for the email ("Friday, Nov 20").
    due_text: str | None = Field(default=None, max_length=60)
    # The bill as the sender saw it, for "amended since review". Left out, the
    # bill's newest version and amendment count are taken from the record.
    # The version is a bill_versions id or its doc_id.
    reviewed_version_id: str | int | None = Field(default=None)
    reviewed_amendment_count: int | None = Field(default=None, ge=0, le=100_000)


def _owner(claims: dict) -> str:
    org = active_org_id(claims)
    return f"org:{org}" if org else f"user:{claims['sub']}"


async def _clerk_name(clerk_user_id: str) -> str | None:
    """The account's own name from Clerk, so a recipient sees the name the
    sender signed up under, not one typed into the request."""
    s = get_settings()
    if not s.clerk_secret_key:
        return None
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(
                f"{s.clerk_api_url}/v1/users/{clerk_user_id}",
                headers={"Authorization": f"Bearer {s.clerk_secret_key}"},
            )
        if r.status_code != 200:
            return None
        body = r.json()
        name = " ".join(p for p in (body.get("first_name"), body.get("last_name")) if p)
        return _clean_line(name, NAME_MAX)
    except Exception:
        logger.exception("clerk name lookup failed")
        return None


@router.post("/reviews", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_feature("feedback"))])
async def create_review(body: ReviewIn, claims: Claims, db: DbSession) -> dict:
    sub = claims["sub"]
    # Editors send for any bill; a team leader (team_roles.py) for a bill on
    # the lists they were given, checked once the bill is known.
    ws = await workspace_for(claims)
    if ws.is_org and not ws.can("editor") and not ws.membership_verified:
        ws.require("editor")
    await report_access.require(db, ws)
    _limit(("send", sub), SEND_WINDOW_S, SENDS_PER_WINDOW, "rate_limited",
           "Too many sends in a few minutes. Try again shortly.")

    # Recipients: valid, deduplicated, never the reader twice.
    seen: set[str] = set()
    recipients: list[tuple[str, str | None]] = []
    bad: list[str] = []
    for r in body.recipients:
        email = normalize_email(r.email)
        if not _EMAIL_RE.match(email) or len(email) > 254:
            bad.append(r.email.strip()[:80])
            continue
        if email in seen:
            continue
        seen.add(email)
        recipients.append((email, _clean_line(r.name, NAME_MAX)))
    if bad:
        raise HTTPException(
            status_code=422,
            detail={"code": "bad_email", "message": "Check these addresses.", "emails": bad},
        )
    if not recipients:
        raise _err(422, "no_recipients", "Add at least one email address.")

    user = await user_for_clerk_id(db, sub)
    sent_today = (
        await db.execute(
            text(
                """
                SELECT count(*) FROM review_recipients rr
                JOIN review_requests r ON r.id = rr.request_id
                WHERE r.sender_user_id = :uid AND rr.created_at > now() - interval '24 hours'
                """
            ),
            {"uid": user.id},
        )
    ).scalar_one()
    if sent_today + len(recipients) > DAILY_RECIPIENT_CAP:
        raise _err(
            429, "daily_cap",
            f"You can send to {DAILY_RECIPIENT_CAP} people a day. Try again tomorrow.",
        )

    bill, _session = await _resolve_bill(db, body.bill_id, body.session_code, body.jurisdiction)
    if ws.is_org and not ws.can("editor"):
        await require_markup(db, ws, f"{_session.code}:{bill.bill_id}")
    picked = _pick(await _versions(db, bill.id), body.doc_id)
    version, _vtext = picked if picked else (None, None)
    baseline = await review_baseline.snapshot(
        db, bill.id, body.reviewed_version_id, body.reviewed_amendment_count
    )

    sender_name = (
        await _clerk_name(sub)
        or _clean_line(body.sender_name, NAME_MAX)
        or UNNAMED_SENDER
    )
    note = _clean(body.note, NOTE_MAX)
    question = _clean(body.question, QUESTION_MAX)
    request_id = uuid.uuid4()
    expires = datetime.now(UTC) + timedelta(days=get_settings().review_link_days)
    await db.execute(
        text(
            """
            INSERT INTO review_requests
              (id, sender_user_id, sender_tenant_key, sender_name, bill_id, doc_id,
               version_label, note, question, reviewed_version_id, reviewed_amendment_count)
            VALUES (:id, :uid, :tk, :name, :bid, :doc, :label, :note, :q, :rv, :ra)
            """
        ),
        {
            "id": request_id, "uid": user.id, "tk": _owner(claims), "name": sender_name,
            "bid": bill.id, "doc": version.doc_id if version else None,
            "label": version.version_label if version else None, "note": note, "q": question,
            "rv": baseline.version_id, "ra": baseline.amendment_count,
        },
    )
    rows: list[dict[str, Any]] = []
    for email, name in recipients:
        rid = uuid.uuid4()
        token = secrets.token_urlsafe(24)
        await db.execute(
            text(
                """
                INSERT INTO review_recipients (id, request_id, token_hash, token_sealed, email, name, expires_at)
                VALUES (:id, :req, :hash, :sealed, :email, :name, :exp)
                """
            ),
            {"id": rid, "req": request_id, "hash": token_hash(token), "sealed": seal(token),
             "email": email, "name": name, "exp": expires},
        )
        rows.append({"id": rid, "token": token, "email": email, "name": name,
                     "expires_at": expires, "sender_name": sender_name, "note": note,
                     "question": question})
    await org_audit.record(
        db, _owner(claims), sub, "review.send", role=ws.role, object_type="review",
        object_id=request_id,
        detail={"bill": bill.bill_id, "recipients": len(rows), "purpose": body.purpose or "review",
                "emailed": body.send_email},
    )
    await db.commit()

    bill_info = {
        "bill_id": bill.bill_id,
        "title": bill.title,
        "org_name": await _org_name_for(db, _owner(claims)),
        "pdf_url": _version_pdf(version, _vtext, _session, bill),
    }
    # The send's own response carries every link, sealed copy or not.
    fresh = {row["id"]: row["token"] for row in rows}
    from ..org_mail import api as org_mail_api

    if not body.send_email:
        out = await _one(db, user.id, request_id, claims, fresh)
        out["mail"] = {
            "mode": org_mail_api.mode(),
            "status": {str(row["id"]): "link_only" for row in rows},
        }
        out["email_sent"] = False
        return out
    if body.purpose == "feedback":
        statuses = await org_mail_api.feedback_requests(
            db, claims, rows, bill_info, due_text=_clean_line(body.due_text, 60)
        )
        out = await _one(db, user.id, request_id, claims, fresh)
        out["mail"] = {"mode": org_mail_api.mode(), "status": statuses}
        out["email_sent"] = any(v == "sent" for v in statuses.values())
        return out
    org = active_org_id(claims)
    sender = {"owner_key": f"user:{sub}", "org_id": org, "email": user.email}
    statuses = {}
    for row in rows:
        try:
            st = await _email_invitation(db, row, bill_info, sender)
            statuses[str(row["id"])] = st
            if st == "sent":
                await db.execute(
                    text("UPDATE review_recipients SET emailed_at = now(), updated_at = now() WHERE id = :id"),
                    {"id": row["id"]},
                )
                await db.commit()
        except Exception:
            statuses[str(row["id"])] = "failed"
            logger.exception("review invitation send failed")
    out = await _one(db, user.id, request_id, claims, fresh)
    out["mail"] = {"mode": org_mail_api.mode(), "status": statuses}
    out["email_sent"] = any(v == "sent" for v in statuses.values())
    return out


# ---------------------------------------------------------------------------
# Sender: read, mark seen, revoke
# ---------------------------------------------------------------------------


def _where(kind: str, page: int | None, line: int | None, section: str | None) -> str:
    if kind == "line" and page is not None and line is not None:
        return f"page {page}, line {line}"
    if kind == "section" and section:
        return f"section {section}"
    return "the whole bill"


async def list_comment_alerts(
    db: AsyncSession,
    tenant_keys: list[str],
    limit: int,
    *,
    sender_id: uuid.UUID | None = None,
    allowed_bills: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Read replies for these workspaces and, in a personal inbox, the caller's own
    sends. `allowed_bills` (a scoped viewer) limits the workspaces' replies to
    those bills; the caller's own sends always show."""
    rows = await db.execute(
        text(
            """
            SELECT c.id, c.request_id, c.created_at, c.anchor_kind, c.anchor_page,
                   c.anchor_line, c.anchor_section, left(c.quote, 400) AS quote,
                   left(c.body, 240) AS snippet,
                   coalesce(c.reviewer_name, rr.name, rr.email) AS reviewer_name,
                   b.bill_id, b.title, s.code AS session_code, s.jurisdiction
            FROM review_requests r
            JOIN review_comments c ON c.request_id = r.id
            JOIN review_recipients rr ON rr.id = c.recipient_id AND rr.request_id = r.id
            JOIN bills b ON b.id = r.bill_id
            JOIN sessions s ON s.id = b.session_id
            WHERE (r.sender_user_id = :sender_id OR (
                    r.sender_tenant_key = ANY(:tenant_keys)
                    AND (CAST(:allowed_bills AS text[]) IS NULL
                         OR upper(s.code || ':' || b.bill_id) = ANY(CAST(:allowed_bills AS text[])))
                  ))
              AND NOT bill_is_hidden(b.id)
            ORDER BY c.created_at DESC, c.id
            LIMIT :limit
            """
        ),
        {
            "sender_id": sender_id,
            "tenant_keys": tenant_keys,
            "limit": limit,
            "allowed_bills": None if allowed_bills is None else sorted(allowed_bills),
        },
    )
    return [
        {
            "id": row.id,
            "event_type": "review_comment",
            "bill_id": row.bill_id,
            "title": row.title,
            "session_code": row.session_code,
            "jurisdiction": row.jurisdiction,
            "committee_id": None,
            "committee_name": None,
            "committee_chamber": None,
            "created_at": row.created_at,
            "dispatched_at": None,
            "payload": {
                "review_id": str(row.request_id),
                "comment_id": str(row.id),
                "reviewer_name": row.reviewer_name,
                "anchor": row.anchor_kind,
                "page": row.anchor_page,
                "line": row.anchor_line,
                "section": row.anchor_section,
                "where": _where(row.anchor_kind, row.anchor_page, row.anchor_line, row.anchor_section),
                "quote": row.quote,
                "snippet": row.snippet,
            },
        }
        for row in rows
    ]


async def _load(
    db: AsyncSession,
    user_id: uuid.UUID,
    request_ids: list[uuid.UUID] | None,
    limit: int,
    tenant_key: str | None = None,
    fresh: dict[uuid.UUID, str] | None = None,
    allowed_bills: set[str] | None = None,
    claims: dict | None = None,
) -> list[dict]:
    """Requests the user sent; with tenant_key, every request sent in that
    workspace. Only the sender is given the reviewers' links, and in an
    organization that keeps reports with its admins (report_access.py) only
    while they are an admin signed in to it."""
    if allowed_bills is not None and not allowed_bills:
        return []
    who = "r.sender_tenant_key = :tk" if tenant_key else "r.sender_user_id = :uid"
    reqs = (
        await db.execute(
            text(
                f"""
                SELECT r.id, r.created_at, r.doc_id, r.version_label, r.note, r.question,
                       r.sender_name, r.sender_user_id, r.sender_tenant_key,
                       b.bill_id AS bill_number, b.title,
                       s.code AS session_code, s.jurisdiction, r.bill_id AS bill_uuid,
                       r.reviewed_version_id, r.reviewed_amendment_count
                FROM review_requests r
                JOIN bills b ON b.id = r.bill_id
                JOIN sessions s ON s.id = b.session_id
                WHERE {who}
                  AND NOT bill_is_hidden(b.id)
                  AND (CAST(:ids AS uuid[]) IS NULL OR r.id = ANY(CAST(:ids AS uuid[])))
                  AND (CAST(:allowed_bills AS text[]) IS NULL
                       OR upper(s.code || ':' || b.bill_id) = ANY(CAST(:allowed_bills AS text[])))
                ORDER BY r.created_at DESC, r.id
                LIMIT :lim
                """
            ),
            {
                "uid": user_id,
                "tk": tenant_key,
                "ids": request_ids,
                "allowed_bills": sorted(allowed_bills) if allowed_bills is not None else None,
                "lim": limit,
            },
        )
    ).mappings().all()
    if not reqs:
        return []
    ids = [r["id"] for r in reqs]
    recips = (
        await db.execute(
            text(
                """
                SELECT id, request_id, token_sealed, email, name, status, expires_at, revoked_at,
                       opened_at, emailed_at, created_at
                FROM review_recipients WHERE request_id = ANY(:ids)
                ORDER BY created_at, email
                """
            ),
            {"ids": ids},
        )
    ).mappings().all()
    comments = (
        await db.execute(
            text(
                """
                SELECT c.id, c.request_id, c.recipient_id, c.anchor_kind, c.anchor_page,
                       c.anchor_line, c.anchor_section, c.quote, c.body, c.reviewer_name,
                       c.seen_at, c.created_at, rr.email AS recipient_email, rr.name AS recipient_name
                FROM review_comments c
                JOIN review_recipients rr ON rr.id = c.recipient_id
                WHERE c.request_id = ANY(:ids)
                ORDER BY c.created_at DESC, c.id
                """
            ),
            {"ids": ids},
        )
    ).mappings().all()
    held = await _held_workspaces(db, {r["sender_tenant_key"] for r in reqs}, claims)
    now = datetime.now(UTC)
    current = await review_baseline.revisions(db, [r["bill_uuid"] for r in reqs])
    still = await review_baseline.existing_versions(db, [r["reviewed_version_id"] for r in reqs])
    out = []
    for r in reqs:
        bill_now = current.get(r["bill_uuid"])
        baseline = review_baseline.Baseline(r["reviewed_version_id"], r["reviewed_amendment_count"])
        rs = [
            {
                "id": x["id"],
                "email": x["email"],
                "name": x["name"],
                "status": "revoked" if x["status"] == "revoked" else ("expired" if x["expires_at"] <= now else "open"),
                "link": _sender_link(x, fresh)
                if r["sender_user_id"] == user_id and r["sender_tenant_key"] not in held
                else None,
                "expires_at": x["expires_at"],
                "revoked_at": x["revoked_at"],
                "opened_at": x["opened_at"],
                "emailed_at": x["emailed_at"],
            }
            for x in recips
            if x["request_id"] == r["id"]
        ]
        cs = [
            {
                "id": c["id"],
                "recipient_id": c["recipient_id"],
                "reviewer_name": c["reviewer_name"] or c["recipient_name"],
                "recipient_email": c["recipient_email"],
                "anchor": c["anchor_kind"],
                "page": c["anchor_page"],
                "line": c["anchor_line"],
                "section": c["anchor_section"],
                "where": _where(c["anchor_kind"], c["anchor_page"], c["anchor_line"], c["anchor_section"]),
                "quote": c["quote"],
                "body": c["body"],
                "seen": c["seen_at"] is not None,
                "created_at": c["created_at"],
            }
            for c in comments
            if c["request_id"] == r["id"]
        ]
        out.append(
            {
                "id": r["id"],
                "created_at": r["created_at"],
                "sender_name": r["sender_name"],
                "mine": r["sender_user_id"] == user_id,
                "reviewed_at": r["created_at"],
                "bill": {
                    "bill_id": r["bill_number"],
                    "title": r["title"],
                    "session_code": r["session_code"],
                    "jurisdiction": r["jurisdiction"],
                    "version_id": str(bill_now.version_id) if bill_now and bill_now.version_id else None,
                    "amendment_count": bill_now.amendment_count if bill_now else None,
                    "latest_amendment_at": bill_now.latest_amendment_at if bill_now else None,
                },
                **review_baseline.fields(baseline, bill_now, r["reviewed_version_id"] in still),
                "doc_id": r["doc_id"],
                "version_label": r["version_label"],
                "note": r["note"],
                "question": r["question"],
                "email_sent": email_ready(),
                "recipients": rs,
                "comments": cs,
                "comment_count": len(cs),
                "new_count": sum(1 for c in cs if not c["seen"]),
            }
        )
    return out


async def _held_workspaces(
    db: AsyncSession, tenant_keys: set[str | None], claims: dict | None
) -> set[str | None]:
    """The organizations among these whose review links this caller may not have."""
    held = {k for k in tenant_keys if await report_access.admin_only(db, k)}
    if held and claims:
        ws = await workspace_for(claims)
        if ws.can("admin"):
            held.discard(ws.tenant_key)
    return held


def _sender_link(x: Any, fresh: dict[uuid.UUID, str] | None) -> str | None:
    token = (fresh or {}).get(x["id"]) or unseal(x["token_sealed"])
    return _review_link(token) if token else None


async def _one(
    db: AsyncSession,
    user_id: uuid.UUID,
    request_id: uuid.UUID,
    claims: dict,
    fresh: dict[uuid.UUID, str] | None = None,
) -> dict:
    found = await _load(db, user_id, [request_id], 1, fresh=fresh, claims=claims)
    if not found:
        raise _err(404, "not_found", "No such review.")
    return found[0]


def _uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as e:
        raise _err(404, "not_found", "No such review.") from e


@router.get("/me/reviews")
async def list_reviews(claims: Claims, db: DbSession, limit: int = 50) -> dict:
    user = await user_for_clerk_id(db, claims["sub"])
    items = await _load(db, user.id, None, max(1, min(limit, 200)), claims=claims)
    return {
        "reviews": items,
        "new_count": sum(i["new_count"] for i in items),
        "email_enabled": email_ready(),
    }


@router.get("/org/reviews")
async def list_org_reviews(claims: Claims, db: DbSession, limit: int = 100) -> dict:
    """Every feedback request sent in the caller's workspace, with the answers.

    Any member of the organization reads them. The reviewers' private links
    go only to the person who sent each request."""
    ws = await workspace_for(claims)
    if ws.is_org and not ws.membership_verified:
        raise _err(
            403,
            "org_membership_required",
            "Your membership in this organization could not be confirmed.",
        )
    user = await user_for_clerk_id(db, claims["sub"])
    visible = await visible_lists(db, ws)
    allowed_bills = await bills_on_lists(db, ws.tenant_key, visible) if visible is not None else None
    items = await _load(
        db,
        user.id,
        None,
        max(1, min(limit, 300)),
        tenant_key=ws.tenant_key,
        allowed_bills=allowed_bills,
        claims=claims,
    )
    return {"reviews": items, "workspace": ws.tenant_key, "email_enabled": email_ready()}


@router.get("/me/reviews/{review_id}")
async def get_review(review_id: str, claims: Claims, db: DbSession) -> dict:
    user = await user_for_clerk_id(db, claims["sub"])
    return await _one(db, user.id, _uuid(review_id), claims)


async def _sender_tenant_key(db: AsyncSession, rid: uuid.UUID) -> str | None:
    return (
        await db.execute(text("SELECT sender_tenant_key FROM review_requests WHERE id = :rid"), {"rid": rid})
    ).scalar_one_or_none()


@router.post("/me/reviews/{review_id}/seen", status_code=status.HTTP_204_NO_CONTENT)
async def mark_seen(review_id: str, claims: Claims, db: DbSession) -> Response:
    """Mark a send's comments read. In an organization the read marks are
    shared on the workspace's review desk, so only an editor may set them."""
    user = await user_for_clerk_id(db, claims["sub"])
    rid = _uuid(review_id)
    await _one(db, user.id, rid, claims)
    await require_tenant_role(claims, await _sender_tenant_key(db, rid), "editor")
    await db.execute(
        text("UPDATE review_comments SET seen_at = now() WHERE request_id = :rid AND seen_at IS NULL"),
        {"rid": rid},
    )
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/me/reviews/{review_id}")
async def revoke_review(
    review_id: str, claims: Claims, db: DbSession, recipient_id: str | None = None
) -> dict:
    """Close the links. With recipient_id, only that person's link.

    Only the person who sent the request reaches it (`_one` reads the caller's
    own sends). In an organization that sender must be an editor, or a team
    leader closing links they sent themselves while still a member: a link an
    admin or another teammate sent is never theirs to close."""
    user = await user_for_clerk_id(db, claims["sub"])
    rid = _uuid(review_id)
    sent = await _one(db, user.id, rid, claims)
    tk = await _sender_tenant_key(db, rid)
    ws = await require_tenant_role(claims, tk, "viewer")
    if ws.is_org and not ws.can("editor"):
        if not ws.membership_verified:
            ws.require("editor")
        if not sent.get("mine"):
            raise _err(403, "not_sender", "Only the person who sent this link can close it.")
    params: dict[str, Any] = {"rid": rid}
    only = ""
    if recipient_id:
        params["one"] = _uuid(recipient_id)
        only = " AND id = :one"
    await db.execute(
        text(
            "UPDATE review_recipients SET status = 'revoked', revoked_at = now(), updated_at = now() "
            f"WHERE request_id = :rid AND status = 'active'{only}"
        ),
        params,
    )
    await org_audit.record(
        db, tk, claims["sub"], "review.revoke", role=ws.role, object_type="review", object_id=rid,
        detail={"recipient": recipient_id} if recipient_id else {"bill": (sent.get("bill") or {}).get("bill_id")},
    )
    await db.commit()
    return await _one(db, user.id, rid, claims)


# ---------------------------------------------------------------------------
# Public: the reviewer's page, no login
# ---------------------------------------------------------------------------


async def _by_token(db: AsyncSession, token: str) -> dict:
    if not _TOKEN_RE.match(token or ""):
        raise _err(404, "not_found", "This review link is not valid.")
    row = (
        await db.execute(
            text(
                """
                SELECT rr.id AS recipient_id, rr.request_id, rr.name AS recipient_name, rr.status,
                       rr.expires_at, rr.opened_at, r.created_at AS sent_at, r.sender_name, r.note,
                       r.question, r.doc_id, r.version_label, r.bill_id AS bill_uuid,
                       b.bill_id AS bill_number, b.title, s.code AS session_code,
                       s.name AS session_name, s.jurisdiction
                FROM review_recipients rr
                JOIN review_requests r ON r.id = rr.request_id
                JOIN bills b ON b.id = r.bill_id
                JOIN sessions s ON s.id = b.session_id
                WHERE rr.token_hash = :h
                  AND NOT bill_is_hidden(b.id)
                """
            ),
            {"h": token_hash(token)},
        )
    ).mappings().first()
    if row is None:
        raise _err(404, "not_found", "This review link is not valid.")
    if row["status"] == "revoked":
        raise _err(410, "revoked", "This review link was closed by the person who sent it.")
    if row["expires_at"] <= datetime.now(UTC):
        raise _err(410, "expired", "This review link has expired.")
    return dict(row)


async def _text_for(db: AsyncSession, bill_uuid: uuid.UUID, doc_id: int | None):
    """(version, text row) a review link shows: the version that was sent when
    its text is readable, else the bill's newest readable version, the same
    pick the bill reader and the send preview make (`_pick`).

    A send made before the bill's versions were ingested saved no doc_id, and a
    send of a version whose text came later or never came is just as blank:
    both read the bill's current text instead of "not in the record yet".
    (None, None) only when the bill has no version at all."""
    versions = await _versions(db, bill_uuid)
    sent = next((vt for vt in versions if doc_id is not None and vt[0].doc_id == doc_id), None)
    if sent is not None and _readable(*sent):
        return sent
    current = _pick(versions, None)
    if current is not None and _readable(*current):
        return current
    return sent or current or (None, None)


def _version_pdf(
    version: BillVersion | None, vtext: BillVersionText | None, session: Any, bill: Any
) -> str | None:
    """The official PDF for a review page: the version's own archived link when
    it has one, else ArkLeg's FTPDocument PDF for the bill (never the HTML
    Bills/Detail page). None outside Arkansas with no version link."""
    if version is not None:
        own = _pdf_url(version, vtext)
        if own:
            return own
    return _official_pdf(getattr(session, "code", None), getattr(bill, "bill_id", None),
                         getattr(session, "jurisdiction", None))


def _official_pdf(session_code: str | None, bill_number: str | None, jurisdiction: str | None) -> str | None:
    if (jurisdiction or "AR") != "AR" or not session_code or not bill_number:
        return None
    from .bills import _arkleg_bill_pdf_url

    return _arkleg_bill_pdf_url(bill_number, session_code)


# Link scanners (Proofpoint URL Defense, Microsoft Safe Links, Mimecast, ...)
# fetch a link before the person does, and some run the page's script too. A
# review link is never single use and the GET writes nothing, so a scan cannot
# spend it. "Opened" is stamped only by POST .../opened, which the page sends
# after it loads; a request that looks like a scanner is answered the same but
# stamps nothing.
_SCANNER_UA = re.compile(
    r"proofpoint|urldefense|safelinks|mimecast|barracuda|bingpreview|forcepoint|"
    r"symantec|messagelabs|trendmicro|fireeye|ironport|zscaler|python-requests|curl/|wget/",
    re.IGNORECASE,
)


def _looks_like_scanner(request: Request) -> bool:
    ua = request.headers.get("user-agent") or ""
    return not ua.strip() or bool(_SCANNER_UA.search(ua)) or request.method == "HEAD"


# Headers a browser sends on a prefetch or prerender, never on a page's own fetch.
_PREFETCH_HEADERS = (("purpose", "prefetch"), ("sec-purpose", "prefetch"), ("x-moz", "prefetch"),
                     ("x-purpose", "preview"))


def _is_prefetch(request: Request) -> bool:
    for name, word in _PREFETCH_HEADERS:
        if word in (request.headers.get(name) or "").lower():
            return True
    return False


async def _mark_opened(db: AsyncSession, recipient_id: uuid.UUID) -> None:
    """Stamp the first open. Idempotent: a later open keeps the first time."""
    await db.execute(
        text(
            "UPDATE review_recipients SET opened_at = now(), updated_at = now() "
            "WHERE id = :id AND opened_at IS NULL"
        ),
        {"id": recipient_id},
    )


def _public_comment(c: dict) -> dict:
    return {
        "id": c["id"],
        "anchor": c["anchor_kind"],
        "page": c["anchor_page"],
        "line": c["anchor_line"],
        "section": c["anchor_section"],
        "where": _where(c["anchor_kind"], c["anchor_page"], c["anchor_line"], c["anchor_section"]),
        "quote": c["quote"],
        "body": c["body"],
        "reviewer_name": c["reviewer_name"],
        "created_at": c["created_at"],
    }


@router.get("/reviews/public/{token}")
async def public_review(token: str, request: Request, response: Response, db: DbSession) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    _limit(("page", _client_ip(request)), PAGE_WINDOW_S, PAGES_PER_IP_WINDOW, "rate_limited",
           "Too many requests. Try again in a minute.")
    row = await _by_token(db, token)
    # Read only, always: the link is never consumed and "opened" is never
    # stamped here, so a mail scanner may fetch it any number of times. The
    # page records a person's open with POST .../opened once it is showing.
    version, vtext = await _text_for(db, row["bill_uuid"], row["doc_id"])
    lines = bill_lines(vtext.text_content) if version is not None and _readable(version, vtext) else None
    official = _official_pdf(row["session_code"], row["bill_number"], row["jurisdiction"])
    comments = (
        await db.execute(
            text(
                """
                SELECT id, anchor_kind, anchor_page, anchor_line, anchor_section, quote, body,
                       reviewer_name, created_at
                FROM review_comments WHERE recipient_id = :rid ORDER BY created_at, id
                """
            ),
            {"rid": row["recipient_id"]},
        )
    ).mappings().all()
    return {
        "sender_name": row["sender_name"],
        "note": row["note"],
        "question": row["question"],
        "recipient_name": row["recipient_name"],
        "sent_at": row["sent_at"],
        "expires_at": row["expires_at"],
        "bill": {
            "bill_id": row["bill_number"],
            "title": row["title"],
            "session_code": row["session_code"],
            "session_name": row["session_name"],
            "jurisdiction": row["jurisdiction"],
            # ArkLeg's FTPDocument PDF of the bill as it stands, for the page's
            # switchable official-PDF view.
            "pdf_url": official,
        },
        "version": (
            {
                "doc_id": version.doc_id,
                "label": version.version_label,
                "filed_date": version.filed_date,
                # The version's own archived PDF, else the bill's official PDF.
                "pdf_url": _pdf_url(version, vtext) or official,
                "official_pdf_url": official,
                "is_sent_version": row["doc_id"] is None or version.doc_id == row["doc_id"],
                "sent_version_label": row["version_label"],
            }
            if version is not None
            else None
        ),
        "lines": lines or None,
        "comments": [_public_comment(dict(c)) for c in comments],
    }


@router.post("/reviews/public/{token}/opened", status_code=status.HTTP_204_NO_CONTENT)
@router.post("/reviews/{token}/opened", status_code=status.HTTP_204_NO_CONTENT)
async def public_review_opened(token: str, request: Request, db: DbSession) -> Response:
    """The review page, once it is showing to a person, records the first open.

    No login: the valid, open token is the only credential. Idempotent: the
    first call stamps opened_at, every later one leaves it. 204 with no body
    either way, also when the caller looks like a scanner or a prefetch (then
    nothing is stamped). 404, 410 as GET does for a bad, closed or expired link."""
    _limit(("opened", _client_ip(request)), PAGE_WINDOW_S, PAGES_PER_IP_WINDOW, "rate_limited",
           "Too many requests. Try again in a minute.")
    row = await _by_token(db, token)
    if row["opened_at"] is None and not _looks_like_scanner(request) and not _is_prefetch(request):
        await _mark_opened(db, row["recipient_id"])
        await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers={"Cache-Control": "no-store"})


class CommentIn(BaseModel):
    body: str = Field(default="", max_length=COMMENT_MAX * 2)
    anchor: str | None = Field(default=None, max_length=40)
    name: str | None = Field(default=None, max_length=200)
    # Honeypot: hidden on the page. A person never fills it; a form bot does.
    website: str | None = Field(default=None, max_length=500)


@router.post("/reviews/public/{token}/comments", status_code=status.HTTP_201_CREATED)
async def public_comment(token: str, body: CommentIn, request: Request, db: DbSession) -> dict:
    _limit(("comment", _client_ip(request)), COMMENT_WINDOW_S, COMMENTS_PER_IP_WINDOW, "rate_limited",
           "Too many comments in a few minutes. Try again shortly.")
    row = await _by_token(db, token)
    text_body = _clean(body.body, COMMENT_MAX + 1)
    if not text_body:
        raise _err(422, "empty", "Write a comment first.")
    if len(text_body) > COMMENT_MAX:
        raise _err(422, "too_long", f"Keep a comment under {COMMENT_MAX:,} characters.")
    name = _clean_line(body.name, NAME_MAX)

    kind, page, line, section, quote = "bill", None, None, None, None
    if body.anchor:
        m_line = _ANCHOR_LINE.match(body.anchor)
        m_sec = _ANCHOR_SECTION.match(body.anchor)
        if not m_line and not m_sec:
            raise _err(422, "bad_anchor", "That line is not in the bill.")
        version, vtext = await _text_for(db, row["bill_uuid"], row["doc_id"])
        lines = bill_lines(vtext.text_content) if version is not None and _readable(version, vtext) else []
        if m_line:
            hit = find_line(lines, int(m_line.group(1)), int(m_line.group(2)))
            if hit is None:
                raise _err(422, "bad_anchor", "That line is not in the bill.")
            kind, page, line = "line", hit["p"], hit["n"]
            quote = _clean_line(hit["t"], 400)
        else:
            hit = find_section(lines, m_sec.group(1))
            if hit is None:
                raise _err(422, "bad_anchor", "That section is not in the bill.")
            kind, section = "section", hit["s"]
            quote = _clean_line(hit["t"], 400)

    comment_id = uuid.uuid4()
    now = datetime.now(UTC)
    out = {
        "id": comment_id, "anchor_kind": kind, "anchor_page": page, "anchor_line": line,
        "anchor_section": section, "quote": quote, "body": text_body, "reviewer_name": name,
        "created_at": now,
    }
    if body.website and body.website.strip():
        # A bot filled the hidden field. Answer like a success, keep nothing.
        return _public_comment(out)

    count = (
        await db.execute(
            text("SELECT count(*) FROM review_comments WHERE recipient_id = :rid"),
            {"rid": row["recipient_id"]},
        )
    ).scalar_one()
    if count >= COMMENTS_PER_LINK:
        raise _err(429, "link_full", "This link has taken all the comments it can.")

    await db.execute(
        text(
            """
            INSERT INTO review_comments
              (id, request_id, recipient_id, anchor_kind, anchor_page, anchor_line,
               anchor_section, quote, body, reviewer_name, created_at)
            VALUES (:id, :req, :rid, :kind, :page, :line, :sec, :quote, :body, :name, :at)
            """
        ),
        {
            "id": comment_id, "req": row["request_id"], "rid": row["recipient_id"], "kind": kind,
            "page": page, "line": line, "sec": section, "quote": quote, "body": text_body,
            "name": name, "at": now,
        },
    )
    # A comment is a person on the page, whatever the page reported.
    if row["opened_at"] is None:
        await _mark_opened(db, row["recipient_id"])
    await db.commit()
    try:
        if await _notify_sender(
            db, row["recipient_id"],
            {"id": comment_id, "body": text_body, "reviewer_name": name, "where": _where(kind, page, line, section)},
        ):
            await db.commit()
    except Exception:
        logger.exception("review comment notice failed")
    return _public_comment(out)
