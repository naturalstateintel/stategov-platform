"""Feature resolution shared by the workspace response and paid API routes."""

import asyncio
import logging
import os
import re
from collections import OrderedDict
from dataclasses import dataclass
from time import monotonic
from typing import Annotated
from urllib.parse import quote

import httpx
from fastapi import Depends, HTTPException, Request

from .auth import active_org_id, get_clerk_claims
from .config import get_settings

logger = logging.getLogger(__name__)
KEYS = frozenset(
    [
        "draft_room",
        "clips",
        "whip",
        "watch",
        "feedback",
        "reports",
        "connect_ai",
        "amendments",
        "watch_lists",
        "calendar",
        "hearings",
        # In-app alerts. Every tier has them.
        "alerts",
        # Alerts that leave the app. Paid tiers only.
        "alerts_email",
        "alerts_sms",
        "public_tracker",
        "team",
        "people",
        "committees",
        "bills",
    ]
)
# The tiers, matching stategov-one. Each one is the tier below plus its own keys.
FREE = frozenset(
    [
        "watch",
        "calendar",
        "hearings",
        "alerts",
        "bills",
        "amendments",
        "people",
        "committees",
        "watch_lists",
    ]
)
PRO = FREE | {"clips", "connect_ai", "alerts_email", "alerts_sms", "whip"}
ENTERPRISE = PRO | {"team", "reports", "feedback", "public_tracker"}
ALL_ACCESS = ENTERPRISE | {"draft_room"}
assert ALL_ACCESS == KEYS
PLANS = {"free": FREE, "pro": PRO, "enterprise": ENTERPRISE, "all_access": ALL_ACCESS}
PLAN_ALIASES = {
    "solo": "free",
    "builder": "pro",
    "firm": "enterprise",
    "tracking": "enterprise",
    "core": "enterprise",
    "all": "all_access",
    "beta": "all_access",
}
# An organization with no plan on record is a paying organization from before
# tiers: it keeps everything but the Draft Room. A signed-in person with no
# organization and no plan is on Free.
DEFAULT = ENTERPRISE
SOLO_PLAN = "free"
ALIASES = {
    "drafts": "draft_room",
    "clip": "clips",
    "count": "whip",
    "mcp": "connect_ai",
    "reviews": "feedback",
}
PRODUCTS = {"firm": {"whip", "feedback", "team", "reports"}, "all_access": KEYS, "all": KEYS}

# Snapshot sources that are not an answer from a provider.
SOURCE_DEFAULT = "default"  # no provider is configured, so nothing can grant more
SOURCE_UNAVAILABLE = "unavailable"  # a provider is configured and did not answer


def _norm(value):
    return re.sub(r"[\s-]+", "_", value.strip().lower()) if isinstance(value, str) else ""


def _names(values):
    if isinstance(values, dict):
        values = [key for key, enabled in values.items() if enabled is True]
    if isinstance(values, str):
        values = values.split(",")
    return {_norm(key) for key in values} if isinstance(values, list) else set()


def _keys(values):
    return {ALIASES.get(key, key) for key in _names(values)} & KEYS


@dataclass(frozen=True)
class Snapshot:
    plan: str
    mode: str
    products: tuple[str, ...]
    features: tuple[str, ...]
    deny: tuple[str, ...]
    source: str
    allowed: frozenset[str]

    def payload(self):
        return {
            **({"plan": self.plan} if self.plan else {}),
            "mode": self.mode,
            "products": list(self.products),
            "features": list(self.features),
            "deny": list(self.deny),
            "source": self.source,
        }


def resolve(
    org: dict, user: dict, server: dict, source: str, default_plan: str | None = None
) -> Snapshot:
    """One person's features. `default_plan` names the tier used when no plan is on
    record or the plan is unknown; without it an organization's default applies."""
    plan = _norm(server.get("plan") or org.get("plan") or user.get("plan"))
    plan = PLAN_ALIASES.get(plan, plan)
    if default_plan and plan not in PLANS:
        plan = default_plan
    mode = "replace" if _norm(server.get("mode")) in {"replace", "strict"} else "merge"
    products = set()
    explicit_features = set()

    def grants(meta):
        result = _keys(meta.get("features")) | _keys(meta.get("tags"))
        explicit_features.update(result)
        for slug in _names(meta.get("products")):
            key = ALIASES.get(slug, slug)
            if slug in PRODUCTS or key in KEYS:
                products.add(slug)
                result.update(PRODUCTS.get(slug, {key}))
        return result

    org_grants = grants(org) | grants(server)
    user_grants = grants(user)
    org_deny = _keys(org.get("deny"))
    final_deny = (org_deny - user_grants) | _keys(user.get("deny")) | _keys(server.get("deny"))
    features = (org_grants | user_grants) - final_deny
    base = PLANS.get(plan, frozenset() if mode == "replace" else DEFAULT)
    allowed = (base | features) - final_deny
    return Snapshot(
        plan,
        mode,
        tuple(sorted(products)),
        tuple(sorted(explicit_features - final_deny)),
        tuple(sorted(final_deny)),
        source,
        allowed,
    )


