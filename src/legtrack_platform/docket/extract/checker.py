"""The deterministic checker. No model is consulted here.

A fact survives only when the stored text backs it:

- its quote is a substring of the stored text, inside the pages the model was
  shown (exact, or exact once runs of whitespace count as one space and a word
  hyphenated across a line break counts as one word; the quote kept is always
  the stored text's own slice, so ``text[start:end]`` equals it);
- names it reports (movers, seconders, voters, attendees) appear in its quote;
- a status has words for it in its quote ("carried", "failed", "tabled"); a
  motion's result may stand on its vote's quote instead;
- a vote's counts agree with its named lists and are printed when no names
  are, and the votes cast fit the members present and the seat count;
- a date is the date its quote prints.

A fact that fails becomes ``None`` and a ``ReviewItem``. Nothing is repaired
or guessed. The one thing dropped quietly is a zero count beside an empty name
list that the quote does not print: it adds nothing the names do not say.
"""

from __future__ import annotations

import bisect
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date

from ..parsing import find_date, name_key
from .schema import (
    CheckedAttendance,
    CheckedDate,
    CheckedItem,
    CheckedMotion,
    CheckedOutcome,
    CheckedVote,
    Grounding,
    RawExtraction,
    RawVote,
    ReviewItem,
)

# Shorter quotes ("Yes", "5-0") anchor nothing.
MIN_QUOTE_CHARS = 6

# Words that must appear in an outcome's quote for its status.
STATUS_CUES: dict[str, re.Pattern] = {
    "passed": re.compile(
        r"\b(carri\w*|pass(?:ed|es)|approved|adopted|unanimous\w*|accepted|ratified|granted"
        r"|so moved|ayes?|yeas?|in favor|affirmative)\b",
        re.I,
    ),
    "failed": re.compile(
        r"\b(fail\w*|denied|defeated|did not (?:pass|carry)|not carried|rejected|nays? prevail\w*"
        r"|died)\b",
        re.I,
    ),
    "tabled": re.compile(r"\btabl(?:e|ed|ing)\b", re.I),
    "postponed": re.compile(
        r"\b(postpon\w*|defer\w*|tabl(?:e|ed)\b.{0,40}\b(?:until|to)\b|delay\w*|held over|continued (?:to|until)"
        r"|pull\w*\b.{0,60}\buntil\b|until (?:the )?next (?:month|meeting))",
        re.I,
    ),
    "withdrawn": re.compile(r"\b(withdr\w*|pull(?:ed)?|removed from the agenda)\b", re.I),
    "continued": re.compile(r"\bcontinu\w*\b", re.I),
    "no_vote": re.compile(
        r"\b(no action|no vote|no motion|died for lack|discuss\w*|informational|report\w*|presented)\b",
        re.I,
    ),
}
_UNANIMOUS = re.compile(
    r"\b(unanimous\w*|all (?:members? )?(?:present )?(?:voted|in favor|ayes?|yeas?))\b", re.I
)
_ZERO = re.compile(r"\b(0|zero|none|no)\b", re.I)
_NUMBER_WORDS = {
    1: "one",
    2: "two",
    3: "three",
    4: "four",
    5: "five",
    6: "six",
    7: "seven",
    8: "eight",
    9: "nine",
    10: "ten",
    11: "eleven",
    12: "twelve",
    13: "thirteen",
    14: "fourteen",
    15: "fifteen",
    16: "sixteen",
    17: "seventeen",
    18: "eighteen",
    19: "nineteen",
    20: "twenty",
}
_NUMERIC_DATE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2}|\d{4})\b")


# A hyphen that ends a line: "Dobbs-\n   Smith" reads as "Dobbs-Smith".
_LINE_HYPHEN = re.compile(r"-[^\S\n]*\n\s*")
_RUNS = re.compile(r"\s+|\S+")


def squash(text: str) -> str:
    return " ".join(_LINE_HYPHEN.sub("-", text).split())


