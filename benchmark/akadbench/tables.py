"""LaTeX tables and figures for the report, from the CSV files in runs/tables.

    uv run python -m akadbench.tables        # writes ../report/generated/*.tex and ../report/figures/*.pdf

Nothing here computes a result: it only formats what measure.py, score.py and
scaling.py wrote. Numbers quoted in the text are written to
report/generated/numbers.tex as macros so the text cannot drift from the data.
"""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import yaml

from akadbench.harness import ROOT, RUNS

REPORT = ROOT.parent / "report"
OUT = REPORT / "generated"
FIG = REPORT / "figures"
TABLES = RUNS / "tables"

TOOLS = ["dbt", "gx", "pandera", "akad"]
BASELINES = ["dbt", "gx", "pandera"]
NAME = {"dbt": "dbt", "gx": "GX", "pandera": "Pandera", "akad": "Akad"}
SHORT = NAME
GROUP = {"C0": "row", "C1": "row", "C2": "set", "C3": "set", "C4": "multi", "C5": "multi"}
GROUP_NAME = {"row": "Row-level", "set": "Set-level", "multi": "Multi-month"}
CLASS_NAME = {"C0": "domain", "C1": "row", "C2": "aggregate", "C3": "cross-table", "C4": "temporal",
              "C5": "transition"}
LEVELS = ["E0", "E1", "E2", "E3"]

# Predicted E-levels, frozen in Project 1 (design section 7.6), headline rules only.
_ROW = [f"RI-{i:02d}" for i in (1, 4, 5, 6, 7, 8, 9, 10, 11, 12, 14, 16, 17, 18, 19, 20, 21)]
_SET_MULTI = ["RI-25", "RI-26", "RI-27", "RI-28", "RI-29", "RI-30", "RI-31", "RI-32", "RI-33", "RI-34", "RI-36",
              "RI-37", "RI-38", "RI-39", "RI-45", "RI-41", "RI-42", "RI-44"]
_PANDERA_E1 = {"RI-25", "RI-26", "RI-27", "RI-38", "RI-39"}


def predicted() -> dict[tuple[str, str], str]:
    out: dict[tuple[str, str], str] = {}
    for rule in _ROW:
        c0 = rule in ("RI-01", "RI-04")
        out["dbt", rule] = "E0"
        out["gx", rule] = "E1" if rule == "RI-19" else "E0"
        out["pandera", rule] = "E0" if c0 else "E1"
        out["akad", rule] = "E3" if rule == "RI-19" else "E0"
    for rule in _SET_MULTI:
        out["dbt", rule] = "E1"
        out["gx", rule] = "E1"
        out["pandera", rule] = "E1" if rule in _PANDERA_E1 else "E2"
        out["akad", rule] = "E3" if rule == "RI-37" else "E0"
    return out


def catalogue() -> pd.DataFrame:
    rules = yaml.safe_load((ROOT / "spec" / "rules.yaml").read_text(encoding="utf-8"))["rules"]
    out = pd.DataFrame([{"rule": r["id"], "cls": r["class"], "headline": r["headline"]} for r in rules])
    out["group"] = out["cls"].map(GROUP)
    return out


def write(name: str, text: str) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(text.rstrip() + "\n", encoding="utf-8")
    print("wrote", name)


def tabular(header: list[str], rows: list[list], spec: str, *, rules_after: set[int] | None = None) -> str:
    lines = [f"\\begin{{tabular}}{{{spec}}}", "\\toprule", " & ".join(header) + " \\\\", "\\midrule"]
    for i, row in enumerate(rows):
        lines.append(" & ".join(str(c) for c in row) + " \\\\")
        if rules_after and i in rules_after:
            lines.append("\\midrule")
    lines += ["\\bottomrule", "\\end{tabular}"]
    return "\n".join(lines)


def med(series: pd.Series) -> str:
    series = series.dropna()
    if series.empty:
        return "--"
    value = float(series.median())
    return f"{value:.0f}" if value == int(value) else f"{value:.1f}"


