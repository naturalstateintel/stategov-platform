"""Live committee coverage: who covers which hearing, live bill pings, recap deliveries.

Additive only: four new tables, no change to an existing one.

- `hearing_coverage`: one row per person per hearing they tapped "Cover" on.
- `hearing_coverage_prefs`: "auto-cover meetings with my tracked bills" and the
  default channels, per person per workspace.
- `hearing_live_pings`: a tracked bill was called or mentioned in a live
  hearing. The unique key allows one ping per bill per hearing per person.
- `hearing_recap_deliveries`: the cited recap of a hearing was delivered to a
  person, once.

`tenant_key` is the workspace (`org:<id>` or `user:<id>`) and `user_id` the
Clerk user id, the same pair `org_bill_alert_mutes` uses.

Revision ID: 20261212_w106n_hearing_coverage
Revises: 20261211_w106j_legislator_links
Create Date: 2026-12-12
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261212_w106n_hearing_coverage"
down_revision = "20261211_w106j_legislator_links"
branch_labels = None
depends_on = None

_ALL_CHANNELS = sa.text("""'["in_app","email","push"]'::jsonb""")
_EMPTY_LIST = sa.text("'[]'::jsonb")
_EMPTY_TEXT = sa.text("''")


def _id() -> sa.Column:
    return sa.Column(
        "id",
        postgresql.UUID(as_uuid=True),
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    )


def _now(name: str) -> sa.Column:
    return sa.Column(
        name, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")

    op.create_table(
        "hearing_coverage",
        _id(),
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("hearing_key", sa.Text(), nullable=False),
        sa.Column("committee_name", sa.Text(), nullable=False, server_default=_EMPTY_TEXT),
        sa.Column("meeting_date", sa.Date(), nullable=True),
        sa.Column("ping_bills", postgresql.JSONB(), nullable=False, server_default=_EMPTY_LIST),
        sa.Column("ping_any_tracked", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("deliver_recap", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("channels", postgresql.JSONB(), nullable=False, server_default=_ALL_CHANNELS),
        _now("created_at"),
        _now("updated_at"),
        sa.UniqueConstraint(
            "tenant_key", "user_id", "hearing_key", name="uq_hearing_coverage_user_hearing"
        ),
    )
    op.create_index("ix_hearing_coverage_hearing_key", "hearing_coverage", ["hearing_key"])
    op.create_index("ix_hearing_coverage_user", "hearing_coverage", ["tenant_key", "user_id"])

    op.create_table(
        "hearing_coverage_prefs",
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("auto_cover_tracked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "default_channels", postgresql.JSONB(), nullable=False, server_default=_ALL_CHANNELS
        ),
        _now("updated_at"),
        sa.PrimaryKeyConstraint("tenant_key", "user_id", name="pk_hearing_coverage_prefs"),
    )

    op.create_table(
        "hearing_live_pings",
        _id(),
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("hearing_key", sa.Text(), nullable=False),
        sa.Column("committee_name", sa.Text(), nullable=False, server_default=_EMPTY_TEXT),
        sa.Column("bill_key", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("excerpt", sa.Text(), nullable=False, server_default=_EMPTY_TEXT),
        sa.Column("hearing_offset_sec", sa.Integer(), nullable=True),
        sa.Column("live_url", sa.Text(), nullable=False, server_default=_EMPTY_TEXT),
        sa.Column("channels_sent", postgresql.JSONB(), nullable=False, server_default=_EMPTY_LIST),
        sa.Column("dismissed_at", sa.DateTime(timezone=True), nullable=True),
        _now("fired_at"),
        sa.UniqueConstraint(
            "tenant_key", "user_id", "hearing_key", "bill_key", name="uq_hearing_live_pings_once"
        ),
        sa.CheckConstraint(
            "source IN ('agenda_item', 'transcript')", name="ck_hearing_live_pings_source"
        ),
    )
    op.create_index(
        "ix_hearing_live_pings_user_fired",
        "hearing_live_pings",
        ["tenant_key", "user_id", sa.text("fired_at DESC")],
    )

    op.create_table(
        "hearing_recap_deliveries",
        _id(),
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column("hearing_id", sa.Text(), nullable=False),
        sa.Column("hearing_key", sa.Text(), nullable=False, server_default=_EMPTY_TEXT),
        sa.Column("channels_sent", postgresql.JSONB(), nullable=False, server_default=_EMPTY_LIST),
        _now("delivered_at"),
        sa.UniqueConstraint(
            "tenant_key", "user_id", "hearing_id", name="uq_hearing_recap_deliveries_once"
        ),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.drop_table("hearing_recap_deliveries")
    op.drop_index("ix_hearing_live_pings_user_fired", table_name="hearing_live_pings")
    op.drop_table("hearing_live_pings")
    op.drop_table("hearing_coverage_prefs")
    op.drop_index("ix_hearing_coverage_user", table_name="hearing_coverage")
    op.drop_index("ix_hearing_coverage_hearing_key", table_name="hearing_coverage")
    op.drop_table("hearing_coverage")
