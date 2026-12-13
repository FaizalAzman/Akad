"""Issue #52: a stable, versioned result format; run_id from the engine on
every log record; the AkadError base; the public exports."""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import textwrap
from decimal import Decimal
from pathlib import Path

import jsonschema
import numpy as np
import pandas as pd
import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

import akad
from akad import engine
from akad.cli import app
from akad.contract_loader import load_contract
from akad.errors import AkadError, ContractLoadError
from akad.models.contract import DataContract
from akad.models.result import (
    RESULT_SCHEMA_VERSION,
    ClauseResult,
    ClauseStatus,
    OverallStatus,
    ValidationResult,
    json_safe,
)
from akad.policy import SecurityPolicyError
from akad.readers.base import DataReadError
from akad.result_schema import load_result_schema, result_json_schema, schema_paths, schema_text
from akad.rules.context import RuleEvaluationError
from akad.rules.expr import ExpressionError
from akad.rules.grain import PeriodParseError
from akad.sdk import (
    DataContractBreachError,
    DataContractError,
    DataContractEvaluationError,
    DataContractValidator,
)
from akad.secrets import redact_result
from akad.validators.base import Validator

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "tests" / "fixtures" / "golden" / "valid_transactions.result.json"
HEX32 = re.compile(r"[0-9a-f]{32}")
runner = CliRunner()


@pytest.fixture(autouse=True)
def _no_env_redaction(monkeypatch):
    monkeypatch.delenv("AKAD_REDACT_VALUES", raising=False)


def _contract_dict(location: str = "x.parquet", **extra) -> dict:
    return {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "accounts", "version": "2.1.0", "owner": {"team": "t", "email": "e@example.com"}},
        "dataset": {"format": "parquet", "location": location},
        "quality": [
            {"column": "amount", "min_value": 0, "max_value": 1000},   # FAIL, PASS
            {"column": "empty", "min_value": 0},                       # all null: SKIPPED
        ],
        "business_rules": [{
            "name": "pos", "expression": "amount > 0", "key": ["acct"],
            "source": {"doc": "policy", "clause": "C-1", "status": "SECONDARY"},
        }],
        "aggregate_rules": [{"name": "unique_acct", "dataset": "snapshot", "unique": ["acct"]}],
        **extra,
    }


def _contract(**extra) -> DataContract:
    return DataContract.model_validate(_contract_dict(**extra))


def _frame() -> pd.DataFrame:
    return pd.DataFrame({"acct": ["A1", "A2", "A2"], "amount": [-5.0, 10.0, 3.0], "empty": [None, None, None]})


def _result() -> ValidationResult:
    return engine.validate_dataframe(_frame(), _contract())


class _StructuredValidator(Validator):
    """A custom validator that reports non-string expected/observed values."""

    def validate(self, df, contract, reader_last_modified):  # noqa: ARG002
        return [ClauseResult(
            clause_type="custom.structured",
            clause_target="amount",
            status=ClauseStatus.FAIL,
            expected={"min": Decimal("0.10"), "allowed": ("A1", "A2"), "since": dt.date(2024, 1, 31)},
            observed=[np.int64(3), np.float64(float("nan")), pd.Timestamp("2024-02-01 10:00", tz="UTC")],
            message="structured values",
        )]


# ─── 1. The result format ─────────────────────────────────────────────────────

