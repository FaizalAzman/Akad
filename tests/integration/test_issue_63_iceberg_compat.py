"""Issue #63: `akad compat` against a real Iceberg table (SQLite catalog,
local warehouse). Runs where the ``iceberg`` extra is installed."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from akad import engine
from akad.compat import check_compatibility
from akad.models.contract import ColumnType, DataContract
from akad.models.result import ClauseStatus, OverallStatus

pytest.importorskip("pyiceberg")

PROPS = {"type": "sql", "uri": "sqlite:///catalog.db", "warehouse": "warehouse"}

def _table_schema() -> pa.Schema:
    fields = [pa.field("id", pa.int64(), nullable=False)]
    fields += [pa.field(n, t) for n, t in zip(_COLUMNS, _TYPES, strict=True)]
    return pa.schema(fields)


_COLUMNS = ["qty", "amount", "ratio", "code", "flag", "day", "at", "at_tz", "tags", "attrs", "loc", "raw"]
_TYPES = [
    pa.int32(), pa.decimal128(10, 2), pa.float64(), pa.string(), pa.bool_(), pa.date32(), pa.timestamp("us"),
    pa.timestamp("us", tz="UTC"), pa.list_(pa.string()), pa.map_(pa.string(), pa.int64()),
    pa.struct([("lat", pa.float64())]), pa.binary(),
]
_VALUES: list[Any] = [
    2, Decimal("1.25"), 0.5, "x", True, dt.date(2024, 1, 1), dt.datetime(2024, 1, 1),
    dt.datetime(2024, 1, 1, tzinfo=dt.UTC), ["a"], [("k", 1)], {"lat": 1.0}, b"x",
]


@pytest.fixture
def dataset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from pyiceberg.catalog.sql import SqlCatalog

    monkeypatch.chdir(tmp_path)   # relative paths: see test_iceberg_reader_real.py
    monkeypatch.setenv("AKAD_ALLOW_ICEBERG_CATALOG_OVERRIDES", "1")
    (tmp_path / "warehouse").mkdir()
    catalog = SqlCatalog("local", uri=PROPS["uri"], warehouse=PROPS["warehouse"])
    catalog.create_namespace("analytics")
    schema = _table_schema()
    data = pa.table([pa.array([1], pa.int64()), *(pa.array([v], t) for v, t in zip(_VALUES, _TYPES, strict=True))],
                    schema=schema)
    catalog.create_table("analytics.wide", schema=schema).append(data)
    return {"format": "iceberg", "table_name": "analytics.wide", "catalog_name": "local", "catalog_properties": PROPS}


def _contract(dataset: dict[str, Any], columns: list[dict[str, Any]], **schema: Any) -> DataContract:
    return DataContract.model_validate({
        "apiVersion": "datacontract/v1", "kind": "DataContract",
        "metadata": {"name": "ice", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": dataset,
        "schema": {"columns": columns, **schema},
    })


def test_required_fields_types_and_extra_columns(dataset: dict[str, Any]) -> None:
    columns = [
        {"name": "id", "type": "long", "nullable": False},
        {"name": "amount", "type": "decimal"},
        {"name": "at_tz", "type": "timestamp", "timezone_aware": True},
        {"name": "code", "type": "string", "nullable": False},   # optional in Iceberg
        {"name": "gone", "type": "string"},
    ]
    result = check_compatibility(_contract(dataset, columns, enforce_no_extra_columns=True))
    assert result.overall_status == OverallStatus.BREACH
    failed = {(c.clause_type, c.clause_target) for c in result.failed_clauses}
    assert failed == {
        ("schema.declared_nullable", "code"), ("schema.column_exists", "gone"), ("schema.no_extra_columns", None),
    }
    passed = {(c.clause_type, c.clause_target) for c in result.clause_results if c.status == ClauseStatus.PASS}
    assert ("schema.declared_nullable", "id") in passed


def test_policy_refuses_contract_catalog_properties(dataset: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AKAD_ALLOW_ICEBERG_CATALOG_OVERRIDES")
    result = check_compatibility(_contract(dataset, [{"name": "id", "type": "long"}]))
    assert result.overall_status == OverallStatus.ERROR
    assert (result.error_message or "").startswith("Refused by the security policy")


@pytest.mark.parametrize("spec", [
    *({"type": t.value} for t in ColumnType),
    {"type": "timestamp", "timezone_aware": True},
    {"type": "timestamp", "timezone_aware": False},
], ids=lambda s: "-".join(str(v) for v in s.values()))
def test_types_agree_with_akad_validate(dataset: dict[str, Any], spec: dict[str, Any]) -> None:
    contract = _contract(dataset, [{"name": name, **spec} for name in ["id", *_COLUMNS]])

    def verdicts(result: Any) -> dict[str, ClauseStatus]:
        return {c.clause_target: c.status for c in result.clause_results if c.clause_type == "schema.column_type"}

    assert verdicts(check_compatibility(contract)) == verdicts(engine.validate(contract))
