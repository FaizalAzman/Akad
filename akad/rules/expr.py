"""Compile a rule expression to SQL.

A contract never carries SQL or Python code. Rule expressions are written in a
small language that happens to look like Python::

    stage >= 2 and not ccris_rr_flag
    right.event_date <= period_end(left.period)
    s.ecl12 + g.rr >= 0.01 * (s.base - s.ecl3)

The text is parsed with :mod:`ast` (parsed, never executed) and every node is
checked against a whitelist. Anything outside it raises
:class:`ExpressionError`: function calls other than the ones below, attribute
chains, subscripts, lambdas and so on.

Allowed:

- column names, optionally qualified (``left.dpd``, ``prev.amount``);
- numbers, strings, ``True``, ``False``;
- ``and``, ``or``, ``not``; ``== != < <= > >=``; ``in`` / ``not in`` a list of
  literals; ``+ - * /`` (division by zero gives NULL);
- the functions ``period_of``, ``period_end``, ``days_in_period``,
  ``days_between``, ``add_months``, ``isnull``, ``notnull``, ``coalesce``,
  ``min``, ``max`` and ``round``;
- the text functions ``matches``, ``length``, ``lower``, ``upper``, ``trim``,
  ``starts_with`` and ``ends_with`` (see :mod:`akad.rules.text`; ``business_rules``
  have them too, with the same results).

``period_of``, ``period_end`` and ``days_in_period`` follow the contract's
``periods.grain`` (the scope's ``grain``): at month grain ``period_of(d)`` is
the first day of the month of ``d``, at week grain the Monday of its ISO week.

``min(a, b, ...)`` and ``max(a, b, ...)`` compare values of one row (they are
not aggregates) and give NULL if any argument is NULL. ``round(x, n)`` rounds
to ``n`` decimal places, half away from zero. ``add_months(d, n)`` moves a
date by whole calendar months and keeps the day of the month where the target
month has it (31 January plus one month is the last day of February).

Two ways of reading an expression (the NULL rule):

- a *guard* (``where``, ``when``, ``match_where``) that evaluates to NULL is
  false: the row is not selected;
- an *assertion* (``expect``, ``requires``) that evaluates to NULL is a
  violation.

Authors who mean "NULL is fine" write ``isnull(x) or ...``.

Limits. An expression may be at most :data:`MAX_EXPRESSION_LENGTH` characters
long and nest at most :data:`MAX_EXPRESSION_DEPTH` levels deep (every operand,
operator, comparison and call is a level: ``a + b + c`` is three levels deep). Numbers must be finite: ``1e999`` is rejected.
Integers must fit DuckDB's widest integer type (``-(2**127 - 1)`` to ``2**127 - 1``).
"""
from __future__ import annotations

import ast
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from akad.errors import AkadError
from akad.rules import grain as grains
from akad.rules.text import TEXT_FUNCTIONS, TEXT_PREDICATES, TEXT_RESULTS, TRIM_CHARACTERS, check_text_call

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# The largest integer literal accepted: DuckDB's HUGEINT holds it exactly. A
# larger one would silently become an inexact DOUBLE (and Python cannot even
# print one of more than 4300 digits).
_MAX_INTEGER = 2**127 - 1

#: The longest expression accepted, in characters.
MAX_EXPRESSION_LENGTH = 10_000
#: The deepest nesting accepted (each operand, operator, comparison or call is a level).
MAX_EXPRESSION_DEPTH = 100

# function name -> (minimum arguments, maximum arguments or None, SQL template)
_FUNCTIONS: dict[str, tuple[int, int | None, str]] = {
    # the period (first day) that contains a date; the SQL depends on the grain
    "period_of":      (1, 1, ""),
    # the last calendar day of a period
    "period_end":     (1, 1, ""),
    # the number of days in a period
    "days_in_period": (1, 1, ""),
    # whole days from the first date to the second
    "days_between":   (2, 2, "date_diff('day', CAST({0} AS DATE), CAST({1} AS DATE))"),
    # a date moved by whole calendar months (the day is clamped to the month's end)
    "add_months":     (2, 2, "(CAST({0} AS TIMESTAMP) + to_months(CAST({1} AS INTEGER)))"),
    "isnull":         (1, 1, "({0} IS NULL)"),
    "notnull":        (1, 1, "({0} IS NOT NULL)"),
    "coalesce":       (2, None, "COALESCE({args})"),
    # the smallest / largest value of one row; NULL if any argument is NULL
    "min":            (2, None, "(CASE WHEN {any_null} THEN NULL ELSE LEAST({args}) END)"),
    "max":            (2, None, "(CASE WHEN {any_null} THEN NULL ELSE GREATEST({args}) END)"),
    # x rounded to n decimal places; n is a whole number written in the expression
    "round":          (2, 2, "ROUND({0}, {1})"),
}

