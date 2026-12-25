"""Authoring sessions: the same rules written several times per tool, scored before and after the gate.

    python -m akadbench.authoring build --pack main --tool dbt --k 1     # one empty session folder
    python -m akadbench.authoring launch <session> [<session> ...]       # one isolated AI coding session each
    python -m akadbench.authoring step <session> run|draft|gate|final    # called by check.py in that folder
    python -m akadbench.authoring score                                  # drafts and finals of every session

A session is one author (a fresh AI coding session), one tool and one rule pack:

  main      the 35 headline rules of spec/rules.yaml
  plain     the same 35 rules, but the author does not get the semantics note
  small, smallplain   the same two, written by a smaller model
  heldout   the 23 rules of heldout/spec/rules.yaml, which no tool was developed on
  set18     the 18 headline rules beyond one row; used for dbt with the package dbt-expectations
  rest      the 11 rules of spec/rules.yaml outside the headline set
  all       all 46 rules of spec/rules.yaml; used for datacontract-cli

The author sees the rules, the tables, the semantics note (not in `plain`) and one clean batch. The first draft is
stored before the worked examples are shown, so it measures what the author gets right from the
specification alone. Afterwards the author repairs the rule set until it passes the gate. The
design is fixed in sessions/PROTOCOL.md.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parent.parent
KIT = ROOT / "sessions" / "kit"
STORE = ROOT / "sessions" / "store"
SCORES = ROOT / "runs" / "sessions"
SANDBOXES = Path(os.environ.get("AKADBENCH_SANDBOXES", Path(tempfile.gettempdir()) / "akadbench-sessions"))
TOOLS = ("dbt", "gx", "pandera", "akad")
PYTHON = {**dict.fromkeys(TOOLS, ROOT / ".venv312" / "Scripts" / "python.exe"),
          "akad": ROOT / "vendor" / "venv-akad-3.4" / "Scripts" / "python.exe",
          "dcc": ROOT / "vendor" / "venv-dcc" / "Scripts" / "python.exe"}        # datacontract-cli
PACKS = {
    "main": {
        "spec": ROOT / "spec", "examples": ROOT / "runs" / "gate" / "examples", "primary": "snapshot",
        "books": [ROOT / "runs" / "gate" / "books" / "gate-G1"],
        "batches": [f"FC{fc}-{severity}-0" for fc in range(9) for severity in ("low", "med", "high")]
        + [f"clean-B{n}-2024-12" for n in (1, 2, 3)] + [f"near_miss-N{n}-2024-12" for n in (1, 2, 3)],
        "folder": ROOT / "runs" / "batches"},
    "heldout": {
        "spec": ROOT / "heldout" / "spec", "examples": ROOT / "heldout" / "runs" / "examples", "primary": "financial",
        "books": [ROOT / "heldout" / "runs" / "gate" / "gate-31"], "batches": None,
        "folder": ROOT / "heldout" / "runs" / "batches"},
}
PACKS["plain"] = {**PACKS["main"], "note": False}                            # the same rules without semantics.md
PACKS["small"] = {**PACKS["main"], "model": "claude-haiku-5-5"}                # the same input, a smaller model as author
PACKS["smallplain"] = {**PACKS["plain"], "model": "claude-haiku-5-5"}          # the smaller model without semantics.md
PACKS["set18"] = {**PACKS["main"], "classes": ("C2", "C3", "C4", "C5")}      # the 18 rules beyond one row
PACKS["rest"] = {**PACKS["main"], "headline": False, "batches": None}        # the 11 rules outside the headline set, all batches
PACKS["all"] = {**PACKS["main"], "headline": None, "batches": None}          # all 46 rules, all batches


def split(session: str) -> tuple[str, str, int]:
    pack, tool, k = session.rsplit("-", 2)
    return pack, tool.split("_")[0], int(k)


def rules_of(pack: str) -> list[dict]:
    rules = yaml.safe_load((PACKS[pack]["spec"] / "rules.yaml").read_text(encoding="utf-8"))["rules"]
    wanted = PACKS[pack].get("headline", True)
    return [r for r in rules if wanted in (None, r.get("headline", True)) and r["class"] in PACKS[pack].get("classes", r["class"])]


def ids(pack: str) -> list[str]:
    return [r["id"] for r in rules_of(pack)]


NOTE_HEAD = "# The rules of this session. How to read them: see semantics.md.\n"
PLAIN_HEAD = """# The rules of this session. "t" is a month of the batch, "t-1" the month before it. "A => B" means: if A, then B.
# RUN(c) at t = the number of consecutive months ending at t (t included) in which c is true for the facility.
# soft: a column whose TRUE value exempts a row. effective_from: the rule applies from this date.
"""


# ── a session folder ───────────────────────────────────────────────────────
def copy_packages(tool_name: str, project: Path) -> None:
    packages = KIT / "dbt_packages" if "_" in tool_name else ROOT / "tools" / "dbt" / "project" / "dbt_packages"
    shutil.copytree(packages, project / "dbt_packages",
                    ignore=shutil.ignore_patterns("integration_tests", "docs", ".git*", "__pycache__"))


def contract_head(schema: dict, primary: str) -> str:
    """The set-up part of the Akad contract: datasets, months and the keys of the monthly tables."""
    rows = ["apiVersion: datacontract/v1", "kind: DataContract", "", "metadata:", "  name: book", '  version: "1.0.0"',
            "  owner:", "    team: benchmark", "    email: benchmark@example.org", "",
            f"dataset: {{format: parquet, location: {primary}.parquet}}", "", "datasets:"]
    rows += [f"  {name}: {{format: parquet, location: {name}.parquet}}" for name in schema if name != primary]
    rows += ["", "periods:", "  column: period", "  grain: month", "  keys:"]
    rows += [f"    {name}: [{', '.join(c for c in table['key'] if c != 'period')}]"
             for name, table in schema.items() if "period" in table["columns"]]
    rows += ["", "row_rules:", "  - name: RI-00", '    expect: "notnull(period)"', ""]
    return "\n".join(rows)


def build(pack: str, tool_name: str, k: int) -> Path:
    tool = tool_name.split("_")[0]
    session = f"{pack}-{tool_name}-{k}"
    box = SANDBOXES / session
    if box.exists() or (STORE / session).exists():
        raise SystemExit(f"{session} exists already")
    source = PACKS[pack]
    schema = yaml.safe_load((source["spec"] / "schema.yaml").read_text(encoding="utf-8"))["tables"]
    (box / "spec").mkdir(parents=True)
    with_note = source.get("note", True)
    for name in ("schema.yaml", "semantics.md")[:2 if with_note else 1]:
        shutil.copy(source["spec"] / name, box / "spec" / name)
    rule_file = (source["spec"] / "rules.yaml").read_text(encoding="utf-8")
    if pack != "heldout":                                       # headline rules only, same text
        rule_file = (NOTE_HEAD if with_note else PLAIN_HEAD) + yaml.safe_dump(
            {"rules": [{k_: v for k_, v in r.items() if k_ not in ("headline", "status")} for r in rules_of(pack)]},
            sort_keys=False, width=100, allow_unicode=True)
    (box / "spec" / "rules.yaml").write_text(rule_file, encoding="utf-8")
    shutil.copytree(source["examples"] / "BASE", box / "clean" / "BASE", ignore=shutil.ignore_patterns("meta.json"))
    shutil.copy(KIT / "batchio.py", box / "batchio.py")
    shutil.copytree(KIT / tool, box / tool, ignore=shutil.ignore_patterns("TOOL*.md", "*.tpl", "__pycache__"))
    python = PYTHON[tool]
    fill = {"{TOOL}": tool, "{TABLE}": source["primary"], "{PRIMARY}": source["primary"], "{PYTHON}": python.as_posix(),
            "{SANDBOX}": box.as_posix(), "{SITE}": (python.parent.parent / "Lib" / "site-packages").as_posix(),
            "{SQLITE}": sqlite3.sqlite_version, "{{batch}}": "{batch}"}

    def filled(path: Path) -> str:
        text = path.read_text(encoding="utf-8")
        keep, drop = ("note", "plain") if with_note else ("plain", "note")
        text = re.sub(rf"\[\[{drop}\]\].*?\[\[/{drop}\]\]", "", text, flags=re.DOTALL)
        text = text.replace(f"[[{keep}]]", "").replace(f"[[/{keep}]]", "")
        for old, new in fill.items():
            text = text.replace(old, new)
        return text

    (box / "GUIDE.md").write_text(filled(KIT / "GUIDE.md"), encoding="utf-8")
    sheet = KIT / tool / ("TOOL.md" if tool_name == tool else f"TOOL_{tool_name}.md")
    (box / "TOOL.md").write_text(filled(sheet), encoding="utf-8")
    for template in (KIT / tool).rglob("*.tpl"):
        (box / tool / template.relative_to(KIT / tool)).with_suffix("").write_text(filled(template), encoding="utf-8")
    if tool == "dbt":
        project = box / "dbt" / "project"
        for name in schema:
            (project / "models" / f"{name}.sql").write_text(
                f"select * from read_parquet('{{{{ var(\"batch_dir\") }}}}/{name}.parquet')\n", encoding="utf-8")
        copy_packages(tool_name, project)
        extra = KIT / f"packages_{tool_name}.yml"
        if extra.exists():
            shutil.copy(extra, project / "packages.yml")
    if tool == "akad":
        (box / "akad" / "contracts" / "book.yaml").write_text(contract_head(schema, source["primary"]), encoding="utf-8")
        shutil.copytree(ROOT / "sessions" / "_docs" / "akad", box / "docs")
    (box / "check.py").write_text(
        "import os, subprocess, sys\n"
        f"os.environ['AKADBENCH_SANDBOXES'] = r'{SANDBOXES}'\n"
        f"sys.exit(subprocess.call([r'{sys.executable}', r'{ROOT / 'sessions' / 'step.py'}', '{session}', *sys.argv[1:]]))\n",
        encoding="utf-8")
    (STORE / session).mkdir(parents=True)
    log(session, "built")
    return box


# ── the author: a headless Claude Code session that can only see its own folder ──
MODEL, EFFORT = "claude-sonnet-5-6", "medium"
SOURCES = {"dbt": ("dbt", "duckdb"), "gx": ("great_expectations",), "pandera": ("pandera",), "akad": ("akad",),
           "dcc": ("datacontract", "open_data_contract_standard")}
PROMPT = "Read GUIDE.md in this folder and do exactly what it says. It is your complete task. Read TOOL.md next."


def launch(session: str, limit_s: int = 5400) -> str:
    """Start the session and wait for it. Anything outside its folder, the tool's source and check.py is denied."""
    pack, tool, _ = split(session)
    model = PACKS[pack].get("model", MODEL)
    box, python = SANDBOXES / session, PYTHON[tool]
    site = python.parent.parent / "Lib" / "site-packages"
    here = "//" + box.as_posix().replace(":", "", 1)            # //C/... : absolute, so a change of directory cannot shift it
    here = here[:2] + here[2].lower() + here[3:]
    command = [shutil.which("claude"), "-p", PROMPT, "--model", model, "--effort", EFFORT, "--safe-mode", "--strict-mcp-config",
               "--tools", "Read,Write,Edit,Bash,Grep,Glob", "--permission-mode", "dontAsk", "--permission-prompts", "none",
               "--allowedTools", f"Write({here}/**)", f"Edit({here}/**)", f"Bash({python.as_posix()} {box.as_posix()}/check.py:*)",
               f"Bash(rm {box.as_posix()}/{tool}/:*)",
               "--max-budget-usd", "15", "--output-format", "stream-json", "--verbose",
               "--add-dir", *[str(site / name) for name in SOURCES[tool]]]
    out = SCORES / session
    out.mkdir(parents=True, exist_ok=True)
    log(session, "launched", model=model, effort=EFFORT)
    started = time.time()
    with (out / "transcript.jsonl").open("w", encoding="utf-8") as stream:
        try:
            code = subprocess.run(command, cwd=box, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,  # noqa: S603
                                  timeout=limit_s, check=False).returncode
        except subprocess.TimeoutExpired:
            code = "timeout"
    done = (STORE / session / "final").exists()
    log(session, "ended", code=code, seconds=round(time.time() - started), final=done)
    return f"{session}: exit {code}, {time.time() - started:.0f}s, final {'stored' if done else 'MISSING'}"


