"""Organization bill priority and the evening digest preferences.

`org_bill_records.priority`: the organization's own priority on a bill, set
next to position and status (api/org_workspace.py). One of 'top', 'high',
'watch', or NULL for unset. Reports and the weekly report email order by it,
top first and unset last.

`org_digest_prefs`: one row per reader per workspace for the evening digest
(org_mail). `tenant_key` is the workspace owner (`org:<clerk org id>`, or
`user:<clerk user id>` for a personal account, whose `clerk_user_id` is then
the same person). `enabled` is off by default, so a reader with no row, or a
row never switched on, gets no digest. `hour` is the Central hour (15 to 22)
at or after which that day's digest may go out. The digest is sent at most
once per reader per Central day: its `org_mail_sends.dedupe_key` names the
owner, the reader and the Central date, so no send state lives here.

Rows go with the owner (account_purge.WORKSPACE_TABLES), with the person
(purge_clerk_user) and with a member who leaves (remove_org_member).
"""

from alembic import op

revision = "20261130_org_priority_digest"
down_revision = "20261124_arkleg_versions_shadow"
branch_labels = None
depends_on = None


# org_bill_records is read by the live API. ALTER TABLE needs ACCESS
# EXCLUSIVE; behind a long read it would queue and block every later reader.
# Give up after a few seconds instead (the deploy fails and can be retried).
LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"

# upgrade() commits its schema work before VALIDATE, and Alembic stamps the
# revision only after VALIDATE. If the deploy dies in between, the next one
# reruns upgrade() on a database that already has everything, so every step
# here must be safe to repeat.
ADD_PRIORITY_CHECK = """
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conname = 'ck_obr_priority'
      AND conrelid = 'org_bill_records'::regclass
  ) THEN
    ALTER TABLE org_bill_records ADD CONSTRAINT ck_obr_priority
      CHECK (priority IS NULL OR priority IN ('top','high','watch')) NOT VALID;
  END IF;
END
$$
"""

CREATE_DIGEST_PREFS = """
CREATE TABLE IF NOT EXISTS org_digest_prefs (
  tenant_key text NOT NULL,
  clerk_user_id text NOT NULL,
  enabled boolean NOT NULL DEFAULT false,
  hour smallint NOT NULL DEFAULT 18,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_org_digest_prefs PRIMARY KEY (tenant_key, clerk_user_id),
  CONSTRAINT ck_org_digest_prefs_hour CHECK (hour BETWEEN 15 AND 22),
  CONSTRAINT ck_org_digest_prefs_tenant_key
    CHECK (tenant_key LIKE 'org:%' OR tenant_key LIKE 'user:%')
)
"""


def upgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    # A nullable column with no default is a metadata-only change.
    op.execute("ALTER TABLE org_bill_records ADD COLUMN IF NOT EXISTS priority text")
    # NOT VALID: no table scan under the exclusive lock. New rows are checked
    # from here on; the existing rows are validated at the end of upgrade().
    op.execute(ADD_PRIORITY_CHECK)

    op.execute(CREATE_DIGEST_PREFS)
    # The digest pass reads only readers who switched it on.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_org_digest_prefs_enabled "
        "ON org_digest_prefs (tenant_key) WHERE enabled"
    )
    # A person's rows across every workspace, for purge_clerk_user.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_org_digest_prefs_user ON org_digest_prefs (clerk_user_id)"
    )

    # A separate transaction (the work above commits first): VALIDATE takes
    # only SHARE UPDATE EXCLUSIVE, so reads and writes go on during its scan.
    # It still waits behind an ACCESS EXCLUSIVE holder, so it gets the same
    # lock timeout. SET LOCAL would not outlive this one statement here, so
    # set it for the session and put it back after.
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        try:
            op.execute("ALTER TABLE org_bill_records VALIDATE CONSTRAINT ck_obr_priority")
        finally:
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.drop_index("ix_org_digest_prefs_user", table_name="org_digest_prefs")
    op.drop_index("ix_org_digest_prefs_enabled", table_name="org_digest_prefs")
    op.drop_table("org_digest_prefs")
    op.drop_constraint("ck_obr_priority", "org_bill_records", type_="check")
    op.drop_column("org_bill_records", "priority")
