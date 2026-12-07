"""Reviewer link tokens: stored hashed (and sealed), never as plain text.

review_recipients.token held each reviewer's link token as plain text. This
adds `token_hash` (SHA-256, unique, what a link is looked up by) and
`token_sealed` (the token under AES-256-GCM with a key derived from
EMAIL_LINK_SECRET; see legtrack_platform/review_tokens.py), fills both for
every existing row, then drops `token`.

Links already sent keep working: the page looks them up by the hash of the
token in the URL. When EMAIL_LINK_SECRET is unset where this runs, existing
rows get no sealed copy, so their senders can no longer copy those links
again; the links themselves still open.

Downgrade restores `token` from the sealed copies it can open; rows without
one get a fresh random token (those links stop working).
"""

import secrets

import sqlalchemy as sa

from alembic import op

revision = "20261116_review_token_hash"
down_revision = "20261116_org_audit_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    from legtrack_platform.review_tokens import seal, token_hash

    op.add_column("review_recipients", sa.Column("token_hash", sa.Text(), nullable=True))
    op.add_column("review_recipients", sa.Column("token_sealed", sa.Text(), nullable=True))
    conn = op.get_bind()
    rows = conn.execute(sa.text("SELECT id, token FROM review_recipients")).all()
    for rid, token in rows:
        conn.execute(
            sa.text("UPDATE review_recipients SET token_hash = :h, token_sealed = :s WHERE id = :id"),
            {"h": token_hash(token), "s": seal(token), "id": rid},
        )
    op.alter_column("review_recipients", "token_hash", nullable=False)
    op.create_unique_constraint("uq_review_recipients_token_hash", "review_recipients", ["token_hash"])
    op.drop_column("review_recipients", "token")


def downgrade() -> None:
    from legtrack_platform.review_tokens import unseal

    op.add_column("review_recipients", sa.Column("token", sa.Text(), nullable=True))
    conn = op.get_bind()
    rows = conn.execute(sa.text("SELECT id, token_sealed FROM review_recipients")).all()
    for rid, sealed in rows:
        conn.execute(
            sa.text("UPDATE review_recipients SET token = :t WHERE id = :id"),
            {"t": unseal(sealed) or secrets.token_urlsafe(24), "id": rid},
        )
    op.alter_column("review_recipients", "token", nullable=False)
    op.create_unique_constraint("review_recipients_token_key", "review_recipients", ["token"])
    op.drop_constraint("uq_review_recipients_token_hash", "review_recipients", type_="unique")
    op.drop_column("review_recipients", "token_sealed")
    op.drop_column("review_recipients", "token_hash")
