from __future__ import annotations

import ast
import operator
from collections.abc import Callable
from typing import Any

import pandas as pd

from akad.models.contract import BusinessRule, DataContract
from akad.models.result import ClauseResult, ClauseStatus
from akad.validators.base import Validator

_BIN_OPS: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add:      operator.add,
    ast.Sub:      operator.sub,
    ast.Mult:     operator.mul,
    ast.Div:      operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod:      operator.mod,
    ast.BitAnd:   operator.and_,
    ast.BitOr:    operator.or_,
}

_CMP_OPS: dict[type[ast.cmpop], Callable[[Any, Any], Any]] = {
    ast.Eq:    operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt:    operator.lt,
    ast.LtE:   operator.le,
    ast.Gt:    operator.gt,
    ast.GtE:   operator.ge,
}

_NULL_METHODS = frozenset({"isnull", "isna", "notnull", "notna"})


def _as_bool_series(value: Any, index: pd.Index) -> pd.Series:
    """Validate that *value* is a boolean Series (supporting nullable boolean dtype)."""
    if isinstance(value, bool):
        return pd.Series(value, index=index, dtype="boolean")
    if not isinstance(value, pd.Series):
        raise ValueError(f"Expected boolean expression, got {type(value).__name__}")
    if pd.api.types.is_bool_dtype(value):
        return value
    # Object series containing only bool / NA values (e.g. from nullable ops)
    non_null = value.dropna()
    if non_null.map(lambda v: isinstance(v, bool)).all():
        return value.astype("boolean")
    raise ValueError(f"Expected boolean expression, got Series of dtype {value.dtype}")


