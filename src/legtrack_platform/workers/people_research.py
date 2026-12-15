"""Bounded public-witness research (Public scope only).

Input: one hearing self-introduction ("Jane Doe, deputy director, DHS").

  Step 1  Deterministic DB lookup (exact / alias / nickname / phonetic /
          fuzzy) under the two-key rule. A repeat witness resolves here with
          zero network calls.
  Step 2  Privacy + anchor guardrail. External research runs ONLY when the
          stated org or title names a public / professional capacity. A bare
          name, or "concerned parent from Conway", never leaves the database:
          that witness stays hearing-local.
  Step 3  Pluggable searcher + verifier, restricted to authoritative sources
          (.gov, state registries, the org's own official domain). A claim is
          only accepted when its URL came back from the searcher, its excerpt
          names the person, and name + (org or title) agree with what was
          said at the hearing. Accepted claims write `person_evidence` with
          source_url + retrieved_at + excerpt; the ASR spelling becomes a
          `phonetic_asr` alias. Anything ambiguous stays hearing-local; no
          merge or new record is ever made on fewer than two matching keys.

No searcher is configured by default (`NullSearcher`), so in production this
worker cannot touch the web until ops wires one in deliberately.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Literal, Protocol
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession

from ..people_identity import (
    is_professional_anchor,
    name_match,
    normalize_name,
    org_matches,
    surname,
    title_matches,
)
from ..people_store import (
    add_alias,
    find_org,
    infer_kind,
    lookup_candidates,
    record_evidence,
    resolve_person,
    upsert_affiliation,
    upsert_org,
    upsert_person,
)

log = logging.getLogger(__name__)

MAX_QUERIES = 2
MAX_HITS = 8
SOURCE_TYPE = "public_web_research"

STATE_NAMES = {"AR": "Arkansas", "MS": "Mississippi"}

# Hosts that are authoritative regardless of the org: government and state
# registry domains. Everything else must be the stated org's own domain.
_GOV_SUFFIXES = (".gov", ".mil", ".state.ar.us", ".ar.us", ".ms.us", ".k12.ar.us")
_NEVER = (
    "linkedin.com",
    "facebook.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "tiktok.com",
    "youtube.com",
    "reddit.com",
    "wikipedia.org",
    "spokeo.com",
    "whitepages.com",
    "beenverified.com",
    "truepeoplesearch.com",
    "radaris.com",
    "mylife.com",
    "zoominfo.com",
)


@dataclass(frozen=True)
class SelfIntro:
    stated_name: str
    stated_org: str | None
    stated_title: str | None
    jurisdiction: str
    hearing_date: date | None = None


@dataclass(frozen=True)
class SearchHit:
    url: str
    title: str
    snippet: str


@dataclass(frozen=True)
class VerifiedClaim:
    canonical_name: str
    title: str | None
    org: str | None
    source_url: str
    excerpt: str
    source_date: date | None = None


class Searcher(Protocol):
    async def search(self, query: str, *, max_results: int) -> list[SearchHit]: ...


class Verifier(Protocol):
    """Reads authoritative hits and proposes claims. May be an LLM; the
    worker re-checks every claim deterministically before writing it."""

    async def verify(self, intro: SelfIntro, hits: list[SearchHit]) -> list[VerifiedClaim]: ...


class NullSearcher:
    async def search(self, query: str, *, max_results: int) -> list[SearchHit]:
        return []


_CAP_NAME = re.compile(r"\b([A-Z][a-zA-Z'\-]+(?:\s+[A-Z]\.?)?(?:\s+[A-Z][a-zA-Z'\-]+){1,2})\b")


class SnippetVerifier:
    """Deterministic default verifier: finds a capitalized full name in the
    hit title/snippet that matches the stated name, and requires the stated
    org or title to appear in the same text."""

    async def verify(self, intro: SelfIntro, hits: list[SearchHit]) -> list[VerifiedClaim]:
        out: list[VerifiedClaim] = []
        for hit in hits:
            text = f"{hit.title}. {hit.snippet}"
            for m in _CAP_NAME.finditer(text):
                cand = m.group(1)
                nm = name_match(intro.stated_name, [cand])
                if nm is None or nm.kind == "surname" or nm.score < 0.8:
                    continue
                org = (
                    intro.stated_org
                    if intro.stated_org and org_matches(intro.stated_org, [text])
                    else None
                )
                title = (
                    intro.stated_title
                    if intro.stated_title and _contains_words(text, intro.stated_title)
                    else None
                )
                if org is None and title is None:
                    continue
                out.append(
                    VerifiedClaim(cand, title, org, hit.url, _window(text, m.start(), m.end()))
                )
                break
        return out


def _contains_words(text: str, phrase: str) -> bool:
    words = [
        w for w in re.findall(r"[a-z]+", phrase.lower()) if w not in {"of", "the", "and", "for"}
    ]
    low = text.lower()
    return bool(words) and all(w in low for w in words)


def _window(text: str, start: int, end: int, pad: int = 160) -> str:
    return text[max(0, start - pad) : end + pad].strip()


def is_authoritative_url(url: str, official_hosts: set[str] = frozenset()) -> bool:
    """https only; government / state-registry hosts, or the org's own domain."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme != "https" or not host:
        return False
    if any(host == n or host.endswith("." + n) for n in _NEVER):
        return False
    if host.endswith(_GOV_SUFFIXES):
        return True
    return any(host == h or host.endswith("." + h) for h in official_hosts)


