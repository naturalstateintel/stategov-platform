"""Create the Arkansas stakeholder registration index."""

from alembic import op

revision = "20261202_stakeholder_registry"
down_revision = "20261202_review_routing_rules"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE stakeholder_registrations (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            source_key text UNIQUE NOT NULL,
            name text NOT NULL,
            kind text NOT NULL CHECK (kind IN
                ('lobbyist', 'principal', 'association', 'agency', 'university')),
            clients jsonb NOT NULL DEFAULT '[]'::jsonb,
            subjects jsonb NOT NULL DEFAULT '[]'::jsonb,
            code_chapters jsonb NOT NULL DEFAULT '[]'::jsonb,
            registration_year integer,
            source_url text,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    for column in ("subjects", "code_chapters"):
        op.create_index(
            f"ix_stakeholder_registrations_{column}",
            "stakeholder_registrations",
            [column],
            postgresql_using="gin",
        )
    op.create_index("ix_stakeholder_registrations_kind", "stakeholder_registrations", ["kind"])


def downgrade() -> None:
    op.drop_table("stakeholder_registrations")
