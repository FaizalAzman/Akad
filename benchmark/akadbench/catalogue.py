"""The rule classifier and the consistency checks on the rule catalogue.

    uv run python -m akadbench.catalogue          # every check, writes runs/tables/catalogue_*.csv

The class of a rule is meant to follow from its form and not from judgement. `classify` therefore
reads only the catalogue record and the schema, applies the ordered tests T1 to T5 of the decision
procedure, and returns the class. It never uses the declared class.

  A1 schema          every column, table, value and key named in a rule exists in the schema
  A2 class           the computed class equals the declared class
  A4 executability   the oracle finds nothing on clean and near-miss batches, and some faulty batch
                     violates every headline rule
  A5 non-vacuity     the condition of every rule is true on some rows of the clean batches
  A6 trace           every clause belongs to the document that the rule names; only INFERRED rules have none
  A7 redundancy      rules that are violated by exactly the same faulty batches (reported, not a failure)
  A8 determinism     the classifier and the oracle give the same result twice, in two processes
  A9 sensitivity     classes under other choices of the procedure and of the schema

A3 (lexicon) compares a rule with the quoted text of its clause. The records hold no quotations, so
it cannot be run.
"""
from __future__ import annotations

import hashlib
import json
import re
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pandas as pd
import yaml

from akadbench import oracle
from akadbench.batchio import read as load_batch
from akadbench.harness import ROOT

SPEC = ROOT / "spec"
BATCHES = ROOT / "runs" / "batches"
TABLES = ROOT / "runs" / "tables"
STATE = {"impaired_flag", "ccris_rr_flag"}                      # columns whose monthly change a clause governs
ALL_STATE = STATE | {"stage", "rr_flag", "moratorium_flag", "poci_flag", "status"}
DOCUMENTS = {"FR22": "bnm2022financialreporting", "CIP15": "bnm2015classification", "CR19": "bnm2019creditrisk",
             "CR24": "skrine2024creditrisk", "MFRS9": "ifrs2014ifrs9"}


def read(name: str) -> dict:
    return yaml.safe_load((SPEC / name).read_text(encoding="utf-8"))


RULES = {r["id"]: r for r in read("rules.yaml")["rules"]}
SCHEMA = read("schema.yaml")["tables"]
# `gl` and `movement` are long tables: one row per account or per line. Naming two of these items reads two rows.
ITEMS = {t: {str(v) for c in ("account", "line") for v in SCHEMA[t]["columns"].get(c, {}).get("values", [])} for t in SCHEMA}


# ── features of a rule, read from its text ─────────────────────────────────
def words(rule: dict) -> set[str]:
    """Identifiers of the formal part; explanations in brackets do not count."""
    return set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", rule["rule"].replace("ECL_Sk", "ECL_S1 ECL_S2 ECL_S3")))


def tables(rule: dict) -> list[str]:
    return [rule["table"], *rule.get("other_tables", [])]


def columns(rule: dict) -> set[tuple[str, str]]:
    """(table, column) pairs a rule reads, without keys, months and the override flag."""
    found = set()
    for table in tables(rule):
        for column in SCHEMA[table]["columns"]:
            skip = column in {"facility_id", "event_id", "period", rule.get("soft")}
            if column in words(rule) and not skip and not (table != rule["table"] and column in SCHEMA[rule["table"]]["columns"]):
                found.add((table, column))
    return found


def features(rule: dict, state: set[str] = STATE, split: bool = False) -> dict:
    text, cols = rule["rule"], columns(rule)
    names = {c for _, c in cols}
    run = re.findall(r"RUN\(([^)]*)\)", text) + (re.findall(r"(\w+) is true for at most", text) if "consecutive months" in text else [])
    in_run = {w for part in run for w in re.findall(r"\w+", part)}
    earlier = set(re.findall(r"(\w+) at t-1", text))
    used = {place(t, c) for t, c in cols} if split else set(tables(rule))
    items = sum(1 for t in tables(rule) for w in words(rule) if w in ITEMS[t])
    return {
        "T1": bool(state & names & (earlier | in_run)),
        "T2": bool(run or earlier or re.search(r"\bmonth t-1\b", text)),
        "T3": len(used) >= 2 or len(tables(rule)) >= 2,
        "T4": bool(re.search(r"\bsum\b|\bcount\b|\bmin\b|\bmax\b|\boldest\b|\bNo two\b", text)) or items >= 2,
        "T5": len(names) >= 2,
    }


