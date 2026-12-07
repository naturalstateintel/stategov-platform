"""ArkLeg committee identities shared by the FTP feed and calendar aliases."""

import re

from sqlalchemy import func, select

from .models import Committee, Session

# Codes from the ArkLeg committee roster. ALC-JBC Personnel (013) and
# ALC-JBC Special Language (019) are separately constituted committees.
CODE_ALIAS_PREFIX = "ARKLEG COMMITTEE CODE: "

COMMITTEES = {
    "027": "JOINT BUDGET COMMITTEE-PERSONNEL",
    "028": "JOINT BUDGET COMMITTEE-SPECIAL LANGUAGE",
    "049": "ARKANSAS LEGISLATIVE COUNCIL-OCCUPATIONAL LICENSING REVIEW SUBCOMMITTEE",
}


def _name_key(name: str) -> str:
    return " ".join(re.sub(r"[-\u2013\u2014]", " ", name.upper()).split())


_CODES = {}
for code, subject in (("027", "PERSONNEL"), ("028", "SPECIAL LANGUAGE")):
    for prefix in ("JBC", "JOINT BUDGET", "JOINT BUDGET COMMITTEE"):
        for suffix in ("", " SUBCOMMITTEE"):
            _CODES[f"{prefix} {subject}{suffix}"] = code
for prefix in ("", "ALC ", "ARKANSAS LEGISLATIVE COUNCIL "):
    for suffix in ("", " REVIEW", " REVIEW SUBCOMMITTEE"):
        _CODES[f"{prefix}OCCUPATIONAL LICENSING{suffix}"] = "049"


def committee_code(name: str) -> str | None:
    return _CODES.get(_name_key(name))


def alias_key(name: str) -> str:
    code = committee_code(name)
    return COMMITTEES[code] if code else " ".join(name.upper().split())


def known_names(code: str | None = None):
    """SQL counterpart to _name_key, restricted to the same explicit aliases."""
    key = func.trim(
        func.regexp_replace(func.upper(Committee.name), "[-\u2013\u2014[:space:]]+", " ", "g")
    )
    return key.in_([name for name, family in _CODES.items() if code is None or family == code])


async def official_rows(db, committees):
    """Official rows for known spellings, keyed by session and committee code."""
    sessions = {c.session_id for c in committees if c and committee_code(c.name)}
    if not sessions:
        return {}
    rows = await db.scalars(
        select(Committee)
        .join(Session)
        .where(
            Session.jurisdiction == "AR",
            Session.id.in_(sessions),
            known_names(),
        )
    )
    official = {}
    for c in sorted(
        rows,
        key=lambda c: (
            c.arkleg_committee_id != committee_code(c.name),
            c.arkleg_committee_id or "~",
            c.id,
        ),
    ):
        official.setdefault((c.session_id, committee_code(c.name)), c)
    return official


def official_row(committee, official):
    if committee is None:
        return None
    return official.get((committee.session_id, committee_code(committee.name)), committee)