_cache: OrderedDict[tuple[str, str], tuple[float, Snapshot | None]] = OrderedDict()
_member_cache: OrderedDict[str, tuple[float, tuple[str, ...] | None]] = OrderedDict()
CACHE_SECONDS = 60
# A provider that did not answer is asked again soon.
UNAVAILABLE_CACHE_SECONDS = 10
# Features a person may have from any paying organization they belong to, even
# in their personal (`user:<id>`) workspace: their own watch lists' alerts.
MEMBER_KEYS = frozenset(["alerts_email", "alerts_sms"])


def clear_entitlements_cache():
    _cache.clear()
    _member_cache.clear()


async def _read(client, url, token):
    response = await client.get(url, headers={"Authorization": f"Bearer {token}"})
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict):
        raise ValueError("expected entitlement metadata object")
    return body


def _configured(settings) -> bool:
    return bool(
        (settings.entitlements_url and settings.entitlements_service_token)
        or settings.clerk_secret_key
    )


def _d20(settings) -> bool:
    return bool(settings.entitlements_url and settings.entitlements_service_token)


USER_ROUTE_404_FALLBACK_ENV = "ENTITLEMENTS_USER_ROUTE_ALLOW_404_FALLBACK"


def user_route_404_fallback() -> bool:
    """Whether a 404 from D20's user route may fall back to Clerk as a known answer.

    Off unless ENTITLEMENTS_USER_ROUTE_ALLOW_404_FALLBACK is "1", "true" or
    "yes". Off, a 404 is an outage: a wrong ENTITLEMENTS_URL base path also
    answers 404, and reading that as "no record" would resolve a paying person
    whose Clerk metadata has not synced to a final Free and suppress their
    alert mail for good. Turn it on only while this service runs ahead of a
    stategov-entitlements release that serves the user route.
    """
    return os.getenv(USER_ROUTE_404_FALLBACK_ENV, "").strip().lower() in {"1", "true", "yes"}


def _unavailable(org_meta: dict | None = None, user_meta: dict | None = None) -> Snapshot:
    """A snapshot for a lookup whose billing source did not answer.

    What Clerk metadata grants or denies explicitly is known; everything else
    is unknown (SOURCE_UNAVAILABLE), and no plan on record grants only Free.
    Clerk metadata never stands in for D20 with a default tier: an empty record
    there says nothing about what the person or organization pays for.
    """
    return resolve(org_meta or {}, user_meta or {}, {}, SOURCE_UNAVAILABLE, "free")


async def _lookup(org_id, user_id):
    """An organization member's snapshot (user_id None: the organization's own).

    None only when no provider is configured. A configured provider that did
    not answer gives an unavailable snapshot (see `_unavailable`), never the
    organization default, so an outage cannot hand a Free organization paid
    features.
    """
    settings = get_settings()
    if not _configured(settings):
        return None
    org = quote(org_id, safe="")
    user = quote(user_id, safe="") if user_id else None
    d20_failed = False
    async with httpx.AsyncClient(timeout=2.0) as client:
        if _d20(settings):
            base = f"{settings.entitlements_url.rstrip('/')}/v1/orgs/{org}"
            try:
                async with asyncio.timeout(2.0):
                    body = None
                    if user:
                        try:
                            body = await _read(
                                client,
                                f"{base}/users/{user}/entitlements",
                                settings.entitlements_service_token,
                            )
                        except httpx.HTTPStatusError as exc:
                            if exc.response.status_code != 404:
                                raise
                    if body is None:
                        body = await _read(
                            client, f"{base}/entitlements", settings.entitlements_service_token
                        )
                return resolve({}, {}, body, "d20")
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, TimeoutError):
                d20_failed = True
        if settings.clerk_secret_key:
            base = settings.clerk_api_url.rstrip("/")
            try:
                async with asyncio.timeout(2.0):
                    org_doc = await _read(
                        client, f"{base}/v1/organizations/{org}", settings.clerk_secret_key
                    )
                    user_doc = (
                        await _read(client, f"{base}/v1/users/{user}", settings.clerk_secret_key)
                        if user
                        else {"public_metadata": {}}
                    )
                org_meta, user_meta = org_doc["public_metadata"], user_doc["public_metadata"]
                if isinstance(org_meta, dict) and isinstance(user_meta, dict):
                    if d20_failed:
                        return _unavailable(org_meta, user_meta)
                    return resolve(org_meta, user_meta, {}, "clerk")
            except (KeyError, httpx.HTTPError, httpx.InvalidURL, ValueError, TimeoutError):
                pass
    return _unavailable()


