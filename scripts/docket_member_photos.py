"""Official portraits for local members: build the review files, then apply them.

Two steps, so no face reaches the app before a person has looked at it.

    # Read each body's roster page and write docket/photo_review/<slug>.{json,html}
    DATABASE_URL=... uv run python scripts/docket_member_photos.py review [slug ...]

    # After a person sets approved, reviewed_by and reviewed_at in <slug>.json
    DATABASE_URL=... uv run python scripts/docket_member_photos.py apply <slug> [--commit]

    # Then keep our own copy of each applied photo, which the API serves
    DATABASE_URL=... uv run python scripts/docket_member_photos.py mirror [slug ...] [--commit]

``review`` reads the members from the database and writes only the review
files; an approval already in a file carries over when the member, the URL and
the image bytes are unchanged. ``apply`` and ``mirror`` are dry runs unless
``--commit`` is given. ``mirror`` copies only bytes whose SHA-256 is the one
in the review, and with ``--commit`` deletes copies no member uses any more.
Fetches go through the polite layer. See legtrack_platform.docket.photos.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.docket import photos, polite, store


def _url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        sys.exit("DATABASE_URL is not set")
    if url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
    return url


async def review(slugs: list[str]) -> None:
    engine = create_async_engine(_url())
    maker = async_sessionmaker(engine, expire_on_commit=False)
    client = store.crawler_client(hosts=polite.MemoryHostStore(), cache=None)
    try:
        async with client, maker() as db:
            for slug in slugs:
                built = await photos.build_review(
                    db, client, slug, previous=photos.read_review(slug)
                )
                jpath, hpath = photos.write_review(built)
                print(f"{slug}: {built['counts']}, {len(built['skipped'])} images not paired")
                print(f"  {jpath}\n  {hpath}")
    finally:
        await engine.dispose()


async def apply(slug: str, commit: bool) -> None:
    built = photos.read_review(slug)
    if built is None:
        sys.exit(f"no review file for {slug}; run review first")
    engine = create_async_engine(_url())
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as db:
            counts = await photos.apply_review(db, built)
            if commit:
                await db.commit()
            else:
                await db.rollback()
            print(f"{slug}: {counts}" + ("" if commit else " (dry run, nothing written)"))
    finally:
        await engine.dispose()


async def mirror(slugs: list[str], commit: bool) -> None:
    reviews = []
    for slug in slugs:
        built = photos.read_review(slug)
        if built is None:
            sys.exit(f"no review file for {slug}; run review first")
        reviews.append(built)
    engine = create_async_engine(_url())
    maker = async_sessionmaker(engine, expire_on_commit=False)
    client = store.crawler_client(hosts=polite.MemoryHostStore(), cache=None)
    try:
        async with client, maker() as db:
            now = datetime.now(UTC)
            for built in reviews:
                out = await photos.mirror_review(db, client, built, now)
                print(f"{built['body_slug']}: {out['counts']}")
                for problem in out["problems"]:
                    print(f"  {problem}")
            if commit:
                pruned = await photos.prune_copies(db)
                await db.commit()
                print(f"deleted {pruned} copies no member uses")
            else:
                await db.rollback()
                print("dry run, nothing written")
    finally:
        await engine.dispose()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("review", help="write the review files")
    r.add_argument("slugs", nargs="*", default=list(photos.ROSTER_PAGES))
    a = sub.add_parser("apply", help="write approved photos to the members")
    a.add_argument("slug", choices=sorted(photos.ROSTER_PAGES))
    a.add_argument("--commit", action="store_true", help="write; without it, a dry run")
    m = sub.add_parser("mirror", help="copy the applied photos the API serves")
    m.add_argument("slugs", nargs="*", default=list(photos.ROSTER_PAGES))
    m.add_argument("--commit", action="store_true", help="write; without it, a dry run")
    args = ap.parse_args()
    if args.cmd == "review":
        unknown = set(args.slugs) - set(photos.ROSTER_PAGES)
        if unknown:
            sys.exit(f"no roster page listed for {sorted(unknown)}")
        asyncio.run(review(args.slugs))
    elif args.cmd == "mirror":
        unknown = set(args.slugs) - set(photos.ROSTER_PAGES)
        if unknown:
            sys.exit(f"no roster page listed for {sorted(unknown)}")
        asyncio.run(mirror(args.slugs, args.commit))
    else:
        asyncio.run(apply(args.slug, args.commit))


if __name__ == "__main__":
    main()
