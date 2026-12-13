"""Issue #58: per-check ``on_fail`` (fail | warn) and violation limits.

- ``on_fail: warn`` on a check or rule turns its FAIL into WARN: reported,
  never a breach. ERROR stays ERROR. ``severity`` (hard/soft overrides) is a
  different setting and is unchanged.
- ``max_violations`` / ``max_violation_percentage`` let a row-level check
  (allowed_values, min/max bounds, business_rules, row_rules) pass while the
  violating rows are within the limit, compared exactly.
"""
from __future__ import annotations

import json
import logging
from decimal import Decimal
from typing import Any

import jsonschema
import pandas as pd
import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from akad import engine
from akad.cli import app
from akad.differ import DiffSeverity, diff_contracts
from akad.engine import overall_status
from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus, ValidationResult
from akad.result_schema import load_result_schema, result_json_schema
from akad.schema import contract_json_schema
from akad.sdk import DataContractValidator
from akad.secrets import REDACTED, redact_result
from akad.trace import trace_rows
from akad.validators.percent import within_violation_limit


def _raw(**sections: Any) -> dict[str, Any]:
    return {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "unused"},
        **sections,
    }


def _contract(**sections: Any) -> DataContract:
    return DataContract.model_validate(_raw(**sections))


def _run(df: pd.DataFrame, contract: DataContract, **kwargs: Any) -> ValidationResult:
    return engine.validate_dataframe(df, contract, **kwargs)


def _clause(result: ValidationResult, clause_type: str, target: str | None = None) -> ClauseResult:
    matches = [
        c for c in result.clause_results
        if c.clause_type == clause_type and (target is None or c.clause_target == target)
    ]
    assert len(matches) == 1, result.clause_results
    return matches[0]


# ─── the contract model ─────────────────────────────────────────────────────

class TestContractModel:
    def test_on_fail_defaults_to_fail_and_is_left_out_of_the_dump(self):
        c = _contract(
            schema={"columns": [{"name": "a", "type": "string", "allowed_values": ["x"]}]},
            freshness={"max_age_hours": 1},
            volume={"min_rows": 1},
            quality=[{"column": "a", "min_value": 0}],
            business_rules=[{"name": "b", "expression": "a > 0"}],
            row_rules=[{"name": "r", "expect": "a > 0"}],
            aggregate_rules=[{"name": "u", "unique": ["a"]}],
        )
        assert c.schema_ is not None and c.schema_.on_fail == "fail"
        assert c.schema_.columns[0].on_fail is None   # follows schema.on_fail
        assert c.schema_.column_on_fail(c.schema_.columns[0]) == "fail"
        assert c.freshness is not None and c.freshness.on_fail == "fail"
        assert c.volume is not None and c.volume.on_fail == "fail"
        assert c.quality[0].on_fail == "fail"
        assert all(rule.on_fail == "fail" for _, rule in c.all_rules)
        dump = json.dumps(c.model_dump(by_alias=True, mode="json"))
        for key in ("on_fail", "max_violations", "max_violation_percentage"):
            assert key not in dump

    def test_set_values_are_dumped(self):
        c = _contract(
            quality=[{"column": "a", "min_value": 0, "on_fail": "warn", "max_violations": 3}],
            row_rules=[{"name": "r", "expect": "a > 0", "on_fail": "warn", "max_violation_percentage": 0.5}],
        )
        dump = c.model_dump(by_alias=True, mode="json")
        assert dump["quality"][0]["on_fail"] == "warn"
        assert dump["quality"][0]["max_violations"] == 3
        assert dump["row_rules"][0]["max_violation_percentage"] == 0.5
        assert DataContract.model_validate(dump) == c

    def test_on_fail_value_is_checked(self):
        with pytest.raises(ValidationError, match="on_fail"):
            _contract(volume={"min_rows": 1, "on_fail": "error"})

    def test_column_on_fail_overrides_the_schema(self):
        c = _contract(schema={"on_fail": "warn", "columns": [
            {"name": "a", "type": "string"}, {"name": "b", "type": "string", "on_fail": "fail"},
        ]})
        assert c.schema_ is not None
        assert [c.schema_.column_on_fail(col) for col in c.schema_.columns] == ["warn", "fail"]

    def test_severity_and_on_fail_are_independent(self):
        c = _contract(business_rules=[{
            "name": "b", "expression": "a > 0", "severity": "soft", "override_column": "ok", "on_fail": "warn",
        }])
        assert (c.business_rules[0].severity, c.business_rules[0].on_fail) == ("soft", "warn")

    @pytest.mark.parametrize("section", [
        {"quality": [{"column": "a", "min_value": 0, "max_violations": 1, "max_violation_percentage": 1}]},
        {"business_rules": [{"name": "b", "expression": "a > 0", "max_violations": 1,
                             "max_violation_percentage": 1}]},
        {"row_rules": [{"name": "r", "expect": "a > 0", "max_violations": 1, "max_violation_percentage": 1}]},
        {"schema": {"columns": [{"name": "a", "type": "string", "allowed_values": ["x"], "max_violations": 1,
                                 "max_violation_percentage": 1}]}},
    ])
    def test_one_limit_at_a_time(self, section):
        with pytest.raises(ValidationError, match="set max_violations or max_violation_percentage, not both"):
            _contract(**section)

    def test_a_limit_needs_a_check_that_counts_rows(self):
        with pytest.raises(ValidationError, match="set one of min_value, max_value, pattern, min_length, max_length, scale or remove max_violations"):
            _contract(quality=[{"column": "a", "max_null_percentage": 5, "max_violations": 1}])
        with pytest.raises(ValidationError, match="set allowed_values or remove max_violation_percentage"):
            _contract(schema={"columns": [{"name": "a", "type": "string", "max_violation_percentage": 1}]})

    @pytest.mark.parametrize("value", [-1, 100.5, float("inf"), float("nan")])
    def test_percentage_limit_range(self, value):
        with pytest.raises(ValidationError):
            _contract(business_rules=[{"name": "b", "expression": "a > 0", "max_violation_percentage": value}])

    def test_negative_count_limit_is_refused(self):
        with pytest.raises(ValidationError):
            _contract(row_rules=[{"name": "r", "expect": "a > 0", "max_violations": -1}])

    @pytest.mark.parametrize("section", ["aggregate_rules", "temporal_rules"])
    def test_limits_are_unknown_keys_on_rules_that_do_not_count_rows(self, section):
        rule = {"name": "u", "unique": ["a"]} if section == "aggregate_rules" else {
            "name": "t", "kind": "max_run", "cond": "a", "max": 1,
        }
        with pytest.warns(UserWarning, match="max_violations"):
            _contract(**{section: [{**rule, "max_violations": 1}]})

    def test_json_schema_has_the_new_keys(self):
        defs = contract_json_schema()["$defs"]
        for model in ("ColumnSpec", "SchemaSpec", "FreshnessSpec", "VolumeSpec", "QualityRule", "BusinessRule",
                      "RowRule", "AggregateRule", "ReconciliationRule", "TemporalRule", "TransitionRule"):
            assert "on_fail" in defs[model]["properties"], model
        for model in ("ColumnSpec", "QualityRule", "BusinessRule", "RowRule"):
            assert {"max_violations", "max_violation_percentage"} <= set(defs[model]["properties"]), model
        assert "max_violations" not in defs["AggregateRule"]["properties"]