def place(table: str, column: str) -> str:
    """Table of a column when the wide snapshot is split into facility, monthly balance and monthly status."""
    if table != "snapshot":
        return table
    if column in SCHEMA["facility"]["columns"]:
        return "facility"
    return "balance" if SCHEMA["snapshot"]["columns"][column].get("money") else "status"


def classify(rule: dict, order: tuple[str, ...] = ("T1", "T2", "T3", "T4", "T5"), **options) -> str:
    """The first test that answers yes gives the class."""
    found = features(rule, **options)
    names = {"T1": "C5", "T2": "C4", "T3": "C3", "T4": "C2", "T5": "C1"}
    return next((names[t] for t in order if found[t]), "C0")


# ── the checks ─────────────────────────────────────────────────────────────
def schema_problems(rule: dict) -> list[str]:
    known = {c for t in SCHEMA.values() for c in t["columns"]} | set(SCHEMA) | {i for s in ITEMS.values() for i in s}
    unquoted = {**rule, "rule": re.sub(r"'[^']*'", "", rule["rule"])}
    out = [f"unknown name {w}" for w in words(unquoted) if "_" in w and w not in known]
    home = SCHEMA[rule["table"]]["columns"]
    out += [f"key {k} not in {rule['table']}" for k in rule["key"] if k not in home]
    if rule.get("soft") and rule["soft"] not in home:
        out.append(f"override {rule['soft']} not in {rule['table']}")
    # quoted values belong to the domain of a column that the rule reads
    domain = {str(v) for t in tables(rule) for c in SCHEMA[t]["columns"] for v in SCHEMA[t]["columns"][c].get("values", [])}
    if "facility" not in tables(rule):                         # snapshot repeats these columns; their domains are given there
        domain |= {str(v) for c in SCHEMA["facility"]["columns"].values() for v in c.get("values", [])}
    lines = ITEMS["movement"] if "movement" in tables(rule) else set()
    out += [f"unknown value {v}" for v in re.findall(r"'([^']+)'", rule["rule"]) if v not in domain | lines]
    return out


def trace_problems(rule: dict) -> list[str]:
    if rule["status"] == "INFERRED":
        return ["INFERRED rule with a clause"] if rule["clauses"] else []
    if not rule["clauses"]:
        return ["no clause"]
    return [f"{c} is recorded under {rule['doc']}" for c in rule["clauses"] if DOCUMENTS[c.split("-")[0]] != rule["doc"]]


