"""Compare baseline and corrected extraction using recorded HB1001 bytes.

Run from apps/platform-api with the isolated test DATABASE_URL configured:
    uv run python scripts/replay_version_identity.py > version-before-after.json

All HTTP and object storage are replaced by in-process fixtures. The baseline
worker is loaded from git, not reimplemented. No live source or DB is touched.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import types
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx

from legtrack_platform.workers import version_text_ingester as corrected

BASELINE = "242c058e54e498483d7adb6617935d5128d308e9"
ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "version_identity"
MUTABLE = (
    "https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F2025R%2FPublic%2FHB1001.pdf"
)
ORIGINAL = "https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F2025R%2FPublic%2FHB1001%2FHB1001_011320251439.pdf"


async def main() -> None:
    source = subprocess.run(
        [
            "git",
            "show",
            f"{BASELINE}:apps/platform-api/src/legtrack_platform/workers/version_text_ingester.py",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    baseline = types.ModuleType("legtrack_platform.workers.audit_baseline")
    baseline.__package__ = "legtrack_platform.workers"
    exec(compile(source, f"git:{BASELINE}/version_text_ingester.py", "exec"), baseline.__dict__)
    requested: list[str] = []

    def handler(request):
        requested.append(str(request.url))
        if request.url.path == "/Bills/PreviousVersions":
            name = "hb1001-previous.html"
        elif str(request.url) == ORIGINAL:
            name = "hb1001-original.pdf"
        elif str(request.url) == MUTABLE:
            name = "hb1001-current-v2.pdf"
        else:
            raise AssertionError(f"Unexpected fixture request: {request.url}")
        return httpx.Response(200, content=(FIXTURES / name).read_bytes())

    async def pretend_archive(key, content):
        return key

    real_store = corrected.storage.put_bytes
    corrected.storage.put_bytes = pretend_archive
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            version_id = uuid.UUID("00000000-0000-4000-8000-000000000001")
            before = await baseline._fetch_and_extract(client, version_id, 1, MUTABLE)
            after = await corrected._fetch_and_extract(
                client, version_id, 1, MUTABLE, "Draft", "HB1001", "2025R"
            )
    finally:
        corrected.storage.put_bytes = real_store
    assert before["pdf_sha256"] != after["pdf_sha256"]
    assert (
        after["pdf_sha256"]
        == hashlib.sha256((FIXTURES / "hb1001-original.pdf").read_bytes()).hexdigest()
    )
    fields = ("source_url", "pdf_sha256", "object_key", "extract_status", "char_count")
    print(
        json.dumps(
            {
                "checked_at": datetime.now(UTC).isoformat(),
                "scope": "Recorded HB1001 2025R inputs through actual baseline and corrected extraction; no production mutation or live network",
                "baseline_commit": BASELINE,
                "corrected_worker_sha256": hashlib.sha256(
                    Path(corrected.__file__).read_bytes()
                ).hexdigest(),
                "before": {key: before[key] for key in fields},
                "after": {key: after[key] for key in fields}
                | {"source_resolution": after["source_resolution"]},
                "fixture_requests": requested,
                "assertion": "Draft extraction now equals official Original rather than current V2",
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
