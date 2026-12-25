"""E-level scanner and authoring-size counter for the rule artefacts.

    uv run python -m akadbench.measure          # writes runs/tables/artefacts.csv

For every (tool, rule) it reports

  level   E0-E3 from the three scanner questions of spec/IMPLEMENTER.md,
          decided mechanically from the artefact text (the level an
          implementer claimed in levels.yaml is kept next to it)
  loc     non-blank, non-comment lines of the rule's own artefact
  tokens  lexical tokens of the same text (identifiers, numbers, and each
          punctuation character), which does not depend on line breaks

Counted text: the rule's own file(s) or YAML entry. Not counted: set-up shared
by all rules (adapter, table registration), descriptions and clause metadata
(`description`, `source`, `meta`), imports in Python rule modules.
"""
from __future__ import annotations

import io
import re
import tokenize
from pathlib import Path

import pandas as pd
import yaml

from akadbench.harness import ROOT, RUNS

TOOLS = ROOT / "tools"
TOKEN = re.compile(r"[A-Za-z_][A-Za-z_0-9]*|\d+(?:\.\d+)?|[^\sA-Za-z_0-9]")
RELATIONAL = re.compile(
    r"\b(select|join|group\s+by|having|over\s*\(|lag\s*\(|lead\s*\(|exists|union|intersect|except|with\s+\w+\s+as|"
    r"sum\s*\(|count\s*\(|min\s*\(|max\s*\(|avg\s*\()", re.IGNORECASE)
METADATA_KEYS = {"description", "source", "meta", "tags"}


def size(text: str) -> tuple[int, int]:
    lines = [line for line in text.splitlines() if line.strip()]
    return len(lines), len(TOKEN.findall(text))


