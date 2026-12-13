"""Benchmark harness: build batches, run a tool, run the conformance gate.

    uv run python -m akadbench.harness batches            # write every benchmark batch to runs/batches
    uv run python -m akadbench.harness examples           # write the spec examples and gate books to runs/gate
    uv run python -m akadbench.harness gate --tool dbt    # conformance gate of one tool
    uv run python -m akadbench.harness run --tool dbt     # run one tool over every benchmark batch

A tool lives in tools/<tool>/ and provides adapter.py with the command line

    <python> tools/<tool>/adapter.py --out <results folder> <batch folder> [<batch folder> ...]

which writes <results folder>/<batch folder name>.json:

    {"tool": "...", "version": "...", "runtime_s": 1.23,
     "rules": {"RI-01": {"status": "PASS" | "FAIL" | "ERROR", "n": 3, "detail": "..."}, ...}}

`n` is the number of violating keys the tool reports (null if unknown). A rule
the tool does not implement is left out. tools/<tool>/tool.yaml may name the
Python interpreter to use (`python: path`), default the current one.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import yaml

from akadbench import batchio

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT / "runs"
BATCHES = RUNS / "batches"
GATE = RUNS / "gate"
RESULTS = RUNS / "results"


def rule_ids(headline_only: bool = False) -> list[str]:
    rules = yaml.safe_load((ROOT / "spec" / "rules.yaml").read_text(encoding="utf-8"))["rules"]
    return [r["id"] for r in rules if r["headline"] or not headline_only]


# ── building ───────────────────────────────────────────────────────────────
def build_batches(n_fac: int) -> None:
    from akadbench import inject

    def emit(name: str, batch, meta) -> None:
        folder = BATCHES / name
        if (folder / "meta.json").exists():
            return
        batchio.write(batch, folder, {"batch_id": name, **meta})
        print(name, meta.get("violated"), flush=True)

    for label in list(inject.BOOKS) + list(inject.NEAR_MISS_BOOKS):
        for end in inject.END_MONTHS:
            batch, meta = inject.clean(label, end, n_fac)
            if meta["violated"]:
                raise RuntimeError(f"clean batch {label} {end} violates {meta['violated']}")
            emit(f"{meta['kind']}-{label}-{end}", batch, meta)
    for fc in inject.FAULT_CLASSES:
        for severity in inject.SEVERITIES:
            for replicate in range(inject.REPLICATES):
                emit(f"{fc}-{severity}-{replicate}", *inject.mutant(fc, severity, replicate, n_fac))


def build_examples(n_fac: int) -> None:
    from akadbench import inject, mini, oracle

    cases = yaml.safe_load((ROOT / "spec" / "examples.yaml").read_text(encoding="utf-8"))["examples"]
    base = mini.base_batch()
    batchio.write(base, GATE / "examples" / "BASE", {"batch_id": "BASE", "kind": "example", "expect": {},
                                                     "violated": oracle.violated(base)})
    for case in cases:
        batch = mini.apply_example(case)
        batchio.write(batch, GATE / "examples" / case["id"], {
            "batch_id": case["id"], "kind": "example", "rule": case["rule"], "note": case.get("note", ""),
            "expect": case["expect"], "violated": oracle.violated(batch)})
    for label in inject.GATE_BOOKS:
        batch, meta = inject.clean(label, "2024-12", n_fac)
        if meta["violated"]:
            raise RuntimeError(f"gate book {label} violates {meta['violated']}")
        batchio.write(batch, GATE / "books" / f"gate-{label}", {"batch_id": f"gate-{label}", **meta})
    print(f"{len(cases)} examples + BASE + {len(inject.GATE_BOOKS)} gate books written to {GATE}")


# ── running a tool ─────────────────────────────────────────────────────────
def tool_python(tool: str) -> str:
    config = ROOT / "tools" / tool / "tool.yaml"
    if config.exists():
        python = (yaml.safe_load(config.read_text(encoding="utf-8")) or {}).get("python")
        if python:
            return str((ROOT / python).resolve()) if not Path(python).is_absolute() else python
    return sys.executable


def run_tool(tool: str, folders: list[Path], out: Path, *, force: bool = False, chunk: int = 20) -> None:
    out.mkdir(parents=True, exist_ok=True)
    todo = [f for f in folders if force or not (out / f"{f.name}.json").exists()]
    adapter = ROOT / "tools" / tool / "adapter.py"
    for i in range(0, len(todo), chunk):
        part = todo[i:i + chunk]
        started = time.time()
        done = subprocess.run(  # noqa: S603
            [tool_python(tool), str(adapter), "--out", str(out), *[str(f) for f in part]],
            cwd=ROOT, capture_output=True, text=True, check=False)
        if done.returncode:
            print(done.stdout[-2000:], done.stderr[-4000:], file=sys.stderr)
            raise RuntimeError(f"adapter of {tool} failed (exit {done.returncode})")
        print(f"{tool}: {min(i + chunk, len(todo))}/{len(todo)} batches ({time.time() - started:.0f}s)", flush=True)


def load_result(tool: str, folder: Path, out: Path) -> dict:
    return json.loads((out / f"{folder.name}.json").read_text(encoding="utf-8"))


def alarm(result: dict, rule: str) -> bool | None:
    """True = the tool alarms on the rule (FAIL or ERROR, S16); None = rule not implemented."""
    entry = result["rules"].get(rule)
    return None if entry is None else entry["status"] != "PASS"


# ── conformance gate ───────────────────────────────────────────────────────
def gate(tool: str, verbose: bool = True) -> int:
    examples = sorted(p for p in (GATE / "examples").iterdir() if p.is_dir())
    books = sorted(p for p in (GATE / "books").iterdir() if p.is_dir())
    out = RUNS / "gate_results" / tool
    run_tool(tool, examples + books, out, force=True, chunk=200)
    problems: list[str] = []
    implemented: set[str] = set()
    for folder in examples + books:
        meta = batchio.meta(folder)
        result = load_result(tool, folder, out)
        implemented |= set(result["rules"])
        if folder.name == "BASE" or folder in books:      # clean data: nothing may alarm
            for rule, entry in sorted(result["rules"].items()):
                if entry["status"] != "PASS":
                    problems.append(f"{folder.name}: {rule} should PASS on clean data, got {entry['status']} "
                                    f"(n={entry.get('n')}) {str(entry.get('detail') or '')[:300]}")
            continue
        for rule, expected in meta["expect"].items():
            got = alarm(result, rule)
            if got is None:
                continue                                      # not implemented: reported below
            if got != bool(expected):
                entry = result["rules"][rule]
                problems.append(
                    f"{folder.name}: {rule} expected {'an alarm' if expected else 'no alarm'}, got {entry['status']} "
                    f"(n={entry.get('n')}) {str(entry.get('detail') or '')[:300]}  [{meta.get('note', '')}]")
    missing = [r for r in rule_ids() if r not in implemented]
    if verbose:
        for line in problems:
            print(line)
        print(f"\n{tool}: {len(implemented)} rules implemented, {len(missing)} not implemented: {' '.join(missing)}")
        print(f"{tool}: gate {'PASSED' if not problems else 'FAILED'} with {len(problems)} problems "
              f"over {len(examples)} examples and {len(books)} gate books")
    (RUNS / "gate_results" / f"{tool}.json").write_text(json.dumps(
        {"tool": tool, "problems": problems, "implemented": sorted(implemented), "missing": missing}, indent=1),
        encoding="utf-8")
    return 1 if problems else 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="akadbench.harness")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("batches", "examples"):
        p = sub.add_parser(name)
        p.add_argument("--n-fac", type=int, default=10_000)
    p = sub.add_parser("gate")
    p.add_argument("--tool", required=True)
    p = sub.add_parser("run")
    p.add_argument("--tool", required=True)
    p.add_argument("--force", action="store_true")
    p.add_argument("--only", default="", help="run only batches whose name starts with this text")
    args = parser.parse_args()
    if args.command == "batches":
        build_batches(args.n_fac)
    elif args.command == "examples":
        build_examples(args.n_fac)
    elif args.command == "gate":
        return gate(args.tool)
    else:
        folders = sorted(p for p in BATCHES.iterdir() if p.is_dir() and p.name.startswith(args.only))
        run_tool(args.tool, folders, RESULTS / args.tool, force=args.force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
