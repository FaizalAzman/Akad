"""LaTeX tables and numbers of the authoring experiment and of the like-for-like timing.

    uv run python -m akadbench.session_tables     # called by akadbench.tables as well

Reads what `authoring score`, `authoring audit` and `fairtime` wrote to runs/tables. Nothing
here computes a result: it counts and formats. The cause of each wrong draft rule is the one
judgement in this file's input; it is kept in sessions/causes.csv, one line per wrong rule.
"""
from __future__ import annotations

import pandas as pd
import yaml

from akadbench.harness import ROOT
from akadbench.tables import LEVELS, NAME, TABLES, TOOLS, med, tabular, write

PACKS = ["main", "plain", "small", "smallplain"]
PACK_NAME = {"main": "Larger model, with note", "plain": "Larger model, no note",
             "small": "Smaller model, with note", "smallplain": "Smaller model, no note"}
CAUSES = ROOT / "sessions" / "causes.csv"


# What each held-out rule asks, in a few words (the full text is in heldout/spec/rules.yaml).
SHORT = {
    "RI-51": "settlement is not before inception",
    "RI-52": "interest-only period does not end before settlement",
    "RI-53": "date of the legal status is not in the future",
    "RI-54": "default date is missing only if not in default",
    "RI-55": "fully off-balance instrument is not a traditional securitisation",
    "RI-56": "performing status can be missing only if derecognised",
    "RI-57": "nobody is both creditor and debtor of one instrument",
    "RI-58": "next rate reset is not after maturity",
    "RI-59": "instrument in default is reported as non-performing",
    "RI-60": "securitised instrument has an originator",
    "RI-61": "off-balance amount and provision are both given or both missing",
    "RI-62": "off-balance provision is not above the off-balance amount",
    "RI-63": "accrued interest is given if the rate is (three countries)",
    "RI-64": "every accounting row has a financial row",
    "RI-65": "ultimate parent exists in the counterparty table",
    "RI-66": "protection provider exists in the counterparty table",
    "RI-67": "changed default status has a later status date",
    "RI-68": "legal status and its date change together",
    "RI-69": "date of the protection value does not go back",
    "RI-70": "changed project-finance flag has a new forbearance date",
    "RI-71": "changed repayment rights have a new forbearance date",
    "RI-72": "original protection value keeps its date",
    "RI-73": "protection type changes only between real-estate types",
}


def load() -> pd.DataFrame:
    data = pd.read_csv(TABLES / "sessions.csv")
    data["wrong"] = ~data["right"]
    return data


def three(values: list) -> str:
    """The values of the repetitions, in the order of the sessions; -- for a session without a final version."""
    return ", ".join("--" if v is None else str(v) for v in values)


def listed(values: list) -> str:
    """The same for a sentence: one number if the sessions agree, otherwise "a, b and c"."""
    texts = [str(v) for v in values]
    return texts[0] if len(set(texts)) == 1 else ", ".join(texts[:-1]) + " and " + texts[-1]


def wrong_counts(data: pd.DataFrame, stage: str) -> pd.Series:
    return data[data["stage"].eq(stage)].groupby(["pack", "tool", "k"])["wrong"].sum()


def gate_runs(sessions: pd.DataFrame) -> dict[tuple[str, str], list[int]]:
    audit = pd.read_csv(TABLES / "session_audit.csv").set_index("session")
    out: dict[tuple[str, str], list[int]] = {}
    for r in sessions.drop_duplicates("session").sort_values(["pack", "tool", "k"]).itertuples():
        out.setdefault((r.pack, r.tool), []).append(int(audit.loc[r.session, "gate_runs"]))
    return out


