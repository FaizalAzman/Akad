"""Pandera adapter: validates every rule schema of tools/pandera/rules on each batch folder."""
import argparse
import importlib.util
import json
import sys
import time
import warnings
from importlib.metadata import version
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402
import pandera.pandas as pa  # noqa: E402
import yaml  # noqa: E402

from akadbench import batchio  # noqa: E402

warnings.filterwarnings("ignore")


def load_rules() -> dict:
    keys = {r["id"]: r["key"] for r in
            yaml.safe_load((ROOT / "spec" / "rules.yaml").read_text(encoding="utf-8"))["rules"]}
    rules = {}
    for path in sorted((HERE / "rules").glob("RI_*.py")):
        spec = importlib.util.spec_from_file_location(path.stem, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        rule_id = path.stem.replace("_", "-")
        rules[rule_id] = (module, keys[rule_id])
    return rules


def count_violations(failure_cases: pd.DataFrame, frame: pd.DataFrame, key: list) -> int:
    """Distinct violating keys among the rows named by failure_cases; one per row-less failure."""
    index = failure_cases["index"]
    rowless = failure_cases[index.isna()]
    rows = pd.Index(index.dropna().unique()).astype("int64")
    rows = rows[rows.isin(frame.index)]
    if all(k in frame.columns for k in key):
        found = frame.loc[rows, key].drop_duplicates().shape[0]
    else:
        found = len(rows)
    return found + rowless["check"].nunique()


def run_rule(module, key, batch) -> dict:
    try:
        frame = batch[module.TABLE]
        schema = module.schema(batch) if hasattr(module, "schema") else module.SCHEMA
        schema.validate(frame, lazy=True)
        return {"status": "PASS", "n": 0, "detail": None}
    except pa.errors.SchemaErrors as err:
        try:
            n = count_violations(err.failure_cases, frame, key)
        except Exception:  # noqa: BLE001
            n = None
        return {"status": "FAIL", "n": n, "detail": None}
    except pa.errors.SchemaError:
        return {"status": "FAIL", "n": None, "detail": None}
    except Exception as exc:  # noqa: BLE001
        return {"status": "ERROR", "n": None, "detail": f"{type(exc).__name__}: {exc}"[:500]}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("folders", nargs="+")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rules = load_rules()
    for folder in map(Path, args.folders):
        started = time.perf_counter()
        batch = batchio.read(folder)
        results = {rid: run_rule(module, key, batch) for rid, (module, key) in rules.items()}
        runtime = time.perf_counter() - started
        (out / f"{folder.name}.json").write_text(json.dumps(
            {"tool": "pandera", "version": version("pandera"), "runtime_s": round(runtime, 3),
             "rules": results}, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
