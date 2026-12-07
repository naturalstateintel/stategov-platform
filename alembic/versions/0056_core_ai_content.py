"""core AI content: bill_summaries, search_summaries, ai_spend.

specs/core-ai-content.md. Cited bill summaries are stored one per bill text
version; search summaries are a short-lived cache; ai_spend is the per-feature
ledger the weekly budgets are measured against. Additive only: three new
tables, nothing existing is touched.

Revision ID: 0056_core_ai_content
Revises: 0055_core_follows
Create Date: 2026-10-26
"""
from __future__ import annotations

from alembic import op

revision = "0056_core_ai_content"
down_revision = "0055_core_follows"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE ai_spend (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            feature VARCHAR(32) NOT NULL,
            model VARCHAR(64),
            cost_usd NUMERIC(12, 6) NOT NULL DEFAULT 0,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            ok BOOLEAN NOT NULL DEFAULT true,
            ref TEXT,
            error TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX ix_ai_spend_feature_created ON ai_spend (feature, created_at)")

    op.execute(
        """
        CREATE TABLE bill_summaries (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            bill_id UUID NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
            bill_version_id UUID NOT NULL REFERENCES bill_versions(id) ON DELETE CASCADE,
            status VARCHAR(8) NOT NULL,
            source_sha256 VARCHAR(64) NOT NULL,
            sentences JSONB,
            citations JSONB,
            model VARCHAR(64),
            prompt_version VARCHAR(16) NOT NULL,
            cost_usd NUMERIC(12, 6) NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 1,
            error TEXT,
            retry_after TIMESTAMPTZ,
            generated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_bill_summaries_version UNIQUE (bill_version_id),
            CONSTRAINT ck_bill_summaries_status CHECK (status IN ('ok', 'none', 'error'))
        )
        """
    )
    op.execute("CREATE INDEX ix_bill_summaries_bill_id ON bill_summaries (bill_id)")

    op.execute(
        """
        CREATE TABLE search_summaries (
            cache_key VARCHAR(64) PRIMARY KEY,
            query TEXT NOT NULL,
            status VARCHAR(8) NOT NULL,
            payload JSONB,
            model VARCHAR(64),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires_at TIMESTAMPTZ NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX ix_search_summaries_expires_at ON search_summaries (expires_at)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS search_summaries")
    op.execute("DROP TABLE IF EXISTS bill_summaries")
    op.execute("DROP TABLE IF EXISTS ai_spend")