class TextIndex:
    """The stored text, with a copy for matching in which whitespace runs are
    one space and line-end hyphens join their word (``squash``), and the form
    feeds pdftotext writes between pages for page numbers."""

    def __init__(self, text: str) -> None:
        self.text = text
        norm: list[str] = []
        pos: list[int] = []
        for m in _RUNS.finditer(text):
            run = m.group()
            if not run[0].isspace():
                norm.extend(run)
                pos.extend(range(m.start(), m.end()))
            elif norm and not (norm[-1] == "-" and "\n" in run):
                norm.append(" ")
                pos.append(m.start())
        self.norm = "".join(norm)
        self.pos = pos
        self.page_starts = [0] + [i + 1 for i, ch in enumerate(text) if ch == "\f"]

    @property
    def pages(self) -> int:
        return len(self.page_starts)

    def page_of(self, offset: int) -> int:
        return bisect.bisect_right(self.page_starts, offset)

    def page_span(self, page: int) -> tuple[int, int]:
        start = self.page_starts[page - 1]
        end = self.page_starts[page] - 1 if page < len(self.page_starts) else len(self.text)
        return start, end

    def _occurrences(self, quote: str) -> list[tuple[int, int, str]]:
        found = []
        i = self.text.find(quote)
        while i != -1:
            found.append((i, i + len(quote), "exact"))
            i = self.text.find(quote, i + 1)
        if found:
            return found
        q = squash(quote)
        if not q:
            return []
        i = self.norm.find(q)
        while i != -1:
            found.append((self.pos[i], self.pos[i + len(q) - 1] + 1, "whitespace"))
            i = self.norm.find(q, i + 1)
        return found

    def locate(
        self,
        quote: str | None,
        *,
        spans: list[tuple[int, int]],
        page: int | None = None,
        near: int | None = None,
    ) -> Grounding | None:
        """The quote's place in the text, or None. Only text the model was shown
        (``spans``) counts. Among several places, the hinted page wins, then the
        first place at or after ``near``, then the first."""
        if quote is None or len(squash(quote)) < MIN_QUOTE_CHARS:
            return None
        hits = [
            h
            for h in self._occurrences(quote.strip())
            if any(a <= h[0] and h[1] <= b for a, b in spans)
        ]
        if not hits:
            return None

        def rank(h: tuple[int, int, str]) -> tuple:
            off_page = page is None or self.page_of(h[0]) != page
            if near is None:
                return (off_page, 0, h[0])
            gap = h[0] - near if h[0] >= near else 10**9 + (near - h[0])
            return (off_page, gap, h[0])

        start, end, how = min(hits, key=rank)
        return Grounding(
            quote=self.text[start:end],
            page=self.page_of(start) if self.pages > 1 else None,
            start=start,
            end=end,
            match=how,  # type: ignore[arg-type]
        )


def name_in(name: str, quote: str) -> bool:
    n = squash(name)
    return bool(n) and n in squash(quote)


def count_printed(n: int, quote: str) -> bool:
    if n == 0:
        return bool(_ZERO.search(quote) or _UNANIMOUS.search(quote))
    if re.search(rf"(?<!\d){n}(?!\d)", quote):
        return True
    word = _NUMBER_WORDS.get(n)
    return bool(word and re.search(rf"\b{word}\b", quote, re.I))


def date_in(value: date, quote: str) -> bool:
    if find_date(quote) == value:
        return True
    for m in _NUMERIC_DATE.finditer(quote):
        year = int(m.group(3))
        year = year + 2000 if year < 100 else year
        try:
            if date(year, int(m.group(1)), int(m.group(2))) == value:
                return True
        except ValueError:
            continue
    return False


@dataclass
class CheckContext:
    body_slug: str
    document_sha256: str | None
    known_keys: set[str]
    seat_count: int | None
    method: str


@dataclass
class ChunkCheck:
    """The checked facts from one model call, plus what was refused."""

    meeting_date: CheckedDate | None = None
    attendance: CheckedAttendance | None = None
    items: list[CheckedItem] = field(default_factory=list)
    review: list[ReviewItem] = field(default_factory=list)
    proposed: Counter = field(default_factory=Counter)
    rejected: Counter = field(default_factory=Counter)


