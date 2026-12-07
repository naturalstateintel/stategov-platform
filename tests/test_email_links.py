"""The signed-link security boundary.

Everything else in this story trusts `verify_email_token` to answer one
question correctly: does the holder of this string have the right to act on
this address, for this purpose? If it ever says yes when it should say no, an
attacker can unsubscribe any subscriber they can guess the address of, or read
and rewrite that person's preferences. So the failure cases below matter more
than the happy path.

No DB and no app: pure token arithmetic.
"""

import pytest

from legtrack_platform.email_links import (
    PURPOSE_PREFERENCES,
    PURPOSE_UNSUBSCRIBE,
    normalize_email,
    preferences_url,
    sign_email_token,
    unsubscribe_url,
    verify_email_token,
)

KEY = "unit-test-key"
OTHER_KEY = "a-different-key"
ADDR = "lobbyist@firm.com"


def test_round_trip_returns_the_address():
    token = sign_email_token(ADDR, PURPOSE_UNSUBSCRIBE, secret=KEY)
    assert verify_email_token(token, PURPOSE_UNSUBSCRIBE, secret=KEY) == ADDR


def test_address_is_normalized_on_both_sides():
    """A token minted for a mixed-case, padded address verifies to the same
    canonical form the suppression table is keyed on. Otherwise an unsubscribe
    could write a row nothing at send time ever matches."""
    token = sign_email_token("  Lobbyist@Firm.COM ", PURPOSE_UNSUBSCRIBE, secret=KEY)
    assert verify_email_token(token, PURPOSE_UNSUBSCRIBE, secret=KEY) == ADDR
    assert normalize_email("  Lobbyist@Firm.COM ") == ADDR


def test_purpose_mismatch_is_rejected():
    """An unsubscribe token must not act as a preferences token.

    This is the one that matters operationally: the unsubscribe URL rides in a
    `List-Unsubscribe` header that mail providers POST unattended, so it is the
    token most likely to be seen by something that is not the recipient. It
    must not also grant read or write access to that person's settings.
    """
    token = sign_email_token(ADDR, PURPOSE_UNSUBSCRIBE, secret=KEY)
    assert verify_email_token(token, PURPOSE_PREFERENCES, secret=KEY) is None
    other = sign_email_token(ADDR, PURPOSE_PREFERENCES, secret=KEY)
    assert verify_email_token(other, PURPOSE_UNSUBSCRIBE, secret=KEY) is None


def test_tampered_payload_is_rejected():
    """Swapping the address in the payload does not produce a usable token.

    The attack this blocks: take your own valid unsubscribe link, re-encode it
    with someone else's address, and unsubscribe them.
    """
    token = sign_email_token(ADDR, PURPOSE_UNSUBSCRIBE, secret=KEY)
    victim = sign_email_token("victim@firm.com", PURPOSE_UNSUBSCRIBE, secret=KEY)
    forged = victim.split(".")[0] + "." + token.split(".")[1]
    assert verify_email_token(forged, PURPOSE_UNSUBSCRIBE, secret=KEY) is None


def test_tampered_signature_is_rejected():
    token = sign_email_token(ADDR, PURPOSE_UNSUBSCRIBE, secret=KEY)
    payload, sig = token.split(".")
    flipped = ("A" if sig[0] != "A" else "B") + sig[1:]
    assert verify_email_token(f"{payload}.{flipped}", PURPOSE_UNSUBSCRIBE, secret=KEY) is None


def test_truncated_token_is_rejected():
    token = sign_email_token(ADDR, PURPOSE_UNSUBSCRIBE, secret=KEY)
    assert verify_email_token(token[:-4], PURPOSE_UNSUBSCRIBE, secret=KEY) is None
    assert verify_email_token(token.split(".")[0], PURPOSE_UNSUBSCRIBE, secret=KEY) is None


def test_wrong_key_is_rejected():
    """A token signed by another deployment's key is not ours. This is also
    what makes rotating the key revoke every link in the wild, which is why
    the setting documents that it must not be rotated casually."""
    token = sign_email_token(ADDR, PURPOSE_UNSUBSCRIBE, secret=OTHER_KEY)
    assert verify_email_token(token, PURPOSE_UNSUBSCRIBE, secret=KEY) is None


@pytest.mark.parametrize(
    "junk",
    ["", ".", "..", "not-a-token", "a.b.c", "!!!.???", "x." + "y" * 200],
)
def test_garbage_is_rejected_without_raising(junk):
    """Every malformed shape returns None rather than raising. These routes are
    public and unauthenticated, so a 500 here is a free denial-of-service and a
    stack trace is free reconnaissance."""
    assert verify_email_token(junk, PURPOSE_UNSUBSCRIBE, secret=KEY) is None


def test_no_key_means_no_token_and_no_verification():
    """With no key configured, minting raises (the caller must treat that as
    'do not send') and verification refuses everything (so a link minted under
    a previous key cannot be replayed against an unkeyed deploy)."""
    with pytest.raises(ValueError):
        sign_email_token(ADDR, PURPOSE_UNSUBSCRIBE, secret="")
    token = sign_email_token(ADDR, PURPOSE_UNSUBSCRIBE, secret=KEY)
    assert verify_email_token(token, PURPOSE_UNSUBSCRIBE, secret="") is None


def test_token_is_url_safe_and_unpadded():
    """base64url with no '=' padding, so it survives a query string untouched.
    A padded token is where a mail client's link rewriter starts escaping."""
    token = sign_email_token("a+very.long_address@sub.domain.example", PURPOSE_PREFERENCES, secret=KEY)
    assert "=" not in token
    assert "+" not in token
    assert "/" not in token


def test_urls_point_at_this_service_and_carry_the_token():
    """The pages are served by the platform API, not by the StateGov app, which
    has no such route. Getting this wrong ships a footer link that 404s."""
    unsub = unsubscribe_url(ADDR, secret=KEY)
    prefs = preferences_url(ADDR, secret=KEY)
    assert "/api/email/unsubscribe?token=" in unsub
    assert "/api/email/preferences?token=" in prefs
    assert verify_email_token(
        unsub.split("token=")[1], PURPOSE_UNSUBSCRIBE, secret=KEY
    ) == ADDR
    assert verify_email_token(
        prefs.split("token=")[1], PURPOSE_PREFERENCES, secret=KEY
    ) == ADDR


def test_the_address_is_not_a_user_id():
    """The forward-compatibility guarantee, asserted rather than assumed.

    Story 3.5 makes 'a recipient is an address with no account' the normal
    case. A token minted for an address that has no user row anywhere must
    still verify, because nothing about the token consults `users`.
    """
    nobody = "no-account-anywhere@example.org"
    token = sign_email_token(nobody, PURPOSE_PREFERENCES, secret=KEY)
    assert verify_email_token(token, PURPOSE_PREFERENCES, secret=KEY) == nobody