# ─── statuses ───────────────────────────────────────────────────────────────

def _c(status: ClauseStatus) -> ClauseResult:
    return ClauseResult("x", None, status, {}, {}, "")


class TestOverallStatus:
    def test_warnings_alone_are_compliant(self):
        assert overall_status([_c(ClauseStatus.PASS), _c(ClauseStatus.WARN)]) == OverallStatus.COMPLIANT

    def test_a_failure_is_still_a_breach(self):
        assert overall_status([_c(ClauseStatus.WARN), _c(ClauseStatus.FAIL)]) == OverallStatus.BREACH

    def test_an_error_beside_warnings_is_an_error(self):
        assert overall_status([_c(ClauseStatus.WARN), _c(ClauseStatus.ERROR)]) == OverallStatus.ERROR

    def test_fail_on_skipped_is_unchanged(self):
        assert overall_status([_c(ClauseStatus.SKIPPED)], fail_on_skipped=True) == OverallStatus.BREACH

    def test_counts_and_lists(self):
        result = ValidationResult(
            "t", "1.0.0", "", pd.Timestamp("2026-01-01", tz="UTC").to_pydatetime(), OverallStatus.COMPLIANT,
            [_c(ClauseStatus.WARN), _c(ClauseStatus.WARN), _c(ClauseStatus.PASS)],
        )
        assert result.clause_counts == {"PASS": 1, "FAIL": 0, "SKIPPED": 0, "ERROR": 0, "WARN": 2}
        assert len(result.warned_clauses) == 2
        assert result.failed_clauses == []
        assert not result.is_breach


# ─── on_fail: warn, per check family ────────────────────────────────────────

