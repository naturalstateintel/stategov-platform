"""Plain-language titles and summaries for agenda items, written only from the source.

Rules:
- Procedural items and items whose posted text is thin keep the posted title
  (method "as_posted", summary null).
- The model sees only the item's posted title and text. Its output is checked
  twice. ``problems`` rejects any number, spelled-out count, vote or outcome
  word, relative date, or capitalized name that the source does not contain.
  Then a second model (``verify_model``) lists claims the source does not
  support. Any finding, or a failed check, throws the result away and the item
  stays "as_posted". That keeps a model slip from turning into a fact.
- Results are cached on the row by a hash of the input, so re-ingests only pay
  for items whose posted text changed. Failed calls are not cached and retry on
  the next run.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial

import httpx

from .store import sha256

log = logging.getLogger(__name__)

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
MIN_WORDS = 12

SYSTEM_PROMPT = """You rewrite local government agenda items in plain English for residents.

Use ONLY the agenda text you are given. Do not add facts, names, dates, numbers,
places, reasons, or effects that the text does not state. If the text does not
say why or how much, do not guess. Keep every dollar amount, address, and case
number exactly as written if you use it.

Be exact about what the text says:
- Name the action only as the text names it. If the text does not say what the
  body is asked to do (approve, recommend, accept), say it "will consider" the item.
  If the item is a presentation, introduction, recognition, or report, say the
  body "will hear" or "will receive" it instead.
- Keep the text's own verbs for money: an appropriation is not a transfer, a
  quote is not a contract.
- Do not say what a policy, plan, or program is about beyond the words of its
  title. Do not explain abbreviations the text does not explain.
- Give a person or company the role the text gives them ("prepared by",
  "submitted by", "on behalf of"). A name listed after an item with no role is not
  the item's provider, author, or vendor; leave it out.
- "And for Other Purposes" is legal boilerplate. Leave it out.
- Keep one thing as one thing: do not split a single plat, parcel, or project
  into two, and do not merge separate ones.
- Something "adopted by Ordinance No. X" or "approved under Resolution No. X"
  describes an earlier act, never the item being considered.
- Never say an item passed, failed, was approved, or how anyone voted.
- Do not count things ("two lots") unless the text gives the count.

Return JSON with two keys:
- "title": at most 12 words, sentence case, no ending period. Say what the item
  would do, the way a resident would say it to a neighbor, starting with a plain
  verb: "Rezone 2802 West Main Street", "Ban renewing the Flock Safety contract",
  "Pay the Boys & Girls Club for the third quarter", "Hear a report on the 2025
  audit". Use everyday verbs (buy, pay, hire, rezone, close, ban, set, hear), not
  legal or procedural ones (approve, adopt, authorize, consider, appropriate), and
  never a noun heading ("... prohibition", "... appropriation"). Keep what makes
  this item different from others like it: the street address or case number when
  the text gives one, the applicant of a rezoning that has no address (the name
  after "on behalf of" when there is one), and the
  company or group being paid or contracted. Say "land" or "property", never
  "certain realty". Use "pay" or "buy" only when the text says money is spent.
  For an appropriation, say "Spend $N on ..." with the amount and purpose it gives.
- "summary": 1 to 3 short sentences saying what the board or council is being asked to
  do. Call it by the name you are given (for example "The City Council"), never "the body".

Never use em dashes. Do not start with "This item"."""

# A long posted title that failed the full rewrite gets one more, smaller try:
# a short title alone has fewer claims to get wrong.
TITLE_PROMPT = """You write a short plain-English title for a local government agenda item.

Use ONLY the agenda text you are given. Do not add facts, names, dates, numbers,
places, reasons, or effects that the text does not state. Keep the text's own
words for the action and the matter. "And for Other Purposes" is legal
boilerplate; leave it out. Never say an item passed, failed, or was approved.

