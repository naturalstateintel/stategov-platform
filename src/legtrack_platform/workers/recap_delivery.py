"""Deliver a hearing's cited recap to the people who covered it.

The media module writes a cited recap once a hearing's video and transcript are
in (`hearing_recaps`: sentences, each with the transcript moments it rests on)
and tells this service through POST /api/internal/media/recap-ready.

Who gets it:

- everyone who asked for this hearing's recap (`hearing_coverage` with "send me
  the recap" on, matched on any of the hearing's keys: the media hearing id,
  the SLIQ content id, the calendar meeting id);
- everyone who got a live ping in the hearing (`hearing_live_pings`: a tracked
  bill came up, or a watch list's topic did);
- everyone whose tracked bills were discussed.

Live alerts are on by default, so the last two need no settings row. They stop
for a person who turned live alerts off (`hearing_coverage_prefs
.auto_cover_tracked = false`), and a `hearing_coverage` row for the hearing is
the person's own answer for it: recap on sends it, recap off does not.

Once per person per hearing: the claim is the insert into
`hearing_recap_deliveries`. The email lists the person's tracked bills that
came up and links every recap line to its second of the video.

An operator-hidden bill is never named: it is dropped from the bills discussed
and any recap line that names it is left out. A bill the person muted is not
listed as theirs and does not make an auto-cover recap go out.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings, get_settings
from . import notifier
from .live_bill_pings import (
    DEFAULT_CHANNELS_SQL,
    IMPLICIT_TRACKERS_SQL,
    NO_SETTINGS_ROW_SQL,
    NOT_MUTED_SQL,
    NOT_WALLED_SQL,
    ORG_ACTIVE_MEMBER_SQL,
    TRACKED_SQL,
    EmailGate,
    SessionBill,
    button,
    clean_channels,
    clock,
    extract_bill_mentions,
    hearing_url,
    mail_frame,
    resolve_session,
    session_bills,
)

logger = logging.getLogger(__name__)

MAX_SENTENCES = 60
MAX_BILLS = 60
EMAIL_LINES = 12
LINKS_PER_LINE = 3
_MEASURE = re.compile(r"^[A-Z]{1,4}\d{1,6}$")

_NO_ROW_FOR_HEARING = """NOT EXISTS (
           SELECT 1 FROM hearing_coverage c
            WHERE c.tenant_key = {who}.tenant_key AND c.user_id = {who}.user_id
              AND c.hearing_key = ANY(:keys))"""

_CAND = f"""
    SELECT c.tenant_key, c.user_id, c.channels, c.hearing_key,
           true AS covering, false AS pinged
      FROM hearing_coverage c
     WHERE c.hearing_key = ANY(:keys) AND c.deliver_recap
    UNION ALL
    SELECT p.tenant_key, p.user_id, p.default_channels, '', false, false
      FROM hearing_coverage_prefs p
     WHERE p.auto_cover_tracked
       AND {_NO_ROW_FOR_HEARING.format(who="p")}
"""
# Pinged live in this hearing, about a bill or a watch list's topic.
_PINGED = f"""
    UNION ALL
    SELECT DISTINCT hp.tenant_key, hp.user_id,
           coalesce(pp.default_channels, {DEFAULT_CHANNELS_SQL}), '', false, true
      FROM hearing_live_pings hp
      LEFT JOIN hearing_coverage_prefs pp
        ON pp.tenant_key = hp.tenant_key AND pp.user_id = hp.user_id
     WHERE hp.hearing_key = ANY(:keys)
       AND coalesce(pp.auto_cover_tracked, true)
       AND {_NO_ROW_FOR_HEARING.format(who="hp")}
"""
# Tracks the bill (:bid, :bk) and has no settings row: live alerts are on.
_IMPLICIT = f"""
    UNION ALL
    SELECT i.tenant_key, i.user_id, {DEFAULT_CHANNELS_SQL}, '', false, false
      FROM ({IMPLICIT_TRACKERS_SQL}) i
     WHERE {NO_SETTINGS_ROW_SQL}
       AND {_NO_ROW_FOR_HEARING.format(who="i")}
"""
_COVERING_SQL = f"""
WITH cand AS ({_CAND}{_PINGED})
SELECT cand.tenant_key, cand.user_id, cand.channels, cand.hearing_key
  FROM cand
 WHERE (cand.covering OR cand.pinged) AND {NOT_WALLED_SQL} AND {ORG_ACTIVE_MEMBER_SQL}
 ORDER BY cand.tenant_key, cand.user_id, cand.hearing_key
