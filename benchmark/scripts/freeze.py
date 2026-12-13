"""Record a freeze point: a SHA-256 manifest of the named files and folders.

    uv run python scripts/freeze.py F1-spec spec
    uv run python scripts/freeze.py --verify F1-spec
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP = {"__pycache__", ".venv", "target", "logs", "dbt_packages", ".pytest_cache"}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def collect(paths: list[str]) -> dict[str, str]:
    files: dict[str, str] = {}
    for name in paths:
        p = ROOT / name
        items = [p] if p.is_file() else sorted(q for q in p.rglob("*") if q.is_file())
        for q in items:
            if SKIP & set(q.relative_to(ROOT).parts):
                continue
            if q.suffix == ".parquet":
                continue                      # data files are covered by batch_sha in meta.json
            files[q.relative_to(ROOT).as_posix()] = digest(q)
    return files


def main() -> int:
    args = sys.argv[1:]
    if args[0] == "--verify":
        manifest = json.loads((ROOT / "freeze" / f"{args[1]}.json").read_text(encoding="utf-8"))
        now = collect(manifest["paths"])
        changed = sorted(k for k in set(now) | set(manifest["files"]) if now.get(k) != manifest["files"].get(k))
        print(f"{args[1]}: {len(manifest['files'])} files, {len(changed)} changed since {manifest['frozen_at']}")
        for k in changed:
            print("  ", k)
        return 1 if changed else 0
    name, paths = args[0], args[1:]
    files = collect(paths)
    total = hashlib.sha256("".join(f"{k}:{v}\n" for k, v in sorted(files.items())).encode()).hexdigest()
    out = ROOT / "freeze" / f"{name}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"name": name, "frozen_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               "paths": paths, "sha256": total, "files": files}, indent=1), encoding="utf-8")
    print(name, len(files), "files", total)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
