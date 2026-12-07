"""Signed, login-free links for the unsubscribe and preferences pages.

The one implementation shared by the renderers, the public router and the
tests, so a link that is minted can never be verified by different rules than
the ones that made it.

Token design, and why
---------------------

**The subject of a token is an EMAIL ADDRESS, never a user id.** That is the
load-bearing decision here, for three reasons:

1. Literal `tenant_watch_settings.notify_emails` recipients have no `users`
   row at all. They are raw strings the notifier resolves at send time. A
   user-id token could not address them, and they are exactly the people who
   today have no way to leave by any path.
2. Story 3.5 (email-only subscribers) makes "a recipient is an address with no
   account" the normal case. Keying on the address means that story adds rows,
   not a token migration, and every link already in the wild keeps working.
3. It keeps the token derivable. Any pass that knows who it is about to mail
   can mint the recipient's link without a lookup.

**HMAC over the address, not a random opaque token column.** A stored random
token would need a row per recipient, which is precisely what a literal tenant
address does not have, plus a write on every new recipient and a lookup on
every render. The HMAC is stateless: no table, no backfill, no rotation
bookkeeping. Forgery requires the key, so an attacker cannot mint a token for
somebody else's address, and cannot enumerate subscribers by walking ids
(there are no ids to walk).

**Known tradeoff, stated plainly.** The address is recoverable from the token
by base64-decoding it. It is not encrypted, only signed. Anyone holding the
link already received the email at that address, so this leaks nothing to the
recipient; it does mean a forwarded email discloses the original recipient's
address to the person it was forwarded to, which forwarding the email itself
already does. Confidentiality was not worth an encryption key and a decrypt
path on a public page. What matters, and what the HMAC gives, is that a third
party cannot unsubscribe someone else or discover who is subscribed.

**Purpose scoping.** The purpose string is inside the signed payload and is
checked on verify, so an `unsubscribe` token (which rides in a
`List-Unsubscribe` header that mail providers POST automatically, unattended)
can never be replayed against the preferences surface to read or rewrite
somebody's settings.

**No expiry.** An unsubscribe link has to work when someone digs up a
six-month-old email. Expiry would turn "stop emailing me" into "this link has
expired", which is the failure mode the whole story exists to prevent.
"""

from __future__ import annotations

import base64
import hmac
import re
from datetime import UTC, date, datetime
from hashlib import sha256

from .config import get_settings

# Purposes. Each is signed into the payload and checked on verify, so a token
# minted for one surface can never be replayed against another.
PURPOSE_UNSUBSCRIBE = "unsubscribe"
PURPOSE_PREFERENCES = "preferences"
# Story 3.5: proves an email-only subscriber controls the address someone typed
# into a public form. Purpose-scoped for a reason that matters here more than
# anywhere else — a `preferences` token is printed in the footer of every email
# we send, so if confirmation accepted one, anyone forwarded a single alert
# could confirm an address that had refused to confirm.
PURPOSE_ONBOARDING = "onboarding_unsubscribe"
PURPOSE_CONFIRM = "confirm"

# Separates purpose from address inside the signed payload. A NUL can't appear
# in either field, so the split is unambiguous and no length prefix is needed.
_SEP = "\x00"


def _b64u_encode(raw: bytes) -> str:
    """base64url without padding, safe in a URL query string as-is."""
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64u_decode(value: str) -> bytes:
    """Inverse of `_b64u_encode`. Raises on anything malformed."""
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def normalize_email(email: str) -> str:
    """The canonical form an address is signed, stored and compared as.

    One normalizer for the token subject, the suppression key and every
    send-time comparison, so a token minted for `Tal@Example.com ` cannot fail
    to match the suppression row written for `tal@example.com`.
    """
    return email.strip().lower()


def _sign(secret: str, payload: bytes) -> bytes:
    return hmac.new(secret.encode("utf-8"), payload, sha256).digest()


def sign_email_token(email: str, purpose: str, *, secret: str | None = None) -> str:
    """A signed token addressing exactly one email address for one purpose.

    Raises ValueError when no signing key is configured. Callers must treat
    that as "do not send", never as "send without a link". See
    `Settings.email_link_secret`.
    """
    secret = get_settings().email_link_secret if secret is None else secret
    if not secret:
        raise ValueError("email_link_secret is not configured")
    payload = f"{purpose}{_SEP}{normalize_email(email)}".encode()
    return f"{_b64u_encode(payload)}.{_b64u_encode(_sign(secret, payload))}"


