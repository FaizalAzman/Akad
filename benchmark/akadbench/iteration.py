"""Second iteration: the Akad 2.2 rule set (tools/akad22) beside the first one (tools/akad).

Called by akadbench.tables. Reads the files of the first measurement and the
`_r2` files of the second (written by `akadbench.measure`,
`akadbench.score --tools akad22 --suffix _r2`, `akadbench.scaling --tools akad22`
and `scripts/h3c.py --out h3c_r2.json`) and writes `tab-iteration.tex` and the
`it...` number macros.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

import pandas as pd
import yaml

from akadbench.harness import ROOT, RUNS

TABLES = RUNS / "tables"
FIRST, SECOND, BEST = "akad", "akad22", "dbt"


def _med(values: pd.Series) -> str:
    m = float(values.median())
    return f"{m:.0f}" if m == int(m) else f"{m:.1f}"


def constructs(tool: str) -> dict[str, int]:
    """How the row-level rules (classes C0, C1) of a rule set are written."""
    cat = {r["id"]: r["class"] for r in yaml.safe_load((ROOT / "spec" / "rules.yaml").read_text(encoding="utf-8"))["rules"]}
    count = {"business rule": 0, "row rule": 0, "self lookup": 0, "schema field": 0}
    folder = ROOT / "tools" / tool
    for path in sorted((folder / "contracts").glob("*.y*ml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        for section, label in (("business_rules", "business rule"), ("row_rules", "row rule")):
            for entry in doc.get(section) or []:
                if cat.get(str(entry.get("name", ""))[:5], "")[:2] in ("C0", "C1"):
                    count[label] += 1
        for entry in doc.get("reconciliation_rules") or []:
            # a lookup of a table into itself: every lookup reads the left dataset
            if entry.get("kind") == "lookup" and all(lk["dataset"] == entry["left"]["dataset"] for lk in entry["lookups"]):
                count["self lookup"] += 1
    mapping = yaml.safe_load((folder / "mapping.yaml").read_text(encoding="utf-8")) or {}
    count["schema field"] = sum(1 for spec in mapping.values() if (spec or {}).get("declared"))
    return count


def repo_rules(repo: Path) -> set[str]:
    """Catalogue rules that appear by name in the documentation, the example
    contracts or the tests of an Akad source tree."""
    known = {r["id"] for r in yaml.safe_load((ROOT / "spec" / "rules.yaml").read_text(encoding="utf-8"))["rules"]}
    found: set[str] = set()
    for folder in ("docs", "contracts", "tests"):
        for path in (repo / folder).rglob("*"):
            if path.is_file() and path.suffix in (".md", ".yaml", ".yml", ".py", ".json", ".csv"):
                found |= set(re.findall(r"RI-\d\d", path.read_text(encoding="utf-8", errors="ignore")))
    return found & known


def examples_numbers(numbers: dict, a1: pd.DataFrame, a2: pd.DataFrame, dbt: pd.DataFrame) -> None:
    """How many benchmark rules the Akad repository itself shows as rules, and
    the size result on the C2-C5 headline rules it does not show (`ex...` numbers)."""
    first = repo_rules(ROOT / "vendor" / "akad-2.1")
    second = repo_rules(ROOT.parent / "Akad")
    numbers["exrules"] = len(first)
    numbers["exrulessecond"] = len(second)
    for prefix, a, shown in (("exfirst", a1, first), ("exsecond", a2, second)):
        s = a.set_index("rule")
        wide = s[s["headline"] & (s["group"] != "row")].join(dbt[["tokens"]], rsuffix="_dbt")
        with_example = wide[wide.index.isin(shown)]
        none = wide[~wide.index.isin(shown)]
        numbers[f"{prefix}wide"] = len(with_example)
        numbers[f"{prefix}none"] = len(none)
        numbers[f"{prefix}nonelist"] = ", ".join(sorted(none.index))
        numbers[f"{prefix}nonesmaller"] = int((none["tokens"] < none["tokens_dbt"]).sum())
        numbers[f"{prefix}nonelarger"] = int((none["tokens"] > none["tokens_dbt"]).sum())
        numbers[f"{prefix}withsmaller"] = int((with_example["tokens"] < with_example["tokens_dbt"]).sum())
        numbers[f"{prefix}withlarger"] = int((with_example["tokens"] > with_example["tokens_dbt"]).sum())


def iteration_table(numbers: dict, write) -> None:
    needed = ["artefacts_r2.csv", "per_rule_r2.csv", "kill_rate_r2.csv", "h3c_r2.json", "round2_facts.json"]
    if any(not (TABLES / n).exists() for n in needed):
        return
    art = pd.concat([pd.read_csv(TABLES / "artefacts.csv"), pd.read_csv(TABLES / "artefacts_r2.csv")])
    rules = pd.concat([pd.read_csv(TABLES / "per_rule.csv"), pd.read_csv(TABLES / "per_rule_r2.csv")])
    kills = pd.concat([pd.read_csv(TABLES / "kill_rate.csv"), pd.read_csv(TABLES / "kill_rate_r2.csv")])
    cat = rules[rules["tool"] == SECOND][["rule", "group", "headline"]]
    art = art.merge(cat, on="rule")
    facts = json.loads((TABLES / "round2_facts.json").read_text(encoding="utf-8"))
    scaling = pd.read_csv(TABLES / "scaling_raw.csv")
    memory = pd.read_csv(TABLES / "memory_raw.csv")
    largest = scaling["n_fac"].max()

    def cell(tool: str, what: str) -> str:
        a = art[(art["tool"] == tool) & art["level"].notna()]
        r = rules[rules["tool"] == tool]
        head = r[r["headline"]]
        row = a[a["headline"] & (a["group"] == "row")]
        wide = a[a["headline"] & (a["group"] != "row")]
        if what == "e0":
            return f"{int((a['level'] == 'E0').sum())} of {len(a)}"
        if what == "full":
            return f"{int((head['verdict'] == 'full').sum())} of {len(head)}"
        if what == "killed":
            k = kills[kills["tool"] == tool]
            return f"{int(k['killed'].sum())} of {int(k['mutants'].sum())}"
        if what == "false":
            return str(int(head["clean_fa"].sum() + head["near_fa"].sum() + head["fa_faulty"].sum()))
        if what == "keys":
            return f"{int(head['keys_ok'].sum())} of {int(head['keys_known'].sum())}"
        if what == "errors":
            return str(int(r["errors"].sum()))
        if what == "rowtok":
            return _med(row["tokens"])
        if what == "rowloc":
            return _med(row["loc"])
        if what == "widetok":
            return _med(wide["tokens"])
        if what == "wideloc":
            return _med(wide["loc"])
        if what == "ri37":
            return str(int(a.loc[a["rule"] == "RI-37", "tokens"].iloc[0]))
        if what == "ri19":
            return str(int(a.loc[a["rule"] == "RI-19", "tokens"].iloc[0]))
        if what == "total":
            return f"{int(a['tokens'].sum()):,}".replace(",", "\\,")
        if what == "time":
            t = scaling[(scaling["tool"] == tool) & (scaling["n_fac"] == largest)]["runtime_s"]
            return f"{t.median():.1f}"
        if what == "memory":
            m = memory[(memory["tool"] == tool) & (memory["n_fac"] == largest)]["tree_peak_mb"]
            return f"{m.iloc[0] / 1024:.1f}"
        raise KeyError(what)

    kinds = {tool: constructs(tool) for tool in (FIRST, SECOND)}
    h3c_first = json.loads((TABLES / "h3c.json").read_text(encoding="utf-8"))
    h3c_second = json.loads((TABLES / "h3c_r2.json").read_text(encoding="utf-8"))

    def ratio(rows: list[dict], version: str) -> str:
        base = next(r for r in rows if r["akad"].startswith("2.0"))
        new = next(r for r in rows if r["akad"].startswith(version))
        return f"{new['median_s'] / base['median_s']:.2f}"

    dash = "--"
    lines: list[tuple[str, str, str, str]] = [
        ("\\emph{Expressiveness}", "", "", ""),
        ("Rules declared without code (E0)", cell(FIRST, "e0"), cell(SECOND, "e0"), cell(BEST, "e0")),
        ("Row-level rules written as a row rule", dash, str(kinds[SECOND]["row rule"]), ""),
        ("\\quad as a business rule (pandas)", str(kinds[FIRST]["business rule"]), str(kinds[SECOND]["business rule"]), ""),
        ("\\quad as a lookup of a table into itself", str(kinds[FIRST]["self lookup"]), str(kinds[SECOND]["self lookup"]), ""),
        ("\\quad as a schema field", str(kinds[FIRST]["schema field"]), str(kinds[SECOND]["schema field"]), ""),
        ("\\emph{Detection}", "", "", ""),
        ("Headline rules detected in full", cell(FIRST, "full"), cell(SECOND, "full"), cell(BEST, "full")),
        ("Faulty batches detected", cell(FIRST, "killed"), cell(SECOND, "killed"), cell(BEST, "killed")),
        ("False alarms on headline rules", cell(FIRST, "false"), cell(SECOND, "false"), cell(BEST, "false")),
        ("Key counts equal to the oracle's", cell(FIRST, "keys"), cell(SECOND, "keys"), cell(BEST, "keys")),
        ("\\texttt{ERROR} results, all 46 rules", cell(FIRST, "errors"), cell(SECOND, "errors"), dash),
        ("\\emph{Size}", "", "", ""),
        ("Median tokens, 17 row-level headline rules", cell(FIRST, "rowtok"), cell(SECOND, "rowtok"), cell(BEST, "rowtok")),
        ("Median tokens, 18 C2--C5 headline rules", cell(FIRST, "widetok"), cell(SECOND, "widetok"), cell(BEST, "widetok")),
        ("Median lines, 17 row-level headline rules", cell(FIRST, "rowloc"), cell(SECOND, "rowloc"), cell(BEST, "rowloc")),
        ("Median lines, 18 C2--C5 headline rules", cell(FIRST, "wideloc"), cell(SECOND, "wideloc"), cell(BEST, "wideloc")),
        ("Tokens of RI-37", cell(FIRST, "ri37"), cell(SECOND, "ri37"), cell(BEST, "ri37")),
        ("Tokens of RI-19", cell(FIRST, "ri19"), cell(SECOND, "ri19"), cell(BEST, "ri19")),
        ("Tokens of all 46 rules", cell(FIRST, "total"), cell(SECOND, "total"), dash),
        ("\\emph{Runtime and tests}", "", "", ""),
        ("Seconds on the largest book", cell(FIRST, "time"), cell(SECOND, "time"), cell(BEST, "time")),
        ("Peak memory on the largest book (GB)", cell(FIRST, "memory"), cell(SECOND, "memory"), cell(BEST, "memory")),
        ("Row-level runtime against release 2.0.0", ratio(h3c_first, "2.1"), ratio(h3c_second, "2.2"), dash),
        ("Passing tests of the Akad test suite", str(facts["tests_first"]), str(facts["tests_second"]), dash),
    ]
    body = ["\\begin{tabular}{@{}lccc@{}}", "\\toprule",
            "Measure & Akad 2.1 (Akad-ext) & Akad 2.2 & dbt \\\\", "\\midrule"]
    for i, (label, first, second, best) in enumerate(lines):
        if label.startswith("\\emph") and i:
            body.append("\\addlinespace")
        body.append(f"{label} & {first} & {second} & {best} \\\\")
    body += ["\\bottomrule", "\\end{tabular}"]
    write("tab-iteration.tex", "\n".join(body))

    # numbers quoted in the text
    a2 = art[(art["tool"] == SECOND) & art["level"].notna()]
    a1 = art[(art["tool"] == FIRST) & art["level"].notna()]
    d = art[art["tool"] == BEST].set_index("rule")
    for prefix, a in (("itfirst", a1), ("itsecond", a2)):
        s = a.set_index("rule")
        for group, name in (("row", "row"), ("wide", "wide")):
            part = s[s["headline"] & ((s["group"] == "row") if group == "row" else (s["group"] != "row"))]
            both = part.join(d[["tokens", "loc"]], rsuffix="_dbt").dropna(subset=["tokens_dbt"])
            numbers[f"{prefix}{name}tok"] = _med(part["tokens"])
            numbers[f"{prefix}{name}loc"] = _med(part["loc"])
            numbers[f"{prefix}{name}smaller"] = int((both["tokens"] < both["tokens_dbt"]).sum())
            numbers[f"{prefix}{name}larger"] = int((both["tokens"] > both["tokens_dbt"]).sum())
            numbers[f"{prefix}{name}equal"] = int((both["tokens"] == both["tokens_dbt"]).sum())
            numbers[f"{prefix}{name}shorter"] = int((both["loc"] < both["loc_dbt"]).sum())
            numbers[f"{prefix}{name}rules"] = len(both)
        numbers[f"{prefix}ritre"] = int(s.loc["RI-37", "tokens"])
        numbers[f"{prefix}rinin"] = int(s.loc["RI-19", "tokens"])
        numbers[f"{prefix}total"] = f"{int(s['tokens'].sum()):,}".replace(",", "\\,")
    drow = d  # already carries group and headline from the merge above
    numbers["itdbtrowtok"] = _med(drow[drow["headline"] & (drow["group"] == "row")]["tokens"])
    numbers["itdbtwidetok"] = _med(drow[drow["headline"] & (drow["group"] != "row")]["tokens"])
    numbers["itdbtritre"] = int(d.loc["RI-37", "tokens"])
    numbers["itdbtrinin"] = int(d.loc["RI-19", "tokens"])
    for tool, prefix in ((FIRST, "itfirst"), (SECOND, "itsecond")):
        for label, key in (("self lookup", "self"), ("row rule", "rowrule"), ("business rule", "business")):
            numbers[f"{prefix}{key}"] = kinds[tool][label]
        t = scaling[scaling["tool"] == tool].groupby("n_fac")["runtime_s"].median()
        numbers[f"{prefix}time"] = f"{t.loc[largest]:.1f}"
        numbers[f"{prefix}timesmall"] = f"{t.iloc[0]:.1f}"
        numbers[f"{prefix}slope"] = f"{math.log(t.iloc[-1] / t.iloc[0]) / math.log(t.index[-1] / t.index[0]):.2f}"
        m = memory[(memory["tool"] == tool) & (memory["n_fac"] == largest)]["tree_peak_mb"]
        numbers[f"{prefix}gb"] = f"{m.iloc[0] / 1024:.1f}"
        numbers[f"{prefix}errors"] = cell(tool, "errors")
    numbers["itsecondratio"] = ratio(h3c_second, "2.2")
    base, new = (next(r for r in h3c_second if r["akad"].startswith(v)) for v in ("2.0", "2.2"))
    numbers["itsecondhthreebase"] = f"{base['median_s']:.3f}"
    numbers["itsecondhthreenew"] = f"{new['median_s']:.3f}"
    numbers["itsecondhthreeruns"] = new["runs"]
    numbers["itsecondsame"] = "identical" if base["results_sha256"] == new["results_sha256"] else "DIFFERENT"
    numbers["ittestsfirst"] = facts["tests_first"]
    numbers["ittestssecond"] = facts["tests_second"]
    numbers["ittestsnew"] = facts["tests_second"] - facts["tests_first"]
    # second rule set against the first, rule by rule
    both = a1.set_index("rule").join(a2.set_index("rule")[["tokens"]], rsuffix="_second")
    both = both[both["headline"]]
    for name, part in (("row", both[both["group"] == "row"]), ("wide", both[both["group"] != "row"])):
        numbers[f"it{name}down"] = int((part["tokens_second"] < part["tokens"]).sum())
        numbers[f"it{name}same"] = int((part["tokens_second"] == part["tokens"]).sum())
        numbers[f"it{name}up"] = int((part["tokens_second"] > part["tokens"]).sum())
    for key in ("lines_first", "lines_second", "test_lines_second"):
        numbers["it" + key.replace("_", "")] = f"{facts[key]:,}"
    numbers["itlinesnew"] = facts["lines_second"] - facts["lines_first"]
    examples_numbers(numbers, a1, a2, d)
    numbers["itcompat"] = facts["compat_identical"]
    numbers["itcompatbatches"] = facts["compat_batches"]
    Path(TABLES / "iteration_numbers.json").write_text(
        json.dumps({k: v for k, v in numbers.items() if k.startswith(("it", "ex"))}, indent=1, default=str), encoding="utf-8")
