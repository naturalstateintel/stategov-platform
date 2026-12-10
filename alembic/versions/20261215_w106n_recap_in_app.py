"""In-app meeting recap alerts in hearing_live_pings.

Additive: expands check constraints on hearing_live_pings so recap deliveries
can write a `ping_kind = 'recap_ready'` entry (source `'recap'`) that appears
in the user's Alerts inbox without duplicating rows on retry.

Revision ID: 20261215_w106n_recap_in_app
Revises: 20261214_w106q_stream_alerts
Create Date: 2026-12-15
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261215_w106n_recap_in_app"
down_revision = "20261214_w106q_stream_alerts"
branch_labels = None
depends_on = None

_OLD_KIND_CHECK = (
    "(ping_kind = 'bill_mention' AND bill_key IS NOT NULL) "
    "OR (ping_kind = 'topic_match' AND watchlist_id IS NOT NULL)"
)
_NEW_KIND_CHECK = _OLD_KIND_CHECK + " OR (ping_kind = 'recap_ready')"
_PING_KEY = ["tenant_key", "user_id", "hearing_key"]


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")

    op.drop_constraint("ck_hearing_live_pings_kind", "hearing_live_pings", type_="check")
    op.create_check_constraint("ck_hearing_live_pings_kind", "hearing_live_pings", _NEW_KIND_CHECK)

    op.drop_constraint("ck_hearing_live_pings_source", "hearing_live_pings", type_="check")
    op.create_check_constraint(
        "ck_hearing_live_pings_source",
        "hearing_live_pings",
        "source IN ('agenda_item', 'transcript', 'transcript_window', 'recap')",
    )

    op.create_index(
        "uq_hearing_live_pings_recap",
        "hearing_live_pings",
        _PING_KEY,
        unique=True,
        postgresql_where=sa.text("ping_kind = 'recap_ready'"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")

    op.execute("DELETE FROM hearing_live_pings WHERE ping_kind = 'recap_ready'")
    op.drop_index("uq_hearing_live_pings_recap", table_name="hearing_live_pings")

    op.drop_constraint("ck_hearing_live_pings_source", "hearing_live_pings", type_="check")
    op.create_check_constraint(
        "ck_hearing_live_pings_source",
        "hearing_live_pings",
        "source IN ('agenda_item', 'transcript', 'transcript_window')",
    )

    op.drop_constraint("ck_hearing_live_pings_kind", "hearing_live_pings", type_="check")
    op.create_check_constraint("ck_hearing_live_pings_kind", "hearing_live_pings", _OLD_KIND_CHECK)
