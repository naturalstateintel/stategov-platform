"""Discovery adapters: list a body's documents on one platform (plan 2.3).

An adapter answers one question for one registry source: which documents does
this body have posted, and where? It returns ``DocRef`` rows and downloads
nothing. Reading a document and turning it into a meeting record is the
extractor's job (WS6), and deciding when to ask is the scheduler's (WS4).

Every request goes through the polite client the caller passes in
(``store.crawler_client()`` in production), so host limits, robots.txt, the
cache and the kill switches apply. Adapters are async because that client is.

    adapter = adapters.get("thrillshare")
    refs = await adapter.list_documents(BodySource.of(body, source), since, http)
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol

import httpx

if TYPE_CHECKING:
    from ..registry.schema import Body, Source

# What a document is to the meeting record. Matches the registry's source roles
# that name a document (schema.SourceRole), not the ones that name a page.
ROLES = frozenset({"agenda", "minutes", "packet", "journal", "video", "ordinance"})


@dataclass(frozen=True)
class DocRef:
    """One posted document, as the platform lists it."""

    # The address a reader would open (the platform's own link).
    url: str
    # The address to download from; the same as ``url`` unless the platform
    # serves the file from elsewhere.
    fetch_url: str
    role: str
    # Stable id for the document on its platform, so a re-listing matches the
    # same file even when its title or folder changes.
    external_key: str
    meeting_date_hint: date | None = None
    title: str | None = None
    posted_at: datetime | None = None
    size_hint: int | None = None

    def __post_init__(self) -> None:
        if self.role not in ROLES:
            raise ValueError(f"unknown document role {self.role!r}")


@dataclass(frozen=True)
class BodySource:
    """What an adapter needs to know about one registry source."""

    body: str
    key: str
    url: str
    config: Mapping = field(default_factory=lambda: MappingProxyType({}))
    # The body's name, for logs and titles.
    name: str | None = None

    @classmethod
    def of(cls, body: Body, source: Source) -> BodySource:
        return cls(
            body=body.slug,
            key=source.key,
            url=source.url,
            config=MappingProxyType(dict(source.config)),
            name=body.name,
        )


class DiscoveryAdapter(Protocol):
    key: str
    # Bumped when the adapter would list a different set of documents for the
    # same site, so a change in what we hold can be traced to a code change.
    version: int

    async def list_documents(
        self, src: BodySource, since: date | None, http: httpx.AsyncClient
    ) -> list[DocRef]: ...


def registry() -> dict[str, DiscoveryAdapter]:
    from . import smartsites, thrillshare

    return {a.key: a for a in (thrillshare.ThrillshareAdapter(), smartsites.SmartSitesAdapter())}


def get(key: str) -> DiscoveryAdapter:
    adapters = registry()
    if key not in adapters:
        raise KeyError(f"no discovery adapter {key!r} (have: {sorted(adapters)})")
    return adapters[key]
