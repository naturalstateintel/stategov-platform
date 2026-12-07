"""Turning URLs into handles, and the free Wikidata source.

Ported from stategov-app src/server/social/discovery (url-recognizer.ts,
wikidata.ts). Discovery only proposes; the AI check and the review decide.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

import httpx

from .judge import STATE_FULL, Legislator

USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
X_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")

HOSTS = {
    "x.com": "x",
    "twitter.com": "x",
    "mobile.twitter.com": "x",
    "instagram.com": "instagram",
    "facebook.com": "facebook",
    "m.facebook.com": "facebook",
    "fb.com": "facebook",
    "tiktok.com": "tiktok",
}

RESERVED = {
    "x": {
        "home", "i", "search", "hashtag", "intent", "share", "messages", "notifications",
        "explore", "settings", "login", "status", "compose", "tos", "privacy",
    },
    "instagram": {"p", "reel", "reels", "explore", "stories", "accounts", "about", "directory", "tv"},
    "tiktok": {"video", "tag", "discover", "music", "foryou", "upload", "live", "search"},
    "facebook": {
        "sharer", "dialog", "login", "watch", "marketplace", "gaming", "help", "policies",
        "hashtag", "story.php", "photo.php", "permalink.php", "events", "groups", "settings",
    },
}


@dataclass(frozen=True)
class Handle:
    platform: str
    handle: str
    url: str


def recognize(raw: str) -> Handle | None:
    """A profile URL to (platform, lowercased handle, canonical URL), or None
    for anything that is not a bare profile page."""
    raw = raw.strip()
    if not raw:
        return None
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    try:
        u = urlparse(raw)
    except ValueError:
        return None
    host = (u.hostname or "").lower().removeprefix("www.")
    platform = HOSTS.get(host)
    if platform is None:
        return None
    segs = [s for s in u.path.split("/") if s]
    if platform == "facebook":
        if segs and segs[0].lower() == "profile.php":
            ident = (parse_qs(u.query).get("id") or [""])[0]
            if ident.isdigit():
                return Handle("facebook", ident, f"https://facebook.com/profile.php?id={ident}")
            return None
        if len(segs) != 1:
            return None
        seg = segs[0]
        if seg.lower() in RESERVED["facebook"] or not USERNAME_RE.match(seg):
            return None
        return Handle("facebook", seg.lower(), f"https://facebook.com/{seg.lower()}")
    if len(segs) != 1:
        return None
    first = segs[0]
    if platform == "tiktok":
        if not first.startswith("@"):
            return None
        first = first[1:]
    else:
        first = first.removeprefix("@")
    if first.lower() in RESERVED[platform]:
        return None
    if not (X_USERNAME_RE if platform == "x" else USERNAME_RE).match(first):
        return None
    h = first.lower()
    url = {
        "x": f"https://x.com/{h}",
        "instagram": f"https://instagram.com/{h}",
        "tiktok": f"https://tiktok.com/@{h}",
    }[platform]
    return Handle(platform, h, url)


# Wikidata properties for social handles.
WIKIDATA_PROPS = {"x": "P2002", "instagram": "P2003", "facebook": "P2013", "tiktok": "P7085"}
WIKIDATA_URL_FOR = {
    "x": "https://x.com/{}",
    "instagram": "https://instagram.com/{}",
    "facebook": "https://facebook.com/{}",
    "tiktok": "https://tiktok.com/@{}",
}


def clean_name(full_name: str) -> str:
    """Drop honorifics so the name matches the Wikidata label."""
    s = re.sub(
        r"\b(Rep\.?|Sen\.?|Representative|Senator|Dr\.?|Mr\.?|Mrs\.?|Ms\.?)\s+",
        "",
        full_name,
        flags=re.I,
    )
    return re.sub(r"\s+", " ", s).strip()


def build_sparql(leg: Legislator, platform: str) -> str:
    name = re.sub(r'["\\]', "", clean_name(leg.full_name))
    state = STATE_FULL.get(leg.jurisdiction, leg.jurisdiction).lower()
    prop = WIKIDATA_PROPS[platform]
    # A human with this exact label who held a position whose label names the
    # state. Legacy made the position optional; it is required here so a
    # same-named person elsewhere is never proposed.
    return "\n".join(
        [
            "SELECT ?person ?handle WHERE {",
            f'  ?person rdfs:label "{name}"@en .',
            "  ?person wdt:P31 wd:Q5 .",
            "  ?person wdt:P39 ?position . ?position rdfs:label ?posLabel .",
            f'  FILTER(LANG(?posLabel) = "en" && CONTAINS(LCASE(STR(?posLabel)), "{state}"))',
            f"  ?person wdt:{prop} ?handle .",
            "} LIMIT 5",
        ]
    )


def parse_wikidata(platform: str, data: object) -> list[Handle]:
    bindings = (((data or {}) if isinstance(data, dict) else {}).get("results") or {}).get(
        "bindings"
    )
    out: dict[str, Handle] = {}
    for row in bindings or []:
        value = ((row or {}).get("handle") or {}).get("value")
        if not isinstance(value, str) or not value.strip():
            continue
        h = recognize(WIKIDATA_URL_FOR[platform].format(value.strip().lstrip("@")))
        if h is not None:
            out[h.handle] = h
    return list(out.values())


async def wikidata_handles(
    client: httpx.AsyncClient, leg: Legislator, platform: str
) -> list[Handle]:
    r = await client.get(
        "https://query.wikidata.org/sparql",
        params={"format": "json", "query": build_sparql(leg, platform)},
        headers={
            "Accept": "application/sparql-results+json",
            "User-Agent": "StateGov-social-discovery/2.0 (https://stategov.io; admin@example.org)",
        },
        timeout=30,
    )
    r.raise_for_status()
    return parse_wikidata(platform, r.json())