Return JSON with one key, "title": at most 12 words, sentence case, no ending
period. Say what the item would do, the way a resident would say it, starting with
a plain verb ("Rezone 2802 West Main Street", "Ban renewing the Flock Safety
contract"). Use everyday verbs, not approve, adopt, authorize, consider or
appropriate, and never a noun heading. Keep the street address or case number when
the text gives one. Never use em dashes."""

MAX_TITLE_WORDS = 12

VERIFY_PROMPT = """You check a plain-English rewrite of a local government agenda item against its source.
List every claim in the rewrite that the source does not state or that changes the source's
meaning: a wrong amount, party, place, date, or action; an invented reason or effect; an outcome
stated as decided; a count the source does not give; a role given to a person the source only
lists. An agenda lists items before the meeting, so saying the body "will consider", "will
hear", or "is being asked to" act on an item is correct framing, including for an
appropriation worded as already made. Naming a person the source lists as submitter
("submitted by") is correct. A title is a short label for what the item proposes: a title that
starts with a verb ("Rezone 2802 West Main Street", "Pay the club for the third quarter",
"Ban renewing the contract") names the proposed action, not a decision; never flag a title
for that wording. An appropriation "to fund" or "for the purchase of" something is a proposal to
spend that money on it, so a title "Spend $N on ...", "Buy ..." or "Pay for ..." states
the proposal correctly; never flag it as a payment already made. Do flag a title
that says money is paid or spent when the source states no spending. Do not flag rewording, simplification, or omission, and do not list anything you
conclude is acceptable. One short sentence per error, at most 5.
Return JSON: {"errors": ["short description", ...]}, with an empty list when the rewrite is faithful."""


@dataclass
class PlainText:
    title: str
    summary: str | None
    method: str  # ai_from_source | as_posted
    model: str | None
    input_sha: str


def input_sha(
    title: str, text: str | None, model: str, body_name: str = "", verify_model: str = ""
) -> str:
    parts = [title, text or "", model, body_name, SYSTEM_PROMPT]
    if verify_model:
        parts += [verify_model, VERIFY_PROMPT]
    return sha256(json.dumps(parts))


def source_sha(title: str, text: str | None) -> str:
    """Hash of what a plain title and summary are written from. Only a change
    here triggers a rewrite; a new model or prompt does not."""
    return sha256(json.dumps([title, text or ""]))


# Misspellings in the posted boilerplate that a rewrite must not repeat. The
# city's rezoning ordinances are titled "Rezoning Certain Reality"; the word
# meant is "realty" (real property). The posted title stays as written; only
# the text the model reads and is checked against is corrected.
SOURCE_TYPOS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(rezoning\s+certain\s+)reality\b", re.I), r"\1Realty"),
]
_TYPO_ECHO = re.compile(r"\bcertain\s+reality\b", re.I)


def fix_source_typos(s: str) -> str:
    for pat, repl in SOURCE_TYPOS:
        s = pat.sub(repl, s)
    return s


def repeats_source_typo(output: str) -> bool:
    return bool(_TYPO_ECHO.search(output))


def source_text(title: str, text: str | None) -> str:
    return fix_source_typos(f"Title as posted: {title}\n\nItem text as posted:\n{text or title}")


def is_thin(kind: str, title: str, text: str | None) -> bool:
    if kind == "procedural":
        return True
    return len((text or title).split()) < MIN_WORDS


_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")
_WORD = re.compile(r"[A-Za-z][A-Za-z'&.\-]*")

# Spelled-out counts and ordinals: "three lots", "second reading".
COUNT_WORDS = frozenset(
    [
        "one",
        "two",
        "three",
        "four",
        "five",
        "six",
        "seven",
        "eight",
        "nine",
        "ten",
        "eleven",
        "twelve",
        "thirteen",
        "fourteen",
        "fifteen",
        "sixteen",
        "seventeen",
        "eighteen",
        "nineteen",
        "twenty",
        "thirty",
        "forty",
        "fifty",
        "hundred",
        "thousand",
        "million",
        "billion",
        "dozen",
        "half",
        "quarter",
        "first",
        "second",
        "third",
        "fourth",
        "fifth",
        "sixth",
        "seventh",
        "eighth",
        "ninth",
        "tenth",
        "single",
        "double",
        "twice",
        "both",
    ]
)
# Words that report a decision or a tally. Agenda text describes what a body is
# asked to do, so a summary that says it passed or was unanimous invented that.
VOTE_WORDS = frozenset(
    [
        "votes",
        "voted",
        "unanimous",
        "unanimously",
        "passed",
        "passes",
        "failed",
        "fails",
        "denied",
        "rejected",
        "adopted",
        "tabled",
        "approved",
        "defeated",
        "carried",
        "overturned",
        "vetoed",
    ]
)
# A vote word is fine when the source uses the same root ("Approval and Passage").
_VOTE_ROOTS = (
    "unanim",
    "pass",
    "fail",
    "deni",
    "deny",
    "reject",
    "adopt",
    "tabl",
    "approv",
    "defeat",
    "carri",
    "overturn",
    "veto",
    "vot",
)
# Spelled numbers match their digits, so "1 time only" supports "one time".
_NUMBER_WORDS = {
    w: str(i)
    for i, w in enumerate(
        [
            "zero",
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "eleven",
            "twelve",
            "thirteen",
            "fourteen",
            "fifteen",
            "sixteen",
            "seventeen",
            "eighteen",
            "nineteen",
            "twenty",
        ]
    )
} | {"first": "1", "second": "2", "third": "3", "fourth": "4", "fifth": "5", "half": "\u00bd"}
# Street and direction abbreviations as agendas print them ("Chesty Puller DR").
_ABBREV = {
    "drive": "dr",
    "street": "st",
    "avenue": "ave",
    "road": "rd",
    "lane": "ln",
    "boulevard": "blvd",
    "highway": "hwy",
    "court": "ct",
    "parkway": "pkwy",
    "place": "pl",
    "circle": "cir",
    "north": "n",
    "south": "s",
    "east": "e",
    "west": "w",
}
# A sentence that reports a decision ("The ordinance was adopted"). Even when the
# source mentions an earlier adoption, a summary that states one in the passive
# too easily reads as this item's outcome, so it is never kept.
_DECIDED = re.compile(
    r"\b(?:was|were|is|are|been|has|have|had)\s+(?:\w+ly\s+)?"
    r"(?:adopted|approved|passed|denied|rejected|tabled|defeated|vetoed|carried|failed)\b",
    re.I,
)
# Relative dates the agenda cannot know relative to when it is read.
WHEN_WORDS = frozenset(["today", "tonight", "tomorrow", "yesterday"])


def _norm_number(n: str) -> str:
    n = n.replace(",", "").rstrip(".")
    # "$5,400.00" in the source and "$5,400" in the summary are the same amount.
    return n.rstrip("0").rstrip(".") if "." in n else n


def _numbers(s: str) -> set[str]:
    return {_norm_number(n) for n in _NUM.findall(s)}


def _bare(w: str) -> str:
    w = w.rstrip(".'-")
    return w[:-2] if w.lower().endswith("'s") else w


def _words(s: str) -> set[str]:
    out = set()
    for w in _WORD.findall(s):
        w = _bare(w).lower()
        out.add(w)
        out.update(p for p in re.split(r"[.&\-]", w) if p)
    return out


def problems(output: str, source: str, context: str = "", decisions: bool = False) -> list[str]:
    """Every fact-bearing token in ``output`` that ``source`` does not support.

    Checks numbers (amounts, counts, dates, case numbers), spelled-out counts,
    vote and outcome words, relative dates, and capitalized names. ``context``
    is text the model was also given (the body's name) and may repeat.
    ``decisions`` allows "was approved" style phrases, for text written after
    the meeting (a video recap); vote words still need their root in the source.
    """
    found: list[str] = []
    found += [f"source typo {m.group(0)}" for m in _TYPO_ECHO.finditer(output)]
    allowed = f"{source}\n{context}"
    nums = _numbers(allowed)
    found += [f"number {n}" for n in sorted(_numbers(output) - nums)]
    if not decisions:
        found += [f"decision {m.group(0)}" for m in _DECIDED.finditer(output)]
    known = _words(allowed)
    tokens = list(_WORD.finditer(output))
    for m in tokens:
        raw = _bare(m.group(0))
        low = raw.lower()
        parts = [p for p in re.split(r"[.&\-]", low) if p]
        if not low or low in known or (parts and all(p in known for p in parts)):
            continue
        if _ABBREV.get(low) in known:
            continue
        if low in _NUMBER_WORDS and _NUMBER_WORDS[low] in (
            nums | {c for c in allowed if c == "\u00bd"}
        ):
            continue
        if low in VOTE_WORDS and any(
            low.startswith(r) and any(k.startswith(r) for k in known) for r in _VOTE_ROOTS
        ):
            continue
        if low in COUNT_WORDS:
            found.append(f"count word {raw}")
        elif low in VOTE_WORDS:
            found.append(f"vote word {raw}")
        elif low in WHEN_WORDS:
            found.append(f"date word {raw}")
        elif raw[0].isupper():
            before = output[: m.start()].rstrip()
            starts_sentence = not before or before[-1] in ".!?:"
            # A capitalized sentence opener ("The", "Approve") is ordinary prose. Names that
            # open a sentence are still caught by their next capitalized word.
            if starts_sentence and not (len(raw) > 1 and raw.isupper()):
                continue
            found.append(f"name {raw}")
    return found


def grounded(output: str, source: str, context: str = "") -> bool:
    """True when ``output`` states nothing checkable that ``source`` lacks."""
    return not problems(output, source, context)


def _clean(s: str) -> str:
    s = s.replace("\u2014", ", ").replace("\u2013", "-")
    return " ".join(s.split()).strip()


class KeyRejected(httpx.HTTPError):
    """The key was refused (401 or 402) earlier in this run; no call was made."""


@dataclass
class KeyGuard:
    """Stops a run from calling OpenRouter again once its key is refused. A
    dead or empty-balance key otherwise costs one failed request per item."""

    lane: str = "production"
    dead_status: int | None = None
    skipped: int = 0

    @property
    def dead(self) -> bool:
        return self.dead_status is not None


_GUARD: ContextVar[KeyGuard | None] = ContextVar("docket_key_guard", default=None)


@contextmanager
def guarded(guard: KeyGuard) -> Iterator[KeyGuard]:
    """Calls made inside (including tasks started inside) share ``guard``."""
    token = _GUARD.set(guard)
    try:
        yield guard
    finally:
        _GUARD.reset(token)


async def _chat(
    client: httpx.AsyncClient,
    api_key: str,
    model: str,
    system: str,
    user: str,
    reasoning: bool = False,
) -> dict:
    guard = _GUARD.get()
    if guard is not None and guard.dead:
        guard.skipped += 1
        raise KeyRejected(f"{guard.lane} key refused earlier this run")
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0,
        "max_tokens": 2000,
        "response_format": {"type": "json_object"},
        "reasoning": {"enabled": False},
        "provider": {"data_collection": "deny"},
    }
    if reasoning:
        # Some models refuse to run with reasoning off; give them room to think.
        payload.update(max_tokens=16000, reasoning={"max_tokens": 8000})
    resp = await client.post(
        OPENROUTER_URL,
        headers={"Authorization": f"Bearer {api_key}"},
        json=payload,
        timeout=httpx.Timeout(240.0 if reasoning else 90.0, connect=15.0),
    )
    if guard is not None and resp.status_code in (401, 402) and not guard.dead:
        guard.dead_status = resp.status_code
        log.warning(
            "OpenRouter refused the %s key (HTTP %d); no more calls this run",
            guard.lane,
            resp.status_code,
        )
    resp.raise_for_status()
    content = resp.json()["choices"][0]["message"]["content"] or ""
    return _last_object(content)


def _last_object(content: str) -> dict:
    """The last JSON object in a reply. Models sometimes correct themselves after a
    first answer ("Wait, ... the correct output is {...}"); the final one wins."""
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


async def verify(
    client: httpx.AsyncClient, *, api_key: str, model: str, prompt: str, title: str, summary: str
) -> list[str]:
    """A second model's list of unsupported claims; empty when faithful."""
    data = await _chat(
        client,
        api_key,
        model,
        VERIFY_PROMPT,
        f"SOURCE:\n{prompt}\n\nREWRITE:\nTitle: {title}\nSummary: {summary}"
        if summary
        else f"SOURCE:\n{prompt}\n\nREWRITE (a short title only; leaving details out is"
        f" expected):\nTitle: {title}",
    )
    errors = data.get("errors")
    if not isinstance(errors, list):
        raise ValueError("verifier returned no error list")
    # A verifier sometimes lists a claim and then concludes it is fine.
    return [str(e) for e in errors if not _NOT_AN_ERROR.search(str(e))]


_NOT_AN_ERROR = re.compile(r"\b(so no error|not an error)\b", re.I)


async def rewrite(
    client: httpx.AsyncClient,
    *,
    api_key: str,
    model: str,
    kind: str,
    title: str,
    text: str | None,
    body_name: str = "",
    verify_model: str = "",
    avoid: frozenset[str] = frozenset(),
) -> PlainText:
    """``avoid`` holds plain titles other items in the same meeting already use;
    a rewrite that repeats one is rejected."""
    sha = input_sha(title, text, model, body_name, verify_model)
    as_posted = PlainText(title=title, summary=None, method="as_posted", model=None, input_sha=sha)
    # A failed call is not cached: an empty sha never matches, so the next run retries.
    retry_later = PlainText(title=title, summary=None, method="as_posted", model=None, input_sha="")
    if is_thin(kind, title, text):
        return as_posted
    source = source_text(title, text)
    prompt = f"Body: {body_name}\n\n{source}" if body_name else source
    must = [p for p, _ in specifics(title)]
    if must:
        prompt += "\n\nThe title must include: " + "; ".join(must) + "."
    opening = type_opening(title)
    if opening:
        prompt += f'\n\nStart the title with "{opening}".'
    if avoid:
        prompt += (
            "\n\nOther items at this meeting are already titled: "
            + "; ".join(sorted(avoid))
            + ". Give this one a different title that says what sets it apart."
        )
    check = partial(_check, client, api_key, verify_model, prompt, source, body_name, title, avoid)
    # A rejected rewrite gets one more try with the reasons it was rejected.
    feedback = ""
    for _ in range(2):
        try:
            data = await _chat(client, api_key, model, SYSTEM_PROMPT, prompt + feedback)
            new_title = _clean(str(data.get("title") or ""))
            summary = _clean(str(data.get("summary") or "")) or None
        except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError) as exc:
            log.warning("summary failed (%s); keeping posted title", type(exc).__name__)
            return retry_later
        verdict, reasons = await check(new_title, summary)
        if verdict == "ok":
            return PlainText(
                title=new_title,
                summary=summary,
                method="ai_from_source",
                model=model,
                input_sha=sha,
            )
        if verdict == "retry":
            return retry_later
        feedback = _feedback(new_title, summary, reasons)
    if not is_long_title(title):
        return as_posted
    # The posted title is long: try a short title alone. The rejection is
    # recorded with the model that tried, so the run does not try again.
    tried = replace(as_posted, model=model)
    try:
        data = await _chat(client, api_key, model, TITLE_PROMPT, prompt)
        short = _clean(str(data.get("title") or ""))
    except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError) as exc:
        log.warning("short title failed (%s); keeping posted title", type(exc).__name__)
        return retry_later
    verdict, _ = await check(short, None)
    if verdict == "ok":
        return PlainText(
            title=short, summary=None, method="ai_from_source", model=model, input_sha=sha
        )
    return retry_later if verdict == "retry" else tried