class TestOnFailWarn:
    def test_schema_column_checks(self):
        df = pd.DataFrame({"a": ["x", "BAD", None], "n": [1, 2, 3]})
        c = _contract(schema={"columns": [
            {"name": "a", "type": "string", "nullable": False, "allowed_values": ["x"], "on_fail": "warn"},
            {"name": "n", "type": "string", "on_fail": "warn"},
            {"name": "missing", "type": "string", "on_fail": "warn"},
        ]})
        result = _run(df, c)
        assert result.overall_status == OverallStatus.COMPLIANT
        statuses = {(x.clause_type, x.clause_target): x.status for x in result.clause_results}
        assert statuses[("schema.column_nullable", "a")] == ClauseStatus.WARN
        assert statuses[("schema.allowed_values", "a")] == ClauseStatus.WARN
        assert statuses[("schema.column_type", "a")] == ClauseStatus.PASS
        assert statuses[("schema.column_type", "n")] == ClauseStatus.WARN
        assert statuses[("schema.column_exists", "missing")] == ClauseStatus.WARN
        warned = _clause(result, "schema.allowed_values")
        assert warned.message == "Column \"a\" contains values not in allowed list: ['BAD']"

    def test_schema_on_fail_is_the_column_default(self):
        df = pd.DataFrame({"a": ["BAD"], "b": ["BAD"], "extra": [1]})
        c = _contract(schema={"on_fail": "warn", "enforce_no_extra_columns": True, "columns": [
            {"name": "a", "type": "string", "allowed_values": ["x"]},
            {"name": "b", "type": "string", "allowed_values": ["x"], "on_fail": "fail"},
        ]})
        result = _run(df, c)
        assert _clause(result, "schema.allowed_values", "a").status == ClauseStatus.WARN
        assert _clause(result, "schema.allowed_values", "b").status == ClauseStatus.FAIL
        assert _clause(result, "schema.no_extra_columns").status == ClauseStatus.WARN
        assert result.overall_status == OverallStatus.BREACH

    def test_duplicate_columns_follow_schema_on_fail(self):
        df = pd.DataFrame([[1, 2]], columns=["a", "a"])
        c = _contract(schema={"on_fail": "warn", "columns": [{"name": "a", "type": "integer"}]})
        result = _run(df, c)
        assert _clause(result, "schema.duplicate_columns").status == ClauseStatus.WARN
        assert result.overall_status == OverallStatus.COMPLIANT

    def test_quality(self):
        df = pd.DataFrame({"a": [1.0, None, -5.0]})
        c = _contract(quality=[
            {"column": "a", "max_null_percentage": 0, "min_value": 0, "on_fail": "warn"},
            {"column": "missing", "max_null_percentage": 0, "on_fail": "warn"},
        ])
        result = _run(df, c)
        assert {x.clause_type: x.status for x in result.clause_results} == {
            "quality.null_percentage": ClauseStatus.WARN,
            "quality.min_value": ClauseStatus.WARN,
            "quality": ClauseStatus.WARN,
        }
        assert result.overall_status == OverallStatus.COMPLIANT

    def test_a_column_with_two_quality_entries_has_two_levels(self):
        df = pd.DataFrame({"a": [1.0, None, -5.0]})
        c = _contract(quality=[
            {"column": "a", "max_null_percentage": 0, "on_fail": "warn"},
            {"column": "a", "min_value": 0},
        ])
        result = _run(df, c)
        assert _clause(result, "quality.null_percentage").status == ClauseStatus.WARN
        assert _clause(result, "quality.min_value").status == ClauseStatus.FAIL

    def test_volume(self):
        result = _run(pd.DataFrame({"a": [1]}), _contract(volume={"min_rows": 5, "on_fail": "warn"}))
        assert _clause(result, "volume.min_rows").status == ClauseStatus.WARN
        assert result.overall_status == OverallStatus.COMPLIANT

    def test_freshness(self):
        df = pd.DataFrame({"ts": pd.to_datetime(["2000-01-01"], utc=True)})
        c = _contract(freshness={"max_age_hours": 1, "check_column": "ts", "on_fail": "warn"})
        result = _run(df, c)
        assert _clause(result, "freshness").status == ClauseStatus.WARN
        assert result.overall_status == OverallStatus.COMPLIANT

    def test_freshness_error_stays_error(self):
        df = pd.DataFrame({"ts": [1, 2]})
        c = _contract(freshness={"max_age_hours": 1, "check_column": "ts", "on_fail": "warn"})
        result = _run(df, c)
        assert _clause(result, "freshness").status == ClauseStatus.ERROR
        assert result.overall_status == OverallStatus.ERROR

    def test_business_rule(self):
        df = pd.DataFrame({"id": [1, 2], "a": [1, -1]})
        c = _contract(business_rules=[{"name": "pos", "expression": "a > 0", "key": ["id"], "on_fail": "warn"}])
        result = _run(df, c)
        clause = _clause(result, "business_rule")
        assert clause.status == ClauseStatus.WARN
        assert clause.violating_keys == [{"id": 2}]
        assert result.overall_status == OverallStatus.COMPLIANT

    def test_business_rule_error_stays_error(self):
        df = pd.DataFrame({"a": [1]})
        c = _contract(business_rules=[{"name": "b", "expression": "nope > 0", "on_fail": "warn"}])
        assert _clause(_run(df, c), "business_rule.error").status == ClauseStatus.ERROR

    def test_row_rule(self):
        df = pd.DataFrame({"a": [1, -1]})
        c = _contract(row_rules=[{"name": "r", "expect": "a > 0", "on_fail": "warn"}])
        result = _run(df, c)
        assert _clause(result, "row_rule").status == ClauseStatus.WARN
        assert result.overall_status == OverallStatus.COMPLIANT

    def test_aggregate_rule(self):
        df = pd.DataFrame({"a": [1, 1]})
        c = _contract(aggregate_rules=[{"name": "u", "unique": ["a"], "on_fail": "warn"}])
        assert _clause(_run(df, c), "aggregate_rule").status == ClauseStatus.WARN

    def test_reconciliation_rule(self):
        df = pd.DataFrame({"id": [1, 2]})
        c = _contract(
            datasets={"other": {"format": "parquet", "location": "unused"}},
            reconciliation_rules=[{
                "name": "r", "kind": "exists", "left": {"dataset": "snapshot"}, "right": {"dataset": "other"},
                "on": ["id"], "on_fail": "warn",
            }],
        )
        result = _run(df, c, datasets={"other": pd.DataFrame({"id": [1]})})
        assert _clause(result, "reconciliation_rule").status == ClauseStatus.WARN

    def test_temporal_and_transition_rules(self):
        df = pd.DataFrame({
            "id": [1, 1], "period": ["2024-01", "2024-02"], "flag": [True, True], "stage": ["A", "B"],
        })
        c = _contract(
            periods={"column": "period", "keys": {"snapshot": ["id"]}},
            temporal_rules=[{"name": "t", "kind": "max_run", "cond": "flag", "max": 1, "on_fail": "warn"}],
            transition_rules=[{"name": "s", "state": "stage", "from": "A", "to": "B", "forbid": True,
                               "on_fail": "warn"}],
        )
        result = _run(df, c)
        assert _clause(result, "temporal_rule").status == ClauseStatus.WARN
        assert _clause(result, "transition_rule").status == ClauseStatus.WARN
        assert result.overall_status == OverallStatus.COMPLIANT

    def test_sql_rule_error_stays_error(self):
        df = pd.DataFrame({"a": [1]})
        c = _contract(row_rules=[{"name": "r", "expect": "missing > 0", "on_fail": "warn"}])
        assert _clause(_run(df, c), "row_rule.error").status == ClauseStatus.ERROR

    def test_a_passing_check_stays_pass(self):
        result = _run(pd.DataFrame({"a": [1]}), _contract(volume={"min_rows": 1, "on_fail": "warn"}))
        assert _clause(result, "volume.min_rows").status == ClauseStatus.PASS


