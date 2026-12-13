"""Tests for Issue #48: Parquet directories and hive partitions, integers that
stay integers, duplicate column names, ArrowDtype time zones, and `akad infer`
output that validates the data it came from."""
from __future__ import annotations

import random
import warnings
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml
from sqlalchemy import create_engine, text
from typer.testing import CliRunner

from akad.cli import app
from akad.contract_loader import load_contract
from akad.engine import validate, validate_dataframe
from akad.models.contract import ColumnType, DataContract, DatasetSpec
from akad.models.result import ClauseStatus, OverallStatus
from akad.policy import SecurityPolicy, SecurityPolicyError, use_policy
from akad.profiler import (
    ProfilerWarning,
    _infer_column_type,
    contract_to_yaml_dict,
    generate_contract,
    profile_dataframe,
)
from akad.readers.base import arrow_to_pandas
from akad.readers.parquet_reader import ParquetReader
from akad.readers.sql_reader import SQLReader
from akad.validators.quality_validator import QualityValidator
from akad.validators.schema_validator import SchemaValidator

BIG = 2**53 + 1  # 9007199254740993: no float64 holds it exactly


def _contract(location: str = "x.parquet", **sections: Any) -> DataContract:
    raw: dict[str, Any] = {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": location},
        **sections,
    }
    return DataContract.model_validate(raw)


def _clauses(result, clause_type: str) -> list:
    return [c for c in result.clause_results if c.clause_type == clause_type]


# ─── 1. Directories and hive partitions ──────────────────────────────────────

@pytest.fixture()
def plain_dir(tmp_path: Path) -> Path:
    d = tmp_path / "ds"
    d.mkdir()
    pq.write_table(pa.table({"id": [1, 2], "x": [1.0, 2.0]}), d / "part-0.parquet")
    pq.write_table(pa.table({"id": [3], "x": [3.0]}), d / "part-1.parquet")
    return d


@pytest.fixture()
def hive_dir(tmp_path: Path) -> Path:
    d = tmp_path / "hive"
    for period, ids in (("2024-06", [1, 2]), ("2024-07", [3])):
        (d / f"period={period}").mkdir(parents=True)
        pq.write_table(pa.table({"id": ids, "v": [10] * len(ids)}), d / f"period={period}" / "p.parquet")
    return d


class TestParquetDirectories:
    def test_directory_with_pruning_reads_every_file(self, plain_dir):
        # Before the fix, pruning called pq.read_schema(<dir>) and the run was ERROR.
        res = validate(_contract(str(plain_dir), schema={"columns": [{"name": "id", "type": "long"}]}))
        assert res.overall_status == OverallStatus.COMPLIANT, res.error_message
        assert res.row_count == 3

    def test_directory_metadata_row_count(self, plain_dir, hive_dir):
        reader = ParquetReader()
        assert reader.read_metadata_row_count(DatasetSpec(format="parquet", location=str(plain_dir))) == 3
        assert reader.read_metadata_row_count(DatasetSpec(format="parquet", location=str(hive_dir))) == 3

    def test_hive_partition_column_survives_pruning(self, hive_dir):
        contract = _contract(str(hive_dir), schema={"columns": [
            {"name": "id", "type": "long"},
            {"name": "period", "type": "string", "allowed_values": ["2024-06", "2024-07"]},
        ]})
        res = validate(contract)
        assert res.overall_status == OverallStatus.COMPLIANT, [c.message for c in res.clause_results]
        assert res.row_count == 3

    def test_partition_column_is_a_plain_column(self, hive_dir):
        df = ParquetReader().read(DatasetSpec(format="parquet", location=str(hive_dir)))
        assert sorted(df.columns) == ["id", "period", "v"]
        assert sorted(df["period"].tolist()) == ["2024-06", "2024-06", "2024-07"]
        assert not isinstance(df["period"].dtype, pd.CategoricalDtype)

    def test_pruning_keeps_only_required_columns_including_partitions(self, hive_dir):
        spec = DatasetSpec(format="parquet", location=str(hive_dir))
        assert ParquetReader().read(spec, columns=["period"]).columns.tolist() == ["period"]
        assert ParquetReader().read(spec, columns=["id"]).columns.tolist() == ["id"]

    def test_filter_on_partition_column(self, hive_dir):
        spec = DatasetSpec(format="parquet", location=str(hive_dir))
        df = ParquetReader().read(spec, columns=["id"], filters=[("period", "=", "2024-07")])
        assert df["id"].tolist() == [3]

    def test_breach_in_partition_column_is_reported(self, hive_dir):
        contract = _contract(str(hive_dir), schema={"columns": [
            {"name": "period", "type": "string", "allowed_values": ["2024-06"]},
        ]})
        res = validate(contract)
        assert res.overall_status == OverallStatus.BREACH
        assert "2024-07" in _clauses(res, "schema.allowed_values")[0].observed

    def test_integer_partition_works_as_period_column(self, tmp_path):
        d = tmp_path / "by_month"
        for month in (202406, 202407):
            (d / f"month={month}").mkdir(parents=True)
            pq.write_table(pa.table({"id": [month % 100]}), d / f"month={month}" / "p.parquet")
        contract = _contract(
            str(d),
            periods={"column": "month"},
            row_rules=[{"name": "positive", "expect": "id > 0"}],
        )
        res = validate(contract, periods="2024-07")
        assert res.overall_status == OverallStatus.COMPLIANT, [c.message for c in res.clause_results]
        assert res.row_count == 1


