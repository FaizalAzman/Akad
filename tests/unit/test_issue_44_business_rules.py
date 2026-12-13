"""Issue #44: business_rules NULL semantics, override flags, empty frames,
memory limits and load-time checks.

business_rules run on pandas (no DuckDB needed) but must give the result
``row_rules`` give for the same expression: SQL three-valued logic, with a
NULL assertion counted as a violation, for every dtype.
"""
from __future__ import annotations

import random
import subprocess
import sys
from typing import Any

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from akad import engine
from akad.cli import app
from akad.models.contract import DataContract
from akad.models.result import ClauseStatus
from akad.rules.business_expr import BusinessExpressionEvaluator, referenced_columns
from akad.rules.expr import MAX_EXPRESSION_LENGTH, ExpressionError
from akad.validators.business_rule_validator import BusinessRuleValidator
from tests.conftest import make_contract

PANDAS_3 = int(pd.__version__.split(".")[0]) >= 3


def _contract(**sections: Any) -> DataContract:
    return DataContract.model_validate({
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "unused"},
        **sections,
    })


def _satisfied(df: pd.DataFrame, expression: str) -> list[bool]:
    return BusinessExpressionEvaluator(df).satisfied(expression).tolist()


# ─── 1. one NULL semantics for every dtype ───────────────────────────────────

def _arrow(type_name: str) -> Any:
    pa = pytest.importorskip("pyarrow")
    return pd.ArrowDtype(getattr(pa, type_name)())


# x = [5, NULL, 7] in each numeric dtype
NUMERIC = {
    "float64 NaN":      lambda: pd.Series([5.0, np.nan, 7.0]),
    "Float64":          lambda: pd.Series([5.0, None, 7.0], dtype="Float64"),
    "Int64":            lambda: pd.Series([5, None, 7], dtype="Int64"),
    "object None":      lambda: pd.Series([5, None, 7], dtype=object),
    "Arrow int64":      lambda: pd.Series([5, None, 7], dtype=_arrow("int64")),
    "Arrow double":     lambda: pd.Series([5.0, None, 7.0], dtype=_arrow("float64")),
}

# expression -> satisfied per row (row 2 is NULL)
NUMERIC_CASES = {
    "x != 5":                         [False, False, True],
    "not (x == 5)":                   [False, False, True],
    "~(x == 5)":                      [False, False, True],
    "x not in (5,)":                  [False, False, True],
    "x in (5, 7)":                    [True, False, True],
    "x > 1":                          [True, False, True],
    "1 < x <= 6":                     [True, False, False],
    "x + 1 > 0":                      [True, False, True],
    "-x < 0":                         [True, False, True],
    "abs(x) > 0":                     [True, False, True],
    "x.notnull()":                    [True, False, True],
    "isnull(x) or x != 5":            [False, True, True],
    "x.isna() | (x > 6)":             [False, True, True],
    "coalesce(x, 5) == 5":            [True, True, False],
    # Kleene logic: NULL or TRUE is TRUE, NULL and FALSE is FALSE
    "x == 5 or True":                 [True, True, True],
    "not (x == 5 and False)":         [True, True, True],
    "x == 5 or x != 5":               [True, False, True],
    "not (x == 5 or x != 5)":         [False, False, False],
    "(x == 5) & True":                [True, False, False],
}


@pytest.mark.parametrize("dtype", list(NUMERIC))
@pytest.mark.parametrize(("expression", "expected"), list(NUMERIC_CASES.items()))
def test_numeric_null_semantics_do_not_depend_on_dtype(dtype, expression, expected):
    df = pd.DataFrame({"x": NUMERIC[dtype]()})
    assert _satisfied(df, expression) == expected


TEXT = {
    "object None":   lambda: pd.Series(["A", None, "B"], dtype=object),
    "string":        lambda: pd.Series(["A", None, "B"], dtype="string"),
    "str":           lambda: pd.Series(["A", None, "B"], dtype="str"),
    "Arrow string":  lambda: pd.Series(["A", None, "B"], dtype=_arrow("string")),
}

