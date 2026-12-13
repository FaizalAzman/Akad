"""Issue #63, part 1: `akad compat` checks the contract's schema section
against the producer's schema (Parquet footers and partition keys, the SQL
catalog, the Iceberg table schema) without reading rows.

The type verdicts must agree with `akad validate`'s schema check: the
cross-check tests write one non-null value of each producer type, run both,
and compare the verdict for every contract type.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any

import jsonschema
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml
from typer.testing import CliRunner

import akad
from akad import engine
from akad.cli import app
from akad.compat import (
    ACCEPTED_KINDS,
    ProducerColumn,
    arrow_kind,
    check_compatibility,
    compare_schema,
    sql_kind,
)
from akad.models.contract import ColumnType, DataContract
from akad.models.result import ClauseStatus, OverallStatus
from akad.policy import SecurityPolicy
from akad.result_schema import load_result_schema

runner = CliRunner()


def _contract(dataset: dict[str, Any], columns: list[dict[str, Any]] | None, **schema: Any) -> DataContract:
    raw: dict[str, Any] = {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "c63", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": dataset,
    }
    if columns is not None:
        raw["schema"] = {"columns": columns, **schema}
    return DataContract.model_validate(raw)


def _clause(result: akad.ValidationResult, clause_type: str, target: str | None) -> akad.ClauseResult:
    found = [c for c in result.clause_results if c.clause_type == clause_type and c.clause_target == target]
    assert len(found) == 1, (clause_type, target, result.clause_results)
    return found[0]


# ─── Parquet ─────────────────────────────────────────────────────────────────

SALES_SCHEMA = pa.schema([
    pa.field("sale_id", pa.int64(), nullable=False),
    pa.field("amount", pa.decimal128(10, 2), nullable=False),
    pa.field("currency", pa.string()),
    pa.field("sold_at", pa.timestamp("us", tz="UTC")),
    pa.field("sold_on", pa.date32()),
])


@pytest.fixture
def sales_parquet(tmp_path: Path) -> Path:
    table = pa.table({
        "sale_id": [1, 2], "amount": [Decimal("1.50"), Decimal("2.00")], "currency": ["MYR", None],
        "sold_at": [dt.datetime(2024, 1, 1, tzinfo=dt.UTC)] * 2, "sold_on": [dt.date(2024, 1, 1)] * 2,
    }, schema=SALES_SCHEMA)
    path = tmp_path / "sales.parquet"
    pq.write_table(table, path)
    return path


SALES_COLUMNS = [
    {"name": "sale_id", "type": "long", "nullable": False},
    {"name": "amount", "type": "decimal", "nullable": False},
    {"name": "currency", "type": "string", "allowed_values": ["MYR"]},
    {"name": "sold_at", "type": "timestamp", "timezone_aware": True},
    {"name": "sold_on", "type": "date"},
]


class TestParquet:
    def test_matching_schema_is_compatible(self, sales_parquet: Path) -> None:
        result = check_compatibility(_contract({"format": "parquet", "location": str(sales_parquet)}, SALES_COLUMNS))
        assert result.overall_status == OverallStatus.COMPLIANT, result.clause_results
        assert result.row_count is None
        assert {c.clause_type for c in result.clause_results} == {
            "schema.column_type", "schema.declared_nullable",
        }
        assert _clause(result, "schema.column_type", "amount").observed == {
            "dtype": "decimal128(10, 2)", "reads_as": "decimal",
        }

    def test_missing_column_wrong_type_and_tz(self, sales_parquet: Path) -> None:
        columns = [
            {"name": "sale_id", "type": "string"},
            {"name": "sold_at", "type": "timestamp", "timezone_aware": False},
            {"name": "sold_on", "type": "timestamp"},
            {"name": "region", "type": "string"},
        ]
        result = check_compatibility(_contract({"format": "parquet", "location": str(sales_parquet)}, columns))
        assert result.overall_status == OverallStatus.BREACH
        failed = {(c.clause_type, c.clause_target) for c in result.failed_clauses}
        assert failed == {
            ("schema.column_type", "sale_id"), ("schema.column_type", "sold_at"),
            ("schema.column_type", "sold_on"), ("schema.column_exists", "region"),
        }
        message = _clause(result, "schema.column_type", "sold_at").message
        assert "expected timestamp (timezone-naive)" in message
        assert "timestamp[us, tz=UTC] (read as timestamp (timezone-aware))" in message

    def test_nullable_producer_column_fails_a_non_nullable_contract_column(self, sales_parquet: Path) -> None:
        columns = [{"name": "currency", "type": "string", "nullable": False}]
        result = check_compatibility(_contract({"format": "parquet", "location": str(sales_parquet)}, columns))
        assert result.overall_status == OverallStatus.BREACH
        clause = _clause(result, "schema.declared_nullable", "currency")
        assert clause.status == ClauseStatus.FAIL
        assert clause.expected == {"nullable": False} and clause.observed == {"nullable": True}
        assert "--skip-nullability" in clause.message

        skipped = check_compatibility(
            _contract({"format": "parquet", "location": str(sales_parquet)}, columns), skip_nullability=True,
        )
        assert skipped.overall_status == OverallStatus.COMPLIANT
        assert _clause(skipped, "schema.declared_nullable", "currency").status == ClauseStatus.SKIPPED

    def test_extra_columns(self, sales_parquet: Path) -> None:
        dataset = {"format": "parquet", "location": str(sales_parquet)}
        result = check_compatibility(_contract(dataset, SALES_COLUMNS[:2], enforce_no_extra_columns=True))
        assert result.overall_status == OverallStatus.BREACH
        assert _clause(result, "schema.no_extra_columns", None).observed == {
            "extra_columns": ["currency", "sold_at", "sold_on"],
        }
        # Without enforce_no_extra_columns, extra producer columns are fine.
        assert check_compatibility(_contract(dataset, SALES_COLUMNS[:2])).overall_status == OverallStatus.COMPLIANT

    def test_hive_partitioned_directory(self, tmp_path: Path) -> None:
        root = tmp_path / "sales"
        for year in (2023, 2024):
            part = root / f"year={year}" / "region=eu"
            part.mkdir(parents=True)
            pq.write_table(pa.table({"sale_id": pa.array([1], pa.int64())}), part / "part-0.parquet")
        columns = [
            {"name": "sale_id", "type": "integer"},
            {"name": "year", "type": "integer", "nullable": False},
            {"name": "region", "type": "string", "nullable": False},
        ]
        result = check_compatibility(_contract({"format": "parquet", "location": str(root)}, columns))
        assert result.overall_status == OverallStatus.COMPLIANT, result.clause_results
        # Partition keys: no file records their nullability.
        clause = _clause(result, "schema.declared_nullable", "year")
        assert clause.status == ClauseStatus.SKIPPED
        assert "hive partition key" in clause.observed["reason"]

    def test_reads_no_rows(self, sales_parquet: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from akad.readers.parquet_reader import ParquetReader

        def no_rows(*_a: Any, **_k: Any) -> None:
            raise AssertionError("akad compat read rows")

        monkeypatch.setattr(ParquetReader, "read_arrow", no_rows)
        monkeypatch.setattr(ParquetReader, "read", no_rows)
        result = check_compatibility(_contract({"format": "parquet", "location": str(sales_parquet)}, SALES_COLUMNS))
        assert result.overall_status == OverallStatus.COMPLIANT

    def test_duplicate_column_names_are_an_error_as_in_validate(self, tmp_path: Path) -> None:
        # pyarrow.dataset refuses such a file, for akad validate too.
        path = tmp_path / "dup.parquet"
        pq.write_table(pa.Table.from_arrays([pa.array([1]), pa.array(["x"])], names=["a", "a"]), path)
        contract = _contract({"format": "parquet", "location": str(path)}, [{"name": "a", "type": "integer"}])
        assert check_compatibility(contract).overall_status == OverallStatus.ERROR
        assert engine.validate(contract).overall_status == OverallStatus.ERROR

    def test_unreadable_location_is_an_error(self, tmp_path: Path) -> None:
        result = check_compatibility(_contract(
            {"format": "parquet", "location": str(tmp_path / "missing.parquet")}, SALES_COLUMNS,
        ))
        assert result.overall_status == OverallStatus.ERROR
        assert (result.error_message or "").startswith("Failed to read the producer schema: Cannot read Parquet")

    def test_location_outside_the_policy_is_refused(self, sales_parquet: Path, tmp_path: Path) -> None:
        contract = _contract({"format": "parquet", "location": str(sales_parquet)}, SALES_COLUMNS)
        policy = SecurityPolicy(allowed_locations=(str(tmp_path / "elsewhere"),))
        result = check_compatibility(contract, policy=policy)
        assert result.overall_status == OverallStatus.ERROR
        assert (result.error_message or "").startswith("Refused by the security policy")


class TestContractInput:
    def test_contract_without_schema_is_an_error(self, sales_parquet: Path) -> None:
        result = check_compatibility(_contract({"format": "parquet", "location": str(sales_parquet)}, None))
        assert result.overall_status == OverallStatus.ERROR
        assert "no schema section" in (result.error_message or "")

    def test_accepts_a_path_and_validates_against_the_result_schema(self, sales_parquet: Path, tmp_path: Path) -> None:
        path = tmp_path / "c.yaml"
        path.write_text(yaml.safe_dump(
            _contract({"format": "parquet", "location": str(sales_parquet)}, SALES_COLUMNS)
            .model_dump(by_alias=True, mode="json"),
        ), encoding="utf-8")
        result = akad.check_compatibility(path)
        assert result.overall_status == OverallStatus.COMPLIANT
        assert result.run_id and result.duration_ms is not None
        jsonschema.validate(result.to_dict(), load_result_schema())

    def test_unsupported_format_is_an_error(self) -> None:
        from akad.readers.base import DataReader
        from akad.readers.registry import register_reader, unregister_reader

        class Custom(DataReader):
            def read(self, spec: Any) -> Any:  # noqa: ARG002
                return None

            def get_last_modified(self, spec: Any) -> float:  # noqa: ARG002
                return 0.0

        register_reader("custom63", Custom)
        try:
            result = check_compatibility(_contract({"format": "custom63", "location": "x"}, SALES_COLUMNS))
        finally:
            unregister_reader("custom63")
        assert result.overall_status == OverallStatus.ERROR
        assert "dataset.format 'custom63' is not supported" in (result.error_message or "")


# ─── SQL ─────────────────────────────────────────────────────────────────────

def _sqlite(tmp_path: Path, ddl: str) -> str:
    db = tmp_path / "w.db"
    con = sqlite3.connect(db)
    con.executescript(ddl)
    con.close()
    return str(db)


class TestSql:
    DDL = """
        CREATE TABLE sales (
            sale_id INTEGER NOT NULL, amount NUMERIC(10, 2), currency VARCHAR(3) NOT NULL,
            sold_at DATETIME, sold_on DATE, active BOOLEAN, note TEXT
        );
    """

    def _dataset(self, tmp_path: Path, table: str = "sales") -> dict[str, Any]:
        return {"format": "sql", "connection_string": f"sqlite:///{_sqlite(tmp_path, self.DDL)}", "table_name": table}

    def test_columns_types_and_nullability(self, tmp_path: Path) -> None:
        columns = [
            {"name": "sale_id", "type": "integer", "nullable": False},
            {"name": "amount", "type": "float"},
            {"name": "currency", "type": "string", "nullable": False},
            {"name": "sold_at", "type": "timestamp", "timezone_aware": False},
            {"name": "sold_on", "type": "date"},
            {"name": "active", "type": "boolean"},
        ]
        result = check_compatibility(_contract(self._dataset(tmp_path), columns))
        assert result.overall_status == OverallStatus.COMPLIANT, result.failed_clauses

    def test_numeric_reads_as_float_and_nullable_column_fails(self, tmp_path: Path) -> None:
        columns = [
            {"name": "amount", "type": "decimal", "nullable": False},
            {"name": "sold_at", "type": "timestamp", "timezone_aware": True},
        ]
        result = check_compatibility(_contract(self._dataset(tmp_path), columns))
        failed = {(c.clause_type, c.clause_target): c for c in result.failed_clauses}
        assert set(failed) == {
            ("schema.column_type", "amount"), ("schema.declared_nullable", "amount"),
            ("schema.column_type", "sold_at"),
        }
        assert "NUMERIC(10, 2) (read as float)" in failed[("schema.column_type", "amount")].message

    def test_extra_columns_and_missing_table(self, tmp_path: Path) -> None:
        dataset = self._dataset(tmp_path)
        result = check_compatibility(_contract(dataset, [{"name": "sale_id", "type": "integer"}],
                                               enforce_no_extra_columns=True))
        assert _clause(result, "schema.no_extra_columns", None).observed["extra_columns"] == [
            "active", "amount", "currency", "note", "sold_at", "sold_on",
        ]
        missing = check_compatibility(_contract({**dataset, "table_name": "nope"}, [{"name": "a", "type": "string"}]))
        assert missing.overall_status == OverallStatus.ERROR
        assert "SQL table 'nope' does not exist" in (missing.error_message or "")

    def test_schema_qualified_table(self, tmp_path: Path) -> None:
        # SQLite's "main" schema stands in for a warehouse schema.
        result = check_compatibility(_contract(self._dataset(tmp_path, "main.sales"), [
            {"name": "sale_id", "type": "integer", "nullable": False},
        ]))
        assert result.overall_status == OverallStatus.COMPLIANT

    def test_policy_applies_to_the_connection_string(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TEST_DB63", _sqlite(tmp_path, self.DDL))
        contract = _contract(
            {"format": "sql", "connection_string": "sqlite:///${TEST_DB63}", "table_name": "sales"},
            [{"name": "sale_id", "type": "integer"}],
        )
        refused = check_compatibility(contract)
        assert refused.overall_status == OverallStatus.ERROR
        assert "AKAD_ALLOWED_ENV_VARS=TEST_DB63" in (refused.error_message or "")
        allowed = check_compatibility(contract, policy=SecurityPolicy(allowed_env_vars=("TEST_DB63",)))
        assert allowed.overall_status == OverallStatus.COMPLIANT

    def test_untyped_sqlite_column_is_skipped(self, tmp_path: Path) -> None:
        db = _sqlite(tmp_path, "CREATE TABLE t (loose);")
        result = check_compatibility(_contract(
            {"format": "sql", "connection_string": f"sqlite:///{db}", "table_name": "t"},
            [{"name": "loose", "type": "string"}],
        ))
        assert result.overall_status == OverallStatus.COMPLIANT
        assert _clause(result, "schema.column_type", "loose").status == ClauseStatus.SKIPPED


# ─── Agreement with akad validate's schema check ─────────────────────────────

# One non-null value per producer type. Arrow's null type is left out: it
# holds no value, and compat reports its type as SKIPPED.
ARROW_SAMPLES: dict[str, pa.Array] = {
    "int8": pa.array([1], pa.int8()),
    "int32": pa.array([1], pa.int32()),
    "int64": pa.array([1], pa.int64()),
    "uint8": pa.array([1], pa.uint8()),
    "float32": pa.array([1.5], pa.float32()),
    "float64": pa.array([1.5], pa.float64()),
    "bool": pa.array([True]),
    "string": pa.array(["x"]),
    "large_string": pa.array(["x"], pa.large_string()),
    "dictionary": pa.array(["x"]).dictionary_encode(),
    "date32": pa.array([dt.date(2024, 1, 1)], pa.date32()),
    "timestamp": pa.array([dt.datetime(2024, 1, 1)], pa.timestamp("us")),
    "timestamp_tz": pa.array([dt.datetime(2024, 1, 1, tzinfo=dt.UTC)], pa.timestamp("us", tz="UTC")),
    "timestamp_ns_tz": pa.array([dt.datetime(2024, 1, 1)], pa.timestamp("ns", tz="Asia/Kuala_Lumpur")),
    "decimal": pa.array([Decimal("1.25")], pa.decimal128(10, 2)),
    "list": pa.array([[1, 2]]),
    "fixed_list": pa.array([[1, 2]], pa.list_(pa.int64(), 2)),
    "map": pa.array([[("k", 1)]], pa.map_(pa.string(), pa.int64())),
    "struct": pa.array([{"a": 1}]),
    "binary": pa.array([b"x"]),
    "time": pa.array([dt.time(1, 2)], pa.time64("us")),
    "duration": pa.array([1], pa.duration("s")),
}

TYPE_CASES: list[dict[str, Any]] = [
    *({"type": t.value} for t in ColumnType),
    {"type": "timestamp", "timezone_aware": True},
    {"type": "timestamp", "timezone_aware": False},
]


def _verdicts(result: akad.ValidationResult) -> dict[str, ClauseStatus]:
    return {c.clause_target: c.status for c in result.clause_results if c.clause_type == "schema.column_type"}


@pytest.mark.parametrize("spec", TYPE_CASES, ids=lambda s: "-".join(str(v) for v in s.values()))
def test_parquet_types_agree_with_akad_validate(spec: dict[str, Any], tmp_path: Path) -> None:
    path = tmp_path / "all.parquet"
    pq.write_table(pa.table(ARROW_SAMPLES), path)
    contract = _contract(
        {"format": "parquet", "location": str(path)}, [{"name": name, **spec} for name in ARROW_SAMPLES],
    )
    assert _verdicts(check_compatibility(contract)) == _verdicts(engine.validate(contract))


SQL_SAMPLES = {
    # column: (declaration, a non-null value)
    "i": ("INTEGER", 1), "bi": ("BIGINT", 2), "r": ("REAL", 1.5), "n": ("NUMERIC(10, 2)", 1.25),
    "dec": ("DECIMAL(8, 3)", 2.5), "v": ("VARCHAR(5)", "x"), "t": ("TEXT", "y"), "b": ("BOOLEAN", 1),
    "d": ("DATE", "2024-01-01"), "dt": ("DATETIME", "2024-01-01 00:00:00"),
    "ts": ("TIMESTAMP", "2024-01-01 00:00:00"),
}


@pytest.mark.parametrize("spec", TYPE_CASES, ids=lambda s: "-".join(str(v) for v in s.values()))
def test_sql_types_agree_with_akad_validate(spec: dict[str, Any], tmp_path: Path) -> None:
    ddl = ", ".join(f"{name} {decl}" for name, (decl, _v) in SQL_SAMPLES.items())
    db = tmp_path / "s.db"
    con = sqlite3.connect(db)
    con.execute(f"CREATE TABLE s ({ddl})")
    placeholders = ", ".join("?" for _ in SQL_SAMPLES)
    con.execute(f"INSERT INTO s VALUES ({placeholders})", [v for _d, v in SQL_SAMPLES.values()])  # noqa: S608
    con.commit()
    con.close()
    contract = _contract(
        {"format": "sql", "connection_string": f"sqlite:///{db}", "table_name": "s"},
        [{"name": name, **spec} for name in SQL_SAMPLES],
    )
    assert _verdicts(check_compatibility(contract)) == _verdicts(engine.validate(contract))


class TestKinds:
    def test_every_contract_type_has_accepted_kinds(self) -> None:
        assert set(ACCEPTED_KINDS) == set(ColumnType)

    def test_arrow_null_and_extension_types(self) -> None:
        assert arrow_kind(pa.null()) == (None, None)
        assert arrow_kind(pa.dictionary(pa.int32(), pa.string())) == ("string", None)
        assert arrow_kind(pa.timestamp("ms", tz="UTC")) == ("timestamp", True)

    def test_sql_kinds(self) -> None:
        from sqlalchemy import ARRAY, JSON, TIMESTAMP, Enum, Integer, Interval, LargeBinary, Time, Uuid

        assert sql_kind(TIMESTAMP(timezone=True)) == ("timestamp", True)
        assert sql_kind(Enum("a", "b")) == ("string", None)
        assert sql_kind(ARRAY(Integer)) == ("array", None)
        assert sql_kind(JSON()) == (None, None)
        for other in (Uuid(), LargeBinary(), Time(), Interval()):
            assert sql_kind(other) == ("other", None), other

    def test_duplicate_producer_columns(self) -> None:
        contract = _contract({"format": "parquet", "location": "x"}, [{"name": "a", "type": "integer"}])
        clauses = compare_schema(contract, [
            ProducerColumn("a", "int64", "integer", None, True), ProducerColumn("a", "string", "string", None, True),
        ])
        assert [(c.clause_type, c.status, c.observed) for c in clauses] == [
            ("schema.duplicate_columns", ClauseStatus.FAIL, {"count": 2}),
            ("schema.column_type", ClauseStatus.PASS, {"dtype": "int64", "reads_as": "integer"}),   # the first one
        ]

    def test_compare_schema_without_schema_section(self) -> None:
        contract = _contract({"format": "parquet", "location": "x"}, None)
        assert compare_schema(contract, [ProducerColumn("a", "int64", "integer", None, True)]) == []


# ─── CLI ─────────────────────────────────────────────────────────────────────

def _write(tmp_path: Path, contract: DataContract) -> Path:
    path = tmp_path / "contract.yaml"
    path.write_text(yaml.safe_dump(contract.model_dump(by_alias=True, mode="json")), encoding="utf-8")
    return path


class TestCli:
    def test_compatible_exits_0(self, sales_parquet: Path, tmp_path: Path) -> None:
        path = _write(tmp_path, _contract({"format": "parquet", "location": str(sales_parquet)}, SALES_COLUMNS))
        result = runner.invoke(app, ["compat", "-c", str(path)])
        assert result.exit_code == 0, result.output
        assert "✓ producer schema is compatible: c63 v1.0.0" in result.output
        assert "7 passed, 0 failed, 0 skipped." in result.output

    def test_incompatible_exits_1(self, sales_parquet: Path, tmp_path: Path) -> None:
        columns = [{"name": "currency", "type": "integer", "nullable": False}, {"name": "gone", "type": "string"}]
        path = _write(tmp_path, _contract({"format": "parquet", "location": str(sales_parquet)}, columns))
        result = runner.invoke(app, ["compat", "-c", str(path)])
        assert result.exit_code == 1
        assert "INCOMPATIBLE" in result.output
        assert '[schema.column_exists] [gone] Column "gone" is declared in the contract' in result.output
        assert "[schema.declared_nullable] [currency]" in result.output

        skipped = runner.invoke(app, ["compat", "-c", str(path), "--skip-nullability"])
        assert skipped.exit_code == 1
        assert "Skipped clauses:" in skipped.output

    def test_json_output_is_to_dict(self, sales_parquet: Path, tmp_path: Path) -> None:
        path = _write(tmp_path, _contract({"format": "parquet", "location": str(sales_parquet)}, SALES_COLUMNS))
        result = runner.invoke(app, ["compat", "-c", str(path), "-o", "json"])
        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        jsonschema.validate(payload, load_result_schema())
        assert payload["overall_status"] == "COMPLIANT" and payload["row_count"] is None

    def test_errors_exit_2(self, tmp_path: Path) -> None:
        unreadable = _write(tmp_path, _contract(
            {"format": "parquet", "location": str(tmp_path / "missing.parquet")}, SALES_COLUMNS,
        ))
        result = runner.invoke(app, ["compat", "-c", str(unreadable)])
        assert result.exit_code == 2
        assert "could not be checked" in result.output
        assert runner.invoke(app, ["compat", "-c", str(tmp_path / "no.yaml")]).exit_code == 2