class TestToDict:
    def test_top_level_fields(self):
        data = _result().to_dict()
        assert list(data) == [
            "schema_version", "run_id", "contract_name", "contract_version", "dataset_location",
            "validated_at", "duration_ms", "overall_status", "row_count", "error_message",
            "clause_counts", "clause_results",
        ]
        assert data["schema_version"] == RESULT_SCHEMA_VERSION == "1.0"
        assert data["contract_name"] == "accounts"
        assert data["contract_version"] == "2.1.0"
        assert data["overall_status"] == "BREACH"
        assert data["row_count"] == 3
        assert HEX32.fullmatch(data["run_id"])
        assert data["duration_ms"] >= 0

    def test_every_clause_is_included_and_counted(self):
        data = _result().to_dict()
        statuses = [c["status"] for c in data["clause_results"]]
        assert {"PASS", "FAIL", "SKIPPED"} <= set(statuses)
        assert data["clause_counts"] == {s.value: statuses.count(s.value) for s in ClauseStatus}
        assert sum(data["clause_counts"].values()) == len(statuses)

    def test_validated_at_is_iso_utc(self):
        kl = dt.timezone(dt.timedelta(hours=8))
        moment = dt.datetime(2026, 3, 1, 8, 30, tzinfo=kl)
        result = ValidationResult("c", "1", "loc", moment, OverallStatus.COMPLIANT)
        assert result.to_dict()["validated_at"] == "2026-03-01T00:30:00+00:00"
        naive = ValidationResult("c", "1", "loc", dt.datetime(2026, 3, 1), OverallStatus.COMPLIANT)
        assert naive.to_dict()["validated_at"] == "2026-03-01T00:00:00+00:00"

    def test_rule_clause_keeps_source_and_keys(self):
        clause = next(c for c in _result().to_dict()["clause_results"] if c["clause_target"] == "pos")
        assert clause["status"] == "FAIL"
        assert clause["violating_keys"] == [{"acct": "A1"}]
        assert clause["source"][0]["clause"] == "C-1"
        assert clause["message"]   # the human explanation stays

    def test_structured_values_are_json_data(self):
        result = engine.validate_dataframe(_frame(), _contract(), extra_validators=[_StructuredValidator()])
        clause = next(c for c in result.to_dict()["clause_results"] if c["clause_type"] == "custom.structured")
        assert clause["expected"] == {"min": "0.10", "allowed": ["A1", "A2"], "since": "2024-01-31"}
        assert clause["observed"] == [3, "NaN", "2024-02-01T10:00:00+00:00"]
        assert clause["message"] == "structured values"
        json.dumps(result.to_dict(), allow_nan=False)   # strict JSON, no default=

    def test_builtin_display_strings_are_unchanged(self):
        # Built-in validators report display strings; they pass through as they were.
        clause = next(c for c in _result().to_dict()["clause_results"] if c["clause_type"] == "quality.min_value")
        assert clause["expected"] == ">= 0.0"


class TestJsonSafe:
    @pytest.mark.parametrize(("value", "expected"), [
        (None, None), (True, True), ("s", "s"), (3, 3), (2.5, 2.5),
        (Decimal("12.50"), "12.50"),
        (float("nan"), "NaN"), (float("inf"), "Infinity"), (float("-inf"), "-Infinity"),
        (np.int32(7), 7), (np.float32(0.5), 0.5), (np.bool_(True), True),
        (dt.date(2024, 6, 1), "2024-06-01"),
        (dt.datetime(2024, 6, 1, 12, 0), "2024-06-01T12:00:00"),
        (pd.Timestamp("2024-06-01"), "2024-06-01T00:00:00"),
        (np.datetime64("2024-06-01"), "2024-06-01T00:00:00"),
        (pd.NaT, None), (pd.NA, None),
        (dt.timedelta(minutes=5), "P0DT0H5M0S"),
        (ClauseStatus.PASS, "PASS"),
        ((1, "a"), [1, "a"]), ({3, 1, 2}, [1, 2, 3]),
        ({1: {"x": Decimal("1")}}, {"1": {"x": "1"}}),
        (np.array([1, 2]), [1, 2]),
        (Path("p"), "p"),
    ])
    def test_conversion(self, value, expected):
        assert json_safe(value) == expected

    def test_is_idempotent(self):
        once = json_safe({"a": [Decimal("1.5"), dt.date(2024, 1, 1), float("nan")]})
        assert json_safe(once) == once