TEXT_CASES = {
    "s != 'A'":                  [False, False, True],
    "not (s == 'A')":            [False, False, True],
    "s not in ['A']":            [False, False, True],
    "s in ('A', 'B')":           [True, False, True],
    "s > 'A'":                   [False, False, True],
    "s.isnull() or s == 'B'":    [False, True, True],
    "coalesce(s, 'A') == 'A'":   [True, True, False],
}


@pytest.mark.parametrize("dtype", list(TEXT))
@pytest.mark.parametrize(("expression", "expected"), list(TEXT_CASES.items()))
def test_text_null_semantics_do_not_depend_on_dtype(dtype, expression, expected):
    if dtype == "str" and not PANDAS_3:
        pytest.skip("the str dtype is new in pandas 3")
    df = pd.DataFrame({"s": TEXT[dtype]()})
    assert _satisfied(df, expression) == expected


FLAGS = {
    "object None":   lambda: pd.Series([True, None, False], dtype=object),
    "boolean":       lambda: pd.Series([True, None, False], dtype="boolean"),
    "Arrow bool":    lambda: pd.Series([True, None, False], dtype=_arrow("bool_")),
}

FLAG_CASES = {
    "f":                   [True, False, False],
    "not f":               [False, False, True],
    "f == True":           [True, False, False],
    "f or True":           [True, True, True],
    "isnull(f) or f":      [True, True, False],
}


@pytest.mark.parametrize("dtype", list(FLAGS))
@pytest.mark.parametrize(("expression", "expected"), list(FLAG_CASES.items()))
def test_boolean_null_semantics_do_not_depend_on_dtype(dtype, expression, expected):
    df = pd.DataFrame({"f": FLAGS[dtype]()})
    assert _satisfied(df, expression) == expected


def test_nan_produced_by_arithmetic_is_null():
    df = pd.DataFrame({"a": [0.0, 1.0], "b": [0.0, 1.0]})
    assert _satisfied(df, "a / b == a / b") == [False, True]
    assert _satisfied(df, "isnull(a / b)") == [True, False]


def test_a_non_default_index_is_handled():
    df = pd.DataFrame({"x": [5.0, np.nan, 7.0]}, index=[10, 3, 7])
    assert _satisfied(df, "x != 5") == [False, False, True]
    result = BusinessRuleValidator().validate(
        df.assign(id=["a", "b", "c"]),
        make_contract(business_rules=[{"name": "r", "expression": "x != 5", "key": ["id"]}]), None,
    )[0]
    assert result.violating_keys == [{"id": "a"}, {"id": "b"}]


def test_reproducer_r01_business_rules_match_row_rules():
    """r01: with numpy NaN and object None the business rules let the NULL row pass."""
    pytest.importorskip("duckdb")
    df = pd.DataFrame({"id": [1, 2, 3], "x": [5.0, np.nan, 7.0], "s": ["A", None, "B"]})
    pairs = [("x != 5", "x != 5"), ("not (x == 5)", "not (x == 5)"),
             ("s not in ['A']", "s not in ('A',)"), ("s != 'A'", "s != 'A'")]
    c = _contract(
        business_rules=[{"name": f"b{i}", "expression": b, "key": ["id"]} for i, (b, _) in enumerate(pairs)],
        row_rules=[{"name": f"r{i}", "expect": r, "key": ["id"]} for i, (_, r) in enumerate(pairs)],
    )
    for frame in (df, df.astype({"x": "Float64"})):
        result = engine.validate_dataframe(frame, c, max_keys=0)
        by_name = {r.clause_target: r.violating_keys for r in result.clause_results}
        for i in range(len(pairs)):
            assert by_name[f"b{i}"] == by_name[f"r{i}"] == [{"id": 1}, {"id": 2}]


