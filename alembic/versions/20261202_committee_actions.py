"""Add committee_actions: structured committee motions and outcomes (B-08).

Rows are derived from hearing transcripts and cite the segments they came
from. Purely additive; downgrade drops the table.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261202_committee_actions"
down_revision = "20261202_hot_bills_track"
branch_labels = None
depends_on = None

MOTION_TYPES = (
    "do_pass", "do_pass_as_amended", "do_not_pass", "amend", "refer",
    "defer", "withdraw", "table", "expunge", "reconsider",
)
OUTCOMES = ("passed", "failed", "deferred", "withdrawn", "other")
VOTE_TYPES = ("roll_call", "voice", "unanimous")


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "committee_actions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "hearing_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("scheduled_meetings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("bill_id", sa.String(32), nullable=False),
        sa.Column("session_code", sa.String(32), nullable=True),
        sa.Column("committee_name", sa.Text(), nullable=True),
        sa.Column("action_date", sa.Date(), nullable=True),
        sa.Column("motion_type", sa.String(32), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("vote_type", sa.String(16), nullable=True),
        sa.Column("yeas", sa.Integer(), nullable=True),
        sa.Column("nays", sa.Integer(), nullable=True),
        sa.Column("named_nays", postgresql.ARRAY(sa.Text()), nullable=False, server_default="{}"),
        sa.Column("start_ms", sa.Integer(), nullable=True),
        sa.Column("cited_segs", postgresql.ARRAY(sa.Integer()), nullable=False, server_default="{}"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(f"motion_type IN ({_in(MOTION_TYPES)})", name="ck_committee_actions_motion_type"),
        sa.CheckConstraint(f"outcome IN ({_in(OUTCOMES)})", name="ck_committee_actions_outcome"),
        sa.CheckConstraint(
            f"vote_type IS NULL OR vote_type IN ({_in(VOTE_TYPES)})", name="ck_committee_actions_vote_type"
        ),
        sa.CheckConstraint(
            "(yeas IS NULL OR yeas >= 0) AND (nays IS NULL OR nays >= 0)", name="ck_committee_actions_counts"
        ),
    )
    op.create_index("ix_committee_actions_hearing_id", "committee_actions", ["hearing_id"])
    op.create_index("ix_committee_actions_bill_id", "committee_actions", ["bill_id"])
    op.create_index("ix_committee_actions_bill_date", "committee_actions", ["bill_id", "action_date"])


def downgrade() -> None:
    op.drop_index("ix_committee_actions_bill_date", table_name="committee_actions")
    op.drop_index("ix_committee_actions_bill_id", table_name="committee_actions")
    op.drop_index("ix_committee_actions_hearing_id", table_name="committee_actions")
    op.drop_table("committee_actions")