# ── Part A: the 35 headline rules, four conditions ─────────────────────────
def drafts_table(data: pd.DataFrame, numbers: dict) -> None:
    part = data[data["pack"].isin(PACKS)]
    drafts, finals = wrong_counts(part, "draft"), wrong_counts(part, "final")
    for stage, counts, name in (("draft", drafts, "tab-drafts.tex"), ("final", finals, "tab-finals.tex")):
        rows = []
        for pack in PACKS:
            cells = []
            for tool in TOOLS:
                got = [int(v) for (p, t, _), v in counts.items() if p == pack and t == tool]
                ks = [k for (p, t, k) in drafts.index if p == pack and t == tool]
                cells.append(three([int(counts[(pack, tool, k)]) if (pack, tool, k) in counts.index else None for k in ks])
                             if ks else "--")
                numbers[f"{stage}wrong{pack}{tool}"] = sum(got)
                numbers[f"{stage}max{pack}{tool}"] = max(got, default=0)
            rows.append([PACK_NAME[pack], *cells])
            numbers[f"{stage}wrong{pack}"] = int(counts[pack].sum()) if pack in counts.index.get_level_values(0) else 0
        write(name, tabular(["Input to the author", *[NAME[t] for t in TOOLS]], rows, "@{}lcccc@{}"))
        for tool in TOOLS:
            numbers[f"{stage}wrong{tool}"] = int(sum(v for (_, t, _), v in counts.items() if t == tool))
        numbers[f"{stage}wrongall"] = int(counts.sum())
        numbers[f"{stage}clean"] = int((counts == 0).sum())
    numbers["partasessions"] = part["session"].nunique()
    numbers["nofinal"] = len(drafts) - len(finals)
    numbers["finalcount"] = len(finals)
    late = part[part["stage"].eq("final") & part["wrong"]]
    numbers["finalwrongsessions"] = late["session"].nunique()
    numbers["partarules"] = len(part[part["stage"].eq("draft")])


def errors_table(data: pd.DataFrame, numbers: dict) -> None:
    """Which kind of mistake the wrong drafts contain, and in which tool."""
    if not CAUSES.exists():
        return
    causes = pd.read_csv(CAUSES)
    wrong = data[data["pack"].isin(PACKS) & data["stage"].eq("draft") & data["wrong"]]
    joined = wrong.merge(causes, on=["session", "rule"], how="outer", indicator=True)
    missing = joined[joined["_merge"].ne("both")]
    if len(missing):
        raise SystemExit("sessions/causes.csv does not match the wrong drafts:\n"
                         + missing[["session", "rule", "_merge"]].to_string(index=False))
    order = joined.groupby("cause").size().sort_values(ascending=False).index
    rows = []
    for cause in order:
        g = joined[joined["cause"].eq(cause)]
        rows.append([cause, *[int((g["tool"] == t).sum()) for t in TOOLS], len(g),
                     ", ".join(sorted(g["rule"].unique())).replace("RI-", "")])
    rows.append(["All", *[int((joined["tool"] == t).sum()) for t in TOOLS], len(joined), ""])
    write("tab-draft-errors.tex", tabular(["Cause", *[NAME[t] for t in TOOLS], "All", "Rules (RI-)"], rows,
                                          "@{}>{\\raggedright\\arraybackslash}p{0.33\\textwidth}rrrrr"
                                          ">{\\raggedright\\arraybackslash}p{0.2\\textwidth}@{}",
                                          rules_after={len(rows) - 2}))
    numbers["draftmissonly"] = int((joined["misses"].gt(0) & joined["false_alarms"].eq(0)).sum())
    numbers["draftfalseonly"] = int((joined["misses"].eq(0) & joined["false_alarms"].gt(0)).sum())
    numbers["draftboth"] = int((joined["misses"].gt(0) & joined["false_alarms"].gt(0)).sum())
    only = joined["batch_false_alarms"].eq(0) & joined["batch_misses"].eq(0)      # wrong on a worked example, right on every batch
    rounding = joined["cause"].str.contains("(S7)", regex=False)
    numbers["draftexonly"], numbers["draftround"] = int(only.sum()), int(rounding.sum())
    numbers["draftroundexonly"] = int((only & rounding).sum())
    numbers["draftroundakad"] = int((rounding & joined["tool"].eq("akad")).sum())
    with_note = wrong_counts(data[data["pack"].isin(["main", "small"])], "draft")
    numbers["draftnoteok"], numbers["draftnoteall"] = int((with_note <= 3).sum()), len(with_note)       # expectation A1


