"""Docket trust fields: frozen plain text, elected vs appointed, how to take part.

- local_agenda_items.plain_source_sha: hash of the posted title and text the
  plain title and summary were written from. A rewrite happens only when this
  changes, so a re-run never swaps a good title for a worse one.
- local_members.selection: "elected" or "appointed", only when a source says so.
- local_bodies.participation: public comment and attendance facts, each with
  the URL of the published source that states it.

Additive only.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0050_docket_trust_fields"
down_revision = "0049_docket_app_alerts"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("local_agenda_items", sa.Column("plain_source_sha", sa.String(64), nullable=True))
    op.add_column("local_members", sa.Column("selection", sa.String(16), nullable=True))
    op.add_column(
        "local_bodies",
        sa.Column(
            "participation",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )


def downgrade():
    op.drop_column("local_bodies", "participation")
    op.drop_column("local_members", "selection")
    op.drop_column("local_agenda_items", "plain_source_sha")