def _feedback(title: str, summary: str | None, reasons: list[str]) -> str:
    return (
        f"\n\nA first attempt was rejected.\nTitle: {title}\nSummary: {summary or ''}\n"
        "Problems: " + " ".join(reasons[:5]) + "\nWrite it again without those problems."
    )


# A street address in a posted title: house number (or "400 Block of") and the
# street's name. "(2802 West Main Street, Russellville, Arkansas)".
_ADDRESS = re.compile(
    r"\b(\d{2,6}(?:\s*-\s*\d{1,6})?)\s+(?:Block\s+of\s+)?"
    r"(?:(?:N|S|E|W|North|South|East|West)\.?\s+)?"
    r"((?:\d{1,3}(?:st|nd|rd|th)|[A-Z][A-Za-z']*)(?:\s+[A-Z][A-Za-z']+)?)\s+"
    r"(?:Street|St|Avenue|Ave|Road|Rd|Drive|Dr|Lane|Ln|Boulevard|Blvd|Parkway|Pkwy"
    r"|Court|Ct|Place|Pl|Circle|Cir|Highway|Hwy|Way|Trail|Loop)\b\.?"
)
_CASE = re.compile(r"\b[A-Z]{2,6}-\d{3,6}-\d{3,8}\b")
_LAND_ITEM = re.compile(
    r"\b(rezon\w*|vacat\w*|abandon\w*|replat\w*|variance|conditional use)\b", re.I
)
_NAME = r"((?:the )?[A-Z][\w&.'-]*(?:\s+(?:(?:and|by|of)\s+)?[A-Z][\w&.'-]*){0,5})"
_SUBMITTER = re.compile(rf"\bSubmitted by {_NAME}")
# "Submitted by Barrett & Associates on behalf of Tommy Rice": the applicant is
# the one named after "on behalf of"; the engineer only files the request.
_ON_BEHALF = re.compile(rf"\bon behalf of {_NAME}")
_ITEM_REF = re.compile(r"\bitems?\s+\d+(?:\.?[a-z])?\b", re.I)