# ─── violation limits ───────────────────────────────────────────────────────

class TestWithinViolationLimit:
    def test_count(self):
        assert within_violation_limit(3, 10, 3, None)
        assert not within_violation_limit(4, 10, 3, None)

    def test_percentage_is_exact(self):
        # 7 of 100 is 7.000000000000001% in floating point.
        assert within_violation_limit(7, 100, None, 7.0)
        assert within_violation_limit(1, 200, None, 0.5)
        assert not within_violation_limit(2, 200, None, 0.5)

    def test_no_limit_means_none_allowed(self):
        assert within_violation_limit(0, 10, None, None)
        assert not within_violation_limit(1, 10, None, None)


class TestAllowedValuesLimit:
    def _column(self, **limit: Any) -> DataContract:
        return _contract(schema={"columns": [
            {"name": "c", "type": "string", "allowed_values": ["MYR", "USD"], **limit},
        ]})

    def test_rows_within_the_count_pass(self):
        df = pd.DataFrame({"c": ["MYR", "XYZ", "XYZ", "ABC", None]})
        clause = _clause(_run(df, self._column(max_violations=3)), "schema.allowed_values")
        assert clause.status == ClauseStatus.PASS
        assert clause.message == ""
        assert clause.expected == {"allowed": ["MYR", "USD"], "max_violations": 3}
        assert clause.observed == {
            "unexpected": ["ABC", "XYZ"], "count": 2, "violating_rows": 3, "total_rows": 5, "percentage": 60.0,
        }

    def test_rows_beyond_the_count_fail(self):
        df = pd.DataFrame({"c": ["MYR", "XYZ", "XYZ", "ABC", None]})
        clause = _clause(_run(df, self._column(max_violations=2)), "schema.allowed_values")
        assert clause.status == ClauseStatus.FAIL
        assert clause.message == (
            'Column "c" has 3 row(s) (60.00%) with values not in allowed list, more than the 2 row(s) '
            "allowed: ['ABC', 'XYZ']"
        )

    def test_percentage_boundary(self):
        df = pd.DataFrame({"c": ["MYR"] * 199 + ["XYZ"]})
        assert _clause(_run(df, self._column(max_violation_percentage=0.5)), "schema.allowed_values").status \
            == ClauseStatus.PASS
        df = pd.DataFrame({"c": ["MYR"] * 198 + ["XYZ"] * 2})
        assert _clause(_run(df, self._column(max_violation_percentage=0.5)), "schema.allowed_values").status \
            == ClauseStatus.FAIL

    def test_integer_column(self):
        df = pd.DataFrame({"c": [1, 2, 3, 3]})
        c = _contract(schema={"columns": [{"name": "c", "type": "integer", "allowed_values": [1, 2],
                                           "max_violations": 1}]})
        clause = _clause(_run(df, c), "schema.allowed_values")
        assert clause.status == ClauseStatus.FAIL
        assert clause.observed["violating_rows"] == 2

    def test_no_violation_keeps_counts(self):
        clause = _clause(_run(pd.DataFrame({"c": ["MYR"]}), self._column(max_violations=0)), "schema.allowed_values")
        assert clause.status == ClauseStatus.PASS
        assert clause.observed["violating_rows"] == 0

    def test_limit_and_warn_together(self):
        df = pd.DataFrame({"c": ["XYZ", "XYZ"]})
        clause = _clause(_run(df, self._column(max_violations=1, on_fail="warn")), "schema.allowed_values")
        assert clause.status == ClauseStatus.WARN