class TestFromDict:
    def test_round_trip_is_identical(self):
        result = engine.validate_dataframe(_frame(), _contract(), extra_validators=[_StructuredValidator()])
        first = result.to_dict()
        again = ValidationResult.from_dict(json.loads(json.dumps(first))).to_dict()
        assert again == first

    def test_round_trip_of_the_golden_file(self):
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        assert ValidationResult.from_dict(golden).to_dict() == golden

    def test_round_trip_of_an_error_result(self):
        result = engine.validate(_contract(location="no/such/file.parquet"))
        first = result.to_dict()
        assert ValidationResult.from_dict(first).to_dict() == first

    def test_rebuilds_types(self):
        restored = ValidationResult.from_dict(_result().to_dict())
        assert restored.overall_status is OverallStatus.BREACH
        assert restored.validated_at.tzinfo is not None
        assert all(isinstance(c.status, ClauseStatus) for c in restored.clause_results)
        assert restored.is_breach and restored.failed_clauses

    def test_reads_a_payload_written_before_schema_version(self):
        old = {
            "contract_name": "c", "contract_version": "1", "dataset_location": "l",
            "validated_at": "2026-01-01T00:00:00+00:00", "overall_status": "COMPLIANT",
            "row_count": 1, "clause_results": [], "error_message": None,
        }
        restored = ValidationResult.from_dict(old)
        assert restored.run_id is None
        assert restored.to_dict()["schema_version"] == "1.0"

    def test_rejects_another_major_version(self):
        data = {**_result().to_dict(), "schema_version": "2.0"}
        with pytest.raises(ValueError, match="schema_version"):
            ValidationResult.from_dict(data)


# ─── 2. The JSON Schema ───────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def schema():
    return load_result_schema()


class TestJsonSchema:
    def test_schema_is_valid(self, schema):
        jsonschema.Draft202012Validator.check_schema(schema)

    @pytest.mark.parametrize("path", schema_paths(ROOT), ids=lambda p: p.relative_to(ROOT).as_posix())
    def test_committed_schema_is_not_stale(self, path):
        assert path.is_file(), f"{path} is missing: run `uv run python -m akad.result_schema`"
        committed = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        assert committed == schema_text(), f"{path} is stale: run `uv run python -m akad.result_schema`"
        assert json.loads(committed) == result_json_schema()

    def test_golden_result_validates(self, schema):
        jsonschema.validate(json.loads(GOLDEN.read_text(encoding="utf-8")), schema)

    def test_engine_results_validate(self, schema):
        full = engine.validate_dataframe(_frame(), _contract(), extra_validators=[_StructuredValidator()])
        error = engine.validate(_contract(location="no/such/file.parquet"))
        for result in (full, error, redact_result(full), redact_result(error)):
            jsonschema.validate(result.to_dict(), schema)

    def test_schema_rejects_a_wrong_payload(self, schema):
        data = _result().to_dict()
        for broken in (
            {k: v for k, v in data.items() if k != "schema_version"},
            {**data, "schema_version": "2.0"},
            {**data, "overall_status": "MAYBE"},
            {**data, "clause_results": [{"clause_type": "x"}]},
        ):
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(broken, schema)

    def test_schema_version_matches_the_code(self, schema):
        assert schema["properties"]["schema_version"]["pattern"] == r"^1\.[0-9]+$"


# ─── 3. run_id from the engine, on every log record ───────────────────────────

def _akad_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name.startswith("akad")]