class TestDirectoriesAndSecurityPolicy:
    def test_directory_under_an_allowed_prefix_is_read(self, hive_dir):
        contract = _contract(str(hive_dir), schema={"columns": [{"name": "period", "type": "string"}]})
        res = validate(contract, policy=SecurityPolicy(allowed_locations=(str(hive_dir.parent),)))
        assert res.overall_status == OverallStatus.COMPLIANT, res.error_message

    def test_directory_outside_the_allowed_prefixes_is_refused(self, hive_dir, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        contract = _contract(str(hive_dir), schema={"columns": [{"name": "period", "type": "string"}]})
        res = validate(contract, policy=SecurityPolicy(allowed_locations=(str(elsewhere),)))
        assert res.overall_status == OverallStatus.ERROR
        assert "outside the locations the security policy allows" in (res.error_message or "")

    def test_directory_uri_with_options_is_refused_before_any_read(self):
        spec = DatasetSpec(format="parquet", location="s3://bucket/table/?endpoint_override=10.0.0.1")
        with use_policy(SecurityPolicy()), pytest.raises(SecurityPolicyError, match="URI options"):
            ParquetReader().read(spec, columns=["id"])
        with use_policy(SecurityPolicy()), pytest.raises(SecurityPolicyError, match="URI options"):
            ParquetReader().read_metadata_row_count(spec)


# ─── 2. Integers never become floats ─────────────────────────────────────────

class TestIntegersStayIntegers:
    @pytest.fixture()
    def big_ids(self, tmp_path: Path) -> Path:
        p = tmp_path / "ids.parquet"
        pq.write_table(pa.table({
            "id": pa.array([BIG, BIG - 1, None], pa.int64()),
            "flag": pa.array([True, None, False], pa.bool_()),
        }), p)
        return p

    def test_reader_gives_nullable_dtypes(self, big_ids):
        df = ParquetReader().read(DatasetSpec(format="parquet", location=str(big_ids)))
        assert str(df["id"].dtype) == "Int64"
        assert str(df["flag"].dtype) == "boolean"
        assert df["id"].iloc[0] == BIG
        assert df["id"].iloc[0] != df["id"].iloc[1]

    def test_no_false_duplicates_and_max_value_breach_found(self, big_ids):
        contract = _contract(
            str(big_ids),
            schema={"columns": [{"name": "id", "type": "long"}, {"name": "flag", "type": "boolean"}]},
            quality=[{"column": "id", "max_duplicate_percentage": 0, "max_value": BIG - 1}],
        )
        res = validate(contract)
        assert _clauses(res, "quality.duplicate_percentage")[0].status == ClauseStatus.PASS
        max_clause = _clauses(res, "quality.max_value")[0]
        assert max_clause.status == ClauseStatus.FAIL
        assert max_clause.observed == str(BIG)
        assert all(c.status == ClauseStatus.PASS for c in _clauses(res, "schema.column_type"))

    def test_quality_bound_compares_numpy_int64_exactly(self):
        # Plain int64 column (no nulls): NumPy would round BIG to 2**53 before comparing.
        df = pd.DataFrame({"id": np.array([BIG], dtype="int64")})
        res = QualityValidator().validate(df, _contract(quality=[{"column": "id", "max_value": 2**53}]), None)
        assert res[0].status == ClauseStatus.FAIL

    def test_arrow_input_to_validate_dataframe_keeps_integers(self):
        table = pa.table({"id": pa.array([BIG, BIG - 1, None], pa.int64())})
        contract = _contract(quality=[{"column": "id", "max_duplicate_percentage": 0}])
        res = validate_dataframe(table, contract)
        assert res.overall_status == OverallStatus.COMPLIANT
        batch = table.to_batches()[0]
        assert validate_dataframe(batch, contract).overall_status == OverallStatus.COMPLIANT

    def test_every_integer_width_maps_to_a_nullable_dtype(self):
        table = pa.table({
            str(t): pa.array([1, None], t)
            for t in (pa.int8(), pa.int16(), pa.int32(), pa.int64(),
                      pa.uint8(), pa.uint16(), pa.uint32(), pa.uint64())
        })
        df = arrow_to_pandas(table)
        assert all(pd.api.types.is_integer_dtype(df[c]) for c in df.columns)
        assert df["uint64"].dtype == pd.UInt64Dtype()

    def test_other_types_keep_their_default_conversion(self):
        table = pa.table({"f": pa.array([1.5, None]), "s": pa.array(["a", None])})
        assert arrow_to_pandas(table)["f"].dtype == np.float64

    def test_nullable_dtypes_work_in_business_rules_and_sql_rules(self, tmp_path):
        p = tmp_path / "t.parquet"
        pq.write_table(pa.table({
            "id": pa.array([1, 2, 3, 4], pa.int64()),
            "amount": pa.array([BIG, 5, None, -1], pa.int64()),
            "active": pa.array([True, None, False, True], pa.bool_()),
        }), p)
        contract = _contract(
            str(p),
            business_rules=[{"name": "amount_positive", "expression": "amount.isnull() | (amount > 0)",
                             "key": ["id"]}],
            row_rules=[{"name": "active_amount", "where": "active", "expect": "amount > 0", "key": ["id"]}],
        )
        res = validate(contract)
        br = _clauses(res, "business_rule")[0]
        assert br.status == ClauseStatus.FAIL
        assert br.violating_keys == [{"id": 4}]
        row = next(c for c in res.clause_results if c.clause_target == "active_amount")
        assert row.status == ClauseStatus.FAIL, row.message
        assert row.violating_keys == [{"id": 4}]


class TestSqlReaderKeepsIntegers:
    """The SQL reader had the same bug: pandas' default read turns an integer
    column with a NULL into float64."""

    @pytest.fixture()
    def db_url(self, tmp_path: Path) -> str:
        url = f"sqlite:///{(tmp_path / 't.db').as_posix()}"
        engine = create_engine(url)
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE t (id INTEGER, n INTEGER, flag BOOLEAN, f REAL, s TEXT, ts DATETIME)"
            ))
            conn.execute(text(
                "INSERT INTO t VALUES (:big, 1, 1, 1.5, 'a', '2024-01-01 10:00:00'), "
                "(:big_minus_1, 2, NULL, NULL, NULL, NULL), (NULL, 3, 0, 2.5, 'b', '2024-01-02 10:00:00')"
            ), {"big": BIG, "big_minus_1": BIG - 1})
        engine.dispose()
        return url

    def _spec(self, url: str) -> DatasetSpec:
        return DatasetSpec(format="sql", connection_string=url, table_name="t")

    def test_integers_and_booleans_are_nullable_and_exact(self, db_url):
        with use_policy(SecurityPolicy()):
            df = SQLReader().read(self._spec(db_url))
        assert str(df["id"].dtype) == "Int64"
        assert str(df["n"].dtype) == "Int64"
        assert str(df["flag"].dtype) == "boolean"
        assert df["id"].tolist()[:2] == [BIG, BIG - 1]
        assert df["id"].isna().tolist() == [False, False, True]

    def test_other_columns_keep_the_default_dtypes(self, db_url):
        engine = create_engine(db_url)
        with engine.connect() as conn:
            default = pd.read_sql_table("t", conn)
        engine.dispose()
        with use_policy(SecurityPolicy()):
            df = SQLReader().read(self._spec(db_url))
        for column in ("f", "s", "ts"):
            assert df[column].dtype == default[column].dtype, column
            pd.testing.assert_series_equal(df[column], default[column])

    def test_no_false_duplicates_and_max_value_breach_found(self, db_url):
        contract = DataContract.model_validate({
            "apiVersion": "datacontract/v1",
            "kind": "DataContract",
            "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
            "dataset": {"format": "sql", "connection_string": db_url, "table_name": "t"},
            "schema": {"columns": [{"name": "id", "type": "long"}, {"name": "flag", "type": "boolean"}]},
            "quality": [{"column": "id", "max_duplicate_percentage": 0, "max_value": BIG - 1}],
        })
        res = validate(contract, policy=SecurityPolicy())
        assert res.overall_status == OverallStatus.BREACH, res.error_message
        assert _clauses(res, "quality.duplicate_percentage")[0].status == ClauseStatus.PASS
        max_clause = _clauses(res, "quality.max_value")[0]
        assert max_clause.status == ClauseStatus.FAIL
        assert max_clause.observed == str(BIG)
        assert all(c.status == ClauseStatus.PASS for c in _clauses(res, "schema.column_type"))


