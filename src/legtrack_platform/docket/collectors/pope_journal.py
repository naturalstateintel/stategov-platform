"""Parser for Pope County Quorum Court Journals of Proceedings.

The county does not post minutes online. The County Clerk provides the
approved Journals of Proceedings as scanned PDFs, which we publish on
stategov.io and OCR here. The input is the OCR text (pages joined in order).

What a journal says, and what we take from it:

- The header: "QUORUM COURT MEETING", "SPECIAL CALLED QUORUM COURT MEETING" or
  "ORGANIZATIONAL/QUORUM COURT MEETING", then "met in regular session on
  <date>, at 5:30 P.M.".
- Attendance: "the following Justices of the Peace were present: <names>."
  then "Absent: <names>|None". These names are the canonical spelling for the
  meeting; roll-call last names are matched against them.
- The motion to approve the previous Journal of Proceedings (procedural).
- Numbered items, "Item one was an Ordinance ...". Each item that came to a
  vote has a block "Yea: <last names> Nay: <last names|None> [Abstain: ...]"
  and usually a closing "Thus Ordinance 2026-O-040 was adopted."
- Late item requests ("motion to add the late item") and motions under
  Unfinished Business become their own procedural or action items.

Nothing is guessed. A roll call whose names do not all match the attendance,
lists a member twice, or does not add up to the members present is dropped
(the item keeps the status the journal states, without counts). An item whose
result the journal does not state gets no outcome. Everything after the
"adjourned at" sentence (draft ordinances, the clerk's handwritten worksheet)
is ignored.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, time

from ..parsing import defer_outcome, find_date, find_time, is_procedural_title, squash
from .civicplus import ParsedItem, ParsedOutcome


@dataclass
class JournalItem:
    item: ParsedItem
    outcome: ParsedOutcome | None


@dataclass
class ParsedJournal:
    meeting_date: date | None
    kind: str  # regular | special | organizational
    amended: bool
    start_time: time | None
    present: list[str]
    absent: list[str]
    items: list[JournalItem]
    # Human-readable notes on anything left out or dropped, for the ingest log.
    notes: list[str] = field(default_factory=list)


_NUM_WORDS = {
    w: i
    for i, w in enumerate(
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
        ],
        start=1,
    )
}

_SECTION_RE = re.compile(
    r"\b(COMMITTEE & OTHER REPORTS|CORRESPONDENCE|PUBLIC COMMENTS ON AGENDA ITEMS|"
    r"UNFINISHED BUSINESS|NEW BUSINESS|COMM+ENTS FROM THE PUBLIC|ANNOUNCEMENTS)\s*:"
)
_ITEM_RE = re.compile(
    r"\b(?:[Il1]{0,2}tem|ITEM)\s+(" + "|".join(_NUM_WORDS) + r"|\d{1,2})\s+(?:was|w[eé]s)\s+",
    re.I,
)
_LATE_RE = re.compile(
    r"At this time Judge Cross stated that there was a late item request|"
    r"(?:(?<=\.\s)|^)Late item request"
)
# "Page 2 of 4", and the OCR forms "Page 10f3", "Pagel1of4", "Page1o0f2 5",
# "Page 3 0f 3 H \ D q"; then the clerk's book stamp under it ("H - 119").
_PAGE_RE = re.compile(r"^\W*Page\s*[lI]?\d+\s*[o0]{1,2}\s*f\s*\d+.*$", re.I | re.M)
_STAMP_RE = re.compile(r"^\W*H\s*-\s*\w{1,4}\W*$", re.I | re.M)
_OPEN_RE = re.compile(r"Quorum Court (?:met in|held their)", re.I)
_ADJOURN_RE = re.compile(r"adjourned at[^.]*\.(?:\s*[MP]\.)?", re.I)
_PRESENT_RE = re.compile(
    r"Justices of (?:the )?Peace were present:\s*(.*?)\.\s*Absent:\s*(.*?)(?=Judge Cross|$)", re.S
)
_JOURNAL_MOTION_RE = re.compile(
    r"Justice\s+\S+\s+made a motion to approve the Journal of Proceedings for\s+(?:the\s+)?(.*?)"
    r"(?:,?\s*Quorum Court Meeting|,?\s*Special)",
    re.I,
)
_LABEL_RE = re.compile(r"\b(Yea|Nay|Abstain(?:ed)?|Absent)\s*[:;]", re.I)
_LABEL_STOP = re.compile(
    r"\bThus\b|\(|\bThe (?:vote|Vote|Ordinance|Resolution|motion)\b|\bJustice\s+\w+\s+(?:made|presented)"
    r"|\bMotion\b|\bJudge\b|\b(?:First|Second|Third|Fourth|Fifth)\b|\bCounty Clerk\b"
)
_STEPPED_OUT_RE = re.compile(r"\(\s*Justice\s+(\S+?)\s+had stepped out", re.I)
_THUS_RE = re.compile(
    r"\bThus,?\s+([^.]*?)\s+(?:was|were)\s+([a-z ]+?)(?:\s+(?:for|to)\b[^.]*)?\.", re.I
)
_NUMBER_RE = re.compile(r"\b(Ordinance|Resolution)\s+(\d{4})\s*-\s*([0OoRr])\s*-\s*(\d{2,3})\b")
_MOTION_SENT_RE = re.compile(r"(?:[^.]|\.(?=\w))*\bmade a motion\b(?:[^.]|\.(?=\w))*\.", re.I)
_PROCEDURAL_CONTEXT = re.compile(
    r"suspend(?:ed)? the rules|motion to amend|amendment|reading|readings", re.I
)
_AMEND_CONTEXT = re.compile(r"motion to amend|amendment", re.I)
_VOICE_VALUE = re.compile(r"all in favor|100\s*%", re.I)
_DESC_STOP = re.compile(
    r"(?:\.|:)\s+(?=Justice\s+\S+\s+(?:presented|made)|The (?:Ordinance|Resolution|vote|Vote)\b|"
    r"Comments\b|Brief\b|Discussion\b|Judge\b|Thus\b|County Clerk\b|Sections?\s+\d|"
    r"The first\b|All technology\b|After\b|Following\b|There\b)"
)


def _clean_text(text: str) -> str:
    text = text.replace("=====PAGE=====", "\n")
    text = _PAGE_RE.sub("\n", text)
    text = _STAMP_RE.sub("\n", text)
    # "Céntu" for "Cantu": letters only, accents dropped.
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    text = re.sub(r"\bm[ao]tion\b", "motion", text)
    for curly, plain in (("\u2019", "'"), ("\u2018", "'"), ("\u201c", '"'), ("\u201d", '"')):
        text = text.replace(curly, plain)
    return text


def _fix_name(word: str) -> str:
    """Undo the OCR slips seen in names: "lvy" for "Ivy" (a leading l for a
    capital I), "McCaIl" or "McCaI-I" (a capital I for an inner l), and stray
    marks inside the word ("McCaI'l")."""
    word = re.sub(r"[^A-Za-z]", "", word)
    if word[:1] == "l" and word[1:2] and word[1] not in "aeiouy":
        word = "I" + word[1:]
    elif word[:1].islower() and len(word) <= 3:
        # "vy": the capital I of "Ivy" lost entirely.
        word = "I" + word
    return re.sub(r"(?<=[a-z])I+", lambda m: "l" * len(m.group(0)), word)


def _split_names(value: str) -> list[str]:
    """Names in a comma list. Stray OCR marks (one-letter scraps) and "None"
    (or its OCR slip "Nohe") are dropped."""
    parts = re.split(r",|\band\b|;", value)
    out = []
    for p in parts:
        p = re.sub(r"^\s*Justice\s+", "", p.strip(), flags=re.I)
        # "Ta_rpley", "Whi.ttenburg": a mark inside a word is a scanning speck.
        p = re.sub(r"(?<=[A-Za-z])[._](?=[a-z])", "", p)
        p = re.sub(r"[^A-Za-z' .-]", " ", p)
        words = [w for w in p.split() if len(re.sub(r"[^A-Za-z]", "", w)) >= 2]
        words = [w for w in words if _distance(w.lower().strip(".'"), "none") > 1]
        if not words or re.match(r"vacant\b", words[0], re.I):
            continue
        out.append(" ".join(_fix_name(w) for w in words))
    return out


def _distance(a: str, b: str) -> int:
    """Optimal string alignment distance (Levenshtein plus adjacent swaps)."""
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[len(a)][len(b)]


def match_last(token: str, names: list[str]) -> str | None:
    """The one name in ``names`` whose last name ``token`` spells, allowing a
    small OCR slip (1 edit for short names, 2 for six letters or more). None
    when nothing is close or two names are equally close."""
    t = re.sub(r"[^a-z]", "", _fix_name(token).lower())
    if not t:
        return None
    scored = []
    for n in names:
        last = re.sub(r"[^a-z]", "", n.split()[-1].lower())
        scored.append((_distance(t, last), n))
    scored.sort()
    best = scored[0][0] if scored else 99
    limit = 2 if len(t) >= 6 else 1
    if best > limit:
        return None
    winners = [n for s, n in scored if s == best]
    return winners[0] if len(winners) == 1 else None


def _canon(names: list[str], roster: list[str] | None) -> list[str]:
    """Attendance names, respelled to the roster when one matches."""
    if not roster:
        return names
    out = []
    for n in names:
        hit = match_last(n.split()[-1], roster)
        out.append(hit or n)
    return out


@dataclass
class _Block:
    start: int
    end: int
    lists: dict[str, str]
    context: str  # the text between the previous block (or segment start) and this one


def _blocks(seg: str) -> list[_Block]:
    blocks: list[_Block] = []
    cur: _Block | None = None
    last_end = 0
    labels = list(_LABEL_RE.finditer(seg))
    for i, m in enumerate(labels):
        label = m.group(1).lower()
        label = "abstain" if label.startswith("abstain") else label
        nxt = labels[i + 1].start() if i + 1 < len(labels) else len(seg)
        stop = _LABEL_STOP.search(seg, m.end(), nxt)
        end = stop.start() if stop else nxt
        dot = re.compile(r"\.(?!\w)").search(seg, m.end(), end)
        if dot:
            end = dot.end()
        value = seg[m.end() : end]
        if cur is None or label == "yea" or label in cur.lists:
            if cur is not None:
                blocks.append(cur)
                last_end = cur.end
            cur = _Block(start=m.start(), end=end, lists={}, context=seg[last_end : m.start()])
        cur.lists[label] = value
        cur.end = max(cur.end, end)
    if cur is not None:
        blocks.append(cur)
    return blocks


def _is_voice(b: _Block) -> bool:
    yea = b.lists.get("yea", "")
    return bool(_VOICE_VALUE.search(yea)) or "voice vote" in b.context.lower()


def _roll(
    b: _Block, seg: str, present: list[str], absent: list[str], notes: list[str], where: str
) -> list[tuple[str, str]] | None:
    """Named votes for one block, or None when they cannot be trusted."""
    roll: list[tuple[str, str]] = []
    pos_map = {"yea": "yes", "nay": "no", "abstain": "abstain", "absent": "absent"}
    everyone = present + absent
    for label, value in b.lists.items():
        if _VOICE_VALUE.search(value):
            return None
        for tok in _split_names(value):
            for word in tok.split():
                hit = match_last(word, everyone)
                if hit is None:
                    notes.append(
                        f"{where}: roll call name {word!r} matches no justice present; votes not stored"
                    )
                    return None
                roll.append((hit, pos_map[label]))
    after = seg[b.end : b.end + 160]
    for m in _STEPPED_OUT_RE.finditer(seg[b.start : b.end] + after):
        hit = match_last(m.group(1), everyone)
        if hit:
            roll.append((hit, "absent"))
    names = [n for n, _ in roll]
    if len(set(names)) != len(names):
        dup = sorted({n for n in names if names.count(n) > 1})
        notes.append(f"{where}: roll call lists {', '.join(dup)} twice; votes not stored")
        return None
    if not any(p == "yes" for _, p in roll) and not any(p == "no" for _, p in roll):
        return None
    missing = [n for n in present if n not in names]
    if missing:
        notes.append(
            f"{where}: roll call does not account for {', '.join(missing)}; votes not stored"
        )
        return None
    for n in absent:
        if n not in names:
            roll.append((n, "absent"))
    return roll


def _number(text: str) -> str | None:
    m = _NUMBER_RE.search(text)
    if not m:
        return None
    letter = "R" if m.group(3).lower() == "r" else "O"
    # The clerk writes Resolution 2026-R-007 and Ordinance 2026-O-040. When
    # the letter disagrees with the word (OCR or a typo), leave it out.
    if (letter == "R") != (m.group(1) == "Resolution"):
        return None
    return f"{m.group(2)}-{letter}-{m.group(4).zfill(3)}"


def _thus_status(thus: re.Match, seg: str) -> tuple[str, str] | None:
    verb = thus.group(2).lower()
    if re.search(
        r"\b(ado\w{0,2}ted|appr\w{0,2}ved|passed|carried|elected|appointed|added)\b", verb
    ):
        return "passed", "Passed"
    if re.search(r"\b(failed|denied|defeated|rejected)\b|not (?:approved|adopted|pass)", verb):
        return "failed", "Failed"
    if re.search(r"\b(tabled|postponed|withdrawn|continued)\b", verb):
        motions = [
            m.group(0)
            for m in _MOTION_SENT_RE.finditer(seg[: thus.start()])
            if re.search(r"tabl|postpon|withdr|continu", m.group(0), re.I)
        ]
        if motions:
            return defer_outcome(motions[-1], True)
        return None
    return None


def _outcome(
    seg: str, present: list[str], absent: list[str], notes: list[str], where: str
) -> ParsedOutcome | None:
    blocks = _blocks(seg)
    thus_all = list(_THUS_RE.finditer(seg))
    thus = thus_all[-1] if thus_all else None
    if re.search(r"pulled by the sponsor|was withdrawn|withdrew the", seg, re.I) and not blocks:
        # A sentence, where a period inside a figure ("$50,000.00") is not an end.
        m = re.search(
            r"(?:[^.]|\.(?=\w))*(?:pulled by the sponsor|was withdrawn|withdrew the)"
            r"(?:[^.]|\.(?=\w))*\.",
            seg,
            re.I,
        )
        return ParsedOutcome(
            status="withdrawn", label="Withdrawn", vote_kind=None, as_written=squash(m.group(0))
        )
    if thus is None:
        if not blocks:
            m = re.search(
                r"(?:[^.]|\.(?=\w))*\bMotion carried by voice vote\b(?:[^.]|\.(?=\w))*\.", seg, re.I
            )
            if m:
                return ParsedOutcome(
                    status="passed",
                    label="Passed by voice vote",
                    vote_kind="voice",
                    as_written=squash(m.group(0)),
                )
            return None
        if all(_is_voice(b) and "none" in b.lists.get("nay", "none").lower() for b in blocks):
            first = _MOTION_SENT_RE.search(seg)
            start = first.start() if first else blocks[0].start
            return ParsedOutcome(
                status="passed",
                label="Passed by voice vote",
                vote_kind="voice",
                as_written=squash(seg[start : blocks[-1].end]),
            )
        if len(blocks) == 1:
            roll = _roll(blocks[0], seg, present, absent, notes, where)
            if roll and all(p in ("yes", "absent") for _, p in roll):
                # Every justice present voted yea, so the motion carried.
                out = ParsedOutcome(status="passed", label="Passed", vote_kind="named")
                _apply_roll(out, roll)
                first = _MOTION_SENT_RE.search(seg)
                start = first.start() if first else blocks[0].start
                out.as_written = squash(seg[start : blocks[0].end])
                return out
        notes.append(f"{where}: vote recorded but the result is not stated; no outcome stored")
        return None

    st = _thus_status(thus, seg)
    if st is None:
        notes.append(
            f"{where}: could not read the result {squash(thus.group(0))!r}; no outcome stored"
        )
        return None
    status, label = st
    before = [b for b in blocks if b.end <= thus.start() + 1]
    first = _MOTION_SENT_RE.search(seg)
    start = min(
        first.start() if first else thus.start(), before[0].start if before else thus.start()
    )
    out = ParsedOutcome(
        status=status, label=label, vote_kind=None, as_written=squash(seg[start : thus.end()])
    )
    if not before:
        return out
    decisive = before[-1]
    earlier = before[:-1]
    if any(not _PROCEDURAL_CONTEXT.search(b.context) for b in earlier):
        notes.append(f"{where}: several votes recorded; result kept without counts")
        return out
    if status == "passed" and any(_AMEND_CONTEXT.search(b.context) for b in earlier):
        out.label = "Passed as amended"
    if _is_voice(decisive):
        out.vote_kind = "voice"
        if status == "passed":
            out.label += " by voice vote"
        return out
    roll = _roll(decisive, seg, present, absent, notes, where)
    if roll:
        _apply_roll(out, roll)
    return out


def _apply_roll(out: ParsedOutcome, roll: list[tuple[str, str]]) -> None:
    out.roll = roll
    out.vote_kind = "named"
    out.yes = sum(1 for _, p in roll if p == "yes")
    out.no = sum(1 for _, p in roll if p == "no")
    out.abstain = sum(1 for _, p in roll if p == "abstain")
    out.absent = sum(1 for _, p in roll if p == "absent")
    if out.status in ("passed", "failed"):
        out.label = f"{out.label} {out.yes}-{out.no}"
    else:
        out.label = f"{out.label}, {out.yes}-{out.no}"


def _title(desc: str) -> str:
    t = re.sub(r"^(?:an?|the)\s+", "", desc.strip(), flags=re.I)
    t = re.sub(r"^late item\s+", "", t, flags=re.I)
    t = t.rstrip(" .:,")
    return t[:1].upper() + t[1:]


def parse_journal(text: str, roster: list[str] | None = None) -> ParsedJournal:
    """Parse one journal's OCR text. ``roster`` (current member names) only
    respells attendance names; nobody is added from it."""
    text = _clean_text(text)
    opening = _OPEN_RE.search(text)
    head_start = max(0, (opening.start() if opening else 0) - 400)
    header = text[head_start : opening.start() if opening else 400]
    body = text[opening.start() :] if opening else text
    adj = _ADJOURN_RE.search(body)
    if adj:
        body = body[: adj.end()]
    flat = squash(body)
    notes: list[str] = []

    if re.search(r"SPECIAL CALLED", header, re.I) or re.search(
        r"met in special session", flat[:200], re.I
    ):
        kind = "special"
    elif re.search(r"ORGANIZATIONAL", header, re.I):
        kind = "organizational"
    else:
        kind = "regular"
    amended = bool(re.search(r"AMENDED JOURNAL", header, re.I))
    meeting_date = find_date(flat[:300]) or find_date(header)
    start_time = None
    tm = re.match(r"[^.]*?\b\d{4},?\s+at\s+(\d{1,2}:\d{2}\s*[ap]\.?\s*m\.?)", flat[:300], re.I)
    if tm:
        start_time = find_time(tm.group(1))

    present: list[str] = []
    absent: list[str] = []
    pm = _PRESENT_RE.search(flat)
    if pm:
        present = _canon(_split_names(pm.group(1)), roster)
        absent_text = re.split(r"\.\s", pm.group(2) + " ")[0]
        absent = _canon(_split_names(absent_text), roster)
        # "Absent: Justice Jordan Sowers. Vacant Position District 11." The
        # vacancy is not a member.
        absent = [a for a in absent if not re.search(r"vacant|position|district", a, re.I)]
    else:
        notes.append("attendance not found; roll calls not stored")

    items: list[JournalItem] = []
    ordinal = 0

    def add(
        key: str,
        section: str | None,
        number: str | None,
        kind_: str,
        title: str,
        seg: str,
        outcome: ParsedOutcome | None,
        cases: list[str] | None = None,
        sponsor: str | None = None,
    ) -> None:
        nonlocal ordinal
        ordinal += 1
        keys = {j.item.item_key for j in items}
        base, n = key, 2
        while key in keys:
            key = f"{base}#{n}"
            n += 1
        items.append(
            JournalItem(
                ParsedItem(
                    item_key=key,
                    ordinal=ordinal,
                    section=section,
                    number=number,
                    kind=kind_,
                    title=title,
                    text=squash(seg),
                    sponsor=sponsor,
                    case_numbers=cases or [],
                ),
                outcome,
            )
        )

    sections = list(_SECTION_RE.finditer(flat))
    first_section = sections[0].start() if sections else len(flat)

    # Approval of the previous journal, before the first section heading.
    pre = flat[:first_section]
    jm = _JOURNAL_MOTION_RE.search(pre)
    if jm:
        seg = pre[pre.rfind(".", 0, jm.start()) + 1 :].strip()
        prev = find_date(jm.group(1))
        title = "Approve the Journal of Proceedings" + (
            f" for {prev.strftime('%B')} {prev.day}, {prev.year}" if prev else ""
        )
        add(
            "journal:minutes",
            None,
            None,
            "procedural",
            title,
            seg,
            _outcome(seg, present, absent, notes, "journal approval"),
        )

    # Cut points: section headings, numbered items, late item requests.
    cuts: list[tuple[int, str, re.Match]] = []
    for m in sections:
        cuts.append((m.start(), "section", m))
    for m in _ITEM_RE.finditer(flat, first_section):
        cuts.append((m.start(), "item", m))
    for m in _LATE_RE.finditer(flat, first_section):
        cuts.append((m.start(), "late", m))
    cuts.sort(key=lambda c: c[0])
    section = None
    for i, (pos, what, m) in enumerate(cuts):
        end = cuts[i + 1][0] if i + 1 < len(cuts) else len(flat)
        seg = flat[pos:end].strip()
        if what == "section":
            section = re.sub(r"COMM+ENTS", "COMMENTS", m.group(1)).title().replace("&", "and")
            rest = flat[m.end() : end].strip()
            if m.group(1) == "UNFINISHED BUSINESS" and re.search(r"made a motion", rest, re.I):
                desc = _DESC_STOP.split(rest, maxsplit=1)[0]
                desc = re.split(r"\.\s+Justice\s+\S+\s+made a motion", desc)[0]
                title = _title(desc)
                procedural = is_procedural_title(title) or "journal of proceedings" in title.lower()
                where = f"{section}"
                add(
                    "journal:unfinished",
                    section,
                    None,
                    "procedural" if procedural else "action",
                    title,
                    rest,
                    _outcome(rest, present, absent, notes, where),
                )
            elif m.group(1) in ("NEW BUSINESS",) and _LABEL_RE.search(rest):
                notes.append(f"{section}: votes before the first numbered item are not stored")
            elif m.group(1) not in ("UNFINISHED BUSINESS", "NEW BUSINESS") and re.search(
                r"\bYea\s*:", rest
            ):
                notes.append(f"{section}: a vote under this heading is not stored")
            continue
        if what == "late":
            add(
                "journal:late-item",
                section,
                None,
                "procedural",
                "Add a late item to the agenda",
                seg,
                _outcome(seg, present, absent, notes, "late item request"),
            )
            continue
        word = m.group(1).lower()
        n = _NUM_WORDS.get(word) or (int(word) if word.isdigit() else None)
        rest = seg[m.end() - pos :]
        desc = _DESC_STOP.split(rest, maxsplit=1)[0]
        title = _title(desc)
        where = f"item {n}"
        voted = bool(re.search(r"made a motion|vote was|\bYea\s*:", seg, re.I))
        pulled = bool(re.search(r"pulled by the sponsor|was withdrawn|withdrew the", seg, re.I))
        kind_ = "action" if voted or pulled else "info"
        outcome = _outcome(seg, present, absent, notes, where) if kind_ == "action" else None
        num = _number(seg)
        # "Justice Wilbanks presented the Ordinance", spelled as in the attendance.
        pm_ = re.search(r"Justice\s+(\S+?)\s+presented\b", seg)
        hit = match_last(pm_.group(1), present + absent) if pm_ else None
        add(
            f"journal:item-{n}",
            section,
            str(n) if n else None,
            kind_,
            title,
            seg,
            outcome,
            [num] if num else None,
            f"Justice {hit.split()[-1]}" if hit else None,
        )
    return ParsedJournal(
        meeting_date=meeting_date,
        kind=kind,
        amended=amended,
        start_time=start_time,
        present=present,
        absent=absent,
        items=items,
        notes=notes,
    )
