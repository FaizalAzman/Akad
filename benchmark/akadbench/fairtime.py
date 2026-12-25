"""Like-for-like runtime: the same 35 headline rules in dbt and in Akad, on clean books.

    uv run python -m akadbench.fairtime --build      # derive tools/akad_headline from tools/akad
    uv run python -m akadbench.fairtime              # writes runs/tables/fair_runtime_raw.csv

The scaling table times each tool with its own rule set (35 rules for the baselines, 46
for Akad). This module removes that difference. `akad_headline` is the measured Akad
contract with the 11 non-headline entries deleted by script; nothing is rewritten.
The three configurations are timed in alternation (dbt, akad, akad_headline, dbt, ...)
after one warm-up each, so a slow drift of the machine reaches all of them alike. Both
clocks are kept: `runtime_s` (load and check, as the adapter reports it) and `process_s`
(the whole process, with start-up and imports).
"""
from __future__ import annotations

import argparse
import shutil

import pandas as pd
import yaml

from akadbench import batchio
from akadbench.harness import ROOT, RUNS, rule_ids
from akadbench.scaling import book, once

SOURCE, TARGET = ROOT / "tools" / "akad", ROOT / "tools" / "akad_headline"
SECTIONS = ("row_rules", "aggregate_rules", "reconciliation_rules", "temporal_rules", "transition_rules")
CONFIGS = ("dbt", "akad", "akad_headline")


def build() -> int:
    keep = set(rule_ids(headline_only=True))
    doc = yaml.safe_load((SOURCE / "contracts" / "book.yaml").read_text(encoding="utf-8"))
    kept = 0
    for section in SECTIONS:
        doc[section] = [r for r in doc.get(section) or [] if r["name"][:5] in keep]
        kept += len(doc[section])
        if not doc[section]:
            del doc[section]
    (TARGET / "contracts").mkdir(parents=True, exist_ok=True)
    (TARGET / "contracts" / "book.yaml").write_text(
        yaml.safe_dump(doc, sort_keys=False, width=100, allow_unicode=True), encoding="utf-8")
    for name in ("adapter.py", "tool.yaml"):
        shutil.copy(SOURCE / name, TARGET / name)
    print(f"akad_headline: {kept} rules")
    return 0 if kept == len(keep) else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--build", action="store_true")
    parser.add_argument("--sizes", type=int, nargs="+", default=[10_000, 50_000, 200_000])
    parser.add_argument("--reps", type=int, default=5)
    args = parser.parse_args()
    if args.build:
        return build()
    out = RUNS / "tables" / "fair_runtime_raw.csv"
    rows: list[dict] = []
    for n_fac in args.sizes:
        folder = book(n_fac)
        for tool in CONFIGS:
            once(tool, folder)                                        # warm-up, not recorded
        for rep in range(args.reps):
            for tool in CONFIGS:
                rows.append({"tool": tool, "n_fac": n_fac,
                             "snapshot_rows": batchio.meta(folder)["rows"]["snapshot"], "rep": rep,
                             **once(tool, folder)})
        pd.DataFrame(rows).to_csv(out, index=False)
        done = pd.DataFrame(rows)
        print(done[done["n_fac"] == n_fac].groupby("tool")[["runtime_s", "process_s"]].median(), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