# ─── 3. Duplicate column names ───────────────────────────────────────────────

class TestDuplicateColumns:
    @pytest.fixture()
    def df(self) -> pd.DataFrame:
        return pd.DataFrame([[1, 2, "x"], [3, 4, "y"]], columns=["a", "a", "b"])

    @pytest.fixture()
    def contract(self) -> DataContract:
        return _contract(
            schema={"columns": [{"name": "a", "type": "integer", "nullable": False},
                                {"name": "b", "type": "string", "allowed_values": ["z"]}]},
            quality=[{"column": "b", "max_null_percentage": 0}, {"column": "a", "min_value": 10}],
            business_rules=[{"name": "a_small", "expression": "a < 2"}],
        )

    def test_duplicate_is_its_own_fail_and_other_breaches_still_show(self, df, contract):
        res = validate_dataframe(df, contract)
        assert res.overall_status == OverallStatus.BREACH
        assert not [c for c in res.clause_results if c.status == ClauseStatus.ERROR]
        dup = _clauses(res, "schema.duplicate_columns")
        assert len(dup) == 1
        assert dup[0].clause_target == "a" and dup[0].status == ClauseStatus.FAIL
        assert "2 columns" in dup[0].observed
        assert _clauses(res, "schema.allowed_values")[0].status == ClauseStatus.FAIL
        assert _clauses(res, "quality.min_value")[0].status == ClauseStatus.FAIL
        # Checks read the first column named "a" ([1, 3]).
        assert _clauses(res, "quality.min_value")[0].observed == "1"
        assert _clauses(res, "business_rule")[0].observed == "1 violating row(s)"

    def test_reported_without_a_schema_section(self, df):
        res = validate_dataframe(df, _contract(quality=[{"column": "a", "max_null_percentage": 0}]))
        assert res.overall_status == OverallStatus.BREACH
        assert _clauses(res, "schema.duplicate_columns")[0].clause_target == "a"
        assert _clauses(res, "quality.null_percentage")[0].status == ClauseStatus.PASS

    def test_one_clause_per_repeated_name(self):
        df = pd.DataFrame([[1, 2, 3, 4, 5]], columns=["a", "a", "b", "b", "b"])
        res = validate_dataframe(df, _contract())
        assert {(c.clause_target, c.observed) for c in _clauses(res, "schema.duplicate_columns")} == {
            ("a", '2 columns named "a"'), ("b", '3 columns named "b"'),
        }

    def test_validators_called_directly_handle_duplicates(self, df, contract):
        schema = SchemaValidator().validate(df, contract, None)
        assert schema[0].clause_type == "schema.duplicate_columns"
        assert any(c.clause_type == "schema.allowed_values" and c.status == ClauseStatus.FAIL for c in schema)
        quality = QualityValidator().validate(df, contract, None)
        assert all(c.status != ClauseStatus.ERROR for c in quality)

    def test_sql_rules_still_run(self, df):
        contract = _contract(row_rules=[{"name": "a_positive", "expect": "a > 0"}])
        res = validate_dataframe(df, contract)
        assert next(c for c in res.clause_results if c.clause_target == "a_positive").status == ClauseStatus.PASS


