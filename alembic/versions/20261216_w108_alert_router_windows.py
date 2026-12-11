"""Alert router ownership windows (wave 108, the ALERT_ROUTER_ENABLED cutover).

One row per period in which the unified notification router, not the legacy
notifier, delivers alert events. The row is the cutover watermark: an event
created inside a window is the router's, an event created outside every window
is the legacy notifier's, and both read the same rows
(workers/alert_router_cutover.py). It lives in the database because the legacy
notifier runs in more than one service (the ArkLeg ingester and the vote
ingester), and an environment variable on one of them says nothing to the
other.

Additive: one new table, empty until the flag is first turned on. At most one
window is open (`ended_at IS NULL`) at a time.

Revision ID: 20261216_w108_router_windows
Revises: 20261216_data_loss_guardrails
Create Date: 2026-12-16
"""

from __future__ import annotations

from alembic import op

revision = "20261216_w108_router_windows"
down_revision = "20261216_data_loss_guardrails"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.execute(
        """
        CREATE TABLE alert_router_windows (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            started_at TIMESTAMPTZ NOT NULL,
            ended_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT ck_alert_router_windows_order
                CHECK (ended_at IS NULL OR ended_at >= started_at)
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_alert_router_windows_open "
        "ON alert_router_windows ((true)) WHERE ended_at IS NULL"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.execute("DROP TABLE IF EXISTS alert_router_windows")
