"""Re-run a frozen Akad rule set under another Akad engine and compare with the stored results.

    uv run python scripts/engine_rerun.py --tool akad22 --python vendor/venv-akad-3.0/Scripts/python.exe --label engine30

Writes (never touches the frozen results):
    runs/engines/<label>/gate_results/<tool>/...   conformance gate under the new engine
    runs/results/<tool>_<label>/                     all benchmark batches under the new engine
    runs/tables/compat_<tool>_<label>.json           batch-by-batch comparison with runs/results/<tool>
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from akadbench import harness  # noqa: E402


def verdicts(path: Path) -> dict[str, tuple[str, int | None]]:
    rules = json.loads(path.read_text(encoding="utf-8"))["rules"]
    return {rule: (entry["status"], entry.get("n")) for rule, entry in rules.items()}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tool", required=True, help="frozen rule set, e.g. akad22 or akad")
    parser.add_argument("--python", required=True, help="interpreter of the environment with the new engine")
    parser.add_argument("--label", required=True, help="short name of the engine, e.g. engine30")
    parser.add_argument("--adapter", default="adapter.py",
                        help="adapter file in tools/<tool>/ (default the frozen adapter.py)")
    args = parser.parse_args()

    python = str((ROOT / args.python).resolve())
    engine = subprocess.run([python, "-c", "import akad, pyarrow; print(akad.__version__, pyarrow.__version__)"],
                            capture_output=True, text=True, check=True).stdout.split()
    harness.tool_python = lambda tool: python          # same rules, other engine
    adapter = ROOT / "tools" / args.tool / args.adapter

    def run_tool(tool: str, folders: list[Path], out: Path, *, force: bool = False, chunk: int = 20) -> None:
        out.mkdir(parents=True, exist_ok=True)
        for i in range(0, len(folders), chunk):
            part = folders[i:i + chunk]
            done = subprocess.run([python, str(adapter), "--out", str(out), *[str(f) for f in part]],  # noqa: S603
                                  cwd=ROOT, capture_output=True, text=True, check=False)
            if done.returncode:
                print(done.stdout[-2000:], done.stderr[-4000:], file=sys.stderr)
                raise RuntimeError(f"adapter {adapter} failed (exit {done.returncode})")
        print(f"{tool}: {len(folders)} batches -> {out}", flush=True)

    harness.run_tool = run_tool                          # gate() looks it up at call time

    harness.RUNS = ROOT / "runs" / "engines" / args.label  # gate output goes here, not over the frozen gate
    gate_exit = harness.gate(args.tool, verbose=True)

    folders = sorted(p for p in harness.BATCHES.iterdir() if p.is_dir())
    out = harness.RESULTS / f"{args.tool}_{args.label}"
    harness.run_tool(args.tool, folders, out, force=True)

    base = harness.RESULTS / args.tool
    different = []
    for folder in folders:
        old, new = verdicts(base / f"{folder.name}.json"), verdicts(out / f"{folder.name}.json")
        if old != new:
            changes = {r: {"before": old.get(r), "after": new.get(r)}
                       for r in sorted(set(old) | set(new)) if old.get(r) != new.get(r)}
            different.append({"batch": folder.name, "changes": changes})
    summary = {
        "engine": f"akad {engine[0]}", "pyarrow": engine[1], "rule_set": f"tools/{args.tool} (frozen)",
        "adapter": f"tools/{args.tool}/{args.adapter}",
        "gate": "PASSED" if gate_exit == 0 else "FAILED",
        "batches": len(folders), "identical": len(folders) - len(different), "different": len(different),
        "differences": different,
    }
    target = ROOT / "runs" / "tables" / f"compat_{args.tool}_{args.label}.json"
    target.write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "differences"}))
    for item in different[:20]:
        print(item)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
