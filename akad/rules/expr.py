"""Compile a rule expression to SQL.

A contract never carries SQL or Python code. Rule expressions are written in a
small language that happens to look like Python::

    stage >= 2 and not ccris_rr_flag
    right.event_date <= period_end(left.period)
    s.ecl12 + g.rr >= 0.01 * (s.base - s.ecl3)

The text is parsed with :mod:`ast` (parsed, never executed) and every node is
checked against a whitelist. Anything outside it raises
:class:`ExpressionError`: function calls other than the seven below, attribute
chains, subscripts, lambdas and so on.

Allowed:

- column names, optionally qualified (``left.dpd``, ``prev.amount``);
- numbers, strings, ``True``, ``False``;
- ``and``, ``or``, ``not``; ``== != < <= > >=``; ``in`` / ``not in`` a list of
  literals; ``+ - * /``;
- the functions ``period_of``, ``period_end``, ``days_in_period``,
  ``days_between``, ``isnull``, ``notnull`` and ``coalesce``.

Two ways of reading an expression (the NULL rule):

- a *guard* (``where``, ``when``, ``match_where``) that evaluates to NULL is
  false: the row is not selected;
- an *assertion* (``expect``, ``requires``) that evaluates to NULL is a
  violation.

Authors who mean "NULL is fine" write ``isnull(x) or ...``.
"""
from __future__ import annotations

import ast
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# function name -> (minimum arguments, maximum arguments or None, SQL template)
_FUNCTIONS: dict[str, tuple[int, int | None, str]] = {
    # the month (first day) that contains a date
    "period_of":      (1, 1, "date_trunc('month', CAST({0} AS TIMESTAMP))"),
    # the last calendar day of a month
    "period_end":     (1, 1, "last_day(CAST({0} AS TIMESTAMP))"),
    # the number of days in a month
    "days_in_period": (1, 1, "day(last_day(CAST({0} AS TIMESTAMP)))"),
    # whole days from the first date to the second
    "days_between":   (2, 2, "date_diff('day', CAST({0} AS DATE), CAST({1} AS DATE))"),
    "isnull":         (1, 1, "({0} IS NULL)"),
    "notnull":        (1, 1, "({0} IS NOT NULL)"),
    "coalesce":       (2, None, "COALESCE({args})"),
}

_COMPARE = {
    ast.Eq: "=", ast.NotEq: "<>", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=",
}
_ARITHMETIC = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"}


class ExpressionError(ValueError):
    """The expression is outside the grammar, or names something unknown."""


def quote(identifier: str) -> str:
    """Quote a column or table name for SQL. Only plain identifiers are accepted."""
    if not _IDENTIFIER.match(identifier):
        raise ExpressionError(f"{identifier!r} is not a valid name")
    return f'"{identifier}"'


def literal(value: object) -> str:
    """A Python constant as a SQL literal."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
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
        return f"{alias}.{quote(name)}"


class _AnyScope(Scope):
    """Accepts every name. Used to check the grammar when a contract loads,
    before the datasets (and so the column names) are known."""

    def bare(self, name: str) -> str:
        return quote(name)

    def qualified(self, qualifier: str, name: str) -> str:
        return f"{quote(qualifier)}.{quote(name)}"


@dataclass
class Tolerance:
    """Rounding and slack applied to the comparisons of an assertion."""

    abs:   float = 0.0
    round: int | None = None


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
        return self._with_tolerance(sql_op, self.compile(left), self.compile(right))

    def _with_tolerance(self, sql_op: str, lhs: str, rhs: str) -> str:
        """Apply the rule's rounding and slack to one comparison."""
        if self.tol is None:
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
        if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCTIONS:
            allowed = ", ".join(sorted(_FUNCTIONS))
            raise ExpressionError(f"only these functions are allowed: {allowed}")
        if node.keywords:
            raise ExpressionError("keyword arguments are not allowed")
        low, high, template = _FUNCTIONS[node.func.id]
        if len(node.args) < low or (high is not None and len(node.args) > high):
            raise ExpressionError(f"{node.func.id}() takes {low if high == low else f'at least {low}'} argument(s)")
        args = [self.compile(a) for a in node.args]
        return template.format(*args, args=", ".join(args))


def _parse(text: str) -> ast.expr:
    try:
        # The brackets let an expression run over several lines of YAML.
        return ast.parse(f"({text.strip()})", mode="eval").body
    except SyntaxError as exc:
        raise ExpressionError(f"cannot parse {text.strip()!r}: {exc.msg}") from exc


def to_sql(text: str, scope: Scope, tolerance: Tolerance | None = None) -> str:
    """Compile *text* to a SQL expression. Raises :class:`ExpressionError`."""
    return _Compiler(scope, tolerance).compile(_parse(text))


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
