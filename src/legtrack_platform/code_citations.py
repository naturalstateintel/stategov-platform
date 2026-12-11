"""Deterministic Arkansas Code citation index. A chapter has an empty section."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .acalink.parser import _NONCODIFY, _SECTION_SPLIT, _denoise

_CODE = r"(?:Arkansas\s+Code(?:\s+Annotated)?|A\.?C\.?A\.?)"
_SIGN = r"(?:§{1,2}|Sections?|Secs?\.?)"
_TITLE = r"(?P<title>2[0-8]|1[0-9]|[1-9])"
_CHAPTER = r"(?P<chapter>[1-9][0-9]{0,2}[A-Z]?)"
_SECTION = r"(?P<section>[1-9][0-9]{0,3}(?:\.[0-9]+)?)"
_DASH = r"\s*-\s*"
_PAIR = _TITLE + _DASH + _CHAPTER
_NUMBER = _PAIR + _DASH + _SECTION
_PROSE = rf"Title\s+{_TITLE},\s*Chapter\s+{_CHAPTER}(?:,\s*Subchapter\s+[0-9]+)?"
_END = r"(?![\w-]|\.\d)"
_SUBDIVISIONS = r"(?:\s*\([A-Z0-9]+\))*"
_SUBDIVISION_LIST = r"(?:\s*(?:and|or|through|-)\s*(?:\([A-Z0-9]+\))+)*"
_SECTION_REF = re.compile(_NUMBER + _END + _SUBDIVISIONS + _SUBDIVISION_LIST, re.I)
_CHAPTER_REF = re.compile(_PROSE + _END, re.I)
_ANCHOR = re.compile(rf"(?:\b{_CODE}\s*(?:{_SIGN}\s*|(?=Title\b))|§{{1,2}}\s*)", re.I)
_LIST_SEPARATOR = re.compile(
    rf"(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or|through)\s+)(?:(?:{_CODE}\s*)?{_SIGN}\s*)?", re.I
)
_QUERY_PREFIX = re.compile(rf"^(?:{_CODE}\s*)?(?:{_SIGN}\s*)?", re.I)
_QUERY_NUMBER = re.compile(_PAIR + rf"(?:{_DASH}{_SECTION}{_SUBDIVISIONS})?", re.I)

# The subject may carry a descriptive "concerning ..., is amended" clause.
# Require the operative verb to govern the citation, never harvest a verb from
# the following sentence or the body introduced by "to read as follows:".
_PASSIVE = re.compile(
    r"\s*(?:,\s*(?:concerning|regarding|relating to)\b[^.;:]{0,300}?,)?\s*,?\s*"
    r"(?:is|are)\s+(?:hereby\s+)?"
    r"(?:(?:amended\s+to\s+)(?P<addition>add|enact)\b|(?P<verb>amended|enacted|repealed|added)\b)",
    re.I,
)
_ACTIVE = re.compile(
    r"\b(?:(?:to\s+)(amend|enact|repeal|add)|(amends|enacts|repeals|adds))\s*$", re.I
)
_VERBS = {"amended": "amends", "enacted": "enacts", "repealed": "repeals", "added": "adds"}
# How far into a "SECTION n." block its enacting clause can start (the same
# bound acalink.parser uses for the amended target).
_ENACTING_CLAUSE_SPAN = 200


@dataclass(frozen=True)
class CodeLocation:
    title: str
    chapter: str
    section: str

    @property
    def citation(self) -> str:
        if self.section:
            return f"{self.title}-{self.chapter}-{self.section}"
        return f"Title {self.title}, Chapter {self.chapter}"

    def sort_key(self) -> tuple:
        chapter = self.chapter.rstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
        section = tuple(int(part) for part in self.section.split(".")) if self.section else ()
        return int(self.title), int(chapter), self.chapter[len(chapter) :], section


@dataclass(frozen=True)
class CodeCitation(CodeLocation):
    action_verb: str


def _location(match: re.Match) -> CodeLocation:
    return CodeLocation(
        match["title"], match["chapter"].upper(), match.groupdict().get("section") or ""
    )


def parse_code_query(query: str) -> CodeLocation | None:
    value = _QUERY_PREFIX.sub("", query.strip(), count=1)
    match = _QUERY_NUMBER.fullmatch(value) or _CHAPTER_REF.fullmatch(value)
    return _location(match) if match else None


def _action(body: str, start: int, end: int) -> tuple[str, int]:
    if match := _PASSIVE.match(body, end):
        if verb := match["addition"]:
            return verb.lower() + "s", match.end()
        return _VERBS[match["verb"].lower()], match.end()
    if match := _ACTIVE.search(body[max(0, start - 16) : start]):
        return (match[1].lower() + "s" if match[1] else match[2].lower()), end
    return "references", end


def parse_code_citations(text: str) -> list[CodeCitation]:
    """Index explicit mentions only. A list shares its clause's action."""
    parts = _SECTION_SPLIT.split(_denoise(text))
    blocks = parts[2::2] if len(parts) > 1 else parts
    found: dict[CodeLocation, str] = {}
    for body in blocks:
        if _NONCODIFY.match(body):
            continue
        end = 0
        operative_end = 0
        first_group = True
        for anchor in _ANCHOR.finditer(body):
            if anchor.start() < end:
                continue
            match = _CHAPTER_REF.match(body, anchor.end()) or _SECTION_REF.match(body, anchor.end())
            if not match:
                continue
            locations = [_location(match)]
            end = match.end()
            if locations[0].section:
                while separator := _LIST_SEPARATOR.match(body, end):
                    member = _SECTION_REF.match(body, separator.end())
                    if not member:
                        break
                    locations.append(_location(member))
                    end = member.end()
            # In a numbered legislative block only the leading target(s) can
            # enact changes, and the enacting clause opens the block. Later
            # mentions, in the proposed or the unchanged statutory text, are
            # references whatever verb happens to follow them.
            verb = "references"
            numbered = len(parts) > 1
            if (first_group and (not numbered or anchor.start() <= _ENACTING_CLAUSE_SPAN)) or (
                not numbered and anchor.start() >= operative_end
            ):
                verb, operative_end = _action(body, anchor.start(), end)
            first_group = False
            for location in locations:
                if found.get(location, "references") == "references":
                    found[location] = verb
    return [
        CodeCitation(loc.title, loc.chapter, loc.section, found[loc])
        for loc in sorted(found, key=CodeLocation.sort_key)
    ]
