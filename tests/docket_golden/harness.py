"""The Square golden test harness: frozen snapshot, frozen clock, replay, diff.

The golden test does not read the live API. It restores a frozen copy of the
production docket tables (``tests/fixtures/docket_golden/snapshot``) into a
fresh database migrated to this tree's head, runs the post-restore steps
(today: the registry sync and the zip coverage recompute every ingest run
does), stops the clock at the moment the snapshot was taken, and replays the
frozen ``/api/docket/*`` requests through the app. Each answer is compared with
the frozen one:

- byte for byte when nothing changed;
- otherwise every difference must match a rule in ``expected_diff.json`` for
  that request, and the shape a current app build reads (keys, key order,
  types, enum values) must not move at all.

See ``docs/docket-contract.md`` for the contract this enforces.
"""

from __future__ import annotations

import asyncio
import fnmatch
import gzip
import hashlib
import io
import json
import os
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import asyncpg

FIX = Path(__file__).resolve().parent.parent / "fixtures" / "docket_golden"
SNAPSHOT = FIX / "snapshot"
RESPONSES = FIX / "responses"
EXPECTED_DIFF = FIX / "expected_diff.json"
FOLLOW_TARGETS = FIX / "follow_targets.json"
PROD_FOLLOWS = FIX / "prod_follows.json"

# Headers a current (pre-capability) app build sends: src/lib/api/client.ts in
# the-docket sends only Accept, plus Content-Type on a POST.
OLD_CLIENT_HEADERS = {"accept": "application/json"}
COMPARED_HEADERS = ("content-type", "cache-control")


# ---------------------------------------------------------------------------
# Snapshot restore
# ---------------------------------------------------------------------------


def manifest() -> dict:
    return json.loads((SNAPSHOT / "manifest.json").read_text())


def frozen_now() -> datetime:
    return datetime.fromisoformat(manifest()["captured_at"])


def snapshot_rows(table: str) -> bytes:
    return gzip.decompress((SNAPSHOT / f"{table}.tsv.gz").read_bytes())


def admin_dsn() -> str:
    from ..conftest import TEST_DB_DSN

    return TEST_DB_DSN


def _with_db(dsn: str, name: str) -> str:
    base, _, _ = dsn.rpartition("/")
    return f"{base}/{name}"


async def create_database() -> str:
    """A new empty database on the test server; returns its asyncpg DSN."""
    name = f"docket_golden_{uuid.uuid4().hex[:10]}"
    conn = await asyncpg.connect(admin_dsn())
    try:
        await conn.execute(f'create database "{name}"')
    finally:
        await conn.close()
    return _with_db(admin_dsn(), name)


async def drop_database(dsn: str) -> None:
    name = dsn.rpartition("/")[2]
    conn = await asyncpg.connect(admin_dsn())
    try:
        await conn.execute(f'drop database if exists "{name}" with (force)')
    finally:
        await conn.close()


def migrate(dsn: str) -> None:
    """alembic upgrade head on ``dsn`` (sync; call outside a running loop)."""
    from alembic.config import Config

    from alembic import command
    from legtrack_platform.config import get_settings

    url = dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    root = Path(__file__).resolve().parent.parent.parent
    get_settings.cache_clear()
    prev = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = url
    try:
        cfg = Config(str(root / "alembic.ini"))
        cfg.set_main_option("script_location", str(root / "alembic"))
        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, "head")
    finally:
        get_settings.cache_clear()
        if prev is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev


async def restore(dsn: str) -> dict[str, int]:
    """Load the snapshot into a migrated database. Returns rows per table.

    Foreign keys are not checked during the load (session_replication_role =
    replica): the state tables are a subset, and the ids are copied exactly.
    Column lists come from the manifest, so a later additive migration (a new
    nullable column) restores fine; a dropped or renamed column fails loudly.
    """
    m = manifest()
    conn = await asyncpg.connect(dsn)
    counts: dict[str, int] = {}
    try:
        async with conn.transaction():
            await conn.execute("set local session_replication_role = replica")
            for t in m["tables"]:
                data = snapshot_rows(t["table"])
                if hashlib.sha256(data).hexdigest() != t["sha256"]:
                    raise AssertionError(f"snapshot file {t['file']} does not match its manifest")
                res = await conn.copy_to_table(
                    t["table"],
                    schema_name=t["schema"],
                    source=io.BytesIO(data),
                    columns=t["columns"],
                    format="text",
                )
                counts[t["table"]] = int(res.split()[-1])
        # Serial columns: move each sequence past the restored ids.
        for t in m["tables"]:
            for col in t["columns"]:
                seq = await conn.fetchval(
                    "select pg_get_serial_sequence($1, $2)", f"{t['schema']}.{t['table']}", col
                )
                if seq:
                    await conn.execute(
                        f"select setval('{seq}', coalesce((select max(\"{col}\") from"
                        f' {t["schema"]}."{t["table"]}"), 0) + 1, false)'
                    )
        await conn.execute("analyze")
    finally:
        await conn.close()
    return counts


