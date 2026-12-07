"""Check the registry YAML files without touching a database.

    python -m legtrack_platform.docket.registry [DIR]

Loads and validates every ``*.yaml`` file in DIR (default: the shipped
registry), prints a one-line summary per file, and exits 1 with every problem
listed when any file is refused. Run it before committing a registry change.
"""

from __future__ import annotations

import sys
from pathlib import Path

from .schema import RegistryError, load_dir


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    directory = Path(args[0]) if args else Path(__file__).resolve().parent
    try:
        files = load_dir(directory)
    except RegistryError as e:
        print(f"registry refused:\n{e}", file=sys.stderr)
        return 1
    bodies = enabled = 0
    for name, f in files.items():
        on = sum(1 for b in f.bodies if b.enabled)
        bodies += len(f.bodies)
        enabled += on
        print(
            f"{name}: {len(f.places)} zips, {len(f.jurisdictions)} governments,"
            f" {len(f.bodies)} bodies ({on} enabled)"
        )
    print(f"ok: {len(files)} files, {bodies} bodies, {enabled} enabled bodies")
    return 0


if __name__ == "__main__":
    sys.exit(main())
