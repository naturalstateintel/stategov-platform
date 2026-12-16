"""Operator admin gate for the core's review tooling.

Same contract as the media module's `require_admin`, so one operator token
works across the substrate's admin surfaces (cluster-review):

1. `X-Admin-Token` matching a key in ADMIN_API_TOKENS_JSON ({token: email}),
   whose email is on the ADMIN_EMAILS_CSV allowlist.
2. A Clerk JWT in `Authorization: Bearer` whose user's email is on the list.

The matched email is the audit identity for every human verdict.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Annotated

from fastapi import Header, HTTPException, status

from .auth import _fetch_clerk_email, _verify_token
from .config import get_settings

logger = logging.getLogger(__name__)

# Used when ADMIN_EMAILS_CSV is empty, so a misconfigured deploy still gates.
DEFAULT_ADMIN_EMAILS = {"admin@example.org"}

_EMAIL_CACHE: dict[str, tuple[str | None, float]] = {}
_EMAIL_CACHE_TTL_SECONDS = 300


def _admin_emails() -> set[str]:
    raw = get_settings().admin_emails_csv.strip()
    if not raw:
        return DEFAULT_ADMIN_EMAILS
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def _admin_api_tokens() -> dict[str, str]:
    raw = get_settings().admin_api_tokens_json.strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        logger.error("ADMIN_API_TOKENS_JSON is not valid JSON")
        return {}
    if not isinstance(parsed, dict):
        logger.error("ADMIN_API_TOKENS_JSON must be an object {token: email}")
        return {}
    return {str(k): str(v).lower() for k, v in parsed.items()}


async def _resolve_email(clerk_user_id: str) -> str | None:
    now = time.monotonic()
    cached = _EMAIL_CACHE.get(clerk_user_id)
    if cached is not None and now - cached[1] < _EMAIL_CACHE_TTL_SECONDS:
        return cached[0]
    email = await _fetch_clerk_email(clerk_user_id)
    _EMAIL_CACHE[clerk_user_id] = (email, now)
    return email


async def is_admin_user(clerk_user_id: str, email: str | None = None) -> bool:
    """True when the person is on the admin allowlist. A known `email` skips the Clerk lookup."""
    email = email or await _resolve_email(clerk_user_id)
    return bool(email) and email.strip().lower() in _admin_emails()


async def require_admin(
    authorization: Annotated[str | None, Header()] = None,
    x_admin_token: Annotated[str | None, Header()] = None,
) -> str:
    """FastAPI dep: the operator's email, or 401/403."""
    allowed = _admin_emails()
    if x_admin_token:
        email = _admin_api_tokens().get(x_admin_token)
        if email and email in allowed:
            return email
        if email:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Token recognized but email is not on the admin allowlist",
            )
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing admin credentials"
        )
    clerk_user_id = _verify_token(authorization[7:].strip())
    email = await _resolve_email(clerk_user_id)
    if email is None or email.lower() not in allowed:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return email.lower()