def vote_problems(
    vote: RawVote | CheckedVote, quote: str, *, seat_count: int | None, present: int | None
) -> list[str]:
    """Why a vote cannot be shown; empty when it can. Shared with ``audit``."""
    problems = []
    lists = {"yes": vote.yes, "no": vote.no, "abstain": vote.abstain, "absent": vote.absent}
    for pos, names in lists.items():
        for n in names:
            if not name_in(n, quote):
                problems.append(f"name_not_in_quote:{pos}:{n}")
    keys = Counter(name_key(n) for names in lists.values() for n in names)
    for k, c in keys.items():
        if c > 1:
            problems.append(f"name_in_two_lists:{k}")
    counts = {
        "yes": vote.yes_count,
        "no": vote.no_count,
        "abstain": vote.abstain_count,
        "absent": vote.absent_count,
    }
    for pos, n in counts.items():
        if n is None:
            continue
        if n < 0:
            problems.append(f"negative_count:{pos}")
        elif lists[pos] and len(lists[pos]) != n:
            problems.append(f"count_disagrees_with_names:{pos}:{n}!={len(lists[pos])}")
        elif not lists[pos] and not count_printed(n, quote):
            problems.append(f"count_not_in_quote:{pos}:{n}")

    def total(pos: str) -> int:
        c = counts[pos]
        return c if c is not None else len(lists[pos])

    cast = total("yes") + total("no") + total("abstain")
    if seat_count is not None and cast + total("absent") > seat_count:
        problems.append(f"more_votes_than_seats:{cast + total('absent')}>{seat_count}")
    if present is not None and cast > present:
        problems.append(f"more_votes_than_present:{cast}>{present}")
    if vote.kind == "named" and not any(lists.values()):
        problems.append("named_vote_without_names")
    if vote.kind == "tally" and all(c is None for c in counts.values()) and not any(lists.values()):
        problems.append("tally_without_counts")
    return problems


def status_problem(status: str, quote: str) -> str | None:
    cue = STATUS_CUES.get(status)
    if cue is None or not cue.search(quote):
        return f"no_words_for_status:{status}"
    return None


def motion_result_problem(result: str, quote: str, vote: CheckedVote | None) -> str | None:
    """Minutes often print the motion in one sentence and the vote that decided
    it in the next, so the result may stand on either quote."""
    problem = status_problem(result, quote)
    if problem and vote is not None and not status_problem(result, vote.grounding.quote):
        return None
    return problem


