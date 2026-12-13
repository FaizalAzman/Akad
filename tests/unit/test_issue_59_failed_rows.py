"""Issue #59: export failed rows and split valid/invalid rows.

``DataContractValidator.split(df)`` returns ``(valid, invalid, result)``;
``failed_rows_dir=`` (SDK), ``failed_rows=`` (engine) and
``akad validate --failed-rows DIR`` write one file per failing row-level
clause plus ``manifest.json``.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml
from typer.testing import CliRunner

from akad import DataContractValidator, validate_dataframe
from akad.cli import app
from akad.failed_rows import (
    CLAUSE_COLUMN,
    FAILED_CLAUSES_COLUMN,
    MANIFEST_FILE,
    ROW_COLUMN,
    RULE_ID_COLUMN,
    FailedRowsError,
    FailedRowsOutput,
    RowCollector,
    collect_rows,
    manifest_path,
    safe_file_part,
    split_frame,
)
from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus, ValidationResult
from akad.sdk import DataContractBreachError, DataContractEvaluationError

runner = CliRunner()


def _contract(**sections: Any) -> DataContract:
    raw: dict[str, Any] = {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "failed_rows_test", "version": "1.0.0",
                     "owner": {"team": "T", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "/tmp/unused.parquet"},
        "on_breach": "warn",
    }
    raw.update(sections)
    return DataContract.model_validate(raw)


def _frame() -> pd.DataFrame:
    return pd.DataFrame({
        "id": ["A", "B", "C", "D", "E", "F"],
        "amount": [10.0, -5.0, 20.0, None, 30.0, 40.0],
        "status": ["ok", "ok", "bad", "ok", "ok", "ok"],
        "secret": ["s1", "s2", "s3", "s4", "s5", "s6"],
    }, index=[100, 101, 102, 103, 104, 105])


SCHEMA = {"columns": [
    {"name": "id", "type": "string", "nullable": False},
    {"name": "amount", "type": "float"},
    {"name": "status", "type": "string", "allowed_values": ["ok"]},
    {"name": "secret", "type": "string"},
]}
BUSINESS = [{"name": "positive_amount", "expression": "amount > 0",
             "source": {"doc": "Policy", "clause": "4.1", "status": "VERIFIED"}}]


def _rows_contract(**extra: Any) -> DataContract:
    return _contract(schema=SCHEMA, business_rules=BUSINESS, **extra)


# ── split ───────────────────────────────────────────────────────────────────


def test_split_puts_each_failing_row_in_invalid_with_its_clauses():
    df = _frame()
    valid, invalid, result = DataContractValidator(contract=_rows_contract()).split(df)

    assert result.overall_status == OverallStatus.BREACH
    assert list(valid["id"]) == ["A", "E", "F"]
    assert list(invalid["id"]) == ["B", "C", "D"]
    # the index is kept, so rows can be joined back
    assert list(invalid.index) == [101, 102, 103]
    clauses = dict(zip(invalid["id"], invalid[FAILED_CLAUSES_COLUMN], strict=True))
    assert clauses["B"] == ["business_rule(positive_amount)"]
    assert clauses["C"] == ["schema.allowed_values(status)"]
    # NULL in a business rule is a violation (fail-closed)
    assert clauses["D"] == ["business_rule(positive_amount)"]
    assert len(valid) + len(invalid) == len(df) == result.row_count
    assert FAILED_CLAUSES_COLUMN not in valid.columns
    assert FAILED_CLAUSES_COLUMN not in df.columns


def test_split_lists_every_clause_a_row_failed():
    df = pd.DataFrame({"id": ["A", None], "amount": [1.0, -1.0], "status": ["ok", "x"], "secret": ["", ""]})
    _, invalid, _ = DataContractValidator(contract=_rows_contract()).split(df)
    assert invalid[FAILED_CLAUSES_COLUMN].iloc[0] == [
        "schema.column_nullable(id)", "schema.allowed_values(status)", "business_rule(positive_amount)",
    ]


def test_split_of_a_compliant_frame_returns_the_input_itself():
    df = pd.DataFrame({"id": ["A"], "amount": [1.0], "status": ["ok"], "secret": ["x"]})
    valid, invalid, result = DataContractValidator(contract=_rows_contract()).split(df)
    assert result.overall_status == OverallStatus.COMPLIANT
    assert valid is df
    assert invalid.empty and FAILED_CLAUSES_COLUMN in invalid.columns


def test_split_does_not_raise_for_a_breach_even_with_on_breach_fail():
    validator = DataContractValidator(contract=_rows_contract(), on_breach="fail")
    with pytest.raises(DataContractBreachError):
        validator.validate_dataframe(_frame())
    _, invalid, result = validator.split(_frame())
    assert result.is_breach and len(invalid) == 3


def test_split_still_applies_on_error_fail():
    contract = _contract(business_rules=[{"name": "bad", "expression": "missing_column > 0"}])
    validator = DataContractValidator(contract=contract, on_error="fail")
    with pytest.raises(DataContractEvaluationError):
        validator.split(_frame())


def test_dataset_level_checks_do_not_move_rows():
    contract = _contract(volume={"min_rows": 100}, schema={"columns": [{"name": "missing", "type": "string"}]})
    valid, invalid, result = DataContractValidator(contract=contract).split(_frame())
    assert result.is_breach
    assert len(valid) == 6 and invalid.empty


def test_column_type_of_a_whole_column_does_not_move_rows_but_wrong_values_do():
    contract = _contract(schema={"columns": [
        {"name": "amount", "type": "string"},          # float64 column: wrong as a whole
        {"name": "mixed", "type": "string"},           # object column with one int
    ]})
    df = pd.DataFrame({"amount": [1.0, 2.0, 3.0], "mixed": ["a", 5, None]})
    valid, invalid, result = DataContractValidator(contract=contract).split(df)
    failed = {c.clause_target for c in result.failed_clauses}
    assert failed == {"amount", "mixed"}
    assert list(invalid.index) == [1]
    assert invalid[FAILED_CLAUSES_COLUMN].iloc[0] == ["schema.column_type(mixed)"]
    assert len(valid) == 2


def test_quality_bounds_and_thresholds_name_rows():
    contract = _contract(quality=[
        {"column": "amount", "min_value": 0, "max_value": 35},
        {"column": "id", "max_duplicate_percentage": 0},
        {"column": "status", "max_null_percentage": 10},
    ])
    df = pd.DataFrame({
        "amount": [1, -2, 50, 3, 4],
        "id": ["a", "b", "b", "c", "d"],
        "status": ["x", None, "x", None, "x"],
    })
    _, invalid, _ = DataContractValidator(contract=contract).split(df)
    by_row = dict(zip(invalid.index, invalid[FAILED_CLAUSES_COLUMN], strict=True))
    assert by_row == {
        1: ["quality.min_value(amount)", "quality.duplicate_percentage(id)", "quality.null_percentage(status)"],
        2: ["quality.max_value(amount)", "quality.duplicate_percentage(id)"],
        3: ["quality.null_percentage(status)"],
    }


def test_passing_threshold_leaves_its_rows_valid():
    contract = _contract(quality=[{"column": "status", "max_null_percentage": 50}])
    df = pd.DataFrame({"status": ["x", None, "x"]})
    valid, invalid, _ = DataContractValidator(contract=contract).split(df)
    assert len(valid) == 3 and invalid.empty


def test_integer_bound_beyond_float_precision_is_exact():
    big = 2**53 + 1
    contract = _contract(quality=[{"column": "n", "max_value": float(2**53)}])
    df = pd.DataFrame({"n": np.array([2**53, big], dtype=np.int64)})
    _, invalid, _ = DataContractValidator(contract=contract).split(df)
    assert list(invalid["n"]) == [big]


def test_business_rule_override_and_soft_rows_follow_the_rule():
    contract = _contract(business_rules=[{
        "name": "positive", "expression": "amount > 0", "severity": "soft", "override_column": "waived",
    }])
    df = pd.DataFrame({"amount": [-1.0, -2.0, 3.0], "waived": [True, False, False]})
    valid, invalid, _ = DataContractValidator(contract=contract).split(df)
    assert list(invalid["amount"]) == [-2.0]
    assert len(valid) == 2


def test_row_rule_and_unique_rule_name_rows_with_null_as_violation():
    pytest.importorskip("duckdb")
    contract = _contract(
        row_rules=[{"name": "amount_positive", "expect": "amount > 0"}],
        aggregate_rules=[{"name": "id_unique", "unique": ["id"]}],
    )
    df = pd.DataFrame({"id": ["a", "b", "b", None, None, "c"], "amount": [1.0, None, 2.0, 3.0, -1.0, 5.0]})
    valid, invalid, result = DataContractValidator(contract=contract).split(df)
    by_row = dict(zip(invalid.index, invalid[FAILED_CLAUSES_COLUMN], strict=True))
    assert by_row == {
        1: ["row_rule(amount_positive)", "aggregate_rule(id_unique)"],   # NULL amount
        2: ["aggregate_rule(id_unique)"],
        3: ["aggregate_rule(id_unique)"],                                # NULL matches NULL
        4: ["row_rule(amount_positive)", "aggregate_rule(id_unique)"],
    }
    assert list(valid.index) == [0, 5]
    assert len(valid) + len(invalid) == result.row_count


def test_aggregate_measure_rules_do_not_move_rows():
    pytest.importorskip("duckdb")
    contract = _contract(aggregate_rules=[{
        "name": "total", "measures": {"t": {"sum": "amount"}}, "expect": "t > 1000",
    }])
    valid, invalid, result = DataContractValidator(contract=contract).split(_frame())
    assert result.is_breach and invalid.empty and len(valid) == 6


def test_split_with_periods_checks_only_the_batch():
    contract = _contract(
        periods={"column": "period", "grain": "month"},
        business_rules=[{"name": "positive", "expression": "amount > 0"}],
    )
    df = pd.DataFrame({"period": ["2024-01", "2024-02", "2024-02", "2024-03"], "amount": [-1.0, -1.0, 1.0, -1.0]})
    valid, invalid, result = DataContractValidator(contract=contract, periods="2024-02").split(df)
    assert list(invalid.index) == [1]
    assert list(valid.index) == [2]
    assert len(valid) + len(invalid) == result.row_count == 2


def test_split_with_periods_maps_sql_rows_and_batch_rows_alike():
    pytest.importorskip("duckdb")
    contract = _contract(
        periods={"column": "period", "grain": "month"},
        row_rules=[{"name": "positive", "expect": "amount > 0"}],
        business_rules=[{"name": "small", "expression": "amount < 100"}],
    )
    df = pd.DataFrame({
        "period": ["2024-01", "2024-02", "2024-02", "2024-02"],
        "amount": [-1.0, -1.0, 500.0, 1.0],
    })
    valid, invalid, _ = DataContractValidator(contract=contract, periods="2024-02").split(df)
    by_row = dict(zip(invalid.index, invalid[FAILED_CLAUSES_COLUMN], strict=True))
    assert by_row == {1: ["row_rule(positive)"], 2: ["business_rule(small)"]}
    assert list(valid.index) == [3]


def test_split_of_arrow_input_gives_arrow_tables():
    table = pa.Table.from_pandas(_frame(), preserve_index=False)
    valid, invalid, result = DataContractValidator(contract=_rows_contract()).split(table)
    assert isinstance(valid, pa.Table) and isinstance(invalid, pa.Table)
    assert valid.column("id").to_pylist() == ["A", "E", "F"]
    assert invalid.column("id").to_pylist() == ["B", "C", "D"]
    assert invalid.column(FAILED_CLAUSES_COLUMN).to_pylist()[1] == ["schema.allowed_values(status)"]
    assert valid.num_rows + invalid.num_rows == result.row_count


def test_split_of_record_batch_input():
    batch = pa.RecordBatch.from_pandas(_frame(), preserve_index=False)
    valid, invalid, _ = DataContractValidator(contract=_rows_contract()).split(batch)
    assert valid.num_rows == 3 and invalid.num_rows == 3


def test_split_refuses_when_failing_rows_cannot_be_listed():
    result = ValidationResult(
        contract_name="c", contract_version="1.0.0", dataset_location="", validated_at=pd.Timestamp.now(tz="UTC"),
        overall_status=OverallStatus.BREACH,
        clause_results=[ClauseResult("row_rule", "r", ClauseStatus.FAIL, {}, {}, "")],
        row_count=2,
    )
    collector = RowCollector()
    collector.start(2, None)
    collector.errors[("row_rule", "r")] = "timed out after 1 s"
    with pytest.raises(FailedRowsError, match=r"row_rule\(r\).*timed out"):
        split_frame(pd.DataFrame({"a": [1, 2]}), result, collector)


def test_split_refuses_a_frame_with_the_akad_column_name():
    df = _frame().assign(**{FAILED_CLAUSES_COLUMN: 1})
    with pytest.raises(ValueError, match="rename"):
        DataContractValidator(contract=_rows_contract()).split(df)


def test_large_frame_split_records_positions_not_copies():
    n = 1_000_000
    df = pd.DataFrame({"id": np.arange(n).astype(str), "amount": np.ones(n)})
    df.loc[[7, 500_000], "amount"] = -1.0
    contract = _contract(business_rules=[{"name": "positive", "expression": "amount > 0"}])
    with collect_rows() as rows:
        assert rows is not None
        result = validate_dataframe(df, contract)
        stored = sum(a.nbytes for parts in rows.clauses.values() for a in parts)
    # only the two failing row numbers are kept, not a mask or a frame
    assert stored == 2 * 8
    valid, invalid, _ = DataContractValidator(contract=contract).split(df)
    assert list(invalid.index) == [7, 500_000]
    assert len(valid) == n - 2
    assert result.row_count == n
    # the input is never changed
    assert FAILED_CLAUSES_COLUMN not in df.columns


def test_validators_record_nothing_outside_a_split():
    # no collector: the validators skip mask work entirely
    result = validate_dataframe(_frame(), _rows_contract())
    assert result.is_breach


# ── export ──────────────────────────────────────────────────────────────────


def _manifest(directory: Path, result: ValidationResult) -> dict[str, Any]:
    return json.loads(manifest_path(directory, result.run_id).read_text(encoding="utf-8"))


def test_export_writes_one_parquet_file_per_failing_clause(tmp_path):
    validator = DataContractValidator(contract=_rows_contract(), failed_rows_dir=tmp_path, redact_values=False)
    result = validator.validate_dataframe(_frame())
    manifest = _manifest(tmp_path, result)

    assert manifest["format"] == "parquet" and manifest["values_included"] is True
    assert manifest["invalid_rows"] == 3 and manifest["rows_checked"] == 6
    files = {f["clause"]: f for f in manifest["files"]}
    assert set(files) == {"business_rule(positive_amount)", "schema.allowed_values(status)"}
    business = files["business_rule(positive_amount)"]
    assert business["rows"] == 2 and business["rule_id"] == "positive_amount"

    table = pq.read_table(manifest_path(tmp_path, result.run_id).parent / business["file"])
    assert table.column_names[:3] == [ROW_COLUMN, CLAUSE_COLUMN, RULE_ID_COLUMN]
    assert table.column(ROW_COLUMN).to_pylist() == [2, 4]       # 1-based row numbers
    assert table.column("id").to_pylist() == ["B", "D"]
    assert table.column("secret").to_pylist() == ["s2", "s4"]
    assert set(table.column(RULE_ID_COLUMN).to_pylist()) == {"positive_amount"}


def test_export_csv(tmp_path):
    validator = DataContractValidator(
        contract=_rows_contract(), failed_rows_dir=tmp_path, failed_rows_format="csv", redact_values=False,
    )
    result = validator.validate_dataframe(_frame())
    manifest = _manifest(tmp_path, result)
    entry = next(f for f in manifest["files"] if f["clause"] == "schema.allowed_values(status)")
    assert entry["file"].endswith(".csv")
    rows = pd.read_csv(manifest_path(tmp_path, result.run_id).parent / entry["file"])
    assert list(rows.columns[:3]) == [ROW_COLUMN, CLAUSE_COLUMN, RULE_ID_COLUMN]
    assert rows[ROW_COLUMN].tolist() == [3]
    assert rows["status"].tolist() == ["bad"]


def test_export_lists_dataset_level_failures_without_files(tmp_path):
    contract = _rows_contract(volume={"min_rows": 100})
    result = DataContractValidator(contract=contract, failed_rows_dir=tmp_path).validate_dataframe(_frame())
    not_listed = {e["clause"]: e["reason"] for e in _manifest(tmp_path, result)["not_listed"]}
    assert "volume.min_rows" in not_listed
    assert "not a row-level check" in not_listed["volume.min_rows"]


def test_compliant_run_writes_an_empty_manifest(tmp_path):
    df = pd.DataFrame({"id": ["A"], "amount": [1.0], "status": ["ok"], "secret": ["x"]})
    result = DataContractValidator(contract=_rows_contract(), failed_rows_dir=tmp_path).validate_dataframe(df)
    manifest = _manifest(tmp_path, result)
    assert manifest["files"] == [] and manifest["invalid_rows"] == 0
    assert sorted(p.name for p in manifest_path(tmp_path, result.run_id).parent.iterdir()) == [MANIFEST_FILE]


def test_redaction_writes_row_numbers_only_by_default(tmp_path):
    validator = DataContractValidator(contract=_rows_contract(), failed_rows_dir=tmp_path, redact_values=True)
    result = validator.validate_dataframe(_frame())
    manifest = _manifest(tmp_path, result)
    assert manifest["values_included"] is False and manifest["redaction"] is True
    folder = manifest_path(tmp_path, result.run_id).parent
    for entry in manifest["files"]:
        table = pq.read_table(folder / entry["file"])
        assert table.column_names == [ROW_COLUMN, CLAUSE_COLUMN, RULE_ID_COLUMN]
    text = "".join(p.read_bytes().decode("latin-1") for p in folder.iterdir())
    for value in ("s2", "s4", "bad"):
        assert value not in text


def test_redaction_from_the_environment_also_withholds_values(tmp_path, monkeypatch):
    monkeypatch.setenv("AKAD_REDACT_VALUES", "1")
    result = DataContractValidator(contract=_rows_contract(), failed_rows_dir=tmp_path).validate_dataframe(_frame())
    assert _manifest(tmp_path, result)["values_included"] is False


def test_redaction_with_explicit_opt_in_writes_values(tmp_path):
    validator = DataContractValidator(
        contract=_rows_contract(), failed_rows_dir=tmp_path, redact_values=True, failed_rows_include_values=True,
    )
    result = validator.validate_dataframe(_frame())
    manifest = _manifest(tmp_path, result)
    assert manifest["values_included"] is True
    entry = next(f for f in manifest["files"] if f["clause"] == "business_rule(positive_amount)")
    table = pq.read_table(manifest_path(tmp_path, result.run_id).parent / entry["file"])
    assert table.column("secret").to_pylist() == ["s2", "s4"]


def test_include_values_false_withholds_values_without_redaction(tmp_path):
    validator = DataContractValidator(
        contract=_rows_contract(), failed_rows_dir=tmp_path, redact_values=False, failed_rows_include_values=False,
    )
    result = validator.validate_dataframe(_frame())
    entry = _manifest(tmp_path, result)["files"][0]
    table = pq.read_table(manifest_path(tmp_path, result.run_id).parent / entry["file"])
    assert table.column_names == [ROW_COLUMN, CLAUSE_COLUMN, RULE_ID_COLUMN]


def test_redacted_manifest_masks_error_text(tmp_path):
    result = ValidationResult(
        contract_name="c", contract_version="1.0.0", dataset_location="", validated_at=pd.Timestamp.now(tz="UTC"),
        overall_status=OverallStatus.BREACH, run_id="abc",
        clause_results=[ClauseResult("quality.min_value", "x", ClauseStatus.FAIL, {}, {}, "")],
        row_count=1,
    )
    collector = RowCollector()
    collector.start(1, None)
    collector.errors[("quality.min_value", "x")] = "cannot compare 'secret-value'"
    from akad.failed_rows import write_failed_rows
    from akad.secrets import redaction_scope

    with redaction_scope(True):
        path = write_failed_rows(pd.DataFrame({"x": ["secret-value"]}), result, collector, FailedRowsOutput(tmp_path))
    assert "secret-value" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("name", [
    "../../etc/passwd", "..\\..\\windows", "/abs/path", "C:\\x", "CON", "a b:c*d?e", "...", "", "\x00nul",
])
def test_file_names_are_safe(name):
    part = safe_file_part(name)
    assert part and "/" not in part and "\\" not in part and ":" not in part
    assert not part.startswith(".") and ".." not in part.strip("_")[:2]
    assert all(c.isalnum() or c in "_.-" for c in part)


def test_hostile_rule_names_stay_inside_the_run_directory(tmp_path):
    names = ["../../escape", "..\\..\\escape2", "a/b\\c", "CON", "x" * 300]
    contract = _contract(business_rules=[{"name": n, "expression": "amount > 0"} for n in names])
    result = DataContractValidator(contract=contract, failed_rows_dir=tmp_path).validate_dataframe(_frame())
    folder = manifest_path(tmp_path, result.run_id).parent
    written = list(folder.iterdir())
    assert len(written) == len(names) + 1
    assert all(p.resolve().parent == folder.resolve() for p in written)
    assert not any(p.name.startswith("escape") for p in tmp_path.parent.iterdir())
    assert all(len(p.name) < 120 for p in written)


def test_unstorable_mixed_column_is_written_as_text(tmp_path):
    contract = _contract(schema={"columns": [{"name": "mixed", "type": "string"}]})
    df = pd.DataFrame({"mixed": ["a", 5, b"raw", None]})
    result = DataContractValidator(contract=contract, failed_rows_dir=tmp_path).validate_dataframe(df)
    entry = _manifest(tmp_path, result)["files"][0]
    table = pq.read_table(manifest_path(tmp_path, result.run_id).parent / entry["file"])
    assert table.column("mixed").to_pylist() == ["5", "b'raw'"]


def test_export_from_arrow_input(tmp_path):
    table = pa.Table.from_pandas(_frame(), preserve_index=False)
    result = DataContractValidator(contract=_rows_contract(), failed_rows_dir=tmp_path).validate_dataframe(table)
    entry = next(f for f in _manifest(tmp_path, result)["files"] if f["clause"] == "business_rule(positive_amount)")
    written = pq.read_table(manifest_path(tmp_path, result.run_id).parent / entry["file"])
    assert written.column("id").to_pylist() == ["B", "D"]


def test_export_refuses_a_frame_with_akad_column_names(tmp_path):
    df = _frame().assign(**{ROW_COLUMN: 1})
    with pytest.raises(ValueError, match="rename"):
        DataContractValidator(contract=_rows_contract(), failed_rows_dir=tmp_path).validate_dataframe(df)


def test_bad_format_is_refused():
    with pytest.raises(ValueError, match="parquet' or 'csv"):
        FailedRowsOutput("x", "xlsx")


def test_engine_validate_reads_every_column_for_values(tmp_path):
    data = tmp_path / "data.parquet"
    _frame().to_parquet(data, index=False)
    contract = _contract(
        dataset={"format": "parquet", "location": str(data)},
        business_rules=[{"name": "positive", "expression": "amount > 0"}],
    )
    out = tmp_path / "out"
    result = DataContractValidator(contract=contract, failed_rows_dir=out, redact_values=False).validate()
    entry = _manifest(out, result)["files"][0]
    written = pq.read_table(manifest_path(out, result.run_id).parent / entry["file"])
    # "secret" and "status" are not read for validation, but are exported
    assert written.column("secret").to_pylist() == ["s2", "s4"]
    assert written.column("status").to_pylist() == ["ok", "ok"]


# ── CLI ─────────────────────────────────────────────────────────────────────


def _contract_file(tmp_path: Path, **sections: Any) -> Path:
    data = tmp_path / "data.parquet"
    _frame().to_parquet(data, index=False)
    raw = _rows_contract(**sections).model_dump(mode="json", by_alias=True, exclude_none=True)
    raw["dataset"] = {"format": "parquet", "location": str(data)}
    path = tmp_path / "contract.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return path


def _cli_manifest(out: Path) -> tuple[Path, dict[str, Any]]:
    (run_dir,) = list(out.iterdir())
    return run_dir, json.loads((run_dir / MANIFEST_FILE).read_text(encoding="utf-8"))


def test_cli_failed_rows_parquet(tmp_path):
    contract = _contract_file(tmp_path)
    out = tmp_path / "failed"
    res = runner.invoke(app, ["validate", "-c", str(contract), "--failed-rows", str(out), "--no-redact"])
    assert res.exit_code == 1, res.output
    run_dir, manifest = _cli_manifest(out)
    assert f"Wrote {run_dir / MANIFEST_FILE}" in res.output
    assert manifest["values_included"] is True
    assert {f["clause"] for f in manifest["files"]} == {
        "business_rule(positive_amount)", "schema.allowed_values(status)",
    }
    assert all(f["file"].endswith(".parquet") for f in manifest["files"])


def test_cli_failed_rows_csv(tmp_path):
    contract = _contract_file(tmp_path)
    out = tmp_path / "failed"
    res = runner.invoke(app, [
        "validate", "-c", str(contract), "--failed-rows", str(out), "--failed-rows-format", "csv", "--no-redact",
    ])
    assert res.exit_code == 1, res.output
    run_dir, manifest = _cli_manifest(out)
    entry = next(f for f in manifest["files"] if f["clause"] == "business_rule(positive_amount)")
    assert pd.read_csv(run_dir / entry["file"])["id"].tolist() == ["B", "D"]


def test_cli_redact_withholds_values_unless_opted_in(tmp_path):
    contract = _contract_file(tmp_path)
    out = tmp_path / "redacted"
    res = runner.invoke(app, ["validate", "-c", str(contract), "--failed-rows", str(out), "--redact"])
    assert res.exit_code == 1, res.output
    assert "row numbers only" in res.output
    run_dir, manifest = _cli_manifest(out)
    assert manifest["values_included"] is False
    for entry in manifest["files"]:
        assert pq.read_table(run_dir / entry["file"]).column_names == [ROW_COLUMN, CLAUSE_COLUMN, RULE_ID_COLUMN]

    out2 = tmp_path / "opted_in"
    res = runner.invoke(app, [
        "validate", "-c", str(contract), "--failed-rows", str(out2), "--redact", "--failed-rows-include-values",
    ])
    assert res.exit_code == 1, res.output
    run_dir, manifest = _cli_manifest(out2)
    assert manifest["values_included"] is True
    # the printed result stays redacted
    assert "s2" not in res.output


def test_cli_failed_rows_options_need_a_directory(tmp_path):
    contract = _contract_file(tmp_path)
    res = runner.invoke(app, ["validate", "-c", str(contract), "--failed-rows-format", "csv"])
    assert res.exit_code == 2
    assert "--failed-rows-format needs --failed-rows DIR" in res.output
    res = runner.invoke(app, ["validate", "-c", str(contract), "--failed-rows-include-values"])
    assert res.exit_code == 2
    assert "--failed-rows-include-values needs --failed-rows DIR" in res.output


def test_cli_unwritable_failed_rows_directory_exits_2(tmp_path):
    contract = _contract_file(tmp_path)
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    res = runner.invoke(app, ["validate", "-c", str(contract), "--failed-rows", str(blocker / "sub")])
    assert res.exit_code == 2
    assert "cannot write failed rows" in res.output


def test_cli_json_output_prints_no_extra_lines(tmp_path):
    contract = _contract_file(tmp_path)
    out = tmp_path / "failed"
    res = runner.invoke(app, ["validate", "-c", str(contract), "--failed-rows", str(out), "-o", "json"])
    assert res.exit_code == 1
    json.loads(res.stdout)


# ── WARN, violation limits (#58) and Polars input (#61) ─────────────────────


def test_warn_rows_are_invalid_and_exported(tmp_path):
    contract = _contract(business_rules=[{"name": "positive", "expression": "amount > 0", "on_fail": "warn"}])
    validator = DataContractValidator(contract=contract, failed_rows_dir=tmp_path, redact_values=False)
    valid, invalid, result = validator.split(_frame())
    assert result.overall_status == OverallStatus.COMPLIANT
    assert result.clause_results[0].status == ClauseStatus.WARN
    assert list(invalid["id"]) == ["B", "D"]
    assert len(valid) == 4
    (entry,) = _manifest(tmp_path, result)["files"]
    assert entry["status"] == "WARN" and entry["rows"] == 2


def test_rows_within_a_violation_limit_are_still_invalid(tmp_path):
    pytest.importorskip("duckdb")
    contract = _contract(
        schema={"columns": [{"name": "status", "type": "string", "allowed_values": ["ok"], "max_violations": 5}]},
        quality=[{"column": "amount", "min_value": 0, "max_violation_percentage": 50}],
        business_rules=[{"name": "positive", "expression": "amount > 0", "max_violations": 5}],
        row_rules=[{"name": "small", "expect": "amount < 35", "max_violations": 5}],
    )
    validator = DataContractValidator(contract=contract, failed_rows_dir=tmp_path, redact_values=False)
    valid, invalid, result = validator.split(_frame())
    assert result.overall_status == OverallStatus.COMPLIANT
    assert all(c.status == ClauseStatus.PASS for c in result.clause_results)
    by_id = dict(zip(invalid["id"], invalid[FAILED_CLAUSES_COLUMN], strict=True))
    assert by_id == {
        "B": ["quality.min_value(amount)", "business_rule(positive)"],
        "C": ["schema.allowed_values(status)"],
        "D": ["business_rule(positive)", "row_rule(small)"],   # NULL amount
        "F": ["row_rule(small)"],
    }
    assert list(valid["id"]) == ["A", "E"]
    files = {f["clause"]: f for f in _manifest(tmp_path, result)["files"]}
    assert files["row_rule(small)"]["status"] == "PASS" and files["row_rule(small)"]["rows"] == 2


def test_warned_threshold_names_rows_but_a_passing_one_does_not():
    contract = _contract(quality=[
        {"column": "status", "max_null_percentage": 10, "on_fail": "warn"},
        {"column": "id", "max_duplicate_percentage": 50},
    ])
    df = pd.DataFrame({"status": ["x", None, "x"], "id": ["a", "a", "b"]})
    _, invalid, result = DataContractValidator(contract=contract).split(df)
    assert {c.clause_type: c.status for c in result.clause_results}["quality.null_percentage"] == ClauseStatus.WARN
    assert list(invalid.index) == [1]
    assert invalid[FAILED_CLAUSES_COLUMN].iloc[0] == ["quality.null_percentage(status)"]


def test_split_accepts_polars_and_returns_arrow():
    pl = pytest.importorskip("polars")
    frame = pl.from_pandas(_frame().reset_index(drop=True))
    for data in (frame, frame.lazy()):
        valid, invalid, result = DataContractValidator(contract=_rows_contract()).split(data)
        assert isinstance(valid, pa.Table) and isinstance(invalid, pa.Table)
        assert invalid.column("id").to_pylist() == ["B", "C", "D"]
        # every column comes back, not only the checked ones
        assert "secret" in valid.column_names
        assert valid.num_rows + invalid.num_rows == result.row_count
        assert pl.from_arrow(valid).height == 3


def test_export_from_polars_input_writes_every_column(tmp_path):
    pl = pytest.importorskip("polars")
    frame = pl.from_pandas(_frame().reset_index(drop=True)).lazy()
    validator = DataContractValidator(contract=_contract(business_rules=BUSINESS), failed_rows_dir=tmp_path)
    result = validator.validate_dataframe(frame)
    (entry,) = _manifest(tmp_path, result)["files"]
    written = pq.read_table(manifest_path(tmp_path, result.run_id).parent / entry["file"])
    assert written.column("secret").to_pylist() == ["s2", "s4"]
    assert written.column(ROW_COLUMN).to_pylist() == [2, 4]
