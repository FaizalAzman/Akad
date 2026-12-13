"""Property tests for the rule expression compiler (akad/rules/expr.py).

1. Random well-typed expressions compile, and DuckDB's verdict on random rows
   with NULLs equals the Python three-valued-logic oracle of
   tests/property/expressions.py, with and without a tolerance.
2. Text outside the grammar never becomes SQL: the compiler raises
   ExpressionError (and nothing else), and any SQL it does produce is one
   expression that names only the known columns.
3. Identifiers and literals of any content (quotes, NUL, unicode, numbers at
   the edges of their range) are escaped: DuckDB reads back exactly the
   value that was written, or the compiler refuses it.
"""
from __future__ import annotations

import contextlib
import keyword
import math
from typing import Any

import pyarrow as pa
import pytest
from hypothesis import given
from hypothesis import strategies as st

from akad.rules.expr import (
    MAX_EXPRESSION_LENGTH,
    ExpressionError,
    Scope,
    Tolerance,
    check_expression,
    guard,
    literal,
    to_sql,
    violated,
)
from tests.property.expressions import Grammar, Tol, rows, tolerances

duckdb = pytest.importorskip("duckdb")

GRAMMAR = Grammar(rich=True)
COLUMN_NAMES = frozenset({"x", "y", "s", "f"})
# DuckDB's widest integer (HUGEINT) holds -(2**127 - 1) .. 2**127 - 1 exactly.
HUGEINT_MAX = 2**127 - 1


def _scope(columns: frozenset[str] = COLUMN_NAMES) -> Scope:
    return Scope(
        tables={"t": ("t", columns)},
        default="t",
        non_numeric={"t": frozenset({"s", "f"})},
    )


def _table(data: list[dict[str, Any]]) -> pa.Table:
    return pa.table({
        "id": pa.array(range(len(data)), pa.int64()),
        "x": pa.array([r["x"] for r in data], pa.int64()),
        "y": pa.array([r["y"] for r in data], pa.float64()),
        "s": pa.array([r["s"] for r in data], pa.string()),
        "f": pa.array([r["f"] for r in data], pa.bool_()),
    })


@pytest.fixture(scope="module")
def con() -> Any:
    connection = duckdb.connect()
    yield connection
    connection.close()


def _select(con: Any, table: pa.Table, sql: list[str]) -> list[tuple[Any, ...]]:
    con.register("t_data", table)
    try:
        return con.execute(f"SELECT {', '.join(sql)} FROM t_data AS t ORDER BY 1").fetchall()  # noqa: S608
    finally:
        con.unregister("t_data")


# ─── 1. compiled SQL agrees with the oracle ──────────────────────────────────

def _check_against_oracle(con: Any, texts: list[Any], data: list[dict[str, Any]], tol: Tol | None) -> None:
    scope = _scope()
    tolerance = None if tol is None else Tolerance(abs=tol.abs, round=tol.round)
    sql = ["id"]
    for e in texts:
        sql += [to_sql(e.text, scope, tolerance), guard(e.text, scope), violated(e.text, scope, tolerance)]
    results = _select(con, _table(data), sql)
    for row, got in zip(data, results, strict=True):
        for i, e in enumerate(texts):
            expected = e(row, tol)
            plain, selected, violation = got[1 + 3 * i: 4 + 3 * i]
            assert plain == expected, (e.text, row, tol)
            assert selected is (e(row, None) is True), (e.text, row)
            assert violation is (expected is not True), (e.text, row, tol)


@given(expressions=st.lists(GRAMMAR.condition(), min_size=1, max_size=4), data=rows, tol=tolerances)
def test_compiled_expressions_agree_with_the_oracle(con, expressions, data, tol: Tol | None) -> None:
    _check_against_oracle(con, expressions, data, tol)


@pytest.mark.parametrize(("text", "x", "y", "expected"), [
    ("x / y > 0", 1, 0.0, None),          # was inf (true) in DuckDB
    ("x / y < 0", -1, 0.0, None),         # was -inf
    ("x / y == x / y", 0, 0.0, None),     # was NaN, which DuckDB counts as equal to itself
    ("isnull(x / 0)", 5, 1.0, True),
    ("x / y == 0.5", 1, 2.0, True),
])
def test_division_by_zero_is_null(con, text, x, y, expected) -> None:
    sql = to_sql(text, _scope())
    [(_, got)] = _select(con, _table([{"x": x, "y": y, "s": None, "f": None}]), ["id", sql])
    assert got is expected


