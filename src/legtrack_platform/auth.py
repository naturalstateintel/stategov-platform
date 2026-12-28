"""Clerk JWT verification + user resolution.

Web shell (Next.js) sends a Clerk-issued JWT in `Authorization: Bearer ...`.
We verify the signature against Clerk's JWKS, validate the issuer, and
return the internal `users` row (creating it on first sight).

JWKS is fetched lazily and cached by PyJWKClient — keys rotate rarely
and the client refetches when a `kid` isn't in cache.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import Annotated

import httpx
import jwt
from fastapi import Depends, Header, HTTPException, Request, status
from jwt import PyJWKClient
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings
from .db import get_session
from .models import User

logger = logging.getLogger(__name__)

DbSession = Annotated[AsyncSession, Depends(get_session)]


def allowed_issuers() -> list[str]:
    """Every Clerk issuer whose tokens the API accepts, primary first."""
    settings = get_settings()
    out: list[str] = []
    for raw in [settings.clerk_issuer, *settings.clerk_extra_issuers.split(",")]:
        iss = raw.strip().rstrip("/")
        if iss and iss not in out:
            out.append(iss)
    return out


@lru_cache
def _jwks_client(issuer: str) -> PyJWKClient:
    """One PyJWKClient per issuer per process."""
    return PyJWKClient(f"{issuer}/.well-known/jwks.json")


def verify_claims(token: str) -> dict:
    """Verify a Clerk session JWT and return its claims.

    The issuer is read unverified only to pick which allowlisted JWKS to
    check the signature against; a token naming any other issuer is refused
    before a network call is made.
    """
    issuers = allowed_issuers()
    if not issuers:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication not configured",
        )
    try:
        unverified = jwt.decode(token, options={"verify_signature": False})
    except jwt.InvalidTokenError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=f"Invalid token: {e}"
        ) from e
    iss = str(unverified.get("iss") or "").rstrip("/")
    if iss not in issuers:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token: issuer"
        )

    try:
        signing_key = _jwks_client(iss).get_signing_key_from_jwt(token)
        payload = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            issuer=iss,
            # Clerk session tokens don't carry an `aud` we need to validate.
            options={"verify_aud": False},
        )
    except jwt.ExpiredSignatureError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Token expired"
        ) from e
    except jwt.PyJWKClientConnectionError as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication signing keys unavailable",
        ) from e
    except jwt.PyJWKClientError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token: unknown signing key",
        ) from e
    except jwt.InvalidTokenError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=f"Invalid token: {e}"
        ) from e

    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Token missing sub claim"
        )
    return payload


def _verify_token(token: str) -> str:
    """Verify the JWT and return the Clerk user_id (sub claim)."""
    return verify_claims(token)["sub"]


def active_org_id(claims: dict) -> str | None:
    """The token's active Clerk organization, if any.

    Session token v1 carries `org_id`; v2 nests it as `o.id`.
    """
    org = claims.get("org_id")
    if isinstance(org, str) and org:
        return org
    o = claims.get("o")
    if isinstance(o, dict) and isinstance(o.get("id"), str) and o["id"]:
        return o["id"]
    return None


def _bearer(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization: Bearer token",
        )
    return authorization[7:].strip()


# Every claim that names the session's active organization (token v1 keys, v2 `o`).
_ORG_CLAIMS = ("org_id", "org_role", "org_slug", "org_permissions", "o")


async def drop_restricted_org(db: AsyncSession, claims: dict) -> dict:
    """The claims without their organization when the caller is restricted from it.

    `org_restricted_users` walls a person off from one organization even if
    they are a member of it in Clerk: a contractual firewall, the platform's
    copy of whip-api's `whip_restricted_users`. A restricted caller keeps
    their session but works in their personal workspace, so no route that
    reads the organization from the session can show them its data. Matched
    by Clerk user id, or by the email on the caller's `users` row.
    """
    org = active_org_id(claims)
    if not org:
        return claims
    hit = (
        await db.execute(
            text(
                "SELECT 1 FROM org_restricted_users r WHERE r.clerk_org_id = :org AND ("
                "r.clerk_user_id = :sub OR lower(r.email) = ("
                "SELECT lower(u.email) FROM users u WHERE u.clerk_user_id = :sub)) LIMIT 1"
            ),
            {"org": org, "sub": claims["sub"]},
        )
    ).first()
    if hit is None:
        return claims
    logger.warning("restricted user %s kept out of organization %s", claims["sub"], org)
    return {k: v for k, v in claims.items() if k not in _ORG_CLAIMS}


# Most reads do not need a page-owner check. Settings hydrate an owner-scoped cache.
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# X-SG-Org's value for a page drawn for the personal workspace (no organization).
NO_ORG = "-"


def check_page_owner(request: Request | None, claims: dict) -> None:
    """Refuse a write or settings read from a page drawn for another account or organization.

    The StateGov web app sends two headers with every call: X-SG-User, the
    Clerk user id the page was drawn for, and X-SG-Org, its organization's
    Clerk id, or "-" for the personal workspace. The session token carries the
    account and the organization that are active now. Clerk's organization
    choice is shared by every tab on a device, so a tab drawn for one
    organization can hold a token minted after another tab switched; its
    writes would land in the other organization's workspace. They get
    409 owner_changed instead, and the app reloads the tab as the current
    account and keeps its unsent edits.

    Compared against the token's own claims, before drop_restricted_org, so a
    restricted member's page still matches its token. A settings read checks
    the same headers before the app caches the result. Callers without either
    header (scripts, other apps) use their session's current workspace.
    """
    if request is None:
        return
    if request.method in _READ_METHODS and request.url.path != "/api/org/settings":
        return
    user = request.headers.get("x-sg-user")
    org = request.headers.get("x-sg-org")
    if user is None and org is None:
        return
    if user is not None and user != claims.get("sub"):
        mismatch = "account"
    elif org is not None and (None if org in (NO_ORG, "") else org) != active_org_id(claims):
        mismatch = "organization"
    else:
        return
    logger.info(
        "request refused: page drawn for another %s (%s %s)",
        mismatch,
        request.method,
        request.url.path,
    )
    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="owner_changed")


async def get_clerk_claims(
    db: DbSession,
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> dict:
    """FastAPI dep: extract+verify Bearer token, return its claims (see recheck_restricted_org).

    A write from a page drawn for another account or organization is refused (check_page_owner).
    """
    claims = verify_claims(_bearer(authorization))
    check_page_owner(request, claims)
    if not active_org_id(claims):
        return claims
    return await recheck_restricted_org(db, claims, await request_user(request, db, claims["sub"]))


async def get_clerk_user_id(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> str:
    """FastAPI dep: extract+verify Bearer token, return Clerk user_id (see check_page_owner).

    The verified claims stay on the request (`get_optional_claims`), so a route
    built on CurrentUser can still learn the session's organization without
    verifying the token twice.
    """
    claims = verify_claims(_bearer(authorization))
    check_page_owner(request, claims)
    request.state.claims = claims
    return claims["sub"]


async def get_optional_claims(request: Request, db: DbSession) -> dict | None:
    """The session claims a CurrentUser route already verified, or None.

    None when the route's user came from somewhere other than a verified token
    (tests, internal callers). The organization is dropped for a restricted
    member, exactly as get_clerk_claims does.
    """
    claims = getattr(request.state, "claims", None)
    if not isinstance(claims, dict):
        return None
    if not active_org_id(claims):
        return claims
    return await recheck_restricted_org(db, claims, await request_user(request, db, claims["sub"]))


async def _fetch_clerk_email(clerk_user_id: str) -> str | None:
    """Look up a user's primary email via Clerk's backend API.

    Best-effort — failures are logged and return None so the request
    flow isn't blocked. Required for slice-5 alerts to have somewhere
    to send.
    """
    settings = get_settings()
    if not settings.clerk_secret_key:
        return None
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(
                f"{settings.clerk_api_url}/v1/users/{clerk_user_id}",
                headers={"Authorization": f"Bearer {settings.clerk_secret_key}"},
            )
        if r.status_code != 200:
            logger.warning(
                "clerk user lookup %s -> %d: %s",
                clerk_user_id,
                r.status_code,
                r.text[:200],
            )
            return None
        body = r.json()
        primary_id = body.get("primary_email_address_id")
        for e in body.get("email_addresses") or []:
            if e.get("id") == primary_id:
                return e.get("email_address")
        # Fall back to the first email if no primary is marked.
        emails = body.get("email_addresses") or []
        return emails[0].get("email_address") if emails else None
    except Exception:
        logger.exception("clerk email lookup failed for %s", clerk_user_id)
        return None


async def get_or_create_user(
    request: Request,
    db: DbSession,
    clerk_user_id: Annotated[str, Depends(get_clerk_user_id)],
) -> User:
    """FastAPI dep: resolve Clerk user_id to the internal User row, creating
    on first sight. Email is fetched from Clerk on creation (best-effort)
    so alerts have a destination.
    """
    claims = getattr(request.state, "claims", None)
    return await user_for_clerk_id(
        db, clerk_user_id, claims=claims if isinstance(claims, dict) else None
    )


async def _start_free_onboarding(
    db: AsyncSession, clerk_user_id: str, email: str | None, *, first_name: str | None = None
) -> None:
    """Best-effort Free onboarding for a brand-new account with no organization.

    enroll_free_user checks the plan first (D20), so a person who already pays
    is never enrolled; Clerk's `user.created` webhook enrolls them too, and
    whichever runs second is a no-op. Never fails the request.
    """
    if not email:
        return
    from .onboarding import self_serve

    try:
        await self_serve.enroll_free_user(db, clerk_user_id, email, first_name=first_name)
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.info("free onboarding not started for %s (%s)", clerk_user_id, type(exc).__name__)


async def user_for_clerk_id(
    db: AsyncSession, clerk_user_id: str, *, claims: dict | None = None
) -> User:
    """The internal User row for a Clerk user id, created on first sight.

    With the session's `claims`, a row created here for a person with no
    active organization also starts the self-serve Free onboarding emails.
    """
    stmt = select(User).where(User.clerk_user_id == clerk_user_id)
    user = (await db.execute(stmt)).scalar_one_or_none()
    if user is not None:
        # Backfill email if it's still null on an existing user — covers
        # users created before the lookup was wired.
        if user.email is None:
            email = await _fetch_clerk_email(clerk_user_id)
            if email:
                user.email = email
                await db.commit()
                await db.refresh(user)
        return user

    # Two first requests can race here; the loser takes the winner's row
    # instead of failing on the unique clerk_user_id.
    email = await _fetch_clerk_email(clerk_user_id)
    created = (
        await db.execute(
            pg_insert(User)
            .values(clerk_user_id=clerk_user_id, email=email)
            .on_conflict_do_nothing(index_elements=[User.clerk_user_id])
            .returning(User.id)
        )
    ).first()
    await db.commit()
    if created is not None and claims is not None and not active_org_id(claims):
        fn = claims.get("first_name") or claims.get("given_name")
        await _start_free_onboarding(
            db, clerk_user_id, email, first_name=fn if isinstance(fn, str) else None
        )
    return (await db.execute(stmt)).scalar_one()


CurrentUser = Annotated[User, Depends(get_or_create_user)]


async def request_user(request: Request, db: AsyncSession, clerk_user_id: str) -> User:
    """user_for_clerk_id once per request: a later dependency or the route reuses the row.

    Each call can ask Clerk for the email while it is unknown, so resolving the
    person twice in one request would mean two Clerk calls.
    """
    cached = getattr(request.state, "user", None)
    if isinstance(cached, User) and cached.clerk_user_id == clerk_user_id:
        return cached
    claims = getattr(request.state, "claims", None)
    user = await user_for_clerk_id(
        db, clerk_user_id, claims=claims if isinstance(claims, dict) else None
    )
    request.state.user = user
    return user


async def recheck_restricted_org(db: AsyncSession, claims: dict, user: User | None = None) -> dict:
    """Claims whose organization survived the email check as well as the id check.

    drop_restricted_org matches a restriction by email against the caller's
    `users` row, which does not exist yet (or has no email) on a first
    request. This creates or backfills that row first (user_for_clerk_id
    fetches the email from Clerk), then checks again. When the email still
    cannot be found and the organization has any restriction by email, the
    caller cannot be cleared, so the organization is dropped and they stay in
    their personal workspace.
    """
    org = active_org_id(claims)
    if not org:
        return claims
    user = user or await user_for_clerk_id(db, claims["sub"])
    claims = await drop_restricted_org(db, claims)
    if not active_org_id(claims) or user.email:
        return claims
    by_email = (
        await db.execute(
            text(
                "SELECT 1 FROM org_restricted_users "
                "WHERE clerk_org_id = :org AND email IS NOT NULL LIMIT 1"
            ),
            {"org": org},
        )
    ).first()
    if by_email is None:
        return claims
    logger.warning("user %s has no known email; kept out of organization %s", claims["sub"], org)
    return {k: v for k, v in claims.items() if k not in _ORG_CLAIMS}


async def get_member_claims(
    request: Request, db: DbSession, claims: Annotated[dict, Depends(get_clerk_claims)]
) -> dict:
    """FastAPI dep: get_clerk_claims, plus the email restriction check on a first request.

    For routes that show organization data to a person (see recheck_restricted_org).
    The User row it resolves stays on the request for the route (request_user).
    """
    if not active_org_id(claims):
        return claims
    return await recheck_restricted_org(db, claims, await request_user(request, db, claims["sub"]))