"""
_TRACKERS_SQL = f"""
WITH cand AS ({_CAND}{_IMPLICIT})
SELECT cand.tenant_key, cand.user_id, cand.channels, cand.hearing_key
  FROM cand
 WHERE {TRACKED_SQL} AND {NOT_MUTED_SQL} AND {NOT_WALLED_SQL} AND {ORG_ACTIVE_MEMBER_SQL}
 ORDER BY cand.tenant_key, cand.user_id, cand.hearing_key
"""


@dataclass
class RecapLine:
    text: str
    starts: list[int]  # seconds into the video, one per citation


@dataclass
class _Recipient:
    tenant_key: str
    user_id: str
    channels: list[str]
    hearing_key: str
    bills: list[SessionBill] = field(default_factory=list)


@dataclass
class RecapResult:
    recipients: int = 0
    deliveries_created: int = 0
    in_app_created: int = 0
    emails_sent: int = 0
    bills: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "recipients": self.recipients,
            "deliveries_created": self.deliveries_created,
            "in_app_created": self.in_app_created,
            "emails_sent": self.emails_sent,
            "bills": self.bills,
        }


def clean_lines(sentences: Any) -> list[RecapLine]:
    """The recap's sentences that carry a usable citation, in order."""
    out: list[RecapLine] = []
    for s in (sentences if isinstance(sentences, list) else [])[:MAX_SENTENCES]:
        if not isinstance(s, dict) or not isinstance(s.get("text"), str):
            continue
        said = " ".join(s["text"].split())
        starts: list[int] = []
        for c in s.get("citations") if isinstance(s.get("citations"), list) else []:
            ms = c.get("start_ms") if isinstance(c, dict) else None
            if isinstance(ms, (int, float)) and not isinstance(ms, bool) and ms >= 0:
                sec = int(ms // 1000)
                if sec not in starts:
                    starts.append(sec)
        if said and starts:
            out.append(RecapLine(said[:1200], starts))
    return out


def clean_measures(raw: Any) -> list[str]:
    """'SB10' for 'SB 10', 'bill:2027R:sb10' or '2027R:SB10'; anything else is dropped."""
    out: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, str):
            continue
        measure = re.sub(r"\s+", "", item.rsplit(":", 1)[-1]).upper()
        if _MEASURE.match(measure) and measure not in out:
            out.append(measure)
    return out[:MAX_BILLS]


def _session_fits(code: str, on: date | None) -> bool:
    """Whether a hearing on `on` can be about bills of session `code` ('2027R'):
    held in the session's year or the year before it, when prefiled bills are
    heard. An undated hearing is taken as current."""
    if on is None or not code[:4].isdigit():
        return True
    return on.year in (int(code[:4]) - 1, int(code[:4]))