def test_tolerance_is_not_applied_to_text_columns_named_with_col(con) -> None:
    # col('s') is a text column: comparing it with a tolerance must not
    # subtract strings (which DuckDB refuses).
    text = "col('s') == col('t', 's')"
    sql = to_sql(text, _scope(), Tolerance(abs=0.5, round=2))
    [(_, got)] = _select(con, _table([{"x": None, "y": None, "s": "A", "f": None}]), ["id", sql])
    assert got is True


# ─── 2. text outside the grammar never becomes SQL ───────────────────────────

REFUSED = [
    "__import__('os').system('id')", "open('/etc/passwd')", "eval('1')", "getattr(x, 'y')",
    "x.__class__", "t.x.y", "x[0]", "lambda: 1", "[c for c in s]", "f'{x}'", "(y := 1)",
    "x ** 2", "x // 2", "x % 2", "x << 1", "x @ y", "x & 1", "~x", "x is None", "x is not None",
    "None", "...", "1j", "b'x'", "x if f else y", "{1: 2}", "{1, 2}", "*x", "await x", "yield x",
    "x == 1; DROP TABLE t", "x == 1 -- comment", "x == 1 /* c */", "x = 1",
    "abs(x)", "sum(x)", "col(s)", "col('x', 'y', 'z')", "col()", "col(1)", "round(x, y)", "round(x, 11)",
    "round(x, -1)", "round(x, 1.5)", "isnull(x=1)", "min(x)", "coalesce(x)", "days_between(x)",
    "x in y", "x in ()", "x in (y,)", "x in (None,)", "x in [x]", "x not in {1: 2}",
    "z > 1", "t.z > 1", "u.x > 1", "col('z') > 1", "col('u', 'x') > 1", "col('') > 1", "col('\\x00') > 1",
    "1e999", "-1e999", "x == 1e999", "x > 1e999 - 1e999", "x in (1e999,)", "x in (-1e999,)",
    "x == 1" + "0" * 5000, "x == 0x" + "F" * 5000, f"x == {2**127}", f"x == -{2**127}",
    "x\x00", "\x00", "x == '\x00'", "x ==\x00 1",
    "1" * (MAX_EXPRESSION_LENGTH + 1),
    "-" * 150 + "x", "not " * 150 + "f", "(" * 2000 + "x" + ")" * 2000,
    "", "   ", "\n", "x ==", "(x", "x)", "'unterminated",
]


@pytest.mark.parametrize("text", REFUSED, ids=lambda t: repr(t[:40]))
def test_text_outside_the_grammar_is_refused(text: str) -> None:
    with pytest.raises(ExpressionError):
        to_sql(text, _scope())


_TOKENS = [
    "x", "y", "s", "f", "t", "z", "t.x", "t.s", "u.x", "and", "or", "not", "in", "is", "None", "True",
    "+", "-", "*", "/", "//", "%", "**", "==", "!=", "<", "<=", ">", ">=", "=", "(", ")", ",", ".", "[",
    "]", ":", ";", "--", "/*", "*/", "'", '"', "\\", "'a'", "'it''s'", '"x"', "0", "1", "2.5", "1e999",
    "-", "col", "col('x')", "col('t', 's')", "isnull", "coalesce", "min", "max", "round", "period_end",
    "lambda", "__import__", "if", "else", "for", "\x00", "é", "中", "\n", "#", "@", "~", "&", "|",
]
soup = st.lists(st.one_of(st.sampled_from(_TOKENS), st.text(max_size=4)), max_size=12).map(" ".join)


def _identifiers_outside_strings(sql: str) -> list[str]:
    """The double-quoted identifiers of *sql*, and fail on comments or a
    statement separator outside string literals."""
    found: list[str] = []
    i = 0
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            i += 1
            while True:
                end = sql.index("'", i)
                if sql.startswith("''", end):
                    i = end + 2
                    continue
                i = end + 1
                break
            continue
        if ch == '"':
            end = i + 1
            name = []
            while True:
                nxt = sql.index('"', end)
                name.append(sql[end:nxt])
                if sql.startswith('""', nxt):
                    name.append('"')
                    end = nxt + 2
                    continue
                i = nxt + 1
                break
            found.append("".join(name))
            continue
        assert ch != ";" and not sql.startswith("--", i) and not sql.startswith("/*", i), sql
        i += 1
    return found


