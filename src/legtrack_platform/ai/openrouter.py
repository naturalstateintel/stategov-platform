"""One OpenRouter chat call that also reports what it cost.

`usage: {include: true}` makes OpenRouter return the billed cost in USD with
the response, which is what the weekly budgets are measured in. When a reply
carries no cost (it should not happen), the cost is estimated from the token
counts at the model's list price so the ledger never under-counts to zero.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import httpx

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

# USD per token (prompt, completion). Fallback only; see module doc. Unknown
# models are priced at Sonnet rates so an estimate errs high.
_PRICES: dict[str, tuple[float, float]] = {
    "anthropic/claude-haiku-5.5": (0.10e-6, 0.50e-6),
    "anthropic/claude-sonnet-5.5": (2.0e-6, 10.0e-6),
}
_DEFAULT_PRICE = (2.0e-6, 10.0e-6)


def price(model: str) -> tuple[float, float]:
    return _PRICES.get(model, _DEFAULT_PRICE)


def estimate_cost(model: str, prompt_chars: int, max_completion_tokens: int) -> float:
    """Upper-bound cost of one call, for the before-call budget check.
    ~3.5 characters per token for English legislative text, rounded up."""
    p_in, p_out = price(model)
    return (prompt_chars / 3.0) * p_in + max_completion_tokens * p_out


@dataclass(frozen=True)
class ChatResult:
    content: str
    cost_usd: float
    prompt_tokens: int
    completion_tokens: int


class OpenRouterError(RuntimeError):
    """A failed call. `cost_usd` is 0: OpenRouter bills only completed calls."""


async def chat(
    client: httpx.AsyncClient,
    *,
    api_key: str,
    model: str,
    system: str,
    user: str,
    max_tokens: int,
    json_mode: bool = True,
    timeout_s: float = 90.0,
) -> ChatResult:
    payload: dict = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0,
        "max_tokens": max_tokens,
        "usage": {"include": True},
        "reasoning": {"enabled": False},
        "provider": {"data_collection": "deny"},
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    try:
        resp = await client.post(
            OPENROUTER_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
            timeout=httpx.Timeout(timeout_s, connect=15.0),
        )
    except httpx.HTTPError as exc:
        raise OpenRouterError(f"transport: {type(exc).__name__}") from exc
    if resp.status_code != 200:
        # Status only: the body can echo request details, never the key, but
        # there is no reason to log it.
        raise OpenRouterError(f"http {resp.status_code}")
    try:
        body = resp.json()
        content = body["choices"][0]["message"]["content"] or ""
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise OpenRouterError("malformed response") from exc
    usage = body.get("usage") or {}
    p_tok = int(usage.get("prompt_tokens") or 0)
    c_tok = int(usage.get("completion_tokens") or 0)
    cost = usage.get("cost")
    if not isinstance(cost, (int, float)):
        p_in, p_out = price(model)
        cost = p_tok * p_in + c_tok * p_out
    return ChatResult(content=content, cost_usd=float(cost), prompt_tokens=p_tok, completion_tokens=c_tok)


def last_json_object(content: str) -> dict:
    """The last JSON object in a reply (a model that corrects itself after a
    first answer: the final one wins). Raises ValueError when there is none."""
    decoder = json.JSONDecoder()
    found = None
    i = content.find("{")
    while i != -1:
        try:
            obj, end = decoder.raw_decode(content, i)
        except ValueError:
            i = content.find("{", i + 1)
            continue
        if isinstance(obj, dict):
            found = obj
        i = content.find("{", end)
    if found is None:
        raise ValueError("model did not return a JSON object")
    return found
