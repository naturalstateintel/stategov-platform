"""Operator nag for BLR actions held in quarantine.

workers/blr_validator.py withholds a suspect bill action (status 'quarantined'
in bill_action_quarantine) when BLR_QUARANTINE_ENABLED is on. A held action
stays off timelines, rollups and alerts until an operator approves or
suppresses it, or a later poll reconciles it. Nobody should have to remember
to look, so this module emails the operator as soon as a row is held and keeps
emailing on a short cadence until no held row remains.

The org mail worker calls `run_pass` on every pass (workers/org_mail.py, about
every 10 minutes). A pass sends one email when any held row was never
notified, or was last notified BLR_QUARANTINE_NAG_INTERVAL_MINUTES (20) or more
ago. The email lists every held row, not only the due ones, so each message is
the whole picture. On a successful send every listed row gets
last_notified_at = now and notify_count + 1. A failed send stamps nothing, so
the next pass tries again.

Recipients: BLR_QUARANTINE_NAG_TO, or FEEDBACK_DIGEST_TO when that is empty.
Off until BLR_QUARANTINE_NAG_ENABLED=1. ORG_MAIL_KILL stops it too. A pass
holds its own Postgres advisory lock, so two workers never send twice, and
Resend gets an Idempotency-Key per row set and repeat window.

The repeat window is the interval, counted from the epoch (`bucket`). The key
names the window, and the email's ages are counted to the window's start, so
a retry in the same window (a send Resend took but whose stamp failed) sends
the same payload under the same key and Resend answers with the first send.
The next window gets a new key. At most MAX_ROWS rows are listed, oldest
first; the email counts every held row and says how many more are held.

This is operator mail, not customer mail: it goes straight to Resend like the
feedback digest, never through org_mail/send.py.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape
from typing import Any
from urllib.parse import quote

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ..config import Settings, get_settings
from .feedback_digest import Post, clean, recipients, resend_post, safe_url, sanitize_error

logger = logging.getLogger("blr_quarantine_nag")

# Distinct from org_mail (0x0A6E_3A11), the feedback digest (0x0FEE_D1E5) and
# the review reminders, so the nag never waits on another job.
LOCK_ID = 0x0B1E_4A61
MAX_SUSPECT = 240
MAX_DETAIL = 300
MAX_ROWS = 200

_HELD = text(
    """
    SELECT q.id, q.action_id, q.rule, q.detail, q.suspect_row, q.candidate_bills,
           q.first_seen_at, q.last_notified_at, q.notify_count,
           b.bill_id AS measure, s.code AS session_code,
           count(*) OVER () AS total_held
      FROM bill_action_quarantine q
      JOIN bills b ON b.id = q.bill_id
      JOIN sessions s ON s.id = b.session_id
     WHERE q.status = 'quarantined'
       AND (CAST(:only AS uuid[]) IS NULL OR q.bill_id = ANY(CAST(:only AS uuid[])))
     ORDER BY q.first_seen_at, q.id
     LIMIT :lim
    """
)

_STAMP = text(
    """
    UPDATE bill_action_quarantine
       SET last_notified_at = :now, notify_count = notify_count + 1
     WHERE id = ANY(CAST(:ids AS uuid[])) AND status = 'quarantined'
    """
)


@dataclass(frozen=True)
class Rendered:
    subject: str
    text: str
    html: str


def nag_recipients(settings: Settings) -> list[str]:
    return recipients(settings.blr_quarantine_nag_to or settings.feedback_digest_to)


def interval(settings: Settings) -> timedelta:
    return timedelta(minutes=max(1, settings.blr_quarantine_nag_interval_minutes))


# The worker runs every 10 minutes and a run can start a little early, so a
# repeat is due a minute before the interval is up. Without it a 20 minute
# cadence would drift to 30.
SLACK = timedelta(minutes=1)


def bucket(now: datetime, every: timedelta) -> int:
    """The repeat window `now` falls in, counted from the epoch."""
    return int(now.timestamp() // every.total_seconds())


def bucket_start(now: datetime, every: timedelta) -> datetime:
    return datetime.fromtimestamp(bucket(now, every) * every.total_seconds(), tz=UTC)


def is_due(rows: Sequence[dict[str, Any]], now: datetime, every: timedelta) -> bool:
    """True when any held row was never notified or was last notified about `every` or more ago."""
    return any(
        r["last_notified_at"] is None or now - r["last_notified_at"] >= every - SLACK for r in rows
    )


def age(since: datetime, now: datetime) -> str:
    """A short age such as "45 min", "3 h 10 min" or "2 d 4 h"."""
    mins = max(0, int((now - since).total_seconds() // 60))
    if mins < 60:
        return f"{mins} min"
    hours, mins = divmod(mins, 60)
    if hours < 24:
        return f"{hours} h {mins} min" if mins else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if hours else f"{days} d"


def _app(settings: Settings) -> str:
    base = safe_url(settings.org_mail_app_url) or "https://app.stategov.io/"
    return base if base.endswith("/") else base + "/"


def bill_link(settings: Settings, session_code: str, measure: str) -> str:
    return f"{_app(settings)}?go={quote(f'/bill/{session_code}:{measure}', safe='/:')}"


def _suspect_text(row: dict[str, Any]) -> str:
    s = row.get("suspect_row") or {}
    if not isinstance(s, dict):
        return ""
    parts = [str(s.get("action_date") or "")[:10], s.get("chamber") or "", s.get("action_description") or ""]
    return clean(" ".join(p for p in parts if p).strip(), MAX_SUSPECT)


def _candidates(row: dict[str, Any]) -> list[str]:
    raw = row.get("candidate_bills") or []
    return [clean(c, 20) for c in raw if isinstance(c, str) and c.strip()] if isinstance(raw, list) else []


def render(
    rows: Sequence[dict[str, Any]], now: datetime, settings: Settings, total: int | None = None
) -> Rendered:
    """The email listing `rows`; `total` is every held row when more are held than listed."""
    n = max(len(rows), total or 0)
    more = n - len(rows)
    oldest = age(min(r["first_seen_at"] for r in rows), now)
    noun = "action" if n == 1 else "actions"
    subject = f"[Action needed] {n} BLR {noun} held in quarantine (oldest {oldest})"
    desk = safe_url(settings.blr_quarantine_nag_desk_url) or _app(settings)
    every = settings.blr_quarantine_nag_interval_minutes

    t = [
        f"{n} bill {noun} held in BLR quarantine. Held actions stay off timelines, status and alerts.",
        "Approve or suppress each one on the Operator Desk:",
        desk,
        "",
    ]
    h = [
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#111;">',
        f'<p style="font-size:16px;font-weight:bold;color:#b00020;margin:0 0 8px;">'
        f"{n} bill {noun} held in BLR quarantine</p>",
        "<p style=\"margin:0 0 12px;\">Held actions stay off timelines, status and alerts. "
        f'<a href="{escape(desk)}" style="color:#0b57d0;font-weight:bold;">'
        "Open the Operator Desk</a> to approve or suppress each one.</p>",
        '<table cellpadding="6" cellspacing="0" border="1" '
        'style="border-collapse:collapse;border-color:#ddd;font-size:13px;">',
        "<tr style=\"background:#f5f5f5;text-align:left;\"><th>Rule</th><th>Bill</th>"
        "<th>Suspect action</th><th>Candidate bill</th><th>Held for</th></tr>",
    ]
    for i, r in enumerate(rows, start=1):
        rule = clean(r["rule"], 8)
        bill = f"{clean(r['session_code'], 20)}:{clean(r['measure'], 20)}"
        link = bill_link(settings, r["session_code"], r["measure"])
        suspect = _suspect_text(r)
        cands = ", ".join(_candidates(r)) or "none"
        detail = clean(r.get("detail"), MAX_DETAIL)
        held = age(r["first_seen_at"], now)
        pings = int(r.get("notify_count") or 0)
        t.append(f"{i}. {rule}  {bill}  held {held}")
        t.append(f"   Suspect: {suspect or 'not recorded'}")
        if detail:
            t.append(f"   Why: {detail}")
        t.append(f"   Candidate bill: {cands}")
        if pings:
            t.append(f"   Already sent {pings} time{'s' if pings != 1 else ''}")
        t.append(f"   {link}")
        t.append("")
        why = f'<br><span style="color:#555;">{escape(detail)}</span>' if detail else ""
        h.append(
            "<tr>"
            f"<td><b>{escape(rule)}</b></td>"
            f'<td><a href="{escape(link)}" style="color:#0b57d0;">{escape(bill)}</a></td>'
            f"<td>{escape(suspect or 'not recorded')}{why}</td>"
            f"<td>{escape(cands)}</td>"
            f"<td>{escape(held)}</td>"
            "</tr>"
        )
    if more:
        t.append(f"(+{more} more held, not listed. The oldest are listed first.)")
        t.append("")
    t.append(f"This repeats every {every} minutes until no action is held.")
    h.append("</table>")
    if more:
        h.append(
            f'<p style="margin:8px 0 0;font-weight:bold;">(+{more} more held, not listed. '
            "The oldest are listed first.)</p>"
        )
    h.append(
        f'<p style="color:#555;margin:12px 0 0;">This repeats every {every} minutes '
        "until no action is held.</p></div>"
    )
    return Rendered(subject=subject, text="\n".join(t) + "\n", html="".join(h))


def idempotency_key(rows: Sequence[dict[str, Any]], now: datetime, every: timedelta) -> str:
    """The same rows at the same notify counts in the same repeat window give
    the same key, so a retry in the window is deduplicated by Resend. The next
    window, or a successful send (which bumps every listed row's notify_count),
    always gets a new key, so a send whose stamp failed still repeats on time."""
    state = ",".join(sorted(f"{r['id']}:{r.get('notify_count') or 0}" for r in rows))
    state += f"@{bucket(now, every)}"
    return "blr-nag:" + hashlib.sha256(state.encode()).hexdigest()[:32]


async def run_nag(
    conn: AsyncConnection,
    settings: Settings,
    now: datetime | None = None,
    *,
    post: Post | None = None,
    only_bills: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Send the nag when it is due. `only_bills` narrows the held rows (tests, ops checks)."""
    if not settings.blr_quarantine_nag_enabled:
        return {}
    to = nag_recipients(settings)
    if not to:
        logger.warning("blr quarantine nag: no recipient configured; nothing sent")
        return {}
    if settings.org_mail_kill:
        logger.info("blr quarantine nag: ORG_MAIL_KILL is on; nothing sent")
        return {}
    now = now or datetime.now(UTC)
    every = interval(settings)
    post = post or resend_post

    got = (await conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_ID})).scalar()
    await conn.commit()
    if not got:
        logger.info("blr quarantine nag: another pass holds the lock; skipping")
        return {}
    try:
        only = [str(b) for b in only_bills] if only_bills is not None else None
        rows = [
            dict(r)
            for r in (await conn.execute(_HELD, {"only": only, "lim": MAX_ROWS})).mappings().all()
        ]
        await conn.commit()
        if not rows:
            return {"status": "none_held", "held": 0}
        if not is_due(rows, now, every):
            return {"status": "not_due", "held": len(rows)}
        try:
            total = int(rows[0].get("total_held") or len(rows))
            # Ages to the window's start: a retry in the window renders the same email.
            r = render(rows, bucket_start(now, every), settings, total)
            payload = {
                "from": f"{settings.resend_from_name or 'StateGov'} <{settings.resend_from_email}>",
                "to": to,
                "subject": r.subject,
                "html": r.html,
                "text": r.text,
            }
            ok, rid, err = await post(payload, idempotency_key(rows, now, every), settings)
        except Exception as exc:
            ok, rid, err = False, None, f"{type(exc).__name__}: {exc}"
        if not ok:
            logger.warning("blr quarantine nag: send failed: %s", sanitize_error(err))
            return {"status": "failed", "held": len(rows)}
        await conn.execute(_STAMP, {"now": now, "ids": [str(x["id"]) for x in rows]})
        await conn.commit()
        logger.info("blr quarantine nag: sent for %d held action(s)", len(rows))
        return {"status": "sent", "held": len(rows), "resend_id": rid}
    finally:
        await conn.rollback()
        await conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_ID})
        await conn.commit()


async def run_pass(
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
    post: Post | None = None,
) -> dict[str, Any]:
    """One nag pass on its own connection (the org mail worker calls this)."""
    from ..db import engine

    settings = settings or get_settings()
    if not settings.blr_quarantine_nag_enabled:
        return {}
    async with engine().connect() as conn:
        return await run_nag(conn, settings, now, post=post)
