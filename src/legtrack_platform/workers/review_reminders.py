"""Reviewer reminders for expert feedback requests.

A feedback request (the app's "Ask for expert feedback") is saved as a
document with a due day ("2026-12-09") and the people asked, each tied to
their review link (review_recipients) by `rid`. An organization keeps it in
org_feedback_requests; a signed-in person with no organization keeps it in
their sg1-feedback group (tenant_watch_groups.app_state). Answers come back as
review_comments on that link, or are logged by hand on the person
(`people[].logged`).

A request is due at the end of its due day, America/Chicago. Two reminders:

- pre_due_24h: each reviewer who has not answered gets one short note in the
  24 hours before the request is due, with their own review link. Not sent to
  someone invited in the last INVITE_GRACE (they just got the invitation), or to
  someone StateGov never emailed (the sender passed the link on themselves).
- overdue_admin_digest: for each workspace with reviewers more than a day past
  due (and no more than OVERDUE_MAX past), one summary to each admin of the
  organization and to each request's sender (a sender who is not an admin
  sees only their own requests). A personal workspace's summary goes to its
  owner. At most one per person per workspace every 48 hours.

Skipped: a closed request, a revoked or expired link, an answered reviewer, a
person added by hand (no link), a workspace that turned reminders off
(org_review_reminder_prefs.review_reminders_enabled = false), and a link whose
sealed copy can no longer be opened.

Every reminder is claimed in review_reminder_sends under its dedupe_key before
it is sent, so it goes out at most once; a failed one is retried up to
MAX_ATTEMPTS. The message itself goes through org_mail/send.py, so
ORG_MAIL_MODE (dry_run by default), suppressions, ORG_MAIL_ONLY_TO and the send
log all apply. Mail goes out between SEND_HOURS local time only.

Off until REVIEW_REMINDERS_ENABLED=1. ORG_MAIL_KILL stops the pass before
anything is claimed, so reminders still due resume when the switch is cleared.
A pass holds its own advisory lock and never raises.
"""

from __future__ import annotations

import logging
import re
import time as _time
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from html import escape
from typing import Any
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import report_access
from ..config import Settings, get_settings
from ..email_links import normalize_email
from ..org_mail import send as org_send
from ..org_mail import sources
from ..org_mail.templates import app_url, sentence
from ..review_tokens import unseal
from . import notifier

logger = logging.getLogger("review_reminders")

# Distinct from org_mail (0x0A6E_3A11) and the feedback digest (0x0FEE_D1E5).
LOCK_ID = 0x0EE1_7A11
CENTRAL = ZoneInfo("America/Chicago")
PRE_DUE = timedelta(hours=24)
OVERDUE_AFTER = timedelta(hours=24)
OVERDUE_MAX = timedelta(days=14)
DIGEST_EVERY = timedelta(hours=48)
INVITE_GRACE = timedelta(hours=12)
# Local hours [start, end) when reminders may go out.
SEND_HOURS = (8, 20)
MAX_ATTEMPTS = 3
STALE_PENDING_MINUTES = 15
MAX_SUMMARY_ROWS = 25
MAX_ERROR = 300
# The loop calls the pass every tick; it reads the database at most this often.
MIN_INTERVAL_S = 300.0

PRE_DUE_KIND = "pre_due_24h"
OVERDUE_KIND = "overdue_admin_digest"

_DASHES = re.compile("[\u2012\u2013\u2014\u2015\u2212]")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")

INK = "#14161A"
MUTED = "#4B525C"
FONT = "Helvetica Neue,Arial,sans-serif"


# ---------------------------------------------------------------- text helpers


def plain(v: Any, limit: int | None = None) -> str:
    """User text made safe for a subject or a line: one line, no em or en dashes."""
    s = "" if v is None else str(v)
    s = _DASHES.sub("-", _CTRL.sub(" ", s))
    s = " ".join(s.split())
    if limit is not None and len(s) > limit:
        s = s[: limit - 3].rstrip() + "..."
    return s