def repeat_size_table(data: pd.DataFrame, numbers: dict) -> None:
    """Median size of the 18 rules beyond one row: the measured rule sets against three fresh ones."""
    stored = pd.read_csv(TABLES / "artefacts.csv")
    fresh = data[data["pack"].eq("main") & data["stage"].eq("final") & data["group"].ne("row")]
    rules = sorted(fresh["rule"].unique())
    rows = []
    for tool in TOOLS:
        old = stored[stored["tool"].eq(tool) & stored["rule"].isin(rules)]
        new = [fresh[fresh["tool"].eq(tool) & fresh["k"].eq(k)] for k in sorted(fresh["k"].unique())]
        rows.append([NAME[tool], med(old["tokens"]), three([med(s["tokens"]) for s in new]), med(old["loc"]),
                     three([med(s["loc"]) for s in new])])
        numbers[f"repeattok{tool}"] = listed([med(s["tokens"]) for s in new])
        numbers[f"repeatloc{tool}"] = listed([med(s["loc"]) for s in new])
    write("tab-size-repeat.tex", "\n".join([
        "\\begin{tabular}{@{}lcccc@{}}", "\\toprule",
        " & \\multicolumn{2}{c}{Median tokens per rule} & \\multicolumn{2}{c}{Median lines per rule} \\\\",
        "\\cmidrule(lr){2-3}\\cmidrule(l){4-5}",
        "Tool & main rule set & three new ones & main rule set & three new ones \\\\", "\\midrule",
        *[" & ".join(str(c) for c in r) + " \\\\" for r in rows], "\\bottomrule", "\\end{tabular}"]))


def pair_numbers(data: pd.DataFrame, numbers: dict) -> None:
    """Akad against dbt, session k against session k: on how many rules beyond one row is Akad smaller or larger?"""
    for pack, key in (("main", "repeat"), ("heldout", "held")):
        part = data[data["pack"].eq(pack) & data["stage"].eq("final") & data["group"].ne("row")].set_index(["tool", "k", "rule"])
        for column, short in (("tokens", "tok"), ("loc", "loc")):
            gaps = [part.loc[("akad", k), column] - part.loc[("dbt", k), column] for k in sorted(set(part.index.get_level_values("k")))]
            numbers[f"{key}{short}smaller"] = listed([int((g < 0).sum()) for g in gaps])
            numbers[f"{key}{short}larger"] = listed([int((g > 0).sum()) for g in gaps])


def level_range(data: pd.DataFrame, numbers: dict) -> None:
    """Rules at E0 over the twelve part A sessions of each tool: do the levels depend on the session?"""
    part = data[data["pack"].isin(PACKS) & data["stage"].eq("draft") & data["level"].eq("E0")]
    for tool in TOOLS:
        g = part[part["tool"].eq(tool)]
        counts = g.groupby("session").size()
        low, high = int(counts.min()), int(counts.max())
        numbers[f"partaezero{tool}"] = str(low) if low == high else f"{low} or {high}" if high == low + 1 else f"{low} to {high}"
        numbers[f"partaezerobeyond{tool}"] = int(g[g["group"].ne("row")].groupby("session").size().max()) if g["group"].ne("row").any() else 0


