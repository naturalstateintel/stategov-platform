"""First-touch campaign attribution sanitization, storage, and display masking.

Untrusted analytics metadata only: never used for authorization, entitlements,
pricing, or referrals. Raw click IDs (fbclid, gclid) are always masked before
writing to logs or internal alert emails.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .clerk_admin import (
    ClerkError,
    ClerkNotConfiguredError,
    clerk_update_user_public_metadata,
    clerk_user,
)

logger = logging.getLogger(__name__)

ALLOWED_KEYS: tuple[str, ...] = (
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_content",
    "utm_term",
    "fbclid",
    "gclid",
    "ref",
    "src",
    "landing_path",
    "referrer_host",
)
CLICK_ID_KEYS: frozenset[str] = frozenset({"fbclid", "gclid"})
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_ACQ_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
MAX_VALUE_LEN = 200


def _clean_value(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return _CONTROL_RE.sub("", raw).strip()[:MAX_VALUE_LEN]


def sanitize_attribution(raw: Any) -> dict[str, str]:
    """Keep only non-empty allowlisted flat string keys."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key in ALLOWED_KEYS:
        val = _clean_value(raw.get(key))
        if val:
            out[key] = val
    return out


def sanitize_acquisition(raw: Any) -> str | None:
    """Keep a safe allowlisted campaign slug, else None."""
    val = _clean_value(raw).lower()
    if val and _ACQ_RE.fullmatch(val):
        return val
    return None


def mask_for_display(attr: dict[str, str]) -> dict[str, str]:
    """Mask raw click IDs so logs and emails never carry raw fbclid/gclid values."""
    out: dict[str, str] = {}
    for key in ALLOWED_KEYS:
        val = attr.get(key)
        if not val:
            continue
        if key in CLICK_ID_KEYS:
            out[key] = "present (redacted)"
        else:
            out[key] = val
    return out


def summarize_source(attr: dict[str, str], sg_acquisition: str | None = None) -> str:
    """Concise human-readable signup source label (never includes raw click IDs)."""
    utm_source = attr.get("utm_source", "")
    utm_campaign = attr.get("utm_campaign", "")
    utm_medium = attr.get("utm_medium", "")
    ref = attr.get("ref", "")
    src = attr.get("src", "")
    referrer_host = attr.get("referrer_host", "")
    has_fbclid = bool(attr.get("fbclid"))
    has_gclid = bool(attr.get("gclid"))

    parts: list[str] = []
    if utm_source:
        label = utm_source
        if utm_campaign:
            label = f"{label} / {utm_campaign}"
        elif utm_medium:
            label = f"{label} / {utm_medium}"
        parts.append(label)
    elif has_fbclid:
        parts.append("meta")
    elif has_gclid:
        parts.append("google")
    elif sg_acquisition:
        parts.append(sg_acquisition)
    elif src:
        parts.append(src)
    elif referrer_host:
        parts.append(f"organic ({referrer_host})")

    if has_fbclid and "fbclid" not in " ".join(parts).lower():
        parts.append("fbclid")
    if has_gclid and "gclid" not in " ".join(parts).lower():
        parts.append("gclid")
    if ref:
        parts.append(f"ref={ref}")

    if not parts:
        return "direct"
    return " · ".join(parts)


async def record_first_touch(
    db: AsyncSession,
    clerk_user_id: str,
    *,
    attribution: dict[str, str],
    sg_acquisition: str | None,
    captured_via: str,
) -> tuple[bool, str]:
    """Persist first-touch attribution immutably. Returns (inserted, source_summary)."""
    clean_attr = sanitize_attribution(attribution)
    clean_acq = sanitize_acquisition(sg_acquisition)
    summary = summarize_source(clean_attr, clean_acq)
    inserted = await db.scalar(
        text(
            """
            INSERT INTO user_attributions
                (clerk_user_id, sg_acquisition, attribution, source_summary, captured_via)
            VALUES (:uid, :acq, CAST(:attr AS jsonb), :summary, :via)
            ON CONFLICT (clerk_user_id) DO NOTHING
            RETURNING clerk_user_id
            """
        ),
        {
            "uid": clerk_user_id,
            "acq": clean_acq,
            "attr": json.dumps(clean_attr, sort_keys=True),
            "summary": summary,
            "via": captured_via,
        },
    )
    return inserted is not None, summary


async def sync_clerk_public_attribution(
    clerk_user_id: str,
    *,
    attribution: dict[str, str],
    sg_acquisition: str | None,
    existing_public_metadata: dict[str, Any] | None = None,
) -> bool:
    """Copy first-touch attribution into Clerk public_metadata without overwriting an existing value."""
    clean_attr = sanitize_attribution(attribution)
    clean_acq = sanitize_acquisition(sg_acquisition)
    if not clean_attr and not clean_acq:
        return False
    public_meta = existing_public_metadata
    if public_meta is None:
        try:
            user = await clerk_user(clerk_user_id)
            public_meta = user.get("public_metadata") if isinstance(user.get("public_metadata"), dict) else {}
        except (ClerkError, ClerkNotConfiguredError):
            return False
    if not isinstance(public_meta, dict):
        public_meta = {}
    patch: dict[str, Any] = {}
    if clean_attr and not public_meta.get("attribution"):
        patch["attribution"] = clean_attr
    if clean_acq and not public_meta.get("sg_acquisition"):
        patch["sg_acquisition"] = clean_acq
    if not patch:
        return False
    try:
        await clerk_update_user_public_metadata(clerk_user_id, patch)
        return True
    except (ClerkError, ClerkNotConfiguredError) as exc:
        logger.warning(
            "attribution: clerk public_metadata sync skipped for %s (%s)",
            clerk_user_id,
            type(exc).__name__,
        )
        return False