def previous_secret(today: date | None = None) -> str:
    """The pre-rotation secret, while its grace window is open, else "".

    Open means `email_link_secret_previous` and a parseable
    `email_link_secret_previous_until` (YYYY-MM-DD) are both set and today, in
    UTC, is on or before that date. A missing or malformed cutoff closes the
    window, so the old secret can never be accepted indefinitely by mistake.
    """
    s = get_settings()
    old = s.email_link_secret_previous
    if not old or old == s.email_link_secret:
        return ""
    raw = s.email_link_secret_previous_until.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return ""
    try:
        until = date.fromisoformat(raw)
    except ValueError:
        return ""
    today = today or datetime.now(UTC).date()
    return old if today <= until else ""


def verify_email_token(
    token: str, purpose: str, *, secret: str | None = None
) -> str | None:
    """The address a token addresses, or None if it is not valid for `purpose`.

    None covers every failure identically (malformed, truncated, tampered
    payload, tampered signature, wrong key, wrong purpose, unset key), so the
    public surface cannot leak which one it was, and cannot be used to probe
    whether an address exists.

    With no explicit `secret`, an unsubscribe token signed with the previous
    secret is also accepted while its grace window is open (`previous_secret`).
    """
    if secret is None:
        got = _verify(token, purpose, get_settings().email_link_secret)
        if got is None and purpose in (PURPOSE_UNSUBSCRIBE, PURPOSE_ONBOARDING):
            old = previous_secret()
            if old:
                got = _verify(token, purpose, old)
        return got
    return _verify(token, purpose, secret)


def _verify(token: str, purpose: str, secret: str) -> str | None:
    if not secret or not token:
        return None
    parts = token.split(".")
    if len(parts) != 2:
        return None
    try:
        payload = _b64u_decode(parts[0])
        signature = _b64u_decode(parts[1])
    except Exception:
        return None
    # Constant-time: a plain `==` on the digest leaks a byte at a time to an
    # attacker who can time our responses, which is enough to forge a token.
    if not hmac.compare_digest(_sign(secret, payload), signature):
        return None
    try:
        decoded = payload.decode("utf-8")
    except UnicodeDecodeError:
        return None
    got_purpose, sep, email = decoded.partition(_SEP)
    if not sep or got_purpose != purpose or not email:
        return None
    return normalize_email(email)


def _base() -> str:
    return get_settings().api_public_base_url.rstrip("/")


def unsubscribe_url(email: str, *, secret: str | None = None) -> str:
    """The one-click unsubscribe URL for one recipient.

    Also the value of the `List-Unsubscribe` header, so the token has to live
    in the query string: RFC 8058 fixes the one-click POST body to
    `List-Unsubscribe=One-Click` and leaves no room for it there.
    """
    token = sign_email_token(email, PURPOSE_UNSUBSCRIBE, secret=secret)
    return f"{_base()}/api/email/unsubscribe?token={token}"


def onboarding_unsubscribe_url(email: str, *, secret: str | None = None) -> str:
    token = sign_email_token(email, PURPOSE_ONBOARDING, secret=secret)
    return f"{_base()}/api/email/onboarding/unsubscribe?token={token}"


def preferences_url(email: str, *, secret: str | None = None) -> str:
    """The self-serve preferences URL for one recipient."""
    token = sign_email_token(email, PURPOSE_PREFERENCES, secret=secret)
    return f"{_base()}/api/email/preferences?token={token}"


def confirm_url(email: str, *, secret: str | None = None) -> str:
    """The confirm-your-address URL for an email-only subscriber.

    No expiry, like the others. A confirmation link that expires turns "I meant
    to sign up" into a dead end, and the thing it protects against (someone
    typing a stranger's address into the signup form) is not made worse by the
    link staying valid: an unconfirmed subscriber receives nothing either way.
    """
    token = sign_email_token(email, PURPOSE_CONFIRM, secret=secret)
    return f"{_base()}/api/email/confirm?token={token}"
