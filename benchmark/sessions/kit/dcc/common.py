"""Set-up only: build one ODCS contract from the table definitions and the rule files, test it, collect results."""
from __future__ import annotations

import itertools
import time
from importlib.metadata import version
from pathlib import Path

import yaml
from datacontract.data_contract import DataContract

import batchio

RULES_DIR = Path(__file__).resolve().parent / "rules"
CHECKS_DIR = RULES_DIR.parent / "checks"                        # custom checks of the rule author, if any
TYPES = {"string": "string", "int": "integer", "float": "number", "bool": "boolean", "date": "date", "month": "date"}


def load_rules() -> tuple[list[tuple[str, dict]], dict[str, str]]:
    """(rule id, schema entry) pairs of all rule files, and the files that cannot be read."""
    entries, broken = [], {}
    for path in sorted(RULES_DIR.glob("RI_*.yaml")):
        rid = path.stem.replace("_", "-")[:5]
        try:
            own = yaml.safe_load(path.read_text(encoding="utf-8"))["schema"]
            entries += [(rid, entry) for entry in own]
            assert own, "no schema entry"
        except Exception as exc:  # noqa: BLE001
            broken[rid] = f"{type(exc).__name__}: {exc}"
    return entries, broken


def contract(folder: Path, entries: list[tuple[str, dict]]) -> tuple[dict, dict[tuple, str]]:
    """The table definitions as an ODCS contract, with the checks of the rules attached and marked with the rule id."""
    tables = {name: {"name": name, "physicalName": name, "physicalType": "table", "quality": [], "relationships": [],
                     "properties": {c: {"name": c, "logicalType": TYPES[s["type"]], "quality": [], "relationships": []}
                                    for c, s in table["columns"].items()}}
              for name, table in batchio.schema().items()}
    references: dict[tuple, str] = {}
    number = itertools.count(1)                                 # ids of checks must differ; the first five characters are the rule
    for rid, entry in entries:
        table = tables[entry["name"]]
        for check in entry.get("quality") or []:
            table["quality"].append({**check, "id": f"{rid}-{next(number)}"})
        for link in entry.get("relationships") or []:
            own = link["from"] if isinstance(link["from"], list) else [link["from"]]
            references[entry["name"], tuple(str(c).split(".")[-1] for c in own)] = rid
            table["relationships"].append(link)
        for prop in entry.get("properties") or []:
            for check in prop.get("quality") or []:
                table["properties"][prop["name"]]["quality"].append({**check, "id": f"{rid}-{next(number)}"})
            for link in prop.get("relationships") or []:
                references[entry["name"], (prop["name"],)] = rid
                table["properties"][prop["name"]]["relationships"].append(link)
    for table in tables.values():
        table["properties"] = [{k: v for k, v in p.items() if v} for p in table["properties"].values()]
    doc = {"apiVersion": "v3.1.0", "kind": "DataContract", "id": "book", "name": "book", "version": "1.0.0", "status": "active",
           "servers": [{"server": "batch", "type": "local", "path": f"{folder.as_posix()}/{{model}}.parquet", "format": "parquet"}],
           "schema": [{k: v for k, v in t.items() if v} for t in tables.values()]}
    return doc, references


def test(doc: dict, categories: set[str]) -> list:
    config = {"DATACONTRACT_CUSTOM_QUALITY_CHECKS": str(CHECKS_DIR)} if CHECKS_DIR.exists() else None
    return DataContract(data_contract_str=yaml.safe_dump(doc, sort_keys=False), check_categories=categories, config=config).test().checks or []


def results(folder: Path, entries: list[tuple[str, dict]]) -> dict[str, list]:
    """rule id -> executed checks. Under "?": why the tool refused the contract."""
    doc, references = contract(folder, entries)
    found: dict[str, list] = {}
    if any(t.get("quality") or any("quality" in p for p in t["properties"]) for t in doc["schema"]):
        for check in test(doc, {"quality"}):
            found.setdefault((check.qualityId or "?")[:5], []).append(check)
    if references and "?" not in found:                         # foreign keys are schema checks: test them without the rest
        for check in test(doc, {"schema"}):
            own = [r for (t, cols), r in references.items() if str(check.key).startswith(f"{t}__{'__'.join(cols)}__")]
            if check.type == "field_relationships" and own:
                found.setdefault(own[0], []).append(check)
            elif check.key is None:
                found.setdefault("?", []).append(check)
    return found


def run_batch(folder: Path) -> dict:
    started = time.perf_counter()
    entries, broken = load_rules()
    report = {rid: {"status": "ERROR", "n": None, "detail": why} for rid, why in broken.items()}
    ids = [r for r in dict.fromkeys(r for r, _ in entries) if r not in report]
    try:
        found = results(folder.resolve(), entries)
    except Exception:  # noqa: BLE001
        found = {"?": []}
    if "?" in found:                                            # one rule broke the contract: test the rules one by one
        found = {}
        for rid in ids:
            try:
                own = results(folder.resolve(), [e for e in entries if e[0] == rid])
                found[rid] = own.get("?") or own.get(rid, [])
            except Exception as exc:  # noqa: BLE001
                report[rid] = {"status": "ERROR", "n": None, "detail": f"{type(exc).__name__}: {exc}"}
    for rid in ids:
        if rid not in report:
            report[rid] = summarise(found.get(rid, []))
    return {"tool": "dcc", "version": version("datacontract-cli"), "runtime_s": round(time.perf_counter() - started, 3),
            "rules": dict(sorted(report.items()))}


def summarise(checks: list) -> dict:
    if not checks:
        return {"status": "ERROR", "n": None, "detail": "the check was not executed"}
    total, failed = 0, False
    for check in checks:
        result = getattr(check.result, "value", str(check.result))
        if result == "failed" and "value" in (check.diagnostics or {}):
            failed = True
            value = check.diagnostics["value"]
            total += int(value) if isinstance(value, (int, float)) else 1
        elif result != "passed":
            return {"status": "ERROR", "n": None, "detail": f"{result}: {check.reason}"}
    return {"status": "FAIL" if failed else "PASS", "n": total, "detail": None}