def strip_sql(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    text = re.sub(r"\{#.*?#\}", "", text, flags=re.DOTALL)
    return "\n".join(re.sub(r"--.*$", "", line) for line in text.splitlines())


def strip_python(text: str) -> str:
    """Python source without comments, docstrings and import lines."""
    drop: set[int] = set()
    previous = tokenize.INDENT
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type == tokenize.COMMENT:
            drop.add(-tok.start[0]) if tok.line.strip().startswith("#") else None
        if tok.type == tokenize.STRING and previous in (tokenize.INDENT, tokenize.NEWLINE, tokenize.DEDENT, None):
            if tok.line.strip().startswith(('"""', "'''", 'r"""')):
                drop.update(-n for n in range(tok.start[0], tok.end[0] + 1))
        if tok.type not in (tokenize.NL, tokenize.COMMENT):
            previous = tok.type
    out = []
    for number, line in enumerate(text.splitlines(), start=1):
        if -number in drop or re.match(r"\s*(import|from)\s+\S+", line):
            continue
        out.append(re.sub(r"\s+#.*$", "", line) if "#" in line and '"' not in line and "'" not in line else line)
    return "\n".join(out)


def clean_entry(node):
    """A YAML entry without description / clause metadata."""
    if isinstance(node, dict):
        return {k: clean_entry(v) for k, v in node.items() if k not in METADATA_KEYS}
    if isinstance(node, list):
        return [clean_entry(v) for v in node]
    return node


def dump(node) -> str:
    return yaml.safe_dump(clean_entry(node), sort_keys=False, default_flow_style=False, width=100, allow_unicode=True)


def rule_id(name: str) -> str | None:
    m = re.match(r"RI[-_](\d\d)", name)
    return f"RI-{m.group(1)}" if m else None


def claimed(tool: str) -> dict:
    path = TOOLS / tool / "levels.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}


# ── per-tool collectors: rule -> list of (kind, text) ──────────────────────
def collect_dbt() -> dict[str, list[tuple[str, str]]]:
    project = TOOLS / "dbt" / "project"
    out: dict[str, list[tuple[str, str]]] = {}
    custom = {p.stem for p in (project / "macros").rglob("*.sql")} if (project / "macros").exists() else set()
    for path in sorted((project / "models").rglob("*.yml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

        def tests_of(node, column=None):
            for test in (node.get("data_tests") or node.get("tests") or []):
                body = test if isinstance(test, dict) else {test: {}}
                (kind, args), = ((k, v) for k, v in body.items() if k not in ("name", "config")) if len(
                    [k for k in body if k not in ("name", "config")]) == 1 else (("?", body),)
                name = body.get("name") or (args or {}).get("name") or ""
                rid = rule_id(name)
                if not rid:
                    continue
                text = dump({"column": column, **body} if column else body)
                short = kind.split(".")[-1]
                level = "generic_custom" if short in custom or any(short in c for c in custom) else "generic"
                out.setdefault(rid, []).append((level, text))

        for model in doc.get("models", []) + [t for s in doc.get("sources", []) for t in s.get("tables", [])]:
            tests_of(model)
            for column in model.get("columns", []):
                tests_of(column, column.get("name"))
    for path in sorted((project / "tests").rglob("*.sql")):
        rid = rule_id(path.stem)
        if rid:
            out.setdefault(rid, []).append(("singular", strip_sql(path.read_text(encoding="utf-8"))))
    return out


def collect_python(tool: str) -> dict[str, list[tuple[str, str]]]:
    out: dict[str, list[tuple[str, str]]] = {}
    for folder in ("rules", "validators"):
        for path in sorted((TOOLS / tool / folder).glob("RI*.py")) if (TOOLS / tool / folder).exists() else []:
            rid = rule_id(path.stem)
            if rid:
                out.setdefault(rid, []).append((folder, strip_python(path.read_text(encoding="utf-8"))))
    return out


RULE_SECTIONS = ("business_rules", "row_rules", "aggregate_rules", "reconciliation_rules", "temporal_rules",
                 "transition_rules")


def collect_akad(tool: str) -> dict[str, list[tuple[str, str]]]:
    """Contract entries named RI-xx, clauses listed in mapping.yaml, and custom validators."""
    out = collect_python(tool)
    folder = TOOLS / tool / "contracts"
    contracts = {p.stem: yaml.safe_load(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*.y*ml"))}
    for doc in contracts.values():
        for section in RULE_SECTIONS:
            for entry in doc.get(section) or []:
                rid = rule_id(str(entry.get("name", "")))
                if rid:
                    out.setdefault(rid, []).append((section, dump(entry)))
    mapping_path = TOOLS / tool / "mapping.yaml"
    mapping = yaml.safe_load(mapping_path.read_text(encoding="utf-8")) if mapping_path.exists() else {}
    for rid, spec in (mapping or {}).items():
        declared = (spec or {}).get("declared")       # the contract fragment that states the rule, if not a named rule
        if declared and rid not in out:
            out.setdefault(rid, []).append(("field", dump(declared)))
    return out


def collect_dcc() -> dict[str, list[tuple[str, str]]]:
    """datacontract-cli: one piece of an ODCS contract per rule; the SQL of a check is counted line by line."""
    out: dict[str, list[tuple[str, str]]] = {}
    folder = TOOLS / "dcc"
    for path in sorted((folder / "rules").glob("RI*.yaml")):
        entries, queries, kinds = yaml.safe_load(path.read_text(encoding="utf-8"))["schema"], [], set()

        def visit(node):
            if isinstance(node, list):
                return [visit(v) for v in node]
            if not isinstance(node, dict):
                return node
            if node.get("type") == "custom":
                kinds.add("custom")
                name = (node.get("implementation") or {}).get("check")
                queries.extend(strip_sql(p.read_text(encoding="utf-8")) for p in (folder / "checks").glob(f"{name}.y*ml"))
            elif "query" in node:
                kinds.add("sql")
                queries.append(strip_sql(str(node["query"])))
            elif "metric" in node:
                kinds.add("library")
            if node.get("relationships"):
                kinds.add("relationship")
            return {k: visit(v) for k, v in node.items() if k != "query"}

        text = "\n".join([dump(visit(entries)), *queries])
        out[rule_id(path.stem)] = [(kind, text if i == 0 else "") for i, kind in enumerate(sorted(kinds))]
    return out


def level_of(tool: str, parts: list[tuple[str, str]]) -> str:
    text = "\n".join(t for _, t in parts)
    kinds = {k for k, _ in parts}
    if tool == "dcc":
        return "E2" if "custom" in kinds else "E1" if "sql" in kinds else "E0"
    if tool == "dbt":
        if "generic_custom" in kinds:
            return "E2"
        if "singular" in kinds or RELATIONAL.search(text):
            return "E1"
        return "E0"
    if tool == "gx":
        if re.search(r"^\s*(class|def)\s", text, re.MULTILINE):
            return "E2"
        return "E1" if "UnexpectedRowsExpectation" in text else "E0"
    if tool == "pandera":
        if re.search(r"^\s*(class|def)\s", text, re.MULTILINE) or "register_check_method" in text:
            return "E2"
        return "E1" if re.search(r"\blambda\b", text) else "E0"
    # Akad: a contract entry is E0; a custom validator class is E2
    return "E2" if "validators" in kinds else "E0"


def measure(tools: list[str]) -> pd.DataFrame:
    rows = []
    rules = yaml.safe_load((ROOT / "spec" / "rules.yaml").read_text(encoding="utf-8"))["rules"]
    for tool in tools:
        if not (TOOLS / tool).exists():
            continue
        found = collect_dbt() if tool == "dbt" else collect_akad(tool) if tool.startswith("akad") else collect_python(tool)
        claims = claimed(tool)
        for rule in rules:
            rid = rule["id"]
            parts = found.get(rid, [])
            claim = (claims.get(rid) or {}).get("level")
            if claim == "E3" and "not in scope" in str((claims.get(rid) or {}).get("reason", "")):
                claim = None                       # a rule outside the tool's scope is not an E3 finding
            if not parts:
                rows.append({"tool": tool, "rule": rid, "level": "E3" if claim == "E3" else None, "claimed": claim,
                             "loc": None, "tokens": None, "constructs": ""})
                continue
            text = "\n".join(t for _, t in parts)
            loc, tokens = size(text)
            rows.append({"tool": tool, "rule": rid, "level": level_of(tool, parts), "claimed": claim, "loc": loc,
                         "tokens": tokens, "constructs": "+".join(sorted({k for k, _ in parts}))})
    return pd.DataFrame(rows)


SETUP = {
    "dbt": ["adapter.py", "project/dbt_project.yml", "project/profiles.yml", "project/packages.yml", "project/models/*.sql"],
    "gx": ["adapter.py", "common.py"],
    "pandera": ["adapter.py"],
    "akad": ["adapter.py", "mapping.yaml"],
}


def setup_sizes() -> pd.DataFrame:
    """Code shared by all rules of a tool: adapter, table registration, shared helpers."""
    rows = []
    for tool, patterns in SETUP.items():
        if not (TOOLS / tool).exists():
            continue
        loc = tokens = files = 0
        for pattern in patterns:
            for path in sorted((TOOLS / tool).glob(pattern)):
                text = path.read_text(encoding="utf-8")
                if path.suffix == ".py":
                    text = strip_python(text)
                elif path.suffix == ".sql":
                    text = strip_sql(text)
                else:
                    text = "\n".join(line for line in text.splitlines() if not line.strip().startswith("#"))
                a, b = size(text)
                loc, tokens, files = loc + a, tokens + b, files + 1
        rows.append({"tool": tool, "files": files, "loc": loc, "tokens": tokens})
    return pd.DataFrame(rows)


def main() -> int:
    table = measure(["dbt", "gx", "pandera", "akad"])
    out = RUNS / "tables"
    out.mkdir(parents=True, exist_ok=True)
    table.to_csv(out / "artefacts.csv", index=False)
    shared = setup_sizes()
    shared.to_csv(out / "setup.csv", index=False)
    print(shared.to_string(index=False))
    done = table[table["level"].notna()]
    print(done.pivot_table(index="tool", columns="level", values="rule", aggfunc="count", fill_value=0, sort=False))
    differ = done[done["claimed"].notna() & (done["claimed"] != done["level"])]
    if len(differ):
        print("\nscanned level differs from the claimed level:")
        print(differ[["tool", "rule", "claimed", "level", "constructs"]].to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
