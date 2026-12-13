"""Tests for BusinessRuleValidator — cross-column/conditional pandas-eval rules."""
from __future__ import annotations

import pandas as pd
import pytest
from pydantic import ValidationError

from akad.models.result import ClauseStatus
from akad.validators.business_rule_validator import BusinessRuleValidator
from tests.conftest import make_contract


class TestSimpleExpression:
    def test_pass_when_all_rows_satisfy(self):
        df = pd.DataFrame({"amount": [10.0, 20.0, 30.0]})
        contract = make_contract(business_rules=[
            {"name": "positive_amount", "expression": "amount > 0"},
        ])
        results = BusinessRuleValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.PASS

    def test_fail_when_some_rows_violate(self):
        df = pd.DataFrame({"amount": [10.0, -5.0, 30.0]})
        contract = make_contract(business_rules=[
            {"name": "positive_amount", "expression": "amount > 0"},
        ])
        results = BusinessRuleValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.FAIL
        assert results[0].observed == {"violating_rows": 1}


class TestCrossColumnExpression:
    def test_pass_when_relationship_holds(self):
        df = pd.DataFrame({"start": [1, 5], "end": [3, 9]})
        contract = make_contract(business_rules=[
            {"name": "end_after_start", "expression": "end >= start"},
        ])
        results = BusinessRuleValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.PASS

    def test_fail_when_relationship_violated(self):
        df = pd.DataFrame({"start": [1, 10], "end": [3, 9]})
        contract = make_contract(business_rules=[
            {"name": "end_after_start", "expression": "end >= start"},
        ])
        results = BusinessRuleValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.FAIL
        assert results[0].observed == {"violating_rows": 1}


class TestConditionalExpression:
    def test_null_check_only_applies_when_condition_met(self):
        df = pd.DataFrame({
            "status": ["COMPLETED", "PENDING", "COMPLETED"],
            "ship_date": ["2024-01-01", None, None],
        })
        contract = make_contract(business_rules=[
            {
                "name": "ship_date_required",
                "expression": 'not (status == "COMPLETED" and ship_date.isnull())',
            },
        ])
        results = BusinessRuleValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.FAIL
        assert results[0].observed == {"violating_rows": 1}

    def test_description_included_in_failure_message(self):
        df = pd.DataFrame({"amount": [-1.0]})
        contract = make_contract(business_rules=[
            {
                "name": "positive_amount", "expression": "amount > 0",
                "description": "Amounts must never be negative",
            },
        ])
        results = BusinessRuleValidator().validate(df, contract, None)
        assert "Amounts must never be negative" in results[0].message


class TestMultipleRules:
    def test_each_rule_produces_its_own_clause(self):
        df = pd.DataFrame({"amount": [10.0], "start": [1], "end": [5]})
        contract = make_contract(business_rules=[
            {"name": "positive_amount", "expression": "amount > 0"},
            {"name": "end_after_start", "expression": "end >= start"},
        ])
        results = BusinessRuleValidator().validate(df, contract, None)
        assert len(results) == 2
        assert all(r.status == ClauseStatus.PASS for r in results)
        assert {r.clause_target for r in results} == {"positive_amount", "end_after_start"}


class TestMalformedExpression:
    def test_invalid_syntax_is_refused_when_the_contract_loads(self):
        # Changed in #44: was an ERROR clause at run time.
        with pytest.raises(ValidationError, match="rule 'broken': expression: cannot parse"):
            make_contract(business_rules=[
                {"name": "broken", "expression": "this is not valid python !!!"},
            ])

    def test_unknown_column_becomes_error_not_a_crash(self):
        df = pd.DataFrame({"amount": [10.0]})
        contract = make_contract(business_rules=[
            {"name": "typo", "expression": "amonut > 0"},
        ])
        results = BusinessRuleValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.ERROR


