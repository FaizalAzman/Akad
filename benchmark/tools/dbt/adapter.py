"""dbt adapter: one `dbt build` per batch; the tests named RI_xx are the rules.

    python tools/dbt/adapter.py --out <results folder> <batch folder> [<batch folder> ...]
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import tempfile
import time
from importlib.metadata import version as pkg_version
from pathlib import Path

from dbt.cli.main import dbtRunner

HERE = Path(__file__).resolve().parent
PROJECT = HERE / "project"
TEST_NAME = re.compile(r"^RI_(\d\d)")


def tool_version() -> str:
    return f"dbt-core {pkg_version('dbt-core')} / dbt-duckdb {pkg_version('dbt-duckdb')}"


def common_args(work: Path, batch_dir: str) -> list[str]:
    return ["--project-dir", str(PROJECT), "--profiles-dir", str(PROJECT),
            "--target-path", str(work / "target"), "--log-path", str(work / "logs"),
            "--vars", json.dumps({"batch_dir": batch_dir}),
            "--log-level", "none", "--log-level-file", "none", "--no-use-colors"]


def run_batch(folder: Path, work: Path, manifest) -> tuple[float, dict]:
    args = ["build", *common_args(work, folder.resolve().as_posix())]
    started = time.time()
    outcome = dbtRunner(manifest=manifest).invoke(args)
    runtime = time.time() - started
    per_rule: dict[str, list[tuple[str, int | None, str | None]]] = {}
    results = getattr(outcome.result, "results", None) or []
    for res in results:
        node = res.node
        if node.resource_type.value != "test":
            continue
        match = TEST_NAME.match(node.name)
        if not match:
            continue
        status = res.status.value
        if status == "pass":
            entry = ("PASS", 0, None)
        elif status == "fail":
            entry = ("FAIL", int(res.failures or 0), None)
        else:
            entry = ("ERROR", None, str(res.message or status)[:500])
        per_rule.setdefault(f"RI-{match.group(1)}", []).append(entry)
    build_error = None
    if outcome.exception is not None:
        build_error = str(outcome.exception)[:500]
    elif not results:
        build_error = "dbt returned no results"
    rules = {}
    for rule, entries in per_rule.items():
        errors = [e for e in entries if e[0] == "ERROR"]
        fails = [e for e in entries if e[0] == "FAIL"]
        if errors:
            rules[rule] = {"status": "ERROR", "n": None, "detail": errors[0][2]}
        elif fails:
            rules[rule] = {"status": "FAIL", "n": sum(e[1] for e in fails), "detail": None}
        else:
            rules[rule] = {"status": "PASS", "n": 0, "detail": None}
    return runtime, {"rules": rules, "build_error": build_error}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("batches", nargs="+")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    version = tool_version()
    work = Path(tempfile.mkdtemp(prefix="dbt_parse_"))
    manifest = dbtRunner().invoke(["parse", *common_args(work, ".")]).result
    shutil.rmtree(work, ignore_errors=True)
    for batch in args.batches:
        folder = Path(batch)
        work = Path(tempfile.mkdtemp(prefix="dbt_batch_"))
        try:
            runtime, found = run_batch(folder, work, manifest)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        rules = found["rules"]
        if found["build_error"] or len(rules) < len(_all_rules()):
            detail = found["build_error"] or "test not run (model build failed?)"
            for rule in _all_rules():
                if rule not in rules:
                    rules[rule] = {"status": "ERROR", "n": None, "detail": detail}
        (out / f"{folder.name}.json").write_text(json.dumps(
            {"tool": "dbt", "version": version, "runtime_s": round(runtime, 3), "rules": dict(sorted(rules.items()))},
            indent=1), encoding="utf-8")
        print(f"dbt {folder.name}: {runtime:.1f}s")


def _all_rules() -> list[str]:
    import yaml
    levels = yaml.safe_load((HERE / "levels.yaml").read_text(encoding="utf-8"))
    return [r for r, v in levels.items() if v.get("level") != "E3"]


if __name__ == "__main__":
    main()