def render_recap_email(
    *,
    committee: str,
    meeting_date: date | None,
    hearing_id: str,
    lines: list[RecapLine],
    bills: list[SessionBill],
    recipient: str,
    settings: Settings,
) -> tuple[str, str, str]:
    """(subject, html, text) for one person's recap."""
    n = notifier
    where = committee.strip() or "Committee hearing"
    when = meeting_date.strftime("%b %-d, %Y") if meeting_date else ""
    subject = f"Meeting recap: {where}{', ' + when if when else ''} · StateGov"
    full = hearing_url(settings, hearing_id)
    shown, more = lines[:EMAIL_LINES], max(0, len(lines) - EMAIL_LINES)

    rows = [
        f'<div style="margin:24px 0 0;font-size:12px;letter-spacing:0.6px;'
        f'text-transform:uppercase;color:{n._MAIL_FAINT};">Meeting recap</div>',
        f'<h2 style="margin:4px 0 4px;font-size:26px;line-height:1.2;letter-spacing:-0.6px;'
        f'color:{n._MAIL_INK};">{n._esc(where)}</h2>',
    ]
    if when:
        rows.append(
            f'<p style="margin:0;font-size:15px;line-height:1.5;color:{n._MAIL_MUTED};">'
            f"{n._esc(when)}</p>"
        )
    if bills:
        chips = "".join(
            f'<div style="margin:6px 0 0;font-size:16px;line-height:1.45;color:{n._MAIL_INK};">'
            f"<strong>{n._esc(b.measure)}</strong>"
            + (f" {n._esc(n._readable_title(b.title, 110))}" if b.title else "")
            + "</div>"
            for b in bills
        )
        rows.append(
            f'<div style="margin:18px 0 0;padding:14px 16px;border-radius:8px;'
            f'background-color:{n._MAIL_CARD};">'
            f'<div style="font-size:12px;letter-spacing:0.6px;text-transform:uppercase;'
            f'color:{n._MAIL_FAINT};">Your tracked bills discussed</div>{chips}</div>'
        )
    items = []
    for line in shown:
        links = " ".join(
            f'<a href="{n._esc_attr(hearing_url(settings, hearing_id, sec))}" '
            f'style="color:{n._MAIL_ACCENT};font-weight:700;white-space:nowrap;">'
            f"{n._esc(clock(sec))}</a>"
            for sec in line.starts[:LINKS_PER_LINE]
        )
        items.append(
            f'<li style="margin:0 0 12px;font-size:16px;line-height:1.55;color:{n._MAIL_INK};">'
            f'<a href="{n._esc_attr(hearing_url(settings, hearing_id, line.starts[0]))}" '
            f'style="color:{n._MAIL_INK};text-decoration:none;">{n._esc(line.text)}</a> {links}</li>'
        )
    rows.append(f'<ul style="margin:20px 0 0;padding:0 0 0 20px;">{"".join(items)}</ul>')
    if more:
        rows.append(
            f'<p style="margin:0 0 0 20px;font-size:15px;color:{n._MAIL_MUTED};">'
            f"{more} more in the full recap.</p>"
        )
    rows.append(f'<div style="margin:22px 0 0;">{button("Open the full hearing", full)}</div>')
    rows.append(
        f'<p style="margin:14px 0 0;font-size:13px;line-height:1.5;color:{n._MAIL_FAINT};">'
        "Written by AI from the hearing transcript. Each line links to its moment in the video."
        "</p>"
    )
    preheader = shown[0].text[:140] if shown else where
    html = mail_frame(subject, preheader, "\n".join(rows), recipient)

    body = [f"Meeting recap: {where}" + (f" ({when})" if when else ""), ""]
    if bills:
        body.append("Your tracked bills discussed:")
        body += [f"  {b.measure}" + (f": {n._readable_title(b.title, 110)}" if b.title else "") for b in bills]
        body.append("")
    for line in shown:
        body.append(f"- {line.text}")
        body += [
            f"  {clock(sec)}: {hearing_url(settings, hearing_id, sec)}"
            for sec in line.starts[:LINKS_PER_LINE]
        ]
    if more:
        body.append(f"{more} more in the full recap.")
    body += [
        "",
        f"Open the full hearing: {full}",
        "",
        "Written by AI from the hearing transcript. Each line links to its moment in the video.",
        "",
        "--",
        *n._footer_text_lines(recipient),
    ]
    return subject, html, "\n".join(body)


