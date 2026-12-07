"""The AI steps, on OpenRouter with web search, using the social key only.

- `search_accounts` proposes profile URLs for one legislator (discovery).
- `verify_account` checks one handle against one legislator (the trust gate).

The two are separate calls on purpose: the model that proposes a handle is not
the one that confirms it. Prompts carry over the legacy app's verify-judge and
search-source (stategov-app src/server/social), which used a Claude agent with
WebFetch; here the model reads the web through OpenRouter's web search.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
# OpenRouter's usage.cost already includes the web search (measured
# 2026-10-26). This per-search price is only the fallback when a reply carries
# no cost, so the budget never counts a paid call as free.
WEB_SEARCH_USD = 0.02
VERIFY_CONFIDENCE_THRESHOLD = 0.7
ACCOUNT_TYPES = ("official", "campaign", "personal", "unknown")

STATE_FULL = {"AR": "Arkansas", "MS": "Mississippi"}
PLATFORM_LABEL = {"x": "X (Twitter)", "instagram": "Instagram", "facebook": "Facebook", "tiktok": "TikTok"}


@dataclass
class Legislator:
    full_name: str
    chamber: str | None
    district: str | None
    party: str | None
    jurisdiction: str


@dataclass
class Verdict:
    belongs: bool
    account_type: str
    confidence: float
    evidence: str
    sources: list[str] = field(default_factory=list)


@dataclass
class CallResult:
    content: str
    cost_usd: float
    citations: list[str]


class JudgeError(Exception):
    """The call failed or returned something unusable. Not a verdict.
    `cost_usd` is what the failed call still cost, so the budget counts it."""

    def __init__(self, message: str, cost_usd: float = 0.0):
        super().__init__(message)
        self.cost_usd = cost_usd


def _role(chamber: str | None) -> str:
    c = (chamber or "").lower()
    if c in ("s", "senate"):
        return "State Senator"
    if c in ("h", "house"):
        return "State Representative"
    return "state legislator"


def describe(leg: Legislator) -> str:
    parts = [
        leg.full_name,
        _role(leg.chamber),
        STATE_FULL.get(leg.jurisdiction, leg.jurisdiction),
        f"district {leg.district}" if leg.district else "",
        f"({leg.party})" if leg.party else "",
    ]
    return ", ".join(p for p in parts if p)


def build_verify_prompt(leg: Legislator, platform: str, handle: str, url: str) -> str:
    st = STATE_FULL.get(leg.jurisdiction, leg.jurisdiction)
    return "\n".join(
        [
            "You verify whether a social-media account belongs to a specific named state "
            "legislator. Trust is paramount: a wrong match attributes someone else's posts to "
            "this official, so REJECT BY DEFAULT when unsure.",
            "",
            f"THE LEGISLATOR: {describe(leg)}",
            f"THE ACCOUNT TO CHECK: {PLATFORM_LABEL.get(platform, platform)} {url} (handle @{handle})",
            "",
            "TASK: Search the web for this account and this legislator. Decide if the account is "
            "operated by or officially represents THIS legislator. Strong evidence: the profile's "
            f"name or bio states the office, the {st} district, State Representative or Senator, "
            "or links to an official page; or an official, campaign or legislature page, or a "
            "news report, links to this exact handle. Weak: a generic name with no office, a "
            "different person, a parody or fan account, a constituent, a handle you cannot find.",
            "",
            "Return ONLY a JSON object, no prose, no code fence:",
            '{"belongs": true|false, "accountType": "official"|"campaign"|"personal"|"unknown", '
            '"confidence": 0..1, "evidence": "...", "sources": ["https://..."]}',
            "- belongs: true ONLY if you are confident it is this legislator's own, official or "
            "campaign account. Otherwise false.",
            "- confidence: how sure you are. Use below 0.7 when the evidence is suggestive but not "
            "conclusive; a person will review it.",
            "- evidence: ONE or two sentences on what you saw, e.g. \"Bio reads 'State Rep, AR "
            "District 12' and links to arkleg.state.ar.us\".",
            "- sources: the URLs of the pages you saw that evidence on. Only pages you actually "
            "read in your search results.",
        ]
    )


def build_search_prompt(leg: Legislator, platform: str) -> str:
    label = PLATFORM_LABEL.get(platform, platform)
    return "\n".join(
        [
            f"Find the OFFICIAL {label} profile URL for this person: {describe(leg)}.",
            "Search the web. Look for their own official, campaign or personal account, NOT a fan "
            "page, a news mention, or a different person with the same name.",
            "Return ONLY profile page URLs (e.g. https://x.com/<handle>), not post URLs. If you "
            "cannot confidently find an account, return an empty list; that is the right answer "
            "when unsure.",
            'Return ONLY a JSON object, no prose, no code fence: {"urls": ["https://..."]}',
        ]
    )


async def _call(
    client: httpx.AsyncClient,
    api_key: str,
    model: str,
    prompt: str,
    max_tokens: int,
    web_results: int = 5,
) -> CallResult:
    if not api_key:
        raise JudgeError("no key")
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "plugins": [{"id": "web", "max_results": web_results}],
        "usage": {"include": True},
        "max_tokens": max_tokens,
        "temperature": 0,
        "provider": {"data_collection": "deny"},
    }
    try:
        r = await client.post(
            OPENROUTER_URL,
            headers={"Authorization": f"Bearer {api_key}", "X-Title": "StateGov legislator social"},
            json=body,
            timeout=180,
        )
    except httpx.HTTPError as e:
        raise JudgeError(f"transport: {type(e).__name__}") from e
    try:
        data = r.json()
    except ValueError as e:
        raise JudgeError(f"HTTP {r.status_code}, unparseable body") from e
    usage = data.get("usage") or {}
    cost = float(usage.get("cost") or 0)
    if cost <= 0:
        searches = int((usage.get("server_tool_use_details") or {}).get("web_search_requests") or 0)
        cost = max(searches, 1) * WEB_SEARCH_USD if r.status_code == 200 else 0.0
    if r.status_code != 200 or not data.get("choices"):
        err = (data.get("error") or {}).get("message") or f"HTTP {r.status_code}"
        raise JudgeError(str(err)[:300], cost)
    msg = data["choices"][0].get("message") or {}
    citations = [
        a["url_citation"]["url"]
        for a in (msg.get("annotations") or [])
        if isinstance(a, dict) and isinstance(a.get("url_citation"), dict) and a["url_citation"].get("url")
    ]
    return CallResult(msg.get("content") or "", cost, citations)


def parse_json_object(content: str) -> dict[str, Any]:
    s = content.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.S)
    if fence:
        s = fence.group(1)
    else:
        start, end = s.find("{"), s.rfind("}")
        if start < 0 or end <= start:
            raise JudgeError("no JSON object in reply")
        s = s[start : end + 1]
    try:
        obj = json.loads(s)
    except json.JSONDecodeError as e:
        raise JudgeError("reply JSON did not parse") from e
    if not isinstance(obj, dict):
        raise JudgeError("reply JSON is not an object")
    return obj


def _http_urls(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    out = []
    for v in values:
        if isinstance(v, str) and urlparse(v.strip()).scheme in ("http", "https"):
            out.append(v.strip())
    return out


def parse_verdict(obj: dict[str, Any]) -> Verdict:
    """Strict: anything but a literal true is not a match (reject by default)."""
    raw_conf = obj.get("confidence")
    conf = float(raw_conf) if isinstance(raw_conf, int | float) and not isinstance(raw_conf, bool) else 0.0
    atype = obj.get("accountType")
    return Verdict(
        belongs=obj.get("belongs") is True,
        account_type=atype if atype in ACCOUNT_TYPES else "unknown",
        confidence=max(0.0, min(1.0, conf)),
        evidence=obj.get("evidence").strip() if isinstance(obj.get("evidence"), str) else "",
        sources=_http_urls(obj.get("sources")),
    )


def decide(v: Verdict) -> str:
    """verified / rejected / held, from one verdict.

    Same bar as the legacy app (belongs and confidence >= 0.7, with evidence),
    plus at least one source URL. A belongs=false verdict is rejected (reject by
    default). A match below the bar, or one without evidence, waits for a person.
    """
    if not v.belongs:
        return "rejected"
    if v.confidence >= VERIFY_CONFIDENCE_THRESHOLD and v.evidence and v.sources:
        return "verified"
    return "held"


async def verify_account(
    client: httpx.AsyncClient,
    api_key: str,
    model: str,
    leg: Legislator,
    platform: str,
    handle: str,
    url: str,
) -> tuple[Verdict, CallResult]:
    res = await _call(client, api_key, model, build_verify_prompt(leg, platform, handle, url), 1500)
    try:
        verdict = parse_verdict(parse_json_object(res.content))
    except JudgeError as e:
        raise JudgeError(str(e), res.cost_usd) from e
    return verdict, res


async def search_accounts(
    client: httpx.AsyncClient, api_key: str, model: str, leg: Legislator, platform: str
) -> tuple[list[str], CallResult]:
    # Three results find a profile as well as five at about a third of the cost.
    res = await _call(client, api_key, model, build_search_prompt(leg, platform), 800, web_results=3)
    try:
        urls = _http_urls(parse_json_object(res.content).get("urls"))
    except JudgeError as e:
        raise JudgeError(str(e), res.cost_usd) from e
    return urls, res
