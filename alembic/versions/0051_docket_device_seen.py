"""Docket app devices: last_seen_at, the last time the app checked in.

Devices with no check-in for 180 days are deleted by the alert job, so this
column drives retention. Existing rows start at now(). Additive only.
"""

import sqlalchemy as sa

from alembic import op

revision = "0051_docket_device_seen"
down_revision = "0050_docket_trust_fields"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "devices",
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        schema="docket_app",
    )


def downgrade():
    op.drop_column("devices", "last_seen_at", schema="docket_app")
