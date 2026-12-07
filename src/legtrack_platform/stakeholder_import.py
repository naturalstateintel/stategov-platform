"""Import an Arkansas registration export with python -m legtrack_platform.stakeholder_import FILE.

Each source key in a file represents a complete registration. Repeated client rows
are grouped before upsert. CSV list columns accept JSON arrays or semicolon/pipe
separators; a comma in a principal's legal name is preserved.
"""

import argparse
import asyncio
import csv
import json
import re
from pathlib import Path
from typing import get_args

from sqlalchemy import func, or_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .code_citations import parse_code_query
from .db import session_scope
from .models import StakeholderRegistration
from .stakeholders import RegistrationKind
from .subjects import SUBJECT_CATALOG, parse_subject_list


def _items(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = json.loads(value) if value.lstrip().startswith("[") else re.split(r"[;|\n]", value)
    if not isinstance(value, list):
        value = [value]
    if any(not isinstance(item, (str, int)) for item in value):
        raise ValueError("expected a list of names, subjects, or code locations")
    return [clean for item in value if (clean := " ".join(str(item).split()))]


def _chapter(value: str) -> str:
    if location := parse_code_query(value):
        return f"{location.title}-{location.chapter}"
    title = re.fullmatch(r"(?:title\s+)?([1-9]|1\d|2[0-8])", value, re.I)
    if title:
        return title[1]
    raise ValueError(f"invalid Arkansas Code title or chapter {value!r}")


def _registration(raw: dict) -> dict:
    # Normalize export headers such as "Lobbyist Name", "lobbyist_name", and "LobbyistName".
    row = {re.sub(r"[^a-z0-9]", "", k.lower()): v for k, v in raw.items() if k}

    def field(*names):
        return next((row[key] for key in names if row.get(key) not in (None, "", [])), None)

    lobbyist = field("lobbyistname", "lobbyist") or " ".join(
        str(v)
        for v in (field("firstname", "lobbyistfirstname"), field("lastname", "lobbyistlastname"))
        if v
    )
    principal = field("principalname", "principal", "clientname", "clientemployername")
    registrant = field("name", "registrantname")
    # Client-only exports identify principals. The lobbyist listing identifies
    # the filer by Name/EntityID in JSON and Lobbyist/Filing Entity ID in CSV.
    inferred = "principal" if principal and not (lobbyist or registrant) else "lobbyist"
    kind = str(field("kind", "registrationtype", "registranttype") or inferred).strip().lower()
    if kind not in get_args(RegistrationKind):
        raise ValueError(f"unknown registration kind {kind!r}")
    name = registrant or (lobbyist if kind == "lobbyist" else principal)
    if not isinstance(name, str) or not name.strip():
        raise ValueError("missing registrant name")
    name = " ".join(name.split())
    source_key = field(
        "sourcekey",
        "registrationid",
        "filingentityid",
        "entityid",
        "lobbyistid",
        "filerregistrationguid",
        "clientguid",
        "guid",
        "id",
    )
    clients = field("clients")
    if kind == "lobbyist" and not clients:
        clients = (
            field("clientname", "client", "clientemployername", "employername", "employer")
            or principal
        )
    subjects = parse_subject_list(_items(field("subjects", "subject", "subjectareas")))
    chapters = []
    for value in _items(field("codechapters", "codechapter", "codetitle")):
        if parse_code_query(value):
            chapters.append(_chapter(value))
        else:
            chapters.extend(_chapter(part.strip()) for part in value.split(","))
    year = field("registrationyear", "lobbyingyear", "year")
    return dict(
        source_key=str(source_key if source_key is not None else "").strip()
        or f"{kind}:{name.casefold()}",
        name=name,
        kind=kind,
        clients=_items(clients),
        subjects=[SUBJECT_CATALOG[s] for s in subjects],
        code_chapters=chapters,
        registration_year=int(year) if year else None,
        source_url=field("sourceurl"),
    )


def read_registrations(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        if path.suffix.lower() == ".csv":
            rows = csv.DictReader(stream)
        elif path.suffix.lower() == ".json":
            rows = json.load(stream)
            if isinstance(rows, dict):
                rows = rows.get("registrations", rows.get("data", rows))
            if isinstance(rows, dict):
                rows = rows.get("items")
            if not isinstance(rows, list):
                raise ValueError("expected JSON registration array")
        else:
            raise ValueError("expected a CSV or JSON file")
        grouped = {}
        for index, raw in enumerate(rows, 1):
            try:
                if not isinstance(raw, dict):
                    raise ValueError("expected registration object")
                row = _registration(raw)
                current = grouped.setdefault(row["source_key"], row.copy())
                if (current["kind"], current["name"].casefold()) != (
                    row["kind"],
                    row["name"].casefold(),
                ):
                    raise ValueError("one source key identifies different registrants")
                for key in ("clients", "subjects", "code_chapters"):
                    values = sorted(current[key] + row[key], key=lambda v: (v.casefold(), v))
                    current[key] = list({v.casefold(): v for v in values}.values())
                for key in ("registration_year", "source_url"):
                    if row[key] is not None:
                        current[key] = row[key]
            except (ValueError, TypeError) as exc:
                raise ValueError(f"Registration {index}: {exc}") from exc
    return list(grouped.values())


async def import_registrations(db: AsyncSession, path: Path) -> int:
    rows = read_registrations(path)
    if rows:
        stmt = insert(StakeholderRegistration)
        updates = {k: stmt.excluded[k] for k in rows[0] if k != "source_key"}
        changed = or_(
            *(
                StakeholderRegistration.__table__.c[k].is_distinct_from(v)
                for k, v in updates.items()
            )
        )
        await db.execute(
            stmt.on_conflict_do_update(
                index_elements=["source_key"],
                set_={**updates, "updated_at": func.now()},
                where=changed,
            ),
            rows,
        )
    return len(rows)


async def _run(path: Path) -> None:
    async with session_scope() as db:
        count = await import_registrations(db, path)
    print(f"Imported {count} registrations.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    asyncio.run(_run(parser.parse_args().file))
