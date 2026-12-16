"""Personal-scope StateGov Study (Roll Call) progress storage.

Ties Roll Call mastery, streaks, Daily Roll Call log, XP, and pinned My Beat
committees to a StateGov user account (available to Free, Pro, and Enterprise).
Additive only; ON DELETE CASCADE ensures account purge leaves no orphan state.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261224_user_study_states"
down_revision = "20261223_user_attr_welcome"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.create_table(
        "user_study_states",
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "state_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(state_json) = 'object'",
            name="ck_user_study_states_object",
        ),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.drop_table("user_study_states")