def test_business_rules_run_without_duckdb():
    """The core install has no DuckDB: business rules must not need it."""
    script = """
import sys
sys.modules["duckdb"] = None  # any import of duckdb now fails
import pandas as pd
from akad import engine
from akad.models.contract import DataContract
c = DataContract.model_validate({
    "apiVersion": "datacontract/v1", "kind": "DataContract",
    "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
    "dataset": {"format": "parquet", "location": "x"},
    "business_rules": [{"name": "r", "expression": "x != 5"}],
})
result = engine.validate_dataframe(pd.DataFrame({"x": [5.0, None, 7.0]}), c)
print(result.clause_results[0].status.value, result.clause_results[0].observed)
"""
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script], capture_output=True, text=True, check=True, timeout=120,
    )
    assert out.stdout.strip().splitlines()[-1] == "FAIL {'violating_rows': 2}"


# ─── 1b. business_rules equal row_rules on random data with NULLs ────────────

class _Expressions:
    """Random expressions in the grammar business_rules and row_rules share."""

    # Literals that both paths hold exactly: DuckDB reads 0.125 as a DECIMAL
    # and pandas as a float, which agree only for binary fractions.
    FRACTIONS = ("0.5", "-1.25", "2.125", "0.375", "-0.625")
    # Decimal literals, compared with the float column y only (DuckDB adds a
    # DECIMAL literal to a BIGINT column exactly, pandas in floating point).
    DECIMALS = ("1.005", "2.675", "-0.285", "1.115", "0.01", "-2.5")

    def __init__(self, seed: int, fractional: bool = False) -> None:
        self.rng = random.Random(seed)  # noqa: S311 - test data
        self.fractional = fractional

    def literal(self) -> str:
        if self.fractional and self.rng.random() < 0.5:
            return self.rng.choice(self.FRACTIONS)
        return str(self.rng.randint(-3, 3))

    def number(self, depth: int) -> str:
        r = self.rng.random()
        if depth <= 0 or r < 0.45:
            return self.rng.choice(["x", "y", "x", "y", self.literal()])
        if r < 0.65:
            return f"({self.number(depth - 1)} {self.rng.choice(['+', '-'])} {self.number(depth - 1)})"
        if r < 0.75:
            return f"({self.number(depth - 1)} * 2)"
        if r < 0.9:
            return f"coalesce({self.number(depth - 1)}, {self.number(depth - 1)})"
        return f"(-{self.number(depth - 1)})"

    def condition(self, depth: int) -> str:
        r = self.rng.random()
        op = self.rng.choice(["==", "!=", "<", "<=", ">", ">="])
        if depth <= 0 or r < 0.3:
            return f"{self.number(1)} {op} {self.number(1)}"
        choices = [
            lambda: f"{self.number(1)} < {self.number(1)} <= {self.number(1)}",
            lambda: f"x {self.rng.choice(['in', 'not in'])} ({self.rng.randint(-3, 3)}, {self.rng.randint(-3, 3)})",
            lambda: f"s {self.rng.choice(['==', '!='])} '{self.rng.choice('ABC')}'",
            lambda: f"s {self.rng.choice(['in', 'not in'])} ('A', 'C')",
            lambda: "coalesce(s, 'A') == 'A'",
            lambda: self.rng.choice(["f", "not f", "f == True", "f != False"]),
            lambda: f"{self.rng.choice(['isnull', 'notnull'])}({self.rng.choice(['x', 'y', 's', 'f'])})",
            lambda: f"not ({self.condition(depth - 1)})",
            lambda: f"({self.condition(depth - 1)}) and ({self.condition(depth - 1)})",
            lambda: f"({self.condition(depth - 1)}) or ({self.condition(depth - 1)})",
        ]
        if self.fractional:
            choices += [
                lambda: f"y {op} {self.rng.choice(self.DECIMALS)}",
                lambda: f"{self.rng.choice(self.DECIMALS)} {op} y",
                lambda: f"y {op} {self.number(1)}",
            ]
        return self.rng.choice(choices)()


