"""Dry run of the discovery adapters: what registry bodies have posted.

    python -m legtrack_platform.docket.adapters dry-run --adapter thrillshare --limit 5
    python -m legtrack_platform.docket.adapters dry-run --body bismarck-school-board
    python -m legtrack_platform.docket.adapters dry-run --adapter thrillshare \\
        --url https://www.example.k12.ar.us/ --record DIR

Picks registry sources (enabled or not) whose adapter is one of
``adapters.registry()``, runs each through the polite client and prints the
documents it lists, newest first, and for a Thrillshare source with no folder
ids the config the search found. Nothing is stored and no document is
downloaded. ``--url`` tries one page with the given adapter instead of the
registry.

With ``--record DIR`` every response and the listed documents are written to
DIR (``responses.json``, ``responses/``, ``runs.json``), the shape
``tests/test_docket_adapters.py`` replays without the network.

This makes live requests to government sites. Run it only on the
docket-ingester service.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import hashlib
import json
import sys
from collections import Counter
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx

from . import BodySource, DocRef, registry

SHOW = 5


def targets(
    adapter: str | None = None, bodies: list[str] | None = None, limit: int | None = None
) -> list[tuple[str, BodySource]]:
    """(adapter key, source) for the registry sources the known adapters can
    read, in registry order."""
    from ..registry import body_entries

    known = registry()
    out: list[tuple[str, BodySource]] = []
    for _, _, b in body_entries(enabled_only=False):
        if bodies and b.slug not in bodies:
            continue
        for s in b.sources:
            if s.adapter in known and adapter in (None, s.adapter):
                out.append((s.adapter, BodySource.of(b, s)))
    return out[:limit] if limit else out


def _source(src: BodySource) -> dict:
    return {
        "body": src.body,
        "key": src.key,
        "url": src.url,
        "config": dict(src.config),
        "name": src.name,
    }


def _ref(ref: DocRef) -> dict:
    return {k: v.isoformat() if hasattr(v, "isoformat") else v for k, v in asdict(ref).items()}


async def dry_run(
    runs: list[tuple[str, BodySource]],
    since: date | None,
    http: httpx.AsyncClient,
    out=print,
) -> list[dict]:
    """Run each (adapter key, source) and print what it lists. Returns one
    record per run: the source, the listed documents (or the error) and, for
    a search, the config it found."""
    adapters = registry()
    done = []
    for key, src in runs:
        adapter = adapters[key]
        out(f"{src.body} [{key}] {src.url}")
        rec: dict[str, Any] = {"adapter": key, "source": _source(src)}
        try:
            refs = await adapter.list_documents(src, since, http)
        except Exception as e:
            rec["error"] = f"{type(e).__name__}: {e}"
            out(f"  error: {rec['error']}")
            done.append(rec)
            continue
        rec["refs"] = [_ref(r) for r in refs]
        found = getattr(adapter, "found", None)
        if found is not None:
            rec["found"] = found.config()
            out(f"  found: {json.dumps(rec['found'])} in {found.listings} listings")
        roles = Counter(r.role for r in refs)
        out("  " + (", ".join(f"{r} {n}" for r, n in sorted(roles.items())) or "no documents"))
        newest = sorted(refs, key=lambda r: r.meeting_date_hint or date.min, reverse=True)
        for r in newest[:SHOW]:
            out(f"  {r.meeting_date_hint or '?'!s:>10}  {r.role:<8} {r.title or r.url}")
        done.append(rec)
    return done


class Recorder:
    """Keeps every response the client gets, for replay in tests."""

    def __init__(self) -> None:
        self.responses: dict[str, dict] = {}
        self.bodies: dict[str, bytes] = {}

    async def __call__(self, resp: httpx.Response) -> None:
        await resp.aread()
        url = str(resp.request.url)
        name = hashlib.sha256(url.encode()).hexdigest()[:16] + ".gz"
        self.responses[url] = {
            "status": resp.status_code,
            "content_type": resp.headers.get("content-type", ""),
            "location": resp.headers.get("location"),
            "file": name,
        }
        self.bodies[name] = resp.content

    def write(self, directory: Path, runs: list[dict], since: date | None) -> None:
        (directory / "responses").mkdir(parents=True, exist_ok=True)
        for name, content in self.bodies.items():
            (directory / "responses" / name).write_bytes(gzip.compress(content, mtime=0))
        index = {"fetched": date.today().isoformat(), "responses": self.responses}
        (directory / "responses.json").write_text(json.dumps(index, indent=1) + "\n")
        done = {"since": since.isoformat() if since else None, "runs": runs}
        (directory / "runs.json").write_text(json.dumps(done, indent=1) + "\n")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m legtrack_platform.docket.adapters")
    sub = p.add_subparsers(dest="command", required=True)
    d = sub.add_parser("dry-run", help="list documents for registry sources")
    d.add_argument("--adapter", choices=sorted(registry()))
    d.add_argument("--body", action="append", help="body slug (repeatable)")
    d.add_argument("--limit", type=int, help="at most this many sources")
    d.add_argument("--url", help="try this page with --adapter instead of the registry")
    d.add_argument("--since", type=date.fromisoformat, help="default: a year ago")
    d.add_argument("--record", type=Path, help="write responses and results here")
    return p


async def _main(args: argparse.Namespace) -> int:
    from ..store import crawler_client

    if args.url:
        if not args.adapter:
            print("--url needs --adapter", file=sys.stderr)
            return 2
        runs = [(args.adapter, BodySource(body="dry-run", key="page", url=args.url))]
    else:
        runs = targets(args.adapter, args.body, args.limit)
    if not runs:
        print("no sources match", file=sys.stderr)
        return 1
    since = args.since or date.today() - timedelta(days=365)
    recorder = Recorder() if args.record else None
    async with crawler_client() as http:
        if recorder:
            http.event_hooks["response"].append(recorder)
        done = await dry_run(runs, since, http)
    if recorder:
        recorder.write(args.record, done, since)
        print(f"recorded {len(recorder.responses)} responses in {args.record}")
    return 1 if any("error" in r for r in done) else 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_main(_parser().parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
