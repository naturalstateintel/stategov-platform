"""Client reports shared by an organization, and its Word template.

An organization (a Clerk org, stored as tenant_key `org:<clerk org id>`, the
same owner key the follows use) keeps the reports its people draft, edit and
approve, so everyone on staff sees one history instead of each browser keeping
its own copy. It can also upload one Word file (.docx) whose page setup,
letterhead, headers and footers every exported report uses.

Three new tables, nothing existing is altered:

- org_report_templates   one row per organization: the uploaded .docx and its name.
- org_reports            one row per report: what it covers, its sections as text,
                         the revision counter and who approved it and when.
- org_report_revisions   every saved version of a report (drafted, edited,
                         approved, reopened), so the history shows who changed what.

None of this is a legislative fact. `organization.deleted` purges an
organization's rows (account_purge._purge_owner).
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261113_org_client_reports"
down_revision = "20261113_org_workspace"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "org_report_templates",
        sa.Column("tenant_key", sa.Text(), primary_key=True),
        # What the organization calls it, shown in the app.
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("docx", sa.LargeBinary(), nullable=False),
        sa.Column("uploaded_by", sa.Text(), nullable=False),
        sa.Column(
            "uploaded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("tenant_key LIKE 'org:%'", name="ck_org_report_templates_org"),
    )

    op.create_table(
        "org_reports",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_key", sa.Text(), nullable=False),
        # What the report covers, as the app names it: a client, a watch list,
        # or every list. Free text ids from the app; never joined to anything.
        sa.Column("scope_key", sa.Text(), nullable=False),
        sa.Column("scope_label", sa.Text(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=True),
        sa.Column("period_end", sa.Date(), nullable=True),
        # [{"heading": str, "text": str}], the report as text.
        sa.Column("sections", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="draft"),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("created_by_name", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("updated_by", sa.Text(), nullable=False),
        sa.Column("updated_by_name", sa.Text(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("approved_by", sa.Text(), nullable=True),
        sa.Column("approved_by_name", sa.Text(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("tenant_key LIKE 'org:%'", name="ck_org_reports_org"),
        sa.CheckConstraint(
            "status IN ('draft', 'edited', 'approved')", name="ck_org_reports_status"
        ),
        sa.CheckConstraint("jsonb_typeof(sections) = 'array'", name="ck_org_reports_sections"),
        sa.CheckConstraint(
            "(status = 'approved') = (approved_at IS NOT NULL)", name="ck_org_reports_approved"
        ),
    )
    op.create_index(
        "ix_org_reports_owner_scope_created",
        "org_reports",
        ["tenant_key", "scope_key", sa.text("created_at DESC")],
    )

    op.create_table(
        "org_report_revisions",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "report_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("org_reports.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("sections", postgresql.JSONB(), nullable=False),
        sa.Column("by_user", sa.Text(), nullable=False),
        sa.Column("by_name", sa.Text(), nullable=True),
        sa.Column(
            "at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.UniqueConstraint("report_id", "revision", name="uq_org_report_revisions_rev"),
        sa.CheckConstraint(
            "action IN ('drafted', 'edited', 'approved', 'reopened')",
            name="ck_org_report_revisions_action",
        ),
    )


def downgrade() -> None:
    op.drop_table("org_report_revisions")
    op.drop_index("ix_org_reports_owner_scope_created", table_name="org_reports")
    op.drop_table("org_reports")
    op.drop_table("org_report_templates")