def _fractional_values() -> list[float]:
    """Values of y for the tolerance test: near rounding midpoints and at
    the slack boundaries. DuckDB before 2.0 rounds a double such as 2.675
    from its product with 100 (giving 2.68, not 2.67); with it, only binary
    fractions are used, which every version rounds alike."""
    duckdb = pytest.importorskip("duckdb")
    if int(duckdb.__version__.split(".")[0]) < 2:
        return [k / 8 for k in range(-24, 25)]
    special = [2.675, 1.005, -0.285, 1.115, 0.125, 2.5, -2.5, 0.01, -0.01, 1.01, 2.345, -1.25, 0.49]
    return special + [k / 1000 for k in range(-3000, 3001, 7)]


def _random_frame(seed: int, rows: int = 120, fractional: bool = False) -> dict[str, list[Any]]:
    rng = random.Random(seed)  # noqa: S311 - test data

    def maybe(value: Any) -> Any:
        return None if rng.random() < 0.25 else value

    y_values = _fractional_values() if fractional else list(range(-3, 4))
    return {
        "id": list(range(rows)),
        "x": [maybe(rng.randint(-3, 3)) for _ in range(rows)],
        "y": [maybe(rng.choice(y_values)) for _ in range(rows)],
        "s": [maybe(rng.choice("ABC")) for _ in range(rows)],
        "f": [maybe(rng.random() < 0.5) for _ in range(rows)],
    }


def _frame(data: dict[str, list[Any]], flavour: str) -> pd.DataFrame:
    if flavour == "numpy":
        return pd.DataFrame({
            "id": data["id"],
            "x": pd.Series(data["x"], dtype="float64"),
            "y": pd.Series(data["y"], dtype="float64"),
            "s": pd.Series(data["s"], dtype=object),
            "f": pd.Series(data["f"], dtype=object),
        })
    if flavour == "nullable":
        return pd.DataFrame({
            "id": data["id"],
            "x": pd.Series(data["x"], dtype="Int64"),
            "y": pd.Series(data["y"], dtype="Float64"),
            "s": pd.Series(data["s"], dtype="string"),
            "f": pd.Series(data["f"], dtype="boolean"),
        })
    if flavour == "str":
        return _frame(data, "numpy").assign(s=pd.Series(data["s"], dtype="str"))
    return pd.DataFrame({
        "id": data["id"],
        "x": pd.Series(data["x"], dtype=_arrow("int64")),
        "y": pd.Series(data["y"], dtype=_arrow("float64")),
        "s": pd.Series(data["s"], dtype=_arrow("string")),
        "f": pd.Series(data["f"], dtype=_arrow("bool_")),
    })


@pytest.mark.parametrize("flavour", ["numpy", "nullable", "str", "arrow"])
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_business_rules_equal_row_rules_on_random_data(flavour, seed):
    pytest.importorskip("duckdb")
    if flavour == "str" and not PANDAS_3:
        pytest.skip("the str dtype is new in pandas 3")
    generator = _Expressions(seed)
    expressions = sorted({generator.condition(3) for _ in range(80)})
    df = _frame(_random_frame(seed), flavour)
    c = _contract(
        business_rules=[{"name": f"b{i}", "expression": e, "key": ["id"]} for i, e in enumerate(expressions)],
        row_rules=[{"name": f"r{i}", "expect": e, "key": ["id"]} for i, e in enumerate(expressions)],
    )
    result = engine.validate_dataframe(df, c, max_keys=0)
    by_name = {r.clause_target: r for r in result.clause_results}
    for i, expression in enumerate(expressions):
        business, row = by_name[f"b{i}"], by_name[f"r{i}"]
        assert business.status is not ClauseStatus.ERROR, (expression, business.message)
        assert row.status is not ClauseStatus.ERROR, (expression, row.message)
        assert (business.violating_keys or []) == (row.violating_keys or []), expression