class TestBoundLimit:
    def test_min_value_within_count(self):
        df = pd.DataFrame({"a": [5.0, -1.0, -2.0, None]})
        c = _contract(quality=[{"column": "a", "min_value": 0, "max_violations": 2}])
        clause = _clause(_run(df, c), "quality.min_value")
        assert clause.status == ClauseStatus.PASS
        assert clause.expected == {"min": 0.0, "max_violations": 2}
        assert clause.observed == {"min": -2.0, "violating_rows": 2, "total_rows": 4, "percentage": 50.0}

    def test_max_value_beyond_percentage(self):
        df = pd.DataFrame({"a": [1, 2, 300, 400]})
        c = _contract(quality=[{"column": "a", "max_value": 100, "max_violation_percentage": 25}])
        clause = _clause(_run(df, c), "quality.max_value")
        assert clause.status == ClauseStatus.FAIL
        assert clause.message == (
            'Column "a" has 2 row(s) (50.00%) above the max value 100.0, more than the 25.0% of the rows allowed'
        )

    def test_large_integers_are_compared_exactly(self):
        big = 2**53 + 1
        df = pd.DataFrame({"a": pd.array([big, big - 1, 2**62], dtype="Int64")})
        c = _contract(quality=[{"column": "a", "max_value": float(2**53), "max_violations": 0}])
        clause = _clause(_run(df, c), "quality.max_value")
        # float(2**53) is exact; 2**53 + 1 and 2**62 are above it, 2**53 is not.
        assert clause.observed["violating_rows"] == 2

    def test_fractional_bound_on_integers(self):
        df = pd.DataFrame({"a": [1, 2, 3]})
        c = _contract(quality=[{"column": "a", "min_value": 2.5, "max_violations": 5}])
        assert _clause(_run(df, c), "quality.min_value").observed["violating_rows"] == 2

    def test_decimal_column(self):
        df = pd.DataFrame({"a": [Decimal("1.50"), Decimal("-0.01"), None]})
        c = _contract(quality=[{"column": "a", "min_value": 0, "max_violations": 1}])
        clause = _clause(_run(df, c), "quality.min_value")
        assert clause.status == ClauseStatus.PASS
        assert clause.observed["violating_rows"] == 1

    def test_skipped_and_error_expected_carry_the_limit(self):
        c = _contract(quality=[{"column": "a", "min_value": 0, "max_violations": 1}])
        skipped = _clause(_run(pd.DataFrame({"a": [None, None]}), c), "quality.min_value")
        assert skipped.status == ClauseStatus.SKIPPED
        assert skipped.expected == {"min": 0.0, "max_violations": 1}
        errored = _clause(_run(pd.DataFrame({"a": ["x", "y"]}), c), "quality.min_value")
        assert errored.status == ClauseStatus.ERROR
        assert errored.expected == {"min": 0.0, "max_violations": 1}


class TestBusinessRuleLimit:
    def test_within_count(self):
        df = pd.DataFrame({"id": [1, 2, 3, 4], "a": [1, -1, -2, 4]})
        c = _contract(business_rules=[{"name": "pos", "expression": "a > 0", "key": ["id"], "max_violations": 2}])
        clause = _clause(_run(df, c), "business_rule")
        assert clause.status == ClauseStatus.PASS
        assert clause.expected == {"violating_rows": 0, "assertion": "a > 0", "max_violations": 2}
        assert clause.observed == {"violating_rows": 2, "total_rows": 4, "percentage": 50.0}
        assert clause.violating_keys == [{"id": 2}, {"id": 3}]

    def test_beyond_percentage(self):
        df = pd.DataFrame({"a": [1] * 99 + [-1, -1]})
        c = _contract(business_rules=[{"name": "pos", "expression": "a > 0", "max_violation_percentage": 1}])
        clause = _clause(_run(df, c), "business_rule")
        assert clause.status == ClauseStatus.FAIL
        assert clause.message.startswith('Business rule "pos" violated by 2 row(s) (1.98%), more than the 1.0%')

    def test_exact_percentage_boundary(self):
        df = pd.DataFrame({"a": [1] * 93 + [-1] * 7})
        c = _contract(business_rules=[{"name": "pos", "expression": "a > 0", "max_violation_percentage": 7}])
        assert _clause(_run(df, c), "business_rule").status == ClauseStatus.PASS

    def test_without_a_limit_observed_is_unchanged(self):
        df = pd.DataFrame({"a": [1, -1]})
        c = _contract(business_rules=[{"name": "pos", "expression": "a > 0"}])
        clause = _clause(_run(df, c), "business_rule")
        assert clause.observed == {"violating_rows": 1}
        assert clause.expected == {"violating_rows": 0, "assertion": "a > 0"}


