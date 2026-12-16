"""Pure name-identity helpers for the Public-scope People DB.

No database, no network. Everything here is deterministic so the same spoken
name always resolves the same way, and so the matching rules are testable on
their own:

- `normalize_name` folds case, accents, punctuation, honorifics and suffixes.
- `phonetic_key` is a compact consonant-skeleton code (Soundex-family, tuned
  for ASR mishearings like "Dismang" / "Dissmang" / "Dismange").
- `name_match` scores a stated name against a candidate's names/aliases and
  says which kind of match it was (exact, alias, phonetic, fuzzy).
- `org_matches` / `title_matches` are the second and third identity keys used
  by the two-key merge rule: a person is only ever attached to an existing
  canonical record when the name AND at least one more key agree.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

PERSON_KINDS = (
    "legislator",
    "agency_official",
    "lobbyist",
    "legislative_staff",
    "local_official",
    "advocate",
    "public_witness",
)
VERIFICATION_STATUSES = ("verified", "self_identified", "inferred")
ALIAS_TYPES = ("formal", "nickname", "title_ref", "former_name", "phonetic_asr")
ORG_TYPES = (
    "state_agency",
    "lobbying_firm",
    "association",
    "corporation",
    "university",
    "municipality",
    "legislature",
    "board_commission",
    "other",
)
REL_TYPES = (
    "employee",
    "registered_lobbyist_for",
    "committee_chair",
    "committee_member",
    "board_member",
    "staff",
    "consultant",
)
POSITIONS = ("for", "against", "neutral", "informational", "unknown")
ATTRIBUTION_STATUSES = ("confirmed", "self_identified", "inferred")
CLAIM_KINDS = ("identity", "affiliation", "spelling", "role", "appearance")
EVIDENCE_STATES = ("verified", "inferred", "superseded")

# Leading honorifics / office titles stripped before comparing names. Kept as
# whole tokens so "Rep" inside "Repass" is never touched.
_HONORIFICS = {
    "mr",
    "mrs",
    "ms",
    "miss",
    "mx",
    "dr",
    "doctor",
    "prof",
    "professor",
    "rep",
    "representative",
    "sen",
    "senator",
    "chair",
    "chairman",
    "chairwoman",
    "chairperson",
    "cochair",
    "vice",
    "madam",
    "mister",
    "hon",
    "honorable",
    "judge",
    "director",
    "secretary",
    "commissioner",
    "chief",
    "deputy",
    "speaker",
    "president",
    "pro",
    "tem",
    "gov",
    "governor",
    "lt",
    "lieutenant",
    "attorney",
    "general",
    "mayor",
}
_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v", "esq", "phd", "md", "jd", "cpa"}

_ORG_STOPWORDS = {
    "the",
    "of",
    "and",
    "for",
    "inc",
    "llc",
    "llp",
    "pllc",
    "pa",
    "co",
    "corp",
    "corporation",
    "company",
    "ltd",
    "association",
    "assn",
    "assoc",
    "dept",
    "department",
    "arkansas",
    "ar",
    "state",
    "a",
}

# Common first-name nicknames, both directions. Small and deliberate; the
# alias table carries anything person-specific.
_NICKNAMES: dict[str, set[str]] = {
    "william": {"bill", "will", "billy", "willie"},
    "robert": {"bob", "rob", "bobby", "robbie"},
    "richard": {"rick", "dick", "rich", "ricky"},
    "james": {"jim", "jimmy", "jamie"},
    "john": {"jack", "johnny"},
    "jonathan": {"jon", "jonny"},
    "joseph": {"joe", "joey"},
    "thomas": {"tom", "tommy"},
    "michael": {"mike", "mickey"},
    "charles": {"charlie", "chuck"},
    "christopher": {"chris"},
    "daniel": {"dan", "danny"},
    "david": {"dave"},
    "edward": {"ed", "eddie", "ted"},
    "elizabeth": {"liz", "beth", "betsy", "lizzie", "eliza"},
    "katherine": {"kate", "kathy", "katie"},
    "catherine": {"cathy", "kate", "katie"},
    "margaret": {"maggie", "peggy", "meg"},
    "patricia": {"pat", "patty", "trish"},
    "patrick": {"pat"},
    "rebecca": {"becky"},
    "jennifer": {"jen", "jenny"},
    "stephen": {"steve"},
    "steven": {"steve"},
    "timothy": {"tim"},
    "anthony": {"tony"},
    "benjamin": {"ben"},
    "samuel": {"sam"},
    "matthew": {"matt"},
    "andrew": {"andy", "drew"},
    "gregory": {"greg"},
    "kenneth": {"ken", "kenny"},
    "ronald": {"ron", "ronnie"},
    "donald": {"don", "donnie"},
    "lawrence": {"larry"},
    "jeffrey": {"jeff"},
    "joshua": {"josh"},
    "nicholas": {"nick"},
    "alexander": {"alex"},
    "deborah": {"deb", "debbie"},
    "susan": {"sue", "susie"},
    "kimberly": {"kim"},
    "jacqueline": {"jackie"},
    "frederick": {"fred"},
    "douglas": {"doug"},
    "terrence": {"terry"},
    "theodore": {"ted", "teddy"},
}
_NICK_TO_FORMAL: dict[str, set[str]] = {}
for _formal, _nicks in _NICKNAMES.items():
    for _n in _nicks:
        _NICK_TO_FORMAL.setdefault(_n, set()).add(_formal)


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.lower().replace("\u2019", "'")
    text = re.sub(r"'", "", text)  # O'Neal -> oneal
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def normalize_name(name: str | None) -> str:
    """Case/accent/punctuation fold with honorifics and suffixes removed.

    "Sen. Jonathan Dismang, Jr." -> "jonathan dismang".
    Never returns an empty string for a non-empty name that is ALL honorific
    (e.g. "Chairman"): falls back to the plain fold so a row can still key.
    """
    if not name:
        return ""
    # "Last, First" -> "First Last" when there is exactly one comma and the
    # tail isn't a suffix.
    raw = name.strip()
    if raw.count(",") == 1:
        head, tail = (p.strip() for p in raw.split(","))
        if tail and _fold(tail) not in _SUFFIXES and head and " " not in head.strip():
            raw = f"{tail} {head}"
    folded = _fold(raw)
    tokens = folded.split()
    # Strip leading honorifics, trailing suffixes; drop lone middle initials.
    while tokens and tokens[0] in _HONORIFICS and len(tokens) > 1:
        tokens.pop(0)
    while tokens and tokens[-1] in _SUFFIXES and len(tokens) > 1:
        tokens.pop()
    if len(tokens) > 2:
        tokens = [tokens[0]] + [t for t in tokens[1:-1] if len(t) > 1] + [tokens[-1]]
    return " ".join(tokens) or folded


def normalize_org(name: str | None) -> str:
    """Org-name fold that ignores corporate boilerplate and "Arkansas"."""
    folded = _fold(name or "")
    folded = folded.replace(" & ", " and ")
    tokens = [t for t in folded.split() if t not in _ORG_STOPWORDS]
    return " ".join(tokens) or folded


def surname(normalized: str) -> str:
    parts = normalized.split()
    return parts[-1] if parts else ""


def given_name(normalized: str) -> str:
    parts = normalized.split()
    return parts[0] if len(parts) > 1 else ""


def first_names_compatible(a: str, b: str) -> bool:
    """True when two given names are equal, nickname-equivalent, or one is an initial."""
    if not a or not b:
        return True  # surname-only reference: don't veto
    if a == b:
        return True
    if len(a) == 1 or len(b) == 1:
        return a[0] == b[0]
    fa = _NICK_TO_FORMAL.get(a, set()) | {a}
    fb = _NICK_TO_FORMAL.get(b, set()) | {b}
    if fa & fb:
        return True
    return b in _NICKNAMES.get(a, set()) or a in _NICKNAMES.get(b, set())


_PHON_MAP = {
    **dict.fromkeys("bfpv", "1"),
    **dict.fromkeys("cgjkqsxz", "2"),
    **dict.fromkeys("dt", "3"),
    "l": "4",
    **dict.fromkeys("mn", "5"),
    "r": "6",
}


def _phonetic_token(token: str) -> str:
    """Soundex-family skeleton without the 4-char cap.

    Leading-letter groups that ASR routinely swaps (c/k, ph/f, wr/r, kn/n) are
    folded before coding so "Kristen"/"Christen" and "Phillips"/"Filips" agree.
    """
    t = re.sub(r"[^a-z]", "", token)
    if not t:
        return ""
    # Silent "gh" (Dough/Doe, Haugh/Haw) before folding the rest.
    t = re.sub(r"gh(?=[^aeiouy]|$)", "", t) or t
    for src, dst in (("ph", "f"), ("ck", "k"), ("gh", "g"), ("sch", "sk"), ("tch", "ch")):
        t = t.replace(src, dst)
    for src, dst in (("wr", "r"), ("kn", "n"), ("ps", "s"), ("wh", "w")):
        if t.startswith(src):
            t = dst + t[len(src) :]
    if t[0] in "ck":
        t = "k" + t[1:]
    head = t[0]
    out = [head]
    prev = _PHON_MAP.get(head, "")
    for ch in t[1:]:
        code = _PHON_MAP.get(ch, "")
        if code and code != prev:
            out.append(code)
        if ch not in "hw":
            prev = code
    return "".join(out)


def phonetic_key(name: str | None) -> str:
    """Space-joined per-token phonetic codes of the normalized name."""
    return " ".join(p for p in (_phonetic_token(t) for t in normalize_name(name).split()) if p)


MatchKind = Literal["exact", "alias", "nickname", "phonetic", "fuzzy", "surname"]


@dataclass(frozen=True)
class NameMatch:
    kind: MatchKind
    score: float  # 0..1


def name_match(stated: str, candidate_names: list[str]) -> NameMatch | None:
    """Best match of a stated name against a candidate's canonical name + aliases.

    candidate_names[0] is the canonical name; the rest are aliases. Returns
    None when nothing is close enough to count as a name key at all. A
    surname-only statement ("Dismang") only matches as kind 'surname' and is
    never strong enough on its own for an auto-merge.
    """
    s = normalize_name(stated)
    if not s:
        return None
    s_ph = phonetic_key(stated)
    best: NameMatch | None = None

    def keep(m: NameMatch) -> None:
        nonlocal best
        if best is None or m.score > best.score:
            best = m

    for i, cand in enumerate(candidate_names):
        c = normalize_name(cand)
        if not c:
            continue
        s_tokens = s.split()
        if len(s_tokens) == 1:
            if s == surname(c):
                keep(NameMatch("surname", 0.55))
            elif _phonetic_token(s) == _phonetic_token(surname(c)):
                keep(NameMatch("surname", 0.5))
            continue
        if len(c.split()) == 1:
            # A bare surname alias (e.g. "Rep. Smith" -> "smith") must never match
            # a full stated name with a different given name ("Craig Smith").
            continue
        if s == c:
            keep(NameMatch("exact" if i == 0 else "alias", 1.0 if i == 0 else 0.97))
            continue
        same_surname = surname(s) == surname(c)
        if same_surname and first_names_compatible(given_name(s), given_name(c)):
            keep(NameMatch("nickname", 0.9))
            continue
        if s_ph and s_ph == phonetic_key(cand):
            keep(NameMatch("phonetic", 0.85))
            continue
        ratio = difflib.SequenceMatcher(None, s, c).ratio()
        if ratio >= 0.88 and first_names_compatible(given_name(s), given_name(c)):
            keep(NameMatch("fuzzy", round(ratio * 0.9, 3)))
        elif _phonetic_token(surname(s)) == _phonetic_token(surname(c)) and first_names_compatible(
            given_name(s), given_name(c)
        ):
            keep(NameMatch("phonetic", 0.8))
    return best


def org_matches(stated_org: str | None, candidate_orgs: list[str]) -> bool:
    """Second identity key: the stated organization names one of the candidate's orgs."""
    s = normalize_org(stated_org)
    if not s:
        return False
    s_set = set(s.split())
    for org in candidate_orgs:
        c = normalize_org(org)
        if not c:
            continue
        c_set = set(c.split())
        if s == c or s_set <= c_set or c_set <= s_set:
            return True
        # Acronym: "dhs" vs "human services" ("Department of Human Services").
        acronym = "".join(w[0] for w in _fold(org).split() if w not in {"of", "and", "the", "for"})
        if s.replace(" ", "") == acronym or s.replace(" ", "") == acronym.removeprefix("a"):
            return True
        if len(s_set & c_set) >= 2:
            return True
    return False