async def _lookup_solo(user_id):
    """A signed-in person outside any organization. Never None: Free unless a provider
    grants more.

    D20's user endpoint (`GET /v1/users/{id}/entitlements`) is authoritative when
    it answers 200: its plan, products and denials replace Clerk metadata, so a
    paid plan unlocks before Clerk syncs and a cancellation revokes a stale Clerk
    plan. Any other answer is an outage (see `_unavailable`), including a 404:
    a misconfigured base path answers 404 too, and an outage defers paid alert
    mail where a known Free would suppress it for good. Outage snapshots are
    cached for UNAVAILABLE_CACHE_SECONDS only.

    With ENTITLEMENTS_USER_ROUTE_ALLOW_404_FALLBACK on (see
    `user_route_404_fallback`), a 404 instead reads as "no record": Clerk's
    public metadata decides as a known answer, as before D20 knew about people.
    """
    settings = get_settings()
    if not _configured(settings):
        return resolve({}, {}, {}, SOURCE_DEFAULT, SOLO_PLAN)
    user = quote(user_id, safe="")
    d20_failed = False
    async with httpx.AsyncClient(timeout=2.0) as client:
        if _d20(settings):
            try:
                async with asyncio.timeout(2.0):
                    body = await _read(
                        client,
                        f"{settings.entitlements_url.rstrip('/')}/v1/users/{user}/entitlements",
                        settings.entitlements_service_token,
                    )
                return resolve({}, {}, body, "d20", SOLO_PLAN)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    d20_failed = True
                elif not user_route_404_fallback():
                    logger.warning(
                        "entitlements.d20_user_route_404: GET /v1/users/{id}/entitlements "
                        "answered 404; treating the plan as unavailable. Check "
                        "ENTITLEMENTS_URL, or set %s=1 only while stategov-entitlements "
                        "lacks the user route.",
                        USER_ROUTE_404_FALLBACK_ENV,
                        extra={"user_id": user_id, "status": 404},
                    )
                    d20_failed = True
                elif not settings.clerk_secret_key:
                    # Legacy fallback: no record and nothing else to ask, so Free.
                    return resolve({}, {}, {}, SOURCE_DEFAULT, SOLO_PLAN)
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, TimeoutError):
                d20_failed = True
        if settings.clerk_secret_key:
            try:
                async with asyncio.timeout(2.0):
                    user_doc = await _read(
                        client,
                        f"{settings.clerk_api_url.rstrip('/')}/v1/users/{user}",
                        settings.clerk_secret_key,
                    )
                meta = user_doc["public_metadata"]
                if isinstance(meta, dict):
                    # With D20 down, Clerk confirms explicit grants and denials
                    # only. An empty record must not read as a final Free, or a
                    # paying person's alerts are suppressed for good.
                    if d20_failed:
                        return _unavailable(user_meta=meta)
                    return resolve({}, meta, {}, "clerk", SOLO_PLAN)
            except (KeyError, httpx.HTTPError, httpx.InvalidURL, ValueError, TimeoutError):
                pass
    return _unavailable()


async def lookup(
    org_id: str | None, user_id: str | None, *, fresh: bool = False
) -> Snapshot | None:
    """The snapshot for a member of `org_id`, for the organization itself (no user_id),
    or for a signed-in person with no organization (no org_id). None only for an
    organization when no provider is configured, which reads as allowed.

    `fresh` skips the cached answer and asks the provider now (the answer is
    still cached for later callers). Onboarding mail uses it so a plan bought a
    few seconds ago is never read as the Free plan it replaced."""
    if not org_id and not user_id:
        return None
    key = (org_id or "", user_id or "")
    hit = _cache.get(key)
    if hit and not fresh and monotonic() < hit[0]:
        return hit[1]
    snapshot = await (_lookup(org_id, user_id) if org_id else _lookup_solo(user_id))
    ttl = (
        UNAVAILABLE_CACHE_SECONDS
        if snapshot is not None and snapshot.source == SOURCE_UNAVAILABLE
        else CACHE_SECONDS
    )
    # A slower read started before checkout must not replace a newer refresh.
    current = _cache.get(key)
    if current is not None and current is not hit and not fresh:
        return current[1]
    _cache[key] = (monotonic() + ttl, snapshot)
    _cache.move_to_end(key)
    if len(_cache) > 4096:
        _cache.popitem(last=False)
    return snapshot