def _e(v: Any) -> str:
    return escape("" if v is None else str(v), quote=True)


def safe_https(u: Any) -> str | None:
    """`u` when it is a plain https URL with a host, else None."""
    if not isinstance(u, str):
        return None
    u = u.strip()
    if not u or any(c in u for c in "\"'<>\\ \t\r\n") or any(ord(c) < 32 for c in u):
        return None
    try:
        parts = urlsplit(u)
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.netloc or "@" in parts.netloc:
        return None
    return u


def day_words(d: date) -> str:
    """'Tuesday, Dec 9'."""
    return f"{d.strftime('%A')}, {d.strftime('%b')} {d.day}"


def short_day(d: date) -> str:
    return f"{d.strftime('%b')} {d.day}"


def first_name(name: str | None) -> str | None:
    w = plain(name).split()
    return w[0][:40] if w else None


def respond_by(due: date) -> datetime:
    """The end of the due day in Central time (midnight that starts the next day)."""
    return datetime.combine(due + timedelta(days=1), time(0), tzinfo=CENTRAL)


def parse_due(v: Any) -> date | None:
    if not isinstance(v, str) or not _DAY.match(v):
        return None
    try:
        return date.fromisoformat(v)
    except ValueError:
        return None


def in_send_hours(now: datetime) -> bool:
    return SEND_HOURS[0] <= now.astimezone(CENTRAL).hour < SEND_HOURS[1]


def digest_bucket(now: datetime) -> str:
    """The 48 hour window `now` falls in, as a stable key."""
    return f"b{int(now.timestamp() // DIGEST_EVERY.total_seconds())}"


# ---------------------------------------------------------------- reading


@dataclass
class Reviewer:
    tenant_key: str
    recipient_id: uuid.UUID
    request_id: uuid.UUID
    email: str
    name: str | None
    token_sealed: str | None
    invited_at: datetime
    due: date
    sender_name: str
    sender_email: str | None
    bill_number: str
    bill_title: str | None
    # False: StateGov never emailed the request (the sender passed the link on).
    emailed: bool = True
    # Clerk id of the person who sent the request.
    sender_id: str | None = None

    @property
    def respond_by(self) -> datetime:
        return respond_by(self.due)


# Open reviewers on feedback requests with a due day, in workspaces that did
# not turn reminders off. Every id from a document is compared as text, so a
# malformed document can never make the query fail, and a document only reaches
# links its own workspace sent (r.sender_tenant_key).
_OPEN_REVIEWERS = text(
    r"""
    WITH docs AS (
        SELECT f.tenant_key, f.doc AS r
        FROM org_feedback_requests f
        WHERE f.review_id IS NOT NULL AND NOT f.closed
        UNION ALL
        SELECT g.tenant_key, x.value AS r
        FROM tenant_watch_groups g
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(g.app_state -> 'requests') = 'array'
                 THEN g.app_state -> 'requests' ELSE '[]'::jsonb END) AS x(value)
        WHERE g.watchlist_id = 'sg1-feedback' AND g.tenant_key LIKE 'user:%'
    ),
    people AS (
        SELECT d.tenant_key, d.r ->> 'due' AS due, lower(d.r ->> 'review_id') AS review_id,
               p.value AS person
        FROM docs d
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(d.r) = 'object' AND jsonb_typeof(d.r -> 'people') = 'array'
                 THEN d.r -> 'people' ELSE '[]'::jsonb END) AS p(value)
        WHERE coalesce(d.r ->> 'closed', 'false') <> 'true'
          AND d.r ->> 'review_id' IS NOT NULL
          AND d.r ->> 'due' ~ '^\d{4}-\d{2}-\d{2}$'
          AND jsonb_typeof(p.value) = 'object'
          AND p.value ->> 'rid' IS NOT NULL
          AND coalesce(p.value ->> 'added', 'false') <> 'true'
          AND (jsonb_typeof(p.value -> 'logged') IS DISTINCT FROM 'object'
               OR coalesce(p.value -> 'logged' ->> 'stance', '') = '')
    )
    SELECT DISTINCT ON (rr.id)
           pe.tenant_key, pe.due, rr.id AS recipient_id, rr.request_id, rr.email, rr.name,
           rr.token_sealed, rr.created_at AS invited_at, rr.emailed_at IS NOT NULL AS emailed,
           r.sender_name, u.email AS sender_email, u.clerk_user_id AS sender_id,
           b.bill_id AS bill_number, b.title AS bill_title
    FROM people pe
    JOIN review_recipients rr ON rr.id::text = lower(pe.person ->> 'rid')
                             AND rr.request_id::text = pe.review_id
    JOIN review_requests r ON r.id = rr.request_id AND r.sender_tenant_key = pe.tenant_key
    JOIN users u ON u.id = r.sender_user_id
    JOIN bills b ON b.id = r.bill_id
    LEFT JOIN org_review_reminder_prefs pref ON pref.tenant_key = pe.tenant_key
    WHERE rr.status = 'active' AND rr.revoked_at IS NULL AND rr.expires_at > :now
      AND NOT bill_is_hidden(b.id)
      AND coalesce(pref.review_reminders_enabled, true)
      AND NOT EXISTS (SELECT 1 FROM review_comments c WHERE c.recipient_id = rr.id)
    ORDER BY rr.id, pe.due DESC
    """
)


