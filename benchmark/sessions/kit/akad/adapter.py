"""Akad adapter: <python> adapter.py --out <results folder> <batch folder> [...]"""
from __future__ import annotations

import argparse
import json
import re
import time
import warnings
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import yaml

HERE = Path(__file__).resolve().parent
TABLES = tuple(yaml.safe_load((HERE.parent / "spec" / "schema.yaml").read_text(encoding="utf-8"))["tables"])
PRIMARY = Path(yaml.safe_load((HERE / "contracts" / "book.yaml").read_text(encoding="utf-8"))["dataset"]["location"]).stem
SECTIONS = ("row_rules", "aggregate_rules", "reconciliation_rules", "temporal_rules", "transition_rules")
VALIDATOR_SECTION = {
    "RowValidator": "row_rules", "AggregateValidator": "aggregate_rules",
    "ReconciliationValidator": "reconciliation_rules", "TemporalValidator": "temporal_rules",
    "TransitionValidator": "transition_rules",
}
RULE_ID = re.compile(r"^(RI-\d\d)(-[a-z])?$")


def read_table(path: Path) -> pd.DataFrame:
    table = pq.read_table(path)
    for i, field in enumerate(table.schema):
        if pa.types.is_date(field.type):
            table = table.set_column(i, field.name, table.column(i).cast(pa.timestamp("ns")))
    frame = table.to_pandas()
    for field in table.schema:
        if pa.types.is_boolean(field.type) and frame[field.name].dtype == object:
            frame[field.name] = frame[field.name].astype("boolean")
    return frame


def read_batch(folder: Path) -> dict[str, pd.DataFrame]:
    return {name: read_table(folder / f"{name}.parquet") for name in TABLES}


def batch_periods(batch: dict[str, pd.DataFrame]) -> str:
    months = [frame["period"].dropna() for frame in batch.values() if "period" in frame and len(frame)]
    first, last = min(m.min() for m in months), max(m.max() for m in months)
    return f"{first:%Y-%m}..{last:%Y-%m}"


def load_contracts() -> list:
    from akad.contract_loader import load_contract

    return [load_contract(str(p)) for p in sorted((HERE / "contracts").glob("*.yaml"))]


def rule_names(contract) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for section, rule in contract.all_rules:
        out.setdefault(section, []).append(rule.name)
    return out


def catalogue_id(name: str) -> str | None:
    match = RULE_ID.match(name or "")
    return match.group(1) if match else None


def collect(result, names: dict[str, list[str]], rules: dict[str, dict]) -> None:
    """Fold the clause results of one contract run into per-rule entries."""
    def note(rule_id: str, status: str, n: int | None, detail: str | None) -> None:
        entry = rules.setdefault(rule_id, {"status": "PASS", "n": 0, "detail": None})
        if status == "ERROR":
            entry["status"], entry["n"], entry["detail"] = "ERROR", None, detail
        elif status == "FAIL" and entry["status"] != "ERROR":
            entry["status"], entry["n"] = "FAIL", (entry["n"] or 0) + (n or 0)

    for clause in result.clause_results:
        status = clause.status.value
        rid = catalogue_id(clause.rule_id or "")
        if rid is None:
            if status == "ERROR":
                section = VALIDATOR_SECTION.get(clause.clause_type)
                for sec, listed in names.items():
                    if section in (None, sec):
                        for name in listed:
                            if catalogue_id(name):
                                note(catalogue_id(name), "ERROR", None, clause.message)
            continue
        obs = clause.observed  # Akad >= 3.3.0 (result format 1.0): a dict, not a display string
        if isinstance(obs, dict):
            n = obs.get('violating_keys')
        else:
            count = re.match(r"(\d+) violating", obs or "")
            n = int(count.group(1)) if count else None
        note(rid, status, n, clause.message if status == "ERROR" else None)


def run_batch(folder: Path, contracts: list, extra: list) -> tuple[dict, float]:
    from akad.engine import validate_dataframe

    started = time.perf_counter()
    batch = read_batch(folder)
    periods = batch_periods(batch)
    others = {k: v for k, v in batch.items() if k != PRIMARY}
    rules: dict[str, dict] = {}
    for contract in contracts:
        result = validate_dataframe(
            batch[PRIMARY], contract, extra, datasets=others, periods=periods, max_keys=0)
        if result.error_message:
            for names in rule_names(contract).values():
                for name in names:
                    if catalogue_id(name):
                        rules[catalogue_id(name)] = {
                            "status": "ERROR", "n": None, "detail": result.error_message}
            continue
        collect(result, rule_names(contract), rules)
    return rules, time.perf_counter() - started


def load_validators() -> list:
    plugins = []
    folder = HERE / "validators"
    if folder.is_dir():
        import importlib.util

        for path in sorted(folder.glob("RI_*.py")):
            spec = importlib.util.spec_from_file_location(path.stem, path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            plugins.append(module.VALIDATOR)
    return plugins


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("batches", nargs="+")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    import akad

    warnings.simplefilter("ignore")
    for name in args.batches:
        folder = Path(name)
        contracts, extra = load_contracts(), load_validators()
        rules, seconds = run_batch(folder, contracts, extra)
        payload = {"tool": "akad", "version": f"akad {akad.__version__}",
                   "runtime_s": round(seconds, 3), "rules": dict(sorted(rules.items()))}
        (out / f"{folder.name}.json").write_text(json.dumps(payload, indent=1), encoding="utf-8")
        failed = sum(1 for r in rules.values() if r["status"] != "PASS")
        print(f"{folder.name}: {len(rules)} rules, {failed} alarm(s), {seconds:.1f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
