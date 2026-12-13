"""Check and evaluate a ``business_rules`` expression on a pandas DataFrame.

``business_rules`` run on pandas so that they work on the core install,
without DuckDB. Their expressions use a Python-like grammar::

    status != 'COMPLETED' or ship_date.notnull()
    0 <= coalesce(rate, 0) <= 1
    col('loan amount') > 0

The text is parsed with :mod:`ast` (never executed) and every node is checked
against a whitelist before any data is touched:

- column names, or ``col('any column name')``;
- numbers, strings, ``True`` and ``False`` (``None`` is refused: write
  ``isnull(x)`` or ``notnull(x)``);
- ``and``, ``or``, ``not`` and their spellings ``&``, ``|``, ``~``;
- ``== != < <= > >=`` (chains such as ``0 <= x <= 1`` too); ``in`` /
  ``not in`` a list of literals;
- ``+ - * / // %``; text cannot be used with ``*`` or ``%``;
- the functions ``isnull``, ``isna``, ``notnull``, ``notna``, ``abs``,
  ``coalesce`` and ``col``, and the methods ``.isnull()``, ``.isna()``,
  ``.notnull()``, ``.notna()``;
- the text functions ``matches(x, 'regex')`` (a full match, RE2 syntax),
  ``length``, ``lower``, ``upper``, ``trim``, ``starts_with(x, 'p')`` and
  ``ends_with(x, 's')``, evaluated with ``pyarrow.compute`` so that they give
  what the same functions give in ``row_rules`` (see :mod:`akad.rules.text`).

The length and depth limits are those of the rule language
(:data:`akad.rules.expr.MAX_EXPRESSION_LENGTH`,
:data:`akad.rules.expr.MAX_EXPRESSION_DEPTH`).

NULL follows SQL, as in ``row_rules``, whatever the column dtype (numpy
``float64``, nullable ``Float64``/``Int64``/``boolean``, ``object``, the
pandas ``str`` dtype or ``ArrowDtype``). A missing value (``None``, ``NaN``,
``pd.NA``, ``NaT``) is NULL. Arithmetic, comparisons, ``in`` and ``abs`` give
NULL when an operand is NULL; ``and``, ``or`` and ``not`` use three-valued
(Kleene) logic; ``isnull``/``notnull`` are never NULL; ``coalesce`` gives its
first non-NULL argument. Division by zero (``/``, ``//``, ``%``) is NULL, as
in ``row_rules``. The text functions give NULL for a NULL argument. A row
whose expression is NULL violates the rule.

Every value carries an explicit validity mask, so the result does not depend
on how a dtype happens to compare a missing value.

A rule's ``tolerance`` is applied as the SQL compiler applies it to
``row_rules`` (:meth:`akad.rules.expr._Compiler._with_tolerance`), to each
``== != < <= > >=`` comparison whose two sides are both numbers:

- ``round: n`` rounds both sides to *n* decimal places first, half away from
  zero, as DuckDB's ``ROUND(x, n)`` does (whole numbers are left as they are);
- ``abs: e`` (when above 0) turns ``a == b`` into ``abs(a - b) <= e``,
  ``a != b`` into ``abs(a - b) > e``, ``a <= b`` into ``a <= b + e`` and
  ``a >= b`` into ``a >= b - e``; ``<`` and ``>`` keep no slack.

A comparison with text, a truth value or a date on either side, and ``in`` /
``not in``, are evaluated as written. NULL handling does not change: a NULL
side still makes the comparison NULL.
"""
from __future__ import annotations

import ast
import math
import operator
from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc

from akad.rules.expr import ExpressionError, Tolerance, parse_expression
from akad.rules.regex import full_match
from akad.rules.text import TEXT_FUNCTIONS, TEXT_PREDICATES, TRIM_CHARACTERS, check_text_call

_ARITHMETIC: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add:      operator.add,
    ast.Sub:      operator.sub,
    ast.Mult:     operator.mul,
    ast.Div:      operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod:      operator.mod,
}
# the operators that refuse text: 'x' * 10**8 and '%0100000000d' % 1 allocate
# memory far beyond the length of the expression
_NUMBERS_ONLY = (ast.Mult, ast.Mod)
# the operators whose result is NULL where the right operand is zero
_DIVISION = (operator.truediv, operator.floordiv, operator.mod)

_COMPARE: dict[type[ast.cmpop], Callable[[Any, Any], Any]] = {
    ast.Eq:    operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt:    operator.lt,
    ast.LtE:   operator.le,
    ast.Gt:    operator.gt,
    ast.GtE:   operator.ge,
}