class _SafeBusinessExprEvaluator:
    """Whitelist AST evaluator for row-level pandas business rules.

    Parses the expression with :func:`ast.parse` and never calls ``eval()`` or
    ``DataFrame.eval()``. Only column references, scalar literals, arithmetic,
    comparisons, boolean logic, and a small whitelist of null/math helpers are
    permitted.
    """

    def __init__(self, df: pd.DataFrame) -> None:
        self._df = df

    def evaluate(self, expression: str) -> pd.Series:
        try:
            tree = ast.parse(expression, mode="eval")
        except SyntaxError as exc:
            raise ValueError(f"Invalid expression syntax: {exc.msg}") from exc
        result = self._eval_node(tree.body)
        return _as_bool_series(result, self._df.index)

    def _eval_node(self, node: ast.AST) -> Any:
        if isinstance(node, ast.Constant):
            if node.value is None or isinstance(node.value, (bool, int, float, str)):
                return node.value
            raise ValueError(f"Unsupported literal type: {type(node.value).__name__}")
        if isinstance(node, ast.Name):
            if node.id not in self._df.columns:
                raise NameError(f"name {node.id!r} is not defined")
            return self._df[node.id]
        if isinstance(node, ast.BoolOp):
            return self._eval_boolop(node)
        if isinstance(node, ast.UnaryOp):
            return self._eval_unaryop(node)
        if isinstance(node, ast.BinOp):
            return self._eval_binop(node)
        if isinstance(node, ast.Compare):
            return self._eval_compare(node)
        if isinstance(node, ast.Call):
            return self._eval_call(node)
        raise ValueError(f"Unsupported expression construct: {type(node).__name__}")

    def _eval_boolop(self, node: ast.BoolOp) -> pd.Series:
        acc = _as_bool_series(self._eval_node(node.values[0]), self._df.index)
        for val_node in node.values[1:]:
            rhs = _as_bool_series(self._eval_node(val_node), self._df.index)
            acc = (acc & rhs) if isinstance(node.op, ast.And) else (acc | rhs)
        return acc

    def _eval_unaryop(self, node: ast.UnaryOp) -> Any:
        operand = self._eval_node(node.operand)
        if isinstance(node.op, (ast.Not, ast.Invert)):
            return ~_as_bool_series(operand, self._df.index)
        if isinstance(node.op, ast.UAdd):
            return +operand
        if isinstance(node.op, ast.USub):
            return -operand
        raise ValueError(f"Unsupported unary operator: {type(node.op).__name__}")

    def _eval_binop(self, node: ast.BinOp) -> Any:
        fn = _BIN_OPS.get(type(node.op))
        if fn is None:
            raise ValueError(f"Unsupported binary operator: {type(node.op).__name__}")
        left = self._eval_node(node.left)
        right = self._eval_node(node.right)
        if isinstance(node.op, (ast.BitAnd, ast.BitOr)):
            left = _as_bool_series(left, self._df.index)
            right = _as_bool_series(right, self._df.index)
        return fn(left, right)

    def _eval_compare(self, node: ast.Compare) -> pd.Series:
        left = self._eval_node(node.left)
        acc: pd.Series | None = None
        for op, comp_node in zip(node.ops, node.comparators, strict=True):
            if isinstance(op, (ast.In, ast.NotIn)):
                if not isinstance(comp_node, (ast.List, ast.Tuple, ast.Set)):
                    raise ValueError("'in' / 'not in' requires a literal list, tuple, or set")
                items = [self._eval_literal(elt) for elt in comp_node.elts]
                if not isinstance(left, pd.Series):
                    raise ValueError("'in' / 'not in' left operand must be a column expression")
                part = left.isin(items)
                if isinstance(op, ast.NotIn):
                    part = ~part
                right: Any = items
            else:
                fn = _CMP_OPS.get(type(op))
                if fn is None:
                    raise ValueError(f"Unsupported comparison operator: {type(op).__name__}")
                right = self._eval_node(comp_node)
                part = _as_bool_series(fn(left, right), self._df.index)
            acc = part if acc is None else (acc & part)
            left = right
        assert acc is not None  # noqa: S101
        return acc

    def _eval_literal(self, node: ast.AST) -> Any:
        if isinstance(node, ast.Constant) and (
            node.value is None or isinstance(node.value, (bool, int, float, str))
        ):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            inner = self._eval_literal(node.operand)
            if isinstance(inner, (int, float)) and not isinstance(inner, bool):
                return +inner if isinstance(node.op, ast.UAdd) else -inner
        raise ValueError("Membership lists may contain scalar literals only")

    def _eval_call(self, node: ast.Call) -> Any:
        if node.keywords:
            raise ValueError("Keyword arguments are not allowed in business rule expressions")
        if isinstance(node.func, ast.Attribute):
            return self._eval_method_call(node)
        if isinstance(node.func, ast.Name):
            return self._eval_func_call(node.func.id, node.args)
        raise ValueError("Unsupported call expression")

    def _eval_method_call(self, node: ast.Call) -> pd.Series:
        assert isinstance(node.func, ast.Attribute)  # noqa: S101
        if node.func.attr not in _NULL_METHODS or node.args:
            raise ValueError(f"Unsupported method call: .{node.func.attr}()")
        target = self._eval_node(node.func.value)
        if not isinstance(target, pd.Series):
            raise ValueError(f".{node.func.attr}() must be called on a column expression")
        return target.isna() if node.func.attr in {"isnull", "isna"} else target.notna()

    def _eval_func_call(self, fname: str, raw_args: list[ast.expr]) -> Any:
        if fname == "col":
            if len(raw_args) != 1 or not isinstance(raw_args[0], ast.Constant) or not isinstance(raw_args[0].value, str):
                raise ValueError("col() requires a single string literal column name")
            col_name = raw_args[0].value
            if col_name not in self._df.columns:
                raise NameError(f"name {col_name!r} is not defined")
            return self._df[col_name]
        args = [self._eval_node(a) for a in raw_args]
        if fname in _NULL_METHODS and len(args) == 1 and isinstance(args[0], pd.Series):
            return args[0].isna() if fname in {"isnull", "isna"} else args[0].notna()
        if fname == "abs" and len(args) == 1:
            return abs(args[0])
        if fname == "coalesce" and len(args) >= 2:
            out = args[0] if isinstance(args[0], pd.Series) else pd.Series(args[0], index=self._df.index)
            for fallback in args[1:]:
                out = out.combine_first(
                    fallback if isinstance(fallback, pd.Series) else pd.Series(fallback, index=self._df.index)
                )
            return out
        raise ValueError(f"Unsupported function call: {fname}()")