# ── RQ1 ────────────────────────────────────────────────────────────────────
def levels_tables(art: pd.DataFrame, numbers: dict) -> None:
    cat = catalogue()
    head = cat[cat["headline"]]
    level = {(r.tool, r.rule): r.level for r in art.itertuples() if isinstance(r.level, str)}
    pred = predicted()
    # per-rule matrix; a dagger marks a cell that differs from the prediction
    rows, breaks = [], set()
    for i, r in enumerate(head.itertuples()):
        cells = []
        for tool in TOOLS:
            got = level.get((tool, r.rule), "E3")
            mark = "$^{\\dagger}$" if pred.get((tool, r.rule)) != got else ""
            cells.append(f"{got}{mark}")
        rows.append([r.rule, f"{r.cls} {CLASS_NAME[r.cls]}", *cells])
        nxt = head.iloc[i + 1] if i + 1 < len(head) else None
        if nxt is not None and nxt["group"] != r.group:
            breaks.add(i)
    write("tab-levels.tex", tabular(["Rule", "Class", *[SHORT[t] for t in TOOLS]], rows, "@{}ll" + "c" * len(TOOLS) + "@{}",
                                    rules_after=breaks))
    # E0 counts by group, observed (predicted)
    rows = []
    for tool in TOOLS:
        cells = []
        for group in ("row", "set", "multi"):
            rules = head.loc[head["group"] == group, "rule"]
            obs = sum(level.get((tool, x), "E3") == "E0" for x in rules)
            exp = sum(pred[tool, x] == "E0" for x in rules)
            cells.append(f"{obs} ({exp})")
            numbers[f"ezero{tool.replace('_', '')}{group}"] = obs
        c25 = head.loc[head["group"] != "row", "rule"]
        no_new_code = sum(level.get((tool, x), "E3") in ("E0", "E1") for x in c25)
        exp = sum(pred[tool, x] in ("E0", "E1") for x in c25)
        agree = sum(pred[tool, x] == level.get((tool, x), "E3") for x in head["rule"])
        numbers[f"agree{tool.replace('_', '')}"] = agree
        rows.append([NAME[tool], *cells, f"{no_new_code} ({exp})", f"{agree} of {len(head)}"])
    write("tab-ezero.tex", tabular(
        ["Tool", "Row-level (17)", "Set-level (12)", "Multi-month (6)", "C2--C5 at E0 or E1 (18)", "Cells as predicted"],
        rows, "@{}lccccc@{}"))
    # level counts per tool (all headline)
    rows = []
    for tool in TOOLS:
        counts = [sum(level.get((tool, x), "E3") == lv for x in head["rule"]) for lv in LEVELS]
        rows.append([NAME[tool], *counts])
        for lv, c in zip(LEVELS, counts, strict=True):
            numbers[f"n{lv.lower()}{tool.replace('_', '')}"] = c
    write("tab-level-counts.tex", tabular(["Tool", *LEVELS], rows, "@{}lcccc@{}"))
    # cells that differ from the prediction
    rows = []
    for tool in TOOLS:
        diff = [(x, pred[tool, x], level.get((tool, x), "E3")) for x in head["rule"] if pred[tool, x] != level.get((tool, x), "E3")]
        by_change: dict[tuple[str, str], list[str]] = {}
        for rule, p, o in diff:
            by_change.setdefault((p, o), []).append(rule[3:])
        for (p, o), rules in sorted(by_change.items()):
            rows.append([NAME[tool], p, o, len(rules), "RI-" + ", ".join(rules)])
    write("tab-pred-diff.tex", tabular(["Tool", "Predicted", "Observed", "Rules", "Which"], rows,
                                       "@{}lccc>{\\raggedright\\arraybackslash}p{0.5\\textwidth}@{}"))