# name -> True for the "is missing" tests, False for the "is present" tests
_NULL_TESTS: dict[str, bool] = {"isnull": True, "isna": True, "notnull": False, "notna": False}

# function name -> (minimum arguments, maximum arguments or None)
_FUNCTIONS: dict[str, tuple[int, int | None]] = {
    "col": (1, 1), "abs": (1, 1), "coalesce": (2, None),
    **dict.fromkeys(_NULL_TESTS, (1, 1)),
    **{name: (count, count) for name, count in TEXT_FUNCTIONS.items()},
}


# ─── the grammar, checked without data ───────────────────────────────────────

def check_business_expression(text: str) -> ast.expr:
    """Parse *text* and check it against the ``business_rules`` grammar.

    Returns the syntax tree. Raises :class:`ExpressionError`. Column names are
    not resolved: the data is not known yet when a contract loads.
    """
    tree = parse_expression(text)
    _check(tree)
    return tree


def _is_text(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str | bytes)


def _check_literal_item(node: ast.expr) -> None:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd | ast.USub):
        operand = node.operand
        if isinstance(operand, ast.Constant) and type(operand.value) in (int, float):
            _check(operand)
            return
    elif isinstance(node, ast.Constant):
        if node.value is None:
            raise ExpressionError("None is not allowed in an 'in' list; write isnull(x) or x in (...)")
        _check(node)
        return
    raise ExpressionError("'in' / 'not in' accepts a list of literals only, for example x in ('A', 'B')")


def _check(node: ast.AST) -> None:  # noqa: C901 - one branch per allowed node type
    if isinstance(node, ast.Constant):
        value = node.value
        if value is None:
            raise ExpressionError("None is not allowed; use isnull(x) or notnull(x)")
        if not isinstance(value, bool | int | float | str):
            raise ExpressionError(f"unsupported literal {value!r}")
        if isinstance(value, float) and not math.isfinite(value):
            raise ExpressionError(f"the number {value!r} is not finite (a literal such as 1e999 overflows)")
    elif isinstance(node, ast.Name):
        return
    elif isinstance(node, ast.BoolOp):
        for value_node in node.values:
            _check(value_node)
    elif isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, ast.Not | ast.Invert | ast.UAdd | ast.USub):
            raise ExpressionError(f"operator {type(node.op).__name__} is not allowed")
        _check(node.operand)
    elif isinstance(node, ast.BinOp):
        if not isinstance(node.op, ast.BitAnd | ast.BitOr) and type(node.op) not in _ARITHMETIC:
            raise ExpressionError(f"operator {type(node.op).__name__} is not allowed")
        if isinstance(node.op, _NUMBERS_ONLY) and (_is_text(node.left) or _is_text(node.right)):
            raise ExpressionError("text cannot be used with * or %; these operators need numbers")
        _check(node.left)
        _check(node.right)
    elif isinstance(node, ast.Compare):
        _check(node.left)
        for position, (op, comparator) in enumerate(zip(node.ops, node.comparators, strict=True)):
            if isinstance(op, ast.In | ast.NotIn):
                if position != len(node.ops) - 1:
                    raise ExpressionError("'in' / 'not in' cannot be followed by another comparison; use and")
                if not isinstance(comparator, ast.List | ast.Tuple | ast.Set):
                    raise ExpressionError("'in' / 'not in' needs a literal list, for example x in ('A', 'B')")
                for item in comparator.elts:
                    _check_literal_item(item)
            elif type(op) in _COMPARE:
                _check(comparator)
            else:
                raise ExpressionError(f"comparison {type(op).__name__} is not allowed")
    elif isinstance(node, ast.Call):
        _check_call(node)
    else:
        raise ExpressionError(f"{type(node).__name__} is not allowed in a business rule expression")


