"""The ``where`` filter of a SQL dataset.

A contract may narrow the rows a ``format: sql`` dataset reads with ``where``,
written in the rule expression language (see :mod:`akad.rules.expr`), never
as SQL. The text is parsed with :mod:`ast` (never executed) and compiled to a
SQLAlchemy expression over the reflected table: column names must be columns
of the table (SQLAlchemy quotes them), and every literal becomes a bound
parameter, so no text from the contract reaches the SQL string.

Allowed: column names (``col('name')`` for any other name); numbers, strings,
``True`` and ``False``; ``and``, ``or``, ``not``; ``== != < <= > >=``; ``in``
/ ``not in`` a list of literals; ``+ - * /``; ``isnull(x)``, ``notnull(x)``
and ``coalesce(a, b, ...)``. The period and date functions of the rule
language are not available, since their SQL differs between databases.

A row is read where the filter is true. As in a rule's ``where``, a filter
that is NULL for a row (``amount > 0`` where ``amount`` is NULL) does not
select it; write ``isnull(amount) or amount > 0`` to keep such rows.
"""
from __future__ import annotations

import ast
import math
from collections.abc import Callable
from typing import Any

import sqlalchemy as sa

from akad.rules.expr import ExpressionError, parse_expression

_FUNCTIONS = ("coalesce", "col", "isnull", "notnull")

_COMPARE: dict[type, Callable[[Any, Any], Any]] = {
    ast.Eq: lambda a, b: a == b,
    ast.NotEq: lambda a, b: a != b,
    ast.Lt: lambda a, b: a < b,
    ast.LtE: lambda a, b: a <= b,
    ast.Gt: lambda a, b: a > b,
    ast.GtE: lambda a, b: a >= b,
}
_ARITHMETIC: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
}


def _literal_value(node: ast.expr) -> Any:
    """The Python value of a literal (a negative number included)."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant):
        value = node.operand.value
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ExpressionError("'-' applies to numbers only")
        return -value
    if not isinstance(node, ast.Constant):
        raise ExpressionError("'in' accepts a list of literals only, for example status in ('A', 'B')")
    return _checked_constant(node.value)


def _checked_constant(value: Any) -> Any:
    if value is None:
        raise ExpressionError("None is not allowed; use isnull(x) or notnull(x)")
    if isinstance(value, float) and not math.isfinite(value):
        raise ExpressionError(f"the number {value!r} is not finite; write a finite value")
    if not isinstance(value, bool | int | float | str):
        raise ExpressionError(f"unsupported literal {value!r}")
    return value


class _Compiler:
    def __init__(self, column: Callable[[str], Any]):
        self.column = column

    def compile(self, node: ast.AST) -> Any:
        handlers: dict[type, Callable[[Any], Any]] = {
            ast.Constant: self._constant, ast.Name: self._name, ast.BoolOp: self._bool_op,
            ast.UnaryOp: self._unary_op, ast.BinOp: self._bin_op, ast.Compare: self._compare,
            ast.Call: self._call,
        }
        handler = handlers.get(type(node))
        if handler is None:
            raise ExpressionError(f"{type(node).__name__} is not allowed in a dataset where filter")
        return handler(node)

    def _constant(self, node: ast.Constant) -> Any:
        return sa.literal(_checked_constant(node.value))

    def _name(self, node: ast.Name) -> Any:
        return self.column(node.id)

    def _bool_op(self, node: ast.BoolOp) -> Any:
        parts = [self.compile(v) for v in node.values]
        return sa.and_(*parts) if isinstance(node.op, ast.And) else sa.or_(*parts)

    def _unary_op(self, node: ast.UnaryOp) -> Any:
        if isinstance(node.op, ast.Not):
            return sa.not_(self.compile(node.operand))
        if isinstance(node.op, ast.USub):
            if isinstance(node.operand, ast.Constant):
                return sa.literal(_literal_value(node))
            return -self.compile(node.operand)
        if isinstance(node.op, ast.UAdd):
            return self.compile(node.operand)
        raise ExpressionError(f"operator {type(node.op).__name__} is not allowed")

    def _bin_op(self, node: ast.BinOp) -> Any:
        op = _ARITHMETIC.get(type(node.op))
        if op is None:
            raise ExpressionError(f"operator {type(node.op).__name__} is not allowed")
        return op(self.compile(node.left), self.compile(node.right))

    def _compare(self, node: ast.Compare) -> Any:
        parts = []
        left = node.left
        for op, right in zip(node.ops, node.comparators, strict=True):
            parts.append(self._one_comparison(left, op, right))
            left = right
        return parts[0] if len(parts) == 1 else sa.and_(*parts)

    def _one_comparison(self, left: ast.expr, op: ast.cmpop, right: ast.expr) -> Any:
        if isinstance(op, ast.In | ast.NotIn):
            if not isinstance(right, ast.Tuple | ast.List) or not right.elts:
                raise ExpressionError("'in' needs a list of literals, for example x in (1, 2)")
            values = [_literal_value(e) for e in right.elts]
            target = self.compile(left)
            return target.in_(values) if isinstance(op, ast.In) else target.not_in(values)
        compare = _COMPARE.get(type(op))
        if compare is None:
            raise ExpressionError(f"comparison {type(op).__name__} is not allowed")
        return compare(self.compile(left), self.compile(right))

    def _call(self, node: ast.Call) -> Any:
        if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCTIONS:
            raise ExpressionError(f"only these functions are allowed in a dataset where filter: {', '.join(_FUNCTIONS)}")
        if node.keywords:
            raise ExpressionError("keyword arguments are not allowed")
        name, args = node.func.id, node.args
        if name == "col":
            if len(args) != 1 or not (isinstance(args[0], ast.Constant) and isinstance(args[0].value, str)):
                raise ExpressionError("col() takes one string literal: col('column name')")
            return self.column(args[0].value)
        if name in ("isnull", "notnull"):
            if len(args) != 1:
                raise ExpressionError(f"{name}() takes 1 argument")
            value = self.compile(args[0])
            return value.is_(None) if name == "isnull" else value.is_not(None)
        if len(args) < 2:
            raise ExpressionError("coalesce() takes at least 2 arguments")
        return sa.func.coalesce(*(self.compile(a) for a in args))


def compile_where(text: str, table: sa.Table) -> Any:
    """Compile a ``where`` filter to a SQLAlchemy expression over *table*.
    Raises :class:`ExpressionError` for text outside the grammar or a name
    that is not a column of the table."""

    def column(name: str) -> Any:
        if name not in table.c:
            known = ", ".join(sorted(str(c.name) for c in table.columns))
            raise ExpressionError(f"unknown column {name!r} in table {table.fullname!r} (columns: {known})")
        return table.c[name]

    try:
        return _Compiler(column).compile(parse_expression(text))
    except RecursionError as exc:
        raise ExpressionError("the where filter is too large to compile") from exc


def check_where(text: str) -> None:
    """Check a ``where`` filter against the grammar without a table (when a
    contract loads). Raises :class:`ExpressionError`."""
    try:
        _Compiler(sa.column).compile(parse_expression(text))
    except RecursionError as exc:
        raise ExpressionError("the where filter is too large to check") from exc


__all__ = ["check_where", "compile_where"]