async def _fetch_user_org_ids(user_id: str) -> tuple[str, ...] | None:
    settings = get_settings()
    if not settings.clerk_secret_key:
        return ()
    base = settings.clerk_api_url.rstrip("/")
    user = quote(user_id, safe="")
    try:
        async with httpx.AsyncClient(timeout=2.0) as client, asyncio.timeout(2.0):
            body = await _read(
                client,
                f"{base}/v1/users/{user}/organization_memberships?limit=100",
                settings.clerk_secret_key,
            )
        data = body["data"]
        if not isinstance(data, list):
            raise ValueError("expected a membership list")
        ids = {
            m["organization"]["id"]
            for m in data
            if isinstance(m, dict)
            and isinstance(m.get("organization"), dict)
            and isinstance(m["organization"].get("id"), str)
        }
        return tuple(sorted(ids))
    except (KeyError, TypeError, httpx.HTTPError, httpx.InvalidURL, ValueError, TimeoutError):
        return None


async def user_org_ids(user_id: str, *, fresh: bool = False) -> tuple[str, ...] | None:
    """The Clerk organizations this person belongs to; None when Clerk did not answer.

    Without a Clerk key nothing can be known about memberships: (). `fresh`
    skips the cached answer (see `lookup`).
    """
    hit = _member_cache.get(user_id)
    if hit and not fresh and monotonic() < hit[0]:
        return hit[1]
    ids = await _fetch_user_org_ids(user_id)
    ttl = UNAVAILABLE_CACHE_SECONDS if ids is None else CACHE_SECONDS
    _member_cache[user_id] = (monotonic() + ttl, ids)
    _member_cache.move_to_end(user_id)
    if len(_member_cache) > 4096:
        _member_cache.popitem(last=False)
    return ids


def _answer(snapshot: Snapshot | None, key: str) -> bool | None:
    if snapshot is None:
        return True  # no provider configured: nothing is withheld
    if key in snapshot.allowed:
        return True
    if snapshot.source == SOURCE_UNAVAILABLE and key not in snapshot.deny:
        return None
    return False


async def _via_orgs(user_id: str, key: str) -> bool | None:
    """Whether any organization this person belongs to grants them `key`."""
    org_ids = await user_org_ids(user_id)
    if org_ids is None:
        return None
    unknown = False
    for org_id in org_ids:
        answer = _answer(await lookup(org_id, user_id), key)
        if answer is True:
            return True
        unknown = unknown or answer is None
    return None if unknown else False


async def check_feature(org_id: str | None, user_id: str | None, key: str) -> bool | None:
    """True or False when the answer is known, None when it is not.

    None means a configured provider did not answer (an organization's or a
    person's) and did not explicitly grant or deny the feature. Routes refuse
    it; workers that send mail leave it for the next pass. With no provider
    configured an organization keeps everything.

    A person outside an organization's session (no org_id) also gets email and
    text alerts (MEMBER_KEYS) from any paying organization they belong to, so
    an organization member keeps alerts on their own private watch lists.
    """
    if key not in KEYS:
        raise ValueError("unknown feature key")
    if not org_id and not user_id:
        return False
    answer = _answer(await lookup(org_id, user_id), key)
    if answer is not True and not org_id and user_id and key in MEMBER_KEYS:
        via = await _via_orgs(user_id, key)
        if via is True:
            return True
        if via is None:
            return None
    return answer


def workspace_parties(
    workspace: str | None, clerk_user_id: str | None = None
) -> tuple[str | None, str | None]:
    """(org_id, clerk user id) to check for mail owned by a workspace key.

    `org:<id>` checks the organization (and the member, when named); anything
    else is personal and checks the person, `user:<id>` naming them itself.
    """
    if workspace and workspace.startswith("org:"):
        return workspace[4:] or None, clerk_user_id
    if workspace and workspace.startswith("user:") and not clerk_user_id:
        return None, workspace[5:] or None
    return None, clerk_user_id


