"""EMAIL_LINK_SECRET rotation grace (SG-36).

After a rotation, unsubscribe links in old emails must keep working until a
fixed cutoff, and nothing else may accept the old secret. No DB and no app.
"""

from datetime import date

import pytest

from legtrack_platform import review_tokens
from legtrack_platform.config import get_settings
from legtrack_platform.email_links import (
    PURPOSE_CONFIRM,
    PURPOSE_PREFERENCES,
    PURPOSE_UNSUBSCRIBE,
    previous_secret,
    sign_email_token,
    verify_email_token,
)

NEW = "new-link-secret"
OLD = "old-link-secret"
ADDR = "lobbyist@firm.com"


@pytest.fixture
def rotated(monkeypatch):
    def _set(previous: str = OLD, until: str = "2099-12-31") -> None:
        monkeypatch.setenv("EMAIL_LINK_SECRET", NEW)
        monkeypatch.setenv("EMAIL_LINK_SECRET_PREVIOUS", previous)
        monkeypatch.setenv("EMAIL_LINK_SECRET_PREVIOUS_UNTIL", until)
        get_settings.cache_clear()

    yield _set
    get_settings.cache_clear()


def test_old_unsubscribe_link_works_inside_the_window(rotated):
    rotated()
    old_token = sign_email_token(ADDR, PURPOSE_UNSUBSCRIBE, secret=OLD)
    assert verify_email_token(old_token, PURPOSE_UNSUBSCRIBE) == ADDR


def test_new_links_use_only_the_new_secret(rotated):
    rotated()
    token = sign_email_token(ADDR, PURPOSE_UNSUBSCRIBE)
    assert token == sign_email_token(ADDR, PURPOSE_UNSUBSCRIBE, secret=NEW)
    assert verify_email_token(token, PURPOSE_UNSUBSCRIBE) == ADDR


@pytest.mark.parametrize("purpose", [PURPOSE_PREFERENCES, PURPOSE_CONFIRM])
def test_old_secret_never_opens_preferences_or_confirm(rotated, purpose):
    rotated()
    old_token = sign_email_token(ADDR, purpose, secret=OLD)
    assert verify_email_token(old_token, purpose) is None


def test_window_closes_after_the_cutoff(rotated):
    rotated(until="2000-01-01")
    old_token = sign_email_token(ADDR, PURPOSE_UNSUBSCRIBE, secret=OLD)
    assert verify_email_token(old_token, PURPOSE_UNSUBSCRIBE) is None


@pytest.mark.parametrize("until", ["", "soon", "2026-13-01", "20991231", "2099-W52-5"])
def test_missing_or_bad_cutoff_closes_the_window(rotated, until):
    rotated(until=until)
    assert previous_secret() == ""
    old_token = sign_email_token(ADDR, PURPOSE_UNSUBSCRIBE, secret=OLD)
    assert verify_email_token(old_token, PURPOSE_UNSUBSCRIBE) is None


def test_cutoff_day_is_inclusive(rotated):
    rotated(until="2027-01-22")
    assert previous_secret(today=date(2027, 1, 22)) == OLD
    assert previous_secret(today=date(2027, 1, 23)) == ""


def test_explicit_secret_ignores_the_window(rotated):
    rotated()
    old_token = sign_email_token(ADDR, PURPOSE_UNSUBSCRIBE, secret=OLD)
    assert verify_email_token(old_token, PURPOSE_UNSUBSCRIBE, secret=NEW) is None


def test_forged_token_still_fails_with_both_secrets_set(rotated):
    rotated()
    forged = sign_email_token(ADDR, PURPOSE_UNSUBSCRIBE, secret="attacker")
    assert verify_email_token(forged, PURPOSE_UNSUBSCRIBE) is None


def test_review_link_sealed_before_rotation_still_unseals(rotated):
    rotated()
    sealed = review_tokens.seal("review-token", secret=OLD)
    assert review_tokens.unseal(sealed) == "review-token"
    rotated(until="2000-01-01")
    assert review_tokens.unseal(sealed) is None
