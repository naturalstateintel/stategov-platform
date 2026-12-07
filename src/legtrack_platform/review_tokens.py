"""Reviewer link tokens at rest (review_recipients).

A reviewer's link carries a random token that opens their review page with no
login. The database never holds the token itself:

- `token_hash`, its SHA-256, is what a link is looked up by.
- `token_sealed` is the token encrypted with AES-256-GCM, so the sender can
  copy the link again and send a reminder. The key is derived (HKDF-SHA256)
  from EMAIL_LINK_SECRET, which lives in the secrets manager, never in the
  database. With no secret set, no sealed copy is kept: the link still works,
  but only the email or the send response carries it.
"""

from __future__ import annotations

import base64
import hashlib
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .config import get_settings

_INFO = b"stategov review link v1"


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _key(secret: str | None = None) -> bytes | None:
    secret = get_settings().email_link_secret if secret is None else secret
    if not secret:
        return None
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_INFO).derive(secret.encode())


def seal(token: str, secret: str | None = None) -> str | None:
    key = _key(secret)
    if key is None:
        return None
    nonce = os.urandom(12)
    return base64.urlsafe_b64encode(nonce + AESGCM(key).encrypt(nonce, token.encode(), None)).decode()


def unseal(sealed: str | None, secret: str | None = None) -> str | None:
    """The token inside `sealed`, or None.

    With no explicit `secret`, a copy sealed before an EMAIL_LINK_SECRET
    rotation still opens while the previous secret's grace window is open, so
    a sender can still copy or remind an older review link.
    """
    if secret is None:
        got = _unseal(sealed, _key())
        if got is None:
            from .email_links import previous_secret

            old = previous_secret()
            if old:
                got = _unseal(sealed, _key(old))
        return got
    return _unseal(sealed, _key(secret))


def _unseal(sealed: str | None, key: bytes | None) -> str | None:
    if not sealed or key is None:
        return None
    try:
        raw = base64.urlsafe_b64decode(sealed.encode())
        return AESGCM(key).decrypt(raw[:12], raw[12:], None).decode()
    except (InvalidTag, ValueError):
        return None