@pytest.mark.parametrize("flavour", ["numpy", "nullable", "str", "arrow"])
@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_business_rules_equal_row_rules_with_random_tolerances(flavour, seed):
    """Issue #86: a rule's tolerance (abs and round) gives the same rows in
    business_rules (pandas) as in row_rules (the SQL compiler)."""
    pytest.importorskip("duckdb")
    if flavour == "str" and not PANDAS_3:
        pytest.skip("the str dtype is new in pandas 3")
    generator = _Expressions(seed, fractional=True)
    rng = random.Random(seed)  # noqa: S311 - test data
    expressions = sorted({generator.condition(3) for _ in range(120)})
    tolerances = [
        {"abs": rng.choice([0, 0, 0.01, 0.25, 0.5, 1.0, 1.5]), "round": rng.choice([None, None, 0, 1, 2, 3])}
        for _ in expressions
    ]
    df = _frame(_random_frame(seed, rows=200, fractional=True), flavour)
    c = _contract(
        business_rules=[
            {"name": f"b{i}", "expression": e, "key": ["id"], "tolerance": t}
            for i, (e, t) in enumerate(zip(expressions, tolerances, strict=True))
        ],
        row_rules=[
            {"name": f"r{i}", "expect": e, "key": ["id"], "tolerance": t}
            for i, (e, t) in enumerate(zip(expressions, tolerances, strict=True))
        ],
    )
    result = engine.validate_dataframe(df, c, max_keys=0)
    by_name = {r.clause_target: r for r in result.clause_results}
    differs_from_exact = 0
    for i, expression in enumerate(expressions):
        business, row = by_name[f"b{i}"], by_name[f"r{i}"]
        assert business.status is not ClauseStatus.ERROR, (expression, business.message)
        assert row.status is not ClauseStatus.ERROR, (expression, row.message)
        keys = business.violating_keys or []
        assert keys == (row.violating_keys or []), (expression, tolerances[i])
        exact = BusinessRuleValidator().validate(
            df, _contract(business_rules=[{"name": "e", "expression": expression, "key": ["id"]}]), None,
            max_keys=0,
        )[0]
        differs_from_exact += keys != (exact.violating_keys or [])
    # the tolerance changed the outcome of many rules, so the test exercises it
    assert differs_from_exact >= len(expressions) // 10


# ─── 2. override column ──────────────────────────────────────────────────────

def _override_result(flags: pd.Series) -> Any:
    df = pd.DataFrame({"x": [-1] * len(flags), "ovr": flags})
    c = make_contract(business_rules=[
        {"name": "pos", "expression": "x > 0", "severity": "soft", "override_column": "ovr"},
    ])
    return BusinessRuleValidator().validate(df, c, None)[0]


@pytest.mark.parametrize(("flags", "violations"), [
    (pd.Series([True, False, True]), 1),
    (pd.Series([True, None, False], dtype="boolean"), 2),
    (pd.Series([1, 0, 0]), 2),
    (pd.Series([1.0, np.nan, 0.0]), 2),
    (pd.Series(["Y", "n", "yes", "NO", "True", "false", "1", "0", " y "]), 4),
    (pd.Series(["Y", None, "N"], dtype="string"), 2),
    (pd.Series([True, "N", 1, None], dtype=object), 2),
])
def test_override_column_accepts_the_documented_flags(flags, violations):
    result = _override_result(flags)
    assert result.status is (ClauseStatus.PASS if violations == 0 else ClauseStatus.FAIL)
    assert result.observed == {"violating_rows": violations}


def test_reproducer_r11_g_text_n_is_not_an_override():
    """r11 G: 'N' was read as overridden by astype(bool), so the rule passed."""
    result = _override_result(pd.Series(["N"]))
    assert result.status is ClauseStatus.FAIL


@pytest.mark.parametrize("flags", [
    pd.Series(["Y", "SSN-123-45-6789"]),
    pd.Series([1, 2]),
    pd.Series(["yes", "maybe"], dtype="string"),
    pd.Series([True, "SSN-123-45-6789"], dtype=object),
])
def test_unrecognised_override_value_is_an_error_naming_its_position(flags):
    result = _override_result(flags)
    assert result.status is ClauseStatus.ERROR
    assert "row position 1" in result.message
    assert "ovr" in result.message
    assert "SSN" not in result.message and "maybe" not in result.message
    assert "'2'" not in result.message


# ─── 3. empty frame ──────────────────────────────────────────────────────────