# functions whose result is a truth value or a date: a comparison that has one
# of them on either side is never rounded (see _Compiler._with_tolerance)
_NON_NUMERIC_RESULT = frozenset({
    "isnull", "notnull", "period_of", "period_end", "add_months", *TEXT_PREDICATES, *TEXT_RESULTS,
})

# DuckDB SQL of the text functions (akad.rules.text); {0} is the text, {1}
# the string literal. regexp_full_match is RE2, as pyarrow.compute is.
_TEXT_SQL: dict[str, str] = {
    "matches":     "regexp_full_match({0}, {1})",
    "length":      "length({0})",
    "lower":       "lower({0})",
    "upper":       "upper({0})",
    "trim":        "trim({0}, {trim})",
    "starts_with": "starts_with({0}, {1})",
    "ends_with":   "suffix({0}, {1})",
}

_GRAIN_FUNCTIONS: dict[str, Callable[[str, str], str]] = {
    "period_of": grains.sql_period_of,
    "period_end": grains.sql_period_end,
    "days_in_period": grains.sql_days_in_period,
}

_COMPARE = {
    ast.Eq: "=", ast.NotEq: "<>", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=",
}
_ARITHMETIC = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"}


class ExpressionError(AkadError, ValueError):
    """The expression is outside the grammar, or names something unknown."""


def quote(identifier: str) -> str:
    """Quote a column or table name for SQL. Only plain identifiers are accepted."""
    if not _IDENTIFIER.fullmatch(identifier):
        raise ExpressionError(f"{identifier!r} is not a valid name")
    return f'"{identifier}"'


def quote_column(name: str) -> str:
    """Quote an arbitrary column name (including spaces or hyphens) for SQL."""
    if not name or "\x00" in name:
        raise ExpressionError(f"{name!r} is not a valid column name")
    return '"' + name.replace('"', '""') + '"'