# ── Part B: the 23 held-out rules ──────────────────────────────────────────
def heldout_tables(data: pd.DataFrame, numbers: dict) -> None:
    part = data[data["pack"].eq("heldout")]
    if part.empty:
        return
    rows = []
    for tool in TOOLS:
        g = part[part["tool"].eq(tool)]
        final, draft = g[g["stage"].eq("final")], g[g["stage"].eq("draft")]
        ks = sorted(g["k"].unique())
        beyond = final[final["group"].ne("row")]
        levels = [three([int((final[final["k"].eq(k)]["level"] == lv).sum()) for k in ks]) for lv in LEVELS]
        rows.append([NAME[tool], three([int(draft[draft["k"].eq(k)]["right"].sum()) for k in ks]),
                     three([int(final[final["k"].eq(k)]["right"].sum()) for k in ks]), *levels,
                     three([med(beyond[beyond["k"].eq(k)]["tokens"]) for k in ks])])
        both = [int((final[final["k"].eq(k)]["level"].eq("E0") & final[final["k"].eq(k)]["right"]).sum()) for k in ks]
        numbers[f"heldezero{tool}"] = listed(both)
        numbers[f"heldezeromin{tool}"] = min(both)
        numbers[f"helddraft{tool}"] = three([int(draft[draft["k"].eq(k)]["right"].sum()) for k in ks])
        numbers[f"heldfinal{tool}"] = three([int(final[final["k"].eq(k)]["right"].sum()) for k in ks])
        code = [int((~beyond[beyond["k"].eq(k)]["level"].eq("E0")).sum()) for k in ks]
        numbers[f"heldcode{tool}"] = three(code)
        numbers[f"heldtok{tool}"] = listed([med(beyond[beyond["k"].eq(k)]["tokens"]) for k in ks])
        numbers[f"heldloc{tool}"] = listed([med(beyond[beyond["k"].eq(k)]["loc"]) for k in ks])
    write("tab-heldout.tex", "\n".join([
        "\\begin{tabular}{@{}l cc cccc c@{}}", "\\toprule",
        " & \\multicolumn{2}{c}{Rules right (of 23)} & \\multicolumn{4}{c}{Rules per level, final} & Median tokens \\\\",
        "\\cmidrule(lr){2-3}\\cmidrule(lr){4-7}",
        "Tool & first draft & final & E0 & E1 & E2 & E3 & C2--C5 \\\\", "\\midrule",
        *[" & ".join(str(c) for c in r) + " \\\\" for r in rows], "\\bottomrule", "\\end{tabular}"]))
    # per rule: source check, class, level in each tool over the three sessions
    spec = {r["id"]: r for r in yaml.safe_load((ROOT / "heldout" / "spec" / "rules.yaml").read_text(encoding="utf-8"))["rules"]}
    final = part[part["stage"].eq("final")]
    rows, breaks, last = [], set(), None
    for i, rule in enumerate(spec):
        cells = []
        for tool in TOOLS:
            g = final[final["rule"].eq(rule) & final["tool"].eq(tool)].sort_values("k")
            seen = list(g["level"])
            text = seen[0] if len(set(seen)) == 1 else "/".join(seen)
            cells.append(text + ("" if g["right"].all() else "$^{\\ast}$"))
        group = final.loc[final["rule"].eq(rule), "group"].iloc[0]
        if last is not None and group != last:
            breaks.add(i - 1)
        last = group
        rows.append([rule, spec[rule]["ecb"], spec[rule]["class"], SHORT[rule], *cells])
    write("tab-heldout-rules.tex", tabular(["Rule", "ECB check", "Class", "What must hold", *[NAME[t] for t in TOOLS]], rows,
                                           "@{}lll>{\\raggedright\\arraybackslash}p{0.38\\textwidth}cccc@{}", rules_after=breaks))


def library_numbers(data: pd.DataFrame, numbers: dict) -> None:
    """The 18 headline rules beyond one row in dbt with the package dbt-expectations."""
    g = data[data["pack"].eq("set18") & data["stage"].eq("final")]
    for level in LEVELS:
        numbers[f"dbtx{level.lower()}"] = three([int((x["level"] == level).sum()) for _, x in g.groupby("k")])
    numbers["dbtxright"] = three([int(x["right"].sum()) for _, x in g.groupby("k")])


