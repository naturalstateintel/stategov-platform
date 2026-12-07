"""Which earlier agenda items took up the same question as this one.

Two items are about the same question when they share something the agenda
prints, never a guess:

- ``case_number``: the same planning case ("ZONE-0726-000804"), for example the
  Planning Commission's hearing and the council ordinance that follows it.
- ``ordinance``: the same ordinance title in the same body, which is how one
  ordinance shows up again at its second and third readings.
- ``address``: the same street address or block in both items' titles
  ("118-120 Damascus Rd" and "118-120 Damascus Road").
- ``vendor``: the same company named as the other party ("a bid from X",
  "an agreement with X").

Each link carries the kind and the value as printed, so the app can say why two
items are connected.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .parsing import find_address

KIND_ORDER = ("case_number", "ordinance", "address", "vendor")

_DIRS = {"north": "n", "south": "s", "east": "e", "west": "w"}
_SUFFIX = {
    "avenue": "ave", "street": "st", "drive": "dr", "road": "rd", "boulevard": "blvd",
    "lane": "ln", "parkway": "pkwy", "court": "ct", "circle": "cir", "place": "pl",
    "highway": "hwy", "terrace": "ter", "trail": "trl",
}  # fmt: skip


def address_key(address: str | None) -> str | None:
    if not address:
        return None
    words = re.sub(r"[^a-z0-9\- ]+", " ", address.lower()).split()
    out = [_SUFFIX.get(w, _DIRS.get(w, w)) for w in words]
    return " ".join(out) or None


def case_keys(cases: list[str] | None) -> set[str]:
    # "ZONE-0726-000804" and "ZONE-0726- 000804" (a line break in the PDF) are one case.
    return {re.sub(r"\s+", "", c).upper() for c in cases or [] if c}


_READING = re.compile(
    r"\b(?:first|second|third|1st|2nd|3rd)\s+(?:and\s+final\s+|of\s+(?:two|three)\s+)?"
    r"readings?\b",
    re.I,
)


def ordinance_key(title: str, kind: str) -> str | None:
    """The ordinance's own words, without reading markers and requests to waive them."""
    if kind == "procedural" or "ordinance" not in title.lower():
        return None
    t = re.split(r"\*|Requesting\b", title, maxsplit=1)[0]
    t = _READING.sub(" ", t)
    words = re.sub(r"[^a-z0-9 ]+", " ", t.lower()).split()
    return " ".join(words) if len(words) >= 10 else None


_VENDOR = re.compile(
    r"\b(?:with|from)\s+(?:the\s+)?"
    r"((?:[A-Z][\w'&.\-]*,?\s+(?:(?:and|&|of)\s+)?){0,6}?"
    r"(?:Inc|LLC|L\.L\.C|Ltd|Corporation|Corp|Company|Co)\b\.?)"
)


def vendor_keys(text: str) -> dict[str, str]:
    """{normalized name: name as printed} for companies named as the other party."""
    out = {}
    for m in _VENDOR.finditer(" ".join(text.split())):
        printed = m.group(1).strip().rstrip(".,")
        key = re.sub(r"[^a-z0-9 ]+", " ", printed.lower())
        key = re.sub(r"\b(?:inc|llc|l l c|ltd|corporation|corp|company|co)\b", " ", key)
        key = " ".join(key.split())
        if key:
            out[key] = printed
    return out


@dataclass
class Keys:
    cases: set[str] = field(default_factory=set)
    ordinance: str | None = None
    address: str | None = None
    address_printed: str | None = None
    vendors: dict[str, str] = field(default_factory=dict)


def item_keys(
    title: str, text: str | None, kind: str, cases: list[str] | None, location: dict | None
) -> Keys:
    full = f"{title} {text or ''}"
    # Only an address in the item's own title says what the item is about. One in
    # the body text is often a mailing address ("Main Street Russellville, 1801 ...").
    loc = (location or {}).get("address")
    printed = loc if loc and loc in " ".join(title.split()) else find_address(title)
    return Keys(
        cases=case_keys(cases),
        ordinance=ordinance_key(title, kind),
        address=address_key(printed),
        address_printed=printed,
        vendors=vendor_keys(full) if kind != "procedural" else {},
    )


def match(this: Keys, this_body, other: Keys, other_body) -> dict | None:
    """The strongest shared key between two items, or None."""
    shared_cases = this.cases & other.cases
    if shared_cases:
        return {"kind": "case_number", "value": sorted(shared_cases)[0]}
    if this.ordinance and this.ordinance == other.ordinance and this_body == other_body:
        return {"kind": "ordinance", "value": None}
    if this.address and this.address == other.address:
        return {"kind": "address", "value": this.address_printed}
    shared = sorted(set(this.vendors) & set(other.vendors))
    if shared:
        return {"kind": "vendor", "value": this.vendors[shared[0]]}
    return None