async def open_reviewers(db: AsyncSession, now: datetime) -> list[Reviewer]:
    rows = (await db.execute(_OPEN_REVIEWERS, {"now": now})).mappings().all()
    out: list[Reviewer] = []
    for r in rows:
        due = parse_due(r["due"])
        email = normalize_email(r["email"] or "")
        if due is None or not _EMAIL.match(email):
            continue
        out.append(
            Reviewer(
                tenant_key=r["tenant_key"],
                recipient_id=r["recipient_id"],
                request_id=r["request_id"],
                email=email,
                name=r["name"],
                token_sealed=r["token_sealed"],
                invited_at=r["invited_at"],
                due=due,
                sender_name=plain(r["sender_name"], 80) or "A StateGov reader",
                sender_email=normalize_email(r["sender_email"]) if r["sender_email"] else None,
                bill_number=plain(r["bill_number"], 40),
                bill_title=plain(r["bill_title"], 160) or None,
                emailed=r["emailed"],
                sender_id=r["sender_id"],
            )
        )
    return out


def due_soon(reviewers: list[Reviewer], now: datetime) -> list[Reviewer]:
    return [
        x
        for x in reviewers
        if x.emailed and now < x.respond_by <= now + PRE_DUE and x.invited_at <= now - INVITE_GRACE
    ]


def overdue(reviewers: list[Reviewer], now: datetime) -> list[Reviewer]:
    return [
        x for x in reviewers if x.respond_by + OVERDUE_AFTER < now <= x.respond_by + OVERDUE_MAX
    ]


# ---------------------------------------------------------------- rendering


@dataclass
class Rendered:
    subject: str
    text: str
    html: str


def _shell(paras_html: str, link_label: str, link: str | None, to: str) -> str:
    button = (
        f'<p style="margin:0 0 14px;"><a href="{_e(link)}" style="color:{INK};font-weight:600;">'
        f"{_e(link_label)}</a></p>"
        if link
        else ""
    )
    return (
        f'<div style="font-family:{FONT};font-size:16px;line-height:1.5;color:{INK};max-width:560px;">'
        f"{paras_html}{button}{notifier._footer_html(to)}</div>"
    )