def test_reproducer_r11_e_empty_frame_is_skipped_and_caught_by_fail_on_skipped():
    df = pd.DataFrame({"x": pd.Series([], dtype="float64")})
    c = make_contract(business_rules=[{"name": "pos", "expression": "x > 0"}])
    result = engine.validate_dataframe(df, c, fail_on_skipped=True)
    clause = next(r for r in result.clause_results if r.clause_target == "pos")
    assert clause.status is ClauseStatus.SKIPPED
    assert clause.clause_type == "business_rule"
    assert result.overall_status.value == "BREACH"
    assert engine.validate_dataframe(df, c).overall_status.value == "COMPLIANT"


# ─── 4. memory limits ────────────────────────────────────────────────────────

@pytest.mark.parametrize("expression", [
    "('x' * 100000000 == 'y') | (a > 0)",
    "(100000000 * 'x' == 'y') | (a > 0)",
    "('%0100000000d' % 1 == 'y') | (a > 0)",
])
def test_text_repetition_and_formatting_are_refused_at_load(expression):
    with pytest.raises(ValidationError, match=r"text cannot be used with \* or %"):
        make_contract(business_rules=[{"name": "r", "expression": expression}])


@pytest.mark.parametrize("s", [
    pd.Series(["%0100000000d", "x"], dtype=object),
    pd.Series(["%0100000000d", "x"], dtype="string"),
    pd.Series(["%0100000000d", None], dtype=object),
])
@pytest.mark.parametrize("expression", ["s * n == 'y'", "n * s == 'y'", "s % n == 'y'", "(s + 'a') * n == 'y'"])
def test_text_columns_are_refused_by_star_and_percent_at_run_time(s, expression):
    df = pd.DataFrame({"s": s, "n": [100_000_000, 1]})
    with pytest.raises(ValueError, match=r"text cannot be used with \* or %"):
        BusinessExpressionEvaluator(df).satisfied(expression)


def test_numbers_still_multiply_and_take_the_remainder():
    df = pd.DataFrame({"a": [4, 5], "d": pd.Series([2, None], dtype="Int64")})
    assert _satisfied(df, "a * 2 == 8") == [True, False]
    assert _satisfied(df, "a % 2 == 1") == [False, True]
    assert _satisfied(df, "a % d == 0") == [True, False]
    assert _satisfied(df, "a // 2 == 2") == [True, True]


def test_function_name_is_checked_before_the_arguments_are_evaluated():
    df = pd.DataFrame({"a": [1]})
    with pytest.raises(ExpressionError, match="only these functions are allowed"):
        BusinessExpressionEvaluator(df).satisfied("len(no_such_column * 'x') > 0")


