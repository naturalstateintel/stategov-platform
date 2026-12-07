"""Every OpenRouter request asks for providers that do not collect prompts
(`provider.data_collection: "deny"`), so none of our text is retained or
trained on downstream. OpenRouter is answered by httpx.MockTransport."""

from __future__ import annotations

import json

import httpx

from legtrack_platform.ai import openrouter
from legtrack_platform.docket import summarize
from legtrack_platform.docket.extract.grounded import OPENROUTER_URL, ModelClient, ModelConfig
from legtrack_platform.social import judge

DENY = {"data_collection": "deny"}


def _transport(seen: list[dict]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}], "usage": {"cost": 0.0}})

    return httpx.MockTransport(handler)


async def test_platform_openrouter_calls_deny_data_collection():
    seen: list[dict] = []
    async with httpx.AsyncClient(transport=_transport(seen)) as client:
        await openrouter.chat(client, api_key="k", model="m", system="s", user="u", max_tokens=10)
        await summarize._chat(client, "k", "m", "s", "u")
        await judge._call(client, "k", "m", "p", 10)
    assert [body["provider"] for body in seen] == [DENY, DENY, DENY]


def test_docket_extract_denies_data_collection_on_openrouter_only():
    def payload(base_url: str) -> dict:
        cfg = ModelConfig(base_url=base_url, model="m", api_key="k", response_format="json_object")
        return ModelClient(cfg, httpx.AsyncClient())._payload("s", "u")

    assert payload(OPENROUTER_URL)["provider"] == DENY
    assert "provider" not in payload("http://localhost:8000/v1")
