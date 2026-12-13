"""Check spec/examples.yaml against the oracle.

Every example must (1) build, (2) give the verdict it states for each rule in
`expect`, and every rule must have at least one violating example. Run:

    uv run python scripts/check_examples.py            # summary
    uv run python scripts/check_examples.py EX-RI05-1  # show the oracle's full result for one example
"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from akadbench import mini, oracle  # noqa: E402


def main() -> int:
    cases = yaml.safe_load((ROOT / "spec" / "examples.yaml").read_text(encoding="utf-8"))["examples"]
    rules = [r["id"] for r in yaml.safe_load((ROOT / "spec" / "rules.yaml").read_text(encoding="utf-8"))["rules"]]
    only = set(sys.argv[1:])
    base = oracle.violated(mini.base_batch())
    if base:
        print("BASE BOOK IS NOT CLEAN:", base)
        return 1
    bad = 0
    seen: set[str] = set()
    violating: set[str] = set()
    passing: set[str] = set()
    for case in cases:
        if case["id"] in seen:
            print("duplicate id", case["id"])
            bad += 1
        seen.add(case["id"])
        if only and case["id"] not in only:
            continue
        try:
            got = oracle.violated(mini.apply_example(case))
        except Exception as exc:  # noqa: BLE001
            print(f"{case['id']}: cannot build or check: {exc!r}")
            bad += 1
            continue
        if only:
            print(case["id"], "oracle:", got)
        for rule, expected in case["expect"].items():
            if rule not in rules:
                print(f"{case['id']}: unknown rule {rule}")
                bad += 1
            actual = rule in got
            (violating if expected else passing).add(rule)
            if actual != bool(expected):
                print(f"{case['id']}: {rule} expected {'violated' if expected else 'not violated'}, "
                      f"oracle says {'violated' if actual else 'not violated'}  (all: {got})")
                bad += 1
    if not only:
        for rule in rules:
            if rule not in violating:
                print(f"{rule}: no violating example")
                bad += 1
            if rule not in passing:
                print(f"{rule}: no non-violating (boundary) example")
                bad += 1
    print(f"{len(cases)} examples, {bad} problems")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
