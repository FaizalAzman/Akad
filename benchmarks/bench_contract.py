"""Time Akad on seeded synthetic data.

    uv run python benchmarks/bench_contract.py                      # full contract, 1M rows
    uv run python benchmarks/bench_contract.py --rows 10000000 --reps 1
    uv run python benchmarks/bench_contract.py --contract schema --mode arrow
    uv run python benchmarks/bench_contract.py --periods 2024-12             # one month of 12

The data is a 21-column financing book (strings, nullable integers, floats,
booleans, decimal128, date32 and a UTC timestamp) over 12 monthly periods,
plus the four small tables the SQL rules join against (``gl``, ``movement``,
``restructuring``, ``repayment``). The same ``--rows`` and ``--seed`` give the
same data, except ``updated_at``, which is set relative to the time the data
is written so the freshness check passes.

``--contract`` picks one section of the contract or ``full``, which holds every
section: schema, freshness, volume, quality, business rules and every kind of
SQL rule (the rules of ``contracts/example_financing_book.yaml``). Contracts
with SQL rules need the ``rules`` extra (DuckDB).

``--mode path`` calls ``akad.engine.validate()``, which reads the Parquet files
itself (only the columns the contract uses, and with ``--periods`` only the
rows of those periods); ``--mode arrow`` reads them into PyArrow tables first
and calls ``validate_dataframe()``, which times only the validation.
``--periods`` (for example ``2024-12`` or ``2024-11..2024-12``) is passed to
either call as ``periods=``.

Each measurement runs in a fresh process, so the peak memory (the peak
resident set size, from ``psutil`` if installed, else ``resource`` on Linux and
macOS) is that of one validation and not of the data generation. The data is
written to a temporary directory and deleted afterwards, unless ``--data-dir``
names a directory to keep it in (and to reuse it from on the next run).

This script is not part of the test suite. ``check_regression.py`` runs its
``full`` contract in the CI ``perf`` job and compares it with ``baseline.json``.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import yaml

import akad

PERIODS = [f"2024-{m:02d}" for m in range(1, 13)]
SOURCE = {"doc": "bench", "status": "VERIFIED"}

# ── data ─────────────────────────────────────────────────────────────────────


def _ids(prefix: str, ints: np.ndarray, width: int) -> pa.Array:
    padded = pc.utf8_lpad(pa.array(ints).cast(pa.string()), width=width, padding="0")
    return pc.binary_join_element_wise(pa.scalar(prefix), padded, "")


def make_tables(n: int, seed: int) -> dict[str, pa.Table]:
    """The snapshot (n rows, each facility over consecutive months) and the
    tables the SQL rules read."""
    rng = np.random.default_rng(seed)
    n_per = len(PERIODS)
    n_fac = -(-n // n_per)
    fac = np.repeat(np.arange(n_fac), n_per)[:n]
    per = np.tile(np.arange(n_per), n_fac)[:n]

    dpd = np.where(rng.random(n) < 0.85, 0, rng.integers(1, 400, n)).astype(np.int64)
    stage = np.where(dpd > 90, 3, np.where(dpd > 30, 2, 1)).astype(np.int64)
    stage = np.where(rng.random(n) < 0.001, 1, stage)
    impaired = dpd > 90
    impaired = np.where(rng.random(n) < 0.0005, ~impaired, impaired)
    balance = np.round(rng.lognormal(11, 1.2, n), 2)
    ecl = np.round(balance * np.where(stage == 3, 0.4, np.where(stage == 2, 0.05, 0.01)), 2)
    segments = pa.DictionaryArray.from_arrays(
        pa.array(rng.integers(0, 3, n), pa.int32()), pa.array(["retail", "sme", "corporate"])
    ).cast(pa.string())
    now_us = int(time.time() * 1e6)

    snapshot = pa.table({
        "facility_id":         _ids("F", fac, 9),
        "period":              pa.array(np.array(PERIODS)[per]),
        "segment":             segments,
        "customer_name":       _ids("CUST_", rng.integers(0, max(n_fac, 1), n), 9),
        "status":              pa.array(np.where(rng.random(n) < 0.01, "derecognised", "active")),
        "outstanding_balance": pa.array(balance),
        "dpd":                 pa.array(dpd),
        "stage":               pa.array(stage),
        "impaired_flag":       pa.array(impaired),
        "ecl_amount":          pa.array(ecl),
        "floor_excluded":      pa.array(rng.random(n) < 0.05),
        "sicr_override_flag":  pa.array(rng.random(n) < 0.02, mask=rng.random(n) < 0.90),
        "rr_flag":             pa.array(rng.random(n) < 0.03),
        "ccris_rr_flag":       pa.array(rng.random(n) < 0.03),
        "moratorium_flag":     pa.array(rng.random(n) < 0.02),
        "period_paid_in_full": pa.array(rng.random(n) < 0.9),
        "on_revised_terms":    pa.array(rng.random(n) < 0.1),
        "branch_code":         pa.array(rng.integers(100, 999, n), mask=rng.random(n) < 0.05),
        "profit_rate":         pa.array(np.round(rng.integers(150_000, 900_000, n) / 100_000, 4))
                                 .cast(pa.decimal128(9, 4)),
        "origination_date":    pa.array(rng.integers(14_000, 19_700, n).astype("int32")).cast(pa.date32()),
        "updated_at":          pa.array(now_us - rng.integers(0, 3600 * 10**6 * 20, n),
                                        pa.timestamp("us", tz="UTC")),
    })

    gl: dict[str, list] = {"period": [], "account": [], "amount": []}
    for i, period in enumerate(PERIODS):
        rows = per == i
        if not rows.any():
            continue
        total = float(np.round(balance[rows].sum(), 2))
        lines = [
            ("GROSS_FINANCING", total),
            ("ECL_S1", float(ecl[rows & (stage == 1)].sum())),
            ("ECL_S2", float(ecl[rows & (stage == 2)].sum())),
            ("ECL_S3", float(ecl[rows & (stage == 3)].sum())),
            ("REG_RESERVE", 0.004 * total),
            ("FLOOR_BASE", 0.95 * total),
        ]
        for account, amount in lines:
            gl["period"].append(period)
            gl["account"].append(account)
            gl["amount"].append(round(amount, 2))

    movement: dict[str, list] = {"period": [], "stage": [], "line": [], "amount": []}
    closing = {1: 1e9, 2: 2e8, 3: 5e7}
    for period in PERIODS:
        for s in (1, 2, 3):
            for line in ("opening", "closing"):
                if line == "closing":
                    closing[s] = round(closing[s] * float(rng.uniform(0.97, 1.03)), 2)
                movement["period"].append(period)
                movement["stage"].append(s)
                movement["line"].append(line)
                movement["amount"].append(closing[s])

    n_events = max(1, n_fac // 10)
    event_day = rng.integers(19_723, 20_088, n_events).astype("int32")
    restructuring = pa.table({
        "event_id":                _ids("E", np.arange(n_events), 9),
        "facility_id":             _ids("F", rng.choice(n_fac, n_events, replace=False), 9),
        "event_date":              pa.array(event_day).cast(pa.date32()),
        "moratorium_only":         pa.array(rng.random(n_events) < 0.2),
        "akpk_flag":               pa.array(rng.random(n_events) < 0.05),
        "retail_rate_increase_rm": pa.array(np.round(rng.uniform(0, 200, n_events), 2)),
        "moratorium_start":        pa.array(event_day, mask=rng.random(n_events) < 0.7).cast(pa.date32()),
    })

    paid = rng.random(n) < 0.5
    m = int(paid.sum())
    due_day = (19_723 + per[paid] * 30 + rng.integers(0, 28, m)).astype("int32")
    amount_due = np.round(rng.uniform(200, 5000, m), 2)
    repayment = pa.table({
        "facility_id": _ids("F", fac[paid], 9),
        "due_date":    pa.array(due_day).cast(pa.date32()),
        "paid_date":   pa.array((due_day + rng.integers(0, 40, m)).astype("int32"),
                                mask=rng.random(m) < 0.05).cast(pa.date32()),
        "amount_due":  pa.array(amount_due),
        "amount_paid": pa.array(np.where(rng.random(m) < 0.03, amount_due * 0.5, amount_due).round(2)),
    })
    return {"snapshot": snapshot, "gl": pa.table(gl), "movement": pa.table(movement),
            "restructuring": restructuring, "repayment": repayment}


# ── contract ─────────────────────────────────────────────────────────────────

SCHEMA = {"columns": [
    {"name": "facility_id", "type": "string", "nullable": False},
    {"name": "period", "type": "string", "nullable": False},
    {"name": "segment", "type": "string", "nullable": False, "allowed_values": ["retail", "sme", "corporate"]},
    {"name": "customer_name", "type": "string", "nullable": False},
    {"name": "status", "type": "string", "nullable": False, "allowed_values": ["active", "derecognised"]},
    {"name": "outstanding_balance", "type": "float", "nullable": False},
    {"name": "dpd", "type": "integer", "nullable": False},
    {"name": "stage", "type": "integer", "nullable": False, "allowed_values": [1, 2, 3]},
    {"name": "impaired_flag", "type": "boolean", "nullable": False},
    {"name": "ecl_amount", "type": "float", "nullable": False},
    {"name": "floor_excluded", "type": "boolean", "nullable": False},
    {"name": "sicr_override_flag", "type": "boolean", "nullable": True},
    {"name": "rr_flag", "type": "boolean", "nullable": False},
    {"name": "ccris_rr_flag", "type": "boolean", "nullable": False},
    {"name": "moratorium_flag", "type": "boolean", "nullable": False},
    {"name": "period_paid_in_full", "type": "boolean", "nullable": False},
    {"name": "on_revised_terms", "type": "boolean", "nullable": False},
    {"name": "branch_code", "type": "integer", "nullable": True},
    {"name": "profit_rate", "type": "decimal", "nullable": False},
    {"name": "origination_date", "type": "date", "nullable": False},
    {"name": "updated_at", "type": "timestamp", "nullable": False, "timezone_aware": True},
]}
FRESHNESS = {"max_age_hours": 48, "check_column": "updated_at"}
VOLUME = {"min_rows": 1, "max_rows": 1_000_000_000, "max_drop_percentage": 50, "max_spike_percentage": 50}
PERIODS_SECTION = {"column": "period", "grain": "month",
                   "keys": {"snapshot": ["facility_id"], "movement": ["stage", "line"], "gl": ["account"]}}
QUALITY = [
    {"column": "facility_id", "max_null_percentage": 0},
    {"column": "customer_name", "max_duplicate_percentage": 100},
    {"column": "outstanding_balance", "max_null_percentage": 0, "min_value": 0, "max_value": 1e12},
    {"column": "ecl_amount", "min_value": 0},
    {"column": "dpd", "min_value": 0, "max_value": 10_000},
    {"column": "branch_code", "max_null_percentage": 10, "min_value": 100, "max_value": 999},
    {"column": "updated_at", "max_null_percentage": 0},
]
BUSINESS = [
    {"name": "BR-05", "expression": "dpd <= 90 or impaired_flag", "key": ["facility_id", "period"],
     "source": SOURCE},
    {"name": "BR-11", "expression": "dpd <= 30 or stage >= 2", "override_column": "sicr_override_flag",
     "severity": "soft"},
    {"name": "BR-ECL", "expression": "ecl_amount >= 0 and ecl_amount <= outstanding_balance"},
    {"name": "BR-SEG", "expression": "segment in ['retail', 'sme', 'corporate'] and status != 'closed'"},
    {"name": "BR-BR", "expression": "coalesce(branch_code, 100) >= 100 and abs(outstanding_balance) >= 0"},
]
ROW = [
    {"name": "RI-05", "where": "dpd > 90", "expect": "impaired_flag", "source": SOURCE},
    {"name": "RI-11", "where": "dpd > 30", "expect": "stage >= 2", "severity": "soft",
     "override_column": "sicr_override_flag", "source": SOURCE},
    {"name": "RW-ECL", "expect": "ecl_amount >= 0 and ecl_amount <= outstanding_balance"},
    {"name": "RW-SEG", "expect": "segment in ('retail', 'sme', 'corporate') and status != 'closed'"},
    {"name": "RW-BR", "expect": "coalesce(branch_code, 100) >= 100"},
]
AGGREGATE = [
    {"name": "RI-27", "dataset": "gl", "group_by": ["period"],
     "measures": {"ecl12": {"sum": "amount", "where": "account in ('ECL_S1', 'ECL_S2')"},
                  "rr": {"sum": "amount", "where": "account == 'REG_RESERVE'"},
                  "base": {"sum": "amount", "where": "account == 'FLOOR_BASE'"},
                  "ecl3": {"sum": "amount", "where": "account == 'ECL_S3'"}},
     "expect": "ecl12 + rr >= 0.01 * (base - ecl3)", "tolerance": {"round": 2}, "source": SOURCE},
    {"name": "RI-24", "dataset": "snapshot", "unique": ["facility_id", "period"]},
    {"name": "AG-SEG", "dataset": "snapshot", "group_by": ["period", "segment"],
     "measures": {"bal": {"sum": "outstanding_balance"}, "ecl": {"sum": "ecl_amount"},
                  "n3": {"count": "facility_id", "where": "stage == 3"}},
     "expect": "ecl <= bal"},
]
RECONCILIATION = [
    {"name": "RI-28", "kind": "equal",
     "left": {"dataset": "snapshot", "measure": {"sum": "outstanding_balance"}},
     "right": {"dataset": "gl", "where": "account == 'GROSS_FINANCING'", "measure": {"sum": "amount"}},
     "by": ["period"], "tolerance": {"abs": 0.01, "round": 2}, "source": SOURCE},
    {"name": "RI-29", "kind": "compare", "by": ["period"],
     "sides": {"s": {"dataset": "snapshot",
                     "measures": {"ecl12": {"sum": "ecl_amount", "where": "stage in (1, 2)"},
                                  "base": {"sum": "outstanding_balance", "where": "not floor_excluded"},
                                  "ecl3": {"sum": "ecl_amount", "where": "stage == 3"}}},
               "g": {"dataset": "gl", "measures": {"rr": {"sum": "amount", "where": "account == 'REG_RESERVE'"}}}},
     "expect": "s.ecl12 + g.rr >= 0.01 * (s.base - s.ecl3)", "tolerance": {"round": 2}, "source": SOURCE},
    {"name": "RI-33", "kind": "exists",
     "left": {"dataset": "snapshot", "where": "rr_flag"}, "right": {"dataset": "restructuring"},
     "on": ["facility_id"], "match_where": "right.event_date <= period_end(left.period)", "source": SOURCE},
    {"name": "RI-34", "kind": "not_exists",
     "left": {"dataset": "snapshot", "where": "stage >= 2 and (isnull(ccris_rr_flag) or not ccris_rr_flag)"},
     "right": {"dataset": "restructuring", "where": "not moratorium_only and not akpk_flag"},
     "on": ["facility_id"],
     "match_where": "period_of(right.event_date) == left.period "
                    "and not (left.segment == 'retail' and right.retail_rate_increase_rm < 50)",
     "source": SOURCE},
    {"name": "RI-36", "kind": "lookup", "left": {"dataset": "snapshot"},
     "lookups": [
         {"name": "u", "dataset": "repayment", "on": ["facility_id"],
          "match_where": "right.due_date <= period_end(left.period) and (isnull(right.paid_date) "
                         "or right.paid_date > period_end(left.period) or right.amount_paid < right.amount_due)",
          "measures": {"oldest_due": {"min": "due_date"}}},
         {"name": "mor", "dataset": "restructuring", "on": ["facility_id"],
          "match_where": "notnull(right.moratorium_start)", "measures": {"n": {"count": "event_id"}}}],
     "expect": "mor.n > 0 or dpd == coalesce(days_between(u.oldest_due, period_end(period)), 0)",
     "source": SOURCE},
]
TEMPORAL = [
    {"name": "RI-38", "kind": "continuity", "dataset": "snapshot",
     "when_previous": "outstanding_balance > 0 and status == 'active'", "source": SOURCE},
    {"name": "RI-39", "kind": "compare_previous", "dataset": "movement", "key": ["stage"],
     "current": {"where": "line == 'opening'"}, "previous": {"where": "line == 'closing'"},
     "expect": "cur.amount == prev.amount", "source": SOURCE},
    {"name": "RI-45", "kind": "max_run", "dataset": "snapshot", "cond": "moratorium_flag", "max": 6,
     "source": SOURCE},
]
TRANSITION = [
    {"name": "RI-41", "dataset": "snapshot", "state": "impaired_flag", "from": True, "to": False,
     "when_exists": {"dataset": "restructuring", "on": ["facility_id"],
                     "match_where": "period_of(right.event_date) == left.period"},
     "forbid": True, "source": SOURCE},
    {"name": "RI-42", "dataset": "snapshot", "state": "impaired_flag", "from": True, "to": False,
     "when": "rr_flag", "requires_run": {"cond": "period_paid_in_full and on_revised_terms", "min": 6},
     "source": SOURCE},
]

# contract name -> (sections, further datasets the rules read)
CONTRACTS: dict[str, tuple[dict, list[str]]] = {
    "schema":         ({"schema": SCHEMA}, []),
    "quality":        ({"quality": QUALITY}, []),
    "business_rules": ({"business_rules": BUSINESS}, []),
    "freshness":      ({"freshness": FRESHNESS}, []),
    "volume":         ({"volume": VOLUME, "periods": PERIODS_SECTION}, []),
    "row_rules":      ({"row_rules": ROW, "periods": PERIODS_SECTION}, []),
    "sql_rules":      ({"periods": PERIODS_SECTION, "row_rules": ROW, "aggregate_rules": AGGREGATE,
                        "reconciliation_rules": RECONCILIATION, "temporal_rules": TEMPORAL,
                        "transition_rules": TRANSITION}, ["gl", "movement", "restructuring", "repayment"]),
    "full":           ({"schema": SCHEMA, "freshness": FRESHNESS, "volume": VOLUME, "quality": QUALITY,
                        "business_rules": BUSINESS, "periods": PERIODS_SECTION, "row_rules": ROW,
                        "aggregate_rules": AGGREGATE, "reconciliation_rules": RECONCILIATION,
                        "temporal_rules": TEMPORAL, "transition_rules": TRANSITION},
                       ["gl", "movement", "restructuring", "repayment"]),
}


def contract_dict(name: str, data_dir: Path) -> dict:
    sections, further = CONTRACTS[name]
    contract = {
        "apiVersion": "datacontract/v1", "kind": "DataContract",
        "metadata": {"name": f"bench_{name}", "version": "1.0.0",
                     "owner": {"team": "bench", "email": "bench@example.com"}},
        "on_breach": "warn",
        "dataset": {"format": "parquet", "location": (data_dir / "snapshot.parquet").as_posix()},
    }
    if further:
        contract["datasets"] = {d: {"format": "parquet", "location": (data_dir / f"{d}.parquet").as_posix()}
                                for d in further}
    contract.update(copy.deepcopy(sections))
    return contract


def write_data(data_dir: Path, rows: int, seed: int) -> None:
    marker = data_dir / f"rows={rows}.seed={seed}"
    if marker.exists():
        return
    data_dir.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    for name, table in make_tables(rows, seed).items():
        pq.write_table(table, data_dir / f"{name}.parquet", compression="snappy")
    marker.touch()
    print(f"wrote {rows:,} rows to {data_dir} in {time.perf_counter() - started:.1f} s", file=sys.stderr)


# ── measurement (runs in a child process) ────────────────────────────────────


def _peak_rss_mib() -> float | None:
    try:
        import psutil
    except ImportError:
        psutil = None
    if psutil is not None:
        info = psutil.Process().memory_info()
        return getattr(info, "peak_wset", info.rss) / 2**20  # peak_wset: Windows peak working set
    if sys.platform == "win32":
        return _windows_peak_working_set_mib()
    try:
        import resource
    except ImportError:
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / 2**20 if sys.platform == "darwin" else peak / 2**10  # bytes on macOS, KiB on Linux


def _windows_peak_working_set_mib() -> float | None:
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in (
                "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage",
            )
        ]

    counters = Counters()
    counters.cb = ctypes.sizeof(Counters)
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi = ctypes.WinDLL("psapi")
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    if not psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        return None
    return counters.PeakWorkingSetSize / 2**20


def measure(contract_path: Path, mode: str, reps: int, periods: str | None = None) -> dict:
    from akad import engine
    from akad.contract_loader import load_contract
    from akad.readers.parquet_reader import ParquetReader

    contract = load_contract(contract_path)
    if contract.context_rules:
        import duckdb  # noqa: F401  (imported before timing, and fails early without the rules extra)
    times: list[float] = []
    status = ""
    for _ in range(reps):
        if mode == "path":
            started = time.perf_counter()
            result = engine.validate(contract, periods=periods)
        else:
            reader = ParquetReader()
            primary = reader.read_arrow(contract.dataset)
            further = {alias: reader.read_arrow(spec) for alias, spec in contract.datasets.items()}
            started = time.perf_counter()
            result = engine.validate_dataframe(primary, contract, datasets=further, periods=periods)
        times.append(time.perf_counter() - started)
        status = result.overall_status.value
        if result.overall_status.value == "ERROR" or any(c.status.value == "ERROR" for c in result.clause_results):
            raise SystemExit(f"validation reported an error: {result.error_message or result.clause_results}")
        del result
    return {"times": times, "peak_rss_mib": _peak_rss_mib(), "status": status}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rows", type=int, default=1_000_000, help="rows in the snapshot (default 1,000,000)")
    parser.add_argument("--contract", choices=sorted(CONTRACTS), default="full")
    parser.add_argument("--mode", choices=["path", "arrow"], default="path")
    parser.add_argument("--reps", type=int, default=3, help="timed runs; the median is reported (default 3)")
    parser.add_argument("--seed", type=int, default=20261213)
    parser.add_argument("--periods", help="periods to check, e.g. 2024-12 (default: every period)")
    parser.add_argument("--data-dir", type=Path, help="keep the data here and reuse it on the next run")
    parser.add_argument("--json", action="store_true", help="print one JSON line instead of a table")
    parser.add_argument("--measure", type=Path, help=argparse.SUPPRESS)  # internal: child process
    args = parser.parse_args()

    if args.measure is not None:
        print(json.dumps(measure(args.measure, args.mode, args.reps, args.periods)))
        return

    with tempfile.TemporaryDirectory(prefix="akad-bench-") as tmp:
        data_dir = args.data_dir or Path(tmp)
        write_data(data_dir, args.rows, args.seed)
        contract_path = Path(tmp) / f"{args.contract}.yaml"
        contract_path.write_text(yaml.safe_dump(contract_dict(args.contract, data_dir), sort_keys=False),
                                 encoding="utf-8")
        child = subprocess.run(  # noqa: S603  (runs this script again with the interpreter running it)
            [sys.executable, str(Path(__file__).resolve()), "--measure", str(contract_path),
             "--mode", args.mode, "--reps", str(args.reps), *(["--periods", args.periods] if args.periods else [])],
            capture_output=True, text=True, check=False, env={**os.environ, "PYTHONWARNINGS": "ignore"},
        )
    if child.returncode != 0:
        raise SystemExit(child.stderr or child.stdout)
    measured = json.loads(child.stdout.strip().splitlines()[-1])
    median = statistics.median(measured["times"])
    report = {
        "contract": args.contract, "rows": args.rows, "mode": args.mode, "periods": args.periods, "reps": args.reps,
        "median_s": round(median, 3), "min_s": round(min(measured["times"]), 3),
        "rows_per_s": round(args.rows / median), "peak_rss_mib": measured["peak_rss_mib"] and
        round(measured["peak_rss_mib"]), "status": measured["status"],
        "akad": akad.__version__, "pandas": pd.__version__, "pyarrow": pa.__version__,
    }
    if args.json:
        print(json.dumps(report))
        return
    width = max(len(k) for k in report)
    for key, value in report.items():
        print(f"{key:<{width}}  {value:,}" if isinstance(value, int) else f"{key:<{width}}  {value}")


if __name__ == "__main__":
    main()
