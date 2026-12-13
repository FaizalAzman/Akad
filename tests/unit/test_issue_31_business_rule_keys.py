"""Regression tests for Issue #31: business_rules can declare a `key` and then
report the violating rows by it."""
from __future__ import annotations

import json
from datetime import date

import pandas as pd
import pytest
from pydantic import ValidationError

from akad import DataContractValidator
from akad.differ import DiffSeverity, diff_contracts
from akad.engine import required_columns, validate_dataframe
from akad.models.result import ClauseStatus
from akad.profiler import contract_to_yaml_dict
from akad.secrets import REDACTED, redact_result
from tests.conftest import make_contract


def _frame() -> pd.DataFrame:
    return pd.DataFrame({
        "sale_id": ["S-5", "S-1", "S-3", "S-3", "S-2"],
        "branch": ["KL", "PG", "KL", "KL", "JB"],
        "amount": [-1.0, 10.0, -2.0, -2.0, -3.0],
    })


def _rule(**extra) -> dict:
    return {"name": "positive_amount", "expression": "amount > 0", **extra}


def _clause(df: pd.DataFrame, rule: dict, **kwargs):
    result = validate_dataframe(df, make_contract(business_rules=[rule]), **kwargs)
    return next(c for c in result.clause_results if c.clause_target == rule["name"])


class TestReportedKeys:
    def test_lists_distinct_sorted_keys(self):
        clause = _clause(_frame(), _rule(key=["sale_id"]))
        assert clause.status == ClauseStatus.FAIL
        assert clause.observed == {"violating_rows": 4}  # rows, as before
        assert clause.violating_keys == [{"sale_id": "S-2"}, {"sale_id": "S-3"}, {"sale_id": "S-5"}]

    def test_compound_key(self):
        clause = _clause(_frame(), _rule(key=["branch", "sale_id"]))
        assert clause.violating_keys == [
            {"branch": "JB", "sale_id": "S-2"},
            {"branch": "KL", "sale_id": "S-3"},
            {"branch": "KL", "sale_id": "S-5"},
        ]

    def test_passing_rule_lists_no_keys(self):
        df = _frame().assign(amount=1.0)
        clause = _clause(df, _rule(key=["sale_id"]))
        assert clause.status == ClauseStatus.PASS
        assert clause.violating_keys == []

    def test_without_key_nothing_changes(self):
        clause = _clause(_frame(), _rule())
        assert clause.violating_keys is None
        assert "violating_keys" not in clause.to_dict()

    def test_na_assertion_counts_and_is_reported(self):
        df = pd.DataFrame({"sale_id": ["A", "B"], "amount": pd.array([1, None], dtype="Int64")})
        assert _clause(df, _rule(key=["sale_id"])).violating_keys == [{"sale_id": "B"}]

    def test_soft_override_rows_are_not_reported(self):
        df = _frame().assign(override=[True, False, False, False, False])
        rule = _rule(key=["sale_id"], severity="soft", override_column="override")
        assert {"sale_id": "S-5"} not in _clause(df, rule).violating_keys

    def test_values_are_json_safe(self):
        df = pd.DataFrame({
            "day": [date(2026, 12, 1), date(2026, 11, 1)],
            "n": pd.array([7, None], dtype="Int64"),
            "amount": [-1.0, -1.0],
        })
        keys = _clause(df, _rule(key=["day", "n"])).violating_keys
        assert keys == [{"day": "2026-11-01", "n": None}, {"day": "2026-12-01", "n": 7}]
        json.dumps(keys)

    def test_mixed_type_key_still_sorts(self):
        df = pd.DataFrame({"id": [3, "b", "a"], "amount": [-1.0, -1.0, -1.0]})
        keys = _clause(df, _rule(key=["id"])).violating_keys
        assert sorted(k["id"] for k in keys if isinstance(k["id"], str)) == ["a", "b"]
        assert len(keys) == 3


class TestCap:
    def _many(self) -> pd.DataFrame:
        return pd.DataFrame({"sale_id": [f"S-{i:02d}" for i in range(30)], "amount": [-1.0] * 30})

    def test_default_cap_is_20(self):
        keys = _clause(self._many(), _rule(key=["sale_id"])).violating_keys
        assert len(keys) == 20
        assert keys[0] == {"sale_id": "S-00"}

    def test_max_keys_from_the_validator(self):
        contract = make_contract(business_rules=[_rule(key=["sale_id"])])
        result = DataContractValidator(contract=contract, max_keys=3).validate_dataframe(self._many())
        assert len(result.failed_clauses[0].violating_keys) == 3

    def test_zero_means_all(self):
        keys = _clause(self._many(), _rule(key=["sale_id"]), max_keys=0).violating_keys
        assert len(keys) == 30


class TestErrorsAndContract:
    def test_missing_key_column_is_an_error_clause(self):
        clause = _clause(_frame(), _rule(key=["no_such_column"]))
        assert clause.status == ClauseStatus.ERROR
        assert "no_such_column" in clause.message

    @pytest.mark.parametrize("key", [[], [""], ["a", "a"]])
    def test_invalid_key_is_rejected_on_load(self, key):
        with pytest.raises(ValidationError):
            make_contract(business_rules=[_rule(key=key)])

    def test_column_with_space_is_allowed(self):
        df = pd.DataFrame({"sale id": ["X"], "amount": [-1.0]})
        assert _clause(df, _rule(key=["sale id"])).violating_keys == [{"sale id": "X"}]

    def test_redaction_masks_the_keys(self):
        result = validate_dataframe(_frame(), make_contract(business_rules=[_rule(key=["sale_id"])]))
        keys = redact_result(result).failed_clauses[0].violating_keys
        assert keys and all(k == {"sale_id": REDACTED} for k in keys)

    def test_key_is_kept_in_yaml_and_omitted_when_unset(self):
        with_key = contract_to_yaml_dict(make_contract(business_rules=[_rule(key=["sale_id"])]))
        without = contract_to_yaml_dict(make_contract(business_rules=[_rule()]))
        assert with_key["business_rules"][0]["key"] == ["sale_id"]
        assert "key" not in without["business_rules"][0]
        assert "key" not in make_contract(business_rules=[_rule()]).model_dump(by_alias=True)["business_rules"][0]

    def test_key_columns_survive_column_pruning(self):
        contract = make_contract(business_rules=[_rule(key=["sale_id"])])
        assert "sale_id" in required_columns(contract)


class TestDiff:
    def test_key_change_is_non_breaking(self):
        old = make_contract(business_rules=[_rule()])
        new = make_contract(business_rules=[_rule(key=["sale_id"])])
        entries = diff_contracts(old, new)
        assert [e.severity for e in entries] == [DiffSeverity.NON_BREAKING]
        assert "key changed" in entries[0].message