def size_tables(art: pd.DataFrame, numbers: dict) -> None:
    cat = catalogue()
    a = art.merge(cat, on="rule")
    a = a[a["headline"] & a["loc"].notna()]
    rows = []
    for tool in TOOLS:
        cells = []
        for group in ("row", "set", "multi"):
            g = a[(a["tool"] == tool) & (a["group"] == group)]
            cells += [len(g), med(g["loc"]), med(g["tokens"])]
        rows.append([NAME[tool], *cells])
    write("tab-size.tex", "\n".join([
        "\\begin{tabular}{@{}l ccc ccc ccc@{}}", "\\toprule",
        " & \\multicolumn{3}{c}{Row-level} & \\multicolumn{3}{c}{Set-level} & \\multicolumn{3}{c}{Multi-month} \\\\",
        "\\cmidrule(lr){2-4}\\cmidrule(lr){5-7}\\cmidrule(l){8-10}",
        "Tool & rules & lines & tokens & rules & lines & tokens & rules & lines & tokens \\\\", "\\midrule",
        *[" & ".join(str(c) for c in r) + " \\\\" for r in rows], "\\bottomrule", "\\end{tabular}"]))
    # the 18 headline C2-C5 rules, per rule: tokens and lines per tool
    c25 = a[a["group"] != "row"]
    wide_t = c25.pivot(index="rule", columns="tool", values="tokens")
    wide_l = c25.pivot(index="rule", columns="tool", values="loc")
    order = [r for r in cat["rule"] if r in wide_t.index]
    rows = []
    for rule in order:
        cells = []
        for tool in TOOLS:
            if tool in wide_t.columns and pd.notna(wide_t.loc[rule, tool]):
                cells.append(f"{int(wide_l.loc[rule, tool])} / {int(wide_t.loc[rule, tool])}")
            else:
                cells.append("--")
        rows.append([rule, cat.set_index("rule").loc[rule, "cls"], *cells])
    write("tab-size-rules.tex", tabular(["Rule", "Class", *[SHORT[t] for t in TOOLS]], rows,
                                        "@{}ll" + "c" * len(TOOLS) + "@{}"))
    # H3(b): Akad against each baseline on the C2-C5 headline rules it expresses in a contract
    rows = []
    if "akad" in wide_t.columns:
        for metric, wide in (("tokens", wide_t), ("lines", wide_l)):
            for tool in BASELINES:
                if tool not in wide.columns:
                    continue
                both = wide[["akad", tool]].dropna()
                wins = int((both["akad"] < both[tool]).sum())
                ties = int((both["akad"] == both[tool]).sum())
                losses = int((both["akad"] > both[tool]).sum())
                # Cliff's delta: share of (Akad rule, baseline rule) pairs in which Akad's is larger, minus the share in which it is smaller
                pairs = both["akad"].to_numpy()[:, None] - both[tool].to_numpy()[None, :]
                delta = f"{float((pairs > 0).mean() - (pairs < 0).mean()):+.2f}".replace("-", "$-$")
                rows.append([metric, NAME[tool], len(both), med(both["akad"]), med(both[tool]), wins, ties, losses, delta])
                key = f"{metric}{tool.replace('_', '')}"
                numbers[f"cliff{key}"] = delta
                numbers[f"win{key}"] = wins
                numbers[f"loss{key}"] = losses
                numbers[f"med{key}"] = med(both[tool])
                numbers[f"medakadvs{key}"] = med(both["akad"])
    write("tab-size-h3.tex", tabular(
        ["Measure", "Baseline", "Rules in both", "Akad median", "Baseline median", "Akad smaller", "Equal",
         "Akad larger", "Cliff's $\\delta$"], rows, "@{}llccccccc@{}", rules_after={len(rows) // 2 - 1} if rows else None))


# ── RQ2 ────────────────────────────────────────────────────────────────────
def detection_tables(per_rule: pd.DataFrame, kills: pd.DataFrame, numbers: dict) -> None:
    cat = catalogue()
    head = cat[cat["headline"]]
    p = per_rule[per_rule["headline"]].set_index(["tool", "rule"])
    rows, breaks = [], set()
    for i, r in enumerate(head.itertuples()):
        cells = []
        n_viol = None
        for tool in TOOLS:
            if (tool, r.rule) not in p.index:
                cells.append("")
                continue
            e = p.loc[(tool, r.rule)]
            n_viol = int(e["N"])
            if not e["implemented"]:
                cells.append("--")
                continue
            mark = ("$^{\\ast}$" if e["clean_fa"] else "") + ("$^{\\circ}$" if e["near_fa"] else "")
            cells.append(f"{int(e['hit'])}{mark}")
        rows.append([r.rule, r.cls, n_viol if n_viol is not None else "", *cells])
        nxt = head.iloc[i + 1] if i + 1 < len(head) else None
        if nxt is not None and nxt["group"] != r.group:
            breaks.add(i)
    write("tab-recall.tex", tabular(["Rule", "Class", "$N$", *[SHORT[t] for t in TOOLS]], rows,
                                    "@{}llc" + "c" * len(TOOLS) + "@{}", rules_after=breaks))
    # verdicts by group
    rows = []
    for tool in TOOLS:
        if tool not in per_rule["tool"].unique():
            continue
        for group in ("row", "set", "multi"):
            g = per_rule[(per_rule["tool"] == tool) & per_rule["headline"] & (per_rule["group"] == group)]
            counts = [int((g["verdict"] == v).sum()) for v in ("full", "partial", "none", "not implemented")]
            clean_full = int(g["clean_full"].sum())
            noisy = int((g["noisy"] | g["near_noisy"]).sum())
            rows.append([NAME[tool] if group == "row" else "", GROUP_NAME[group], len(g), *counts, noisy, clean_full])
            numbers[f"cleanfull{tool.replace('_', '')}{group}"] = clean_full
            numbers[f"full{tool.replace('_', '')}{group}"] = counts[0]
        g = per_rule[(per_rule["tool"] == tool) & per_rule["headline"]]
        numbers[f"cleanfull{tool.replace('_', '')}"] = int(g["clean_full"].sum())
        numbers[f"full{tool.replace('_', '')}"] = int((g["verdict"] == "full").sum())
        numbers[f"notimpl{tool.replace('_', '')}"] = int((g["verdict"] == "not implemented").sum())
    write("tab-verdicts.tex", tabular(
        ["Tool", "Group", "Rules", "Full", "Partial", "None", "Not written", "With false alarm", "Full, no false alarm"],
        rows, "@{}llccccccc@{}", rules_after={i for i in range(2, len(rows) - 1, 3)}))
    # kill rate per fault class
    k = kills.pivot(index="fc", columns="tool", values="killed")
    m = kills.pivot(index="fc", columns="tool", values="mutants")
    rows = []
    for fc in k.index:
        rows.append([fc, int(m.loc[fc].max()), *[f"{int(k.loc[fc, t])}" if t in k.columns and pd.notna(k.loc[fc, t]) else "--"
                                                  for t in TOOLS]])
    totals = [int(k[t].sum()) if t in k.columns else "--" for t in TOOLS]
    rows.append(["All", int(m.max(axis=1).sum()), *totals])
    for t, total in zip(TOOLS, totals, strict=True):
        numbers[f"killed{t.replace('_', '')}"] = total
    numbers["mutants"] = int(m.max(axis=1).sum())
    write("tab-kill.tex", tabular(["Fault class", "Mutants", *[SHORT[t] for t in TOOLS]], rows,
                                  "@{}lc" + "c" * len(TOOLS) + "@{}", rules_after={len(rows) - 2}))
    # false alarms
    rows = []
    for tool in TOOLS:
        g = per_rule[(per_rule["tool"] == tool) & per_rule["headline"] & per_rule["implemented"]]
        if g.empty:
            continue
        rows.append([NAME[tool], len(g), int(g["clean_checks"].sum()), int(g["clean_fa"].sum()), int(g["noisy"].sum()),
                     int(g["near_checks"].sum()), int(g["near_fa"].sum()), int(g["near_noisy"].sum()),
                     int(g["fa_faulty"].sum()), int(g["errors"].sum())])
        numbers[f"cleanfa{tool.replace('_', '')}"] = int(g["clean_fa"].sum())
        numbers[f"nearfa{tool.replace('_', '')}"] = int(g["near_fa"].sum())
        numbers[f"faultyfa{tool.replace('_', '')}"] = int(g["fa_faulty"].sum())
        numbers[f"errors{tool.replace('_', '')}"] = int(g["errors"].sum())
    write("tab-false-alarms.tex", "\n".join([
        "\\begin{tabular}{@{}lc ccc ccc cc@{}}", "\\toprule",
        " & & \\multicolumn{3}{c}{Clean batches} & \\multicolumn{3}{c}{Near-miss batches} & Faulty & \\\\",
        "\\cmidrule(lr){3-5}\\cmidrule(lr){6-8}",
        "Tool & Rules & checks & alarms & rules & checks & alarms & rules & extra alarms & Errors \\\\", "\\midrule",
        *[" & ".join(str(c) for c in r) + " \\\\" for r in rows], "\\bottomrule", "\\end{tabular}"]))
    # one-table summary of detection (the per-rule tables go to the appendix)
    rows = []
    for tool in TOOLS:
        g = per_rule[(per_rule["tool"] == tool) & per_rule["headline"] & per_rule["implemented"]]
        if g.empty:
            continue
        key = tool.replace("_", "")
        numbers[f"keysok{key}"] = int(g["keys_ok"].sum())
        numbers[f"keysknown{key}"] = int(g["keys_known"].sum())
        rows.append([NAME[tool],
                     f"{int((g['verdict'] == 'full').sum())} of {len(g)}",
                     f"{numbers[f'killed{key}']} of {numbers['mutants']}",
                     f"{int(g['clean_fa'].sum())} of {int(g['clean_checks'].sum())}",
                     f"{int(g['near_fa'].sum())} of {int(g['near_checks'].sum())}",
                     int(g["fa_faulty"].sum()), int(g["errors"].sum()),
                     f"{int(g['keys_ok'].sum())} of {int(g['keys_known'].sum())}"])
    write("tab-detect-summary.tex", "\n".join([
        "\\begin{tabular}{@{}lccccccc@{}}", "\\toprule",
        " & Rules detected & Mutants & \\multicolumn{2}{c}{Alarms on valid data} & Extra alarms & & Key counts \\\\",
        "\\cmidrule(lr){4-5}",
        "Tool & in full & killed & clean & near-miss & on faulty data & Errors & equal to oracle \\\\", "\\midrule",
        *[" & ".join(str(c) for c in r) + " \\\\" for r in rows], "\\bottomrule", "\\end{tabular}"]))


def scaling_table(numbers: dict) -> None:
    import math

    raw = pd.read_csv(TABLES / "scaling_raw.csv")
    sizes = sorted(raw["n_fac"].unique())
    med = raw.groupby(["tool", "n_fac"])["runtime_s"].median().unstack()
    # peak memory of the whole process tree, from the separate memory pass (largest book)
    memory = {}
    if (TABLES / "memory_raw.csv").exists():
        mem = pd.read_csv(TABLES / "memory_raw.csv")
        mem = mem[mem["n_fac"] == mem["n_fac"].max()]
        memory = {r.tool: r.tree_peak_mb / 1024 for r in mem.itertuples() if pd.notna(r.tree_peak_mb)}
    rows = []
    for tool in TOOLS:
        if tool not in med.index:
            continue
        times = [med.loc[tool, n] for n in sizes]
        key = tool.replace("_", "")
        complete = all(pd.notna(t) for t in times)
        slope = f"{math.log(times[-1] / times[0]) / math.log(sizes[-1] / sizes[0]):.2f}" if complete else "--"
        peak = f"{memory[tool]:.1f}" if tool in memory else "--"
        rows.append([NAME[tool], *["--" if pd.isna(t) else f"{t:.1f}" if t < 100 else f"{t:.0f}" for t in times],
                     slope, peak])
        if complete:
            numbers[f"slope{key}"] = slope
            # growth between the two largest books only, where the fixed cost weighs least
            numbers[f"slopelast{key}"] = f"{math.log(times[-1] / times[-2]) / math.log(sizes[-1] / sizes[-2]):.2f}"
        if tool in memory:
            numbers[f"peakgb{key}"] = peak
        for n, t in zip(sizes, times, strict=True):
            if pd.notna(t):
                numbers[f"time{key}{n // 1000}k"] = f"{t:.1f}"
    # spread of the timed runs: the widest (max - min) / median over all tools and sizes, in percent
    grouped = raw.groupby(["tool", "n_fac"])["runtime_s"]
    spread = ((grouped.max() - grouped.min()) / grouped.median() * 100).dropna()
    numbers["scalespreadmax"] = f"{spread.max():.0f}"
    numbers["scalespreadmedian"] = f"{spread.median():.0f}"
    rows_per = raw.drop_duplicates("n_fac").set_index("n_fac")["snapshot_rows"]
    header = ["Tool", *[f"{n // 1000}k" for n in sizes], "Slope", "Peak GB"]
    second = ["snapshot rows", *[f"{rows_per[n] / 1e6:.2f}M" for n in sizes], "", ""]
    body = tabular(header, [second, *rows], "@{}l" + "r" * len(sizes) + "rr@{}", rules_after={0})
    write("tab-scaling.tex", body)


def numbers_file(numbers: dict) -> None:
    lines = ["% Generated by akadbench.tables: every number quoted in the text comes from here.",
             r"\makeatletter", r"\providecommand{\res}[1]{\csname res@#1\endcsname}"]
    for key, value in sorted(numbers.items()):
        lines.append(rf"\expandafter\def\csname res@{key}\endcsname{{{value}}}")
    lines.append(r"\makeatother")
    write("numbers.tex", "\n".join(lines))


def main() -> int:
    numbers: dict[str, object] = {}
    art = pd.read_csv(TABLES / "artefacts.csv")
    levels_tables(art, numbers)
    size_tables(art, numbers)
    if (TABLES / "per_rule.csv").exists():
        detection_tables(pd.read_csv(TABLES / "per_rule.csv"), pd.read_csv(TABLES / "kill_rate.csv"), numbers)
    if (TABLES / "scaling_raw.csv").exists():
        scaling_table(numbers)
    from akadbench.akadfacts import akad_facts

    akad_facts(numbers)
    if (TABLES / "catalogue_classes.csv").exists():
        from akadbench.catalogue import catalogue_numbers

        catalogue_numbers(numbers)
    from akadbench.session_tables import session_tables

    session_tables(numbers)                      # authoring experiment and like-for-like timing
    (TABLES / "numbers.json").write_text(json.dumps(numbers, indent=1, default=str), encoding="utf-8")
    numbers_file(numbers)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