async def workspace_feature(
    workspace: str | None, clerk_user_id: str | None, key: str
) -> bool | None:
    """check_feature for the parties behind a workspace key (see workspace_parties).

    A key that names neither an organization nor a person (a tenant id an
    integration chose) has no plan behind it, so nothing is withheld: True.
    """
    parties = workspace_parties(workspace, clerk_user_id)
    if parties == (None, None):
        return True
    return await check_feature(*parties, key)


async def channel_gates(
    workspace: str | None, clerk_user_id: str | None, *, unknown_allows: bool = False
) -> dict[str, bool]:
    """{"email": bool, "sms": bool}: whether the plan behind this workspace and person
    includes alerts_email / alerts_sms. `unknown_allows` decides an unanswered lookup
    (the router routes it and checks again before sending; routes refuse it)."""
    out = {}
    for channel, key in (("email", "alerts_email"), ("sms", "alerts_sms")):
        known = await workspace_feature(workspace, clerk_user_id, key)
        out[channel] = unknown_allows if known is None else known
    return out


def enforced():
    return os.getenv("ENFORCE_ENTITLEMENTS", "").strip().lower() in {"1", "yes", "true"}


def not_entitled(feature_key: str, message: str | None = None) -> HTTPException:
    """The 403 a route returns when the caller's plan lacks a feature."""
    return HTTPException(
        403,
        detail={
            "code": "feature_not_entitled",
            "error": "feature_not_entitled",
            "feature": feature_key,
            "message": message or "Your plan does not include this feature.",
        },
    )


def unavailable(feature_key: str) -> HTTPException:
    """The 503 a route returns when the caller's plan could not be read."""
    return HTTPException(
        503,
        detail={
            "code": "entitlements_unavailable",
            "error": "entitlements_unavailable",
            "feature": feature_key,
            "message": "We could not check your plan just now. Try again in a minute.",
        },
        headers={"Retry-After": str(UNAVAILABLE_CACHE_SECONDS)},
    )


async def has_feature(
    org_id: str | None, user_id: str | None, key: str, *, enforce: bool = True
) -> bool:
    """Whether this person may use `key` now. Unknown raises 503 (see `unavailable`).

    `enforce=False` follows ENFORCE_ENTITLEMENTS: with it unset, a refusal is
    only logged and the answer is True.
    """
    answer = await check_feature(org_id, user_id, key)
    allowed = answer is True
    if answer is None and (enforce or enforced()):
        # The plan could not be read. Fail closed, but do not tell a paying
        # customer to upgrade: this is an outage, and a retry will answer.
        raise unavailable(key)
    if allowed or enforce or enforced():
        return allowed
    logger.warning(
        "entitlements.would_refuse",
        extra={"org_id": org_id, "user_id": user_id, "feature": key, "enforced": False},
    )
    return True


async def require_entitled(claims: dict, key: str, message: str | None = None) -> None:
    """Raise the plan 403 unless the signed-in caller has `key` (always enforced)."""
    if not await has_feature(active_org_id(claims), claims.get("sub"), key):
        raise not_entitled(key, message)


def require_feature(feature_key: str):
    if feature_key not in KEYS:
        raise ValueError("unknown feature key")

    async def check(request: Request, claims: Annotated[dict, Depends(get_clerk_claims)]):
        org_id, user_id = active_org_id(claims), claims["sub"]
        snapshot = await lookup(org_id, user_id)
        if snapshot is None:
            logger.debug("entitlements.unavailable", extra={"org_id": org_id, "user_id": user_id})
        elif feature_key not in snapshot.allowed:
            enforce = enforced()
            unknown = _answer(snapshot, feature_key) is None
            logger.warning(
                "entitlements.refused" if enforce else "entitlements.would_refuse",
                extra={
                    "org_id": org_id,
                    "user_id": user_id,
                    "route": request.scope["route"].path,
                    "feature": feature_key,
                    "source": snapshot.source,
                    "enforced": enforce,
                },
            )
            # An organization whose plan could not be read keeps reading (an
            # outage must not blank a paying workspace), but nothing that writes
            # or sends goes through until the plan answers.
            if enforce and unknown:
                if org_id and request.method in ("GET", "HEAD", "OPTIONS"):
                    return
                raise unavailable(feature_key)
            if enforce:
                raise HTTPException(
                    403, detail={"error": "feature_not_entitled", "feature": feature_key}
                )

    return check