class TestRowRuleLimit:
    def test_within_count(self):
        df = pd.DataFrame({"id": [1, 2, 3, 4], "a": [1, -1, -2, 4]})
        c = _contract(row_rules=[{"name": "r", "expect": "a > 0", "key": ["id"], "max_violations": 2}])
        clause = _clause(_run(df, c), "row_rule")
        assert clause.status == ClauseStatus.PASS
        assert clause.expected == {"violating_keys": 0, "assertion": "a > 0", "max_violations": 2}
        assert clause.observed == {"violating_keys": 2, "violating_rows": 2, "total_rows": 4, "percentage": 50.0}
        assert clause.violating_keys == [{"id": 2}, {"id": 3}]

    def test_percentage_counts_the_rows_where_selects(self):
        df = pd.DataFrame({"kind": ["x", "x", "x", "x", "y", "y"], "a": [1, 1, 1, -1, -1, -1]})
        rule = {"name": "r", "where": "kind == 'x'", "expect": "a > 0"}
        ok = _clause(_run(df, _contract(row_rules=[{**rule, "max_violation_percentage": 25}])), "row_rule")
        assert ok.status == ClauseStatus.PASS
        assert ok.observed["violating_rows"] == 1
        assert ok.observed["total_rows"] == 4
        bad = _clause(_run(df, _contract(row_rules=[{**rule, "max_violation_percentage": 20}])), "row_rule")
        assert bad.status == ClauseStatus.FAIL
        assert "violated by 1 row(s) (25.00%), more than the 20.0% of the rows allowed" in bad.message

    def test_rows_are_counted_not_distinct_keys(self):
        df = pd.DataFrame({"id": [1, 1, 1], "a": [-1, -1, -1]})
        c = _contract(row_rules=[{"name": "r", "expect": "a > 0", "key": ["id"], "max_violations": 2}])
        clause = _clause(_run(df, c), "row_rule")
        assert clause.observed["violating_keys"] == 1
        assert clause.observed["violating_rows"] == 3
        assert clause.status == ClauseStatus.FAIL

    def test_periods_batch_is_the_denominator(self):
        df = pd.DataFrame({"period": ["2024-01", "2024-02", "2024-02"], "a": [-1, 1, -1]})
        c = _contract(periods={"column": "period"},
                      row_rules=[{"name": "r", "expect": "a > 0", "max_violation_percentage": 50}])
        clause = _clause(_run(df, c, periods="2024-02"), "row_rule")
        assert clause.observed["violating_rows"] == 1
        assert clause.observed["total_rows"] == 2
        assert clause.status == ClauseStatus.PASS


# ─── the result format ──────────────────────────────────────────────────────

def _mixed_result() -> ValidationResult:
    df = pd.DataFrame({"id": [1, 2, 3], "c": ["MYR", "XYZ", "MYR"], "a": [1.0, -1.0, 2.0]})
    c = _contract(
        schema={"columns": [{"name": "c", "type": "string", "allowed_values": ["MYR"], "max_violations": 1}]},
        quality=[{"column": "a", "min_value": 0, "on_fail": "warn"}],
        business_rules=[{"name": "b", "expression": "a > 0", "max_violation_percentage": 10, "key": ["id"]}],
        row_rules=[{"name": "r", "expect": "a > 0", "on_fail": "warn", "max_violations": 0, "key": ["id"]}],
    )
    return _run(df, c)


class TestResultFormat:
    def test_payload_validates_and_counts_warnings(self):
        result = _mixed_result()
        data = result.to_dict()
        jsonschema.validate(data, load_result_schema())
        assert data["schema_version"] == "1.1"
        assert data["clause_counts"]["WARN"] == 2
        assert data["overall_status"] == "BREACH"   # the business rule's 1 in 3 is over 10%
        assert ValidationResult.from_dict(data).to_dict() == data

    def test_redacted_payload_validates(self):
        jsonschema.validate(redact_result(_mixed_result()).to_dict(), load_result_schema())

    def test_a_1_0_payload_without_a_warn_count_still_validates(self):
        data = _mixed_result().to_dict()
        data["schema_version"] = "1.0"
        data["clause_counts"].pop("WARN")
        data["clause_results"] = [c for c in data["clause_results"] if c["status"] != "WARN"]
        jsonschema.validate(data, result_json_schema())

    def test_a_limit_clause_must_report_its_counts(self):
        data = _mixed_result().to_dict()
        clause = next(c for c in data["clause_results"] if c["clause_type"] == "schema.allowed_values")
        del clause["observed"]["total_rows"]
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(data, result_json_schema())

    def test_warn_status_is_in_the_schema(self):
        schema = result_json_schema()
        assert "WARN" in schema["$defs"]["clause"]["properties"]["status"]["enum"]
        assert "WARN" in schema["properties"]["clause_counts"]["properties"]
        assert "WARN" not in schema["properties"]["clause_counts"]["required"]