def render_pre_due(x: Reviewer, link: str, org_name: str | None) -> Rendered:
    """The note to one reviewer on the day their answer is due."""
    hi = first_name(x.name)
    who = x.sender_name + (f" at {plain(org_name, 80)}" if org_name else "")
    bill = x.bill_number + (f", {x.bill_title}" if x.bill_title else "")
    when = day_words(x.due)
    subject = f"Reminder: your comments on {x.bill_number} are due {short_day(x.due)}"
    lines = [
        f"Hi {hi}," if hi and "@" not in hi else "Hi,",
        sentence(f"A friendly reminder that {who} asked for your comments on {bill}"),
        f"They would like to hear from you by the end of the day on {when}.",
        "Use your own link below to read the bill and leave a comment. You do not need an account.",
        "If you already answered by phone, email or in person, you can ignore this note.",
    ]
    body_text = "\n\n".join([*lines, f"Open the bill: {link}"])
    body_text += "\n\n" + "\n".join(notifier._footer_text_lines(x.email))
    paras = "".join(f'<p style="margin:0 0 14px;">{_e(p)}</p>' for p in lines)
    return Rendered(subject, body_text, _shell(paras, "Open the bill", link, x.email))


@dataclass
class SummaryGroup:
    request_id: uuid.UUID
    bill_number: str
    bill_title: str | None
    due: date
    waiting: list[Reviewer] = field(default_factory=list)


def summary_groups(items: list[Reviewer]) -> list[SummaryGroup]:
    by: dict[uuid.UUID, SummaryGroup] = {}
    for x in items:
        g = by.setdefault(
            x.request_id, SummaryGroup(x.request_id, x.bill_number, x.bill_title, x.due)
        )
        g.waiting.append(x)
    for g in by.values():
        g.waiting.sort(key=lambda r: (plain(r.name).lower() or r.email, r.email))
    return sorted(by.values(), key=lambda g: (g.due, g.bill_number))


def _person(x: Reviewer) -> str:
    n = plain(x.name, 80)
    return f"{n} ({x.email})" if n else x.email


def render_overdue(
    items: list[Reviewer], to: str, org_name: str | None, link: str | None
) -> Rendered:
    """One summary of reviewers past due, grouped by request."""
    n = len({x.recipient_id for x in items})
    groups = summary_groups(items)
    people = "1 reviewer has" if n == 1 else f"{n} reviewers have"
    asks = "request" if len(groups) == 1 else "requests"
    subject = f"{people} not answered your feedback {asks}"
    where = f" for {plain(org_name, 80)}" if org_name else ""
    lede = (
        f"These people were asked for comments{where} and have not answered. "
        "Each request was due more than a day ago."
    )
    shown = 0
    t: list[str] = [lede, ""]
    h: list[str] = [f'<p style="margin:0 0 14px;">{_e(lede)}</p>']
    for g in groups:
        if shown >= MAX_SUMMARY_ROWS:
            break
        head = g.bill_number + (f", {g.bill_title}" if g.bill_title else "")
        due = f"due {day_words(g.due)}"
        names = g.waiting[: MAX_SUMMARY_ROWS - shown]
        shown += len(names)
        t.append(f"{head} ({due})")
        t.extend(f"  Waiting on {_person(x)}" for x in names)
        t.append("")
        h.append(
            f'<p style="margin:0 0 4px;font-weight:600;">{_e(head)}</p>'
            f'<p style="margin:0 0 6px;color:{MUTED};font-size:14px;">{_e(due[0].upper() + due[1:])}</p>'
            '<ul style="margin:0 0 14px;padding-left:20px;">'
            + "".join(f"<li>Waiting on {_e(_person(x))}</li>" for x in names)
            + "</ul>"
        )
    more = n - shown
    if more > 0:
        tail = f"And {more} more {'person' if more == 1 else 'people'} not listed here."
        t.extend([tail, ""])
        h.append(f'<p style="margin:0 0 14px;">{_e(tail)}</p>')
    close = (
        "You can send each person a reminder, log an answer you got another way, "
        "or close the request from Feedback in StateGov. "
        "We send this summary at most once every two days while anyone is still waiting."
    )
    t.append(close)
    h.append(f'<p style="margin:0 0 14px;">{_e(close)}</p>')
    if link:
        t.extend(["", f"Open Feedback: {link}"])
    body_text = "\n".join(t).rstrip() + "\n\n" + "\n".join(notifier._footer_text_lines(to))
    return Rendered(subject, body_text, _shell("".join(h), "Open Feedback", link, to))


# ---------------------------------------------------------------- claims