# Steps run on the restored snapshot before the replay, in order. Each takes an
# AsyncSession. These are the database writes a deploy or an ingest run makes
# without any network request. A later workstream that changes what the API
# serves through data (the geography spine load in WS3) adds its loader here,
# so the golden test sees its effect. The registry sync reads the WS2 registry
# YAML files (docket/registry/*.yaml).
async def _ensure_registry(db) -> None:
    from legtrack_platform.docket.ingest import ensure_registry

    await ensure_registry(db)


async def _recompute_zip_coverage(db) -> None:
    from sqlalchemy import select

    from legtrack_platform.docket.boundaries import compute_zip_coverage
    from legtrack_platform.docket.models import LocalBoundary
    from legtrack_platform.docket.registry import COVERED_ZIPS

    for zc in COVERED_ZIPS:
        z = (
            await db.execute(
                select(LocalBoundary).where(LocalBoundary.layer == "zcta", LocalBoundary.key == zc)
            )
        ).scalar_one_or_none()
        if z is not None:
            await compute_zip_coverage(db, zc, z.geometry)
    await db.commit()


async def _load_geo_spine(db) -> None:
    from legtrack_platform.docket.geo_spine import load_spine

    await load_spine(db)


POST_RESTORE_STEPS: list[tuple[str, Callable[[Any], Awaitable[None]]]] = [
    ("registry sync (ingest.ensure_registry)", _ensure_registry),
    # WS3: the ingest run loads the geography spine into its shadow tables.
    # Nothing reads them with DOCKET_GEO_SPINE off; test_docket_golden replays
    # once with the flag off and once with it on.
    ("geo spine load (geo_spine.load_spine)", _load_geo_spine),
]
# The zip coverage recompute takes about a minute in pure Python, so it runs
# only when asked (DOCKET_GOLDEN_RECOMPUTE=1, and always in CI). It proves the
# stored shares still come out of today's coverage rule; WS3 replaces the rule.
if os.environ.get("DOCKET_GOLDEN_RECOMPUTE") == "1":
    POST_RESTORE_STEPS.append(
        ("zip coverage recompute (boundaries.compute_zip_coverage)", _recompute_zip_coverage)
    )


def session_maker(dsn: str):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    engine = create_async_engine(
        dsn.replace("postgresql://", "postgresql+asyncpg://", 1), poolclass=NullPool
    )
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def run_post_restore(dsn: str) -> None:
    engine, maker = session_maker(dsn)
    try:
        for _, step in POST_RESTORE_STEPS:
            async with maker() as db:
                await step(db)
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Frozen clock and the app
# ---------------------------------------------------------------------------


def frozen_datetime(now: datetime) -> type[datetime]:
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    return Frozen


class App:
    """The FastAPI app wired to one database with the clock stopped."""

    def __init__(self, dsn: str, now: datetime) -> None:
        self.dsn = dsn
        self.now = now

    async def __aenter__(self) -> App:
        import httpx

        from legtrack_platform.api import docket as docket_api
        from legtrack_platform.db import get_session
        from legtrack_platform.main import app

        self._engine, maker = session_maker(self.dsn)

        async def _session():
            async with maker() as s:
                yield s

        self._app = app
        self._get_session = get_session
        self._docket_api = docket_api
        self._real_datetime = docket_api.datetime
        docket_api.datetime = frozen_datetime(self.now)
        app.dependency_overrides[get_session] = _session
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://golden.test"
        )
        return self

    async def __aexit__(self, *exc) -> None:
        await self.client.aclose()
        self._app.dependency_overrides.pop(self._get_session, None)
        self._docket_api.datetime = self._real_datetime
        await self._engine.dispose()

    async def call(self, req: dict, headers: dict[str, str] | None = None):
        self._docket_api.reset_rate_limits()
        h = dict(headers or {})
        if req.get("json") is not None:
            h.setdefault("content-type", "application/json")
        return await self.client.request(
            req["method"],
            req["path"],
            params=req.get("params") or None,
            json=req.get("json"),
            headers=h,
        )


# ---------------------------------------------------------------------------
# Frozen responses
# ---------------------------------------------------------------------------


def request_key(req: dict) -> str:
    """'GET /api/docket/places/71913' or with the query: '... ?zip=71913&layer=city'."""
    q = "&".join(f"{k}={v}" for k, v in sorted((req.get("params") or {}).items()))
    j = json.dumps(req["json"], sort_keys=True) if req.get("json") is not None else ""
    return f"{req['method']} {req['path']}" + (f"?{q}" if q else "") + (f" {j}" if j else "")