def check_chunk(
    raw: RawExtraction,
    index: TextIndex,
    spans: list[tuple[int, int]],
    ctx: CheckContext,
    *,
    present_hint: int | None = None,
) -> ChunkCheck:
    out = ChunkCheck()
    method = ctx.method

    def reject(fact: str, reason: str, item_key: str | None, payload: dict) -> None:
        out.rejected[fact] += 1
        out.review.append(
            ReviewItem(
                body_slug=ctx.body_slug,
                document_sha256=ctx.document_sha256,
                fact=fact,
                item_key=item_key,
                reason=reason,
                payload=payload,
            )
        )

    present = present_hint
    m = raw.meeting
    if m is not None:
        if m.meeting_date is not None or m.date_quote is not None:
            out.proposed["date"] += 1
            g = index.locate(m.date_quote, spans=spans, page=m.page)
            try:
                value = date.fromisoformat(m.meeting_date or "")
            except ValueError:
                value = None
            if g is None:
                reject("date", "quote_not_found", None, m.model_dump(exclude={"attendance"}))
            elif value is None or not date_in(value, g.quote):
                reject("date", "date_not_in_quote", None, m.model_dump(exclude={"attendance"}))
            else:
                out.meeting_date = CheckedDate(value=value.isoformat(), grounding=g, method=method)
        a = m.attendance
        if a is not None:
            out.proposed["attendance"] += 1
            g = index.locate(a.quote, spans=spans, page=a.page)
            missing = [n for n in a.present + a.absent if not name_in(n, a.quote)]
            both = {name_key(n) for n in a.present} & {name_key(n) for n in a.absent}
            if g is None:
                reject("attendance", "quote_not_found", None, a.model_dump())
            elif missing:
                reject("attendance", f"name_not_in_quote:{missing[0]}", None, a.model_dump())
            elif both:
                reject("attendance", f"name_in_two_lists:{sorted(both)[0]}", None, a.model_dump())
            else:
                out.attendance = CheckedAttendance(
                    present=a.present, absent=a.absent, grounding=g, method=method
                )
                if a.present:
                    present = len(a.present)

    for it in raw.items:
        key = it.item_key
        out.proposed["item"] += 1
        if key is not None and key not in ctx.known_keys:
            reject(
                "item_key",
                "unknown_item_key",
                key,
                {"item_key": key, "title_quote": it.title_quote},
            )
            key = None
        title = None
        if it.title_quote is not None:
            out.proposed["item_title"] += 1
            title = index.locate(it.title_quote, spans=spans, page=it.page)
            if title is None:
                reject(
                    "item_title",
                    "quote_not_found",
                    key,
                    {"title_quote": it.title_quote, "page": it.page},
                )
        if key is None and title is None:
            reject("item", "item_unanchored", None, it.model_dump())
            # Nothing to hang its motions and outcome on; they go with it.
            out.rejected["motion"] += len(it.motions)
            out.proposed["motion"] += len(it.motions)
            if it.outcome is not None:
                out.proposed["outcome"] += 1
                out.rejected["outcome"] += 1
            continue
        near = title.start if title is not None else None

        motions: list[CheckedMotion | None] = []
        for mo in it.motions:
            out.proposed["motion"] += 1
            g = index.locate(mo.quote, spans=spans, page=mo.page, near=near)
            if g is None:
                reject("motion", "quote_not_found", key, mo.model_dump())
                motions.append(None)
                continue
            mover, seconder = mo.mover, mo.seconder
            for fact, name in (("mover", mover), ("seconder", seconder)):
                if name is None:
                    continue
                out.proposed[fact] += 1
                if not name_in(name, g.quote):
                    reject(fact, f"name_not_in_quote:{name}", key, {"name": name, "quote": g.quote})
                    if fact == "mover":
                        mover = None
                    else:
                        seconder = None
            vote = None
            if mo.vote is not None:
                vote = _check_vote(mo.vote, index, spans, g.start, ctx, present, key, reject, out)
            result = mo.result
            out.proposed["motion_result"] += 1
            if problem := motion_result_problem(result, g.quote, vote):
                reject("motion_result", problem, key, {"result": result, "quote": g.quote})
                result = None
            motions.append(
                CheckedMotion(
                    mover=mover,
                    seconder=seconder,
                    result=result,
                    grounding=g,
                    vote=vote,
                    method=method,
                )
            )

        outcome = None
        oc = it.outcome
        if oc is not None:
            out.proposed["outcome"] += 1
            g = index.locate(oc.quote, spans=spans, page=oc.page, near=near)
            if g is None:
                reject("outcome", "quote_not_found", key, oc.model_dump())
            elif problem := status_problem(oc.status, g.quote):
                reject("outcome", problem, key, {**oc.model_dump(), "found": g.quote})
            else:
                idx = oc.motion if oc.motion is not None else len(motions) - 1
                deciding = motions[idx] if 0 <= idx < len(motions) else None
                outcome = CheckedOutcome(
                    status=oc.status,
                    grounding=g,
                    vote=deciding.vote if deciding is not None else None,
                    method=method,
                )
        out.items.append(
            CheckedItem(
                item_key=key,
                title=title,
                motions=[mo for mo in motions if mo is not None],
                outcome=outcome,
                method=method,
            )
        )
    return out