def audit(session: str) -> dict:
    """What the session did, from its transcript: model, tool calls, denied calls, size, last message."""
    out = {"session": session, "model": set(), "calls": 0, "denied": 0, "denied_calls": [], "last": ""}
    for line in (SCORES / session / "transcript.jsonl").read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.startswith("{"):
            continue
        event = json.loads(line)
        if event.get("type") == "assistant":
            out["model"].add(event["message"].get("model"))
            out["calls"] += sum(part.get("type") == "tool_use" for part in event["message"]["content"])
        if event.get("type") == "result":
            denied = event.get("permission_denials") or []
            out["denied"], out["denied_calls"] = len(denied), [json.dumps(d["tool_input"])[:200] for d in denied]
            out["last"], out["turns"] = event.get("result", ""), event.get("num_turns")
            out["output_tokens"] = sum(u["outputTokens"] for u in event.get("modelUsage", {}).values())
            out["cost_usd"] = round(event.get("total_cost_usd", 0), 2)
    out["model"] = "+".join(sorted(m for m in out["model"] if m))
    events = [json.loads(line) for line in (STORE / session / "log.jsonl").read_text(encoding="utf-8").splitlines()]
    out["gate_runs"] = sum(e["event"] in ("gate", "final") for e in events)
    out["runs_before_draft"] = sum(e["event"] == "run" for e in events)
    out["minutes"] = next((round(e["seconds"] / 60, 1) for e in reversed(events) if e["event"] == "ended"), None)
    return out