def condition_rows(b: dict[str, pd.DataFrame]) -> dict[str, int]:
    """For each rule with a condition: how many rows (or events) satisfy the condition."""
    s, e = b["snapshot"].copy(), b["restructuring"]
    yes = oracle.true
    s["month"] = s["period"].dt.to_period("M")
    before = s.assign(month=s["month"] + 1).set_index(["facility_id", "month"])
    before = before[~before.index.duplicated()].reindex(pd.MultiIndex.from_frame(s[["facility_id", "month"]]))
    was = {c: yes(before[c]).to_numpy() for c in ("impaired_flag", "ccris_rr_flag")}
    has_before = before["stage"].notna().to_numpy()
    in_month = pd.MultiIndex.from_arrays([e["facility_id"], e["event_date"].dt.to_period("M")])
    event_now = pd.MultiIndex.from_frame(s[["facility_id", "month"]]).isin(in_month)
    paused = s["facility_id"].isin(e.loc[e["moratorium_start"].notna(), "facility_id"])
    restructured = e["kind"].eq("restructure")
    late = s["month"] >= pd.Period("2024-12", "M")
    rows = {
        "RI-05": s["dpd"] > 90, "RI-06": s["months_in_arrears"] > 3, "RI-07": s["product"].eq("revolving") & (s["overlimit_days"] > 90),
        "RI-08": yes(s["weakness_flag"]), "RI-09": (s["repay_interval_months"] >= 3) & (s["dpd"] > 0), "RI-10": ~yes(s["poci_flag"]),
        "RI-11": (s["dpd"] > 30) & ~yes(s["sicr_override_flag"]), "RI-12": (s["dpd"] > 90) & ~yes(s["default_override_flag"]),
        "RI-13": yes(s["ccris_rr_flag"]) & ~yes(s["akpk_flag"]), "RI-14": s["stage"].notna(),
        "RI-15": yes(s["individually_assessed"]) & s["individual_allowance"].eq(0),
        "RI-16": restructured, "RI-17": restructured, "RI-18": restructured, "RI-19": e["moratorium_end"].notna(),
        "RI-20": e["grade_after"] < e["grade_before"], "RI-22": b["facility"]["contract_type"].eq("murabahah"), "RI-23": s["stage"].eq(3),
        "RI-33": yes(s["rr_flag"]), "RI-34": (s["stage"] >= 2) & event_now, "RI-36": ~paused, "RI-37": paused,
        "RI-38": s["status"].eq("active") & (s["outstanding_balance"] > 0), "RI-39": s["month"] > s["month"].min(), "RI-40": has_before,
        "RI-41": was["impaired_flag"] & event_now, "RI-42": was["impaired_flag"] & ~yes(s["impaired_flag"]) & yes(s["rr_flag"]),
        "RI-43": was["ccris_rr_flag"] & ~yes(s["ccris_rr_flag"]),
        "RI-44": was["ccris_rr_flag"] & ~yes(s["ccris_rr_flag"]) & s["segment"].eq("retail") & late,
        "RI-45": yes(s["moratorium_flag"]), "RI-46": has_before,
    }
    return {rule: int(mask.sum()) for rule, mask in rows.items()}


def clean_batch(name: str) -> dict:
    """What the oracle finds on one batch without a fault, and on how many rows each condition is true."""
    b = load_batch(BATCHES / name)
    found = {rule: keys.astype(str).to_csv(index=False) for rule, keys in oracle.check(b).items()}
    return {"batch": name, "violated": [r for r, n in oracle.violated(b).items() if n],
            "hash": hashlib.sha256(json.dumps(found, sort_keys=True).encode()).hexdigest(), "rows": condition_rows(b)}


def variants() -> pd.DataFrame:
    swapped = ("T1", "T2", "T4", "T3", "T5")
    out = pd.DataFrame({"rule": list(RULES), "declared": [r["class"] for r in RULES.values()],
                        "headline": [r["headline"] for r in RULES.values()], "computed": [classify(r) for r in RULES.values()],
                        "aggregate_first": [classify(r, swapped) for r in RULES.values()],
                        "seven_states": [classify(r, state=ALL_STATE) for r in RULES.values()],
                        "split_snapshot": [classify(r, split=True) for r in RULES.values()]})
    out["tags"] = [" ".join(t for t, yes in features(r).items() if yes) for r in RULES.values()]
    return out


def catalogue_numbers(numbers: dict) -> None:
    """Number macros of the report, from the files that `main` wrote."""
    classes, found = pd.read_csv(TABLES / "catalogue_classes.csv"), pd.read_csv(TABLES / "catalogue_findings.csv")
    rows = pd.read_csv(TABLES / "catalogue_conditions.csv", index_col="batch")
    clean = rows[rows.index.str.startswith("clean")]
    row_group = lambda column: column.isin(["C0", "C1"])  # noqa: E731
    numbers["catrules"] = len(classes)
    numbers["catsame"] = int(classes["declared"].eq(classes["computed"]).sum())
    for name, key in (("aggregate_first", "swap"), ("seven_states", "states"), ("split_snapshot", "split")):
        moved = classes[classes[name].ne(classes["computed"])]
        numbers[f"cat{key}"] = len(moved)
        numbers[f"cat{key}list"] = ", ".join(moved["rule"])
        numbers[f"cat{key}head"] = int(moved["headline"].sum())
        numbers[f"cat{key}headlist"] = ", ".join(moved.loc[moved["headline"], "rule"])
    head = classes[classes["headline"]]
    numbers["catrowbefore"], numbers["catrowsplit"] = int(row_group(head["computed"]).sum()), int(row_group(head["split_snapshot"]).sum())
    thinnest = clean.sum().idxmin()
    numbers["catthinrule"], numbers["catthinrows"] = thinnest, int(clean[thinnest].sum())
    numbers["catthinbatches"], numbers["catcleanbatches"] = int(clean[thinnest].gt(0).sum()), len(clean)
    numbers["catnextrows"] = int(clean.sum().drop(thinnest).min())
    trace, same = found[found["check"].eq("A6")], found[found["check"].eq("A7")]
    numbers["cattrace"], numbers["catgroups"] = len(trace), len(same)
    numbers["catgrouped"] = int(same["where"].str.split().str.len().sum())


