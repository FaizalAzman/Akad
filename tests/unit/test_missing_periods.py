"""Requested periods without rows (wishlist F1).

A run asked to check a period must not pass silently because the data holds
no row of it: nothing requested is a FAIL, a gap is a WARN, and
``periods.on_missing`` sets one answer for both.
"""
from __future__ import annotations

import pandas as pd
import pyarrow as pa
import pytest
from typer.testing import CliRunner

from akad.cli import app
from akad.differ import diff_contracts
from akad.engine import validate, validate_dataframe
from akad.models.contract import DataContract
from akad.models.result import ClauseStatus, OverallStatus
from akad.secrets import redact_result


def _contract(location="unused.parquet", on_missing=None, grain="month", **extra) -> DataContract:
    periods = {"column": "period", "grain": grain}
    if on_missing is not None:
        periods["on_missing"] = on_missing
    return DataContract.model_validate({
        "apiVersion": "datacontract/v1", "kind": "DataContract",
        "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "a", "email": "a@example.com"}},
        "dataset": {"format": "parquet", "location": str(location)},
        "on_breach": "warn", "periods": periods, **extra,
    })


FRAME = pd.DataFrame({"id": [1, 2, 3], "period": ["2024-01", "2024-02", "2024-04"]})


def _missing(result):
    return [c for c in result.clause_results if c.clause_type == "periods.missing"]


def test_no_requested_period_has_rows_is_a_breach():
    result = validate_dataframe(FRAME, _contract(), periods="2025-01..2025-02")
    (clause,) = _missing(result)
    assert result.overall_status == OverallStatus.BREACH
    assert clause.status == ClauseStatus.FAIL
    assert clause.clause_target == "period"
    assert clause.expected == {"missing_periods": 0}
    assert clause.observed == {"missing_periods": 2, "requested_periods": 2, "periods": ["2025-01", "2025-02"]}
    assert "2025-01" in clause.message


def test_a_gap_in_the_requested_range_is_a_warning():
    result = validate_dataframe(FRAME, _contract(), periods="2024-01..2024-04")
    (clause,) = _missing(result)
    assert clause.status == ClauseStatus.WARN
    assert clause.observed["periods"] == ["2024-03"]
    assert result.overall_status == OverallStatus.COMPLIANT


@pytest.mark.parametrize(("on_missing", "periods", "status"), [
    ("fail", "2024-01..2024-04", ClauseStatus.FAIL),
    ("warn", "2025-01", ClauseStatus.WARN),
])
def test_on_missing_decides_for_gaps_and_empty_runs(on_missing, periods, status):
    (clause,) = _missing(validate_dataframe(FRAME, _contract(on_missing=on_missing), periods=periods))
    assert clause.status == status


def test_on_missing_ignore_reports_nothing():
    result = validate_dataframe(FRAME, _contract(on_missing="ignore"), periods="2025-01")
    assert _missing(result) == []


@pytest.mark.parametrize("periods", [None, "2024-01..2024-02"])
def test_no_clause_without_a_request_or_without_a_gap(periods):
    assert _missing(validate_dataframe(FRAME, _contract(), periods=periods)) == []


def test_rows_without_a_period_do_not_count_as_a_requested_period():
    frame = pd.DataFrame({"id": [1], "period": pd.Series([None], dtype=object)})
    (clause,) = _missing(validate_dataframe(frame, _contract(), periods="2024-01"))
    assert clause.status == ClauseStatus.FAIL


@pytest.mark.parametrize(("grain", "values", "periods", "missing"), [
    ("day", ["2024-06-01", "2024-06-03"], "2024-06-01..2024-06-03", ["2024-06-02"]),
    ("week", ["2024-06-03", "2024-06-17"], "2024-06-03..2024-06-17", ["2024-06-10"]),
    ("quarter", ["2024-Q1", "2024-Q3"], "2024", ["2024-Q2", "2024-Q4"]),
    ("year", ["2022", "2024"], "2022..2024", ["2023"]),
])
def test_missing_periods_are_named_at_the_contracts_grain(grain, values, periods, missing):
    frame = pd.DataFrame({"period": values})
    (clause,) = _missing(validate_dataframe(frame, _contract(grain=grain), periods=periods))
    assert clause.observed["periods"] == missing


def test_long_lists_are_capped_but_counted():
    frame = pd.DataFrame({"period": ["2024-01-01"]})
    (clause,) = _missing(validate_dataframe(frame, _contract(grain="day"), periods="2024"))
    assert clause.observed["missing_periods"] == 365
    assert len(clause.observed["periods"]) == 20
    assert "345 more" in clause.message


def test_arrow_input_and_filtered_parquet_reads_agree(tmp_path):
    path = tmp_path / "a.parquet"
    FRAME.to_parquet(path, index=False)
    from_file = _missing(validate(_contract(path), periods="2024-01..2024-04"))
    from_arrow = _missing(validate_dataframe(pa.Table.from_pandas(FRAME), _contract(), periods="2024-01..2024-04"))
    assert [c.observed for c in from_file] == [c.observed for c in from_arrow]
    assert from_file[0].observed["periods"] == ["2024-03"]


def test_with_sql_rules_the_look_back_period_does_not_count(tmp_path):
    pytest.importorskip("duckdb")
    path = tmp_path / "a.parquet"
    FRAME.to_parquet(path, index=False)
    contract = _contract(path, row_rules=[{"name": "r", "expect": "id > 0"}])
    (clause,) = _missing(validate(contract, periods="2024-03"))   # 2024-02 is read for look-back
    assert clause.status == ClauseStatus.FAIL


def test_cli_exits_1_when_the_requested_period_is_absent(tmp_path):
    FRAME.to_parquet(tmp_path / "a.parquet", index=False)
    contract = tmp_path / "c.yaml"
    contract.write_text(
        "apiVersion: datacontract/v1\nkind: DataContract\n"
        "metadata: {name: t, version: 1.0.0, owner: {team: a, email: a@example.com}}\n"
        f"dataset: {{format: parquet, location: '{(tmp_path / 'a.parquet').as_posix()}'}}\n"
        "on_breach: fail\nperiods: {column: period}\n", encoding="utf-8",
    )
    run = CliRunner().invoke(app, ["validate", "-c", str(contract), "--periods", "2025-01"])
    assert run.exit_code == 1
    assert "2025-01" in run.output


def test_classified_redaction_masks_only_a_sensitive_period_column():
    schema = {"columns": [{"name": "id", "type": "integer", "classification": "pii"},
                          {"name": "period", "type": "string"}]}
    contract = _contract(schema=schema)
    result = validate_dataframe(FRAME, contract, periods="2025-01")
    (clause,) = _missing(redact_result(result, mode="classified", contract=contract))
    assert clause.observed["periods"] == ["2025-01"]


@pytest.mark.parametrize(("old", "new", "breaking"), [
    ("fail", None, True), (None, "warn", True), ("warn", "ignore", True),
    ("ignore", "warn", False), ("warn", None, False), (None, "fail", False),
])
def test_diff_loosening_on_missing_is_breaking(old, new, breaking):
    entries = [e for e in diff_contracts(_contract(on_missing=old), _contract(on_missing=new))
               if "on_missing" in str(e)]
    assert entries
    assert all((e.severity.value == "BREAKING") is breaking for e in entries)