def refers_to_item(title: str) -> bool:
    """A title that names an agenda number ("Public hearing on item 1a") instead
    of the matter tells a resident nothing."""
    return bool(_ITEM_REF.search(title))


def specifics(posted: str) -> list[tuple[str, list[str]]]:
    """What a plain title must keep from the posted title so two like items never
    share a title: the first street address (its number and street name), else the
    applicant of a land item, else the case numbers. Returns (as posted, tokens that
    must appear)."""
    out: list[tuple[str, list[str]]] = []
    m = _ADDRESS.search(posted)
    if m:
        # The first address is enough to tell the item apart and fits 12 words.
        num = re.sub(r"\s+", "", m.group(1))
        out.append((m.group(0), [num.split("-")[0], m.group(2).split()[0]]))
    if not out and _LAND_ITEM.search(posted):
        # A rezoning with no address or case number is told apart by its applicant.
        m = _SUBMITTER.search(posted)
        if m:
            m = _ON_BEHALF.search(posted, m.end()) or m
        if m and not m.group(1).lower().startswith("the "):
            # "Jannie and Laura Lee Morris-Walker" must keep its first and last word.
            name = re.split(r"\.(?:\s|$)", m.group(1))[0].split()
            out.append((" ".join(name), list(dict.fromkeys([name[0], name[-1]]))))
    if not out:
        # A case number only when the posted title names no place or person.
        out += [(c, [c]) for c in _CASE.findall(posted)]
    return out