# ─── 4. ArrowDtype timestamps ────────────────────────────────────────────────

class TestArrowDtypeTimestamps:
    @pytest.fixture()
    def df(self) -> pd.DataFrame:
        return pa.table({
            "tz": pa.array([pd.Timestamp("2024-01-01", tz="UTC")], pa.timestamp("us", tz="UTC")),
            "naive": pa.array([pd.Timestamp("2024-01-01")], pa.timestamp("us")),
            "d": pa.array([date(2024, 1, 1)], pa.date32()),
        }).to_pandas(types_mapper=pd.ArrowDtype)

    @pytest.mark.parametrize(("column", "aware", "ok"), [
        ("tz", True, True), ("tz", False, False), ("tz", None, True),
        ("naive", True, False), ("naive", False, True), ("naive", None, True),
        ("d", None, False),
    ])
    def test_timezone_aware(self, df, column, aware, ok):
        spec: dict[str, Any] = {"name": column, "type": "timestamp"}
        if aware is not None:
            spec["timezone_aware"] = aware
        res = SchemaValidator().validate(df, _contract(schema={"columns": [spec]}), None)
        assert (res[0].status == ClauseStatus.PASS) is ok

    def test_arrow_date_and_timestamp_are_dates(self, df):
        contract = _contract(schema={"columns": [{"name": "d", "type": "date"}, {"name": "tz", "type": "date"}]})
        assert all(c.status == ClauseStatus.PASS for c in SchemaValidator().validate(df, contract, None))


