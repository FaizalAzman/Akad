"""Akad 2.1.0 adapter, migrated to Akad 3.0 (periods only where a period column exists): python adapter.py --out <results folder> <batch folder> [...]

Standalone (no akadbench import). Reads the six Parquet files, validates every
contract of tools/akad/contracts against its primary table with the other
tables passed as extra datasets, and writes one JSON per batch.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import warnings
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq
import yaml

HERE = Path(__file__).resolve().parent
TABLES = ("facility", "snapshot", "repayment", "restructuring", "gl", "movement")
DATE_COLUMNS = {
    "facility": ["origination_date", "maturity_date"],
    "snapshot": ["period"],
    "repayment": ["due_date", "paid_date"],
    "restructuring": ["event_date", "application_date", "moratorium_start", "moratorium_end"],
    "gl": ["period"],
    "movement": ["period"],
}
# contract file -> the table it validates (its primary dataset)
PRIMARY = {"snapshot": "snapshot", "restructuring": "restructuring", "facility": "facility"}
RULE_ID = re.compile(r"^RI-\d\d(-[a-z])?$")
COUNT = re.compile(r"(\d+)")


def read_batch(folder: Path) -> dict[str, pd.DataFrame]:
    out = {}
    for name in TABLES:
        frame = pq.read_table(folder / f"{name}.parquet").to_pandas()
        for column in DATE_COLUMNS[name]:
            frame[column] = pd.to_datetime(frame[column])
        out[name] = frame
    return out


def batch_periods(tables: dict[str, pd.DataFrame]) -> str:
    months = pd.concat([tables[t]["period"] for t in ("snapshot", "gl", "movement")])
    return f"{months.min():%Y-%m}..{months.max():%Y-%m}"


def base_rule(rule_id: str) -> str:
    return rule_id[:5]


def run(folder: Path, contracts: dict, mapping: dict, validate_dataframe) -> dict:
    tables = read_batch(folder)
    periods = batch_periods(tables)
    clause_map = {}  # (contract, clause identifier) -> rule id
    for rid, spec in mapping.items():
        for clause in spec["clauses"]:
            clause_map[(spec["contract"], clause)] = rid

    found: dict[str, dict] = {}  # rule id -> {"error": [...], "fail": n, "seen": bool}

    def note(rid: str, status: str, n, message: str) -> None:
        entry = found.setdefault(rid, {"error": [], "fail": 0, "n": 0, "seen": True})
        if status == "ERROR":
            entry["error"].append(message)
        elif status == "FAIL":
            entry["fail"] += 1
            entry["n"] += n if n is not None else 0

    for cname, contract in contracts.items():
        primary = tables[PRIMARY[cname]]
        # "snapshot" is the reserved alias of the primary dataset of every contract
        others = {k: v for k, v in tables.items() if k not in (PRIMARY[cname], "snapshot")}
        # Akad >= 2.6 refuses periods= on a dataset without a period column (it used to ignore it)
        result = validate_dataframe(primary, contract, datasets=others,
                                    periods=periods if "period" in primary.columns else None, max_keys=0)
        names = {r.name for _, r in contract.all_rules}
        names |= {rid for (c, _), rid in clause_map.items() if c == cname}
        for rid in names:
            found.setdefault(rid, {"error": [], "fail": 0, "n": 0, "seen": False})
        unattributed = []
        for c in result.clause_results:
            rid = None
            if c.rule_id and RULE_ID.match(c.rule_id):
                rid = c.rule_id
            elif c.clause_target and RULE_ID.match(c.clause_target):
                rid = c.clause_target
            else:
                rid = clause_map.get((cname, f"{c.clause_type}:{c.clause_target}"))
            if rid is None:
                if c.status.value == "ERROR":
                    unattributed.append(c.message or c.observed)
                continue
            m = COUNT.search(str(c.observed))
            n = int(m.group(1)) if m else None
            found[rid]["seen"] = True
            note(rid, c.status.value, n, c.message)
        if result.error_message:
            unattributed.append(result.error_message)
        for rid in names:
            if not found[rid]["seen"] and unattributed:
                found[rid]["error"].append("; ".join(map(str, unattributed)))
                found[rid]["seen"] = True

    rules = {}
    for rid in sorted(found):
        e = found[rid]
        if e["error"]:
            rules[rid] = {"status": "ERROR", "n": None, "detail": e["error"][0]}
        elif not e["seen"]:
            rules[rid] = {"status": "ERROR", "n": None, "detail": "no clause result"}
        elif e["fail"]:
            rules[rid] = {"status": "FAIL", "n": e["n"], "detail": None}
        else:
            rules[rid] = {"status": "PASS", "n": 0, "detail": None}
    return rules


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("batches", nargs="+")
    args = parser.parse_args()

    warnings.filterwarnings("ignore")
    from akad import __version__
    from akad.contract_loader import load_contract
    from akad.engine import validate_dataframe

    contracts = {p.stem: load_contract(p) for p in sorted((HERE / "contracts").glob("*.yaml"))}
    mapping = yaml.safe_load((HERE / "mapping.yaml").read_text(encoding="utf-8")) or {}
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for batch in args.batches:
        folder = Path(batch)
        t0 = time.perf_counter()
        rules = run(folder, contracts, mapping, validate_dataframe)
        elapsed = time.perf_counter() - t0
        payload = {"tool": "akad", "version": f"akad {__version__}",
                   "runtime_s": round(elapsed, 3), "rules": rules}
        (out / f"{folder.name}.json").write_text(json.dumps(payload, indent=1), encoding="utf-8")
        bad = sum(1 for r in rules.values() if r["status"] != "PASS")
        print(f"{folder.name}: {len(rules)} rules, {bad} not PASS, {elapsed:.1f}s", flush=True)


if __name__ == "__main__":
    sys.exit(main())