def _check_call(node: ast.Call) -> None:
    # the name is checked before any argument
    allowed = ", ".join(sorted(_FUNCTIONS))
    methods = ", ".join(f".{m}()" for m in sorted(_NULL_TESTS))
    if isinstance(node.func, ast.Attribute):
        if node.func.attr not in _NULL_TESTS or node.args or node.keywords:
            raise ExpressionError(f"method .{node.func.attr}() is not allowed; the allowed methods are {methods}")
        _check(node.func.value)
        return
    if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCTIONS:
        raise ExpressionError(f"only these functions are allowed: {allowed}")
    name = node.func.id
    if node.keywords:
        raise ExpressionError(f"{name}(): keyword arguments are not allowed")
    low, high = _FUNCTIONS[name]
    if len(node.args) < low or (high is not None and len(node.args) > high):
        wanted = f"{low}" if low == high else f"at least {low}"
        raise ExpressionError(f"{name}() takes {wanted} argument(s), got {len(node.args)}")
    if name == "col":
        argument = node.args[0]
        if not (isinstance(argument, ast.Constant) and isinstance(argument.value, str)):
            raise ExpressionError("col() needs one column name written as a string, for example col('loan amount')")
        return
    _check_arguments(name, node.args)


def _check_arguments(name: str, args: list[ast.expr]) -> None:
    if name in TEXT_FUNCTIONS:
        try:
            check_text_call(name, args)
        except ValueError as exc:
            raise ExpressionError(str(exc)) from exc
    for argument in args:
        _check(argument)


def referenced_columns(text: str) -> set[str] | None:
    """The column names *text* refers to, or None if it does not parse.

    Function and method names (``abs``, ``coalesce``, ``col``, ``isnull``) are
    not columns; ``col('a b')`` refers to ``a b``.
    """
    try:
        tree = check_business_expression(text)
    except ExpressionError:
        return None
    columns: set[str] = set()
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == "col":
                columns.add(node.args[0].value)  # type: ignore[attr-defined]
                continue
            stack.extend(node.args)
            continue
        if isinstance(node, ast.Name):
            columns.add(node.id)
        stack.extend(ast.iter_child_nodes(node))
    return columns


# ─── evaluation ──────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class _Column:
    """A column of values. ``valid`` marks the non-NULL rows of the frame.

    A *dense* column holds one value per row of the frame; the values of
    NULL rows are placeholders that the validity mask hides (NaN or NA in a
    numeric, boolean or string dtype, where pandas operations cannot fail on
    them). A *compact* column holds the values of the non-NULL rows only, in
    row order: this is how an ``object`` column with missing values is kept,
    because pandas may raise on ``None`` (``None > 'A'``). Either way the
    values have a default index, so pandas never aligns labels.
    """

    values: pd.Series
    valid:  np.ndarray
    dense:  bool


@dataclass(frozen=True)
class _Truth:
    """A truth value per row: ``true`` and ``false`` are never both set; a
    row with neither is NULL (unknown)."""

    true:  np.ndarray
    false: np.ndarray


def _null_mask(series: pd.Series) -> np.ndarray:
    """True where *series* is missing. NaN counts as missing in every dtype,
    including the nullable and Arrow float dtypes, which keep NaN apart from NA."""
    if pd.api.types.is_float_dtype(series.dtype):
        return np.asarray(np.isnan(series.to_numpy(dtype="float64", na_value=np.nan)), dtype=bool)
    return np.asarray(series.isna(), dtype=bool)


def _is_bool_values(values: pd.Series) -> bool:
    if pd.api.types.is_bool_dtype(values.dtype):
        return True
    if pd.api.types.is_object_dtype(values.dtype):
        return bool(values.dropna().map(lambda v: isinstance(v, bool | np.bool_)).all())
    return False


def _refuses_text(value: Any) -> bool:
    """True if *value* is text (or may hold text), for the * and % operators."""
    if isinstance(value, _Column):
        dtype = value.values.dtype
        if pd.api.types.is_object_dtype(dtype):
            kind = pd.api.types.infer_dtype(value.values, skipna=True)
            return kind in ("string", "bytes", "mixed", "mixed-integer", "unicode")
        return pd.api.types.is_string_dtype(dtype) or (
            isinstance(dtype, pd.ArrowDtype) and pd.api.types.is_string_dtype(dtype.numpy_dtype)
        )
    return isinstance(value, str | bytes)


def _is_zero(value: Any) -> bool:
    """True if a literal divisor is zero."""
    return isinstance(value, int | float | np.integer | np.floating) and not isinstance(value, bool) and value == 0


def _describe(value: Any) -> str:
    if isinstance(value, _Column):
        return f"a column of dtype {value.values.dtype}"
    return type(value).__name__


# ─── tolerance ───────────────────────────────────────────────────────────────

_NUMBER_KINDS = frozenset({"integer", "floating", "mixed-integer-float", "decimal"})


