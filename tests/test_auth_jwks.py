"""Clerk JWKS lookup failures map to 401/503 instead of unhandled 500s."""
from __future__ import annotations

import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException

from legtrack_platform import auth

ISSUER = "https://clerk.example.org"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _token() -> str:
    return jwt.encode(
        {"iss": ISSUER, "sub": "user_1", "exp": int(time.time()) + 60},
        KEY,
        algorithm="RS256",
        headers={"kid": "ins_test"},
    )


def test_unknown_signing_kid_returns_401(monkeypatch):
    def _fail(_token: str):
        raise jwt.PyJWKClientError("Unable to find a signing key that matches: \"ins_test\"")

    monkeypatch.setattr(auth, "allowed_issuers", lambda: [ISSUER])
    monkeypatch.setattr(
        auth, "_jwks_client", lambda _iss: SimpleNamespace(get_signing_key_from_jwt=_fail)
    )
    with pytest.raises(HTTPException) as exc:
        auth.verify_claims(_token())
    assert exc.value.status_code == 401


def test_jwks_connection_error_returns_503(monkeypatch):
    def _fail(_token: str):
        raise jwt.PyJWKClientConnectionError("Fail to fetch data from the url")

    monkeypatch.setattr(auth, "allowed_issuers", lambda: [ISSUER])
    monkeypatch.setattr(
        auth, "_jwks_client", lambda _iss: SimpleNamespace(get_signing_key_from_jwt=_fail)
    )
    with pytest.raises(HTTPException) as exc:
        auth.verify_claims(_token())
    assert exc.value.status_code == 503