def missing_specifics(title: str, posted: str) -> list[str]:
    """Each address or case number in ``posted`` that ``title`` leaves out."""
    low = title.lower()
    return [
        as_posted
        for as_posted, tokens in specifics(posted)
        if not all(re.search(rf"(?<![\w]){re.escape(t.lower())}(?![\w])", low) for t in tokens)
    ]


# Procedural or legal openers that read like a heading or a decision.
_LEGAL_VERBS = frozenset(
    [
        "approve",
        "approval",
        "adopt",
        "adoption",
        "authorize",
        "authorizing",
        "consider",
        "consideration",
        "appropriate",
        "appropriation",
        "ratify",
    ]
)


# One wording per kind of item, so like items read alike in a list ("Approve a
# private club permit for ..." every time). The first pattern that matches the
# posted title wins; (posted pattern, required opening).
TYPE_OPENINGS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bsetting a public hearing\b", re.I), "Set a public hearing on"),
    (re.compile(r"\bprivate club permit\b", re.I), "Approve a private club permit for"),
    (
        re.compile(r"\bamend\w*\s+(?:[\w,]+\s+){0,4}zoning (?:code|ordinance)", re.I),
        "Amend the zoning code",
    ),
    (re.compile(r"\brezon\w*", re.I), "Rezone"),
    (re.compile(r"\b(?:vacat|abandon)\w*", re.I), "Vacate"),
    (re.compile(r"^appropriation\b", re.I), "Spend"),
]