def main() -> int:
    metas = {p.name: json.loads((p / "meta.json").read_text(encoding="utf-8")) for p in sorted(BATCHES.iterdir()) if (p / "meta.json").exists()}
    quiet = [n for n, m in metas.items() if m["kind"] in ("clean", "near_miss")]
    faulty = {n: set(m["violated"]) for n, m in metas.items() if n not in quiet}
    classes = variants()
    with ProcessPoolExecutor(4) as pool:
        first = list(pool.map(clean_batch, quiet))
        second = list(pool.map(clean_batch, quiet[:4]))
    group = {"C0": "row", "C1": "row", "C2": "set", "C3": "set", "C4": "multi", "C5": "multi"}
    caught = {r: frozenset(n for n, v in faulty.items() if r in v) for r in RULES}
    rows = pd.DataFrame([{"batch": f["batch"], **f["rows"]} for f in first]).set_index("batch")
    clean = rows[[metas[n]["kind"] == "clean" for n in rows.index]]
    problems = {
        "A1": {r: p for r, rule in RULES.items() if (p := schema_problems(rule))},
        "A2": {r.rule: f"declared {r.declared}, computed {r.computed}" for r in classes.itertuples() if r.declared != r.computed},
        "A4": {**{f["batch"]: f["violated"] for f in first if f["violated"]},
               **{r: "violated by no faulty batch" for r, v in caught.items() if RULES[r]["headline"] and not v}},
        "A5": {r: "condition never true on a clean batch" for r in clean.columns if clean[r].sum() == 0},
        "A6": {r: p for r, rule in RULES.items() if (p := trace_problems(rule))},
        "A7": {" ".join(same): f"violated by the same {len(batches)} batches" for batches in dict.fromkeys(caught.values())
               if batches and len(same := [r for r in RULES if caught[r] == batches]) > 1},
        "A8": {a["batch"]: "different result" for a, b in zip(first, second) if a["hash"] != b["hash"]}
        | ({} if classes.equals(variants()) else {"classifier": "different result"}),
    }
    for name, found in problems.items():
        print(f"{name}: {len(found)} finding(s)")
        for where, what in found.items():
            print("   ", where, "|", what)
    print("rows on which the condition is true, all clean batches together; the smallest ten")
    print(clean.sum().sort_values().head(10).to_string())
    print("A5 rules with a condition that is false on the whole of some clean batch:",
          ", ".join(f"{r} ({int((clean[r] == 0).sum())} of {len(clean)})" for r in clean.columns if (clean[r] == 0).any()))
    for name in ("aggregate_first", "seven_states", "split_snapshot"):
        moved = classes[classes[name].ne(classes["computed"])]
        regrouped = moved[moved[name].map(group).ne(moved["computed"].map(group))]
        print(f"A9 {name}: {len(moved)} of {len(classes)} change class ({int(moved['headline'].sum())} headline), "
              f"{len(regrouped)} change group ({int(regrouped['headline'].sum())} headline):",
              ", ".join(f"{r.rule} {r.computed}->{getattr(r, name)}" for r in moved.itertuples()))
    classes.to_csv(TABLES / "catalogue_classes.csv", index=False)
    rows.reset_index().to_csv(TABLES / "catalogue_conditions.csv", index=False)
    pd.DataFrame([{"check": k, "where": w, "finding": str(v)} for k, f in problems.items() for w, v in f.items()],
                 columns=["check", "where", "finding"]).to_csv(TABLES / "catalogue_findings.csv", index=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
