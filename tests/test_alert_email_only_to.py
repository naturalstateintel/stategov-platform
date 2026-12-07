"""Unit tests for ALERT_EMAIL_ONLY_TO recipient allowlist gate."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from legtrack_platform.workers import notifier


def test_alert_email_allowed_unset_allows_everyone():
    settings = SimpleNamespace(alert_email_only_to="")
    assert notifier._alert_email_allowed(settings, "anyone@asu.edu") is True


def test_alert_email_allowed_restricts_case_insensitively():
    settings = SimpleNamespace(
        alert_email_only_to=" Admin@example.org , ops@example.org "
    )
    assert notifier._alert_email_allowed(settings, "admin@example.org") is True
    assert notifier._alert_email_allowed(settings, "OPS@EXAMPLE.ORG") is True
    assert notifier._alert_email_allowed(settings, "user@astate.edu") is False


@pytest.mark.asyncio
async def test_send_alert_email_blocks_non_allowlisted_before_resend(monkeypatch):
    resend = AsyncMock(return_value=True)
    monkeypatch.setattr(notifier, "_send_via_resend", resend)
    monkeypatch.setattr(notifier, "_unsubscribe_headers", lambda _to: {})
    settings = SimpleNamespace(
        alert_email_only_to="admin@example.org",
        resend_api_key="test-key",
        resend_from_email="noreply@stateleg.com",
    )

    blocked = await notifier._send_alert_email(
        settings, "user@astate.edu", "subj", "<p>hi</p>", "hi"
    )
    assert blocked is False
    assert resend.await_count == 0

    allowed = await notifier._send_alert_email(
        settings, "admin@example.org", "subj", "<p>hi</p>", "hi"
    )
    assert allowed is True
    assert resend.await_count == 1