class TestRedaction:
    def test_warn_is_masked_like_fail(self):
        df = pd.DataFrame({"a": [-250.0]})
        c = _contract(quality=[{"column": "a", "min_value": 0, "on_fail": "warn"}])
        clause = redact_result(_run(df, c)).clause_results[0]
        assert clause.status == ClauseStatus.WARN
        assert clause.observed == REDACTED
        assert "-250" not in clause.message
        assert clause.message == 'quality.min_value on "a" failed (on_fail: warn): expected min=0.0 ' \
                                 "(observed values redacted)"

    def test_a_passing_limit_clause_keeps_its_counts(self):
        df = pd.DataFrame({"a": [-250.0, 1.0]})
        c = _contract(quality=[{"column": "a", "min_value": 0, "max_violations": 1}])
        clause = redact_result(_run(df, c)).clause_results[0]
        assert clause.status == ClauseStatus.PASS
        assert clause.observed == {"min": REDACTED, "violating_rows": 1, "total_rows": 2, "percentage": 50.0}


# ─── gating, CLI, trace ─────────────────────────────────────────────────────

class TestGating:
    def test_warnings_never_raise_and_are_logged(self, caplog):
        calls: list[Any] = []
        c = _contract(on_breach="fail", on_error="fail", volume={"min_rows": 5, "on_fail": "warn"})
        validator = DataContractValidator(contract=c, on_breach_callback=lambda *a: calls.append(a))
        with caplog.at_level(logging.WARNING, logger="akad"):
            result = validator.validate_dataframe(pd.DataFrame({"a": [1]}))
        assert result.overall_status == OverallStatus.COMPLIANT
        assert calls == []
        assert any(
            "1 check(s) failed with on_fail: warn (not a breach): volume.min_rows" in r.getMessage()
            for r in caplog.records
        )

    def test_a_failure_beside_a_warning_still_raises(self):
        from akad.sdk import DataContractBreachError

        c = _contract(on_breach="fail", volume={"min_rows": 5, "on_fail": "warn"},
                      quality=[{"column": "a", "min_value": 10}])
        with pytest.raises(DataContractBreachError, match=r"1 clause\(s\) failed: quality.min_value\(a\)\."):
            DataContractValidator(contract=c).validate_dataframe(pd.DataFrame({"a": [1]}))


runner = CliRunner()


def _cli_contract(tmp_path, location: str, quality: list[dict]) -> str:
    raw = _raw(quality=quality)
    raw["dataset"]["location"] = location
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return str(path)


class TestCli:
    def test_warnings_print_and_exit_zero(self, tmp_path, tmp_parquet):
        path = _cli_contract(tmp_path, tmp_parquet.as_posix(),
                             [{"column": "amount", "min_value": 10**9, "on_fail": "warn"}])
        result = runner.invoke(app, ["validate", "--contract", path])
        assert result.exit_code == 0, result.output
        assert "COMPLIANT (1 warning(s))" in result.output
        assert "Warnings (on_fail: warn, not a breach):" in result.output
        assert "[quality.min_value] [amount]" in result.output
        assert "Failed clauses" not in result.output
        # The SDK's warning log record is not printed a second time.
        assert "check(s) failed with on_fail: warn" not in result.output

    def test_json_reports_warn(self, tmp_path, tmp_parquet):
        path = _cli_contract(tmp_path, tmp_parquet.as_posix(),
                             [{"column": "amount", "min_value": 10**9, "on_fail": "warn"}])
        result = runner.invoke(app, ["validate", "--contract", path, "-o", "json"])
        assert result.exit_code == 0
        payload = json.loads(result.output)
        assert payload["overall_status"] == "COMPLIANT"
        assert payload["clause_counts"]["WARN"] == 1
        assert [c["status"] for c in payload["clause_results"] if c["clause_type"] == "quality.min_value"] == ["WARN"]

    def test_a_failure_beside_a_warning_exits_one(self, tmp_path, tmp_parquet):
        path = _cli_contract(tmp_path, tmp_parquet.as_posix(), [
            {"column": "amount", "min_value": 10**9, "on_fail": "warn"},
            {"column": "amount", "max_value": -1},
        ])
        result = runner.invoke(app, ["validate", "--contract", path])
        assert result.exit_code == 1
        assert "Failed clauses:" in result.output
        assert "Warnings (on_fail: warn, not a breach):" in result.output


def test_trace_has_on_fail():
    c = _contract(business_rules=[{"name": "b", "expression": "a > 0", "on_fail": "warn"}],
                  row_rules=[{"name": "r", "expect": "a > 0"}])
    assert {r["rule"]: r["on_fail"] for r in trace_rows(c)} == {"b": "warn", "r": "fail"}


# ─── the differ ─────────────────────────────────────────────────────────────

def _diff(old: dict[str, Any], new: dict[str, Any]) -> dict[str, tuple[DiffSeverity, str]]:
    return {e.path: (e.severity, e.message) for e in diff_contracts(_contract(**old), _contract(**new))}