def literal(value: object) -> str:
    """A Python constant as a SQL literal."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float) and not math.isfinite(value):
        raise ExpressionError(f"the number {value!r} is not finite (a literal such as 1e999 overflows); write a finite value")
    if isinstance(value, int) and not -_MAX_INTEGER <= value <= _MAX_INTEGER:
        raise ExpressionError(
            f"the integer literal of {value.bit_length()} bits is too large; integers must lie "
            f"between -(2**127 - 1) and 2**127 - 1"
        )
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, str):
        parts = ("'" + part.replace("'", "''") + "'" for part in value.split("\x00"))
        if "\x00" not in value:
            return next(parts)
        # DuckDB before 1.2 ends the query text at a NUL: write it as chr(0)
        return "(" + " || chr(0) || ".join(parts) + ")"
    raise ExpressionError(f"unsupported literal {value!r}")


@dataclass
class Scope:
    """What the names in an expression refer to.

    ``tables`` maps a qualifier used in the expression (``left``, ``prev``) to
    the SQL alias of a table and the columns that table has. ``default`` is
    the qualifier assumed for an unqualified column. ``names`` maps other
    names (measures) straight to SQL: a bare ``ecl12`` or a qualified
    ``("s", "ecl12")``.
    """

    tables:  dict[str, tuple[str, frozenset[str] | None]] = field(default_factory=dict)
    default: str | None = None
    names:   dict[str | tuple[str, str], str] = field(default_factory=dict)
    # per qualifier, the columns known to hold text, truth values or dates:
    # a rule's tolerance does not apply to a comparison of such a column
    non_numeric: dict[str, frozenset[str]] = field(default_factory=dict)
    # the contract's periods.grain, for period_of, period_end and days_in_period
    grain: str = "month"

    def is_non_numeric(self, qualifier: str | None, name: str) -> bool:
        """True if *name* is a column that is known not to hold numbers."""
        if qualifier is None:
            if name in self.names or self.default is None:
                return False
            qualifier = self.default
        elif (qualifier, name) in self.names:
            return False
        return name in self.non_numeric.get(qualifier, frozenset())

    def bare(self, name: str) -> str:
        if name in self.names:
            return self.names[name]
        if self.default is None:
            if not self.tables:
                known = sorted(n for n in self.names if isinstance(n, str))
                raise ExpressionError(f"unknown name {name!r} (known: {', '.join(known) or 'none'})")
            raise ExpressionError(f"{name!r} must be qualified (one of: {', '.join(sorted(self.tables))})")
        return self.qualified(self.default, name)

    def qualified(self, qualifier: str, name: str) -> str:
        if (qualifier, name) in self.names:
            return self.names[(qualifier, name)]
        if qualifier not in self.tables:
            raise ExpressionError(f"unknown prefix {qualifier!r} in {qualifier}.{name}")
        alias, columns = self.tables[qualifier]
        if columns is not None and name not in columns:
            raise ExpressionError(f"unknown column {name!r} in {qualifier!r}")
        return f"{alias}.{quote_column(name)}"


class _AnyScope(Scope):
    """Accepts every name. Used to check the grammar when a contract loads,
    before the datasets (and so the column names) are known."""

    def bare(self, name: str) -> str:
        return quote_column(name)

    def qualified(self, qualifier: str, name: str) -> str:
        return f"{quote(qualifier)}.{quote_column(name)}"


@dataclass
class Tolerance:
    """Rounding and slack applied to the comparisons of an assertion."""

    abs:   float = 0.0
    round: int | None = None

    def __post_init__(self) -> None:
        if not math.isfinite(self.abs) or self.abs < 0:
            raise ExpressionError(f"tolerance abs must be a finite number of 0 or more, got {self.abs!r}")


class _Compiler:
    def __init__(self, scope: Scope, tolerance: Tolerance | None):
        self.scope = scope
        self.tol = tolerance

    def compile(self, node: ast.AST) -> str:
        # The whitelist: any node type that is not listed here is rejected.
        handlers: dict[type, Callable[[Any], str]] = {
            ast.Constant: self._constant, ast.Name: self._name, ast.Attribute: self._attribute,
            ast.BoolOp: self._bool_op, ast.UnaryOp: self._unary_op, ast.BinOp: self._bin_op,
            ast.Compare: self._compare, ast.Call: self._call,
        }
        handler = handlers.get(type(node))
        if handler is None:
            raise ExpressionError(f"{type(node).__name__} is not allowed in a rule expression")
        return handler(node)

    def _constant(self, node: ast.Constant) -> str:
        if node.value is None:
            raise ExpressionError("None is not allowed; use isnull(x) or notnull(x)")
        return literal(node.value)

    def _name(self, node: ast.Name) -> str:
        return self.scope.bare(node.id)

    def _attribute(self, node: ast.Attribute) -> str:
        if not isinstance(node.value, ast.Name):
            raise ExpressionError("only prefix.column is allowed, not a longer chain")
        return self.scope.qualified(node.value.id, node.attr)

    def _bool_op(self, node: ast.BoolOp) -> str:
        op = " AND " if isinstance(node.op, ast.And) else " OR "
        return "(" + op.join(self.compile(v) for v in node.values) + ")"

    def _unary_op(self, node: ast.UnaryOp) -> str:
        operand = self.compile(node.operand)
        if isinstance(node.op, ast.Not):
            return f"(NOT {operand})"
        if isinstance(node.op, ast.USub):
            return f"(-{operand})"
        if isinstance(node.op, ast.UAdd):
            return operand
        raise ExpressionError(f"operator {type(node.op).__name__} is not allowed")

    def _bin_op(self, node: ast.BinOp) -> str:
        op = _ARITHMETIC.get(type(node.op))
        if op is None:
            raise ExpressionError(f"operator {type(node.op).__name__} is not allowed")
        if op == "/":
            # Division by zero is NULL, as in business_rules. DuckDB itself
            # gives inf or NaN (and NaN compares equal to NaN there).
            return f"({self.compile(node.left)} / NULLIF({self.compile(node.right)}, 0))"
        return f"({self.compile(node.left)} {op} {self.compile(node.right)})"

    def _compare(self, node: ast.Compare) -> str:
        parts = []
        left = node.left
        for op, right in zip(node.ops, node.comparators, strict=True):
            parts.append(self._one_comparison(left, op, right))
            left = right
        return parts[0] if len(parts) == 1 else "(" + " AND ".join(parts) + ")"

    def _one_comparison(self, left: ast.expr, op: ast.cmpop, right: ast.expr) -> str:
        if isinstance(op, ast.In | ast.NotIn):
            if not isinstance(right, ast.Tuple | ast.List) or not right.elts:
                raise ExpressionError("'in' needs a list of literals, for example x in (1, 2)")
            items = ", ".join(self._literal_item(e) for e in right.elts)
            keyword = "IN" if isinstance(op, ast.In) else "NOT IN"
            return f"({self.compile(left)} {keyword} ({items}))"
        sql_op = _COMPARE.get(type(op))
        if sql_op is None:
            raise ExpressionError(f"comparison {type(op).__name__} is not allowed")
        numeric = not (self._non_numeric(left) or self._non_numeric(right))
        return self._with_tolerance(sql_op, self.compile(left), self.compile(right), numeric)

    def _non_numeric(self, node: ast.expr) -> bool:
        """True if *node* is known to give text, a truth value or a date.

        Rounding and slack make sense for numbers only, so a comparison with
        such an operand is compiled as written. A name of unknown type counts
        as a number, which keeps the tolerance on every numeric comparison.
        """
        if isinstance(node, ast.Constant):
            return isinstance(node.value, str | bool)
        if isinstance(node, ast.Name):
            return self.scope.is_non_numeric(None, node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            return self.scope.is_non_numeric(node.value.id, node.attr)
        if isinstance(node, ast.Compare | ast.BoolOp):
            return True
        if isinstance(node, ast.UnaryOp):
            return isinstance(node.op, ast.Not)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            names = [a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
            if node.func.id == "col" and len(names) == len(node.args) and len(names) in (1, 2):
                # col('name') and col('prefix', 'name') are columns like any other
                return self.scope.is_non_numeric(None if len(names) == 1 else names[0], names[-1])
            if node.func.id in _NON_NUMERIC_RESULT:
                return True
            if node.func.id in ("coalesce", "min", "max"):
                return any(self._non_numeric(a) for a in node.args)
        return False

    def _with_tolerance(self, sql_op: str, lhs: str, rhs: str, numeric: bool = True) -> str:
        """Apply the rule's rounding and slack to one comparison of numbers."""
        if self.tol is None or not numeric:
            return f"({lhs} {sql_op} {rhs})"
        if self.tol.round is not None:
            lhs, rhs = f"ROUND({lhs}, {self.tol.round})", f"ROUND({rhs}, {self.tol.round})"
        slack = repr(float(self.tol.abs))
        with_slack = {
            "=":  f"(ABS({lhs} - {rhs}) <= {slack})",
            "<>": f"(ABS({lhs} - {rhs}) > {slack})",
            "<=": f"({lhs} <= {rhs} + {slack})",
            ">=": f"({lhs} >= {rhs} - {slack})",
        }
        if self.tol.abs > 0 and sql_op in with_slack:
            return with_slack[sql_op]
        return f"({lhs} {sql_op} {rhs})"

    def _literal_item(self, node: ast.expr) -> str:
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant):
            return "-" + literal(node.operand.value)
        if not isinstance(node, ast.Constant) or node.value is None:
            raise ExpressionError("'in' accepts literals only")
        return literal(node.value)

    def _call(self, node: ast.Call) -> str:
        if isinstance(node.func, ast.Name) and node.func.id == "col":
            return self._col_call(node)
        if isinstance(node.func, ast.Name) and node.func.id in TEXT_FUNCTIONS:
            return self._text_call(node)
        if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCTIONS:
            allowed = ", ".join(sorted((*_FUNCTIONS, *TEXT_FUNCTIONS, "col")))
            raise ExpressionError(f"only these functions are allowed: {allowed}")
        if node.keywords:
            raise ExpressionError("keyword arguments are not allowed")
        low, high, template = _FUNCTIONS[node.func.id]
        if len(node.args) < low or (high is not None and len(node.args) > high):
            raise ExpressionError(f"{node.func.id}() takes {low if high == low else f'at least {low}'} argument(s)")
        if node.func.id == "round":
            places = node.args[1]
            if not (isinstance(places, ast.Constant) and type(places.value) is int and 0 <= places.value <= 10):
                raise ExpressionError("round(x, n) needs n written as a whole number from 0 to 10")
        args = [self.compile(a) for a in node.args]
        if node.func.id in _GRAIN_FUNCTIONS:
            return _GRAIN_FUNCTIONS[node.func.id](args[0], self.scope.grain)
        any_null = " OR ".join(f"{a} IS NULL" for a in args)
        return template.format(*args, args=", ".join(args), any_null=any_null)

    def _text_call(self, node: ast.Call) -> str:
        assert isinstance(node.func, ast.Name)  # noqa: S101 - checked by the caller
        name = node.func.id
        if node.keywords:
            raise ExpressionError("keyword arguments are not allowed")
        try:
            argument = check_text_call(name, node.args)
        except ValueError as exc:
            raise ExpressionError(str(exc)) from exc
        text = self.compile(node.args[0])
        second = literal(argument) if argument is not None else ""
        return _TEXT_SQL[name].format(text, second, trim=literal(TRIM_CHARACTERS))

    def _col_call(self, node: ast.Call) -> str:
        if node.keywords or len(node.args) not in (1, 2):
            raise ExpressionError("col() takes col('column name') or col('prefix', 'column name')")
        if not all(isinstance(a, ast.Constant) and isinstance(a.value, str) for a in node.args):
            raise ExpressionError("col() arguments must be string literals")
        if len(node.args) == 1:
            name = node.args[0].value  # type: ignore[attr-defined]
            return self.scope.bare(name)
        qualifier = node.args[0].value  # type: ignore[attr-defined]
        name = node.args[1].value  # type: ignore[attr-defined]
        return self.scope.qualified(qualifier, name)


