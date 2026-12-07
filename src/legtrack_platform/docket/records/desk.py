"""Records desk operations: draft, batch, approve, edit, check before a draft is
made, and record a send that happened elsewhere.

Nothing here sends email or creates a Gmail draft. The desk renders requests,
groups them into a batch, and writes a batch sheet; Tal approves the batch by
its hash. Making the Gmail drafts and sending them stay outside this code,
under the email gate (critic finding 7). ``assert_sendable`` is the check any
later step must call before it puts a request's text into a mailbox.

Every change writes a ``request_events`` row.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..ledger import RecordsFeed
from ..models import LocalBody, LocalJurisdiction
from ..parsing import CHICAGO
from . import lock
from .config import RecordsSettings, get_records_settings
from .freshness import RequestFacts, add_business_days, records_feed, response_due_on
from .models import (
    UNSENT_STATES,
    RecordsBatch,
    RecordsBodyCustodian,
    RecordsCustodian,
    RecordsRequest,
    RecordsRequestEvent,
)
from .templates import REPLY_TEMPLATES, date_text, dates_text, greeting, render

FOLLOW_UP_BUSINESS_DAYS = 5
THANK_YOU_TEMPLATE = "T5"
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")


class DeskError(RuntimeError):
    pass


def _event(db: AsyncSession, req: RecordsRequest, kind: str, actor: str, **detail) -> None:
    db.add(
        RecordsRequestEvent(
            id=uuid.uuid4(),
            request_id=req.id,
            kind=kind,
            actor=actor,
            detail={
                k: (str(v) if isinstance(v, (date, uuid.UUID)) else v) for k, v in detail.items()
            },
            gmail_message_id=detail.get("gmail_message_id"),
        )
    )


def _local_date(dt: datetime | None) -> date | None:
    return dt.astimezone(CHICAGO).date() if dt else None


async def draft_request(
    db: AsyncSession,
    *,
    body_id: uuid.UUID,
    custodian_id: uuid.UUID,
    template: str,
    coverage_from: date | None = None,
    coverage_through: date | None = None,
    meeting_dates: list[date] | None = None,
    parent_request_id: uuid.UUID | None = None,
    records_described: str | None = None,
    tier: str | None = None,
    settings: RecordsSettings | None = None,
    actor: str = "system",
) -> RecordsRequest:
    """Render a template for one body and custodian and store it as a draft.

    Missing values stay as ``{name}`` and are listed in ``missing_fields``."""
    settings = settings or get_records_settings()
    if template not in settings.enabled:
        raise DeskError(
            f"template {template} is not enabled (DOCKET_RECORDS_ENABLED_TEMPLATES"
            f" is {','.join(sorted(settings.enabled)) or 'empty'})"
        )
    body = await db.get(LocalBody, body_id)
    custodian = await db.get(RecordsCustodian, custodian_id)
    if body is None or custodian is None:
        raise DeskError("unknown body or custodian")
    if custodian.do_not_contact:
        raise DeskError(f"custodian {custodian.office_title} is marked do not contact")
    jurisdiction = await db.get(LocalJurisdiction, body.jurisdiction_id)
    link = await db.get(RecordsBodyCustodian, (body_id, custodian_id))

    parent = None
    if template in REPLY_TEMPLATES:
        if parent_request_id is None:
            raise DeskError(f"{template} replies to an earlier request; give parent_request_id")
        parent = await db.get(RecordsRequest, parent_request_id)
        if parent is None:
            raise DeskError("unknown parent request")
    meetings = sorted(meeting_dates or [])
    if parent is not None and not meetings:
        meetings = sorted(date.fromisoformat(d) for d in parent.meeting_dates)

    parent_subject = None
    if parent is not None and parent.subject:
        parent_subject = re.sub(r"^(Re:\s*)+", "", parent.subject)
    values = {
        "greeting": greeting(custodian.salutation),
        "body_name": body.name,
        "place_name": jurisdiction.name if jurisdiction else None,
        "record_name": (link.record_name if link and link.record_name else "minutes"),
        "coverage_from_text": date_text(coverage_from),
        "coverage_through_text": date_text(coverage_through),
        "meeting_text": dates_text(meetings),
        "parent_subject": parent_subject,
        "parent_sent_text": date_text(_local_date(parent.sent_at)) if parent else None,
        "requester": settings.requester,
        "signer_name": settings.signer_name,
        "signer_phone": settings.signer_phone,
        "reply_to": settings.reply_to,
    }
    out = render(template, values)
    missing = list(out.missing)
    if not custodian.email:
        missing.append("to_address")

    req = RecordsRequest(
        id=uuid.uuid4(),
        body_id=body_id,
        custodian_id=custodian_id,
        template=template,
        tier=tier or (link.tier if link else None),
        parent_request_id=parent_request_id,
        records_described=records_described,
        meeting_dates=[d.isoformat() for d in meetings],
        coverage_from=coverage_from,
        coverage_through=coverage_through or (meetings[-1] if meetings else None),
        state="drafted",
        to_address=custodian.email,
        subject=out.subject,
        body_text=out.body,
        text_sha256=lock.text_sha256(custodian.email, out.subject, out.body),
        missing_fields=missing,
        requester=settings.requester,
    )
    db.add(req)
    await db.flush()
    _event(
        db, req, "drafted", actor, template=template, text_sha256=req.text_sha256, missing=missing
    )
    await db.flush()
    return req


async def _members(db: AsyncSession, batch_id: uuid.UUID) -> list[RecordsRequest]:
    return list(
        (
            await db.execute(
                select(RecordsRequest)
                .where(RecordsRequest.batch_id == batch_id)
                .order_by(RecordsRequest.drafted_at, RecordsRequest.id)
            )
        ).scalars()
    )


async def _do_not_contact(db: AsyncSession, members: list[RecordsRequest]) -> list[str]:
    """Ids of members whose custodian is marked do not contact now. Checked
    again at approval and before a draft is made, since a clerk can ask us to
    stop after the request was drafted."""
    ids = {m.custodian_id for m in members}
    if not ids:
        return []
    blocked = set(
        (
            await db.execute(
                select(RecordsCustodian.id).where(
                    RecordsCustodian.id.in_(ids), RecordsCustodian.do_not_contact.is_(True)
                )
            )
        ).scalars()
    )
    return [str(m.id) for m in members if m.custodian_id in blocked]


def _content_sha(members: list[RecordsRequest]) -> str:
    return lock.batch_sha256(
        (m.id, lock.text_sha256(m.to_address, m.subject, m.body_text)) for m in members
    )


async def build_batch(
    db: AsyncSession, *, label: str | None = None, actor: str = "system"
) -> RecordsBatch | None:
    """Put every unbatched draft into a new open batch. None when there are none."""
    drafts = list(
        (
            await db.execute(
                select(RecordsRequest)
                .where(RecordsRequest.state == "drafted", RecordsRequest.batch_id.is_(None))
                .order_by(RecordsRequest.drafted_at, RecordsRequest.id)
            )
        ).scalars()
    )
    if not drafts:
        return None
    batch = RecordsBatch(id=uuid.uuid4(), label=label, state="open")
    db.add(batch)
    await db.flush()
    for req in drafts:
        req.batch_id = batch.id
        req.state = "in_batch"
        _event(db, req, "batched", actor, batch_id=batch.id)
    batch.content_sha256 = _content_sha(drafts)
    await db.flush()
    return batch


async def approve_batch(
    db: AsyncSession, batch_id: uuid.UUID, *, approver: str, confirm_sha256: str
) -> RecordsBatch:
    """Approve a batch by the hash the approver saw on the sheet.

    Refuses when the hash differs from the batch as it stands now, or when any
    member is not ready (missing fields, no recipient, or a custodian now
    marked do not contact)."""
    batch = await db.get(RecordsBatch, batch_id)
    if batch is None:
        raise DeskError("unknown batch")
    if batch.state != "open":
        raise DeskError(f"batch is {batch.state}, not open")
    members = await _members(db, batch_id)
    if not members:
        raise DeskError("empty batch")
    current = _content_sha(members)
    if confirm_sha256 not in (current, lock.short(current)):
        raise lock.HashLockError("the hash given does not match the batch as it stands now")
    not_ready = [str(m.id) for m in members if m.missing_fields or not m.to_address]
    blocked = await _do_not_contact(db, members)
    not_ready += [i for i in blocked if i not in not_ready]
    if not_ready:
        why = f" ({len(blocked)} marked do not contact)" if blocked else ""
        raise DeskError(f"{len(not_ready)} request(s) not ready{why}: {', '.join(not_ready)}")
    now = datetime.now(CHICAGO)
    batch.content_sha256 = current
    batch.approved_sha256 = current
    batch.approved_at = now
    batch.approved_by = approver
    batch.state = "approved"
    for m in members:
        m.state = "approved"
        m.approved_at = now
        m.approved_by = approver
        _event(db, m, "approved", approver, batch_id=batch.id, batch_sha256=current)
    await db.flush()
    return batch


async def edit_request(
    db: AsyncSession,
    request_id: uuid.UUID,
    *,
    actor: str,
    subject: str | None = None,
    body_text: str | None = None,
    to_address: str | None = None,
) -> RecordsRequest:
    """Change an unsent request's text. Voids its batch's approval if it had one."""
    req = await db.get(RecordsRequest, request_id)
    if req is None:
        raise DeskError("unknown request")
    if req.state not in UNSENT_STATES:
        raise DeskError(f"request is {req.state}; only unsent requests can change")
    old_sha = req.text_sha256
    if subject is not None:
        req.subject = subject
    if body_text is not None:
        req.body_text = body_text
    if to_address is not None:
        req.to_address = to_address
    req.text_sha256 = lock.text_sha256(req.to_address, req.subject, req.body_text)
    left = sorted(set(_PLACEHOLDER.findall(f"{req.subject}\n{req.body_text}")))
    req.missing_fields = left + ([] if req.to_address else ["to_address"])
    _event(db, req, "edited", actor, old_sha256=old_sha, new_sha256=req.text_sha256)

    if req.batch_id is not None:
        batch = await db.get(RecordsBatch, req.batch_id)
        members = await _members(db, req.batch_id)
        batch.content_sha256 = _content_sha(members)
        if batch.state == "approved":
            batch.state = "open"
            batch.approved_sha256 = None
            batch.approved_at = None
            batch.approved_by = None
            for m in members:
                m.state = "in_batch"
                m.approved_at = None
                m.approved_by = None
                _event(db, m, "approval_voided", actor, batch_id=batch.id, edited_request=req.id)
    await db.flush()
    return req


async def assert_sendable(db: AsyncSession, request_id: uuid.UUID) -> RecordsRequest:
    """Raise ``HashLockError`` unless this request is approved and its text and
    batch still hash to what was approved, and ``DeskError`` when its custodian
    is now marked do not contact. Call before making a draft."""
    req = await db.get(RecordsRequest, request_id)
    if req is None:
        raise DeskError("unknown request")
    if req.state != "approved" or req.batch_id is None:
        raise lock.HashLockError(f"request is {req.state}, not approved")
    if await _do_not_contact(db, [req]):
        raise DeskError("custodian is marked do not contact")
    batch = await db.get(RecordsBatch, req.batch_id)
    if batch is None or batch.state != "approved":
        raise lock.HashLockError("batch is not approved")
    members = await _members(db, batch.id)
    lock.check_batch(
        batch.approved_sha256,
        (
            lock.LockedMessage(str(m.id), m.to_address, m.subject, m.body_text, m.text_sha256)
            for m in members
        ),
        str(req.id),
    )
    return req


async def mark_sent(
    db: AsyncSession,
    request_id: uuid.UUID,
    *,
    sent_at: datetime,
    sending_mailbox: str,
    gmail_message_id: str | None = None,
    gmail_thread_id: str | None = None,
    sent_text_sha256: str | None = None,
    actor: str = "system",
    holidays: tuple[date, ...] = (),
) -> RecordsRequest:
    """Record a send that a person made (the inbound watcher sees it in the
    sent mail). For an ask, sets the statutory response date and the nudge
    date. A reply (T3, T4, T5) starts no clock of its own: the ask it answers
    keeps its due date. A nudge (T3, T4) still gets the date of the next
    follow-up step; a thank-you (T5) gets neither.

    If the text that went out hashes differently from the approved text, the
    send is still recorded (it happened) and a ``sent_text_differs`` event
    flags it for review."""
    req = await db.get(RecordsRequest, request_id)
    if req is None:
        raise DeskError("unknown request")
    if req.state != "approved":
        raise DeskError(f"request is {req.state}, not approved")
    sent_on = _local_date(sent_at)
    req.state = "sent"
    req.sent_at = sent_at
    req.sending_mailbox = sending_mailbox
    req.gmail_message_id = gmail_message_id
    req.gmail_thread_id = gmail_thread_id
    is_reply = req.template in REPLY_TEMPLATES
    req.response_due_on = None if is_reply else response_due_on(sent_on, holidays)
    req.next_follow_up_on = (
        None
        if req.template == THANK_YOU_TEMPLATE
        else add_business_days(sent_on, FOLLOW_UP_BUSINESS_DAYS, holidays)
    )
    _event(
        db,
        req,
        "sent",
        actor,
        gmail_message_id=gmail_message_id,
        response_due_on=req.response_due_on,
    )
    if sent_text_sha256 is not None and sent_text_sha256 != req.text_sha256:
        _event(
            db,
            req,
            "sent_text_differs",
            actor,
            approved_sha256=req.text_sha256,
            sent_sha256=sent_text_sha256,
        )
    await db.flush()
    return req


async def records_feeds(
    db: AsyncSession, body_ids: list[uuid.UUID] | None = None
) -> dict[uuid.UUID, RecordsFeed]:
    """body_id -> ``ledger.RecordsFeed`` for every body with an active custodian
    row (docs/docket-health.md: a body has a records feed when the desk has a
    row for it). The ledger judges the feed; nothing here decides stale.

    A body served by more than one custodian takes the strictest tier among
    its active rows (A before B before C); with no tier set it is on demand.
    """
    q = select(RecordsBodyCustodian.body_id, RecordsBodyCustodian.tier).where(
        RecordsBodyCustodian.active.is_(True)
    )
    if body_ids is not None:
        q = q.where(RecordsBodyCustodian.body_id.in_(body_ids))
    tiers: dict[uuid.UUID, str | None] = {}
    for body_id, tier in (await db.execute(q)).all():
        have = tiers.get(body_id)
        if body_id not in tiers or (tier is not None and (have is None or tier < have)):
            tiers[body_id] = tier
    if not tiers:
        return {}
    facts: dict[uuid.UUID, list[RequestFacts]] = {b: [] for b in tiers}
    rows = await db.execute(
        select(
            RecordsRequest.body_id,
            RecordsRequest.id,
            RecordsRequest.template,
            RecordsRequest.parent_request_id,
            RecordsRequest.state,
            RecordsRequest.coverage_through,
            RecordsRequest.sent_at,
            RecordsRequest.response_due_on,
            RecordsRequest.responded_at,
        ).where(RecordsRequest.body_id.in_(list(tiers)))
    )
    for body_id, rid, template, parent_id, state, through, sent_at, due, responded in rows.all():
        facts[body_id].append(
            RequestFacts(
                state=state,
                coverage_through=through,
                sent_at=sent_at,
                response_due_on=due,
                responded_at=responded,
                template=template,
                id=rid,
                parent_request_id=parent_id,
            )
        )
    return {b: records_feed(facts[b], tiers[b]) for b in tiers}
