"""The one send path for organization mail, and its log.

Every message goes through `deliver`. In order:

0. Plan: an alert kind (PLAN_KINDS) goes out only when the plan of the
   workspace that owns it includes email alerts. Without them the row is
   logged as suppressed with error plan_not_entitled (final, so an upgrade
   later never replays the backlog). When the plan lookup does not answer,
   nothing is claimed and the next pass asks again ("plan_unknown").
1. Claim. The row is inserted into org_mail_sends under its dedupe_key before
   anything else. A row that already exists ends the call ("duplicate"),
   unless it failed and has attempts left, in which case it is retried.
2. Kill switch (ORG_MAIL_KILL): logged as killed, nothing sent.
3. Suppression: an address that unsubscribed is logged as suppressed.
4. Dry run (ORG_MAIL_MODE=dry_run, the default): logged as dry_run.
5. Allowlist (ORG_MAIL_ONLY_TO): any other address is logged as held.
6. Pilot gate for the newer kinds (NEW_KINDS: agenda alerts, the evening
   digest and member sign-in links; ORG_MAIL_NEW_KINDS_ONLY_TO):
   unset or empty holds them; "*" lets them through; a list holds any other
   address. Fails closed, so a deploy without the setting sends nothing new.
7. Live: one POST to Resend with an idempotency key derived from the
   dedupe_key, the RFC 8058 unsubscribe headers, a plain-text part, and the
   sender shown as "StateGov on behalf of <organization>".

A PERSONAL_KINDS message is one person asking another about one bill, not
subscription mail: it is shown as "<member> via StateGov" with Reply-To set to
that member, and has no List-Unsubscribe headers. The visible opt-out stays in
its footer and suppression still stops it.

killed, held and dry_run are final, so turning mail on later never replays a
backlog of stale alerts.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..email_links import normalize_email
from ..entitlements import workspace_feature
from ..workers import notifier

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
# A claim still pending after this long was cut off mid-send (a restart between
# the claim and its result), so it is retried with the same idempotency key.
STALE_PENDING_MINUTES = 15
FINAL = ("sent", "dry_run", "killed", "held", "suppressed")
# Final rows that went out (or would have, in dry run). Only these stand in for
# another workspace's mail: a row another workspace suppressed, held or killed
# (a Free personal workspace's plan_not_entitled, say) delivered nothing.
DELIVERED = ("sent", "dry_run")
KINDS = (
    "amend_now",
    "amend_digest",
    "feedback_request",
    "feedback_nudge",
    "weekly_report",
    "agenda_now",
    "evening_digest",
    "member_signin_link",
    # Sent by hand from the app: a report emailed now, a bill shared with a
    # teammate, a bill added to a watch list. Not behind the pilot gate: a
    # member asked for each one.
    "report_send",
    "teammate_share",
    "watchlist_bill_added",
    # Reviewer reminders (workers/review_reminders.py, REVIEW_REMINDERS_ENABLED):
    # a note to an expert the day their answer is due, and the overdue summary
    # to the workspace's admins and the request's sender.
    "review_reminder",
    "review_overdue_digest",
    # An admin's invitation to the organization, sent by StateGov in place of
    # Clerk's own email (ORG_MAIL_MEMBER_INVITES, api/org_members.py). Anything
    # short of "sent" falls back to Clerk's email, so nobody goes uninvited.
    "member_invite",
    # A bill review request (POST /api/reviews without purpose "feedback") and
    # the note to its sender that a comment came back. Also behind
    # REVIEW_EMAIL_ENABLED and ALERT_EMAIL_ONLY_TO (api/reviews.py).
    "review_invitation",
    "review_comment",
)
# One member writing to one person about one bill.
PERSONAL_KINDS = ("feedback_request", "feedback_nudge", "review_invitation")
# The sender name on a review whose account has no name on file.
UNNAMED_SENDER = "A StateGov reader"
# Kinds behind the pilot gate (ORG_MAIL_NEW_KINDS_ONLY_TO) as well as every other rule.
NEW_KINDS = ("agenda_now", "evening_digest", "member_signin_link")
# Alert mail: sent only when the owning workspace's plan includes alerts_email.
PLAN_KINDS = (
    "amend_now",
    "amend_digest",
    "agenda_now",
    "evening_digest",
    "weekly_report",
    "report_send",
)
PLAN_NOT_ENTITLED = "plan_not_entitled"

_NAME_BAD = re.compile(r'[\r\n"<>\\]')
_PERSON_BAD = re.compile(r"[,;:()\[\]@]")
_HEADER_CRLF = re.compile(r"[\r\n]+")


def _clean_subject(subject: str) -> str:
    return _HEADER_CRLF.sub(" ", subject or "").strip()


@dataclass
class Message:
    kind: str
    dedupe_key: str
    to: str
    subject: str
    html: str
    text: str
    owner_key: str | None = None
    org_id: str | None = None
    org_name: str | None = None
    reply_to: str | None = None
    # PERSONAL_KINDS only: the member who sent it, by name.
    from_person: str | None = None
    items: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


def mode() -> str:
    s = get_settings()
    if s.org_mail_kill:
        return "killed"
    return "live" if s.org_mail_mode == "live" else "dry_run"


def from_name(org_name: str | None) -> str:
    """'StateGov on behalf of <organization>', safe in a From header."""
    base = get_settings().org_mail_from_name or "StateGov"
    org = _NAME_BAD.sub("", (org_name or "").strip())[:80]
    return f"{base} on behalf of {org}" if org else base


def _domain(email: str | None) -> str:
    return normalize_email(email or "").rpartition("@")[2]


def personal_from_name(m: Message) -> str:
    """'<member> via StateGov'. Inside one mail domain it is only 'StateGov': an
    outside address carrying a colleague's or the reader's own name is what
    impersonation filters look for, and the subject already names the member."""
    base = get_settings().org_mail_from_name or "StateGov"
    if m.reply_to and _domain(m.reply_to) == _domain(m.to):
        return base
    person = " ".join(_PERSON_BAD.sub(" ", _NAME_BAD.sub("", m.from_person or "")).split())[:80]
    if not person or person == UNNAMED_SENDER:
        return from_name(m.org_name)
    return f"{person} via {base}"


def _only_to() -> set[str]:
    raw = get_settings().org_mail_only_to or ""
    return {normalize_email(x) for x in raw.split(",") if x.strip()}


def new_kinds_gate() -> set[str] | None:
    """The pilot gate: None holds every new-kind send, {"*"} opens them, else the addresses.

    Only the whole value "*" opens the gate. A "*" inside a list is not an
    address and is dropped, so "a@x.com,*" stays limited to a@x.com.
    """
    raw = (get_settings().org_mail_new_kinds_only_to or "").strip()
    if raw == "*":
        return {"*"}
    out = {normalize_email(x) for x in raw.split(",") if x.strip() and x.strip() != "*"}
    return out or None


def new_kinds_state() -> str:
    """'held', 'open' or 'limited', for the status route. Never the addresses."""
    gate = new_kinds_gate()
    if gate is None:
        return "held"
    return "open" if gate == {"*"} else "limited"


def idempotency_key(dedupe_key: str) -> str:
    return "orgmail-" + hashlib.sha256(dedupe_key.encode()).hexdigest()[:40]


async def resend_post(payload: dict[str, Any], idem: str) -> tuple[bool, str | None, str | None]:
    """POST one email to Resend. (ok, provider id, error). Tests replace it."""
    s = get_settings()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {s.resend_api_key}",
                    "Content-Type": "application/json",
                    "Idempotency-Key": idem,
                },
                json=payload,
            )
        if r.status_code >= 300:
            return False, None, f"resend {r.status_code}: {r.text[:200]}"
        try:
            return True, (r.json() or {}).get("id"), None
        except ValueError:
            return True, None, None
    except Exception as exc:  # network, timeout
        logger.exception("org mail: resend send failed")
        return False, None, f"{type(exc).__name__}"


async def _claim(db: AsyncSession, m: Message) -> uuid.UUID | None:
    """Insert the row, or reopen a failed or stale pending one. None when it must not be sent."""
    rid = uuid.uuid4()
    row = (
        await db.execute(
            text(
                """
                INSERT INTO org_mail_sends
                  (id, kind, dedupe_key, owner_key, org_id, to_email, subject, items, meta, attempts)
                VALUES (:id, :kind, :dk, :owner, :org, :to, :subject, :items, CAST(:meta AS jsonb), 1)
                ON CONFLICT (dedupe_key) DO NOTHING
                RETURNING id
                """
            ),
            {
                "id": rid,
                "kind": m.kind,
                "dk": m.dedupe_key,
                "owner": m.owner_key,
                "org": m.org_id,
                "to": m.to,
                "subject": _clean_subject(m.subject)[:300],
                "items": m.items,
                "meta": json.dumps(m.meta, default=str),
            },
        )
    ).first()
    if row is not None:
        return row[0]
    again = (
        await db.execute(
            text(
                """
                UPDATE org_mail_sends
                SET status = 'pending', attempts = attempts + 1, updated_at = now(),
                    subject = :subject, items = :items, meta = CAST(:meta AS jsonb)
                WHERE dedupe_key = :dk AND attempts < :most
                  AND (status = 'failed'
                       OR (status = 'pending'
                           AND updated_at < now() - make_interval(mins => :stale)))
                RETURNING id
                """
            ),
            {
                "dk": m.dedupe_key,
                "subject": _clean_subject(m.subject)[:300],
                "items": m.items,
                "meta": json.dumps(m.meta, default=str),
                "most": MAX_ATTEMPTS,
                "stale": STALE_PENDING_MINUTES,
            },
        )
    ).first()
    return again[0] if again else None


async def _finish(
    db: AsyncSession,
    rid: uuid.UUID,
    status: str,
    *,
    error: str | None = None,
    provider_id: str | None = None,
) -> None:
    await db.execute(
        text(
            """
            UPDATE org_mail_sends
            SET status = :st, error = :err, provider_id = :pid, updated_at = now(),
                sent_at = CASE WHEN :st = 'sent' THEN now() ELSE sent_at END
            WHERE id = :id
            """
        ),
        {"id": rid, "st": status, "err": error, "pid": provider_id},
    )
    await db.commit()


async def deliver(db: AsyncSession, m: Message) -> str:
    """Send or log one message. Returns its status, or 'duplicate'."""
    m.to = normalize_email(m.to)
    m.subject = _clean_subject(m.subject)
    if m.kind not in KINDS:
        raise ValueError(f"unknown org mail kind {m.kind}")
    entitled: bool | None = True
    if m.kind in PLAN_KINDS and m.owner_key:
        entitled = await workspace_feature(m.owner_key, None, "alerts_email")
        if entitled is None:
            logger.info("org mail: %s deferred, plan lookup unavailable", m.kind)
            return "plan_unknown"
    rid = await _claim(db, m)
    await db.commit()
    if rid is None:
        return "duplicate"
    if not entitled:
        await _finish(db, rid, "suppressed", error=PLAN_NOT_ENTITLED)
        return PLAN_NOT_ENTITLED
    how = mode()
    if how == "killed":
        await _finish(db, rid, "killed")
        return "killed"
    if await notifier.is_suppressed(db, m.to):
        await _finish(db, rid, "suppressed")
        return "suppressed"
    if how == "dry_run":
        await _finish(db, rid, "dry_run")
        return "dry_run"
    allow = _only_to()
    if allow and m.to not in allow:
        await _finish(db, rid, "held", error="not on ORG_MAIL_ONLY_TO")
        return "held"
    if m.kind in NEW_KINDS:
        gate = new_kinds_gate()
        if gate is None:
            logger.info("org mail: %s held, ORG_MAIL_NEW_KINDS_ONLY_TO is unset", m.kind)
            await _finish(db, rid, "held", error="ORG_MAIL_NEW_KINDS_ONLY_TO unset")
            return "held"
        if gate != {"*"} and m.to not in gate:
            await _finish(db, rid, "held", error="not on ORG_MAIL_NEW_KINDS_ONLY_TO")
            return "held"
    s = get_settings()
    if not s.resend_api_key or not s.email_link_secret:
        await _finish(db, rid, "failed", error="Resend key or email link secret missing")
        return "failed"
    personal = m.kind in PERSONAL_KINDS
    sender = personal_from_name(m) if personal else from_name(m.org_name)
    payload: dict[str, Any] = {
        "from": f"{sender} <{s.org_mail_from_email or s.resend_from_email}>",
        "to": [m.to],
        "subject": m.subject,
        "html": m.html,
        "text": m.text,
    }
    if not personal:
        payload["headers"] = notifier._unsubscribe_headers(m.to)
    # Someone who sends a review to themselves has nobody else to reply to.
    if m.reply_to and not (
        m.kind in (*PERSONAL_KINDS, "review_comment") and normalize_email(m.reply_to) == m.to
    ):
        payload["reply_to"] = normalize_email(m.reply_to)
    ok, pid, err = await resend_post(payload, idempotency_key(m.dedupe_key))
    await _finish(db, rid, "sent" if ok else "failed", error=err, provider_id=pid)
    return "sent" if ok else "failed"


async def already_had(
    db: AsyncSession,
    to: str,
    kind: str,
    items: list[str],
    owner_key: str | None = None,
    *,
    own_key: str | None = None,
) -> set[str]:
    """Which of these items this address already got (or was logged for) in a final send.

    With owner_key, only that workspace's sends count, so one workspace's
    mail never stands in for another's. With own_key instead, any final row of
    that workspace counts, and another workspace's row counts only when it was
    delivered (DELIVERED): a send another workspace suppressed, held or killed
    never stops this one.
    """
    if not items:
        return set()
    rows = (
        (
            await db.execute(
                text(
                    """
                SELECT DISTINCT unnest(items) AS item FROM org_mail_sends
                WHERE to_email = :to AND kind = :kind AND status = ANY(:final)
                  AND items && :items
                  AND (CAST(:owner AS text) IS NULL OR owner_key = :owner)
                  AND (CAST(:own AS text) IS NULL
                       OR owner_key IS NOT DISTINCT FROM :own
                       OR status = ANY(:delivered))
                """
                ),
                {
                    "to": normalize_email(to),
                    "kind": kind,
                    "final": list(FINAL),
                    "items": items,
                    "owner": owner_key,
                    "own": own_key,
                    "delivered": list(DELIVERED),
                },
            )
        )
        .scalars()
        .all()
    )
    return set(rows) & set(items)


# Resend keeps an idempotency key for 24 hours. A send first claimed longer ago
# than this is never retried automatically: past that window a retry could
# deliver a message the provider already accepted (notifier.py does the same).
RETRY_MAX_AGE_HOURS = 20


@dataclass
class Batch:
    """One unfinished send's item set. retry: it may be claimed again now."""

    id: uuid.UUID
    items: list[str]
    retry: bool