def _short(text: str) -> str:
    """The start of a long expression, for an error message."""
    return repr(text if len(text) <= 60 else text[:60] + "...")


def _depth(node: ast.AST) -> int:
    """How many expression nodes deep *node* nests, counted without recursion."""
    deepest = 0
    stack = [(node, 1)]
    while stack:
        current, level = stack.pop()
        deepest = max(deepest, level)
        stack.extend(
            (child, level + 1 if isinstance(child, ast.expr) else level)
            for child in ast.iter_child_nodes(current)
        )
    return deepest


def _parse(text: str) -> ast.expr:
    text = text.strip()
    if len(text) > MAX_EXPRESSION_LENGTH:
        raise ExpressionError(
            f"expression {_short(text)} is {len(text)} characters long; "
            f"the limit is {MAX_EXPRESSION_LENGTH}. Split it into several rules"
        )
    try:
        # The brackets let an expression run over several lines of YAML.
        tree = ast.parse(f"({text})", mode="eval").body
    except SyntaxError as exc:
        raise ExpressionError(f"cannot parse {_short(text)}: {exc.msg}") from exc
    except ValueError as exc:   # Python 3.11: "source code string cannot contain null bytes"
        raise ExpressionError(f"cannot parse {_short(text)}: {exc}") from exc
    except (RecursionError, MemoryError) as exc:
        raise ExpressionError(f"expression {_short(text)} is nested too deeply to parse") from exc
    depth = _depth(tree)
    if depth > MAX_EXPRESSION_DEPTH:
        raise ExpressionError(
            f"expression {_short(text)} nests {depth} levels deep; the limit is {MAX_EXPRESSION_DEPTH}. "
            "Split it into several rules"
        )
    return tree


