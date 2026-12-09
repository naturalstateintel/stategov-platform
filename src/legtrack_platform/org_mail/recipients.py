"""Who a hand-sent message goes to and who it is from.

Shared by the routes a member sends mail from by hand: a report sent now
(report_send.py), a bill shared with a teammate and a bill added to a watch
list (api/org_shares.py).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..email_links import normalize_email
from ..org_roles import Workspace
from . import sources

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")
CLERK_ID_RE = re.compile(r"^[A-Za-z0-9_]{1,80}$")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class RecipientIn(BaseModel):
    email: str = Field(max_length=320)
    name: str | None = Field(default=None, max_length=200)
    user_id: str | None = Field(default=None, max_length=80)


@dataclass
class Recipient:
    email: str
    name: str | None = None
    user_id: str | None = None


def clean(value: Any, most: int) -> str | None:
    """Trimmed text without control characters (newlines kept), cut to `most`; None when empty."""
    if not isinstance(value, str):
        return None
    v = _CTRL.sub("", value).strip()
    return v[:most] if v else None


def clean_line(value: Any, most: int) -> str | None:
    v = clean(value, most * 2)
    if v is None:
        return None
    v = " ".join(v.split())
    return v[:most] or None


def bad_email(index: int) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={
            "code": "bad_email",
            "message": "One of the addresses is not an email address.",
            "index": index,
        },
    )


def parse(raw: list[RecipientIn], most: int) -> list[Recipient]:
    """Normalized, de-duplicated recipients. 422 bad_email names the first bad one by position."""
    if not raw:
        raise HTTPException(
            status_code=422,
            detail={"code": "no_recipients", "message": "Add at least one recipient."},
        )
    if len(raw) > most:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "too_many_recipients",
                "message": f"Send to {most} people or fewer at a time.",
            },
        )
    out: dict[str, Recipient] = {}
    for i, r in enumerate(raw):
        email = normalize_email(r.email or "")
        if not EMAIL_RE.match(email) or len(email) > 254:
            raise bad_email(i)
        uid = (r.user_id or "").strip() or None
        if uid and not CLERK_ID_RE.match(uid):
            uid = None
        if email not in out:
            out[email] = Recipient(email, clean_line(r.name, 80), uid)
    return list(out.values())


def first_name(name: str | None) -> str | None:
    """A greeting's first name; None for no name or a bare email address."""
    w = (name or "").strip().split()
    if not w or "@" in w[0]:
        return None
    return w[0].strip(",;:")[:40] or None


async def sender(db: AsyncSession, ws: Workspace, o: sources.Owner) -> tuple[str, str | None]:
    """The caller's name as their recipients see it, and their own address.

    The name comes from Clerk's roster (never from the request), else their
    address; the address is the account's."""
    email = (
        await db.execute(
            text("SELECT lower(email) FROM users WHERE clerk_user_id = :c"), {"c": ws.user_id}
        )
    ).scalar()
    me = next((m for m in o.members if m.get("user_id") == ws.user_id), None)
    if me and me.get("email") and not email:
        email = normalize_email(me["email"])
    name = clean_line((me or {}).get("name"), 80)
    return name or email or "A StateGov member", (email or None)