def title_matches(stated_title: str | None, candidate_titles: list[str]) -> bool:
    """Third identity key: stated title overlaps a known role title."""
    s = set(_fold(stated_title or "").split()) - {"of", "the", "and", "for", "a"}
    if not s:
        return False
    for t in candidate_titles:
        c = set(_fold(t or "").split()) - {"of", "the", "and", "for", "a"}
        if c and (s <= c or c <= s or len(s & c) >= 2):
            return True
    return False


# ---------------------------------------------------------------------------
# Privacy / anchor guardrail inputs
# ---------------------------------------------------------------------------

# Words in a stated title that mark a public or professional capacity.
_PROFESSIONAL_TITLE_WORDS = {
    "director",
    "secretary",
    "commissioner",
    "deputy",
    "chief",
    "officer",
    "administrator",
    "superintendent",
    "president",
    "ceo",
    "cfo",
    "coo",
    "executive",
    "manager",
    "counsel",
    "attorney",
    "lobbyist",
    "advocate",
    "chair",
    "chairman",
    "chairwoman",
    "board",
    "member",
    "mayor",
    "judge",
    "sheriff",
    "treasurer",
    "clerk",
    "assessor",
    "auditor",
    "professor",
    "dean",
    "chancellor",
    "provost",
    "staff",
    "analyst",
    "specialist",
    "coordinator",
    "consultant",
    "partner",
    "founder",
    "owner",
    "principal",
    "legislative",
    "government",
    "affairs",
    "policy",
    "liaison",
    "spokesperson",
    "representative",
    "registered",
    "general",
    "physician",
    "pharmacist",
}
# Phrases that mean "speaking for myself", which is no anchor at all.
_PRIVATE_CAPACITY = re.compile(
    r"\b(myself|private citizens?|concerned citizens?|citizens?|residents?|"
    r"constituents?|taxpayers?|parents?|moms?|dads?|mothers?|fathers?|grandparents?|"
    r"voters?|homeowners?|individuals?|on my own behalf|retired|retirees?)\b",
    re.I,
)


def is_professional_anchor(stated_org: str | None, stated_title: str | None) -> bool:
    """True only when the self-introduction names a public/professional capacity.

    A bare name, or a capacity like "concerned parent" / "resident of
    Conway", is never an anchor: those witnesses stay hearing-local and are
    never researched on the open web.
    """
    org = (stated_org or "").strip()
    title = (stated_title or "").strip()
    if org and not _PRIVATE_CAPACITY.fullmatch(org.lower().strip()):
        folded = _fold(org)
        if folded and not _PRIVATE_CAPACITY.search(folded) and len(folded) >= 2:
            return True
    if title:
        words = set(_fold(title).split())
        if words & _PROFESSIONAL_TITLE_WORDS and not _PRIVATE_CAPACITY.search(_fold(title)):
            return True
    return False