# ── running a rule set ─────────────────────────────────────────────────────
def execute(tool: str, home: Path, folders: list[Path], out: Path, jobs: int = 3) -> str:
    """Run the adapter in `home` over the batches; return its error output, empty if all is well."""
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    parts = [folders[i::jobs] for i in range(min(jobs, len(folders)))]
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}

    def one(part: list[Path]) -> str:
        done = subprocess.run([str(PYTHON[tool]), str(home / tool / "adapter.py"), "--out", str(out), *map(str, part)],  # noqa: S603
                              cwd=home, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, check=False)
        return "" if done.returncode == 0 else (done.stdout[-1500:] + done.stderr[-3000:])

    with ThreadPoolExecutor(jobs) as pool:
        return "\n".join(sorted({e for e in pool.map(one, parts) if e}))


def result(out: Path, name: str) -> dict:
    path = out / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))["rules"] if path.exists() else {}


def meta(folder: Path) -> dict:
    return json.loads((folder / "meta.json").read_text(encoding="utf-8"))


def not_possible(home: Path, tool: str) -> set[str]:
    path = home / tool / "not_possible.yaml"
    return set(yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else set()


def log(session: str, event: str, **more) -> None:
    with (STORE / session / "log.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event, **more}) + "\n")


def snapshot(session: str, box: Path, tool: str, stage: str) -> str:
    """Copy the rule set to the store; return the hash of its files."""
    target = STORE / session / stage
    if target.exists():
        raise SystemExit(f"{stage} of {session} was handed in already")
    shutil.copytree(box / tool, target / tool, ignore=shutil.ignore_patterns("__pycache__", "dbt_packages", "target", "logs"))
    digest = hashlib.sha256()
    for path in sorted(p for p in target.rglob("*") if p.is_file()):
        digest.update(path.relative_to(target).as_posix().encode() + path.read_bytes())
    return digest.hexdigest()


def gate(session: str, box: Path, only: list[str] | None = None) -> list[str]:
    pack, tool, _ = split(session)
    wanted = [r for r in ids(pack) if (not only or r in only)]
    skipped = not_possible(box, tool)
    examples = [f for f in sorted((box / "examples").iterdir()) if set(meta(f).get("expect", {})) & set(wanted)]
    books = [box / "clean" / "BASE", *PACKS[pack]["books"]]
    out = SCORES / session / "gate"
    problems = [f"the adapter failed: {e}" for e in [execute(tool, box, examples + books, out)] if e]
    for folder in books + examples:
        found = result(out, folder.name)
        expect = {r: False for r in wanted} if folder in books else meta(folder)["expect"]
        for rule, expected in expect.items():
            if rule not in wanted or rule in skipped:
                continue
            entry = found.get(rule)
            if entry is None:
                problems.append(f"{folder.name}: {rule} gave no result")
            elif (entry["status"] != "PASS") != bool(expected):
                note = meta(folder).get("note", "") if folder in examples else "clean batch"
                problems.append(f"{folder.name}: {rule} expected {'an alarm' if expected else 'no alarm'}, got {entry['status']} "
                                f"(n={entry.get('n')}) {str(entry.get('detail') or '')[:300]}  [{note}]")
    return problems


def step(session: str, command: str, only: str) -> int:
    pack, tool, _ = split(session)
    box, store = SANDBOXES / session, STORE / session
    if command in ("run", "draft"):
        if command == "draft" and (store / "draft").exists():
            print("The first draft was handed in already. Go on with: check.py gate")
            return 1
        out = SCORES / session / "run"
        error = execute(tool, box, [box / "clean" / "BASE"], out)
        found, skipped, bad = result(out, "BASE"), not_possible(box, tool), 0
        if error:
            print(error)
        for rule in ids(pack):
            entry = found.get(rule)
            state = entry["status"] if entry else "declared E3" if rule in skipped else "NOT IMPLEMENTED"
            bad += state not in ("PASS", "declared E3")
            print(f"{rule}: {state}" + (f" n={entry['n']} {str(entry.get('detail') or '')[:600]}" if entry and state != "PASS" else ""))
        extra = sorted(set(found) - set(ids(pack)))
        if extra:
            print("not in the specification, please delete:", ", ".join(extra))
        print("Every rule runs and passes on the clean batch." if not bad else f"{bad} rules do not run or do not pass on the clean batch.")
        log(session, command, bad=bad, error=bool(error))
        if command == "run":
            return 1 if bad else 0
        if bad or extra:
            print("The draft was NOT handed in: every rule must run and pass on the clean batch first.")
            return 1
        digest = snapshot(session, box, tool, "draft")
        log(session, "draft stored", sha256=digest)
        for folder in PACKS[pack]["examples"].iterdir():
            if folder.name != "BASE" and set(meta(folder)["expect"]) & set(ids(pack)):
                shutil.copytree(folder, box / "examples" / folder.name)
                kept = {k: v for k, v in meta(folder).items() if k in ("batch_id", "rule", "note", "expect")}
                (box / "examples" / folder.name / "meta.json").write_text(json.dumps(kept, indent=1), encoding="utf-8")
        print("First draft stored. The worked examples are now in examples/. Go on with: check.py gate")
        return 0
    if not (store / "draft").exists():
        print("Hand in the first draft first: check.py draft")
        return 1
    chosen = [r.strip() for r in only.split(",") if r.strip()]
    problems = gate(session, box, chosen if command == "gate" else None)
    log(session, command, only=chosen, problems=len(problems))
    print("\n".join(problems[:60]))
    if len(problems) > 60:
        print(f"... and {len(problems) - 60} more")
    if problems:
        print(f"GATE FAILED with {len(problems)} problems")
        return 1
    print("GATE PASSED" + (" for these rules" if chosen and command == "gate" else ""))
    if command == "final":
        log(session, "final stored", sha256=snapshot(session, box, tool, "final"))
        print("Final version stored. The session is finished.")
    return 0


# ── scoring ────────────────────────────────────────────────────────────────
def checkpoints(pack: str) -> list[tuple[str, Path, dict]]:
    """(kind, folder, {rule: expected alarm}) for the worked examples and the test batches."""
    wanted, out = ids(pack), []
    for folder in sorted(PACKS[pack]["examples"].iterdir()):
        info = meta(folder)
        expect = {r: False for r in wanted} if folder.name == "BASE" else info["expect"]
        out.append(("example", folder, {r: bool(v) for r, v in expect.items() if r in wanted}))
    names = PACKS[pack]["batches"] or sorted(p.name for p in PACKS[pack]["folder"].iterdir())
    for name in names:
        folder = PACKS[pack]["folder"] / name
        info = meta(folder)
        out.append((info["kind"], folder, {r: r in info["violated"] for r in wanted}))
    return [c for c in out if c[2]]


def same_files(a: Path, b: Path) -> bool:
    files = [{p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()} for root in (a, b)]
    return files[0] == files[1]


def counted(session: str) -> bool:
    """Numbers 1 to 89 are counted sessions; 0 and 90 and above are trials of the harness."""
    return 0 < split(session)[2] < 90


def score_one(session: str, stage: str, jobs: int) -> pd.DataFrame:
    """One row per (rule, check point) of a stored rule set."""
    pack, tool, _ = split(session)
    home, saved = STORE / session / stage, SCORES / session / f"{stage}.csv.gz"
    if saved.exists():
        return pd.read_csv(saved)
    if stage == "final" and same_files(STORE / session / "draft", home):      # nothing was repaired: same results
        out = score_one(session, "draft", jobs).assign(stage="final")
        out.to_csv(saved, index=False)
        return out
    with tempfile.TemporaryDirectory(prefix="akadbench_") as tmp:
        work = Path(tmp)
        shutil.copytree(home / tool, work / tool)
        shutil.copytree(PACKS[pack]["spec"], work / "spec")
        shutil.copy(KIT / "batchio.py", work / "batchio.py")
        if tool == "dbt":
            copy_packages(session[len(pack) + 1:].rsplit("-", 1)[0], work / "dbt" / "project")
        points = checkpoints(pack)
        error = execute(tool, work, [f for _, f, _ in points], SCORES / session / stage, jobs)
        if error:
            print(session, stage, error[-1500:])
    skipped, rows = not_possible(home, tool), []
    for kind, folder, expect in points:
        found = result(SCORES / session / stage, folder.name)
        for rule, expected in expect.items():
            entry = found.get(rule)
            rows.append({"session": session, "pack": pack, "tool": session[len(pack) + 1:].rsplit("-", 1)[0], "k": split(session)[2],
                         "stage": stage, "kind": kind, "batch": folder.name, "rule": rule, "expected": expected,
                         "status": entry["status"] if entry else "E3" if rule in skipped else "MISSING", "n": entry.get("n") if entry else None})
    out = pd.DataFrame(rows)
    out.to_csv(saved, index=False)
    shutil.rmtree(SCORES / session / stage, ignore_errors=True)
    return out


def verdicts(data: pd.DataFrame) -> pd.DataFrame:
    """One row per (session, stage, rule): is the rule right at every check point, and if not, how does it fail?"""
    d = data.assign(alarm=~data["status"].isin(["PASS", "E3", "MISSING"]))
    d["miss"] = d["expected"] & ~d["alarm"]
    d["false_alarm"] = ~d["expected"] & d["alarm"]
    d["error"] = d["status"].eq("ERROR")
    d["in_batch"] = d["kind"].ne("example")
    for name in ("miss", "false_alarm"):
        d[f"{name}_batch"] = d[name] & d["in_batch"]
    out = d.groupby(["session", "pack", "tool", "k", "stage", "rule"], sort=False).agg(
        points=("expected", "size"), misses=("miss", "sum"), false_alarms=("false_alarm", "sum"), errors=("error", "sum"),
        batch_misses=("miss_batch", "sum"), batch_false_alarms=("false_alarm_batch", "sum"),
        implemented=("status", lambda s: not s.isin(["E3", "MISSING"]).all())).reset_index()
    out["right"] = out["misses"].eq(0) & out["false_alarms"].eq(0) & out["implemented"]
    return out


def sizes(session: str, stage: str) -> pd.DataFrame:
    from akadbench import measure

    pack, tool, _ = split(session)
    measure.TOOLS = STORE / session / stage
    found = (measure.collect_dbt() if tool == "dbt" else measure.collect_akad(tool) if tool == "akad"
             else measure.collect_dcc() if tool == "dcc" else measure.collect_python(tool))
    rows = []
    for rule in rules_of(pack):
        parts = found.get(rule["id"], [])
        loc, tokens = measure.size("\n".join(t for _, t in parts)) if parts else (None, None)
        level = measure.level_of(tool, parts) if parts else "E3" if rule["id"] in not_possible(STORE / session / stage, tool) else None
        rows.append({"session": session, "stage": stage, "rule": rule["id"], "cls": rule["class"], "level": level, "loc": loc,
                     "tokens": tokens})
    return pd.DataFrame(rows)


def score(jobs: int, workers: int, names: list[str]) -> int:
    chosen = names or [p.name for p in sorted(STORE.iterdir()) if counted(p.name)]
    todo = [(s, stage) for s in chosen for stage in ("draft", "final") if (STORE / s / stage).exists()]
    with ThreadPoolExecutor(workers) as pool:
        data = pd.concat([d for part in pool.map(lambda s: [score_one(*t, jobs) for t in todo if t[0] == s], chosen) for d in part],
                         ignore_index=True)
    table = verdicts(data).merge(pd.concat([sizes(*t) for t in todo], ignore_index=True), on=["session", "stage", "rule"])
    table["group"] = table["cls"].map({"C0": "row", "C1": "row", "C2": "set", "C3": "set", "C4": "multi", "C5": "multi"})
    if names:                                    # a look at single sessions: print only
        wrong = table[~table["right"]]
        print(wrong[["session", "stage", "rule", "cls", "level", "misses", "false_alarms", "errors", "batch_misses",
                     "batch_false_alarms"]].to_string(index=False))
    else:
        (ROOT / "runs" / "tables").mkdir(parents=True, exist_ok=True)
        table.to_csv(ROOT / "runs" / "tables" / "sessions.csv", index=False)
        data.to_csv(ROOT / "runs" / "tables" / "session_checks.csv.gz", index=False)
    print(table.pivot_table(index=["pack", "tool", "k"], columns=["stage", "group"], values="right", aggfunc="sum").to_string())
    print(table[table["stage"].eq("final")].pivot_table(index=["pack", "tool", "k"], columns="level", values="rule", aggfunc="count", fill_value=0))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="akadbench.authoring")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("build")
    p.add_argument("--pack", choices=list(PACKS), required=True)
    p.add_argument("--tool", required=True)
    p.add_argument("--k", type=int, nargs="+", required=True)
    p = sub.add_parser("launch")
    p.add_argument("sessions", nargs="+")
    p.add_argument("--workers", type=int, default=4)
    p = sub.add_parser("audit")
    p.add_argument("sessions", nargs="*")
    p = sub.add_parser("step")
    p.add_argument("session")
    p.add_argument("step", choices=["run", "draft", "gate", "final"])
    p.add_argument("--only", default="")
    p = sub.add_parser("score")
    p.add_argument("sessions", nargs="*")
    p.add_argument("--jobs", type=int, default=2)
    p.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()
    if args.command == "build":
        for k in args.k:
            print(build(args.pack, args.tool, k))
        return 0
    if args.command == "launch":
        with ThreadPoolExecutor(args.workers) as pool:
            for line in pool.map(launch, args.sessions):
                print(line, flush=True)
        return 0
    if args.command == "audit":
        rows = [audit(s) for s in args.sessions or sorted(p.name for p in STORE.iterdir() if counted(p.name))]
        pd.DataFrame(rows).drop(columns=["last", "denied_calls"]).to_csv(ROOT / "runs" / "tables" / "session_audit.csv", index=False)
        print(json.dumps(rows, indent=1))
        return 0
    if args.command == "step":
        return step(args.session, args.step, args.only)
    return score(args.jobs, args.workers, args.sessions)


if __name__ == "__main__":
    raise SystemExit(main())
