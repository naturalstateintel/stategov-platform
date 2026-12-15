"""Public-scope People DB: people, aliases, organizations, affiliations,
testimony appearances and person evidence.

All six tables are Public scope only (public records, hearing appearances and
their dated source receipts). Organization / Client / Personal memory never
lands here; those scopes reference these rows by ID from their own tables.

Enums are String + named CHECK constraints (house rule, no native PG enums).
Additive only: no existing table is altered, so downgrade is a clean drop.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261221_people_db"
down_revision = "20261220_cal_multi_oauth"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)
JSONB = postgresql.JSONB


def _ts(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def _id() -> sa.Column:
    return sa.Column("id", UUID, primary_key=True, server_default=sa.text("gen_random_uuid()"))


def upgrade() -> None:
    op.create_table(
        "people",
        _id(),
        sa.Column("entity_id", UUID, sa.ForeignKey("entities.id", ondelete="SET NULL")),
        sa.Column("canonical_name", sa.String(256), nullable=False),
        sa.Column("normalized_name", sa.String(256), nullable=False),
        sa.Column("primary_kind", sa.String(32), nullable=False),
        sa.Column("jurisdiction", sa.String(8), nullable=False, server_default="AR"),
        sa.Column("legislator_id", UUID, sa.ForeignKey("legislators.id", ondelete="SET NULL")),
        sa.Column("bio_summary", sa.Text()),
        sa.Column("public_urls", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("verification_status", sa.String(16), nullable=False, server_default="inferred"),
        sa.Column("merged_into_person_id", UUID, sa.ForeignKey("people.id", ondelete="SET NULL")),
        _ts("created_at"),
        _ts("updated_at"),
        sa.CheckConstraint(
            "primary_kind IN ('legislator','agency_official','lobbyist',"
            "'legislative_staff','local_official','advocate','public_witness')",
            name="ck_people_primary_kind",
        ),
        sa.CheckConstraint(
            "verification_status IN ('verified','self_identified','inferred')",
            name="ck_people_verification_status",
        ),
        sa.CheckConstraint(
            "merged_into_person_id IS NULL OR merged_into_person_id <> id",
            name="ck_people_no_self_merge",
        ),
    )
    op.create_index("ix_people_entity_id", "people", ["entity_id"])
    op.create_index("ix_people_jurisdiction", "people", ["jurisdiction"])
    op.create_index("ix_people_merged_into_person_id", "people", ["merged_into_person_id"])
    op.create_index(
        "ix_people_jurisdiction_normalized", "people", ["jurisdiction", "normalized_name"]
    )
    op.create_index(
        "uq_people_legislator_id",
        "people",
        ["legislator_id"],
        unique=True,
        postgresql_where=sa.text("legislator_id IS NOT NULL"),
    )

    op.create_table(
        "person_aliases",
        _id(),
        sa.Column(
            "person_id", UUID, sa.ForeignKey("people.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("alias_text", sa.String(256), nullable=False),
        sa.Column("normalized_alias", sa.String(256), nullable=False),
        sa.Column("phonetic_key", sa.String(128)),
        sa.Column("alias_type", sa.String(16), nullable=False),
        sa.Column("source", sa.String(64), nullable=False),
        _ts("created_at"),
        sa.UniqueConstraint(
            "person_id", "normalized_alias", "alias_type", name="uq_person_aliases_natural"
        ),
        sa.CheckConstraint(
            "alias_type IN ('formal','nickname','title_ref','former_name','phonetic_asr')",
            name="ck_person_aliases_alias_type",
        ),
    )
    op.create_index("ix_person_aliases_person_id", "person_aliases", ["person_id"])
    op.create_index("ix_person_aliases_normalized_alias", "person_aliases", ["normalized_alias"])
    op.create_index("ix_person_aliases_phonetic_key", "person_aliases", ["phonetic_key"])

    op.create_table(
        "organizations",
        _id(),
        sa.Column("entity_id", UUID, sa.ForeignKey("entities.id", ondelete="SET NULL")),
        sa.Column("name", sa.String(256), nullable=False),
        sa.Column("normalized_name", sa.String(256), nullable=False),
        sa.Column("org_type", sa.String(32), nullable=False, server_default="other"),
        sa.Column("jurisdiction", sa.String(8), nullable=False, server_default="AR"),
        sa.Column("parent_org_id", UUID, sa.ForeignKey("organizations.id", ondelete="SET NULL")),
        sa.Column("aliases", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("official_url", sa.Text()),
        _ts("created_at"),
        _ts("updated_at"),
        sa.UniqueConstraint(
            "jurisdiction", "normalized_name", name="uq_organizations_jurisdiction_name"
        ),
        sa.CheckConstraint(
            "org_type IN ('state_agency','lobbying_firm','association','corporation',"
            "'university','municipality','legislature','board_commission','other')",
            name="ck_organizations_org_type",
        ),
        sa.CheckConstraint(
            "parent_org_id IS NULL OR parent_org_id <> id",
            name="ck_organizations_no_self_parent",
        ),
    )
    op.create_index("ix_organizations_entity_id", "organizations", ["entity_id"])
    op.create_index("ix_organizations_jurisdiction", "organizations", ["jurisdiction"])
    op.create_index("ix_organizations_parent_org_id", "organizations", ["parent_org_id"])

    op.create_table(
        "person_affiliations",
        _id(),
        sa.Column(
            "person_id", UUID, sa.ForeignKey("people.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "organization_id",
            UUID,
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("role_title", sa.String(256)),
        sa.Column("rel_type", sa.String(32), nullable=False),
        sa.Column("jurisdiction", sa.String(8), nullable=False, server_default="AR"),
        sa.Column("valid_from", sa.Date()),
        sa.Column("valid_to", sa.Date()),
        _ts("observed_at"),
        sa.Column("source_type", sa.String(64), nullable=False),
        sa.Column("source_url", sa.Text()),
        _ts("created_at"),
        sa.CheckConstraint(
            "rel_type IN ('employee','registered_lobbyist_for','committee_chair',"
            "'committee_member','board_member','staff','consultant')",
            name="ck_person_affiliations_rel_type",
        ),
        sa.CheckConstraint(
            "valid_to IS NULL OR valid_from IS NULL OR valid_to >= valid_from",
            name="ck_person_affiliations_dates",
        ),
    )
    op.create_index("ix_person_affiliations_person_id", "person_affiliations", ["person_id"])
    op.create_index(
        "ix_person_affiliations_organization_id", "person_affiliations", ["organization_id"]
    )
    op.create_index("ix_person_affiliations_jurisdiction", "person_affiliations", ["jurisdiction"])
    op.create_index(
        "uq_person_affiliations_natural",
        "person_affiliations",
        [
            "person_id",
            "organization_id",
            "rel_type",
            sa.text("coalesce(role_title, '')"),
            sa.text("coalesce(valid_from, '0001-01-01'::date)"),
        ],
        unique=True,
    )

    op.create_table(
        "testimony_appearances",
        _id(),
        sa.Column("person_id", UUID, sa.ForeignKey("people.id", ondelete="RESTRICT")),
        sa.Column("unresolved_name", sa.String(256)),
        sa.Column("hearing_id", UUID, nullable=False),
        sa.Column(
            "scheduled_meeting_id",
            UUID,
            sa.ForeignKey("scheduled_meetings.id", ondelete="SET NULL"),
        ),
        sa.Column("bill_id", UUID, sa.ForeignKey("bills.id", ondelete="SET NULL")),
        sa.Column(
            "representing_org_id", UUID, sa.ForeignKey("organizations.id", ondelete="SET NULL")
        ),
        sa.Column("stated_capacity", sa.Text()),
        sa.Column("position", sa.String(16), nullable=False, server_default="unknown"),
        sa.Column("first_seg_idx", sa.Integer()),
        sa.Column("start_ms", sa.BigInteger()),
        sa.Column("end_ms", sa.BigInteger()),
        sa.Column("attribution_status", sa.String(16), nullable=False, server_default="inferred"),
        sa.Column("receipts", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        _ts("created_at"),
        sa.CheckConstraint(
            "person_id IS NOT NULL OR unresolved_name IS NOT NULL",
            name="ck_testimony_appearances_who",
        ),
        sa.CheckConstraint(
            "position IN ('for','against','neutral','informational','unknown')",
            name="ck_testimony_appearances_position",
        ),
        sa.CheckConstraint(
            "attribution_status IN ('confirmed','self_identified','inferred')",
            name="ck_testimony_appearances_attribution",
        ),
    )
    for col in (
        "person_id",
        "hearing_id",
        "scheduled_meeting_id",
        "bill_id",
        "representing_org_id",
    ):
        op.create_index(f"ix_testimony_appearances_{col}", "testimony_appearances", [col])
    op.create_index(
        "uq_testimony_appearances_seg",
        "testimony_appearances",
        ["hearing_id", "first_seg_idx"],
        unique=True,
        postgresql_where=sa.text("first_seg_idx IS NOT NULL"),
    )

    op.create_table(
        "person_evidence",
        _id(),
        sa.Column(
            "person_id", UUID, sa.ForeignKey("people.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("claim_kind", sa.String(16), nullable=False),
        sa.Column("claim_value", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("source_type", sa.String(64), nullable=False),
        sa.Column("source_url", sa.Text()),
        sa.Column("source_date", sa.Date()),
        _ts("retrieved_at"),
        sa.Column("excerpt", sa.Text()),
        sa.Column("verification_state", sa.String(16), nullable=False, server_default="inferred"),
        sa.Column(
            "superseded_by_id", UUID, sa.ForeignKey("person_evidence.id", ondelete="SET NULL")
        ),
        _ts("created_at"),
        sa.CheckConstraint(
            "claim_kind IN ('identity','affiliation','spelling','role','appearance')",
            name="ck_person_evidence_claim_kind",
        ),
        sa.CheckConstraint(
            "verification_state IN ('verified','inferred','superseded')",
            name="ck_person_evidence_state",
        ),
    )
    op.create_index("ix_person_evidence_person_id", "person_evidence", ["person_id"])


def downgrade() -> None:
    op.drop_table("person_evidence")
    op.drop_table("testimony_appearances")
    op.drop_table("person_affiliations")
    op.drop_table("organizations")
    op.drop_table("person_aliases")
    op.drop_table("people")