def _exempt_rows(df: pd.DataFrame, rule: BusinessRule, contract: DataContract) -> pd.Series | None:
    """Rows the rule does not apply to: a soft rule's overridden rows, and
    rows of months in which the rule is not in force. None if there are none."""
    exempt: pd.Series | None = None
    if rule.override_column is not None:
        exempt = df[rule.override_column].fillna(False).astype(bool)
    if rule.effective_from or rule.effective_to:
        column = contract.periods.column if contract.periods else None
        if column is None or column not in df.columns:
            raise ValueError("effective_from/effective_to need a `periods` section and its period column")
        from akad.rules.context import to_month_start

        first_day = to_month_start(df[column])
        last_day = first_day + pd.offsets.MonthEnd(0)
        out_of_force = pd.Series(False, index=df.index)
        if rule.effective_from:
            out_of_force |= last_day < pd.Timestamp(rule.effective_from)
        if rule.effective_to:
            out_of_force |= first_day > pd.Timestamp(rule.effective_to)
        exempt = out_of_force if exempt is None else (exempt | out_of_force)
    return exempt


class BusinessRuleValidator(Validator):
    """Evaluates cross-column/conditional rules expressed as boolean expressions —
    e.g. ``status != 'COMPLETED' or ship_date.notnull()`` or ``end_date >= start_date``.

    Expressions are parsed with :mod:`ast` and evaluated against a strict
    whitelist of nodes and helpers (never ``eval()`` or ``df.eval()``).
    Following the NULL rule shared with ``row_rules``, an assertion that
    evaluates to ``NA``/``NaN`` counts as a violation.
    """

    def validate(
        self,
        df: pd.DataFrame,
        contract: DataContract,
        _reader_last_modified: float | None,
        *,
        max_keys: int = 20,
    ) -> list[ClauseResult]:
        """*max_keys* caps the violating keys listed for a rule with a ``key``
        (0 = no cap), as for the rule sections."""
        results: list[ClauseResult] = []
        if df.empty:
            return results

        evaluator = _SafeBusinessExprEvaluator(df)
        for rule in contract.business_rules:
            try:
                missing = [c for c in rule.key or [] if c not in df.columns]
                if missing:
                    raise ValueError(f"key column(s) {missing} not found in dataset")
                mask = evaluator.evaluate(rule.expression)
                satisfied = mask.fillna(False).astype(bool)
                exempt = _exempt_rows(df, rule, contract)
                if exempt is not None:
                    satisfied = satisfied | exempt
            except Exception as exc:
                results.append(_with_source(ClauseResult(
                    clause_type="business_rule.error",
                    clause_target=rule.name,
                    status=ClauseStatus.ERROR,
                    expected="expression to evaluate against every row",
                    observed=f"evaluation failed: {exc}",
                    message=f'Business rule "{rule.name}" failed to evaluate: {exc}',
                ), rule))
                continue

            violations = int((~satisfied).sum())
            suffix = f" — {rule.description}" if rule.description else ""
            result = _with_source(ClauseResult.check(
                "business_rule", rule.name, violations == 0,
                expected="0 violating rows", observed=f"{violations} violating row(s)",
                fail_message=f'Business rule "{rule.name}" violated by {violations} row(s){suffix}',
            ), rule)
            if rule.key:
                result.violating_keys = _violating_keys(df, ~satisfied, rule.key, max_keys)
            results.append(result)

        return results


def _json_value(value: Any) -> Any:
    """A key value as JSON: numpy scalars unwrapped, missing values as None,
    timestamps and dates as ISO text, anything else not JSON-native as str."""
    if value is None or (not isinstance(value, (list, dict)) and pd.isna(value)):
        return None
    if hasattr(value, "item") and not isinstance(value, (str, bytes)):
        value = value.item()
    if isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _violating_keys(df: pd.DataFrame, violated: pd.Series, key: list[str], max_keys: int) -> list[dict[str, Any]]:
    """The distinct key values of the violating rows, sorted, at most
    *max_keys* of them (0 = all). Sorting falls back to the text of the
    values when a key column mixes types."""
    rows = df.loc[violated, key].drop_duplicates()
    try:
        rows = rows.sort_values(key, na_position="last", kind="mergesort")
    except TypeError:
        rows = rows.sort_values(key, key=lambda s: s.astype(str), na_position="last", kind="mergesort")
    if max_keys > 0:
        rows = rows.head(max_keys)
    return [
        {column: _json_value(value) for column, value in zip(key, row, strict=True)}
        for row in rows.itertuples(index=False, name=None)
    ]


def _with_source(result: ClauseResult, rule: BusinessRule) -> ClauseResult:
    """Name the rule and its source clause in the result, if it declares one."""
    if rule.sources:
        result.rule_id = rule.name
        result.source = [s.model_dump(mode="json", exclude_none=True) for s in rule.sources]
    return result