# ─── 5. `akad infer` ─────────────────────────────────────────────────────────

def _roundtrip(df: pd.DataFrame, tmp_path: Path, label: str = "c"):
    contract = generate_contract(df, name="t", dataset_format="parquet", owner_team="t",
                                 owner_email="t@example.com", location="x.parquet")
    path = tmp_path / f"{label}.yaml"
    path.write_text(yaml.safe_dump(contract_to_yaml_dict(contract), sort_keys=False), encoding="utf-8")
    return validate_dataframe(df, load_contract(path))


def _failures(result) -> list[str]:
    return [f"{c.clause_type} {c.clause_target}: {c.message}"
            for c in result.clause_results if c.status != ClauseStatus.PASS]


class TestInferTypes:
    def test_nullable_boolean_as_parquet_delivered_it_before(self):
        s = pa.table({"f": pa.array([True, None, False])}).to_pandas()["f"]  # object column
        assert _infer_column_type(s) == ColumnType.BOOLEAN

    def test_boolean_extension_dtypes(self):
        assert _infer_column_type(pd.Series([True, None], dtype="boolean")) == ColumnType.BOOLEAN
        assert _infer_column_type(pd.Series([True, None], dtype=pd.ArrowDtype(pa.bool_()))) == ColumnType.BOOLEAN

    @pytest.mark.parametrize("mapper", [None, pd.ArrowDtype])
    def test_list_and_struct_columns(self, mapper, tmp_path):
        table = pa.table({
            "tags": pa.array([["a"], ["b", "c"], [], None], pa.list_(pa.string())),
            "s": pa.array([{"a": 1}, {"a": 2}, {"a": 1}, None], pa.struct([("a", pa.int64())])),
        })
        df = table.to_pandas(types_mapper=mapper)
        assert _infer_column_type(df["tags"]) == ColumnType.ARRAY
        assert _infer_column_type(df["s"]) == ColumnType.STRUCT
        res = _roundtrip(df, tmp_path)
        assert res.overall_status == OverallStatus.COMPLIANT, _failures(res)

    def test_arrow_dtype_frame(self, tmp_path):
        df = pa.table({
            "d": pa.array([date(2024, 1, 1), None], pa.date32()),
            "dec": pa.array([Decimal("1.005"), Decimal("2.10")], pa.decimal128(10, 3)),
            "ts": pa.array([pd.Timestamp("2024-01-01", tz="UTC"), None], pa.timestamp("us", tz="UTC")),
            "i": pa.array([BIG, None], pa.int64()),
            "s": pa.array(["x", "y"]),
        }).to_pandas(types_mapper=pd.ArrowDtype)
        assert [_infer_column_type(df[c]) for c in df.columns] == [
            ColumnType.DATE, ColumnType.DECIMAL, ColumnType.TIMESTAMP, ColumnType.INTEGER, ColumnType.STRING,
        ]
        res = _roundtrip(df, tmp_path)
        assert res.overall_status == OverallStatus.COMPLIANT, _failures(res)

    def test_mixed_type_object_column_is_string_with_warning(self, tmp_path):
        df = pd.DataFrame({"m": pd.Series(["a", 1, "a", 1, None], dtype=object)})
        with pytest.warns(ProfilerWarning, match=r'Column "m" holds int, str values; inferred as string'):
            profile = profile_dataframe(df)
        column = profile["schema"]["columns"][0]
        assert column["type"] == "string"
        assert "allowed_values" not in column
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ProfilerWarning)
            res = _roundtrip(df, tmp_path)
        # Exactly what the warning said: the type check fails, nothing else does.
        assert _failures(res) == [
            'schema.column_type m: Column "m" type mismatch: expected string, got object',
        ]

    def test_big_integer_bounds_hold_the_exact_values(self, tmp_path):
        df = pd.DataFrame({"id": pd.array([BIG, -BIG, None], dtype="Int64")})
        rule = profile_dataframe(df)["quality"][0]
        assert rule["min_value"] <= -BIG and rule["max_value"] >= BIG
        res = _roundtrip(df, tmp_path)
        assert res.overall_status == OverallStatus.COMPLIANT, _failures(res)

    def test_repeated_column_names_are_refused(self):
        df = pd.DataFrame([[1, 2]], columns=["a", "a"])
        with pytest.raises(ValueError, match=r"repeated column names: \['a'\]"):
            profile_dataframe(df)


