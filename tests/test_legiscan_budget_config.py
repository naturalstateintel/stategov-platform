"""The configured entitlement controls the existing monitor, not API access."""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from legtrack_platform.config import Settings
from legtrack_platform.workers import legiscan_usage as usage


def test_public_tier_is_only_the_conservative_default():
    settings = Settings(_env_file=None)
    assert settings.legiscan_monthly_quota == 10_000
    assert settings.legiscan_budget_alarm_percent == 80


@pytest.mark.parametrize(
    ("quota", "percent", "before", "threshold"),
    [(10_000, 80, 7_999, 8_000), (30_000, 80, 23_999, 24_000), (7, 50, 3, 4)],
)
async def test_alarm_crosses_configured_boundary_once(monkeypatch, quota, percent, before, threshold):
    monkeypatch.setattr(
        usage,
        "get_settings",
        lambda: SimpleNamespace(
            legiscan_monthly_quota=quota, legiscan_budget_alarm_percent=percent
        ),
    )
    total = 0
    alarms = []

    async def flush(_db, n):
        nonlocal total
        total += n
        return total

    async def alarm(value):
        alarms.append(value)

    monkeypatch.setattr(usage, "_flush", flush)
    monkeypatch.setattr(usage, "_send_alarm_email", alarm)
    monkeypatch.setattr(usage, "_pending_calls", 0)
    usage.count_call(before)
    assert await usage.drain_usage(object()) == before
    assert not alarms
    usage.count_call(1)
    assert await usage.drain_usage(object()) == threshold
    assert alarms == [threshold]
    usage.count_call(1)
    await usage.drain_usage(object())
    assert alarms == [threshold]


async def test_alarm_copy_uses_configured_quota_and_discloses_limitations(monkeypatch):
    sent = {}

    async def send(_key, _from, _name, _to, subject, html, text):
        sent.update(subject=subject, html=html, text=text)
        return True

    monkeypatch.setattr(usage, "_send_via_resend", send)
    monkeypatch.setattr(
        usage,
        "get_settings",
        lambda: SimpleNamespace(
            legiscan_monthly_quota=7_000,
            legiscan_budget_alarm_percent=75,
            resend_api_key="fake-test-key",
            resend_from_email="test@example.com",
            resend_from_name="Test",
            ops_alert_email="test@example.com",
        ),
    )
    await usage._send_alarm_email(5_250)
    assert "5,250/7,000" in sent["subject"]
    assert ">=75%" in sent["text"]
    assert "not a verified account entitlement" in sent["text"]
    assert "hard request limit" in sent["text"]
    assert "vault" not in sent["text"]


@pytest.mark.parametrize(
    "values",
    [
        {"legiscan_monthly_quota": 0},
        {"legiscan_monthly_quota": -1},
        {"legiscan_budget_alarm_percent": 0},
        {"legiscan_budget_alarm_percent": 101},
    ],
)
def test_invalid_quota_configuration_is_rejected(values):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **values)
