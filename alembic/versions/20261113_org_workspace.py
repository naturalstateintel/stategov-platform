"""The organization workspace: everything an organization saves in StateGov.

One owner key per workspace, the same `tenant_key` the follows tables use:

- `org:<clerk org id>` for an organization. Every member reads it; the
  member's organization role (api/org_workspace.py) decides who writes.
- `user:<clerk user id>` for a signed-in person with no organization. Only
  that person reads or writes it.

Tables (all keyed by `tenant_key`, all purged with the owner):

- `org_bill_records`        the organization's position, status and review on one bill
- `org_bill_notes`          notes on a bill, personal (author only) or organization (every member)
- `org_saved_reports`       saved reports, with their notes and setup
- `org_branding`            report branding and logo (one row per workspace)
- `org_feedback_requests`   expert feedback requests (the links themselves are `review_requests`)
- `org_experts`             the saved list of people the organization asks
- `org_feedback_positions`  the position written from the answers, one per bill
- `org_alert_routing`       per watch list: the list's amendment alert level and the people added to it
- `org_alert_levels`        per watch list and person: that person's own level
- `org_profiles`            the organization's name as Clerk last said it
- `org_moves`               a log of each one-time move of a person's device or account data into the workspace

`tenant_watch_groups.created_by` records who made a watch list, so an editor
can delete only the lists they made (an admin can delete any).

Every row a person edits carries `revision`. A write that names the revision
it read is refused with 409 when the row moved since.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261113_org_workspace"
down_revision = "20261111_cc_review_requests"
branch_labels = None
depends_on = None


def _stamps() -> list[sa.Column]:
    return [
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_by", sa.Text(), nullable=True),
        sa.Column("updated_by", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    ]


def _doc() -> sa.Column:
    return sa.Column(
        "doc", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
    )


def upgrade() -> None:
    op.create_table(
        "org_bill_records",
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("bill_ref", sa.Text(), nullable=False),
        sa.Column("position", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=True),
        sa.Column(
            "review", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        *_stamps(),
        sa.PrimaryKeyConstraint("tenant_key", "bill_ref"),
        sa.CheckConstraint(
            "position IS NULL OR position IN ('support','oppose','neutral','refer','monitor','amend')",
            name="ck_obr_position",
        ),
        sa.CheckConstraint(
            "status IS NULL OR status IN ('new','reviewing','tracking','not_relevant')",
            name="ck_obr_status",
        ),
    )
    op.create_table(
        "org_bill_notes",
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("note_id", sa.Text(), nullable=False),
        sa.Column("bill_ref", sa.Text(), nullable=False),
        sa.Column("author_id", sa.Text(), nullable=False),
        sa.Column("author_name", sa.Text(), nullable=True),
        sa.Column("visibility", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        *_stamps(),
        sa.PrimaryKeyConstraint("tenant_key", "note_id"),
        sa.CheckConstraint("visibility IN ('personal','organization')", name="ck_obn_visibility"),
    )
    op.create_index("ix_org_bill_notes_bill", "org_bill_notes", ["tenant_key", "bill_ref"])
    op.create_table(
        "org_saved_reports",
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("report_id", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=True),
        _doc(),
        *_stamps(),
        sa.PrimaryKeyConstraint("tenant_key", "report_id"),
    )
    op.create_table(
        "org_branding",
        sa.Column("tenant_key", sa.Text(), primary_key=True),
        _doc(),
        *_stamps(),
    )
    op.create_table(
        "org_feedback_requests",
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("bill_ref", sa.Text(), nullable=True),
        sa.Column("review_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("closed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        _doc(),
        *_stamps(),
        sa.PrimaryKeyConstraint("tenant_key", "request_id"),
    )
    op.create_table(
        "org_experts",
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("expert_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("email", sa.Text(), nullable=True),
        sa.Column("role_label", sa.Text(), nullable=True),
        _doc(),
        *_stamps(),
        sa.PrimaryKeyConstraint("tenant_key", "expert_id"),
    )
    op.create_table(
        "org_feedback_positions",
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("bill_ref", sa.Text(), nullable=False),
        _doc(),
        *_stamps(),
        sa.PrimaryKeyConstraint("tenant_key", "bill_ref"),
    )
    op.create_table(
        "org_alert_routing",
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("list_id", sa.Text(), nullable=False),
        sa.Column("default_level", sa.Text(), nullable=False, server_default="digest"),
        sa.Column(
            "added", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        *_stamps(),
        sa.PrimaryKeyConstraint("tenant_key", "list_id"),
        sa.CheckConstraint("default_level IN ('now','digest','app')", name="ck_oar_level"),
        sa.CheckConstraint("jsonb_typeof(added) = 'array'", name="ck_oar_added_array"),
    )
    op.create_table(
        "org_alert_levels",
        sa.Column("tenant_key", sa.Text(), nullable=False),
        sa.Column("list_id", sa.Text(), nullable=False),
        sa.Column("person_key", sa.Text(), nullable=False),
        sa.Column("level", sa.Text(), nullable=False),
        sa.Column("updated_by", sa.Text(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("tenant_key", "list_id", "person_key"),
        sa.CheckConstraint("level IN ('now','digest','app','off')", name="ck_oal_level"),
    )
    op.create_table(
        "org_profiles",
        sa.Column("tenant_key", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_table(
        "org_moves",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("tenant_key", sa.Text(), nullable=False, index=True),
        sa.Column("clerk_user_id", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column(
            "counts", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.add_column("tenant_watch_groups", sa.Column("created_by", sa.Text(), nullable=True))
    op.create_index("ix_review_requests_tenant", "review_requests", ["sender_tenant_key"])


def downgrade() -> None:
    op.drop_index("ix_review_requests_tenant", table_name="review_requests")
    op.drop_column("tenant_watch_groups", "created_by")
    for t in (
        "org_moves",
        "org_profiles",
        "org_alert_levels",
        "org_alert_routing",
        "org_feedback_positions",
        "org_experts",
        "org_feedback_requests",
        "org_branding",
        "org_saved_reports",
        "org_bill_notes",
        "org_bill_records",
    ):
        op.drop_table(t)
