"""First-party product usage events for operator analytics and heatmaps.

One table, additive. A row is one page view, page leave, click, rage click or
scroll milestone. It names the person only by a salted hash, the page only by
its route template and the control only by a fixed component key: no email, no
Clerk user id, no typed text (usage_analytics.py).
"""

import sqlalchemy as sa

from alembic import op

revision = "20261224_usage_analytics"
down_revision = "20261224_user_study_states"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.create_table(
        "usage_events",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("user_hash", sa.Text(), nullable=False),
        sa.Column("org_id", sa.Text(), nullable=True),
        sa.Column("tier", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("viewport", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("route", sa.Text(), nullable=False),
        sa.Column("component", sa.Text(), nullable=True),
        sa.Column("dwell_ms", sa.Integer(), nullable=True),
        sa.Column("scroll_pct", sa.SmallInteger(), nullable=True),
        sa.Column("x_pct", sa.REAL(), nullable=True),
        sa.Column("y_pct", sa.REAL(), nullable=True),
        sa.CheckConstraint("tier IN ('free','pro','enterprise')", name="ck_usage_events_tier"),
        sa.CheckConstraint(
            "viewport IN ('mobile','tablet','desktop')", name="ck_usage_events_viewport"
        ),
        sa.CheckConstraint(
            "event_type IN ('page_view','page_leave','click','rage_click','scroll')",
            name="ck_usage_events_event_type",
        ),
        sa.CheckConstraint("char_length(session_id) <= 64", name="ck_usage_events_session_id"),
        sa.CheckConstraint(
            "component IS NULL OR char_length(component) <= 80", name="ck_usage_events_component"
        ),
        sa.CheckConstraint(
            "dwell_ms IS NULL OR dwell_ms BETWEEN 0 AND 3600000", name="ck_usage_events_dwell_ms"
        ),
        sa.CheckConstraint(
            "scroll_pct IS NULL OR scroll_pct IN (25, 50, 75, 100)",
            name="ck_usage_events_scroll_pct",
        ),
        sa.CheckConstraint(
            "x_pct IS NULL OR x_pct BETWEEN 0 AND 100", name="ck_usage_events_x_pct"
        ),
        sa.CheckConstraint(
            "y_pct IS NULL OR y_pct BETWEEN 0 AND 100", name="ck_usage_events_y_pct"
        ),
    )
    op.create_index(
        "ix_usage_events_created_at", "usage_events", [sa.text("created_at DESC")]
    )
    op.create_index(
        "ix_usage_events_org_created",
        "usage_events",
        ["org_id", sa.text("created_at DESC")],
        postgresql_where=sa.text("org_id IS NOT NULL"),
    )
    op.create_index(
        "ix_usage_events_route_type_created",
        "usage_events",
        ["route", "event_type", sa.text("created_at DESC")],
    )
    op.create_index("ix_usage_events_user_hash", "usage_events", ["user_hash"])


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.drop_table("usage_events")
