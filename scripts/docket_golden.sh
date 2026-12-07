#!/usr/bin/env bash
# The Square golden test, one command (docs/docket-contract.md).
#
#   apps/platform-api/scripts/docket_golden.sh            # uses TEST_DATABASE_URL, or
#                                                         # starts a throwaway Postgres
#   apps/platform-api/scripts/docket_golden.sh --full     # also recompute zip coverage
#                                                         # (what CI runs; about 1 min more)
#   apps/platform-api/scripts/docket_golden.sh -- -k 71913   # extra pytest arguments
#
# Without TEST_DATABASE_URL it starts pgvector/pgvector:pg16 in Docker on a free
# local port, on tmpfs, and removes it on exit. It never touches another
# Postgres on the box. Exit status is pytest's.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$here"

recompute=0
pytest_args=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --full) recompute=1; shift ;;
    --) shift; pytest_args+=("$@"); break ;;
    *) pytest_args+=("$1"); shift ;;
  esac
done

container=""
cleanup() {
  if [[ -n "$container" ]]; then
    docker rm -f "$container" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

if [[ -z "${TEST_DATABASE_URL:-}" ]]; then
  command -v docker >/dev/null || { echo "Set TEST_DATABASE_URL or install Docker." >&2; exit 2; }
  port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
  container="docket-golden-$$"
  docker run -d --rm --name "$container" -p "127.0.0.1:${port}:5432" \
    -e POSTGRES_USER=postgres -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=legtrack_test \
    --tmpfs /var/lib/postgresql/data pgvector/pgvector:pg16 >/dev/null
  for _ in $(seq 1 60); do
    docker exec "$container" pg_isready -h 127.0.0.1 -U postgres -d legtrack_test >/dev/null 2>&1 && break
    sleep 1
  done
  export TEST_DATABASE_URL="postgresql+asyncpg://postgres:postgres@127.0.0.1:${port}/legtrack_test"
  echo "docket golden: throwaway Postgres $container on 127.0.0.1:${port}"
fi

report="$(mktemp -t docket-golden.XXXXXX)"
export DOCKET_GOLDEN_REPORT="$report"
export DOCKET_GOLDEN_RECOMPUTE="$recompute"
# Import this tree's code even when the venv was built for another checkout.
export PYTHONPATH="$here/src${PYTHONPATH:+:$PYTHONPATH}"

status=0
uv run --frozen pytest tests/docket_golden -q -p no:cacheprovider ${pytest_args[@]+"${pytest_args[@]}"} || status=$?

if [[ -s "$report" ]]; then
  python3 - "$report" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
print(f"docket golden: {r['exchanges']} answers replayed, {r['byte_identical']} byte for byte")
for a in r["approved_diffs"]:
    print(f"  approved: {a['group']} {a['rule']} x{a['count']}")
n = sum(len(v) for v in r["problems"].values()) + len(r["alt_header_problems"])
if n:
    print(f"  {n} problems (see the pytest output above)")
s = r.get("spine_on")
if s:
    print(f"docket golden, DOCKET_GEO_SPINE=1: {s['exchanges']} answers replayed, {s['byte_identical']} byte for byte")
    for a in s["approved_diffs"]:
        print(f"  approved: {a['group']} {a['rule']} x{a['count']}")
    n = sum(len(v) for v in s["problems"].values()) + len(s["alt_header_problems"])
    if n:
        print(f"  {n} problems (see the pytest output above)")
PY
fi
rm -f "$report"
exit "$status"
