"""Public report snapshots: a report a recipient opens with no login.

A weekly report email, and a report sent by hand, link to
`report.html?t=<token>` on the app (REPORT_PAGE_URL). The token is the whole
credential. Only its SHA-256 is stored (report_public_snapshots.token_hash),
so a database read never yields a working link.

The link is a query string, never a "#" fragment: enterprise link rewriters
(Proofpoint, SafeLinks) turn "#" into "*", and a reader outside the
organization has no StateGov login to fall back on.

A snapshot is frozen when the mail goes out: the bills that moved (with their
actions, amendments and where each stands) and the ones that did not. It
carries nothing else from the workspace: no organization id, no notes the
sender left out, no recipient addresses. It expires after REPORT_LINK_DAYS
(90 by default) and can be revoked; either way the public read is a plain 404.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlparse

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from . import templates

TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
KINDS = ("weekly", "ad_hoc", "custom", "session", "hearing")
# The JSON of one snapshot's bills may not pass this (a report of a few hundred
# bills with their week's actions is well under it).
PAYLOAD_MAX_BYTES = 512 * 1024
# Only legislature documents are linked from a public page, so a snapshot can
# never carry a link elsewhere under StateGov's name.
LINK_HOSTS = ("arkleg.state.ar.us",)


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def page_url(token: str) -> str:
    base = get_settings().report_page_url or "https://app.stategov.io/report.html"
    return f"{base}{'&' if '?' in base else '?'}t={quote(token, safe='')}"


def ttl_days() -> int:
    days = get_settings().report_link_days
    return days if isinstance(days, int) and 1 <= days <= 365 else 90


def safe_link(url: Any) -> str | None:
    """An https link to the legislature's site, else None."""
    if not isinstance(url, str) or len(url) > 600:
        return None
    raw = url.strip()
    if not raw or re.search(r"[\\@\s\x00-\x1f\x7f]", raw):
        return None
    try:
        u = urlparse(raw)
    except ValueError:
        return None
    host = (u.hostname or "").lower()
    if (
        u.scheme != "https"
        or not host
        or u.netloc.lower() != host
        or not any(host == h or host.endswith("." + h) for h in LINK_HOSTS)
    ):
        return None
    return raw


def _arkleg_bill(bill_id: str, session: str | None) -> str | None:
    if not session or not re.fullmatch(r"\d{4}[A-Z][A-Z0-9]{0,3}", session):
        return None
    year = int(session[:4])
    biennium = year if year % 2 == 1 else year - 1
    return (
        "https://www.arkleg.state.ar.us/Bills/Detail"
        f"?id={quote(bill_id, safe='')}&ddBienniumSession={biennium}%2F{session}"
    )


def bill_out(
    b: templates.ReportBill,
    session: str | None = None,
    *,
    position: str | None = None,
    note: str | None = None,
    arkleg_url: str | None = None,
) -> dict[str, Any]:
    """One bill as the public page shows it. The session defaults to the bill key's."""
    if session is None and b.key and ":" in b.key:
        session = b.key.split(":")[0]
    out: dict[str, Any] = {
        "bill_id": b.bill_id,
        "session": session,
        "title": b.title,
        "status": b.status,
        "priority": b.priority if b.priority in templates.PRIORITY_LABEL else None,
        "moves": [{"day": d, "text": t} for d, t in b.moves],
        "amendments": [
            {
                "name": nm,
                "status": st,
                "pdf": safe_link(pdf),
                "tag": (
                    {"marker": b.amendment_tags[nm].marker, "summary": b.amendment_tags[nm].summary}
                    if nm in b.amendment_tags
                    else None
                ),
            }
            for nm, st, pdf in b.amendments
        ],
        "arkleg_url": safe_link(arkleg_url) or _arkleg_bill(b.bill_id, session),
    }
    if position:
        out["position"] = position
    if note:
        out["note"] = note
    return out


def payload(moved: list[dict[str, Any]], quiet: list[dict[str, Any]]) -> dict[str, Any]:
    return {"v": 1, "moved": moved, "quiet": quiet}


def payload_size(p: dict[str, Any]) -> int:
    return len(json.dumps(p, default=str).encode())


