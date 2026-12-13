"""Issue #86: a business rule's ``tolerance`` was accepted but ignored.

business_rules now apply ``tolerance`` (``abs`` and ``round``) with the
semantics the SQL compiler gives row_rules (``_Compiler._with_tolerance``).
The random equivalence test is in ``test_issue_44_business_rules.py``.
"""
from __future__ import annotations

import datetime as dt
import random
from typing import Any

import numpy as np
import pandas as pd
import pytest

from akad import engine
from akad.models.contract import DataContract
from akad.models.result import ClauseStatus
from akad.rules.business_expr import BusinessExpressionEvaluator, round_doubles
from akad.rules.expr import Tolerance
from akad.validators.business_rule_validator import BusinessRuleValidator


def _contract(**sections: Any) -> DataContract:
    return DataContract.model_validate({
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "unused"},
        **sections,
    })


def _satisfied(df: pd.DataFrame, expression: str, abs_: float = 0.0, round_: int | None = None) -> list[bool]:
    return BusinessExpressionEvaluator(df).satisfied(expression, Tolerance(abs_, round_)).tolist()


def test_reproducer_tolerance_from_the_issue_is_applied():
    df = pd.DataFrame({
        "id": [1, 2, 3],
        "principal": [100.0, 100.0, 100.0],
        "interest": [5.0, 5.0, 5.0],
        "balance": [105.0, 105.004, 105.02],
    })
    c = _contract(business_rules=[{
        "name": "balance_matches",
        "expression": "abs(principal + interest - balance) == 0",
        "tolerance": {"abs": 0.01},
        "key": ["id"],
    }])
    result = BusinessRuleValidator().validate(df, c, None)[0]
    assert result.status is ClauseStatus.FAIL
    assert result.observed == {"violating_rows": 1}
    assert result.violating_keys == [{"id": 3}]


def test_without_tolerance_the_comparison_stays_exact():
    df = pd.DataFrame({"a": [1.0, 1.004]})
    assert BusinessExpressionEvaluator(df).satisfied("a == 1").tolist() == [True, False]


# a = 1.0 against b = [0.98, 0.995, 1.0, 1.005, 1.02] with abs 0.01
SLACK_CASES = {
    "a == b": [False, True, True, True, False],
    "a != b": [True, False, False, False, True],
    "a <= b": [False, True, True, True, True],    # a <= b + 0.01
    "a >= b": [True, True, True, True, False],    # a >= b - 0.01
    "a < b":  [False, False, False, True, True],  # no slack for < and >
    "a > b":  [True, True, False, False, False],
}


@pytest.mark.parametrize(("expression", "expected"), list(SLACK_CASES.items()))
def test_abs_widens_each_operator_as_the_sql_compiler_does(expression, expected):
    df = pd.DataFrame({"a": [1.0] * 5, "b": [0.98, 0.995, 1.0, 1.005, 1.02]})
    assert _satisfied(df, expression, abs_=0.01) == expected


def test_abs_applies_to_every_comparison_of_a_chain():
    df = pd.DataFrame({"r": [-0.005, 0.5, 1.004, 1.02]})
    assert _satisfied(df, "0 <= r <= 1", abs_=0.01) == [True, True, True, False]


def test_round_rounds_both_sides_first():
    df = pd.DataFrame({"a": [1.004, 1.006, 2.5], "b": [1.0, 1.0, 3.0]})
    assert _satisfied(df, "a == b", round_=2) == [True, False, False]
    assert _satisfied(df, "a == b", round_=0) == [True, True, True]   # 2.5 rounds away from zero
    assert _satisfied(df, "a < b", round_=2) == [False, False, True]


def test_round_and_abs_combine():
    df = pd.DataFrame({"a": [1.249, 1.251], "b": [1.0, 1.0]})
    # rounded to 1.2 and 1.3 first, then within 0.2 of 1.0 or not
    assert _satisfied(df, "a == b", abs_=0.2, round_=1) == [True, False]
    assert _satisfied(df, "a == b", abs_=0.2) == [False, False]


def test_round_is_half_away_from_zero_on_the_stored_value():
    # 0.125 is stored exactly, so it is a true midpoint; 2.675 is stored just below
    df = pd.DataFrame({"v": [0.125, -0.125, 2.675, 1.005]})
    assert _satisfied(df, "v == 0.13", round_=2) == [True, False, False, False]
    assert _satisfied(df, "v == -0.13", round_=2) == [False, True, False, False]
    assert _satisfied(df, "v == 2.67", round_=2) == [False, False, True, False]
    assert _satisfied(df, "v == 1", round_=2) == [False, False, False, True]


def test_a_decimal_literal_is_rounded_as_written():
    # DuckDB reads 1.005 as an exact decimal, which rounds to 1.01
    df = pd.DataFrame({"v": [1.01, 1.0]})
    assert _satisfied(df, "v == 1.005", round_=2) == [True, False]
    assert _satisfied(df, "1.005 == 1.01", round_=2) == [True, True]