def _is_number(value: Any) -> bool:
    """True if *value* is a number or a column of numbers (not truth values).

    A rule's tolerance applies to a comparison only when both sides are
    numbers, as the SQL compiler leaves text, truth values and dates alone.
    """
    if isinstance(value, _Column):
        dtype = value.values.dtype
        if pd.api.types.is_bool_dtype(dtype):
            return False
        if pd.api.types.is_object_dtype(dtype):
            return pd.api.types.infer_dtype(value.values, skipna=True) in _NUMBER_KINDS
        return bool(pd.api.types.is_numeric_dtype(dtype))
    return isinstance(value, int | float | np.integer | np.floating) and not isinstance(value, bool | np.bool_)


_SPLITTER = 134217729.0   # 2**27 + 1, splits a double into two halves


def _product_error(a: np.ndarray, b: float, product: np.ndarray) -> np.ndarray:
    """The exact rounding error of ``a * b`` (Dekker's two-product)."""
    a_scaled = _SPLITTER * a
    a_high = a_scaled - (a_scaled - a)
    a_low = a - a_high
    b_scaled = _SPLITTER * b
    b_high = b_scaled - (b_scaled - b)
    b_low = b - b_high
    return ((a_high * b_high - product) + a_high * b_low + a_low * b_high) + a_low * b_low


def _half_away(values: np.ndarray) -> np.ndarray:
    """Round to a whole number, a half away from zero (C's ``round``)."""
    whole = np.trunc(values)
    return whole + np.where(np.abs(values - whole) >= 0.5, np.sign(values), 0.0)


def round_doubles(values: np.ndarray, places: int) -> np.ndarray:
    """Round floats to *places* decimal places as DuckDB's ``ROUND(DOUBLE, n)``.

    Half away from zero, decided by the exact stored value: 2.675 is stored
    just below 2.675, so it rounds to 2.67, while 0.125 rounds to 0.13. A
    value too large to round is returned as it is.
    """
    with np.errstate(all="ignore"):
        modifier = 10.0 ** places
        scaled = values * modifier
        nearest = _half_away(scaled)
        if places > 0:
            # the product can land on a midpoint the stored value is not on
            # (2.675 * 100 gives 267.5); the exact product decides
            midpoint = np.abs(scaled - np.trunc(scaled)) == 0.5
            if midpoint.any():
                on_midpoint = scaled[midpoint]
                error = _product_error(values[midpoint], modifier, on_midpoint)
                nearest[midpoint] = np.where(
                    error < 0, np.floor(on_midpoint),
                    np.where(error > 0, np.ceil(on_midpoint), nearest[midpoint]),
                )
        rounded = nearest / modifier
        return np.where(np.isfinite(rounded), rounded, values)


def _round_scalar(value: Any, places: int) -> Any:
    """Round a value computed from literals only. DuckDB reads a literal such
    as ``1.005`` as an exact decimal, so it is rounded as written (to 1.01)."""
    if isinstance(value, int | np.integer):
        return value
    try:
        exact = Decimal(repr(float(value))).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    except InvalidOperation:   # not finite, or too large to round
        return value
    return float(exact)


def _round_values(values: pd.Series, places: int) -> pd.Series:
    """Round a column of numbers; whole-number dtypes are left as they are."""
    dtype = values.dtype
    if pd.api.types.is_integer_dtype(dtype):
        return values
    if pd.api.types.is_object_dtype(dtype) and pd.api.types.infer_dtype(values, skipna=True) == "integer":
        return values
    if isinstance(dtype, pd.ArrowDtype):
        import pyarrow as pa
        import pyarrow.compute as pc

        if pa.types.is_decimal(dtype.pyarrow_dtype):
            rounded = pc.round(pa.array(values), places, round_mode="half_towards_infinity")
            return pd.Series(rounded, dtype=pd.ArrowDtype(rounded.type))
    floats = values.to_numpy(dtype="float64", na_value=np.nan)
    return pd.Series(round_doubles(floats, places))