def parse_expression(text: str) -> ast.expr:
    """Parse *text* with the length and depth limits of this module.

    Returns the expression's syntax tree without checking it against any
    grammar. Raises :class:`ExpressionError`. ``business_rules`` use this to
    share the limits of the rule language (see :mod:`akad.rules.business_expr`).
    """
    return _parse(text)


def to_sql(text: str, scope: Scope, tolerance: Tolerance | None = None) -> str:
    """Compile *text* to a SQL expression. Raises :class:`ExpressionError`."""
    tree = _parse(text)
    try:
        return _Compiler(scope, tolerance).compile(tree)
    except (RecursionError, MemoryError) as exc:
        raise ExpressionError(f"expression {_short(text.strip())} is too large to compile") from exc


def guard(text: str | None, scope: Scope) -> str:
    """SQL for a row filter. No filter selects every row; NULL selects none."""
    if text is None:
        return "TRUE"
    return f"COALESCE({to_sql(text, scope)}, FALSE)"


def violated(text: str, scope: Scope, tolerance: Tolerance | None = None) -> str:
    """SQL that is true where an assertion does NOT hold. NULL is a violation."""
    return f"(NOT COALESCE({to_sql(text, scope, tolerance)}, FALSE))"


def check_expression(text: str) -> None:
    """Check *text* against the grammar without resolving any name."""
    to_sql(text, _AnyScope())


def expression_names(text: str) -> set[str]:
    """Every column name *text* can refer to: bare names, the column part of
    ``prefix.column`` and the names given to ``col()``. Function names and
    prefixes are not included; a bare name may also be a measure. Raises
    :class:`ExpressionError` if the text does not parse."""
    names: set[str] = set()
    stack: list[ast.AST] = [_parse(text)]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "col":
                names.update(a.value for a in node.args[-1:] if isinstance(a, ast.Constant) and isinstance(a.value, str))
                continue
            stack.extend(node.args)
            continue
        if isinstance(node, ast.Attribute):
            names.add(node.attr)
            continue
        if isinstance(node, ast.Name):
            names.add(node.id)
        stack.extend(ast.iter_child_nodes(node))
    return names
