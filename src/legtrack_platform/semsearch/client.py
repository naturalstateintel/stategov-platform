"""Query-time embedding client — calls the auth-gated embed endpoint that
fronts Samson's GPU (Tailscale Funnel → local proxy → ollama /api/embed).

Query-time only: corpus embedding happens ON Samson (the indexer embeds
locally and pushes vectors in). If Samson is unreachable the caller returns
503 and the app's omni-search aggregator degrades that provider to keyword —
never an error page (specs/omni-semantic-search.md, answer #1).

Two latency savers for global search's 1.5 s caller budget: one keep-alive
HTTP client per event loop (no TLS/TCP setup per call), and an in-process LRU
of query vectors (the embedder is deterministic, and typeahead repeats).
"""

from __future__ import annotations

import asyncio
import math
from array import array
from collections import OrderedDict

import httpx

from ..config import get_settings
from .spec import EMBED_DIMS, query_prefix


class EmbedUnavailableError(RuntimeError):
    """Embed endpoint unconfigured, unreachable, or returned garbage."""


# float32 arrays: 4 KB per 1024-dim vector, so the full cache is about 4 MB.
CACHE_SIZE = 1024
_cache: OrderedDict[tuple[str, str, str], array] = OrderedDict()
_client: tuple[asyncio.AbstractEventLoop, httpx.AsyncClient] | None = None


def http_client() -> httpx.AsyncClient:
    """Shared keep-alive client for service-to-service calls. Bound to the
    running loop (an httpx pool can't cross loops); callers pass a per-request
    timeout."""
    global _client
    loop = asyncio.get_running_loop()
    if _client is None or _client[0] is not loop or _client[1].is_closed:
        _client = (loop, httpx.AsyncClient(timeout=10.0))
    return _client[1]


async def embed_query(text: str) -> list[float]:
    """Embed one query string. Raises EmbedUnavailableError on ANY failure —
    the caller maps it to a 503 so the app can degrade honestly."""
    settings = get_settings()
    if not settings.embed_endpoint_url or not settings.embed_endpoint_token:
        raise EmbedUnavailableError("embed endpoint not configured")
    model = settings.embed_model
    key = (settings.embed_endpoint_url, model, text)
    if (hit := _cache.get(key)) is not None:
        _cache.move_to_end(key)
        return hit.tolist()
    payload = {"model": model, "input": [query_prefix(model) + text]}
    try:
        resp = await http_client().post(
            f"{settings.embed_endpoint_url.rstrip('/')}/api/embed",
            json=payload,
            headers={"Authorization": f"Bearer {settings.embed_endpoint_token}"},
            timeout=settings.embed_query_timeout_s,
        )
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise EmbedUnavailableError(f"embed endpoint failed: {exc}") from exc

    embeddings = data.get("embeddings")
    if (
        not isinstance(embeddings, list)
        or len(embeddings) != 1
        or not isinstance(embeddings[0], list)
        or len(embeddings[0]) != EMBED_DIMS
        or not all(
            isinstance(x, (int, float)) and math.isfinite(x)
            for x in embeddings[0]
        )
    ):
        raise EmbedUnavailableError("embed endpoint returned a malformed vector")
    # Stored as float32 and returned from the store, so a cache hit and a
    # miss give the caller the same vector.
    _cache[key] = array("f", (float(x) for x in embeddings[0]))
    if len(_cache) > CACHE_SIZE:
        _cache.popitem(last=False)
    return _cache[key].tolist()