def test_whole_number_columns_are_not_rounded():
    df = pd.DataFrame({"n": pd.Series([2**60 + 1, 7], dtype="int64"), "m": pd.Series([2**60 + 1, 7], dtype="Int64")})
    assert _satisfied(df, "n == m", round_=2) == [True, True]
    assert _satisfied(df, "n == 7", round_=0) == [False, True]


def test_arrow_decimal_columns_round_half_away_from_zero():
    pa = pytest.importorskip("pyarrow")
    from decimal import Decimal

    df = pd.DataFrame({"d": pd.Series([Decimal("1.005"), Decimal("2.675")], dtype=pd.ArrowDtype(pa.decimal128(10, 3)))})
    assert _satisfied(df, "d == 1.01", round_=2) == [True, False]
    assert _satisfied(df, "d == 2.68", round_=2) == [False, True]


def test_non_numeric_comparisons_are_left_alone():
    df = pd.DataFrame({
        "s": ["A", "B", None],
        "f": pd.Series([True, False, None], dtype="boolean"),
        "start": pd.to_datetime(["2024-01-01", "2024-01-03", "2024-01-05"]),
        "end": pd.to_datetime(["2024-01-02", "2024-01-02", "2024-01-05"]),
        "x": [1.0, 2.0, 3.0],
    })
    for tolerance in ({"abs_": 5.0}, {"round_": 0}, {"abs_": 5.0, "round_": 0}):
        assert _satisfied(df, "s == 'A'", **tolerance) == [True, False, False]
        assert _satisfied(df, "s != 'A'", **tolerance) == [False, True, False]
        assert _satisfied(df, "col('s') <= 'A'", **tolerance) == [True, False, False]
        assert _satisfied(df, "f == True", **tolerance) == [True, False, False]
        assert _satisfied(df, "(x > 1) == f", **tolerance) == [False, False, False]
        assert _satisfied(df, "end >= start", **tolerance) == [True, False, True]
        assert _satisfied(df, "x in (1, 2)", **tolerance) == [True, True, False]


def test_null_handling_does_not_change():
    df = pd.DataFrame({"x": [1.004, np.nan, 5.0], "y": pd.Series([1, None, 5], dtype="Int64")})
    assert _satisfied(df, "x == 1", abs_=0.01) == [True, False, False]
    assert _satisfied(df, "x != 1", abs_=0.01) == [False, False, True]
    assert _satisfied(df, "x == y", abs_=0.01, round_=2) == [True, False, True]
    assert _satisfied(df, "isnull(x) or x <= 1", abs_=0.01) == [True, True, False]
    assert _satisfied(df, "coalesce(x, 1.005) == 1", abs_=0.01) == [True, True, False]


def test_tolerance_of_one_rule_does_not_leak_into_the_next():
    df = pd.DataFrame({"x": [1.004]})
    evaluator = BusinessExpressionEvaluator(df)
    assert evaluator.satisfied("x == 1", Tolerance(0.01)).tolist() == [True]
    assert evaluator.satisfied("x == 1").tolist() == [False]


def test_round_doubles_matches_duckdb():
    duckdb = pytest.importorskip("duckdb")
    if int(duckdb.__version__.split(".")[0]) < 2:
        pytest.skip("DuckDB before 2.0 rounds a double from its product with 10**n")
    rng = random.Random(86)  # noqa: S311 - test data
    values = [round(rng.uniform(-50, 50), rng.randint(0, 6)) for _ in range(5000)]
    values += [k / 1000 for k in range(-3000, 3000)] + [k / 8 for k in range(-80, 80)]
    values += [rng.uniform(-1e6, 1e6) for _ in range(2000)] + [0.0, -0.0, 0.49999999999999994, 1e300, -1e300]
    frame = pd.DataFrame({"v": values})
    con = duckdb.connect()
    con.register("frame", frame)
    array = np.asarray(values)
    for places in range(11):
        expected = np.asarray([r[0] for r in con.execute("SELECT ROUND(v, ?) FROM frame", [places]).fetchall()])
        assert np.array_equal(round_doubles(array, places), expected), places


def test_row_rules_leave_col_comparisons_of_text_alone():
    """A col('text column') side is text, as a bare name is: the SQL compiler
    no longer subtracts text when a tolerance is set."""
    pytest.importorskip("duckdb")
    df = pd.DataFrame({"id": [1, 2], "a b": ["X", "Y"], "c": ["X", "Z"]})
    c = _contract(
        row_rules=[{"name": "r", "expect": "col('a b') == col('c')", "tolerance": {"abs": 0.5, "round": 1}, "key": ["id"]}],
        business_rules=[{"name": "b", "expression": "col('a b') == col('c')", "tolerance": {"abs": 0.5, "round": 1},
                         "key": ["id"]}],
    )
    by_name = {r.clause_target: r for r in engine.validate_dataframe(df, c).clause_results}
    assert by_name["r"].status is ClauseStatus.FAIL, by_name["r"].message
    assert by_name["r"].violating_keys == by_name["b"].violating_keys == [{"id": 2}]


def test_date_objects_are_left_alone():
    df = pd.DataFrame({"d": [dt.date(2024, 1, 1), None]})
    assert _satisfied(df, "d == d", abs_=1.0, round_=0) == [True, False]
