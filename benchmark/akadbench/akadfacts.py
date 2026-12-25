"""Facts about the Akad rule set and the Akad source tree, as number macros.

Called by akadbench.tables. Writes the `akad...` and `ex...` macros:

- how the row-level rules of the Akad rule set are written (row rules, self lookups);
- which catalogue rules the Akad repository itself shows by name (documentation,
  example contracts, tests), and the size result against dbt on the C2-C5
  headline rules it does not show;
- size of the Akad source tree measured (non-test Python lines) and its test
  count, read from runs/tables/akad_facts.json (the test count is entered from
  the pytest run recorded there).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pandas as pd
import yaml

from akadbench.harness import ROOT, RUNS

TABLES = RUNS / "tables"
AKAD_SOURCE = ROOT / "vendor" / "akad-3.4.0"


def _catalogue() -> dict[str, dict]:
    return {r["id"]: r for r in yaml.safe_load((ROOT / "spec" / "rules.yaml").read_text(encoding="utf-8"))["rules"]}


def constructs() -> dict[str, int]:
    """How the row-level rules (classes C0, C1) of the Akad rule set are written."""
    cat = _catalogue()
    count = {"business": 0, "rowrule": 0, "self": 0}
    for path in sorted((ROOT / "tools" / "akad" / "contracts").glob("*.y*ml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        for section, label in (("business_rules", "business"), ("row_rules", "rowrule")):
            for entry in doc.get(section) or []:
                rule = cat.get(str(entry.get("name", ""))[:5])
                if rule and rule["class"][:2] in ("C0", "C1"):
                    count[label] += 1
        for entry in doc.get("reconciliation_rules") or []:
            if entry.get("kind") == "lookup" and all(lk["dataset"] == entry["left"]["dataset"] for lk in entry["lookups"]):
                count["self"] += 1
    return count


def repo_rules(repo: Path) -> set[str]:
    """Catalogue rules that appear by name in the documentation, the example
    contracts or the tests of an Akad source tree."""
    if not repo.exists():
        raise SystemExit(f"{repo} is missing: unpack the Akad 3.4.0 sources there first (README, section Reproduce)")
    found: set[str] = set()
    for folder in ("docs", "website/content", "contracts", "tests", "examples"):
        if not (repo / folder).exists():
            continue
        for path in (repo / folder).rglob("*"):
            if path.is_file() and path.suffix in (".md", ".mdx", ".yaml", ".yml", ".py", ".json", ".csv"):
                found |= set(re.findall(r"RI-\d\d", path.read_text(encoding="utf-8", errors="ignore")))
    return found & set(_catalogue())


def akad_facts(numbers: dict) -> None:
    art = pd.read_csv(TABLES / "artefacts.csv")
    cat = pd.DataFrame([{"rule": k, "cls": v["class"], "headline": v["headline"]} for k, v in _catalogue().items()])
    cat["row"] = cat["cls"].str[:2].isin(["C0", "C1"])
    a = art[art["tool"] == "akad"].merge(cat, on="rule").set_index("rule")
    d = art[art["tool"] == "dbt"].set_index("rule")

    for key, value in constructs().items():
        numbers[f"akad{key}"] = value
    numbers["akadtotaltok"] = f"{int(a['tokens'].sum()):,}".replace(",", "\\,")
    numbers["akadritre"] = int(a.loc["RI-37", "tokens"])
    numbers["akadrinin"] = int(a.loc["RI-19", "tokens"])
    numbers["dbtritre"] = int(d.loc["RI-37", "tokens"])
    numbers["dbtrinin"] = int(d.loc["RI-19", "tokens"])

    # row-level headline rules: Akad against dbt, rule by rule
    row = a[a["headline"] & a["row"]].join(d[["tokens"]], rsuffix="_dbt").dropna(subset=["tokens_dbt"])
    numbers["rowakadsmaller"] = int((row["tokens"] < row["tokens_dbt"]).sum())
    numbers["rowakadlarger"] = int((row["tokens"] > row["tokens_dbt"]).sum())
    numbers["rowakadequal"] = int((row["tokens"] == row["tokens_dbt"]).sum())

    shown = repo_rules(AKAD_SOURCE)
    wide = a[a["headline"] & ~a["row"]].join(d[["tokens"]], rsuffix="_dbt")
    with_example = wide[wide.index.isin(shown)]
    none = wide[~wide.index.isin(shown)]
    numbers["exrules"] = len(shown)
    numbers["exwide"] = len(with_example)
    numbers["exnone"] = len(none)
    numbers["exnonelist"] = ", ".join(sorted(none.index))
    numbers["exnonesmaller"] = int((none["tokens"] < none["tokens_dbt"]).sum())
    numbers["exnonelarger"] = int((none["tokens"] > none["tokens_dbt"]).sum())
    numbers["exwithsmaller"] = int((with_example["tokens"] < with_example["tokens_dbt"]).sum())
    numbers["exwithlarger"] = int((with_example["tokens"] > with_example["tokens_dbt"]).sum())

    # ERROR results over all 46 rules (the detection tables count headline rules only)
    errors: dict[str, int] = {}
    for path in sorted((RUNS / "results" / "akad").glob("*.json")):
        for rule, entry in json.loads(path.read_text(encoding="utf-8"))["rules"].items():
            if entry["status"] == "ERROR":
                errors[rule] = errors.get(rule, 0) + 1
    numbers["akaderrorsall"] = sum(errors.values())
    numbers["akaderrorrules"] = ", ".join(f"{r} ({n})" for r, n in sorted(errors.items())) or "none"

    facts_path = TABLES / "akad_facts.json"
    if facts_path.exists():
        facts = json.loads(facts_path.read_text(encoding="utf-8"))
        numbers["akadversion"] = facts["version"]
        numbers["akadlines"] = f"{facts['lines']:,}".replace(",", "\\,")
        numbers["akadtests"] = f"{facts['tests_passed']:,}".replace(",", "\\,")
