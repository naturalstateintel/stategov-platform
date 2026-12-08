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
