"""Schema drift between the files of a Parquet directory (wishlist F2).

pyarrow takes a directory's schema from its first file: in a later file a
missing column reads as NULL, an extra one is dropped and another type is
cast. Each is reported instead of passing silently.
"""
from __future__ import annotations

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from akad import check_compatibility
from akad.differ import diff_contracts
from akad.engine import validate
from akad.models.contract import DataContract
from akad.models.result import ClauseStatus, OverallStatus
from akad.secrets import redact_result

ID = {"name": "id", "type": "integer"}
AMT = {"name": "amt", "type": "float"}


def _write(root, **files):
    for name, table in files.items():
        path = root / f"{name.replace('__', '/')}.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.table(table), path)
    return root


def _contract(location, columns=None, *, strict_columns=False, dataset=None, **extra) -> DataContract:
    data = {
        "apiVersion": "datacontract/v1", "kind": "DataContract",
        "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "a", "email": "a@example.com"}},
        "dataset": {"format": "parquet", "location": str(location), **(dataset or {})},
        "on_breach": "warn", **extra,
    }
    if columns is not None:
        data["schema"] = {"enforce_no_extra_columns": strict_columns, "columns": columns}
    return DataContract.model_validate(data)


def _drift(result):
    return [c for c in result.clause_results if c.clause_type == "schema.file_schema"]


RENAMED = {"p1": {"id": [1], "amt": [1.0]}, "p2": {"id": [2], "amount": [2.0]}}


@pytest.mark.parametrize("run", [validate, check_compatibility])
def test_a_column_missing_from_a_later_file_fails(tmp_path, run):
    result = run(_contract(_write(tmp_path, **RENAMED), [ID, AMT]))
    (clause,) = _drift(result)
    assert result.overall_status == OverallStatus.BREACH
    assert (clause.clause_target, clause.status) == ("amt", ClauseStatus.FAIL)
    assert clause.expected == {"files_differing": 0}
    assert clause.observed == {
        "files_differing": 1, "files_checked": 2, "problem": "missing", "files": ["p2.parquet"],
    }
    assert "p2.parquet" in clause.message


@pytest.mark.parametrize("run", [validate, check_compatibility])
def test_an_extra_column_in_a_later_file_fails_enforce_no_extra_columns(tmp_path, run):
    _write(tmp_path, p1={"id": [1]}, p2={"id": [2], "extra": ["x"]})
    (clause,) = _drift(run(_contract(tmp_path, [ID], strict_columns=True)))
    assert clause.observed["problem"] == "extra"
    assert clause.clause_target is None
    assert "extra" in clause.message


def test_an_extra_column_is_fine_without_enforce_no_extra_columns(tmp_path):
    _write(tmp_path, p1={"id": [1]}, p2={"id": [2], "extra": ["x"]})
    assert _drift(validate(_contract(tmp_path, [ID]))) == []


@pytest.mark.parametrize("run", [validate, check_compatibility])
def test_another_type_in_a_later_file_fails(tmp_path, run):
    _write(tmp_path, p1={"id": [1]}, p2={"id": [2.0]})
    (clause,) = _drift(run(_contract(tmp_path, [ID])))
    assert clause.observed["problem"] == "type"
    assert "double" in clause.message


def test_harmless_differences_pass(tmp_path):
    """Another integer width, an all-null column and column order are not drift."""
    _write(
        tmp_path,
        p1={"id": pa.array([1], pa.int64()), "amt": [1.0]},
        p2={"amt": pa.nulls(1), "id": pa.array([2], pa.int32())},
    )
    result = validate(_contract(tmp_path, [ID, AMT], strict_columns=True))
    assert _drift(result) == []
    assert result.overall_status == OverallStatus.COMPLIANT


def test_a_single_file_and_a_consistent_directory_add_no_clause(tmp_path):
    root = _write(tmp_path / "d", p1={"id": [1]}, p2={"id": [2]})
    assert _drift(validate(_contract(root, [ID]))) == []
    assert _drift(validate(_contract(root / "p1.parquet", [ID]))) == []


def test_hive_partition_keys_are_not_missing_columns(tmp_path):
    _write(
        tmp_path, **{"year=2023__a": {"id": [1]}, "year=2024__a": {"id": [2]}},
    )
    columns = [ID, {"name": "year", "type": "integer"}]
    assert _drift(validate(_contract(tmp_path, columns, strict_columns=True))) == []


def test_only_the_files_a_period_run_reads_are_checked(tmp_path):
    _write(tmp_path, **{
        "period=2024-01__a": {"id": [1], "amt": [1.0]},
        "period=2024-02__a": {"id": [2], "amt": [1.0]},
        "period=2024-03__a": {"id": [3]},
    })
    contract = _contract(tmp_path, [ID, AMT], periods={"column": "period"})
    assert _drift(validate(contract, periods="2024-02")) == []
    assert _drift(validate(contract, periods="2024-03"))[0].observed["files"] == ["period=2024-03/a.parquet"]


