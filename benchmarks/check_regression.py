"""Fail on a large performance regression of the full contract at 1M rows.

    uv run python benchmarks/check_regression.py              # measure and print
    uv run python benchmarks/check_regression.py --check      # exit 1 on a regression (CI)
    uv run python benchmarks/check_regression.py --write-baseline

Runs ``bench_contract.py`` (same directory) with its ``full`` contract (every
section, every rule kind) on its seeded data, and compares the result with
``baseline.json``:

- time, as the ratio of the fastest validation to a fixed calibration
  workload (NumPy, pandas and pure Python) timed on the same machine, so a
  slower or faster runner does not count as a regression;
- peak memory (resident set size) of the validating process, in MiB;
- the overall status, which must not change (the data is seeded).

The tolerances in ``baseline.json`` are generous on purpose: the check is for
large regressions, not noise. The CI ``perf`` job runs ``--check`` on Ubuntu;
record the baseline there (``--write-baseline``, then commit the file) after a
change that is meant to cost more.
"""
from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
BASELINE = HERE / "baseline.json"
BENCH = HERE / "bench_contract.py"
DEFAULT_TOLERANCES = {"time_tolerance": 2.0, "memory_tolerance": 1.5}


def calibrate(repeats: int = 5) -> float:
    """Seconds for a fixed NumPy / pandas / Python workload (the fastest of *repeats*)."""
    import numpy as np
    import pandas as pd

    best = float("inf")
    for _ in range(repeats):
        start = time.perf_counter()
        rng = np.random.default_rng(0)
        values = rng.random(2_000_000)
        np.sort(values)
        keys = (values * 1000).astype(np.int64)
        pd.Series(values).groupby(keys).sum()
        pd.Series(keys.astype(str)).str.len().sum()
        sum(i * i for i in range(2_000_000))
        best = min(best, time.perf_counter() - start)
    return best


def run(rows: int, reps: int) -> dict[str, Any]:
    """Run the benchmark in its own processes, then the calibration here."""
    out = subprocess.run(  # noqa: S603 - this interpreter and the script next to this one
        [sys.executable, str(BENCH), "--contract", "full", "--rows", str(rows), "--reps", str(reps), "--json"],
        capture_output=True, text=True, check=False, timeout=3600,
    )
    if out.returncode != 0:
        sys.stderr.write(out.stderr or out.stdout)
        raise SystemExit(f"{BENCH.name} failed (exit {out.returncode})")
    report = json.loads(out.stdout.strip().splitlines()[-1])
    calibration = calibrate()
    return {
        "rows": rows,
        "seconds": report["min_s"],
        "calibration_seconds": round(calibration, 3),
        "time_ratio": round(report["min_s"] / calibration, 3),
        "peak_rss_mib": report["peak_rss_mib"],
        "status": report["status"],
        "python": platform.python_version(),
        "platform": f"{platform.system()} {platform.machine()}",
        "versions": {k: report[k] for k in ("akad", "pandas", "pyarrow")},
    }


def check(measured: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    """The regressions of *measured* against *baseline*, as messages."""
    problems = []
    if measured["rows"] != baseline["rows"]:
        problems.append(f"rows: measured {measured['rows']:,}, baseline {baseline['rows']:,}")
    if measured["status"] != baseline["status"]:
        problems.append(
            f"status: {measured['status']}, baseline {baseline['status']} (the data is seeded, so it should not change)"
        )
    time_limit = baseline["time_ratio"] * baseline["time_tolerance"]
    if measured["time_ratio"] > time_limit:
        problems.append(
            f"time: {measured['seconds']} s, {measured['time_ratio']}x the calibration workload; the limit is "
            f"{time_limit:.2f}x (baseline {baseline['time_ratio']}x times {baseline['time_tolerance']})"
        )
    if measured["peak_rss_mib"] is not None and baseline.get("peak_rss_mib") is not None:
        memory_limit = baseline["peak_rss_mib"] * baseline["memory_tolerance"]
        if measured["peak_rss_mib"] > memory_limit:
            problems.append(
                f"memory: peak {measured['peak_rss_mib']} MiB; the limit is {memory_limit:.0f} MiB "
                f"(baseline {baseline['peak_rss_mib']} MiB times {baseline['memory_tolerance']})"
            )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--rows", type=int, default=1_000_000)
    parser.add_argument("--reps", type=int, default=2, help="timed validations; the fastest counts")
    parser.add_argument("--check", action="store_true", help="exit 1 if time, memory or status regressed")
    parser.add_argument("--write-baseline", action="store_true", help=f"write the result to {BASELINE.name}")
    args = parser.parse_args(argv)

    measured = run(args.rows, args.reps)
    print(json.dumps(measured, indent=2))
    if args.write_baseline:
        previous = json.loads(BASELINE.read_text(encoding="utf-8")) if BASELINE.exists() else {}
        for key, default in DEFAULT_TOLERANCES.items():
            measured[key] = previous.get(key, default)
        BASELINE.write_text(json.dumps(measured, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"wrote {BASELINE}")
    if args.check:
        baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
        problems = check(measured, baseline)
        for problem in problems:
            print(f"REGRESSION {problem}", file=sys.stderr)
        if problems:
            return 1
        print("no regression against the baseline")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