def load_groups() -> dict[str, list[dict]]:
    """{group: [frozen exchange]}; a group is a zip or "shared"."""
    out: dict[str, list[dict]] = {}
    for f in sorted(RESPONSES.glob("*.json.gz")):
        out[f.name.removesuffix(".json.gz")] = json.loads(gzip.decompress(f.read_bytes()))
    return out


def body_bytes(ex: dict) -> bytes:
    return ex["body"].encode("utf-8")


def write_group(name: str, exchanges: list[dict]) -> None:
    RESPONSES.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(exchanges, indent=1, sort_keys=False).encode() + b"\n"
    (RESPONSES / f"{name}.json.gz").write_bytes(gzip.compress(raw, mtime=0))


def exchange(req: dict, resp) -> dict:
    return {
        "request": req,
        "key": request_key(req),
        "status": resp.status_code,
        "headers": {h: resp.headers.get(h) for h in COMPARED_HEADERS},
        "body_sha256": hashlib.sha256(resp.content).hexdigest(),
        # The exact bytes (the API always answers UTF-8 JSON), kept readable.
        "body": resp.content.decode("utf-8"),
    }


# ---------------------------------------------------------------------------
# Diff
# ---------------------------------------------------------------------------


@dataclass
class Diff:
    op: str  # add | remove | change | reorder | misplaced | key_added | key_removed | key_order | type
    path: str  # normalized: list elements as [] ("bodies[].coverage.status")
    where: str  # exact location, for the report ("bodies[id=...].coverage.status")
    old: Any = None
    new: Any = None

    def shape(self) -> bool:
        """A change to what a current app build parses: never approvable."""
        return self.op in ("key_added", "key_removed", "key_order", "type")

    def placement(self) -> bool:
        """An added element that lands ahead of an existing one: never approvable."""
        return self.op == "misplaced"

    def __str__(self) -> str:
        def short(v: Any) -> str:
            s = json.dumps(v, ensure_ascii=False)
            return s if len(s) <= 160 else s[:157] + "..."

        return f"{self.op} {self.where}: {short(self.old)} -> {short(self.new)}"


def _elem_key(v: Any) -> str | None:
    if isinstance(v, dict):
        if isinstance(v.get("id"), str):
            return v["id"]
        b = v.get("body")
        if isinstance(b, dict) and isinstance(b.get("id"), str):
            return "body:" + b["id"]
    return None


def _kind(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int | float):
        return "number"
    return type(v).__name__


def diff(old: Any, new: Any, path: str = "", where: str = "") -> list[Diff]:
    out: list[Diff] = []
    ko, kn = _kind(old), _kind(new)
    if ko != kn:
        # null <-> value is a value change on a nullable field, not a shape change.
        out.append(Diff("change" if "null" in (ko, kn) else "type", path, where, old, new))
        return out
    if isinstance(old, dict):
        ok, nk = list(old), list(new)
        for k in nk:
            if k not in old:
                out.append(Diff("key_added", _join(path, k), _join(where, k), None, new[k]))
        for k in ok:
            if k not in new:
                out.append(Diff("key_removed", _join(path, k), _join(where, k), old[k], None))
        common_o = [k for k in ok if k in new]
        common_n = [k for k in nk if k in old]
        if common_o != common_n:
            out.append(Diff("key_order", path, where, common_o, common_n))
        for k in common_o:
            out.extend(diff(old[k], new[k], _join(path, k), _join(where, k)))
        return out
    if isinstance(old, list):
        lp = path + "[]"
        keyed = old + new and all(_elem_key(v) is not None for v in old + new)
        if keyed:
            om = {_elem_key(v): v for v in old}
            nm = {_elem_key(v): v for v in new}
            for k, v in nm.items():
                if k not in om:
                    out.append(Diff("add", lp, f"{where}[{k}]", None, v))
            for k, v in om.items():
                if k not in nm:
                    out.append(Diff("remove", lp, f"{where}[{k}]", v, None))
            common_o = [k for k in om if k in nm]
            common_n = [k for k in nm if k in om]
            if common_o != common_n:
                out.append(Diff("reorder", lp, where, common_o, common_n))
            if lp.endswith("jurisdictions[]"):
                out.extend(_misplaced_adds(new, om, lp, where))
            for k in common_o:
                out.extend(diff(om[k], nm[k], lp, f"{where}[{k}]"))
            return out
        if old != new:
            if len(old) == len(new) and all(isinstance(v, dict) for v in old + new):
                for i, (a, b) in enumerate(zip(old, new, strict=True)):
                    out.extend(diff(a, b, lp, f"{where}[{i}]"))
            else:
                out.append(Diff("change", lp, where, old, new))
        return out
    if old != new:
        out.append(Diff("change", path, where, old, new))
    return out