def type_opening(posted: str) -> str | None:
    """The words a title for this kind of item must start with, if any."""
    return next((opening for pat, opening in TYPE_OPENINGS if pat.search(posted)), None)


def title_rule_problems(title: str, posted: str) -> list[str]:
    """Every fixed title rule a plain title breaks (no model involved)."""
    bad = [f"drops {m}" for m in missing_specifics(title, fix_source_typos(posted))]
    opening = type_opening(posted)
    if opening and not title.lower().startswith(opening.lower()):
        bad.append(f'title must start with "{opening}" like other items of this kind')
    first = title.split()[0].lower() if title.split() else ""
    if first in _LEGAL_VERBS and not (opening and opening.split()[0].lower() == first):
        bad.append(f'title starts with "{title.split()[0]}"; use an everyday verb')
    if re.search(r"\bcertain\s+realty\b", title, re.I):
        bad.append('title says "certain realty"; say "land" or "property"')
    if refers_to_item(title):
        bad.append('title points to another item ("item 1a"); name the matter instead')
    if _CASE.search(title) and any(not _CASE.fullmatch(p) for p, _ in specifics(posted)):
        bad.append("title uses a case number; name the place or applicant instead")
    return bad


# Clerk wording turned into the imperative that AI titles use, by fixed rules that
# add nothing: "Consideration of an Ordinance Rezoning ..." -> "Rezone ...".
_GERUND_BASE = {
    g.lower(): b
    for g, b in [
        ("Abandoning", "Abandon"),
        ("Accepting", "Accept"),
        ("Adopting", "Adopt"),
        ("Allowing", "Allow"),
        ("Amending", "Amend"),
        ("Annexing", "Annex"),
        ("Appointing", "Appoint"),
        ("Appropriating", "Appropriate"),
        ("Approving", "Approve"),
        ("Authorizing", "Authorize"),
        ("Awarding", "Award"),
        ("Calling", "Call"),
        ("Closing", "Close"),
        ("Confirming", "Confirm"),
        ("Creating", "Create"),
        ("Declaring", "Declare"),
        ("Dedicating", "Dedicate"),
        ("Designating", "Designate"),
        ("Electing", "Elect"),
        ("Entering", "Enter"),
        ("Establishing", "Establish"),
        ("Executing", "Execute"),
        ("Extending", "Extend"),
        ("Granting", "Grant"),
        ("Increasing", "Increase"),
        ("Levying", "Levy"),
        ("Prohibiting", "Prohibit"),
        ("Providing", "Provide"),
        ("Ratifying", "Ratify"),
        ("Reducing", "Reduce"),
        ("Renewing", "Renew"),
        ("Repealing", "Repeal"),
        ("Requiring", "Require"),
        ("Rescinding", "Rescind"),
        ("Rezoning", "Rezone"),
        ("Setting", "Set"),
        ("Transferring", "Transfer"),
        ("Updating", "Update"),
        ("Vacating", "Vacate"),
        ("Waiving", "Waive"),
    ]
}
_NOUN_BASE = {
    "acceptance": "Accept",
    "adoption": "Adopt",
    "appointment": "Appoint",
    "approval": "Approve",
    "election": "Elect",
    "renewal": "Renew",
    "vacation": "Vacate",
}
_GERUND_CHAIN = re.compile(r"^([A-Za-z]+ing)(\s+and\s+)([A-Za-z]+ing)\b|^([A-Za-z]+ing)\b")


