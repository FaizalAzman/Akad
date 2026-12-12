"""Regression tests for Issue #16: fail-closed gate semantics."""
from __future__ import annotations

import pandas as pd
import pytest

from akad import DataContractBreachError, DataContractEvaluationError, DataContractValidator
from akad.contract_loader import load_contract
from akad.engine import validate_dataframe
from akad.models.contract import DataContract, UnknownContractKeyWarning
from akad.models.result import ClauseStatus, OverallStatus
from akad.validators.quality_validator import QualityValidator
from tests.conftest import make_contract


class FakeRegistry:
    def __init__(self, contract):
        self.contract = contract
        self.posted = []

    def get_contract(self, _name):
        return self.contract

    def post_validation_result(self, result):
        self.posted.append(result)


class TestOnErrorAndValidatorOverrides:
    def test_contract_on_error_fail_raises_even_when_on_breach_warn(self, tmp_path):
        c = DataContract.model_validate({
            "apiVersion": "datacontract/v1", "kind": "DataContract",
            "metadata": {"name": "c", "version": "1.0.0", "owner": {"team": "T", "email": "t@e.com"}},
            "dataset": {"format": "parquet", "location": str(tmp_path / "missing.parquet")},
            "on_breach": "warn",
            "on_error": "fail",
        })
        validator = DataContractValidator(
            contract_name="c", _registry_client=FakeRegistry(c), notifiers=[],
        )
        with pytest.raises(DataContractEvaluationError):
            validator.validate()

    def test_validator_on_breach_override_enforces_fail_on_warn_contract(self, tmp_parquet):
        c = make_contract(location=str(tmp_parquet), on_breach="warn", volume={"min_rows": 999})
        validator = DataContractValidator(
            contract_name="c", _registry_client=FakeRegistry(c), notifiers=[], on_breach="fail",
        )
        with pytest.raises(DataContractBreachError):
            validator.validate()

    def test_validator_on_error_override_enforces_fail_on_warn_contract(self, tmp_path):
        c = make_contract(location=str(tmp_path / "missing.parquet"), on_breach="warn")
        validator = DataContractValidator(
            contract_name="c", _registry_client=FakeRegistry(c), notifiers=[], on_error="fail",
        )
        with pytest.raises(DataContractEvaluationError):
            validator.validate()


class TestSkippedAndZeroRowHandling:
    def test_zero_row_quality_emits_explicit_skipped_clause(self):
        c = make_contract(quality=[{"column": "amount", "max_null_percentage": 0.0}])
        res = QualityValidator().validate(pd.DataFrame({"amount": pd.Series([], dtype="float64")}), c, None)
        assert len(res) == 1
        assert res[0].status == ClauseStatus.SKIPPED
        assert "0 rows" in res[0].observed

    def test_fail_on_skipped_turns_skipped_into_breach(self):
        c = make_contract(quality=[{"column": "amount", "max_null_percentage": 0.0}])
        df = pd.DataFrame({"amount": pd.Series([], dtype="float64")})
        res = validate_dataframe(df, c, fail_on_skipped=True)
        assert res.overall_status == OverallStatus.BREACH


class TestMissingPeriodsColumn:
    def test_periods_with_missing_column_returns_error(self):
        c = DataContract.model_validate({
            "apiVersion": "datacontract/v1", "kind": "DataContract",
            "metadata": {"name": "c", "version": "1.0.0", "owner": {"team": "T", "email": "t@e.com"}},
            "dataset": {"format": "parquet", "location": "x.parquet"},
            "periods": {"column": "as_of_month"},
        })
        res = validate_dataframe(pd.DataFrame({"other": [1, 2]}), c, periods="2024-01..2024-01")
        assert res.overall_status == OverallStatus.ERROR
        assert "as_of_month" in (res.error_message or "")

    def test_periods_without_periods_section_returns_error(self):
        c = make_contract()
        res = validate_dataframe(pd.DataFrame({"other": [1, 2]}), c, periods="2024-01..2024-01")
        assert res.overall_status == OverallStatus.ERROR
        assert "no 'periods' section" in (res.error_message or "")


class TestUnknownKeysStrictAndNull:
    def test_null_valued_typo_key_now_warns(self):
        with pytest.warns(UnknownContractKeyWarning, match="freshnes"):
            DataContract.model_validate({
                "apiVersion": "datacontract/v1", "kind": "DataContract",
                "metadata": {"name": "c", "version": "1.0.0", "owner": {"team": "T", "email": "t@e.com"}},
                "dataset": {"format": "parquet", "location": "x.parquet"},
                "freshnes": None,
            })

    def test_load_contract_strict_raises_on_unknown_key(self, tmp_path):
        p = tmp_path / "typo.yaml"
        p.write_text(
            "apiVersion: datacontract/v1\nkind: DataContract\n"
            "metadata: {name: c, version: '1.0.0', owner: {team: t, email: e}}\n"
            "dataset: {format: parquet, location: x.parquet}\n"
            "freshnes: {max_age_hours: 24}\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="freshnes"):
            load_contract(p, strict=True)
