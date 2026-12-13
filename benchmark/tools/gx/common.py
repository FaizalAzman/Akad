"""Set-up only: context, data source, loading the six tables, running, collecting results."""
from __future__ import annotations

import gc
import importlib.util
import os
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path

import great_expectations as gx
import pandas as pd
from great_expectations.core.expectation_suite import ExpectationSuite
from great_expectations.data_context.types.base import ProgressBarsConfig

from akadbench import batchio

RULES_DIR = Path(__file__).resolve().parent / "rules"
INDEXES = (
    "create index i_snap on snapshot (facility_id, period)",
    "create index i_rep on repayment (facility_id, due_date)",
    "create index i_res on restructuring (facility_id)",
    "create index i_mov on movement (period, stage, line)",
    "create index i_gl on gl (period, account)",
)


def load_rules() -> dict[str, dict]:
    """rule id -> {"table": ..., "expectations": [...]} or {"error": message}."""
    rules = {}
    for path in sorted(RULES_DIR.glob("RI_*.py")):
        rid = path.stem.replace("_", "-")
        try:
            spec = importlib.util.spec_from_file_location(path.stem, path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            rules[rid] = {"table": module.TABLE, "expectations": list(module.EXPECTATIONS)}
        except Exception as exc:  # noqa: BLE001
            rules[rid] = {"error": f"{type(exc).__name__}: {exc}"}
    return rules


def load_database(folder: Path, db_path: str) -> None:
    schema = batchio.schema()
    frames = batchio.read(folder)
    con = sqlite3.connect(db_path)
    try:
        for name, frame in frames.items():
            frame = frame.copy()
            for column, spec in schema[name]["columns"].items():
                if spec["type"] in ("date", "month"):
                    frame[column] = frame[column].dt.strftime("%Y-%m-%d")
                elif spec["type"] == "bool":
                    frame[column] = frame[column].astype("Int64")
            frame.to_sql(name, con, index=False)
        for statement in INDEXES:
            con.execute(statement)
        con.commit()
    finally:
        con.close()


def _count(result) -> int | None:
    values = result.result or {}
    if "unexpected_count" in values:
        return values["unexpected_count"]
    if "observed_value" in values:
        return values["observed_value"]
    return None


def _raised(result) -> str | None:
    info = result.exception_info or {}
    for item in info.values():
        if isinstance(item, dict) and item.get("raised_exception"):
            return str(item.get("exception_message"))
    return None


def _validate(batch, expectations: list, rule_ids: list[str]) -> dict[str, list]:
    """Validate the expectations as one suite; return rule id -> list of results."""
    for expectation, rid in zip(expectations, rule_ids):
        expectation.meta = {"rule": rid}
    suite = ExpectationSuite(name=f"s_{uuid.uuid4().hex[:8]}", expectations=expectations)
    validation = batch.validate(suite, result_format="BASIC")
    out: dict[str, list] = {}
    for result in validation.results:
        out.setdefault(result.expectation_config.meta["rule"], []).append(result)
    return out


def run_batch(folder: Path) -> dict:
    rules = load_rules()
    db_path = os.path.join(tempfile.gettempdir(), f"gx_bench_{uuid.uuid4().hex}.sqlite")
    started = time.perf_counter()
    report: dict[str, dict] = {}
    source = context = None
    try:
        load_database(folder, db_path)
        context = gx.get_context(mode="ephemeral")
        context.variables.progress_bars = ProgressBarsConfig(globally=False)
        source = context.data_sources.add_sqlite(name="book", connection_string=f"sqlite:///{db_path}")
        by_table: dict[str, list[tuple[str, object]]] = {}
        for rid, rule in rules.items():
            if "error" in rule:
                report[rid] = {"status": "ERROR", "n": None, "detail": rule["error"]}
                continue
            for expectation in rule["expectations"]:
                by_table.setdefault(rule["table"], []).append((rid, expectation))
        for table, items in by_table.items():
            asset = source.add_table_asset(name=table, table_name=table)
            batch = asset.add_batch_definition_whole_table(f"{table}_all").get_batch()
            results = _run_table(batch, items)
            for rid, entries in results.items():
                report[rid] = _summarise(entries)
    finally:
        _release(context)
        batch = asset = results = context = source = None
        gc.collect()
        for suffix in ("", "-journal"):
            if os.path.exists(db_path + suffix):
                os.remove(db_path + suffix)
    runtime = time.perf_counter() - started
    return {"tool": "gx", "version": gx.__version__, "runtime_s": round(runtime, 3),
            "rules": dict(sorted(report.items()))}


def _release(context) -> None:
    """Close the database connections GX keeps open so the temporary file can be deleted."""
    if context is None:
        return
    for datasource in context.data_sources.all().values():
        engine = datasource.get_execution_engine()
        if getattr(engine, "_connection", None) is not None:
            engine._connection.close()
        engine.close()
        datasource.get_engine().dispose()


def _run_table(batch, items: list[tuple[str, object]]) -> dict[str, list]:
    try:
        return _validate(batch, [e for _, e in items], [r for r, _ in items])
    except Exception:  # noqa: BLE001  one rule broke the suite: run the rules one by one
        out: dict[str, list] = {}
        for rid in dict.fromkeys(r for r, _ in items):
            own = [e for r, e in items if r == rid]
            try:
                out.update(_validate(batch, own, [rid] * len(own)))
            except Exception as exc:  # noqa: BLE001
                out[rid] = [exc]
        return out


def _summarise(entries: list) -> dict:
    total, failed = 0, False
    for entry in entries:
        if isinstance(entry, Exception):
            return {"status": "ERROR", "n": None, "detail": f"{type(entry).__name__}: {entry}"}
        message = _raised(entry)
        if message:
            return {"status": "ERROR", "n": None, "detail": message}
        if not entry.success:
            failed = True
            count = _count(entry)
            total += count if count is not None else 1
    return {"status": "FAIL" if failed else "PASS", "n": total if failed else 0, "detail": None}
