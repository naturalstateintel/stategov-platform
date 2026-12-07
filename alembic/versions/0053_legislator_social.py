"""Legislator social accounts: verified handles, their evidence and review state.

specs/legacy-feature-port.md section 3. Ported from stategov-app (drizzle 0008),
which retires (D18). Keyed by legislators.id.

  legislator_social_accounts  one row per (legislator, platform, handle).
      status: candidate (found, not yet checked), held (the AI check was unsure,
      waits for a person), verified, rejected. Only verified + active rows are
      ever shown. `evidence` keeps the AI verdict; a human verdict adds
      reviewer + review_note and never erases the AI evidence.
  legislator_social_reviews   audit log, one row per status change (who, from,
      to, evidence). Reconciliation policy: show the diff, never overwrite.
  social_ai_runs              one row per job run, with its OpenRouter spend.
      The weekly budget is the sum of cost_usd since Monday 00:00 UTC.
  legislator_social_searches  when the AI search last looked for a
      legislator's account, so the job does not pay to look again every day.

Additive only. Revision ID: 0053_legislator_social
"""
from __future__ import annotations

from alembic import op

revision = "0053_legislator_social"
down_revision = "0052_search_embeddings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE legislator_social_accounts (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            legislator_id UUID NOT NULL REFERENCES legislators(id) ON DELETE CASCADE,
            platform VARCHAR(16) NOT NULL,
            handle VARCHAR(128) NOT NULL,
            url TEXT NOT NULL,
            account_type VARCHAR(16) NOT NULL DEFAULT 'unknown',
            discovery_source VARCHAR(16) NOT NULL,
            discovery_confidence REAL NOT NULL DEFAULT 0,
            status VARCHAR(16) NOT NULL DEFAULT 'candidate',
            decided_by VARCHAR(8),
            decided_at TIMESTAMPTZ,
            evidence JSONB,
            reviewer VARCHAR(256),
            review_note TEXT,
            active BOOLEAN NOT NULL DEFAULT true,
            legacy_id UUID UNIQUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT ck_social_accounts_platform
                CHECK (platform IN ('x', 'instagram', 'facebook', 'tiktok')),
            CONSTRAINT ck_social_accounts_status
                CHECK (status IN ('candidate', 'held', 'verified', 'rejected')),
            CONSTRAINT ck_social_accounts_decided_by
                CHECK (decided_by IS NULL OR decided_by IN ('agent', 'human')),
            CONSTRAINT ck_social_accounts_account_type
                CHECK (account_type IN ('official', 'campaign', 'personal', 'unknown')),
            CONSTRAINT ck_social_accounts_verified_has_basis
                CHECK (status <> 'verified' OR decided_by = 'human' OR evidence IS NOT NULL)
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_social_accounts_handle "
        "ON legislator_social_accounts (legislator_id, platform, lower(handle))"
    )
    op.execute(
        "CREATE INDEX ix_social_accounts_status ON legislator_social_accounts (status, platform)"
    )
    op.execute(
        """
        CREATE TABLE legislator_social_reviews (
            id BIGSERIAL PRIMARY KEY,
            account_id UUID NOT NULL REFERENCES legislator_social_accounts(id) ON DELETE CASCADE,
            from_status VARCHAR(16),
            to_status VARCHAR(16) NOT NULL,
            actor VARCHAR(300) NOT NULL,
            evidence JSONB,
            note TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_social_reviews_account ON legislator_social_reviews (account_id, created_at)"
    )
    op.execute(
        """
        CREATE TABLE social_ai_runs (
            id BIGSERIAL PRIMARY KEY,
            started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            finished_at TIMESTAMPTZ,
            status VARCHAR(24) NOT NULL DEFAULT 'running',
            searched INTEGER NOT NULL DEFAULT 0,
            discovered INTEGER NOT NULL DEFAULT 0,
            judged INTEGER NOT NULL DEFAULT 0,
            verified INTEGER NOT NULL DEFAULT 0,
            rejected INTEGER NOT NULL DEFAULT 0,
            held INTEGER NOT NULL DEFAULT 0,
            errors INTEGER NOT NULL DEFAULT 0,
            cost_usd NUMERIC(10, 5) NOT NULL DEFAULT 0,
            error TEXT,
            notes JSONB
        )
        """
    )
    op.execute("CREATE INDEX ix_social_ai_runs_started ON social_ai_runs (started_at)")
    op.execute(
        """
        CREATE TABLE legislator_social_searches (
            legislator_id UUID NOT NULL REFERENCES legislators(id) ON DELETE CASCADE,
            platform VARCHAR(16) NOT NULL,
            source VARCHAR(16) NOT NULL,
            searched_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            found INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (legislator_id, platform, source)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS legislator_social_searches")
    op.execute("DROP TABLE IF EXISTS social_ai_runs")
    op.execute("DROP TABLE IF EXISTS legislator_social_reviews")
    op.execute("DROP TABLE IF EXISTS legislator_social_accounts")