# ── Parts D and E: all 46 rules, and datacontract-cli ──────────────────────
GROUPS = ("row", "set", "multi")


def same(values: list[int]) -> str:
    """One number if the sessions agree, otherwise all of them."""
    return str(values[0]) if len(set(values)) == 1 else three(values)


def coverage_tables(data: pd.DataFrame, numbers: dict) -> None:
    """Rules at E0 over the whole catalogue. The 35 headline rules of dbt, GX and Pandera come from the main run."""
    rest, dcc = data[data["pack"].eq("rest")], data[data["pack"].eq("all")]
    if rest.empty and dcc.empty:
        return
    spec = {r["id"]: r for r in yaml.safe_load((ROOT / "spec" / "rules.yaml").read_text(encoding="utf-8"))["rules"]}
    group = {k: "row" if v["class"] in ("C0", "C1") else "set" if v["class"] in ("C2", "C3") else "multi" for k, v in spec.items()}
    stored = pd.read_csv(TABLES / "artefacts.csv")
    stored = stored[stored["level"].notna()].assign(group=lambda x: x["rule"].map(group), head=lambda x: x["rule"].map(lambda r: spec[r]["headline"]))
    total = {g: sum(v == g for v in group.values()) for g in GROUPS}
    rows, detail = [], {}
    for tool, label in (("dbt", "dbt"), ("gx", "GX"), ("pandera", "Pandera"), ("dcc", "datacontract-cli"), ("akad", "Akad")):
        if tool == "dcc":
            sets = [x.assign(head=x["rule"].map(lambda r: spec[r]["headline"])) for _, x in dcc[dcc["stage"].eq("final")].groupby("k")]
        elif tool == "akad":
            sets = [stored[stored["tool"].eq("akad")]]
        else:
            base = stored[stored["tool"].eq(tool) & stored["head"]]
            sets = [pd.concat([base, x.assign(head=False)]) for _, x in rest[rest["tool"].eq(tool) & rest["stage"].eq("final")].groupby("k")]
        cells = []
        for g in GROUPS:
            counts = [int((s["group"].eq(g) & s["level"].eq("E0")).sum()) for s in sets]
            cells.append(same(counts))
            numbers[f"allezero{tool}{g}"] = same(counts)
            numbers[f"headezero{tool}{g}"] = same([int((s["group"].eq(g) & s["level"].eq("E0") & s["head"].astype(bool)).sum()) for s in sets])
        cells.append(same([int(s["level"].eq("E0").sum()) for s in sets]))
        numbers[f"allezero{tool}"] = cells[-1]
        beyond = [s[s["group"].ne("row") & s["head"].astype(bool)] for s in sets]
        numbers[f"headtok{tool}"], numbers[f"headloc{tool}"] = same([med(b["tokens"]) for b in beyond]), same([med(b["loc"]) for b in beyond])
        native = sorted(set.intersection(*[set(s.loc[s["group"].ne("row") & s["level"].eq("E0"), "rule"]) for s in sets]))
        numbers[f"native{tool}"] = ", ".join(native) if tool != "akad" else "all"
        rows.append([label, *cells])
    write("tab-all-rules.tex", tabular(["Tool", *[f"{name} ({total[g]})" for name, g in
                                        (("Row-level", "row"), ("Set-level", "set"), ("Multi-month", "multi"))], "All (46)"], rows, "@{}lcccc@{}"))
    for name, part in (("rest", rest), ("dcc", dcc)):
        for tool in part["tool"].unique():
            for stage in ("draft", "final"):
                g = part[part["tool"].eq(tool) & part["stage"].eq(stage)]
                numbers[f"{name}{stage}{'' if name == 'dcc' else tool}"] = same([int(x["right"].sum()) for _, x in g.groupby("k")])
    if len(dcc):
        head = dcc[dcc["stage"].eq("final") & dcc["rule"].map(lambda r: spec[r]["headline"])]
        # the design predicted E0 for class C0 and E1 for every other rule
        hit = head["level"].eq(head["cls"].map(lambda c: "E0" if c == "C0" else "E1"))
        numbers["dccaspredicted"] = same([int(x.sum()) for _, x in hit.groupby(head["k"])])
        for level in LEVELS:
            numbers[f"dcchead{level.lower()}"] = same([int(x["level"].eq(level).sum()) for _, x in head.groupby("k")])
    # the 11 rules outside the headline set, one line per rule
    others = [k for k, v in spec.items() if not v["headline"]]
    rows = []
    for rule in others:
        cells = []
        for tool in ("dbt", "gx", "pandera", "dcc"):
            part = dcc if tool == "dcc" else rest[rest["tool"].eq(tool)]
            g = part[part["stage"].eq("final") & part["rule"].eq(rule)].sort_values("k")
            cells.append(same(list(g["level"])) if len(g) else "--")
        rows.append([rule, spec[rule]["class"], *cells, "E0"])
    write("tab-other-rules.tex", tabular(["Rule", "Class", "dbt", "GX", "Pandera", "datacontract-cli", "Akad"], rows, "@{}llccccc@{}"))


