"""Fetch + cache layer over the public-domain Arkansas Code.

HTML-primary with an RTF fallback per section: parse a title's HTML once, and for
any requested citation the HTML is missing a body for (the Title 26 case), parse
that title's RTF once and fall back to it. Both are cached per process so the
8-14 MB title files are fetched and parsed at most once per title per worker.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable

import httpx

from .corpus import (
    Section,
    html_url,
    parse_title_html,
    parse_title_rtf,
    rtf_url,
)

# async fetcher: url -> body text, or None if unavailable
Fetcher = Callable[[str], Awaitable[str | None]]


async def _httpx_fetch(url: str) -> str | None:
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        resp = await client.get(url)
        if resp.status_code != 200:
            return None
        return resp.text


class ArkansasCodeCorpus:
    """Lazily fetches + caches annotation-stripped Arkansas Code sections.

    Inject `fetch_html` / `fetch_rtf` in tests to stay offline.
    """

    def __init__(
        self,
        fetch_html: Fetcher | None = None,
        fetch_rtf: Fetcher | None = None,
    ) -> None:
        self._fetch_html = fetch_html or _httpx_fetch
        self._fetch_rtf = fetch_rtf or _httpx_fetch
        self._html_titles: dict[int, dict[str, Section]] = {}
        self._rtf_titles: dict[int, dict[str, Section]] = {}
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def _ensure_html(self, title: int) -> dict[str, Section]:
        if title in self._html_titles:
            return self._html_titles[title]
        async with self._locks[f"html:{title}"]:
            if title in self._html_titles:
                return self._html_titles[title]
            body = await self._fetch_html(html_url(title))
            parsed = parse_title_html(body) if body else {}
            self._html_titles[title] = parsed
            return parsed

    async def _ensure_rtf(self, title: int, want: set[str]) -> dict[str, Section]:
        cached = self._rtf_titles.get(title, {})
        missing = {c for c in want if c not in cached}
        if not missing:
            return cached
        async with self._locks[f"rtf:{title}"]:
            cached = self._rtf_titles.get(title, {})
            missing = {c for c in want if c not in cached}
            if not missing:
                return cached
            body = await self._fetch_rtf(rtf_url(title))
            recovered = parse_title_rtf(body, want=missing) if body else {}
            merged = {**cached, **recovered}
            self._rtf_titles[title] = merged
            return merged

    async def get_sections(self, citations: set[str]) -> dict[str, Section]:
        """Resolve a set of section-form citations to current statute text.

        HTML first; for citations the HTML lacks a usable body for, fall back to
        the RTF. Missing-everywhere citations are simply absent from the result.
        """
        by_title: dict[int, set[str]] = defaultdict(set)
        for cit in citations:
            try:
                by_title[int(cit.split("-")[0])].add(cit)
            except (ValueError, IndexError):
                continue

        out: dict[str, Section] = {}
        for title, want in by_title.items():
            html = await self._ensure_html(title)
            need_rtf: set[str] = set()
            for cit in want:
                sec = html.get(cit)
                if sec and sec.has_text:
                    out[cit] = sec
                else:
                    need_rtf.add(cit)  # missing, stub, repealed, or strip-failed
            if need_rtf:
                rtf = await self._ensure_rtf(title, need_rtf)
                for cit in need_rtf:
                    sec = rtf.get(cit)
                    if sec and sec.has_text:
                        out[cit] = sec
                    elif cit in html:
                        out[cit] = html[cit]  # keep the HTML status (repealed/stub) for honest messaging
        return out