class TestRunId:
    def test_validate_dataframe_sets_run_id_and_duration(self):
        first, second = _result(), _result()
        assert HEX32.fullmatch(first.run_id)
        assert first.run_id != second.run_id
        assert first.duration_ms is not None and first.duration_ms >= 0

    def test_validate_sets_run_id_on_an_error_result(self):
        result = engine.validate(_contract(location="no/such/file.parquet"))
        assert result.overall_status is OverallStatus.ERROR
        assert HEX32.fullmatch(result.run_id)
        assert result.duration_ms is not None

    def test_validate_from_storage(self, tmp_path):
        data = tmp_path / "d.parquet"
        _frame().to_parquet(data)
        result = engine.validate(_contract(location=data.as_posix()))
        assert result.row_count == 3
        assert HEX32.fullmatch(result.run_id)

    def test_validated_at_is_the_start_of_the_run(self):
        before = dt.datetime.now(dt.UTC)
        result = _result()
        assert before <= result.validated_at <= dt.datetime.now(dt.UTC)

    def test_engine_log_records_carry_the_run(self, caplog):
        caplog.set_level(logging.DEBUG, logger="akad")
        result = _result()
        records = _akad_records(caplog)
        assert records
        for record in records:
            assert record.akad_run_id == result.run_id
            assert record.akad_contract == "accounts"
        summary = next(r for r in records if r.getMessage().startswith("Validated"))
        assert summary.akad_status == "BREACH"
        assert summary.akad_row_count == 3
        assert summary.akad_clause_counts == result.clause_counts
        assert f"run_id={result.run_id}" in summary.getMessage()

    def test_error_log_record_carries_the_run(self, caplog):
        caplog.set_level(logging.DEBUG, logger="akad")
        result = engine.validate(_contract(location="no/such/file.parquet"))
        error = next(r for r in _akad_records(caplog) if r.levelno == logging.ERROR)
        assert error.akad_run_id == result.run_id
        assert error.akad_status == "ERROR"

    def test_sdk_reuses_the_engine_run_id(self, caplog):
        caplog.set_level(logging.DEBUG, logger="akad")
        result = DataContractValidator(contract=_contract()).validate_dataframe(_frame())
        records = _akad_records(caplog)
        assert {r.name for r in records} >= {"akad.engine", "akad.sdk"}
        assert {r.akad_run_id for r in records} == {result.run_id}
        sdk_record = next(r for r in records if r.name == "akad.sdk")
        assert sdk_record.akad_duration_ms == result.duration_ms
        assert sdk_record.akad_clause_counts == result.clause_counts

    def test_failing_callback_record_carries_the_run(self, caplog):
        caplog.set_level(logging.DEBUG, logger="akad")

        def callback(*_):
            raise RuntimeError("down")

        result = DataContractValidator(contract=_contract(), on_breach_callback=callback).validate_dataframe(_frame())
        warning = next(r for r in _akad_records(caplog) if "on_breach_callback failed" in r.getMessage())
        assert warning.akad_run_id == result.run_id

    def test_exception_result_has_the_run_id(self):
        with pytest.raises(DataContractBreachError) as info:
            DataContractValidator(contract=_contract(), on_breach="fail").validate_dataframe(_frame())
        assert HEX32.fullmatch(info.value.result.run_id)


# ─── 4. akad validate -o json is exactly to_dict() ────────────────────────────

class TestCliJson:
    def _contract_file(self, tmp_path: Path, **extra) -> Path:
        data = tmp_path / "d.parquet"
        _frame().to_parquet(data)
        path = tmp_path / "contract.json"
        path.write_text(json.dumps(_contract_dict(data.as_posix(), **extra)), encoding="utf-8")
        return path

    def _expected(self, path: Path, *, redact: bool = False) -> dict:
        result = DataContractValidator(contract_path=path).validate()
        return (redact_result(result) if redact else result).to_dict()

    @staticmethod
    def _without_run(data: dict) -> dict:
        return {k: v for k, v in data.items() if k not in ("run_id", "duration_ms", "validated_at")}

    def test_json_is_to_dict(self, tmp_path):
        path = self._contract_file(tmp_path)
        res = runner.invoke(app, ["validate", "-c", str(path), "-o", "json"])
        assert res.exit_code == 1
        payload = json.loads(res.stdout)
        jsonschema.validate(payload, load_result_schema())
        assert self._without_run(payload) == self._without_run(self._expected(path))
        assert HEX32.fullmatch(payload["run_id"])

    def test_redacted_json_is_the_redacted_to_dict(self, tmp_path):
        path = self._contract_file(tmp_path)
        res = runner.invoke(app, ["validate", "-c", str(path), "-o", "json", "--redact"])
        payload = json.loads(res.stdout)
        jsonschema.validate(payload, load_result_schema())
        assert self._without_run(payload) == self._without_run(self._expected(path, redact=True))
        assert "A1" not in res.stdout

    def test_fail_mode_json_is_to_dict_too(self, tmp_path):
        path = self._contract_file(tmp_path, on_breach="fail")
        res = runner.invoke(app, ["validate", "-c", str(path), "-o", "json"])
        assert res.exit_code == 1
        assert json.loads(res.stdout)["overall_status"] == "BREACH"

    def test_contract_load_error_exits_two(self, tmp_path):
        res = runner.invoke(app, ["validate", "-c", str(tmp_path / "missing.yaml"), "-o", "json"])
        assert res.exit_code == 2
        assert "Contract file not found" in res.output


