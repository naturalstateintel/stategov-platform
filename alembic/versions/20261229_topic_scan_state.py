"""What keyword matching has already read, so a pass reads only what changed.

Additive: the live code neither reads nor writes the table. Empty means nothing
has been read, so the first pass after this reads everything once.
"""

from alembic import op

revision = "20261229_topic_scan_state"
down_revision = "20261228_sms_limits"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE topic_scan_state (
            kind TEXT NOT NULL CHECK (kind IN ('bill', 'document')),
            side TEXT NOT NULL CHECK (side IN ('follow', 'item')),
            item_id UUID NOT NULL,
            fp TEXT NOT NULL,
            PRIMARY KEY (kind, side, item_id)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS topic_scan_state")
