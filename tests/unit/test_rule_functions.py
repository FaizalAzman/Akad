"""Functions added to the rule expression language in release 2.2:
``min``, ``max``, ``round`` and ``add_months``, and the rule that a tolerance
applies to comparisons of numbers only.

As in test_rule_expressions, the compiled SQL is executed in DuckDB.
"""
from __future__ import annotations

import datetime as dt

import pytest

from akad.rules.expr import ExpressionError, Scope, Tolerance, check_expression, to_sql, violated
from tests.unit.test_rule_expressions import COLUMNS, ONE_TABLE, ev, run

# the same table, with the types of its non-numeric columns known
TYPED = Scope(
    tables={"t": ("t", COLUMNS)}, default="t",
    non_numeric={"t": frozenset({"name", "account", "flag", "d1", "d2", "period"})},
)


class TestMinMax:
    def test_min_and_max_of_two(self):
        assert ev("min(a, b)", a="3", b="7") == 3
        assert ev("max(a, b)", a="3", b="7") == 7

    def test_more_than_two_arguments(self):
        assert ev("min(a, b, x)", a="3", b="7", x="1") == 1
        assert ev("max(a, b, x, 10)", a="3", b="7", x="1") == 10

    def test_with_a_literal(self):
        assert ev("max(0, a - b)", a="3", b="7") == 0
        assert ev("max(0, a - b)", a="9", b="7") == 2

    @pytest.mark.parametrize("text", ["min(a, b)", "max(a, b)", "min(b, a)", "max(a, b, 1)"])
    def test_null_argument_gives_null(self, text):
        assert ev(text, a="1") is None

    def test_null_in_an_assertion_is_a_violation(self):
        failed = violated("min(a, b) >= 0", ONE_TABLE)
        assert run(failed, a="1") is True
        assert run(failed, a="1", b="2") is False

    def test_coalesce_gives_a_default(self):
        assert ev("min(a, coalesce(b, 100))", a="5") == 5

    def test_dates(self):
        assert ev("max(d1, d2)", d1="DATE '2024-01-10'", d2="DATE '2024-03-01'") == dt.date(2024, 3, 1)
        assert ev("min(d1, d2)", d1="DATE '2024-01-10'", d2="DATE '2024-03-01'") == dt.date(2024, 1, 10)

    def test_overlap_of_two_date_ranges(self):
        # days of [d1, d2] inside June 2024: the pattern min/max were added for
        text = "max(0, days_between(max(d1, period), min(d2, period_end(period))) + 1)"
        june = "DATE '2024-06-01'"
        assert ev(text, d1="DATE '2024-05-20'", d2="DATE '2024-06-10'", period=june) == 10
        assert ev(text, d1="DATE '2024-06-25'", d2="DATE '2024-07-31'", period=june) == 6
        assert ev(text, d1="DATE '2024-07-02'", d2="DATE '2024-07-31'", period=june) == 0

    @pytest.mark.parametrize("text", ["min(a)", "max(a)", "min()", "max(a, b=1)"])
    def test_needs_two_arguments(self, text):
        with pytest.raises(ExpressionError):
            check_expression(text)


class TestRound:
    def test_rounds_to_places(self):
        assert float(ev("round(a, 2)", a="CAST(10.006 AS DECIMAL(10,3))")) == 10.01
        assert float(ev("round(a, 2)", a="CAST(10.004 AS DECIMAL(10,3))")) == 10.0
        assert float(ev("round(a, 0)", a="CAST(2.4 AS DECIMAL(10,1))")) == 2.0

    def test_half_goes_away_from_zero(self):
        assert float(ev("round(a, 0)", a="CAST(2.5 AS DECIMAL(10,1))")) == 3.0
        assert float(ev("round(a, 0)", a="CAST(-2.5 AS DECIMAL(10,1))")) == -3.0

    def test_usable_in_a_guard_comparison(self):
        # "paid less than due, to the cent": 99.996 rounds up to 100.00
        text = "round(a, 2) < round(b, 2)"
        assert ev(text, a="CAST(99.996 AS DECIMAL(10,3))", b="CAST(100 AS DECIMAL(10,3))") is False
        assert ev(text, a="CAST(99.994 AS DECIMAL(10,3))", b="CAST(100 AS DECIMAL(10,3))") is True

    def test_null_stays_null(self):
        assert ev("round(a, 2)") is None

    @pytest.mark.parametrize("text", ["round(a)", "round(a, b)", "round(a, 2.5)", "round(a, -1)", "round(a, 11)", "round(a, True)"])
    def test_places_must_be_a_whole_number_literal(self, text):
        with pytest.raises(ExpressionError):
            check_expression(text)