def _host(url: str | None) -> str | None:
    if not url:
        return None
    host = (urlsplit(url).hostname or "").lower()
    return host.removeprefix("www.") or None


Status = Literal[
    "resolved_db",  # step 1 hit, no network
    "verified_existing",  # web-verified, attached to an existing person
    "verified_new",  # web-verified, new canonical person created
    "skipped_private",  # guardrail: no public/professional anchor
    "hearing_local",  # researched but not conclusive / ambiguous
]


@dataclass
class ResearchOutcome:
    status: Status
    person_id: uuid.UUID | None = None
    canonical_name: str | None = None
    queries: list[str] = field(default_factory=list)
    evidence_ids: list[uuid.UUID] = field(default_factory=list)
    reason: str = ""

    @property
    def web_calls(self) -> int:
        return len(self.queries)


def build_queries(intro: SelfIntro) -> list[str]:
    state = STATE_NAMES.get(intro.jurisdiction.upper(), intro.jurisdiction)
    anchor = " ".join(p for p in (intro.stated_org, intro.stated_title) if p)
    qs = [f'"{intro.stated_name}" {anchor} {state}'.strip()]
    last = surname(normalize_name(intro.stated_name))
    if last and intro.stated_org:
        # Second query tolerates an ASR-mangled first name.
        qs.append(f'{last} "{intro.stated_org}" {intro.stated_title or ""} {state}'.strip())
    return qs[:MAX_QUERIES]


def accept_claim(intro: SelfIntro, claim: VerifiedClaim, hit_urls: set[str]) -> bool:
    """Deterministic re-check of a verifier claim: provenance + two keys."""
    if claim.source_url not in hit_urls:
        return False  # verifier may not invent sources
    nm = name_match(intro.stated_name, [claim.canonical_name])
    if nm is None or nm.kind == "surname" or nm.score < 0.8:
        return False
    if surname(normalize_name(claim.canonical_name)) not in normalize_name(claim.excerpt):
        return False  # the receipt must actually name the person
    org_key = bool(intro.stated_org and claim.org and org_matches(intro.stated_org, [claim.org]))
    title_key = bool(
        intro.stated_title and claim.title and title_matches(intro.stated_title, [claim.title])
    )
    return org_key or title_key


