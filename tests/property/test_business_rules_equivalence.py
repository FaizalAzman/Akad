"""Property test: business_rules (pandas) and row_rules (DuckDB) agree.

Extends the seeded test of issue #44
(tests/unit/test_issue_44_business_rules.py::test_business_rules_equal_row_rules_on_random_data),
which runs fixed seeds with one dtype flavour for the whole frame. Here
Hypothesis draws the expressions (the grammar the two sections share,
including division), the rows (with NULLs), an independent dtype for every
column and a rule tolerance (#86), and shrinks a failure to a small case. Both evaluators must also agree
with the Python oracle of tests/property/expressions.py.
"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest
from hypothesis import given
from hypothesis import strategies as st

from akad import engine
from akad.models.result import ClauseStatus
from tests.property.expressions import Grammar, Tol, rows, tolerances
from tests.unit.test_issue_44_business_rules import PANDAS_3, _contract

pytest.importorskip("duckdb")
pa = pytest.importorskip("pyarrow")

GRAMMAR = Grammar(rich=False)


def _arrow(type_: Any) -> pd.ArrowDtype:
    return pd.ArrowDtype(type_)


# Every way a column of each kind may reach the validators.
DTYPES: dict[str, dict[str, Any]] = {
    "x": {
        "float64 NaN": "float64",
        "Int64": "Int64",
        "Int32": "Int32",
        "object": object,
        "Arrow int64": _arrow(pa.int64()),
    },
    "y": {
        "float64 NaN": "float64",
        "float32 NaN": "float32",
        "Float64": "Float64",
        "object": object,
        "Arrow double": _arrow(pa.float64()),
    },
    "s": {
        "object": object,
        "string": "string",
        "string[pyarrow]": "string[pyarrow]",
        **({"str": "str"} if PANDAS_3 else {}),
        "Arrow string": _arrow(pa.string()),
    },
    "f": {
        "object": object,
        "boolean": "boolean",
        "Arrow bool": _arrow(pa.bool_()),
    },
}



def _supported(dtypes: dict[str, str]) -> bool:
    """pandas 2 cannot do arithmetic with a nullable (masked) column on the
    left and an Arrow column on the right ("values should be integer numpy
    array"); pandas 3 can. Such a rule reports ERROR with pandas' message."""
    if PANDAS_3:
        return True
    masked = {dtypes["x"] in ("Int64", "Int32"), dtypes["y"] == "Float64"}
    arrow = {dtypes["x"].startswith("Arrow"), dtypes["y"].startswith("Arrow")}
    return not (True in masked and True in arrow)


dtype_choices = st.fixed_dictionaries(
    {name: st.sampled_from(sorted(options)) for name, options in DTYPES.items()},
).filter(_supported)


def _frame(data: list[dict[str, Any]], dtypes: dict[str, str]) -> pd.DataFrame:
    columns: dict[str, pd.Series] = {"id": pd.Series(range(len(data)), dtype="int64")}
    for name, choice in dtypes.items():
        values = [r[name] for r in data]
        dtype = DTYPES[name][choice]
        if dtype in ("float64", "float32"):
            columns[name] = pd.Series([np.nan if v is None else v for v in values], dtype=dtype)
        else:
            columns[name] = pd.Series(values, dtype=dtype)
    return pd.DataFrame(columns)


@given(
    expressions=st.lists(GRAMMAR.condition(), min_size=1, max_size=6),
    data=rows,
    dtypes=dtype_choices,
    tol=tolerances,
)
def test_business_rules_equal_row_rules_for_any_dtypes(expressions, data, dtypes, tol: Tol | None) -> None:
    df = _frame(data, dtypes)
    extra: dict[str, Any] = {"key": ["id"]}
    if tol is not None:
        extra["tolerance"] = {"abs": tol.abs, **({"round": tol.round} if tol.round is not None else {})}
    contract = _contract(
        business_rules=[{"name": f"b{i}", "expression": e.text, **extra} for i, e in enumerate(expressions)],
        row_rules=[{"name": f"r{i}", "expect": e.text, **extra} for i, e in enumerate(expressions)],
    )
    result = engine.validate_dataframe(df, contract, max_keys=0)
    by_name = {r.clause_target: r for r in result.clause_results}
    for i, e in enumerate(expressions):
        business, row = by_name[f"b{i}"], by_name[f"r{i}"]
        assert business.status is not ClauseStatus.ERROR, (e.text, dtypes, business.message)
        assert row.status is not ClauseStatus.ERROR, (e.text, dtypes, row.message)
        expected = [{"id": k} for k, r in enumerate(data) if e(r, tol) is not True]
        assert (row.violating_keys or []) == expected, (e.text, dtypes, "row_rules")
        assert (business.violating_keys or []) == expected, (e.text, dtypes, "business_rules")


# ─── division by zero is NULL in both sections ───────────────────────────────

DIVISION_CASES = [
    # expression,            satisfied on rows (1/0, -1/0, 0/0, 4/2)
    ("x / y > 0",            [False, False, False, True]),
    ("x / y < 0",            [False, False, False, False]),
    ("x / y == x / y",       [False, False, False, True]),
    ("isnull(x / y)",        [True, True, True, False]),
    ("isnull(1 / y)",        [True, True, True, False]),
    ("x / 0 > 0",            [False, False, False, False]),
    ("isnull(x / 0)",        [True, True, True, True]),
    ("1 / 0 > 0",            [False, False, False, False]),
    ("coalesce(x / y, 7) == 7", [True, True, True, False]),
]
BUSINESS_ONLY_CASES = [
    ("x // y == 2",          [False, False, False, True]),
    ("isnull(x % y)",        [True, True, True, False]),
]


@pytest.mark.parametrize(("x_dtype", "y_dtype"), [
    ("float64 NaN", "float64 NaN"), ("Int64", "Float64"), ("object", "object"), ("Arrow int64", "Arrow double"),
])
def test_division_by_zero_is_null_in_business_and_row_rules(x_dtype, y_dtype) -> None:
    data = [{"x": x, "y": y, "s": None, "f": None} for x, y in [(1, 0.0), (-1, 0.0), (0, 0.0), (4, 2.0)]]
    df = _frame(data, {"x": x_dtype, "y": y_dtype, "s": "object", "f": "object"})
    # pandas has no % for Arrow dtypes (an error either way, not a NULL question)
    cases = DIVISION_CASES + ([] if x_dtype.startswith("Arrow") else BUSINESS_ONLY_CASES)
    contract = _contract(
        business_rules=[{"name": f"b{i}", "expression": e, "key": ["id"]} for i, (e, _) in enumerate(cases)],
        row_rules=[{"name": f"r{i}", "expect": e, "key": ["id"]} for i, (e, _) in enumerate(DIVISION_CASES)],
    )
    result = engine.validate_dataframe(df, contract, max_keys=0)
    by_name = {r.clause_target: r for r in result.clause_results}
    for i, (expression, satisfied) in enumerate(cases):
        expected = [{"id": k} for k, ok in enumerate(satisfied) if not ok]
        sections = ["b", "r"] if i < len(DIVISION_CASES) else ["b"]
        for section in sections:
            clause = by_name[f"{section}{i}"]
            assert clause.status is not ClauseStatus.ERROR, (expression, clause.message)
            assert (clause.violating_keys or []) == expected, (expression, section)