class TestEdgeCases:
    def test_no_rules_returns_empty(self):
        df = pd.DataFrame({"amount": [10.0]})
        contract = make_contract()
        results = BusinessRuleValidator().validate(df, contract, None)
        assert results == []

    def test_empty_dataframe_gives_a_skipped_clause(self):
        # Changed in #44: an empty frame gave no clause, so fail_on_skipped missed it.
        df = pd.DataFrame({"amount": pd.Series([], dtype="float64")})
        contract = make_contract(business_rules=[
            {"name": "positive_amount", "expression": "amount > 0"},
        ])
        results = BusinessRuleValidator().validate(df, contract, None)
        assert [(r.clause_target, r.status) for r in results] == [("positive_amount", ClauseStatus.SKIPPED)]
        assert "no rows" in results[0].message

    def test_blocks_unsafe_builtin_access(self):
        with pytest.raises(ValidationError, match=r"method \.system\(\) is not allowed"):
            make_contract(business_rules=[
                {"name": "unsafe", "expression": "__import__('os').system('echo hi') == 0"},
            ])


class TestSafeEvaluatorSecurity:
    """df.eval() is gone — locals (@), dunders, and arbitrary Series methods are blocked."""

    # Changed in #44: these were ERROR clauses at run time; the contract now fails to load.
    @pytest.mark.parametrize(("expression", "message"), [
        ("@pd.Series([True, True])", "cannot parse"),
        ("a.__class__.__mro__[1].__name__ == 'NDFrame'", "is not allowed"),
        ("a.to_json() != ''", r"method \.to_json\(\) is not allowed"),
    ])
    def test_blocks_locals_dunders_and_arbitrary_methods_at_load(self, expression, message):
        with pytest.raises(ValidationError, match=message):
            make_contract(business_rules=[{"name": "r", "expression": expression}])

    def test_non_boolean_expression_becomes_error_and_scalar_bool_does_not_crash(self):
        df = pd.DataFrame({"amount": [10.0, 20.0]})
        contract = make_contract(business_rules=[
            {"name": "always_false", "expression": "1 == 2"},
            {"name": "numeric", "expression": "amount + 1"},
            {"name": "literal_int", "expression": "42"},
        ])
        results = BusinessRuleValidator().validate(df, contract, None)
        assert [r.status for r in results] == [
            ClauseStatus.FAIL, ClauseStatus.ERROR, ClauseStatus.ERROR,
        ]


class TestNullableNAHandling:
    """Nullable pd.NA in assertions must fail closed, never silently pass."""

    def test_nullable_int64_na_is_a_violation(self):
        df = pd.DataFrame({"amount": pd.Series([10, None], dtype="Int64")})
        contract = make_contract(business_rules=[
            {"name": "positive_amount", "expression": "amount > 0"},
        ])
        results = BusinessRuleValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.FAIL
        assert results[0].observed == {"violating_rows": 1}

    def test_nullable_boolean_na_is_a_violation(self):
        df = pd.DataFrame({"flag": pd.Series([True, None], dtype="boolean")})
        contract = make_contract(business_rules=[
            {"name": "must_be_true", "expression": "flag"},
        ])
        results = BusinessRuleValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.FAIL
        assert results[0].observed == {"violating_rows": 1}

    def test_explicit_isnull_guard_passes_with_nullable_int64(self):
        df = pd.DataFrame({"amount": pd.Series([10, None], dtype="Int64")})
        contract = make_contract(business_rules=[
            {"name": "null_or_positive", "expression": "isnull(amount) or amount > 0"},
        ])
        results = BusinessRuleValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.PASS

    def test_supports_in_chained_compare_coalesce_and_abs(self):
        df = pd.DataFrame({
            "code": ["A", "B"],
            "val": pd.Series([5, None], dtype="Int64"),
            "delta": [-2, 3],
        })
        contract = make_contract(business_rules=[
            {"name": "allowed_codes", "expression": "code in ('A', 'B')"},
            {"name": "coalesced_range", "expression": "0 <= coalesce(val, 1) <= 10"},
            {"name": "bounded_delta", "expression": "abs(delta) < 5"},
        ])
        results = BusinessRuleValidator().validate(df, contract, None)
        assert all(r.status == ClauseStatus.PASS for r in results)