def test_expression_length_is_capped():
    long_expression = " or ".join(["a > 0"] * (MAX_EXPRESSION_LENGTH // 8))
    with pytest.raises(ValidationError, match=f"the limit is {MAX_EXPRESSION_LENGTH}"):
        make_contract(business_rules=[{"name": "r", "expression": long_expression}])


def test_expression_depth_is_capped():
    with pytest.raises(ValidationError, match="levels deep"):
        make_contract(business_rules=[{"name": "r", "expression": " + ".join(["a"] * 200) + " > 0"}])


# ─── 5. checked when the contract loads ──────────────────────────────────────

@pytest.mark.parametrize(("expression", "message"), [
    ("amount >>> 0", "cannot parse"),
    ("amount >> 0", "RShift is not allowed"),
    ("amount ** 2 > 0", "Pow is not allowed"),
    ("amount is None", "comparison Is is not allowed"),
    ("amount == None", "None is not allowed; use isnull"),
    ("amount in (1, None)", "None is not allowed in an .in. list"),
    ("amount in (1, other)", "list of literals only"),
    ("amount in other_column", "needs a literal list"),
    ("amount in (1, 2) == True", "cannot be followed"),
    ("[a for a in b]", "ListComp is not allowed"),
    ("lambda: 1", "Lambda is not allowed"),
    ("amount[0] > 1", "Subscript is not allowed"),
    ("open('x')", "only these functions are allowed"),
    ("abs(a, b) > 0", r"abs\(\) takes 1 argument"),
    ("coalesce(a) > 0", r"coalesce\(\) takes at least 2"),
    ("col(name) > 0", r"col\(\) needs one column name"),
    ("abs(x=1) > 0", "keyword arguments are not allowed"),
    ("a.isnull(1)", r"method \.isnull\(\) is not allowed"),
    ("a > 1e999", "not finite"),
])
def test_expression_outside_the_grammar_fails_at_load(expression, message):
    with pytest.raises(ValidationError, match=message) as info:
        make_contract(business_rules=[{"name": "BR-1", "expression": expression}])
    assert "rule 'BR-1': expression:" in str(info.value)


def test_multi_line_expressions_are_accepted():
    c = make_contract(business_rules=[{"name": "r", "expression": "a > 0\nor b > 0"}])
    df = pd.DataFrame({"a": [1, -1, -1], "b": [-1, 1, -1]})
    assert BusinessRuleValidator().validate(df, c, None)[0].observed == {"violating_rows": 1}


def test_akad_check_fails_on_an_invalid_business_rule(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text(
        "apiVersion: datacontract/v1\nkind: DataContract\n"
        "metadata: {name: t, version: 1.0.0, owner: {team: t, email: t@example.com}}\n"
        "dataset: {format: parquet, location: x.parquet}\n"
        "business_rules:\n  - name: r\n    expression: \"amount >>> 0\"\n"
    )
    result = CliRunner().invoke(app, ["check", "--contract", str(path)])
    assert result.exit_code == 2  # invalid contract: exit 2 since #53 (was 1)


@pytest.mark.parametrize("sections", [
    {"business_rules": [{"name": "R", "expression": "a > 0"}, {"name": "R", "expression": "a > 1"}]},
    {"business_rules": [{"name": "R", "expression": "a > 0"}], "row_rules": [{"name": "R", "expect": "a > 0"}]},
    {"business_rules": [{"name": "R", "expression": "a > 0"}],
     "aggregate_rules": [{"name": "R", "unique": ["a"]}]},
])
def test_rule_names_are_unique_across_every_rule_section(sections):
    with pytest.raises(ValidationError, match=r"rule names must be unique.*'R'"):
        _contract(**sections)


# ─── engine: columns read by a business rule ─────────────────────────────────

def test_function_names_are_not_columns():
    assert referenced_columns("abs(delta) < coalesce(cap, 0) and col('loan amount') > 0 and a.isnull()") == {
        "delta", "cap", "loan amount", "a",
    }
    assert referenced_columns("amount >>> 0") is None
    c = make_contract(business_rules=[{"name": "r", "expression": "abs(delta) < coalesce(cap, 0)"}])
    assert engine.required_columns(c) == ["cap", "delta"]


# ─── coalesce ────────────────────────────────────────────────────────────────

def test_coalesce_takes_the_first_present_value_in_row_order():
    df = pd.DataFrame({
        "a": [1.0, None, None, None, 5.0],
        "b": pd.Series([10, 20, None, None, 50], dtype="Int64"),
        "c": [100.0, 200.0, 300.0, None, None],
    })
    ev = BusinessExpressionEvaluator(df)
    assert ev.satisfied("coalesce(a, b, c) == coalesce(a, coalesce(b, c))").tolist() == [True] * 3 + [False, True]
    assert ev.satisfied("coalesce(a, b, c, -1) == 1").tolist() == [True, False, False, False, False]
    assert ev.satisfied("coalesce(a, b, c, -1) == 20").tolist() == [False, True, False, False, False]
    assert ev.satisfied("coalesce(a, b, c, -1) == 300").tolist() == [False, False, True, False, False]
    assert ev.satisfied("coalesce(a, b, c, -1) == -1").tolist() == [False, False, False, True, False]
    assert ev.satisfied("isnull(coalesce(a, b, c))").tolist() == [False, False, False, True, False]
    assert ev.satisfied("coalesce(1, a) == 1").tolist() == [True] * 5