# Column generators for the property test: each takes (rng, n) and returns a
# Series that may hold nulls.
def _nulls(rng: random.Random, values: list) -> list:
    return [None if rng.random() < 0.3 else v for v in values]


_GENERATORS = {
    "int": lambda rng, n: pd.Series([rng.randint(-1000, 1000) for _ in range(n)], dtype="int64"),
    "nullable_int": lambda rng, n: pd.Series(_nulls(rng, [rng.randint(0, 2**62) for _ in range(n)]), dtype="Int64"),
    "float_nan": lambda rng, n: pd.Series(_nulls(rng, [rng.uniform(-1e6, 1e6) for _ in range(n)]), dtype="float64"),
    "float32": lambda rng, n: pd.Series([rng.uniform(-10, 10) for _ in range(n)], dtype="float32"),
    "bool": lambda rng, n: pd.Series([rng.random() < 0.5 for _ in range(n)], dtype=bool),
    "object_bool": lambda rng, n: pd.Series(_nulls(rng, [rng.random() < 0.5 for _ in range(n)]), dtype=object),
    "boolean": lambda rng, n: pd.Series(_nulls(rng, [rng.random() < 0.5 for _ in range(n)]), dtype="boolean"),
    "category_str": lambda rng, n: pd.Series(_nulls(rng, [rng.choice("ABC") for _ in range(n)]), dtype="category"),
    "str": lambda rng, n: pd.Series(_nulls(rng, [rng.choice(["x", "y", "z", "w"]) for _ in range(n)])),
    "id_str": lambda _rng, n: pd.Series([f"ID{i}" for i in range(n)]),
    "naive_ts": lambda rng, n: pd.Series(pd.to_datetime(
        _nulls(rng, [f"2024-01-{rng.randint(1, 28):02d}" for _ in range(n)]))),
    "tz_ts": lambda rng, n: pd.Series(pd.to_datetime(
        _nulls(rng, [f"2024-02-{rng.randint(1, 28):02d}" for _ in range(n)])).tz_localize("UTC")),
    "decimal": lambda rng, n: pd.Series(_nulls(rng, [Decimal(rng.randint(0, 10**6)) / 1000 for _ in range(n)]),
                                        dtype=object),
    "date": lambda rng, n: pd.Series(_nulls(rng, [date(2024, 3, rng.randint(1, 28)) for _ in range(n)]),
                                     dtype=object),
    "list": lambda rng, n: pd.Series(_nulls(rng, [list("ab"[: rng.randint(0, 2)]) for _ in range(n)]),
                                     dtype=object),
    "struct": lambda rng, n: pd.Series(_nulls(rng, [{"k": rng.randint(0, 3)} for _ in range(n)]), dtype=object),
    "all_null": lambda _rng, n: pd.Series([None] * n, dtype=object),
}