def _misplaced_adds(new: list, om: dict, lp: str, where: str) -> list[Diff]:
    """Added jurisdictions that come before an existing one of the same level.

    docs/docket-contract.md section 6: an added element goes after the
    existing ones of its level, so nothing an old build reads first (its
    place_id is the first city's geoid) moves. The keyed diff alone sees only
    that an element was added, not where.
    """
    out: list[Diff] = []
    for i, v in enumerate(new):
        k = _elem_key(v)
        if k in om:
            continue
        level = v.get("level")
        later = [
            _elem_key(x) for x in new[i + 1 :] if _elem_key(x) in om and x.get("level") == level
        ]
        if later:
            out.append(Diff("misplaced", lp, f"{where}[{k}]", later, v))
    return out


def _join(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def path_glob(path: str, pattern: str) -> bool:
    """fnmatch on a normalized path, with "[]" in the pattern meaning a list."""
    return fnmatch.fnmatchcase(path, pattern.replace("[]", "[[]]"))


# ---------------------------------------------------------------------------
# Old-client enum guard
# ---------------------------------------------------------------------------


def enum_violations(obj: Any) -> list[str]:
    """Enum values a current app build does not know, by normalized path."""
    from legtrack_platform.docket.contract import LEGACY_ENUMS

    bad: list[str] = []

    def walk(v: Any, path: str) -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                walk(x, _join(path, k))
        elif isinstance(v, list):
            for x in v:
                walk(x, path + "[]")
        else:
            for pattern, allowed in LEGACY_ENUMS:
                if path_glob(path, pattern) and v is not None and v not in allowed:
                    bad.append(f"{path} = {v!r} (old clients know {sorted(allowed)})")

    walk(obj, "")
    return bad


# ---------------------------------------------------------------------------
# Expected-diff rules
# ---------------------------------------------------------------------------


@dataclass
class Rule:
    id: str
    ws: str
    why: str
    requests: list[str]
    op: str
    path: str
    where: dict[str, Any] = field(default_factory=dict)
    values: list[Any] | None = None

    def matches(self, key: str, d: Diff) -> bool:
        if not any(fnmatch.fnmatchcase(key, r) for r in self.requests):
            return False
        if d.op != self.op or not path_glob(d.path, self.path):
            return False
        subject = d.new if d.op in ("add", "change") else d.old
        for dotted, want in self.where.items():
            got = _dig(subject, dotted)
            if isinstance(want, str) and isinstance(got, str):
                if not fnmatch.fnmatchcase(got, want):
                    return False
            elif got != want:
                return False
        return self.values is None or d.new in self.values


def _dig(v: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        if not isinstance(v, dict):
            return None
        v = v.get(part)
    return v


def load_rules() -> dict[str, list[Rule]]:
    """{group: rules}; "*" rules apply to every group."""
    raw = json.loads(EXPECTED_DIFF.read_text())
    out: dict[str, list[Rule]] = {}
    for group, rules in {**raw["zips"], "shared": raw["shared"], "*": raw["all"]}.items():
        out[group] = [Rule(**{k: v for k, v in r.items() if not k.startswith("_")}) for r in rules]
    return out


@dataclass
class Verdict:
    key: str
    problems: list[str]
    approved: list[tuple[str, Diff]]


def judge(ex: dict, resp, group: str, rules: dict[str, list[Rule]]) -> Verdict:
    """Compare one replayed response with its frozen exchange."""
    key = ex["key"]
    problems: list[str] = []
    approved: list[tuple[str, Diff]] = []
    if resp.status_code != ex["status"]:
        problems.append(f"status {ex['status']} -> {resp.status_code}")
    for h in COMPARED_HEADERS:
        if resp.headers.get(h) != ex["headers"].get(h):
            problems.append(f"header {h}: {ex['headers'].get(h)!r} -> {resp.headers.get(h)!r}")
    old_bytes = body_bytes(ex)
    if resp.content == old_bytes:
        return Verdict(key, problems, approved)
    try:
        old, new = json.loads(old_bytes), resp.json()
    except ValueError:
        problems.append("body is not JSON and differs")
        return Verdict(key, problems, approved)
    applicable = rules.get(group, []) + rules.get("*", [])
    diffs = diff(old, new)
    if not diffs:
        problems.append("same JSON but different bytes (serialization changed)")
    for d in diffs:
        if d.shape():
            problems.append(f"shape: {d}")
            continue
        if d.placement():
            problems.append(f"placement: added ahead of {d.old}: {d.where}")
            continue
        rule = next((r for r in applicable if r.matches(key, d)), None)
        if rule is None:
            problems.append(f"unapproved: {d}")
        else:
            approved.append((rule.id, d))
    problems.extend(f"enum: {e}" for e in enum_violations(new))
    return Verdict(key, problems, approved)


def run(coro):
    return asyncio.run(coro)
