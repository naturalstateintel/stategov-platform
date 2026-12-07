"""Default new user accounts to email_enabled=true with Daily Brief cadences.

Revision ID: 20261207_user_email_daily_brief
Revises: 20261207_self_serve_onboarding
Create Date: 2026-12-07
"""

from __future__ import annotations

import json

import sqlalchemy as sa

from alembic import op

revision = "20261207_user_email_daily_brief"
down_revision = "20261207_self_serve_onboarding"
branch_labels = None
depends_on = None

_DAILY_BRIEF_CADENCES: dict[str, str] = {
    "agenda_amendment": "daily",
    "agenda_changed": "daily",
    "agenda_published": "daily",
    "agenda_revised": "daily",
    "amendment_filed": "daily",
    "document_added": "off",
    "document_removed": "off",
    "document_revised": "off",
    "fiscal_impact_posted": "off",
    "hearing_scheduled": "immediate",
    "important_action": "daily",
    "recommended_for_study": "daily",
    "status_changed": "daily",
    "topic_match": "daily",
    "vote_recorded": "daily",
}

_ALL_IMMEDIATE_CADENCES: dict[str, str] = {
    k: "immediate" for k in _DAILY_BRIEF_CADENCES
}


def _jsonb_default(mapping: dict[str, str]) -> sa.TextClause:
    payload = json.dumps(mapping, sort_keys=True)
    return sa.text(f"'{payload}'::jsonb")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.alter_column(
        "users",
        "email_enabled",
        server_default=sa.text("true"),
    )
    op.alter_column(
        "users",
        "email_event_cadences",
        server_default=_jsonb_default(_DAILY_BRIEF_CADENCES),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '15s'")
    op.alter_column(
        "users",
        "email_enabled",
        server_default=sa.text("false"),
    )
    op.alter_column(
        "users",
        "email_event_cadences",
        server_default=_jsonb_default(_ALL_IMMEDIATE_CADENCES),
    )