async def deliver_recap(
    db: AsyncSession,
    *,
    hearing_id: str,
    sentences: Any,
    bills_discussed: Any = None,
    hearing_keys: list[str] | None = None,
    committee_name: str = "",
    meeting_date: date | None = None,
    session_code: str | None = None,
    settings: Settings | None = None,
) -> RecapResult:
    """Send one hearing's recap to everyone owed it. Commits its own work."""
    settings = settings or get_settings()
    result = RecapResult()
    hearing_id = str(hearing_id).strip()
    lines = clean_lines(sentences)
    if not hearing_id or not lines:
        return result
    keys = sorted({k.strip() for k in [hearing_id, *(hearing_keys or [])] if k and k.strip()})
    committee = " ".join((committee_name or "").split())[:200]

    # Bills: the ones the caller named plus any the recap itself names.
    named = {i: [m.measure for m in extract_bill_mentions(line.text)] for i, line in enumerate(lines)}
    measures = clean_measures(bills_discussed)
    for found in named.values():
        measures += [m for m in found if m not in measures]
    visible: dict[str, SessionBill] = {}
    hidden: set[str] = set()
    session = await resolve_session(db, session_code)
    if session is not None and not session_code and not _session_fits(session[1], meeting_date):
        # A recap of an older hearing: its measure numbers belong to another session.
        session = None
    if session is not None and measures:
        visible, hidden = await session_bills(db, session, measures)
    elif session is None and measures:
        # Cannot verify hidden status without a matching session; drop lines that name any measure.
        lines = [line for i, line in enumerate(lines) if not named[i]]
        if not lines:
            return result
    if hidden:
        lines = [line for i, line in enumerate(lines) if not hidden.intersection(named[i])]
        if not lines:
            return result
    discussed = [visible[m] for m in measures if m in visible][:MAX_BILLS]
    result.bills = [b.key for b in discussed]

    people: dict[tuple[str, str], _Recipient] = {}

    def person(row: Any) -> _Recipient:
        key = (row.tenant_key, row.user_id)
        if key not in people:
            people[key] = _Recipient(
                row.tenant_key, row.user_id, clean_channels(row.channels), row.hearing_key or ""
            )
        return people[key]

    for row in (await db.execute(text(_COVERING_SQL), {"keys": keys})).all():
        person(row)
    for bill in discussed:
        rows = await db.execute(
            text(_TRACKERS_SQL), {"keys": keys, "bk": bill.key, "bid": bill.id}
        )
        for row in rows.all():
            person(row).bills.append(bill)
    result.recipients = len(people)

    claimed: list[tuple[uuid.UUID, _Recipient]] = []
    for who in people.values():
        delivery_id = (
            await db.execute(
                text(
                    """
                    INSERT INTO hearing_recap_deliveries (tenant_key, user_id, hearing_id, hearing_key)
                    VALUES (:tk, :u, :hid, :hk)
                    ON CONFLICT (tenant_key, user_id, hearing_id) DO NOTHING
                    RETURNING id
                    """
                ),
                {"tk": who.tenant_key, "u": who.user_id, "hid": hearing_id, "hk": who.hearing_key},
            )
        ).scalar_one_or_none()
        if delivery_id is not None:
            result.deliveries_created += 1
            claimed.append((delivery_id, who))
            if "in_app" in who.channels:
                recap_excerpt = lines[0].text[:400]
                first_sec = lines[0].starts[0] if lines[0].starts else None
                ping_id = (
                    await db.execute(
                        text(
                            """
                            INSERT INTO hearing_live_pings
                                (tenant_key, user_id, hearing_key, committee_name, ping_kind,
                                 bill_key, session_code, source, excerpt, hearing_offset_sec,
                                 live_url, channels_sent)
                            VALUES
                                (:tk, :u, :hk, :cn, 'recap_ready',
                                 NULL, :sc, 'recap', :ex, :sec,
                                 '', CAST('["in_app"]' AS jsonb))
                            ON CONFLICT (tenant_key, user_id, hearing_key)
                                WHERE ping_kind = 'recap_ready' DO NOTHING
                            RETURNING id
                            """
                        ),
                        {
                            "tk": who.tenant_key,
                            "u": who.user_id,
                            "hk": hearing_id,
                            "cn": committee,
                            "sc": session[1] if session is not None else None,
                            "ex": recap_excerpt,
                            "sec": first_sec,
                        },
                    )
                ).scalar_one_or_none()
                if ping_id is not None:
                    result.in_app_created += 1
                    await db.execute(
                        text(
                            "UPDATE hearing_recap_deliveries "
                            "SET channels_sent = channels_sent || '[\"in_app\"]'::jsonb WHERE id = :id"
                        ),
                        {"id": delivery_id},
                    )
    # Claimed before anything is sent: a retry of this call mails nobody twice.
    await db.commit()

    gate = EmailGate(settings)
    if not gate.on:
        return result
    emailed: set[str] = set()
    for delivery_id, who in claimed:
        if "email" not in who.channels or who.user_id in emailed:
            continue
        to = await gate.address(db, who.user_id, who.tenant_key)
        if to is None:
            continue
        subject, html, body = render_recap_email(
            committee=committee,
            meeting_date=meeting_date,
            hearing_id=hearing_id,
            lines=lines,
            bills=who.bills,
            recipient=to,
            settings=settings,
        )
        emailed.add(who.user_id)
        if await gate.send(to, subject, html, body, f"hearing-recap:{delivery_id}"):
            result.emails_sent += 1
            await db.execute(
                text(
                    "UPDATE hearing_recap_deliveries "
                    "SET channels_sent = channels_sent || '[\"email\"]'::jsonb WHERE id = :id"
                ),
                {"id": delivery_id},
            )
    await db.commit()
    return result