def _assert_one_safe_expression(sql: str) -> None:
    assert set(_identifiers_outside_strings(sql)) <= COLUMN_NAMES, sql
    statements = duckdb.extract_statements(f"SELECT {sql} FROM t_data AS t")  # noqa: S608
    assert len(statements) == 1, sql


@given(st.one_of(st.text(max_size=80), soup))
def test_arbitrary_text_is_refused_or_compiles_to_one_safe_expression(text: str) -> None:
    for compile_ in (
        lambda: to_sql(text, _scope()),
        lambda: guard(text, _scope()),
        lambda: violated(text, _scope(), Tolerance(abs=0.5, round=2)),
    ):
        try:
            sql = compile_()
        except ExpressionError:
            continue
        _assert_one_safe_expression(sql)


@given(st.one_of(st.text(max_size=80), soup))
def test_grammar_check_raises_only_expression_error(text: str) -> None:
    with contextlib.suppress(ExpressionError):
        check_expression(text)


# ─── 3. identifiers and literals of any content are escaped ──────────────────

@given(st.text(max_size=200))
def test_text_literals_round_trip(con, value: str) -> None:
    sql = to_sql(repr(value), _scope())
    assert con.execute(f"SELECT {sql}").fetchall()[0][0] == value
    # and inside a comparison with a text column
    [(_, got)] = _select(con, _table([{"x": None, "y": None, "s": value, "f": None}]),
                         ["id", to_sql(f"s == {value!r}", _scope())])
    assert got is True


@given(st.one_of(
    st.floats(allow_nan=False, allow_infinity=False),
    st.integers(-HUGEINT_MAX, HUGEINT_MAX),
))
def test_number_literals_round_trip(con, value: float) -> None:
    sql = to_sql(repr(value), _scope())
    got = con.execute(f"SELECT {sql}").fetchall()[0][0]
    if isinstance(value, int):
        assert int(got) == value
    else:
        assert float(got) == value


@given(st.one_of(st.integers(min_value=HUGEINT_MAX + 1), st.integers(max_value=-HUGEINT_MAX - 1)))
def test_integer_literals_beyond_hugeint_are_refused(value: int) -> None:
    with pytest.raises(ExpressionError, match="integer"):
        to_sql(f"x == {value:#x}", _scope())


@pytest.mark.parametrize("value", [math.inf, -math.inf, math.nan, object(), b"x"])
def test_literal_refuses_values_sql_cannot_hold(value: object) -> None:
    with pytest.raises(ExpressionError):
        literal(value)


column_names = st.text(min_size=1, max_size=30).filter(lambda n: "\x00" not in n)


@given(column_names)
def test_column_names_of_any_text_round_trip(con, name: str) -> None:
    scope = _scope(frozenset({name}))
    sql = [
        to_sql(f"col({name!r}) == 7", scope),
        to_sql(f"col('t', {name!r}) == 7", scope),
        to_sql(f"col({name!r}) == 7", scope, Tolerance(abs=0.5)),
    ]
    if name.isascii() and name.isidentifier() and not keyword.iskeyword(name):
        sql.append(to_sql(f"{name} == 7", scope))
    con.register("t_data", pa.table({name: pa.array([7], pa.int64())}))
    try:
        [got] = con.execute(f"SELECT {', '.join(sql)} FROM t_data AS t").fetchall()  # noqa: S608
    finally:
        con.unregister("t_data")
    assert all(v is True for v in got), (name, sql)


@given(st.text(max_size=30))
def test_unknown_or_hostile_prefixes_are_refused(prefix: str) -> None:
    if prefix != "t":
        with pytest.raises(ExpressionError):
            to_sql(f"col({prefix!r}, 'x') > 1", _scope())
    # without a scope (contract load) only a plain identifier is a prefix
    if not (prefix.isascii() and prefix.isidentifier()):
        with pytest.raises(ExpressionError):
            check_expression(f"col({prefix!r}, 'x') > 1")
