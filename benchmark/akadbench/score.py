"""Scorer: joins tool results with the oracle's violated sets.

    uv run python -m akadbench.score            # writes runs/tables/*.csv and prints a summary

Unit of analysis = the rule. For tool tau and rule r:

  N        mutants (faulty batches) in which the oracle says r is violated
  hit      those on which tau alarms on r (FAIL or ERROR, S16)
  recall   hit / N
  verdict  full (recall = 1), partial (0 < recall < 1), none (recall = 0),
           not exercised (N = 0), not implemented (strict scoring: none)
  noisy    tau alarms on r in at least one standard clean batch
  near     tau alarms on r in at least one near-miss clean batch
  fa_faulty  alarms on r in faulty batches where the oracle says r holds
  keys_ok  among the hits, how often the tool's key count equals the oracle's
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd
import yaml

from akadbench import batchio
from akadbench.harness import BATCHES, RESULTS, ROOT, RUNS

TOOLS = ["dbt", "gx", "pandera", "akad"]
GROUPS = {"C0": "row", "C1": "row", "C2": "set", "C3": "set", "C4": "multi", "C5": "multi"}


def catalogue() -> pd.DataFrame:
    rules = yaml.safe_load((ROOT / "spec" / "rules.yaml").read_text(encoding="utf-8"))["rules"]
    out = pd.DataFrame([{"rule": r["id"], "cls": r["class"], "headline": r["headline"]} for r in rules])
    out["group"] = out["cls"].map(GROUPS)
    return out


def load(tools: list[str] | None = None) -> pd.DataFrame:
    """One row per (tool, batch, rule) for every rule of the catalogue."""
    cat = catalogue()
    rows = []
    for folder in sorted(p for p in BATCHES.iterdir() if p.is_dir()):
        meta = batchio.meta(folder)
        for tool in tools or TOOLS:
            path = RESULTS / tool / f"{folder.name}.json"
            if not path.exists():
                continue
            result = json.loads(path.read_text(encoding="utf-8"))
            for rule in cat["rule"]:
                entry = result["rules"].get(rule)
                rows.append({
                    "tool": tool, "batch": folder.name, "kind": meta["kind"], "fc": meta.get("fc"),
                    "severity": meta.get("severity"), "rule": rule,
                    "implemented": entry is not None,
                    "status": entry["status"] if entry else None,
                    "alarm": bool(entry and entry["status"] != "PASS"),
                    "n": entry.get("n") if entry else None,
                    "oracle_n": meta["violated"].get(rule, 0),
                    "violated": rule in meta["violated"],
                    "runtime_s": result.get("runtime_s"),
                })
    return pd.DataFrame(rows).merge(cat, on="rule")


def per_rule(data: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for (tool, rule), g in data.groupby(["tool", "rule"], sort=False):
        faulty = g[g["kind"] == "faulty"]
        hit_rows = faulty[faulty["violated"] & faulty["alarm"]]
        n_viol = int(faulty["violated"].sum())
        hit = len(hit_rows)
        implemented = bool(g["implemented"].any())
        if not implemented:
            verdict = "not implemented"
        elif n_viol == 0:
            verdict = "not exercised"
        elif hit == n_viol:
            verdict = "full"
        elif hit == 0:
            verdict = "none"
        else:
            verdict = "partial"
        clean = g[g["kind"] == "clean"]
        near = g[g["kind"] == "near_miss"]
        keys_known = hit_rows[hit_rows["n"].notna()]
        rows.append({
            "tool": tool, "rule": rule, "cls": g["cls"].iloc[0], "group": g["group"].iloc[0],
            "headline": bool(g["headline"].iloc[0]), "implemented": implemented,
            "N": n_viol, "hit": hit, "recall": hit / n_viol if n_viol else None, "verdict": verdict,
            "clean_fa": int(clean["alarm"].sum()), "clean_checks": len(clean),
            "near_fa": int(near["alarm"].sum()), "near_checks": len(near),
            "fa_faulty": int((faulty["alarm"] & ~faulty["violated"]).sum()),
            "errors": int((g["status"] == "ERROR").sum()),
            "keys_known": len(keys_known),
            "keys_ok": int((keys_known["n"] == keys_known["oracle_n"]).sum()),
        })
    out = pd.DataFrame(rows)
    out["noisy"] = out["clean_fa"] > 0
    out["near_noisy"] = out["near_fa"] > 0
    out["clean_full"] = (out["verdict"] == "full") & ~out["noisy"] & ~out["near_noisy"]
    return out


def kill_rate(data: pd.DataFrame, headline_only: bool = True) -> pd.DataFrame:
    """Share of mutants with at least one correct alarm, per tool and fault class."""
    d = data[(data["kind"] == "faulty") & (data["headline"] | (not headline_only))]
    d = d.assign(correct=d["alarm"] & d["violated"])
    per_mutant = d.groupby(["tool", "fc", "batch"], sort=False).agg(
        killed=("correct", "any"), killable=("violated", "any")).reset_index()
    per_mutant = per_mutant[per_mutant["killable"]]
    out = per_mutant.groupby(["tool", "fc"], sort=False).agg(
        mutants=("killed", "size"), killed=("killed", "sum")).reset_index()
    out["kill_rate"] = out["killed"] / out["mutants"]
    return out


def runtime(data: pd.DataFrame) -> pd.DataFrame:
    per_batch = data.drop_duplicates(["tool", "batch"])
    return per_batch.groupby("tool", sort=False)["runtime_s"].agg(["count", "median", "min", "max"]).reset_index()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tools", nargs="+", default=None, help="score these tools only (default: the five of the first run)")
    parser.add_argument("--suffix", default="", help="written after the name of every output file, for example _r2")
    args = parser.parse_args()
    data = load(args.tools)
    if data.empty:
        print("no results yet")
        return 1
    tables = RUNS / "tables"
    tables.mkdir(parents=True, exist_ok=True)
    rules = per_rule(data)
    rules.to_csv(tables / f"per_rule{args.suffix}.csv", index=False)
    kills = kill_rate(data)
    kills.to_csv(tables / f"kill_rate{args.suffix}.csv", index=False)
    runtime(data).to_csv(tables / f"runtime_detection_runs{args.suffix}.csv", index=False)
    data.to_csv(tables / f"all_checks{args.suffix}.csv.gz", index=False)
    head = rules[rules["headline"]]
    print(head.pivot_table(index="tool", columns="verdict", values="rule", aggfunc="count", fill_value=0, sort=False))
    print(head.groupby("tool", sort=False)[["noisy", "near_noisy", "clean_full", "errors", "fa_faulty"]].sum())
    print(kills.pivot(index="fc", columns="tool", values="kill_rate").round(2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
