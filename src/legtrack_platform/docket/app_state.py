"""App product state for The Docket: push devices, what they follow, alerts sent.

None of this is legislative fact. It lives in its own Postgres schema,
``docket_app``, so the boundary with the substrate's public tables stays
visible. There are no accounts: a device is an Expo push token plus its
follows and alert preferences.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from ..models import _created_at, _updated_at, _uuid_pk

SCHEMA = "docket_app"


class AppDevice(Base):
    __tablename__ = "devices"
    __table_args__ = ({"schema": SCHEMA},)

    id: Mapped[uuid.UUID] = _uuid_pk()
    expo_token: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    platform: Mapped[str | None] = mapped_column(String(16), nullable=True)
    zip: Mapped[str | None] = mapped_column(String(5), nullable=True)
    # {tonight: bool, decided: bool, big_items: bool, big_item_min_cents: int | None}
    prefs: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # Set when Expo reports the token is no longer registered.
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    disabled_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()
    # Last app check-in (any device call). Drives the 180-day expiry in alerts.
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AppFollow(Base):
    __tablename__ = "follows"
    __table_args__ = ({"schema": SCHEMA},)

    device_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(f"{SCHEMA}.devices.id", ondelete="CASCADE"), primary_key=True
    )
    # item | body
    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    target_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = _created_at()


class AppSentAlert(Base):
    __tablename__ = "sent_alerts"
    __table_args__ = (
        UniqueConstraint("device_id", "alert_key", name="uq_docket_app_sent_device_key"),
        {"schema": SCHEMA},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    device_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(f"{SCHEMA}.devices.id", ondelete="CASCADE"), nullable=False
    )
    # "tonight:<item>:<date>", "decided:<item>", "big:<item>",
    # "tonight-body:<meeting>:<date>", "decided-meeting:<meeting>"
    alert_key: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    item_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    # queued: claimed, push not yet accepted. ok: Expo accepted it (ticket_id
    # set), receipt not read yet. delivered / failed: what the receipt said.
    # unconfirmed: no receipt within a day. error: Expo refused the ticket.
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    ticket_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()