def test_an_undeclared_column_a_rule_reads_is_checked(tmp_path):
    pytest.importorskip("duckdb")
    contract = _contract(
        _write(tmp_path, **RENAMED), row_rules=[{"name": "r", "where": "amt > 0", "expect": "id > 0"}],
    )
    assert [c.clause_target for c in _drift(validate(contract))] == ["amt"]


def test_an_undeclared_column_nothing_reads_is_not_checked(tmp_path):
    assert _drift(validate(_contract(_write(tmp_path, **RENAMED), [ID]))) == []


def test_a_further_dataset_is_checked_too(tmp_path):
    pytest.importorskip("duckdb")
    main = _write(tmp_path / "main", p1={"id": [1]})
    ref = _write(tmp_path / "ref", **RENAMED)
    contract = _contract(
        main, [ID], datasets={"ref": {"format": "parquet", "location": str(ref)}},
        reconciliation_rules=[{
            "name": "r", "kind": "exists", "left": {"dataset": "snapshot"},
            "right": {"dataset": "ref", "where": "amt > 0"}, "on": ["id"],
        }],
    )
    (clause,) = _drift(validate(contract))
    assert clause.clause_target == "ref.amt"
    assert clause.status == ClauseStatus.FAIL


@pytest.mark.parametrize("run", [validate, check_compatibility])
def test_on_schema_drift_warn_and_ignore(tmp_path, run):
    _write(tmp_path, **RENAMED)
    warned = run(_contract(tmp_path, [ID, AMT], dataset={"on_schema_drift": "warn"}))
    assert [c.status for c in _drift(warned)] == [ClauseStatus.WARN]
    assert warned.overall_status == OverallStatus.COMPLIANT
    assert _drift(run(_contract(tmp_path, [ID, AMT], dataset={"on_schema_drift": "ignore"}))) == []


def test_a_columns_on_fail_warn_applies(tmp_path):
    result = validate(_contract(_write(tmp_path, **RENAMED), [ID, {**AMT, "on_fail": "warn"}]))
    assert [c.status for c in _drift(result)] == [ClauseStatus.WARN]


def test_on_schema_drift_is_for_parquet_only():
    with pytest.raises(ValueError, match="on_schema_drift"):
        _contract("x", dataset={"format": "sql", "location": None, "on_schema_drift": "warn"})


def test_compat_reports_a_nullable_field_in_any_file(tmp_path):
    for name, nullable in (("p1", False), ("p2", True)):
        schema = pa.schema([pa.field("id", pa.int64(), nullable=nullable)])
        pq.write_table(pa.table({"id": [1]}, schema=schema), tmp_path / f"{name}.parquet")
    result = check_compatibility(_contract(tmp_path, [{**ID, "nullable": False}]))
    assert [c.clause_type for c in result.clause_results if c.status == ClauseStatus.FAIL] == [
        "schema.declared_nullable",
    ]


def test_file_lists_are_capped_but_counted(tmp_path):
    _write(tmp_path, a={"id": [1], "amt": [1.0]}, **{f"p{i:02d}": {"id": [i]} for i in range(12)})
    (clause,) = _drift(validate(_contract(tmp_path, [ID, AMT])))
    assert clause.observed["files_differing"] == 12
    assert len(clause.observed["files"]) == 5


def test_classified_redaction_masks_partition_values_of_sensitive_columns(tmp_path):
    _write(tmp_path, **{"email=a@x__a": {"id": [1], "amt": [1.0]}, "email=b@x__a": {"id": [2]}})
    columns = [ID, AMT, {"name": "email", "type": "string", "classification": "pii"}]
    contract = _contract(tmp_path, columns)
    result = validate(contract)
    assert "b@x" in str(_drift(result))
    assert "b@x" not in str(_drift(redact_result(result, mode="classified", contract=contract)))


def test_diff_loosening_on_schema_drift_is_breaking():
    def severities(old, new):
        diff = diff_contracts(_contract("x", dataset=old), _contract("x", dataset=new))
        return [e.severity.value for e in diff if "on_schema_drift" in str(e)]

    assert severities({}, {"on_schema_drift": "ignore"}) == ["BREAKING"]
    assert severities({"on_schema_drift": "warn"}, {}) == ["NON_BREAKING"]


def test_file_names_are_relative_to_a_location_written_with_a_dot(tmp_path, monkeypatch):
    _write(tmp_path / "data", a={"id": [1], "amt": [1.0]}, sub__b={"id": [2]})
    monkeypatch.chdir(tmp_path)
    (clause,) = _drift(validate(_contract("./data", [ID, AMT])))
    assert clause.observed["files"] == ["sub/b.parquet"]
