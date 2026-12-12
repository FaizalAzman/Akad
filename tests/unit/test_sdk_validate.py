"""Tests for DataContractValidator.validate() — warn vs fail semantics and breach callbacks."""
from __future__ import annotations

import pytest

from akad import (
    DataContractBreachError,
    DataContractError,
    DataContractEvaluationError,
    DataContractValidator,
)
from akad.models.result import OverallStatus
from tests.conftest import make_contract


def _validator(contract, on_breach_callback=None):
    return DataContractValidator(contract=contract, on_breach_callback=on_breach_callback)


class TestWarnMode:
    def test_breach_returns_result_without_raising(self, tmp_parquet):
        contract = make_contract(location=str(tmp_parquet), on_breach="warn", volume={"min_rows": 999})
        result = _validator(contract).validate()

        assert result.overall_status == OverallStatus.BREACH
        assert result.is_breach
        assert len(result.failed_clauses) == 1

    def test_breach_invokes_callback(self, tmp_parquet):
        contract = make_contract(location=str(tmp_parquet), on_breach="warn", volume={"min_rows": 999})
        calls = []
        _validator(contract, on_breach_callback=lambda c, r: calls.append((c, r))).validate()

        assert len(calls) == 1
        assert calls[0][0] is contract
        assert calls[0][1].is_breach


class TestFailMode:
    def test_breach_raises_with_result_attached(self, tmp_parquet):
        contract = make_contract(location=str(tmp_parquet), on_breach="fail", volume={"min_rows": 999})
        with pytest.raises(DataContractBreachError) as exc_info:
            _validator(contract).validate()

        assert exc_info.value.result.is_breach
        assert "test_contract" in str(exc_info.value)

    def test_callback_runs_before_raising(self, tmp_parquet):
        contract = make_contract(location=str(tmp_parquet), on_breach="fail", volume={"min_rows": 999})
        calls = []
        validator = _validator(contract, on_breach_callback=lambda c, r: calls.append((c, r)))

        with pytest.raises(DataContractBreachError):
            validator.validate()

        assert len(calls) == 1


class TestCompliantRun:
    def test_no_callback_on_compliant_result(self, tmp_parquet):
        contract = make_contract(location=str(tmp_parquet), volume={"min_rows": 1, "max_rows": 100})
        calls = []
        result = _validator(contract, on_breach_callback=lambda c, r: calls.append((c, r))).validate()

        assert result.overall_status == OverallStatus.COMPLIANT
        assert calls == []

    def test_fail_mode_does_not_raise_when_compliant(self, tmp_parquet):
        contract = make_contract(location=str(tmp_parquet), on_breach="fail", volume={"min_rows": 1})
        result = _validator(contract).validate()
        assert result.overall_status == OverallStatus.COMPLIANT


class TestErrorStatus:
    def test_error_result_invokes_callback(self, tmp_path):
        contract = make_contract(location=str(tmp_path / "missing.parquet"))
        calls = []
        result = _validator(contract, on_breach_callback=lambda c, r: calls.append((c, r))).validate()

        assert result.overall_status == OverallStatus.ERROR
        assert len(calls) == 1

    def test_warn_mode_returns_error_result_without_raising(self, tmp_path):
        contract = make_contract(location=str(tmp_path / "missing.parquet"), on_breach="warn")
        result = _validator(contract).validate()
        assert result.overall_status == OverallStatus.ERROR

    def test_fail_mode_unreadable_dataset_raises(self, tmp_path):
        contract = make_contract(location=str(tmp_path / "missing.parquet"), on_breach="fail")
        with pytest.raises(DataContractEvaluationError) as exc_info:
            _validator(contract).validate()

        assert isinstance(exc_info.value, DataContractError)
        assert not isinstance(exc_info.value, DataContractBreachError)
        assert exc_info.value.result.overall_status == OverallStatus.ERROR
        assert "Failed to read dataset" in str(exc_info.value)

    def test_fail_mode_errored_clause_raises(self, tmp_parquet):
        contract = make_contract(
            location=str(tmp_parquet),
            on_breach="fail",
            business_rules=[{"name": "bad", "expression": "no_such_column > 0"}],
        )
        with pytest.raises(DataContractEvaluationError, match=r"1 clause\(s\) errored"):
            _validator(contract).validate()


class TestPathBasedValidation:
    def test_path_based_validation(self, tmp_parquet, tmp_path):
        yaml_path = tmp_path / "contract.yaml"
        yaml_path.write_text(f"""\
apiVersion: datacontract/v1
kind: DataContract
metadata:
  name: local_only
  version: "1.0.0"
  owner:
    team: Test Team
    email: test@example.com
dataset:
  format: parquet
  location: {tmp_parquet.as_posix()}
on_breach: warn
volume:
  min_rows: 1
""")
        result = DataContractValidator(contract_path=yaml_path).validate()
        assert result.overall_status == OverallStatus.COMPLIANT


class TestCallbackIsolation:
    """A raising on_breach_callback must never replace the verdict."""

    def test_fail_mode_breach_preserved_when_callback_raises(self, tmp_parquet):
        contract = make_contract(location=str(tmp_parquet), on_breach="fail", volume={"min_rows": 999})

        def boom(_c, _r):
            raise RuntimeError("callback exploded")

        with pytest.raises(DataContractBreachError) as exc_info:
            _validator(contract, on_breach_callback=boom).validate()
        assert exc_info.value.result.is_breach

    def test_warn_mode_returns_result_when_callback_raises(self, tmp_parquet):
        contract = make_contract(location=str(tmp_parquet), on_breach="warn", volume={"min_rows": 999})

        def boom(_c, _r):
            raise RuntimeError("callback exploded")

        result = _validator(contract, on_breach_callback=boom).validate()
        assert result.overall_status == OverallStatus.BREACH
