"""Runtime and peak memory of one frozen Akad rule set under two engines, runs alternating.

    uv run python scripts/engine_timing.py --tool akad22 \
        --engine 2.2.0=vendor/venv-akad-2.2/Scripts/python.exe \
        --engine 3.0.0=vendor/venv-akad-3.0/Scripts/python.exe --reps 5

Same books and measurement as akadbench.scaling (fresh adapter process per run, adapter-reported
runtime, peak committed memory of the process tree). One warm-up per engine and size is not recorded.
Writes runs/tables/engine_timing_<tool>.csv.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from akadbench import batchio, scaling  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tool", default="akad22")
    parser.add_argument("--engine", action="append", required=True, help="label=path to python")
    parser.add_argument("--sizes", type=int, nargs="+", default=[10_000, 50_000, 100_000, 200_000])
    parser.add_argument("--reps", type=int, default=5)
    args = parser.parse_args()
    engines = {e.split("=", 1)[0]: str((ROOT / e.split("=", 1)[1]).resolve()) for e in args.engine}
    out = ROOT / "runs" / "tables" / f"engine_timing_{args.tool}.csv"
    rows = []
    for n_fac in args.sizes:
        folder = scaling.book(n_fac)
        snapshot_rows = batchio.meta(folder)["rows"]["snapshot"]
        for label, python in engines.items():
            scaling.tool_python = lambda tool, p=python: p
            scaling.once(args.tool, folder)                      # warm-up
        for rep in range(args.reps):
            for label, python in (engines.items() if rep % 2 == 0 else reversed(list(engines.items()))):
                scaling.tool_python = lambda tool, p=python: p
                rows.append({"engine": label, "n_fac": n_fac, "snapshot_rows": snapshot_rows, "rep": rep,
                             **scaling.once(args.tool, folder)})
                print(rows[-1], flush=True)
        pd.DataFrame(rows).to_csv(out, index=False)
    table = (pd.DataFrame(rows).groupby(["n_fac", "engine"])
             .agg(runtime_median_s=("runtime_s", "median"), tree_peak_mb_max=("tree_peak_mb", "max")))
    print(table.to_string())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