async def research_witness(
    db: AsyncSession,
    intro: SelfIntro,
    *,
    searcher: Searcher | None = None,
    verifier: Verifier | None = None,
    source: str = SOURCE_TYPE,
) -> ResearchOutcome:
    searcher = searcher or NullSearcher()
    verifier = verifier or SnippetVerifier()
    juris = intro.jurisdiction.upper()

    # Step 1: deterministic DB resolution. Zero network.
    res = await resolve_person(
        db, intro.stated_name, juris, stated_org=intro.stated_org, stated_title=intro.stated_title
    )
    if res.resolved:
        cand = next(c for c in res.candidates if c.person_id == res.person_id)
        if normalize_name(intro.stated_name) != normalize_name(
            cand.canonical_name
        ) and cand.match.kind in ("phonetic", "fuzzy"):
            await add_alias(db, cand.person_id, intro.stated_name, "phonetic_asr", source)
        return ResearchOutcome(
            "resolved_db", cand.person_id, cand.canonical_name, reason=f"db:{cand.match.kind}"
        )

    # Step 2: privacy + anchor guardrail.
    if not is_professional_anchor(intro.stated_org, intro.stated_title):
        return ResearchOutcome("skipped_private", reason="no public or professional anchor")

    # Step 3: bounded authoritative research.
    official_hosts: set[str] = set()
    known_org = await find_org(db, intro.stated_org, juris) if intro.stated_org else None
    if known_org is not None and (h := _host(known_org.official_url)):
        official_hosts.add(h)
    outcome = ResearchOutcome("hearing_local")
    hits: list[SearchHit] = []
    for q in build_queries(intro):
        outcome.queries.append(q)
        try:
            found = await searcher.search(q, max_results=MAX_HITS)
        except Exception:  # a flaky search provider must never break ingest
            log.warning("people_research: search failed", exc_info=True)
            found = []
        hits.extend(h for h in found if is_authoritative_url(h.url, official_hosts))
        if hits:
            break
    hits = hits[:MAX_HITS]
    if not hits:
        outcome.reason = "no authoritative source"
        return outcome

    retrieved_at = datetime.now(UTC)
    try:
        claims = await verifier.verify(intro, hits)
    except Exception:
        log.warning("people_research: verifier failed", exc_info=True)
        claims = []
    hit_urls = {h.url for h in hits}
    accepted = [c for c in claims if accept_claim(intro, c, hit_urls)]
    names = {normalize_name(c.canonical_name) for c in accepted}
    if len(names) != 1:
        outcome.reason = "no verified claim" if not names else "conflicting identities"
        return outcome

    claim = accepted[0]
    # Re-resolve under the verified spelling (catches an ASR typo of a person
    # we already know, now with the corrected name + org).
    res2 = await resolve_person(
        db,
        claim.canonical_name,
        juris,
        stated_org=claim.org or intro.stated_org,
        stated_title=claim.title or intro.stated_title,
    )
    org = None
    if claim.org or intro.stated_org:
        org = known_org or await upsert_org(db, claim.org or intro.stated_org, jurisdiction=juris)
    if res2.resolved:
        person_id = res2.person_id
        outcome.status = "verified_existing"
    else:
        namesakes = await lookup_candidates(db, claim.canonical_name, juris)
        if any(c.match.kind in ("exact", "alias", "nickname") for c in namesakes):
            # Someone with this name exists but the keys don't line up: never
            # guess a merge, never mint a duplicate.
            outcome.reason = "namesake exists without a second matching key"
            return outcome
        person, _ = await upsert_person(
            db,
            claim.canonical_name,
            primary_kind=infer_kind(
                claim.title or intro.stated_title, org.org_type if org else None
            ),
            jurisdiction=juris,
            verification_status="verified",
            source=source,
        )
        person_id = person.id
        outcome.status = "verified_new"
    outcome.person_id = person_id
    outcome.canonical_name = claim.canonical_name

    if normalize_name(intro.stated_name) != normalize_name(claim.canonical_name):
        await add_alias(db, person_id, intro.stated_name, "phonetic_asr", source)
    for c in accepted:
        if normalize_name(intro.stated_name) != normalize_name(c.canonical_name):
            outcome.evidence_ids.append(
                await record_evidence(
                    db,
                    person_id=person_id,
                    claim_kind="spelling",
                    claim_value={"heard": intro.stated_name, "canonical": c.canonical_name},
                    source_type=source,
                    source_url=c.source_url,
                    source_date=c.source_date,
                    excerpt=c.excerpt,
                    verification_state="verified",
                    retrieved_at=retrieved_at,
                )
            )
        outcome.evidence_ids.append(
            await record_evidence(
                db,
                person_id=person_id,
                claim_kind="role",
                claim_value={
                    "title": c.title,
                    "org": c.org,
                    "hearing_date": intro.hearing_date.isoformat() if intro.hearing_date else None,
                },
                source_type=source,
                source_url=c.source_url,
                source_date=c.source_date,
                excerpt=c.excerpt,
                verification_state="verified",
                retrieved_at=retrieved_at,
            )
        )
    if org is not None and claim.org:
        await upsert_affiliation(
            db,
            person_id=person_id,
            organization_id=org.id,
            rel_type="employee",
            role_title=claim.title,
            jurisdiction=juris,
            source_type=source,
            source_url=claim.source_url,
            observed_at=retrieved_at,
        )
    outcome.reason = "two keys verified against an authoritative source"
    return outcome
