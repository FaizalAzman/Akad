"""H3(c): row-level contracts under Akad 2.0.0 and Akad 2.1, timed in alternating blocks.

    uv run python scripts/h3c.py [--size 100000] [--blocks 2] [--runs 15]

Runs scripts/akad_c01.py with the interpreter of each Akad environment
(vendor/venv-akad-baseline = release 2.0.0, vendor/venv-akad = release 2.1) on the
scaling book of the given size. The blocks of the two releases alternate, so a slow
phase of the machine cannot fall on one release only. Each block has one untimed
warm-up run. The time of a run covers the validation of the `snapshot` and
`restructuring` contracts on data already loaded into memory.

Writes runs/tables/h3c_runs_n<size>.jsonl (one line per block) and the pooled result
per release: runs/tables/h3c.json for the 100,000-facility book (read by
akadbench.tables), runs/tables/h3c_n<size>.json for any other size.
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TABLES = ROOT / "runs" / "tables"
ENVIRONMENTS = ("venv-akad-baseline", "venv-akad")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--size", type=int, default=100_000)
    parser.add_argument("--blocks", type=int, default=2)
    parser.add_argument("--runs", type=int, default=15)
    parser.add_argument("--envs", nargs="+", default=list(ENVIRONMENTS),
                        help="folders under vendor/ of the Akad environments to compare")
    parser.add_argument("--out", default=None, help="name of the pooled result file in runs/tables")
    args = parser.parse_args()
    book = ROOT / "runs" / "scaling" / f"n{args.size}"
    blocks = []
    for _ in range(args.blocks):
        for env in args.envs:
            out = subprocess.run(  # noqa: S603
                [str(ROOT / "vendor" / env / "Scripts" / "python.exe"), str(ROOT / "scripts" / "akad_c01.py"),
                 str(book), str(args.runs)], cwd=ROOT, capture_output=True, text=True, check=True).stdout
            blocks.append(json.loads(next(line for line in out.splitlines() if line.startswith("{"))))
            print({k: blocks[-1][k] for k in ("akad", "median_s", "min_s", "max_s")}, flush=True)
    name = args.out or ("h3c.json" if args.size == 100_000 else f"h3c_n{args.size}.json")
    (TABLES / (Path(name).stem + f"_runs_n{args.size}.jsonl" if args.out else f"h3c_runs_n{args.size}.jsonl")).write_text(
        "\n".join(json.dumps(b) for b in blocks) + "\n", encoding="utf-8")
    hashes = {b["results_sha256"] for b in blocks}
    pooled = []
    for version in sorted({b["akad"] for b in blocks}):
        mine = [b for b in blocks if b["akad"] == version]
        times = [t for b in mine for t in b["times_s"]]
        pooled.append({"akad": version, "batch": book.name, "rows": mine[0]["rows"], "clauses": mine[0]["clauses"],
                       "runs": len(times), "median_s": round(statistics.median(times), 4),
                       "min_s": min(times), "max_s": max(times), "block_medians_s": [b["median_s"] for b in mine],
                       "results_sha256": mine[0]["results_sha256"] if len(hashes) == 1 else "DIFFERENT-" + version})
    (TABLES / name).write_text(json.dumps(pooled), encoding="utf-8")
    print(json.dumps(pooled, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