_CLAIM = text(
    """
    INSERT INTO review_reminder_sends
      (id, tenant_key, request_id, recipient_id, recipient_email, reminder_kind, window_key,
       dedupe_key, item_count, created_at)
    VALUES (:id, :tk, :req, :rec, :to, :kind, :win, :dk, :n, :now)
    ON CONFLICT (dedupe_key) DO UPDATE
       SET status = 'pending', attempts = review_reminder_sends.attempts + 1, error = NULL,
           item_count = EXCLUDED.item_count, updated_at = now()
     WHERE review_reminder_sends.attempts < :most
       AND (review_reminder_sends.status = 'failed'
            OR (review_reminder_sends.status = 'pending'
                AND review_reminder_sends.updated_at < now() - make_interval(mins => :stale)))
    RETURNING id
    """
)

_FINISH = text(
    """
    UPDATE review_reminder_sends
       SET status = :st, resend_id = :rid, error = :err, updated_at = now(),
           sent_at = CASE WHEN :st = 'sent' THEN now() ELSE sent_at END
     WHERE id = :id
    """
)

# A summary already went (or was logged as going) to this person for this
# workspace inside the last DIGEST_EVERY, whatever window it was keyed under.
_RECENT_SUMMARY = text(
    """
    SELECT 1 FROM review_reminder_sends
    WHERE reminder_kind = 'overdue_admin_digest' AND tenant_key = :tk AND recipient_email = :to
      AND status NOT IN ('failed', 'pending', 'skipped')
      AND created_at > CAST(:now AS timestamptz) - make_interval(hours => :hours)
    LIMIT 1
    """
)

_SECRETISH = re.compile(
    r"(Bearer\s+\S+|re_[A-Za-z0-9_]{8,}|postgres(?:ql)?(?:\+\w+)?://\S+)", re.IGNORECASE
)


def sanitize_error(err: Any) -> str:
    return plain(_SECRETISH.sub("[redacted]", str(err or "error")), MAX_ERROR)


async def claim(
    db: AsyncSession,
    *,
    tenant_key: str,
    kind: str,
    to: str,
    window_key: str,
    request_id: uuid.UUID | None = None,
    recipient_id: uuid.UUID | None = None,
    item_count: int = 1,
    now: datetime | None = None,
) -> tuple[uuid.UUID, str] | None:
    """Claim one reminder. (row id, dedupe key), or None when it is done or in flight."""
    subject = request_id if request_id is not None else tenant_key
    dk = f"{kind}:{subject}:{to}:{window_key}"
    row = (
        await db.execute(
            _CLAIM,
            {
                "id": uuid.uuid4(),
                "tk": tenant_key,
                "req": request_id,
                "rec": recipient_id,
                "to": to,
                "kind": kind,
                "win": window_key,
                "dk": dk,
                "n": item_count,
                "now": now or datetime.now(UTC),
                "most": MAX_ATTEMPTS,
                "stale": STALE_PENDING_MINUTES,
            },
        )
    ).first()
    await db.commit()
    return (row[0], dk) if row else None


async def finish(
    db: AsyncSession,
    rid: uuid.UUID,
    status: str,
    *,
    resend_id: str | None = None,
    error: Any = None,
) -> None:
    await db.execute(
        _FINISH,
        {
            "id": rid,
            "st": status,
            "rid": resend_id,
            "err": sanitize_error(error) if error else None,
        },
    )
    await db.commit()


async def _deliver(db: AsyncSession, m: org_send.Message) -> tuple[str, str | None, str | None]:
    """Send through the org mail path. (status for review_reminder_sends, provider id, error)."""
    st = await org_send.deliver(db, m)
    row = (
        await db.execute(
            text("SELECT status, provider_id, error FROM org_mail_sends WHERE dedupe_key = :dk"),
            {"dk": m.dedupe_key},
        )
    ).first()
    if st == "duplicate":
        # Another pass already holds the message: copy its outcome, or retry later.
        if row is not None and row[0] in org_send.FINAL:
            return row[0], row[1], row[2]
        return "failed", None, "message in flight in another pass"
    if st in org_send.FINAL or st == "failed":
        return st, row[1] if row else None, row[2] if row else None
    return "failed", None, st