async def open_batches(
    db: AsyncSession, owner_key: str, to: str, kind: str, items: list[str]
) -> list[Batch]:
    """This workspace's unfinished sends (pending or failed) to this address that
    share an item with `items`, oldest first.

    A batch that may already have reached the provider is retried as the same
    item set, so its dedupe key and idempotency key stay the same. retry is
    false for one still in flight, out of attempts, or older than
    RETRY_MAX_AGE_HOURS; its items stay reserved. A superseded batch is left out.
    """
    if not items:
        return []
    rows = (
        await db.execute(
            text(
                """
                SELECT id, items,
                       (attempts < :most
                        AND created_at > now() - make_interval(hours => :age)
                        AND (status = 'failed'
                             OR updated_at < now() - make_interval(mins => :stale)))
                       AS retry
                FROM org_mail_sends
                WHERE owner_key = :owner AND to_email = :to AND kind = :kind
                  AND status IN ('pending', 'failed')
                  AND NOT (meta ? 'superseded')
                  AND items && :items
                ORDER BY created_at
                """
            ),
            {
                "owner": owner_key,
                "to": normalize_email(to),
                "kind": kind,
                "most": MAX_ATTEMPTS,
                "age": RETRY_MAX_AGE_HOURS,
                "stale": STALE_PENDING_MINUTES,
                "items": items,
            },
        )
    ).all()
    return [Batch(r[0], list(r[1] or []), bool(r[2])) for r in rows]


async def supersede(db: AsyncSession, rid: uuid.UUID) -> None:
    """Close an unfinished send for good: no more retries, and open_batches skips it."""
    await db.execute(
        text(
            """
            UPDATE org_mail_sends
            SET attempts = GREATEST(attempts, :most), updated_at = now(),
                meta = meta || CAST('{"superseded": true}' AS jsonb)
            WHERE id = :id
            """
        ),
        {"id": rid, "most": MAX_ATTEMPTS},
    )
    await db.commit()
