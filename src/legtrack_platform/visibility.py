"""Read-side filters for BLR-withheld actions and operator-hidden bills.

`bill_actions.validation_status` is stamped by workers/blr_validator.py and
the moderation overlays. `bill_is_hidden(uuid)` (migration
20261208_blr_action_quarantine) is true while a `hide_bill` overlay is active.
"""

from __future__ import annotations

from sqlalchemy import func
from sqlalchemy.sql.elements import ColumnElement

from .models import BillAction

VISIBLE_ACTION_STATUSES = ("clean", "approved")


def action_visible() -> ColumnElement[bool]:
    return BillAction.validation_status.in_(VISIBLE_ACTION_STATUSES)


def bill_visible(bill_id_column) -> ColumnElement[bool]:
    return func.bill_is_hidden(bill_id_column).is_(False)


def bill_ref_visible(ref_column) -> ColumnElement[bool]:
    """For tables that key a bill by workspace reference ("2027R:SB1" or
    "bill:2027R:SB1") rather than id: false while the bill is hidden."""
    return func.bill_ref_is_hidden(ref_column).is_(False)


def bill_number_visible(session_code_column, bill_number_column) -> ColumnElement[bool]:
    """For tables that key a bill by session code plus measure number in two
    columns (committee_actions, media references): false while the bill is
    hidden. A row with no session code cannot name a hidden bill and stays."""
    return func.bill_ref_is_hidden(
        func.coalesce(session_code_column, "").concat(":").concat(bill_number_column)
    ).is_(False)


def ref_key(ref: str | None) -> str:
    """'2027R:SB1' for 'bill:2027r:sb1', the form the hidden-bill check compares."""
    raw = (ref or "").strip()
    if raw.lower().startswith("bill:"):
        raw = raw[5:]
    return raw.upper()


async def hidden_refs(db, refs) -> set[str]:
    """The references in `refs` (any form) whose bill an operator hid, as given.

    One query for the lot. Nothing is written: a hidden bill stays in every
    workspace that holds it and comes back the moment the overlay is revoked."""
    from sqlalchemy import text

    wanted = sorted({r for r in refs if isinstance(r, str) and r.strip()})
    if not wanted:
        return set()
    rows = await db.execute(
        text("SELECT r FROM unnest(CAST(:refs AS text[])) AS r WHERE bill_ref_is_hidden(r)"),
        {"refs": wanted},
    )
    return {r[0] for r in rows}


async def all_hidden_refs(db) -> list[str]:
    """Every hidden bill as '<session>:<bill>', for clients that build their own
    lists (the published app data, a watch list's saved copy)."""
    from sqlalchemy import text

    rows = await db.execute(
        text(
            """
            SELECT DISTINCT s.code || ':' || b.bill_id
            FROM editorial_overlays o
            JOIN bills b ON b.id = o.target_id
            JOIN sessions s ON s.id = b.session_id
            WHERE o.target_type = 'bill' AND o.overlay_kind = 'hide_bill'
              AND o.status = 'active' AND (o.expires_at IS NULL OR o.expires_at > now())
            ORDER BY 1
            """
        )
    )
    return [r[0] for r in rows]
