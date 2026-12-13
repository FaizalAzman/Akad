"""Akad 2.0.0 adapter: python adapter.py --out <results folder> <batch folder> [...]"""
from __future__ import annotations

import argparse
import importlib
import json
import re
import sys
import time
import warnings
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
warnings.filterwarnings("ignore")

import pandas as pd  # noqa: E402
from akad.contract_loader import load_contract  # noqa: E402
from akad.engine import validate_dataframe  # noqa: E402

VERSION = "akad 2.0.0 (30acf74)"
TABLES = ["facility", "snapshot", "repayment", "restructuring", "gl", "movement"]


def read_batch(folder: Path) -> dict[str, pd.DataFrame]:
    out = {}
    for name in TABLES:
        t = pq.read_table(folder / f"{name}.parquet")
        df = t.to_pandas()
        for field in t.schema:
            if pa.types.is_date(field.type):
                df[field.name] = pd.to_datetime(df[field.name]).astype("datetime64[ns]")
        out[name] = df
    return out


def clause_key(c) -> str:
    ctype = "business_rule" if c.clause_type == "business_rule.error" else c.clause_type
    return f"{ctype}:{c.clause_target}"


def run_batch(folder: Path, mapping: dict) -> dict:
    started = time.perf_counter()
    tables = read_batch(folder)
    rules: dict[str, dict] = {}
    for cname in sorted({m["contract"] for m in mapping.values()}):
        mine = {r: m for r, m in mapping.items() if m["contract"] == cname}
        try:
            contract = load_contract(HERE / "contracts" / f"{cname}.yaml")
            extras = []
            for m in mine.values():
                if "validator" in m:
                    cls = getattr(importlib.import_module(f"validators.{m['validator']}"), m["validator"])
                    extras.append(cls(tables))
            result = validate_dataframe(tables[cname], contract, extras)
        except Exception as exc:
            for r in mine:
                rules[r] = {"status": "ERROR", "n": None, "detail": f"{type(exc).__name__}: {exc}"}
            continue
        by_key = {}
        for c in result.clause_results:
            by_key.setdefault(clause_key(c), []).append(c)
        for r, m in mine.items():
            v = m.get("validator")
            keys = m.get("clauses") or [f"{v}:{v.replace('_', '-')}", f"{v}:None"]
            found = [c for k in keys for c in by_key.get(k, [])]
            if not found:
                empty = tables[cname].empty and "validator" not in m
                rules[r] = ({"status": "PASS", "n": 0, "detail": "table empty"} if empty else
                            {"status": "ERROR", "n": None, "detail": "no clause result found"})
                continue
            errored = [c for c in found if c.status.value == "ERROR"]
            failed = [c for c in found if c.status.value == "FAIL"]
            counts = [re.match(r"(\d+)", str(c.observed)) for c in found]
            n = sum(int(x.group(1)) for x in counts if x) if all(counts) else None
            if errored:
                rules[r] = {"status": "ERROR", "n": None, "detail": errored[0].message[:300]}
            elif failed:
                rules[r] = {"status": "FAIL", "n": n, "detail": None}
            else:
                rules[r] = {"status": "PASS", "n": n if n is not None else 0, "detail": None}
    return {"tool": "akad_baseline", "version": VERSION, "runtime_s": round(time.perf_counter() - started, 3),
            "rules": dict(sorted(rules.items()))}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("batches", nargs="+")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    mapping = yaml.safe_load((HERE / "mapping.yaml").read_text(encoding="utf-8"))
    for b in args.batches:
        folder = Path(b)
        result = run_batch(folder, mapping)
        (out / f"{folder.name}.json").write_text(json.dumps(result, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