# ---------------------------------------------------------------- the pass


OwnerFn = Callable[[AsyncSession, str], Awaitable[sources.Owner]]


async def send_pre_due(
    db: AsyncSession,
    settings: Settings,
    reviewers: list[Reviewer],
    now: datetime,
    owner: OwnerFn,
) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for x in reviewers:
        # Reports kept with the admins (report_access.py): only a current
        # admin's request writes to anyone outside. Nothing is claimed, so it
        # goes out on a later pass if that changes before the due day.
        try:
            held = await report_access.admin_only(db, x.tenant_key) and not (
                await owner(db, x.tenant_key)
            ).is_admin(x.sender_id)
        except Exception:
            await db.rollback()
            logger.exception("review reminders: could not read a workspace's rule")
            counts["pre_due:owner_error"] += 1
            continue
        if held:
            counts["pre_due:not_admin"] += 1
            continue
        got = await claim(
            db,
            tenant_key=x.tenant_key,
            kind=PRE_DUE_KIND,
            to=x.email,
            window_key=x.due.isoformat(),
            request_id=x.request_id,
            recipient_id=x.recipient_id,
            now=now,
        )
        if got is None:
            counts["pre_due:done"] += 1
            continue
        rid, dk = got
        try:
            token = unseal(x.token_sealed)
            sep = "&" if "?" in settings.review_page_url else "?"
            link = (
                safe_https(f"{settings.review_page_url}{sep}t={quote(token, safe='')}")
                if token
                else None
            )
            if link is None:
                await finish(db, rid, "skipped", error="link_unavailable")
                counts["pre_due:skipped"] += 1
                continue
            o = await owner(db, x.tenant_key)
            r = render_pre_due(x, link, o.org_name)
            st, pid, err = await _deliver(
                db,
                org_send.Message(
                    kind="review_reminder",
                    dedupe_key=f"review_reminder:{dk}",
                    to=x.email,
                    subject=r.subject,
                    html=r.html,
                    text=r.text,
                    owner_key=x.tenant_key,
                    org_id=sources.org_of(x.tenant_key),
                    org_name=o.org_name,
                    reply_to=x.sender_email,
                    items=[str(x.recipient_id)],
                    meta={
                        "bill": x.bill_number,
                        "due": x.due.isoformat(),
                        "reminder": PRE_DUE_KIND,
                    },
                ),
            )
        except Exception as exc:
            await db.rollback()
            st, pid, err = "failed", None, f"{type(exc).__name__}: {exc}"
        await finish(db, rid, st, resend_id=pid, error=err)
        counts[f"pre_due:{st}"] += 1
    return dict(counts)


def _admins(o: sources.Owner) -> list[str]:
    out = []
    for m in o.members:
        email = normalize_email(str(m.get("email") or ""))
        if m.get("role") != "admin" or not _EMAIL.match(email):
            continue
        if o.walled(email, str(m.get("user_id") or "")):
            continue
        out.append(email)
    return out