def _check_vote(vote, index, spans, near, ctx, present, key, reject, out) -> CheckedVote | None:
    out.proposed["vote"] += 1
    g = index.locate(vote.quote, spans=spans, page=vote.page, near=near)
    if g is None:
        reject("vote", "quote_not_found", key, vote.model_dump())
        return None
    # See the module docstring: an unprinted zero beside an empty list is
    # dropped rather than the whole vote refused.
    unprinted = {
        f"{pos}_count": None
        for pos in ("yes", "no", "abstain", "absent")
        if getattr(vote, f"{pos}_count") == 0
        and not getattr(vote, pos)
        and not count_printed(0, g.quote)
    }
    if unprinted:
        vote = vote.model_copy(update=unprinted)
    problems = vote_problems(vote, g.quote, seat_count=ctx.seat_count, present=present)
    if problems:
        reject(
            "vote", problems[0], key, {**vote.model_dump(), "found": g.quote, "problems": problems}
        )
        return None
    return CheckedVote(
        kind=vote.kind,
        yes=vote.yes,
        no=vote.no,
        abstain=vote.abstain,
        absent=vote.absent,
        yes_count=vote.yes_count,
        no_count=vote.no_count,
        abstain_count=vote.abstain_count,
        absent_count=vote.absent_count,
        grounding=g,
        method=ctx.method,
    )


def audit(record, text: str, *, seat_count: int | None) -> list[str]:
    """Re-check every fact a record would show, from the stored text alone.
    Returns one line per failure; the eval requires none."""
    index = TextIndex(text)
    bad: list[str] = []

    def grounded(where: str, g: Grounding) -> None:
        if text[g.start : g.end] != g.quote:
            bad.append(f"{where}: quote is not text[{g.start}:{g.end}]")
        if len(squash(g.quote)) < MIN_QUOTE_CHARS:
            bad.append(f"{where}: quote too short")
        if index.pages > 1 and g.page != index.page_of(g.start):
            bad.append(f"{where}: page {g.page} != {index.page_of(g.start)}")

    def has_method(where: str, fact) -> None:
        if not getattr(fact, "method", ""):
            bad.append(f"{where}: no method")

    present = None
    if record.meeting_date is not None:
        grounded("date", record.meeting_date.grounding)
        has_method("date", record.meeting_date)
        if not date_in(
            date.fromisoformat(record.meeting_date.value), record.meeting_date.grounding.quote
        ):
            bad.append("date: not in quote")
    if record.attendance is not None:
        a = record.attendance
        grounded("attendance", a.grounding)
        has_method("attendance", a)
        for n in a.present + a.absent:
            if not name_in(n, a.grounding.quote):
                bad.append(f"attendance: {n} not in quote")
        present = len(a.present) or None
    for it in record.items:
        where = f"item {it.item_key}"
        has_method(where, it)
        if it.title is not None:
            grounded(where + " title", it.title)
        votes = []
        for mo in it.motions:
            grounded(where + " motion", mo.grounding)
            has_method(where + " motion", mo)
            for n in (mo.mover, mo.seconder):
                if n is not None and not name_in(n, mo.grounding.quote):
                    bad.append(f"{where} motion: {n} not in quote")
            if mo.result is not None and (
                p := motion_result_problem(mo.result, mo.grounding.quote, mo.vote)
            ):
                bad.append(f"{where} motion: {p}")
            if mo.vote is not None:
                votes.append(mo.vote)
        if it.outcome is not None:
            grounded(where + " outcome", it.outcome.grounding)
            has_method(where + " outcome", it.outcome)
            p = status_problem(it.outcome.status, it.outcome.grounding.quote)
            if p:
                bad.append(f"{where} outcome: {p}")
            if it.outcome.vote is not None:
                votes.append(it.outcome.vote)
        for v in votes:
            grounded(where + " vote", v.grounding)
            has_method(where + " vote", v)
            for p in vote_problems(v, v.grounding.quote, seat_count=seat_count, present=present):
                bad.append(f"{where} vote: {p}")
    return bad