def _ref(item: dict[str, Any]) -> str | None:
    bill, session = item.get("bill_id"), item.get("session")
    if not isinstance(bill, str) or not bill.strip():
        return None
    return f"{session}:{bill}" if isinstance(session, str) and session.strip() else None


async def drop_hidden(db: AsyncSession, data: dict[str, Any]) -> dict[str, Any]:
    """The snapshot payload with every operator-hidden bill (`hide_bill`) cut.

    Run when a snapshot is frozen and again on every public read, so a bill
    hidden after the mail went out leaves the open link too."""
    from ..visibility import hidden_refs

    lists = {k: [x for x in data.get(k) or [] if isinstance(x, dict)] for k in ("moved", "quiet")}
    refs = {r for items in lists.values() for x in items if (r := _ref(x))}
    hidden = await hidden_refs(db, refs)
    if not hidden:
        return data
    return {
        **data,
        **{k: [x for x in items if _ref(x) not in hidden] for k, items in lists.items()},
    }


async def create(
    db: AsyncSession,
    *,
    tenant_key: str,
    report_id: str,
    title: str,
    data: dict[str, Any],
    org_name: str | None = None,
    kind: str = "weekly",
    week_label: str | None = None,
    statement: str | None = None,
    created_by: str | None = None,
    days: int | None = None,
    now: datetime | None = None,
) -> tuple[str, str, datetime]:
    """Store one snapshot. (token, public url, expires at). Commits."""
    token = new_token()
    now = now or datetime.now(UTC)
    expires = now + timedelta(days=days or ttl_days())
    data = await drop_hidden(db, data)
    await db.execute(
        text(
            """
            INSERT INTO report_public_snapshots
              (id, token_hash, tenant_key, report_id, org_name, title, kind, week_label,
               statement, payload_json, created_by, created_at, expires_at)
            VALUES (:id, :h, :tk, :rid, :org, :title, :kind, :week, :st,
                    CAST(:payload AS jsonb), :by, :now, :exp)
            """
        ),
        {
            "id": uuid.uuid4(),
            "h": token_hash(token),
            "tk": tenant_key,
            "rid": report_id[:200],
            "org": (org_name or None) and org_name[:200],
            "title": (title or "Report")[:300],
            "kind": kind if kind in KINDS else "weekly",
            "week": week_label and week_label[:80],
            "st": statement and statement[:4000],
            "payload": json.dumps(data, default=str),
            "by": created_by,
            "now": now,
            "exp": expires,
        },
    )
    await db.commit()
    return token, page_url(token), expires


async def read_public(db: AsyncSession, token: str) -> dict[str, Any] | None:
    """The public view of a live snapshot, or None (unknown, expired or revoked)."""
    if not TOKEN_RE.match(token or ""):
        return None
    row = (
        (
            await db.execute(
                text(
                    """
                    SELECT title, kind, org_name, week_label, statement, payload_json,
                           created_at, expires_at
                    FROM report_public_snapshots
                    WHERE token_hash = :h AND revoked_at IS NULL AND expires_at > now()
                    """
                ),
                {"h": token_hash(token)},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    data = row["payload_json"] if isinstance(row["payload_json"], dict) else {}
    data = await drop_hidden(db, data)
    moved = [x for x in data.get("moved") or [] if isinstance(x, dict)]
    quiet = [x for x in data.get("quiet") or [] if isinstance(x, dict)]
    return {
        "title": row["title"],
        "kind": row["kind"],
        "org_name": row["org_name"],
        "week_label": row["week_label"],
        "generated_at": row["created_at"].isoformat(),
        "expires_at": row["expires_at"].isoformat(),
        "statement": row["statement"],
        "moved": moved,
        "quiet": quiet,
        "quiet_count": len(quiet),
    }


async def revoke(db: AsyncSession, tenant_key: str, report_id: str) -> int:
    """Close every open link to this report. How many were open. Commits."""
    n = (
        await db.execute(
            text(
                """
                UPDATE report_public_snapshots SET revoked_at = now()
                WHERE tenant_key = :tk AND report_id = :rid AND revoked_at IS NULL
                """
            ),
            {"tk": tenant_key, "rid": report_id},
        )
    ).rowcount
    await db.commit()
    return int(n or 0)