def _random_frame(seed: int) -> pd.DataFrame:
    rng = random.Random(seed)  # noqa: S311 - reproducible test data, not security
    n = rng.randint(1, 40)
    kinds = rng.sample(sorted(_GENERATORS), k=rng.randint(3, 8))
    return pd.DataFrame({f"{kind}_{i}": _GENERATORS[kind](rng, n) for i, kind in enumerate(kinds)})


class TestInferRoundTripProperty:
    """Property: for any frame of supported column kinds (with nulls), the
    contract `infer` writes validates that same frame as COMPLIANT, with no
    ProfilerWarning."""

    @pytest.mark.parametrize("seed", range(60))
    def test_in_memory_frame(self, seed, tmp_path):
        df = _random_frame(seed)
        with warnings.catch_warnings():
            warnings.simplefilter("error", ProfilerWarning)
            res = _roundtrip(df, tmp_path)
        assert res.overall_status == OverallStatus.COMPLIANT, (df.dtypes.to_dict(), _failures(res))

    @pytest.mark.parametrize("seed", range(0, 60, 3))
    def test_frame_read_back_from_parquet(self, seed, tmp_path):
        df = _random_frame(seed)
        path = tmp_path / "data.parquet"
        pq.write_table(pa.Table.from_pandas(df, preserve_index=False), path)
        read = ParquetReader().read(DatasetSpec(format="parquet", location=str(path)))
        with warnings.catch_warnings():
            warnings.simplefilter("error", ProfilerWarning)
            res = _roundtrip(read, tmp_path)
        assert res.overall_status == OverallStatus.COMPLIANT, (read.dtypes.to_dict(), _failures(res))


class TestInferCli:
    def test_infer_hive_directory_and_validate_it(self, hive_dir, tmp_path):
        out = tmp_path / "c.yaml"
        result = CliRunner().invoke(app, ["infer", "--name", "t", "--location", str(hive_dir), "-o", str(out)])
        assert result.exit_code == 0, result.output
        names = [c.name for c in load_contract(out).schema_.columns]  # type: ignore[union-attr]
        assert sorted(names) == ["id", "period", "v"]
        assert validate(load_contract(out)).overall_status == OverallStatus.COMPLIANT

    def test_infer_prints_profiler_warnings(self, tmp_path):
        p = tmp_path / "bin.parquet"
        # A binary column reads back as Python bytes: no contract type fits it.
        pq.write_table(pa.table({"c": pa.array([b"a", b"b"], pa.binary())}), p)
        result = CliRunner().invoke(app, ["infer", "--name", "t", "--location", str(p)])
        assert result.exit_code == 0, result.output
        assert 'Warning: Column "c" holds bytes values; inferred as string' in result.output