class TestDiffer:
    @pytest.mark.parametrize(("old", "new", "path"), [
        ({"volume": {"min_rows": 1}}, {"volume": {"min_rows": 1, "on_fail": "warn"}}, "volume.on_fail"),
        ({"freshness": {"max_age_hours": 1}}, {"freshness": {"max_age_hours": 1, "on_fail": "warn"}},
         "freshness.on_fail"),
        ({"quality": [{"column": "a", "min_value": 0}]},
         {"quality": [{"column": "a", "min_value": 0, "on_fail": "warn"}]}, "quality.a.on_fail"),
        ({"schema": {"columns": [{"name": "a", "type": "string"}]}},
         {"schema": {"on_fail": "warn", "columns": [{"name": "a", "type": "string"}]}}, "schema.on_fail"),
        ({"schema": {"columns": [{"name": "a", "type": "string"}]}},
         {"schema": {"columns": [{"name": "a", "type": "string", "on_fail": "warn"}]}},
         "schema.columns.a.on_fail"),
    ])
    def test_fail_to_warn_is_breaking(self, old, new, path):
        entries = _diff(old, new)
        assert entries[path][0] == DiffSeverity.BREAKING
        assert "a failure no longer breaches the contract" in entries[path][1]
        assert _diff(new, old)[path][0] == DiffSeverity.NON_BREAKING

    def test_column_on_fail_is_judged_in_effect(self):
        old = {"schema": {"on_fail": "warn", "columns": [{"name": "a", "type": "string"}]}}
        new = {"schema": {"on_fail": "warn", "columns": [{"name": "a", "type": "string", "on_fail": "warn"}]}}
        severity, message = _diff(old, new)["schema.columns.a.on_fail"]
        assert severity == DiffSeverity.NON_BREAKING
        assert "in effect: 'warn' -> 'warn'" in message

    def test_rule_on_fail(self):
        old = {"business_rules": [{"name": "b", "expression": "a > 0"}],
               "row_rules": [{"name": "r", "expect": "a > 0"}]}
        new = {"business_rules": [{"name": "b", "expression": "a > 0", "on_fail": "warn"}],
               "row_rules": [{"name": "r", "expect": "a > 0", "on_fail": "warn"}]}
        entries = _diff(old, new)
        assert entries["business_rules.b"] == (DiffSeverity.BREAKING, "enforcement changed: on_fail")
        assert entries["row_rules.r"] == (DiffSeverity.BREAKING, "definition changed: on_fail")
        back = _diff(new, old)
        assert back["business_rules.b"] == (DiffSeverity.NON_BREAKING, "on_fail changed from 'warn' to 'fail'")
        assert back["row_rules.r"][0] == DiffSeverity.NON_BREAKING

    @pytest.mark.parametrize(("old_limit", "new_limit", "severity"), [
        (None, {"max_violations": 5}, DiffSeverity.BREAKING),
        (None, {"max_violations": 0}, DiffSeverity.NON_BREAKING),
        ({"max_violations": 5}, {"max_violations": 6}, DiffSeverity.BREAKING),
        ({"max_violations": 5}, {"max_violations": 4}, DiffSeverity.NON_BREAKING),
        ({"max_violations": 5}, None, DiffSeverity.NON_BREAKING),
        (None, {"max_violation_percentage": 0.5}, DiffSeverity.BREAKING),
        ({"max_violations": 5}, {"max_violation_percentage": 0.5}, DiffSeverity.BREAKING),
    ])
    def test_limits(self, old_limit, new_limit, severity):
        def section(limit):
            return {"quality": [{"column": "a", "min_value": 0, **(limit or {})}]}
        entries = diff_contracts(_contract(**section(old_limit)), _contract(**section(new_limit)))
        assert entries
        worst = DiffSeverity.BREAKING if any(e.severity == DiffSeverity.BREAKING for e in entries) \
            else DiffSeverity.NON_BREAKING
        assert worst == severity, entries

    def test_limit_messages(self):
        old = {"schema": {"columns": [{"name": "c", "type": "string", "allowed_values": ["x"]}]}}
        new = {"schema": {"columns": [{"name": "c", "type": "string", "allowed_values": ["x"],
                                       "max_violation_percentage": 0.5}]}}
        assert _diff(old, new)["schema.columns.c.max_violation_percentage"] == (
            DiffSeverity.BREAKING, "now tolerates up to 0.5% violating rows",
        )

    def test_row_rule_limit(self):
        old = {"row_rules": [{"name": "r", "expect": "a > 0", "max_violations": 2}]}
        new = {"row_rules": [{"name": "r", "expect": "a > 0", "max_violations": 3}]}
        assert _diff(old, new)["row_rules.r"] == (DiffSeverity.BREAKING, "definition changed: max_violations")
        assert _diff(new, old)["row_rules.r"] == (DiffSeverity.NON_BREAKING, "changed: max_violations")


def test_report_shows_warn():
    from akad.report import to_html, to_junit_xml

    c = _contract(business_rules=[{"name": "b", "expression": "a > 0", "on_fail": "warn"}])
    result = _run(pd.DataFrame({"a": [-1]}), c)
    page = to_html(result, c)
    assert '<span class="status s-warn">WARN</span>' in page
    assert "hard, on_fail warn" in page
    junit = to_junit_xml(result)
    assert 'failures="0"' in junit and "Status WARN" in junit
