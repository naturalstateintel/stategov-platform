"""The "cited or not shown" contract, enforced in code (spec rule 3).

A model returns sentences, each naming the source ids it rests on. Here:
- ids that are not in the grounding are removed (a model cannot invent a
  source);
- a sentence left with no valid id is dropped;
- a sentence that states a number its cited sources do not contain is dropped
  (the cheapest, surest catch for a made-up amount, date or count);
- a sentence that quotes words its cited sources do not contain verbatim is
  dropped (no ghost quotes);
- the house style is applied (no em dashes).
If nothing survives, the caller shows nothing.
"""

from __future__ import annotations

import re

_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_WS_RE = re.compile(r"\s+")
_QUOTE_RE = re.compile(r"[\"“”]([^\"“”]{3,})[\"“”]")


def numbers_in(text: str) -> set[str]:
    out: set[str] = set()
    for raw in _NUMBER_RE.findall(text or ""):
        n = raw.replace(",", "").rstrip(".")
        if "." in n:
            n = n.rstrip("0").rstrip(".")
        out.add(n.lstrip("0") or "0")
    return out


def _norm(s: str) -> str:
    return _WS_RE.sub(" ", s.replace("\u2019", "'")).strip().lower()


def quotes_in(text: str) -> list[str]:
    return [q for q in _QUOTE_RE.findall(text or "") if q.strip()]


def clean_sentence(text: str) -> str:
    s = (text or "").replace("\u2014", ", ").replace("\u2013", "-")
    s = s.replace(" ,", ",")
    return _WS_RE.sub(" ", s).strip()


def check_sentences(
    raw: object,
    sources: dict[str, str],
    *,
    always_numbers: set[str] | None = None,
    max_sentences: int = 5,
    max_chars: int = 900,
) -> list[dict]:
    """Return the sentences that pass, as [{"text", "cites"}].

    `raw` is the model's `sentences` value: a list of {"text", "cites"}.
    `sources` maps each valid cite id to the text the model was shown for it.
    `always_numbers` are numbers any sentence may use (e.g. the bill number).
    """
    if not isinstance(raw, list):
        return []
    kept: list[dict] = []
    total = 0
    for item in raw:
        if not isinstance(item, dict):
            continue
        text = clean_sentence(str(item.get("text") or ""))
        cites_in = item.get("cites") or []
        if not text or not isinstance(cites_in, list):
            continue
        cites: list[str] = []
        for c in cites_in:
            cid = str(c).strip().strip("[]")
            if cid in sources and cid not in cites:
                cites.append(cid)
        if not cites:
            continue  # an uncited claim never ships
        allowed = set(always_numbers or ())
        for cid in cites:
            allowed |= numbers_in(sources[cid])
        if not numbers_in(text) <= allowed:
            continue  # states a number its sources do not
        cited_text = _norm(" ".join(sources[c] for c in cites))
        if any(_norm(q) not in cited_text for q in quotes_in(text)):
            continue  # quotes words its sources do not contain
        if total + len(text) > max_chars:
            break  # whole sentences only, never cut mid-claim
        kept.append({"text": text, "cites": cites})
        total += len(text) + 1
        if len(kept) >= max_sentences:
            break
    return kept
