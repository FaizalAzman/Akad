"""Regression tests for Issue #30: the gate's exception text names the failed
(or errored) clauses, so an orchestrator log shows the cause on its own."""
from __future__ import annotations

import pandas as pd
import pytest

from akad import DataContractValidator
from akad.sdk import DataContractBreachError, DataContractEvaluationError
from tests.conftest import make_contract


def _frame() -> pd.DataFrame:
    return pd.DataFrame({
        "sale_id": ["S-1", "S-2", "S-3", "S-3"],
        "amount": [10.0, -250.0, 30.0, 20.0],
        "currency_code": ["MYR", "INVALID_CCY", "USD", "MYR"],
    })


def _contract(**overrides):
    params = {
        "on_breach": "fail",
        "schema_columns": [
            {"name": "sale_id", "type": "string"},
            {"name": "amount", "type": "float"},
            {"name": "currency_code", "type": "string", "allowed_values": ["MYR", "USD"]},
        ],
        "quality": [
            {"column": "sale_id", "max_duplicate_percentage": 0.0},
            {"column": "amount", "min_value": 0.01},
        ],
        "business_rules": [{"name": "positive_amount", "expression": "amount > 0"}],
    }
    params.update(overrides)
    return make_contract(**params)


def _breach(contract, df=None, **kwargs) -> str:
    with pytest.raises(DataContractBreachError) as info:
        DataContractValidator(contract=contract, **kwargs).validate_dataframe(_frame() if df is None else df)
    return str(info.value)


class TestBreachMessage:
    def test_names_every_failed_clause(self):
        assert _breach(_contract()) == (
            'Contract "test_contract" breached. 4 clause(s) failed: '
            "schema.allowed_values(currency_code), quality.duplicate_percentage(sale_id), "
            "quality.min_value(amount), business_rule(positive_amount)."
        )

    def test_keeps_the_old_prefix(self):
        assert _breach(_contract()).startswith('Contract "test_contract" breached. 4 clause(s) failed')

    @pytest.mark.parametrize("redact", [True, False])
    def test_carries_no_data_values(self, redact):
        text = _breach(_contract(), redact_values=redact)
        for value in ("INVALID_CCY", "-250", "S-3"):
            assert value not in text

    def test_caps_the_list(self):
        rules = [{"name": f"r{i:02d}", "expression": "amount > 1000"} for i in range(13)]
        text = _breach(_contract(schema_columns=None, quality=None, business_rules=rules))
        assert "13 clause(s) failed" in text
        assert "business_rule(r09)" in text
        assert "business_rule(r10)" not in text
        assert text.endswith(", and 3 more.")

    def test_also_names_errored_clauses(self):
        rules = [
            {"name": "positive_amount", "expression": "amount > 0"},
            {"name": "broken", "expression": "no_such_column > 0"},
        ]
        text = _breach(_contract(schema_columns=None, quality=None, business_rules=rules))
        assert "1 clause(s) failed: business_rule(positive_amount)" in text
        assert "; 1 clause(s) errored: business_rule.error(broken)." in text

    def test_names_skipped_clauses_under_fail_on_skipped(self):
        contract = _contract(schema_columns=None, business_rules=None,
                             quality=[{"column": "amount", "min_value": 0.01}])
        empty = pd.DataFrame({"amount": pd.Series([None, None], dtype="float64")})
        text = _breach(contract, df=empty, fail_on_skipped=True)
        assert "0 clause(s) failed; 1 clause(s) skipped with fail_on_skipped: quality.min_value(amount)." in text


class TestEvaluationErrorMessage:
    def _error(self, contract, df=None, **kwargs) -> str:
        with pytest.raises(DataContractEvaluationError) as info:
            DataContractValidator(contract=contract, on_error="fail", **kwargs).validate_dataframe(
                _frame() if df is None else df
            )
        return str(info.value)

    def test_names_errored_clauses(self):
        contract = _contract(schema_columns=None, quality=None,
                             business_rules=[{"name": "broken", "expression": "no_such_column > 0"}])
        assert self._error(contract) == (
            'Contract "test_contract" could not be evaluated: 1 clause(s) errored: business_rule.error(broken)'
        )

    def test_run_level_error_is_kept_without_redaction(self):
        text = self._error(_contract(), periods="2026-01..2026-01")
        assert "Cannot apply periods" in text
        assert "periods was given" in text

    def test_run_level_error_is_redacted_with_redaction(self):
        text = self._error(_contract(), periods="2026-01..2026-01", redact_values=True)
        assert text == (
            "Contract \"test_contract\" could not be evaluated: Cannot apply periods '2026-01..2026-01': [REDACTED]"
        )