async def send_overdue(
    db: AsyncSession,
    settings: Settings,
    reviewers: list[Reviewer],
    now: datetime,
    owner: OwnerFn,
) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    by_tenant: dict[str, list[Reviewer]] = defaultdict(list)
    for x in reviewers:
        by_tenant[x.tenant_key].append(x)
    window = digest_bucket(now)
    link = safe_https(app_url("#/feedback"))
    for tk, items in sorted(by_tenant.items()):
        try:
            o = await owner(db, tk)
        except Exception:
            logger.exception("review reminders: owner lookup failed for a workspace")
            counts["overdue:owner_error"] += 1
            continue
        plan: dict[str, list[Reviewer]] = {}
        if tk.startswith("org:"):
            for a in _admins(o):
                plan[a] = list(items)
            for x in items:
                if x.sender_email and _EMAIL.match(x.sender_email) and not o.walled(x.sender_email):
                    plan.setdefault(x.sender_email, [])
                    if x not in plan[x.sender_email]:
                        plan[x.sender_email].append(x)
        else:
            to = o.email or next((x.sender_email for x in items if x.sender_email), None)
            if to and _EMAIL.match(to):
                plan[normalize_email(to)] = list(items)
        for to, mine in sorted(plan.items()):
            if not mine:
                continue
            recent = (
                await db.execute(
                    _RECENT_SUMMARY,
                    {"tk": tk, "to": to, "now": now, "hours": DIGEST_EVERY.total_seconds() / 3600},
                )
            ).first()
            if recent:
                counts["overdue:recent"] += 1
                continue
            got = await claim(
                db,
                tenant_key=tk,
                kind=OVERDUE_KIND,
                to=to,
                window_key=window,
                item_count=len(mine),
                now=now,
            )
            if got is None:
                counts["overdue:done"] += 1
                continue
            rid, dk = got
            try:
                r = render_overdue(mine, to, o.org_name, link)
                st, pid, err = await _deliver(
                    db,
                    org_send.Message(
                        kind="review_overdue_digest",
                        dedupe_key=f"review_overdue_digest:{dk}",
                        to=to,
                        subject=r.subject,
                        html=r.html,
                        text=r.text,
                        owner_key=tk,
                        org_id=sources.org_of(tk),
                        org_name=o.org_name,
                        items=sorted(str(x.recipient_id) for x in mine),
                        meta={"reminder": OVERDUE_KIND, "window": window},
                    ),
                )
            except Exception as exc:
                await db.rollback()
                st, pid, err = "failed", None, f"{type(exc).__name__}: {exc}"
            await finish(db, rid, st, resend_id=pid, error=err)
            counts[f"overdue:{st}"] += 1
    return dict(counts)


def _owner_cache(fn: OwnerFn) -> OwnerFn:
    cache: dict[str, sources.Owner] = {}

    async def get(db: AsyncSession, key: str) -> sources.Owner:
        if key not in cache:
            cache[key] = await fn(db, key)
        return cache[key]

    return get


async def run_reminders(
    db: AsyncSession,
    settings: Settings,
    now: datetime | None = None,
    *,
    owner: OwnerFn | None = None,
) -> dict[str, Any]:
    """One reminder pass on `db` (no lock). {} when off, killed or outside send hours."""
    if not settings.review_reminders_enabled:
        return {}
    if settings.org_mail_kill:
        logger.info("review reminders: ORG_MAIL_KILL is on; nothing claimed")
        return {"skipped": "killed"}
    now = (now or datetime.now(UTC)).astimezone(UTC)
    if not in_send_hours(now):
        return {"skipped": "outside_send_hours"}
    get_owner = _owner_cache(owner or sources.owner)
    reviewers = await open_reviewers(db, now)
    out: dict[str, Any] = {}
    out.update(await send_pre_due(db, settings, due_soon(reviewers, now), now, get_owner))
    out.update(await send_overdue(db, settings, overdue(reviewers, now), now, get_owner))
    return out


_last_run = 0.0


async def run_pass(settings: Settings | None = None, *, force: bool = False) -> dict[str, Any]:
    """One pass under the advisory lock, on its own connection and session. Never raises."""
    global _last_run
    try:
        settings = settings or get_settings()
        if not settings.review_reminders_enabled:
            return {}
        if not force and _time.monotonic() - _last_run < MIN_INTERVAL_S and _last_run:
            return {}
        _last_run = _time.monotonic()
        from ..db import engine, sessionmaker

        async with engine().connect() as lock_conn:
            got = (
                await lock_conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_ID})
            ).scalar()
            await lock_conn.commit()
            if not got:
                logger.info("review reminders: another pass holds the lock; skipping")
                return {}
            try:
                async with sessionmaker()() as db:
                    return await run_reminders(db, settings)
            finally:
                await lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_ID})
                await lock_conn.commit()
    except Exception:
        logger.exception("review reminders pass failed")
        return {}
