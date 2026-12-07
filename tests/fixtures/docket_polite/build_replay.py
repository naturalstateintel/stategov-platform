"""Build the polite-layer replay fixture from one recorded ingest run.

    python tests/fixtures/docket_polite/build_replay.py RUN.log [SNAPSHOT_DIR]

RUN.log is the ingester's log for one full run (httpx logs one "HTTP Request"
line per request). SNAPSHOT_DIR defaults to the golden snapshot, which supplies
each posted document's kind, content type and changed_at, as the database held
them when the run happened.

The fixture keeps, for each request in order: method, URL, status, the role
the code gives it (docket/ingest.py call sites) and, for posted documents, the
history get_doc passes to the polite layer. Model calls (openrouter.ai) are
left out: they are not requests to a government or vendor site. Geocoder
requests keep only a hash of the address (docket/geocache.key), never the
address.
"""

from __future__ import annotations

import csv
import gzip
import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
API = HERE.parents[2]
sys.path.insert(0, str(API / "src"))

from legtrack_platform.docket import geocache  # noqa: E402

DOCUMENT_KINDS = {"agenda", "minutes", "agenda_packet", "rules"}
LINE = re.compile(r'HTTP Request: (\w+) (\S+) "HTTP/[\d.]+ (\d{3})')
REFERENCE_HOSTS = ("tigerweb.geo.census.gov", "gis.arkansas.gov")
# The BoardBook minutes chain is fetched as a document (ingest.boardbook_minutes).
BOARDBOOK_DOC = re.compile(
    r"meetings\.boardbook\.org/(Public/Minutes|Documents/(CustomMinutesOrMinutesReport|"
    r"CustomMinutesForMeeting|DownloadPDF))/"
)

csv.field_size_limit(sys.maxsize)


def load_documents(snapshot: Path) -> dict[str, dict]:
    manifest = json.loads((snapshot / "manifest.json").read_text())
    table = next(t for t in manifest["tables"] if t["table"] == "local_source_documents")
    cols = table["columns"]
    out = {}
    with gzip.open(snapshot / table["file"], "rt", newline="") as fh:
        for row in csv.reader(fh, delimiter="\t", quoting=csv.QUOTE_NONE):
            r = dict(zip(cols, row, strict=True))
            out[r["url"]] = {
                "kind": r["kind"],
                "content_type": r["content_type"],
                "changed_at": r["changed_at"] if r["changed_at"] != "\\N" else None,
            }
    return out


def build(log_path: Path, snapshot: Path) -> list[dict]:
    docs = load_documents(snapshot)
    out = []
    for line in log_path.read_text().splitlines():
        m = LINE.search(line)
        if not m:
            continue
        method, url, status = m.group(1), m.group(2), int(m.group(3))
        host = urlsplit(url).hostname or ""
        if host == "openrouter.ai":
            continue
        rec: dict = {"method": method, "status": status, "host": host}
        if host == "geocoding.geo.census.gov":
            address = parse_qs(urlsplit(url).query).get("address", [""])[0]
            rec.update(role="geocode", url=None, geocode_key=geocache.key(address))
        else:
            rec["url"] = url
            doc = docs.get(url)
            if host in REFERENCE_HOSTS or url.startswith("https://www.youtube.com/oembed"):
                rec["role"] = "reference"
            elif doc and doc["kind"] in DOCUMENT_KINDS:
                pdf = "pdf" in (doc["content_type"] or "")
                rec.update(
                    role="document",
                    digest="raw" if pdf else "stable_html",
                    changed_at=doc["changed_at"],
                )
            elif BOARDBOOK_DOC.search(url):
                rec["role"] = "document"
            else:
                rec["role"] = "listing"
            if doc:
                rec["kind"] = doc["kind"]
        out.append(rec)
    return out


def main() -> None:
    log_path = Path(sys.argv[1])
    snapshot = (
        Path(sys.argv[2])
        if len(sys.argv) > 2
        else API / "tests" / "fixtures" / "docket_golden" / "snapshot"
    )
    recs = build(log_path, snapshot)
    dest = HERE / "replay_run.json"
    dest.write_text(
        json.dumps(
            {
                "recorded": "production ingest run, 2026-10-26 14:03 UTC",
                "requests": recs,
            },
            indent=0,
        )
        + "\n"
    )
    print(f"{len(recs)} requests -> {dest}")


if __name__ == "__main__":
    main()
