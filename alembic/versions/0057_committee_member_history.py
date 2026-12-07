"""committee_member_history: audit log for committee roster changes.

The roster scraper now reconciles each committee's seats instead of deleting
and reinserting them, and writes every added, removed or changed seat here
with its old and new role and chamber (repo reconciliation policy). Additive
only: one new table.

Revision ID: 0057_committee_member_history
Revises: 0056_core_ai_content
Create Date: 2026-10-26
"""
from __future__ import annotations

from alembic import op

revision = "0057_committee_member_history"
down_revision = "0056_core_ai_content"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE committee_member_history (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            committee_id UUID REFERENCES committees(id) ON DELETE SET NULL,
            legislator_id UUID REFERENCES legislators(id) ON DELETE SET NULL,
            change VARCHAR(16) NOT NULL,
            old_role VARCHAR(32),
            new_role VARCHAR(32),
            old_chamber VARCHAR(16),
            new_chamber VARCHAR(16),
            changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            source VARCHAR(32) NOT NULL,
            source_url TEXT
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_committee_member_history_committee "
        "ON committee_member_history (committee_id, changed_at DESC)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE committee_member_history")