def _gerunds_to_base(text: str) -> str | None:
    """ "Vacating and Abandoning X" -> "Vacate and abandon X"; None when the text
    does not open with a known gerund."""
    m = _GERUND_CHAIN.match(text)
    if not m:
        return None
    if m.group(4):
        base = _GERUND_BASE.get(m.group(4).lower())
        return base + text[m.end() :] if base else None
    a, b = _GERUND_BASE.get(m.group(1).lower()), _GERUND_BASE.get(m.group(3).lower())
    if not (a and b):
        return None
    return f"{a}{m.group(2)}{b.lower()}{text[m.end() :]}"


def tidy_posted(title: str, kind: str = "", amounts_as_written: tuple[str, ...] = ()) -> str:
    """The posted title in the imperative, without clerk lead-ins, a trailing
    period, or an "in the amount of $X" that the item's money already shows. Only
    removes and reorders words of the posted title; adds no fact."""
    t = re.sub(r"\s+", " ", title).strip()
    for amount in amounts_as_written:
        t = re.sub(rf",?\s+in the amount of\s+{re.escape(amount)}", "", t, flags=re.I)
    t = re.sub(r"[\s.;:,]+$", "", t)
    if len(t.split()) > 1 and t.isupper():
        t = t.capitalize()
    m = re.match(r"(?i)(?:consider(?:ation of)?\s+)?approv(?:ing|al of)\s+", t)
    if m and m.end() < len(t) and t[: m.end()].lower().startswith("consider"):
        return "Approve " + t[m.end() :]
    m = re.match(r"(?i)review and consideration of\s+", t)
    if m:
        return "Review " + t[m.end() :]
    m = re.match(
        r"(?i)(?:consideration of\s+)?(?:(?:a|an|the)\s+)?(?:ordinance|resolution)\s+"
        r"(?:for|of)\s+approval of\s+",
        t,
    )
    if m:
        return "Approve " + t[m.end() :]
    m = re.match(r"(?i)(?:consideration of\s+)?(?:(?:a|an|the)\s+)?(?:ordinance|resolution)\s+", t)
    if m:
        based = _gerunds_to_base(t[m.end() :])
        if based:
            return based
    m = re.match(r"(?i)consideration of\s+", t)
    if m:
        return "Consider " + t[m.end() :]
    m = re.match(
        r"(?i)(acceptance|adoption|appointment|approval|election|renewal|vacation) of\s+", t
    )
    if m:
        return f"{_NOUN_BASE[m.group(1).lower()]} {t[m.end() :]}"
    if (
        kind == "info"
        and re.search(r"\b(?:report|update)\b", t, re.I)
        and not re.match(r"(?i)(?:no|hear|the|a|an)\b", t)
    ):
        return "Hear the " + t
    return t