class TestAddMonths:
    def test_adds_whole_months(self):
        assert ev("add_months(d1, 6)", d1="DATE '2024-01-15'") == dt.datetime(2024, 7, 15)
        assert ev("add_months(d1, 12)", d1="DATE '2024-02-29'") == dt.datetime(2025, 2, 28)

    def test_day_is_clamped_to_the_month_end(self):
        assert ev("add_months(d1, 1)", d1="DATE '2024-01-31'") == dt.datetime(2024, 2, 29)
        assert ev("add_months(d1, 1)", d1="DATE '2023-01-31'") == dt.datetime(2023, 2, 28)

    def test_negative_months(self):
        assert ev("add_months(d1, -1)", d1="DATE '2024-03-31'") == dt.datetime(2024, 2, 29)

    def test_months_from_a_column(self):
        assert ev("add_months(d1, a)", d1="DATE '2024-01-15'", a="3") == dt.datetime(2024, 4, 15)

    def test_compares_with_a_date(self):
        text = "d2 >= add_months(d1, 6)"
        assert ev(text, d1="DATE '2024-01-15'", d2="DATE '2024-07-15'") is True
        assert ev(text, d1="DATE '2024-01-15'", d2="DATE '2024-07-14'") is False

    def test_null_stays_null(self):
        assert ev("add_months(d1, 6)") is None


class TestToleranceOnNumbersOnly:
    """A tolerance used to round every comparison, and ROUND of text is an
    error in SQL. Comparisons that are known not to be numeric are now
    compiled as written."""

    ROUND2 = Tolerance(abs=0.0, round=2)
    SLACK = Tolerance(abs=0.01)

    def test_string_literal_is_not_rounded(self):
        sql = to_sql("name != 'x' or a >= b", ONE_TABLE, self.ROUND2)
        assert run(sql, name="'y'", a="1", b="2") is True
        assert run(sql, name="'x'", a="1.004", b="1.0") is True
        assert run(sql, name="'x'", a="1.0", b="1.006") is False

    def test_boolean_literal_is_not_rounded(self):
        sql = to_sql("flag == True and a == b", ONE_TABLE, self.ROUND2)
        assert run(sql, flag="TRUE", a="1.001", b="1.004") is True

    def test_comparison_of_two_truth_values(self):
        sql = to_sql("flag == (stage == 3)", ONE_TABLE, self.ROUND2)
        assert run(sql, flag="TRUE", stage="3") is True
        assert run(sql, flag="TRUE", stage="2") is False

    def test_typed_text_columns(self):
        sql = to_sql("name == account and a == b", TYPED, self.ROUND2)
        assert run(sql, name="'k'", account="'k'", a="1.001", b="1.004") is True
        assert run(sql, name="'k'", account="'j'", a="1.0", b="1.0") is False

    def test_typed_date_columns_with_slack(self):
        sql = to_sql("d1 <= d2 and a <= b", TYPED, self.SLACK)
        assert run(sql, d1="DATE '2024-01-01'", d2="DATE '2024-01-02'", a="1.005", b="1.0") is True
        assert run(sql, d1="DATE '2024-01-03'", d2="DATE '2024-01-02'", a="1.0", b="1.0") is False

    def test_date_functions_are_not_rounded(self):
        sql = to_sql("period_end(d1) >= d2 and add_months(d1, 1) > d1", TYPED, self.ROUND2)
        assert run(sql, d1="DATE '2024-01-10'", d2="DATE '2024-01-31'") is True

    def test_isnull_result_is_not_rounded(self):
        sql = to_sql("isnull(a) == flag", TYPED, self.ROUND2)
        assert run(sql, flag="TRUE") is True

    def test_numbers_are_still_rounded(self):
        sql = to_sql("a == b", TYPED, self.ROUND2)
        assert run(sql, a="1.001", b="1.004") is True
        assert run(sql, a="1.001", b="1.006") is False

    def test_min_max_of_numbers_are_still_rounded(self):
        sql = to_sql("max(a, b) == x", TYPED, self.ROUND2)
        assert run(sql, a="1.001", b="0.5", x="1.004") is True

    def test_unknown_types_count_as_numbers(self):
        # without type knowledge the old behaviour stays: both sides are rounded
        sql = to_sql("a == b", ONE_TABLE, self.ROUND2)
        assert "ROUND" in sql

    def test_a_measure_name_is_a_number(self):
        scope = Scope(names={"total": "g.total", ("s", "ecl"): "s.ecl"}, non_numeric={"s": frozenset({"ecl"})})
        assert "ROUND" in to_sql("total == s.ecl", scope, self.ROUND2)