class BusinessExpressionEvaluator:
    """Evaluate ``business_rules`` expressions against one DataFrame.

    Columns read by one rule are cached for the next. :meth:`satisfied`
    raises :class:`ExpressionError` for an expression outside the grammar,
    :class:`NameError` for an unknown column and ``ValueError`` or
    ``TypeError`` for an expression that does not give a truth value or
    combines values pandas cannot combine.
    """

    def __init__(self, df: pd.DataFrame) -> None:
        index = df.index
        default = isinstance(index, pd.RangeIndex) and index.start == 0 and index.step == 1
        self._df = df if default else df.reset_index(drop=True)
        self._n = len(df)
        self._columns: dict[str, _Column] = {}
        self._tolerance: Tolerance | None = None

    def satisfied(self, expression: str, tolerance: Tolerance | None = None) -> np.ndarray:
        """A boolean array, True for the rows where *expression* is true.
        False and NULL rows are False (a NULL assertion is a violation).

        *tolerance* rounds and widens the numeric comparisons of the
        expression as the SQL compiler does for ``row_rules`` (see the module
        docstring)."""
        tree = check_business_expression(expression)
        self._tolerance = tolerance
        try:
            return self._as_truth(self._eval(tree)).true
        finally:
            self._tolerance = None

    # -- values --------------------------------------------------------------

    def _column(self, name: str) -> _Column:
        cached = self._columns.get(name)
        if cached is not None:
            return cached
        if name not in self._df.columns:
            raise NameError(f"name {name!r} is not defined")
        series = self._df[name]
        if isinstance(series, pd.DataFrame):
            raise ValueError(f"column {name!r} appears more than once in the dataset")
        null = _null_mask(series)
        if null.any() and pd.api.types.is_object_dtype(series.dtype):
            column = _Column(series[~null].reset_index(drop=True), ~null, dense=False)
        else:
            column = _Column(series, ~null, dense=True)
        self._columns[name] = column
        return column

    def _all_null(self) -> _Column:
        return _Column(pd.Series([], dtype=object), np.zeros(self._n, dtype=bool), dense=False)

    def _unknown(self) -> _Truth:
        return _Truth(np.zeros(self._n, dtype=bool), np.zeros(self._n, dtype=bool))

    @staticmethod
    def _restrict(column: _Column, valid: np.ndarray) -> pd.Series:
        """The values of *column* on the rows of *valid* (a subset of its
        own non-NULL rows), compact."""
        keep = valid if column.dense else valid[column.valid]
        if keep.all():
            return column.values
        return column.values[keep].reset_index(drop=True)

    def _truth_from(self, values: pd.Series, valid: np.ndarray, dense: bool) -> _Truth:
        """A truth value from booleans: one per row if *dense*, else one per
        row of *valid*. A missing boolean stays unknown."""
        if values.dtype == np.bool_:
            flags = values.to_numpy()
            known: np.ndarray | None = None
        else:
            flags = values.to_numpy(dtype=bool, na_value=False)
            known = ~np.asarray(values.isna(), dtype=bool)
        if dense:
            rows = valid if known is None else valid & known
            if rows.all():
                return _Truth(flags, ~flags)
            return _Truth(flags & rows, ~flags & rows)
        if known is not None:
            flags_known = flags & known
            not_flags_known = ~flags & known
        else:
            flags_known, not_flags_known = flags, ~flags
        if valid.all():
            return _Truth(flags_known, not_flags_known)
        true = np.zeros(self._n, dtype=bool)
        false = np.zeros(self._n, dtype=bool)
        true[valid] = flags_known
        false[valid] = not_flags_known
        return _Truth(true, false)

    def _as_truth(self, value: Any) -> _Truth:
        if isinstance(value, _Truth):
            return value
        if isinstance(value, bool | np.bool_):
            flag = bool(value)
            return _Truth(np.full(self._n, flag), np.full(self._n, not flag))
        if value is None:
            return self._unknown()
        if isinstance(value, _Column) and _is_bool_values(value.values):
            return self._truth_from(value.values, value.valid, value.dense)
        raise ValueError(f"Expected boolean expression, got {_describe(value)}")

    def _as_value(self, value: Any) -> Any:
        """A truth value used as a value (``flag == (a > 1)``) becomes a column."""
        if isinstance(value, _Truth):
            return _Column(pd.Series(value.true), value.true | value.false, dense=True)
        return value

    def _new_column(self, values: Any, valid: np.ndarray, dense: bool) -> _Column:
        """A computed column; a result that is NaN or missing is NULL."""
        if not isinstance(values, pd.Series):
            values = pd.Series(values)
        null = _null_mask(values)
        if not null.any():
            return _Column(values, valid, dense)
        if dense:
            if not pd.api.types.is_object_dtype(values.dtype):
                return _Column(values, valid & ~null, dense=True)
            # an object result keeps no placeholders (pandas may raise on a
            # missing value), as _column keeps an object column: compact
            valid = valid & ~null
            return _Column(values[valid].reset_index(drop=True), valid, dense=False)
        valid = valid.copy()
        valid[np.flatnonzero(valid)[null]] = False
        return _Column(values[~null].reset_index(drop=True), valid, dense=False)

    # -- nodes ---------------------------------------------------------------

    def _eval(self, node: ast.AST) -> Any:
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return self._column(node.id)
        if isinstance(node, ast.BoolOp):
            truths = [self._as_truth(self._eval(v)) for v in node.values]
            return self._logic(isinstance(node.op, ast.And), truths)
        if isinstance(node, ast.UnaryOp):
            return self._unary(node)
        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.BitAnd | ast.BitOr):
                truths = [self._as_truth(self._eval(node.left)), self._as_truth(self._eval(node.right))]
                return self._logic(isinstance(node.op, ast.BitAnd), truths)
            fn = _ARITHMETIC[type(node.op)]
            left, right = self._eval(node.left), self._eval(node.right)
            if isinstance(node.op, _NUMBERS_ONLY) and (_refuses_text(left) or _refuses_text(right)):
                raise ValueError("text cannot be used with * or %; these operators need numbers")
            return self._arithmetic(fn, left, right)
        if isinstance(node, ast.Compare):
            return self._compare(node)
        if isinstance(node, ast.Call):
            return self._call(node)
        raise ExpressionError(f"{type(node).__name__} is not allowed in a business rule expression")

    def _logic(self, conjunction: bool, truths: list[_Truth]) -> _Truth:
        true, false = truths[0].true, truths[0].false
        for other in truths[1:]:
            if conjunction:
                true, false = true & other.true, false | other.false
            else:
                true, false = true | other.true, false & other.false
        return _Truth(true, false)

    def _unary(self, node: ast.UnaryOp) -> Any:
        operand = self._eval(node.operand)
        if isinstance(node.op, ast.Not | ast.Invert):
            truth = self._as_truth(operand)
            return _Truth(truth.false, truth.true)
        operand = self._as_value(operand)
        negate = isinstance(node.op, ast.USub)
        if isinstance(operand, _Column):
            values = -operand.values if negate else +operand.values
            return self._new_column(values, operand.valid, operand.dense)
        if operand is None:
            return None
        return -operand if negate else +operand

    def _operands(self, left: Any, right: Any) -> tuple[Any, Any, np.ndarray, bool] | None:
        """Both operands (at least one a column) in a common form, the rows
        where neither is NULL and whether the operands are dense. None if an
        operand is a NULL literal."""
        if left is None or right is None:
            return None
        if isinstance(left, _Column) and isinstance(right, _Column):
            valid = left.valid & right.valid
            if left.dense and right.dense:
                return left.values, right.values, valid, True
            return self._restrict(left, valid), self._restrict(right, valid), valid, False
        if isinstance(left, _Column):
            return left.values, right, left.valid, left.dense
        assert isinstance(right, _Column)  # noqa: S101 - the callers handle two scalars
        return left, right.values, right.valid, right.dense

    def _arithmetic(self, fn: Callable[[Any, Any], Any], left: Any, right: Any) -> Any:
        left, right = self._as_value(left), self._as_value(right)
        divides = fn in _DIVISION
        if not isinstance(left, _Column) and not isinstance(right, _Column):
            if left is None or right is None or (divides and _is_zero(right)):
                return None
            return fn(left, right)
        operands = self._operands(left, right)
        if operands is None:
            return self._all_null()
        a, b, valid, dense = operands
        if divides:
            if not isinstance(b, pd.Series):
                if _is_zero(b):
                    return self._all_null()
            else:
                operands = self._without_zero_divisors(a, b, valid, dense)
                if operands is None:
                    return self._all_null()
                a, b, valid, dense = operands
        return self._new_column(fn(a, b), valid, dense)

    @staticmethod
    def _without_zero_divisors(
        a: Any, b: pd.Series, valid: np.ndarray, dense: bool,
    ) -> tuple[Any, pd.Series, np.ndarray, bool] | None:
        """The operands of a division without the rows whose divisor is zero
        (those rows become NULL), compact. None if no row is left."""
        try:
            zero = np.asarray((b == 0).to_numpy(dtype=bool, na_value=False), dtype=bool)
        except (TypeError, ValueError):
            return a, b, valid, dense    # not numbers: the division itself reports it
        if dense:
            zero = zero & valid
        if not zero.any():
            return a, b, valid, dense
        keep = ~zero
        if dense:
            rows = valid & keep
            keep = rows
        else:
            rows = valid.copy()
            rows[np.flatnonzero(valid)[zero]] = False
        if not rows.any():
            return None
        if isinstance(a, pd.Series):
            a = a[keep].reset_index(drop=True)
        return a, b[keep].reset_index(drop=True), rows, False

    def _compare(self, node: ast.Compare) -> Any:
        left = self._eval(node.left)
        parts: list[_Truth] = []
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            if isinstance(op, ast.In | ast.NotIn):
                assert isinstance(comparator, ast.List | ast.Tuple | ast.Set)  # noqa: S101 - checked
                items = [ast.literal_eval(item) for item in comparator.elts]
                part = self._membership(left, items)
                if isinstance(op, ast.NotIn):
                    part = _Truth(part.false, part.true)
                parts.append(part)   # 'in' is always the last comparison of a chain
                break
            right = self._eval(comparator)
            parts.append(self._tolerant_comparison(type(op), left, right))
            left = right
        return parts[0] if len(parts) == 1 else self._logic(True, parts)

    def _tolerant_comparison(self, op: type[ast.cmpop], left: Any, right: Any) -> _Truth:
        """One comparison with the rule's tolerance, built from the same
        steps as the SQL that ``_Compiler._with_tolerance`` writes, so NULL
        and NaN are handled as in a hand-written ``abs(a - b) <= e``."""
        left, right = self._as_value(left), self._as_value(right)
        tol = self._tolerance
        if tol is None or not (_is_number(left) and _is_number(right)):
            return self._comparison(_COMPARE[op], left, right)
        if tol.round is not None:
            left, right = self._rounded(left, tol.round), self._rounded(right, tol.round)
        slack = float(tol.abs)
        if slack > 0:
            if op is ast.Eq:
                return self._comparison(operator.le, self._abs(self._arithmetic(operator.sub, left, right)), slack)
            if op is ast.NotEq:
                return self._comparison(operator.gt, self._abs(self._arithmetic(operator.sub, left, right)), slack)
            if op is ast.LtE:
                return self._comparison(operator.le, left, self._arithmetic(operator.add, right, slack))
            if op is ast.GtE:
                return self._comparison(operator.ge, left, self._arithmetic(operator.sub, right, slack))
        return self._comparison(_COMPARE[op], left, right)

    def _rounded(self, value: Any, places: int) -> Any:
        if isinstance(value, _Column):
            return self._new_column(_round_values(value.values, places), value.valid, value.dense)
        return _round_scalar(value, places)

    def _comparison(self, fn: Callable[[Any, Any], Any], left: Any, right: Any) -> _Truth:
        left, right = self._as_value(left), self._as_value(right)
        if not isinstance(left, _Column) and not isinstance(right, _Column):
            return self._as_truth(None if left is None or right is None else bool(fn(left, right)))
        operands = self._operands(left, right)
        if operands is None:
            return self._unknown()
        a, b, valid, dense = operands
        return self._truth_from(fn(a, b), valid, dense)

    def _membership(self, left: Any, items: list[Any]) -> _Truth:
        left = self._as_value(left)
        if isinstance(left, _Column):
            values = left.values
            if pd.api.types.is_float_dtype(values.dtype):
                # Arrow-backed columns compare with pyarrow's is_in, which
                # tells -0.0 from 0.0; adding 0.0 turns -0.0 into 0.0, so
                # membership follows IEEE equality as in DuckDB and Python.
                values = values + 0.0
                items = [item + 0.0 if isinstance(item, float) else item for item in items]
            return self._truth_from(values.isin(items), left.valid, left.dense)
        return self._as_truth(None if left is None else left in items)

    def _call(self, node: ast.Call) -> Any:
        # The grammar check has accepted the name; it is read before any argument.
        if isinstance(node.func, ast.Attribute):
            return self._null_test(_NULL_TESTS[node.func.attr], self._eval(node.func.value))
        assert isinstance(node.func, ast.Name)  # noqa: S101 - checked
        name = node.func.id
        if name == "col":
            return self._column(node.args[0].value)  # type: ignore[attr-defined]
        if name in _NULL_TESTS:
            return self._null_test(_NULL_TESTS[name], self._eval(node.args[0]))
        if name in TEXT_FUNCTIONS:
            return self._text(name, node)
        args = [self._as_value(self._eval(a)) for a in node.args]
        if name == "abs":
            return self._abs(args[0])
        if name == "coalesce":
            return self._coalesce(args)
        raise ExpressionError(f"unsupported function {name}()")

    def _text(self, name: str, node: ast.Call) -> Any:
        """A text function (akad.rules.text), computed by pyarrow.compute on
        the non-NULL values only: a NULL argument gives NULL."""
        argument = node.args[1].value if len(node.args) > 1 else None  # type: ignore[attr-defined]
        value = self._as_value(self._eval(node.args[0]))
        if not isinstance(value, _Column):
            if value is None:
                return None
            if not isinstance(value, str):
                raise TypeError(f"{name}() needs text, got {_describe(value)}")
            return _text_function(name, pa.array([value], pa.string()), argument)[0].as_py()
        values = _text_values(name, self._restrict(value, value.valid), value)
        result = _text_function(name, values, argument).to_numpy(zero_copy_only=False)
        if name in TEXT_PREDICATES:
            return self._truth_from(pd.Series(np.asarray(result, dtype=bool)), value.valid, dense=False)
        if name == "length":
            return _Column(pd.Series(np.asarray(result, dtype=np.int64)), value.valid, dense=False)
        return _Column(pd.Series(result, dtype=object), value.valid, dense=False)

    def _abs(self, value: Any) -> Any:
        if isinstance(value, _Column):
            return self._new_column(value.values.abs(), value.valid, value.dense)
        return None if value is None else abs(value)

    def _null_test(self, is_null: bool, value: Any) -> _Truth:
        value = self._as_value(value)
        null = ~value.valid if isinstance(value, _Column) else np.full(self._n, value is None)
        return _Truth(null, ~null) if is_null else _Truth(~null, null)

    def _coalesce(self, args: list[Any]) -> Any:
        """The first non-NULL argument of each row, without aligning indexes."""
        if not any(isinstance(a, _Column) for a in args):
            return next((a for a in args if a is not None), None)
        missing = np.ones(self._n, dtype=bool)   # rows with no value yet
        pieces: list[pd.Series] = []
        positions: list[np.ndarray] = []
        for arg in args:
            if arg is None:
                continue
            if isinstance(arg, _Column):
                take = missing & arg.valid
                if not take.any():
                    continue
                if not pieces and take.all():
                    return arg
                pieces.append(self._restrict(arg, take))
            else:
                take = missing.copy()
                pieces.append(pd.Series(arg, index=pd.RangeIndex(int(take.sum()))))
            positions.append(np.flatnonzero(take))
            missing &= ~take
            if not missing.any():
                break
        if not pieces:
            return self._all_null()
        valid = ~missing
        if len(pieces) == 1:
            return _Column(pieces[0], valid, dense=False)
        combined = pd.concat(pieces, ignore_index=True)
        rows = np.concatenate(positions)
        # Each piece fills its own rows; place every value at its row's slot
        # among the non-NULL rows (a scatter, not a sort).
        slot = np.cumsum(valid)[rows] - 1
        order = np.empty(len(rows), dtype=np.intp)
        order[slot] = np.arange(len(rows))
        return _Column(combined.take(order).reset_index(drop=True), valid, dense=False)


