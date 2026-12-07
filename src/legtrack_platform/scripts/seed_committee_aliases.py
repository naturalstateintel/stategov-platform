"""Seed `committee_aliases` from FTPS canonical names + hand-curated abbreviations.

Step (b) of the media↔platform hearing join (C+aliases). See
`docs/media-platform-join-design.md`.

The seeder is idempotent and safe to re-run after each ingester poll:

- For every row in `committees`, insert/update an alias whose `alias` is
  the canonical committee name as sent by BLR. `source='ftps_canonical'`.
- For each entry in `MANUAL_ALIASES`, find the canonical committee in
  each session whose normalized name matches the target, then insert/
  update an alias for that mapping. `source='manual'`.

When an existing alias's `committee_id` changes, the seeder records a
row in `committee_alias_history` — never silently overwrite (matches
the reconciliation policy in CLAUDE.md).

Usage:
    uv run python -m legtrack_platform.scripts.seed_committee_aliases
    uv run python -m legtrack_platform.scripts.seed_committee_aliases --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..arkleg_committees import alias_key, committee_code, official_row, official_rows
from ..db import session_scope
from ..models import Committee, CommitteeAlias, CommitteeAliasHistory

logger = logging.getLogger(__name__)

# Hand-curated abbreviations and informal naming for the slug-only media
# rows that have no FTPS canonical link. The right-hand side is the
# canonical committee name as it appears in BLR's FTPS feed; the seeder
# resolves it to a `committees.id` in each session where a match exists.
#
# Aliases without a canonical-name match (e.g. caucus rooms that BLR
# doesn't track as committees) are logged and skipped — those need a
# separate non-committee surface to attach to.
MANUAL_ALIASES: list[tuple[str, str]] = [
    # Aliases where media titles differ from BLR's canonical naming.
    # Self-ref entries (alias == canonical) are omitted — the
    # ftps_canonical pass covers those.
    (
        "ALC-EXECUTIVE SUBCOMMITTEE",
        "ARKANSAS LEGISLATIVE COUNCIL-EXECUTIVE SUBCOMMITTEE",
    ),
    ("JBC", "JOINT BUDGET COMMITTEE"),
    # House revenue feed uses "TAXATION-" where media titles use "TAX -".
    ("REVENUE & TAX - HOUSE", "REVENUE & TAXATION- HOUSE"),
    # Caucus + leadership rooms: BLR doesn't carry these as committee
    # rows. They will stay unresolved until we have a non-committee
    # surface to attach to. Kept here as documentation of intent.
    ("HOUSE CAUCUS", "HOUSE CAUCUS"),
    ("SENATE CAUCUS", "SENATE CAUCUS"),
    ("SPEAKER'S OFFICE", "OFFICE OF THE SPEAKER"),
    ("SENATE PRO TEMPORE", "OFFICE OF THE PRESIDENT PRO TEMPORE"),
]


def normalize(name: str) -> str:
    """Uppercase, strip, collapse internal whitespace. Punctuation preserved.

    `JOINT BUDGET COMMITTEE` and `Joint  Budget Committee` collide; `ALC` and
    `A.L.C.` do not — punctuation collisions are an alias problem, not a
    normalization problem.
    """
    return re.sub(r"\s+", " ", name.strip().upper())


@dataclass
class SeedStats:
    inserted: int = 0
    bumped: int = 0
    remapped: int = 0
    unresolved_manual: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        self.unresolved_manual = []


async def _upsert_alias(
    db: AsyncSession,
    *,
    session_id,
    committee_id,
    alias: str,
    source: str,
    stats: SeedStats,
    dry_run: bool,
) -> None:
    normalized = normalize(alias)
    row = (
        await db.execute(
            select(CommitteeAlias).where(
                CommitteeAlias.session_id == session_id,
                CommitteeAlias.normalized == normalized,
            )
        )
    ).scalar_one_or_none()

    if row is None:
        stats.inserted += 1
        if dry_run:
            return
        new_alias = CommitteeAlias(
            session_id=session_id,
            committee_id=committee_id,
            alias=alias,
            normalized=normalized,
            source=source,
        )
        db.add(new_alias)
        # Flush so the alias gets an id before we attach the audit row.
        await db.flush()
        db.add(
            CommitteeAliasHistory(
                alias_id=new_alias.id,
                old_committee_id=None,
                new_committee_id=committee_id,
                source=source,
                notes="initial seed",
            )
        )
        return

    if row.committee_id != committee_id:
        stats.remapped += 1
        if dry_run:
            return
        db.add(
            CommitteeAliasHistory(
                alias_id=row.id,
                old_committee_id=row.committee_id,
                new_committee_id=committee_id,
                source=source,
                notes="seeder remap",
            )
        )
        row.committee_id = committee_id
        row.source = source
        row.alias = alias
    else:
        stats.bumped += 1

    # Bump last_seen on every observation, even no-op ones — signals
    # "this alias is still in use" vs. dead aliases that could be pruned.
    if not dry_run:
        from sqlalchemy import func as _f

        row.last_seen = _f.now()


async def seed_feed_aliases(db: AsyncSession, session_id, aliases: dict[str, str]) -> None:
    """Remember feed code aliases after a shortened Committees.txt drops them."""
    if not aliases:
        return
    targets = dict((await db.execute(
        select(Committee.arkleg_committee_id, Committee.id).where(
            Committee.session_id == session_id,
            Committee.arkleg_committee_id.in_(set(aliases.values())),
        ).with_for_update()
    )).all())
    stats = SeedStats()
    for alias, code in sorted(aliases.items()):
        await _upsert_alias(
            db, session_id=session_id, committee_id=targets[code], alias=alias,
            source="ftps_canonical", stats=stats, dry_run=False,
        )


async def seed_canonical(db: AsyncSession, stats: SeedStats, dry_run: bool, *, session_id=None) -> None:
    stmt = select(Committee)
    if session_id is not None:
        stmt = stmt.where(Committee.session_id == session_id)
    committees = (await db.execute(stmt)).scalars().all()
    official = await official_rows(db, committees)
    for c in committees:
        target = official_row(c, official)
        await _upsert_alias(
            db,
            session_id=c.session_id,
            committee_id=target.id,
            alias=c.name,
            source="ftps_canonical",
            stats=stats,
            dry_run=dry_run,
        )
    for target in official.values():
        if normalize(target.name) != alias_key(target.name):
            await _upsert_alias(
                db, session_id=target.session_id, committee_id=target.id,
                alias=alias_key(target.name), source="manual", stats=stats, dry_run=dry_run,
            )


async def _seed_prefix_swap(
    db: AsyncSession,
    *,
    canonical_prefix: str,
    alias_prefix: str,
    stats: SeedStats,
    dry_run: bool,
) -> None:
    """For every committee whose name starts with `canonical_prefix`,
    seed an alias formed by swapping the prefix for `alias_prefix`.

    `source='manual'` even though aliases are derived — the derivation
    rule itself is a manual editorial choice that the operator owns.
    """
    rows = (
        await db.execute(
            select(Committee.id, Committee.session_id, Committee.name).where(
                Committee.name.startswith(canonical_prefix)
            )
        )
    ).all()
    for committee_id, session_id, name in rows:
        if committee_code(name):
            continue
        suffix = name[len(canonical_prefix):]
        alias = f"{alias_prefix}{suffix}"
        await _upsert_alias(
            db,
            session_id=session_id,
            committee_id=committee_id,
            alias=alias,
            source="manual",
            stats=stats,
            dry_run=dry_run,
        )


async def seed_alc_pattern(
    db: AsyncSession, stats: SeedStats, dry_run: bool
) -> None:
    """For every `ARKANSAS LEGISLATIVE COUNCIL-X` committee, also seed
    `ALC-X` as an alias.

    The arkleg.state.ar.us calendar HTML uses the abbreviated form for
    ALC subcommittees (e.g. `ALC-PEER`, `ALC-PERSONNEL`). The FTPS
    canonical pass only seeds the full form, so these media titles
    don't resolve without this pattern pass.
    """
    await _seed_prefix_swap(
        db,
        canonical_prefix="ARKANSAS LEGISLATIVE COUNCIL-",
        alias_prefix="ALC-",
        stats=stats,
        dry_run=dry_run,
    )


async def seed_jbc_pattern(
    db: AsyncSession, stats: SeedStats, dry_run: bool
) -> None:
    """For every `JOINT BUDGET COMMITTEE-X` committee, also seed `JBC-X`
    as an alias.

    Platform has TWO families of JBC subcommittees:
      - `ARKANSAS LEGISLATIVE COUNCIL-JOINT BUDGET COMMITTEE X` — the
        ALC-housed JBC working groups (e.g. HEALTH DEPARTMENT,
        PARKS AND TOURISM). The ALC-pattern pass already aliases these
        as `ALC-JOINT BUDGET COMMITTEE X`.
      - `JOINT BUDGET COMMITTEE-X` — the standalone JBC subcommittees
        (e.g. SPECIAL LANGUAGE, PERSONNEL, PEER REVIEW). The media
        calendar HTML abbreviates *these* as `JBC-X`. This pass.

    Where a name collision occurs between the two families (e.g. both
    have a "PERSONNEL" subcommittee), the JBC-pattern pass runs after
    the ALC pass so the JOINT BUDGET COMMITTEE-X canonical wins for
    the `JBC-X` alias, with a `committee_alias_history` row recording
    the remap.
    """
    await _seed_prefix_swap(
        db,
        canonical_prefix="JOINT BUDGET COMMITTEE-",
        alias_prefix="JBC-",
        stats=stats,
        dry_run=dry_run,
    )


async def seed_manual(db: AsyncSession, stats: SeedStats, dry_run: bool) -> None:
    # One pass over committees: build a map normalized(name) → list of
    # (committee_id, session_id). Then each manual alias is one dict
    # lookup instead of a full table scan.
    rows = (
        await db.execute(
            select(Committee.id, Committee.session_id, Committee.name).where(
                Committee.name.is_not(None)
            )
        )
    ).all()
    by_normalized: dict[str, list[tuple]] = {}
    for cid, sid, cname in rows:
        by_normalized.setdefault(normalize(cname), []).append((cid, sid))

    for alias_text, canonical_name in MANUAL_ALIASES:
        target = normalize(canonical_name)
        matches = by_normalized.get(target)
        if not matches:
            stats.unresolved_manual.append(alias_text)
            continue
        for committee_id, session_id in matches:
            await _upsert_alias(
                db,
                session_id=session_id,
                committee_id=committee_id,
                alias=alias_text,
                source="manual",
                stats=stats,
                dry_run=dry_run,
            )


async def main(dry_run: bool = False) -> SeedStats:
    stats = SeedStats()
    async with session_scope() as db:
        await seed_canonical(db, stats, dry_run)
        await seed_manual(db, stats, dry_run)
        await seed_alc_pattern(db, stats, dry_run)
        await seed_jbc_pattern(db, stats, dry_run)
        if dry_run:
            await db.rollback()
        # else: session_scope handles commit
    return stats


def _cli() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute changes and roll back. Reports counts but writes nothing.",
    )
    p.add_argument(
        "--verbose", "-v", action="store_true", help="Verbose logging."
    )
    args = p.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    stats = asyncio.run(main(dry_run=args.dry_run))

    print(f"inserted: {stats.inserted}")
    print(f"remapped: {stats.remapped}")
    print(f"bumped:   {stats.bumped}")
    if stats.unresolved_manual:
        print(f"unresolved manual aliases ({len(stats.unresolved_manual)}):")
        for a in stats.unresolved_manual:
            print(f"  - {a}")
    if args.dry_run:
        print("(dry run — no changes committed)")


if __name__ == "__main__":
    _cli()
