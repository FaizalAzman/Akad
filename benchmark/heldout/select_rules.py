"""Choose the held-out rules from the ECB AnaCredit validation checks, by script.

    python heldout/select_rules.py <rules_v18.json>      # writes heldout/selection.csv and selection.md

The input is the text of section 4 of "AnaCredit Validation Checks", version 1.8 (ECB,
January 2024), one record per check, in published order. No judgement is used: the class
of a check is read from its formal definition by the tests below, and the sample is every
k-th check of a class, starting at the first.

The script was written and run before any held-out rule was written in any tool.
"""
from __future__ import annotations

import csv
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
TARGET = {"row": 6, "C2": 99, "C3": 10, "C4": 8, "C5": 99}      # 99 = all of them
DATASET = re.compile(r"\[\s*([A-Z][A-Za-z \-]+?)\s*\.")
# The description that follows the formal definition starts with one of these phrases.
PROSE = re.compile(r"\b(This validation|This check|This means|The value reported|Checks if|If a |If an |Since every|"
                   r"The following|In accordance)")


def definition(text: str) -> str:
    """The formal part of a check: everything before its description."""
    match = PROSE.search(text)
    return text[:match.start()] if match and match.start() > 20 else text


def datasets(text: str) -> list[str]:
    names = {re.sub(r"[\s\-]+", " ", d).strip().lower() for d in DATASET.findall(text)}
    return sorted(names)


def classify(check: dict) -> str:
    text = definition(check["text"])
    if check["id"].startswith("RI"):
        return "C3"                                              # EXISTS IN another record set
    if re.search(r"\(\s*T\s*.?\s*[-\u2013]\s*[13]\s*\)", text):  # (T-1), (T'-1), (T-3)
        # a change that is limited to a list of allowed values is a transition rule
        return "C5" if re.search(r"\(T\s*-\s*1\)\s*NOT IN\s*\{", text) else "C4"
    if re.search(r"\bEXISTS?\b", text) or len(datasets(text)) >= 2:
        return "C3"
    if re.search(r"\bSUM\b|\bCount\b|for all\b|Let A = \{", text):
        return "C2"
    return "row"                                                 # C0 or C1: one record of one dataset


def main() -> int:
    checks, seen = [], set()
    for record in json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")):
        if re.match(r"(RI|CN)\d{4}$", record["id"]) and record["id"] not in seen:
            seen.add(record["id"])
            checks.append({**record, "cls": classify(record)})
    groups = defaultdict(list)
    for check in checks:
        groups[check["cls"]].append(check)
    chosen: list[dict] = []
    for cls in ("row", "C2", "C3", "C4", "C5"):
        members = sorted(groups[cls], key=lambda c: c["id"])
        step = max(1, math.ceil(len(members) / TARGET[cls]))
        chosen += members[::step]
        print(f"{cls:4} {len(members):3} checks, every {step} -> {len(members[::step])}")
    manual = {}
    path = Path(sys.argv[1]).parent / "classification_v18.csv"
    if path.exists():
        manual = {r["id"]: r["class"] for r in csv.DictReader(path.open(encoding="utf-8"))}
    same = sum((manual[c["id"]] in ("C0", "C1")) if c["cls"] == "row" else manual[c["id"]] == c["cls"]
               for c in checks if c["id"] in manual)
    print(f"{len(checks)} checks; mechanical class equals the earlier manual class on {same}")
    for c in checks:
        m = manual.get(c["id"])
        if m and not ((m in ("C0", "C1")) if c["cls"] == "row" else m == c["cls"]):
            print("  differs:", c["id"], "manual", m, "script", c["cls"])
    with (HERE / "selection.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["ecb_id", "class", "datasets"])
        for c in chosen:
            writer.writerow([c["id"], c["cls"], "; ".join(datasets(definition(c["text"])))])
    print(len(chosen), "chosen:", Counter(c["cls"] for c in chosen))
    print(" ".join(c["id"] for c in chosen))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