def _text_values(name: str, values: pd.Series, column: _Column) -> pa.Array:
    """The non-NULL values of a column as an Arrow text array. Raises
    TypeError if they are not text."""
    if len(values) == 0:
        return pa.array([], pa.string())
    try:
        array = pa.array(values, from_pandas=True)
    except (pa.ArrowInvalid, pa.ArrowTypeError) as exc:
        raise TypeError(f"{name}() needs text, got {_describe(column)} holding other values") from exc
    if isinstance(array, pa.ChunkedArray):
        array = array.combine_chunks()
    if not (pa.types.is_string(array.type) or pa.types.is_large_string(array.type)):
        if not hasattr(pa.types, "is_string_view") or not pa.types.is_string_view(array.type):
            raise TypeError(f"{name}() needs text, got {_describe(column)}")
        array = array.cast(pa.large_string())
    return array


def _text_function(name: str, values: pa.Array, argument: str | None) -> pa.Array:
    """*name* applied to Arrow text *values*; *argument* is its string literal."""
    if name == "matches":
        assert argument is not None  # noqa: S101 - checked with the grammar
        return full_match(values, argument)
    if name == "starts_with":
        return pc.starts_with(values, pattern=argument)
    if name == "ends_with":
        return pc.ends_with(values, pattern=argument)
    if name == "length":
        return pc.utf8_length(values)
    if name == "lower":
        return pc.utf8_lower(values)
    if name == "upper":
        return pc.utf8_upper(values)
    return pc.utf8_trim(values, characters=TRIM_CHARACTERS)
