"""Live alerts on by default, and live pings for watch-list topics.

Additive: no row is rewritten or removed on upgrade.

- `hearing_coverage_prefs.topic_alerts_enabled` (default true): the person
  wants a live ping when a committee talks about a watch list's goals.
- `hearing_coverage_prefs.auto_cover_tracked` now defaults to true for new
  rows. Rows that exist keep the value they have.
- `hearing_live_pings.ping_kind`: 'bill_mention' (every row so far) or
  'topic_match'. A topic ping names the watch list (`watchlist_id`,
  `watchlist_name`), what matched (`matched_topic`) and why (`match_reason`),
  and carries no bill, so `bill_key` becomes nullable. `session_code` is the
  session its text was checked against for hidden bills, so the same check
  can be made again when the ping is read.
- One bill ping per bill per hearing per person, as before, now as a partial
  unique index (the old constraint covered every row). One topic ping per
  watch list per hearing per person.
- `source` also allows 'transcript_window', the source of a topic ping.

Downgrade removes topic pings: the older table cannot hold a ping with no bill.

Revision ID: 20261213_w106p_live_topic_alerts
Revises: 20261212_w106n_hearing_coverage
Create Date: 2026-12-13
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261213_w106p_live_topic_alerts"
down_revision = "20261212_w106n_hearing_coverage"
branch_labels = None
depends_on = None

_KIND_CHECK = (
    "(ping_kind = 'bill_mention' AND bill_key IS NOT NULL) "
    "OR (ping_kind = 'topic_match' AND watchlist_id IS NOT NULL)"
)
_PING_KEY = ["tenant_key", "user_id", "hearing_key"]
_TOPIC_COLUMNS = ("watchlist_id", "watchlist_name", "matched_topic", "match_reason", "session_code")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")

    op.add_column(
        "hearing_coverage_prefs",
        sa.Column("topic_alerts_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.alter_column("hearing_coverage_prefs", "auto_cover_tracked", server_default=sa.true())

    op.add_column(
        "hearing_live_pings",
        sa.Column("ping_kind", sa.Text(), nullable=False, server_default=sa.text("'bill_mention'")),
    )
    for name in _TOPIC_COLUMNS:
        op.add_column("hearing_live_pings", sa.Column(name, sa.Text(), nullable=True))
    op.alter_column("hearing_live_pings", "bill_key", existing_type=sa.Text(), nullable=True)
    op.create_check_constraint("ck_hearing_live_pings_kind", "hearing_live_pings", _KIND_CHECK)

    op.drop_constraint("ck_hearing_live_pings_source", "hearing_live_pings", type_="check")
    op.create_check_constraint(
        "ck_hearing_live_pings_source",
        "hearing_live_pings",
        "source IN ('agenda_item', 'transcript', 'transcript_window')",
    )

    op.drop_constraint("uq_hearing_live_pings_once", "hearing_live_pings", type_="unique")
    op.create_index(
        "uq_hearing_live_pings_bill",
        "hearing_live_pings",
        [*_PING_KEY, "bill_key"],
        unique=True,
        postgresql_where=sa.text("ping_kind = 'bill_mention'"),
    )
    op.create_index(
        "uq_hearing_live_pings_topic",
        "hearing_live_pings",
        [*_PING_KEY, "watchlist_id"],
        unique=True,
        postgresql_where=sa.text("ping_kind = 'topic_match'"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")

    op.execute("DELETE FROM hearing_live_pings WHERE ping_kind <> 'bill_mention'")
    op.drop_index("uq_hearing_live_pings_topic", table_name="hearing_live_pings")
    op.drop_index("uq_hearing_live_pings_bill", table_name="hearing_live_pings")
    op.create_unique_constraint(
        "uq_hearing_live_pings_once", "hearing_live_pings", [*_PING_KEY, "bill_key"]
    )

    op.drop_constraint("ck_hearing_live_pings_source", "hearing_live_pings", type_="check")
    op.create_check_constraint(
        "ck_hearing_live_pings_source",
        "hearing_live_pings",
        "source IN ('agenda_item', 'transcript')",
    )

    op.drop_constraint("ck_hearing_live_pings_kind", "hearing_live_pings", type_="check")
    op.alter_column("hearing_live_pings", "bill_key", existing_type=sa.Text(), nullable=False)
    for name in (*reversed(_TOPIC_COLUMNS), "ping_kind"):
        op.drop_column("hearing_live_pings", name)

    op.alter_column("hearing_coverage_prefs", "auto_cover_tracked", server_default=sa.false())
    op.drop_column("hearing_coverage_prefs", "topic_alerts_enabled")