# ─── 5. One exception base ────────────────────────────────────────────────────

class TestAkadError:
    @pytest.mark.parametrize("cls", [
        ContractLoadError, DataReadError, SecurityPolicyError, DataContractError,
        DataContractBreachError, DataContractEvaluationError, RuleEvaluationError, ExpressionError,
        PeriodParseError,
    ])
    def test_every_akad_exception_is_an_akad_error(self, cls):
        assert issubclass(cls, AkadError)

    def test_compatible_bases_are_kept(self):
        assert issubclass(ContractLoadError, ValueError)
        assert issubclass(ExpressionError, ValueError)
        assert issubclass(PeriodParseError, ValueError)
        assert issubclass(SecurityPolicyError, DataReadError)

    def _write(self, tmp_path: Path, text: str) -> Path:
        path = tmp_path / "c.yaml"
        path.write_text(textwrap.dedent(text), encoding="utf-8")
        return path

    def test_missing_file(self, tmp_path):
        with pytest.raises(ContractLoadError, match="not found") as info:
            load_contract(tmp_path / "nope.yaml")
        assert isinstance(info.value.__cause__, FileNotFoundError)
        assert info.value.path == str(tmp_path / "nope.yaml")

    def test_yaml_error(self, tmp_path):
        path = self._write(tmp_path, "metadata: [unclosed\n")
        with pytest.raises(ContractLoadError, match="not valid YAML") as info:
            load_contract(path)
        assert isinstance(info.value.__cause__, yaml.YAMLError)

    def test_validation_error(self, tmp_path):
        path = self._write(tmp_path, "apiVersion: datacontract/v1\nkind: DataContract\n")
        with pytest.raises(ContractLoadError, match="metadata: required key is missing") as info:
            load_contract(path)
        assert isinstance(info.value.__cause__, ValidationError)
        assert str(path) in str(info.value)

    def test_strict_unknown_key(self, tmp_path):
        raw = _contract_dict()
        raw["freshnes"] = {}
        path = tmp_path / "c.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        with pytest.raises(ContractLoadError, match="freshnes"):
            load_contract(path, strict=True)

    def test_one_except_catches_load_and_gate_errors(self, tmp_path):
        with pytest.raises(AkadError):
            DataContractValidator(contract_path=tmp_path / "nope.yaml")
        with pytest.raises(AkadError):
            DataContractValidator(contract=_contract(), on_breach="fail").validate_dataframe(_frame())


# ─── 6. Exports and the removed metrics module ────────────────────────────────

REQUIRED_EXPORTS = {
    "Validator", "ContextValidator", "DatasetSpec", "UnknownContractKeyWarning", "redact_result",
    "AkadError", "ContractLoadError", "SecurityPolicy", "SecurityPolicyError", "RuleLimits",
    "RESULT_SCHEMA_VERSION",
}
_FROM_AKAD = re.compile(r"^\s*from akad import \(?([^)\n]+)\)?", re.MULTILINE)


def _documented_names() -> set[str]:
    """Every name the docs and README import with ``from akad import ...``."""
    names: set[str] = set()
    for path in [ROOT / "README.md", *(ROOT / "website" / "content" / "docs").glob("*.mdx")]:
        for match in _FROM_AKAD.finditer(path.read_text(encoding="utf-8")):
            names.update(n.strip() for n in match.group(1).split(",") if n.strip())
    return names


class TestExports:
    def test_required_names_are_exported(self):
        assert set(akad.__all__) >= REQUIRED_EXPORTS

    def test_documented_names_are_exported(self):
        documented = _documented_names()
        assert {"DataContractValidator", "Validator", "redact_result"} <= documented
        assert documented <= set(akad.__all__)

    def test_every_exported_name_exists(self):
        for name in akad.__all__:
            assert hasattr(akad, name), name

    def test_metrics_module_is_gone(self):
        with pytest.raises(ImportError):
            __import__("akad.metrics")