# ── Like-for-like timing ───────────────────────────────────────────────────
def fair_table(numbers: dict) -> None:
    raw = pd.read_csv(TABLES / "fair_runtime_raw.csv")
    sizes = sorted(raw["n_fac"].unique())
    check, whole = (raw.groupby(["tool", "n_fac"])[c].median() for c in ("runtime_s", "process_s"))
    names = {"dbt": "dbt, 35 rules", "akad_headline": "Akad, the same 35 rules", "akad": "Akad, all 46 rules"}
    rows = []
    for tool, label in names.items():
        rows.append([label, *[f"{check[tool, n]:.1f}" for n in sizes], *[f"{whole[tool, n]:.1f}" for n in sizes]])
        for n in sizes:
            key = tool.replace("_", "")
            numbers[f"fair{key}{n // 1000}k"] = f"{check[tool, n]:.1f}"
            numbers[f"fairwhole{key}{n // 1000}k"] = f"{whole[tool, n]:.1f}"
    grouped = raw.groupby(["tool", "n_fac"])["runtime_s"]
    numbers["fairspreadmax"] = f"{((grouped.max() - grouped.min()) / grouped.median() * 100).max():.0f}"
    head = " & ".join(f"{n // 1000}k" for n in sizes)
    write("tab-fairtime.tex", "\n".join([
        "\\begin{tabular}{@{}l rrr rrr@{}}", "\\toprule",
        " & \\multicolumn{3}{c}{Load and check} & \\multicolumn{3}{c}{Whole process} \\\\",
        "\\cmidrule(lr){2-4}\\cmidrule(l){5-7}", f"Rule set & {head} & {head} \\\\", "\\midrule",
        *[" & ".join(str(c) for c in r) + " \\\\" for r in rows], "\\bottomrule", "\\end{tabular}"]))


def session_tables(numbers: dict) -> None:
    if (TABLES / "fair_runtime_raw.csv").exists():
        fair_table(numbers)
    if not (TABLES / "sessions.csv").exists():
        return
    data = load()
    numbers["sessionstotal"] = data["session"].nunique()
    drafts_table(data, numbers)
    errors_table(data, numbers)
    repeat_size_table(data, numbers)
    pair_numbers(data, numbers)
    level_range(data, numbers)
    heldout_tables(data, numbers)
    library_numbers(data, numbers)
    coverage_tables(data, numbers)


def wrong_list() -> None:
    """Every wrong draft rule, as a starting point for sessions/causes.csv."""
    data = load()
    wrong = data[data["stage"].eq("draft") & data["wrong"]]
    print(wrong[["session", "rule", "cls", "level", "misses", "false_alarms", "errors", "points"]].to_string(index=False))


if __name__ == "__main__":
    wrong_list()
