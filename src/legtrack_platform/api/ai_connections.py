"""The signed-in person's connected AI apps: list and disconnect.

The StateGov app's Connect page (`#/connect`) shows the AI apps a person has
connected (Claude, ChatGPT and others signed in through StateGov's MCP) and
lets them disconnect one. Those connections are MCP credentials held by the
entitlements service (D20). This router relays to it with the platform's
service token:

- With an active organization in the session, the member's own credentials
  in that organization: /v1/orgs/{org}/users/{user}/mcp-credentials.
- With none (a personal workspace, e.g. Solo Pro): the person's own
  credentials: /v1/users/{user}/mcp-credentials.

Every call carries ?instance=<Clerk instance host>, taken from the verified
token's issuer. The platform accepts more than one Clerk issuer, and D20
keys credentials by instance: without it D20 looks in its default instance
(an empty list, or a 404 on revoke while the real credential stays live) or
refuses an organization with grants under several (ambiguous_instance).

The organization and the person come only from the verified session token
(after the restricted-member check), never from headers, query or body, so a
caller can only ever see or revoke their own connections. No plan check:
a person whose plan lapsed can still see and revoke what they connected,
as D20, whip-api and the-clip-api allow.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from typing import Annotated
from urllib.parse import urlparse
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from ..auth import active_org_id, get_member_claims
from ..config import get_settings

logger = logging.getLogger(__name__)

router = APIRouter(tags=["me"])

# Verified session claims, organization dropped for a restricted member.
Claims = Annotated[dict, Depends(get_member_claims)]

# The id shapes D20 accepts. Checked here too, so nothing else is ever put
# into an upstream URL.
CLERK_USER_ID = re.compile(r"^user_[A-Za-z0-9]{10,60}$")
CLERK_ORG_ID = re.compile(r"^org_[A-Za-z0-9]{10,60}$")
# D20's CLERK_INSTANCE shape: a dotted host name.
CLERK_INSTANCE = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")
TIMEOUT_SECONDS = 5.0
_NO_STORE = {"Cache-Control": "no-store"}


def _error(status: int, code: str, detail: str) -> JSONResponse:
    # `code` sits at the top level: the app reads it to tell an already
    # revoked connection (not_found) from a missing route.
    return JSONResponse(
        status_code=status,
        content={"code": code, "error": code, "detail": detail},
        headers=_NO_STORE,
    )


def _unavailable() -> JSONResponse:
    return _error(503, "unavailable", "AI connections unavailable.")


def _clerk_instance(claims: dict) -> str | None:
    """The Clerk instance host from the verified issuer, or None if it is not exactly https://<host>.

    auth.verify_claims accepts only allowlisted issuers (trailing slash
    stripped), so anything but a bare https origin with a dotted host is
    refused rather than guessed at.
    """
    iss = claims.get("iss")
    if not isinstance(iss, str) or not iss:
        return None
    iss = iss.rstrip("/")
    try:
        parsed = urlparse(iss)
        port = parsed.port
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
        or parsed.path
        or parsed.params
        or parsed.query
        or parsed.fragment
        or not CLERK_INSTANCE.fullmatch(host)
        or iss.lower() != f"https://{host}"
    ):
        return None
    return host


def _target(claims: dict) -> tuple[str, str] | JSONResponse:
    """The D20 credentials path and Clerk instance for this session, or the 400 to return."""
    user_id = claims.get("sub")
    if not isinstance(user_id, str) or not CLERK_USER_ID.fullmatch(user_id):
        return _error(400, "invalid_session", "Session user is not valid.")
    instance = _clerk_instance(claims)
    if instance is None:
        return _error(400, "invalid_session", "Session issuer is not valid.")
    org_id = active_org_id(claims)
    if org_id is None:
        return f"/v1/users/{user_id}/mcp-credentials", instance
    if not CLERK_ORG_ID.fullmatch(org_id):
        return _error(400, "invalid_session", "Session organization is not valid.")
    return f"/v1/orgs/{org_id}/users/{user_id}/mcp-credentials", instance


async def _call(method: str, path: str, instance: str) -> httpx.Response | None:
    """One request to D20; None when it is not configured or did not answer.

    Never logs the token or the upstream body.
    """
    settings = get_settings()
    base = (settings.entitlements_url or "").strip().rstrip("/")
    token = (settings.entitlements_service_token or "").strip()
    if not base or not token:
        logger.warning("ai_connections.unconfigured")
        return None
    try:
        async with (
            httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=False) as client,
            asyncio.timeout(TIMEOUT_SECONDS),
        ):
            return await client.request(
                method,
                f"{base}{path}",
                params={"instance": instance},
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            )
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as exc:
        logger.warning("ai_connections.upstream_failed", extra={"error": type(exc).__name__})
        return None


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _connections(body: object) -> list[dict] | None:
    """Live connections, newest first, in the app's shape. None for a body off contract.

    A row that is revoked, or lacks a UUID id, a prefix or a readable
    createdAt, is left out. Nothing but the listed fields is passed on.
    """
    rows = body.get("credentials") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        return None
    out: list[tuple[datetime, dict]] = []
    for row in rows:
        if not isinstance(row, dict) or row.get("revokedAt") or row.get("revoked_at"):
            continue
        raw_id, prefix = row.get("id"), row.get("prefix")
        created = row.get("createdAt")
        created_at = _parse_time(created)
        if not isinstance(raw_id, str) or not isinstance(prefix, str) or not prefix:
            continue
        if created_at is None:
            continue
        try:
            conn_id = str(UUID(raw_id))
        except ValueError:
            continue
        label = row.get("label")
        last_used = row.get("lastUsedAt")
        out.append(
            (
                created_at,
                {
                    "id": conn_id,
                    "prefix": prefix,
                    "label": label if isinstance(label, str) else None,
                    "created_at": created,
                    "last_used_at": last_used if _parse_time(last_used) else None,
                },
            )
        )
    out.sort(key=lambda pair: pair[0].timestamp(), reverse=True)
    return [conn for _, conn in out]


@router.get("/me/ai-connections")
async def list_ai_connections(claims: Claims):
    target = _target(claims)
    if isinstance(target, JSONResponse):
        return target
    path, instance = target
    response = await _call("GET", path, instance)
    if response is None or response.status_code != 200:
        if response is not None:
            logger.warning("ai_connections.list_refused", extra={"status": response.status_code})
        return _unavailable()
    try:
        connections = _connections(response.json())
    except ValueError:
        connections = None
    if connections is None:
        logger.warning("ai_connections.list_off_contract")
        return _unavailable()
    return JSONResponse({"connections": connections}, headers=_NO_STORE)


@router.delete("/me/ai-connections/{credential_id}")
async def revoke_ai_connection(credential_id: UUID, claims: Claims):
    target = _target(claims)
    if isinstance(target, JSONResponse):
        return target
    path, instance = target
    conn_id = str(credential_id)
    response = await _call("DELETE", f"{path}/{conn_id}", instance)
    if response is None:
        return _unavailable()
    if response.status_code in (200, 204):
        return JSONResponse({"revoked": True, "id": conn_id}, headers=_NO_STORE)
    if response.status_code == 404:
        # Only D20's own answer means the connection is gone. A 404 from a
        # proxy or an undeployed route must not read as already revoked.
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and body.get("error") == "not_found":
            return _error(404, "not_found", "AI connection not found.")
    logger.warning("ai_connections.revoke_refused", extra={"status": response.status_code})
    return _unavailable()