def title_key(title: str) -> str:
    """Titles that differ only in case or punctuation are the same title."""
    return " ".join(re.findall(r"[a-z0-9]+", title.lower()))


def is_long_title(title: str) -> bool:
    return len(title.split()) > MAX_TITLE_WORDS


async def _check(
    client: httpx.AsyncClient,
    api_key: str,
    verify_model: str,
    prompt: str,
    source: str,
    body_name: str,
    posted: str,
    avoid: frozenset[str],
    title: str,
    summary: str | None,
) -> tuple[str, list[str]]:
    """("ok", []) when the rewrite may ship, ("rejected", reasons), or ("retry", [])
    when the verifier failed."""
    bad = problems(f"{title}. {summary or ''}", source, body_name) if title else ["empty"]
    if title and is_long_title(title):
        bad.append(f"title over {MAX_TITLE_WORDS} words")
    if title:
        bad += title_rule_problems(title, posted)
        if title_key(title) in {title_key(a) for a in avoid}:
            bad.append("same title as another item")
    if bad:
        log.info("rewrite rejected (%s)", "; ".join(bad[:5]))
        return "rejected", bad
    if verify_model:
        try:
            errors = await verify(
                client,
                api_key=api_key,
                model=verify_model,
                prompt=prompt,
                title=title,
                summary=summary or "",
            )
        except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError) as exc:
            # Unverified text never ships.
            log.warning("verify failed (%s); keeping posted title", type(exc).__name__)
            return "retry", []
        if errors:
            log.info("rewrite rejected by verifier (%s)", errors[0][:200])
            return "rejected", errors
    return "ok", []
