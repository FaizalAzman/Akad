from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from akad import failed_rows
from akad.models.contract import BusinessRule, DataContract, violation_limits
from akad.models.result import ClauseResult, ClauseStatus, apply_on_fail
from akad.rules.business_expr import BusinessExpressionEvaluator
from akad.rules.expr import Tolerance
from akad.validators.base import Validator
from akad.validators.percent import limit_observed, limit_text, percentage, within_violation_limit

#: Text accepted in an ``override_column`` (case and surrounding spaces ignored).
OVERRIDE_TRUE = frozenset({"true", "yes", "y", "1"})
OVERRIDE_FALSE = frozenset({"false", "no", "n", "0"})


def _flag_code(value: Any) -> int:
    """1 for an override flag that is set, 0 for one that is not, -1 otherwise."""
    if isinstance(value, bool | np.bool_):
        return int(bool(value))
    if isinstance(value, int | float | np.integer | np.floating):
        return int(value) if value in (0, 1) else -1
    if isinstance(value, str):
        text = value.strip().lower()
        if text in OVERRIDE_TRUE:
            return 1
        if text in OVERRIDE_FALSE:
            return 0
    return -1


def _override_flags(series: pd.Series, column: str) -> np.ndarray:
    """True for the rows whose override flag is set.

    A flag is a boolean, the number 1 or 0, or the text true/false, yes/no,
    y/n or 1/0 in any case. A missing value is not an override. Any other
    value raises ``ValueError`` naming its row position, never the value
    itself (it may be sensitive).
    """
    null = np.asarray(series.isna(), dtype=bool)
    if pd.api.types.is_bool_dtype(series.dtype):
        return np.asarray(series.to_numpy(dtype=bool, na_value=False), dtype=bool)
    present = series[~null]
    if pd.api.types.is_numeric_dtype(series.dtype):
        numbers = present.to_numpy(dtype="float64", na_value=np.nan)
        codes = np.where(numbers == 1, 1, np.where(numbers == 0, 0, -1))
    else:
        lookup: dict[Any, int] = {}
        codes_list = []
        for value in present.to_numpy(dtype=object):
            try:
                code = lookup.get(value)
                if code is None:
                    code = lookup[value] = _flag_code(value)
            except TypeError:   # an unhashable value
                code = _flag_code(value)
            codes_list.append(code)
        codes = np.asarray(codes_list, dtype=np.int8)
    flags = np.zeros(len(series), dtype=bool)
    rows = np.flatnonzero(~null)
    bad = rows[codes == -1]
    if len(bad):
        raise ValueError(
            f"override_column {column!r} has {len(bad)} value(s) that are not a recognised flag, "
            f"the first at row position {int(bad[0])} (counting from 0). "
            "Use true/false (a boolean column), yes/no, y/n or 1/0"
        )
    flags[rows[codes == 1]] = True
    return flags


def _exempt_rows(df: pd.DataFrame, rule: BusinessRule, contract: DataContract) -> np.ndarray | None:
    """Rows the rule does not apply to: a soft rule's overridden rows, and
    rows of months in which the rule is not in force. None if there are none."""
    exempt: np.ndarray | None = None
    if rule.override_column is not None:
        if rule.override_column not in df.columns:
            raise ValueError(f"override_column {rule.override_column!r} not found in dataset")
        exempt = _override_flags(df[rule.override_column], rule.override_column)
    if rule.effective_from or rule.effective_to:
        column = contract.periods.column if contract.periods else None
        if column is None or column not in df.columns:
            raise ValueError("effective_from/effective_to need a `periods` section and its period column")
        from akad.rules import grain as grains

        grain = contract.periods.grain if contract.periods else "month"
        # A row whose period is missing or unreadable is never exempt (the
        # engine reports unreadable periods on their own).
        first_day, _ = grains.normalise(df[column], grain)
        ends = {
            pd.Timestamp(start): pd.Timestamp(grains.shift_date(pd.Timestamp(start).date(), grain, 1))
            - pd.Timedelta(days=1)
            for start in first_day.dropna().unique()
        }
        last_day = pd.to_datetime(first_day.map(ends))
        out_of_force = np.zeros(len(df), dtype=bool)
        if rule.effective_from:
            out_of_force |= np.asarray(last_day < pd.Timestamp(rule.effective_from), dtype=bool)
        if rule.effective_to:
            out_of_force |= np.asarray(first_day > pd.Timestamp(rule.effective_to), dtype=bool)
        exempt = out_of_force if exempt is None else (exempt | out_of_force)
    return exempt


class BusinessRuleValidator(Validator):
    """Evaluates cross-column/conditional rules expressed as boolean expressions —
    e.g. ``status != 'COMPLETED' or ship_date.notnull()`` or ``end_date >= start_date``.

    Expressions are parsed with :mod:`ast` and evaluated against a strict
    whitelist of nodes and helpers (never ``eval()`` or ``df.eval()``), see
    :mod:`akad.rules.business_expr`. NULL follows SQL, as in ``row_rules``,
    for every dtype: a row whose expression is NULL counts as a violation.
    A rule's ``tolerance`` rounds and widens its numeric comparisons exactly
    as it does in ``row_rules``.
    An empty dataset gives a SKIPPED clause per rule.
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
            return [
                _with_source(ClauseResult(
                    clause_type="business_rule",
                    clause_target=rule.name,
                    status=ClauseStatus.SKIPPED,
                    expected=_expected(rule),
                    observed={"reason": "0 rows"},
                    message=f'Business rule "{rule.name}" skipped: the dataset has no rows',
                ), rule)
                for rule in contract.business_rules
            ]

        evaluator = BusinessExpressionEvaluator(df)
        for rule in contract.business_rules:
            try:
                missing = [c for c in rule.key or [] if c not in df.columns]
                if missing:
                    raise ValueError(f"key column(s) {missing} not found in dataset")
                tolerance = Tolerance(rule.tolerance.abs, rule.tolerance.round) if rule.tolerance else None
                satisfied = evaluator.satisfied(rule.expression, tolerance)
                exempt = _exempt_rows(df, rule, contract)
                if exempt is not None:
                    satisfied = satisfied | exempt
            except Exception as exc:
                results.append(_with_source(ClauseResult(
                    clause_type="business_rule.error",
                    clause_target=rule.name,
                    status=ClauseStatus.ERROR,
                    expected=_expected(rule),
                    observed={"error": f"evaluation failed: {exc}"},
                    message=f'Business rule "{rule.name}" failed to evaluate: {exc}',
                ), rule))
                continue

            violated = ~satisfied
            violations = int(violated.sum())
            suffix = f" — {rule.description}" if rule.description else ""
            if violation_limits(rule):
                # A limit counts the violating rows against every row checked.
                total = len(df)
                passed = within_violation_limit(violations, total, rule.max_violations, rule.max_violation_percentage)
                observed: dict[str, Any] = limit_observed(violations, total)
                fail_message = (
                    f'Business rule "{rule.name}" violated by {violations} row(s) '
                    f"({percentage(violations, total):.2f}%), more than the "
                    f"{limit_text(rule.max_violations, rule.max_violation_percentage)} allowed{suffix}"
                )
            else:
                passed, observed = violations == 0, {"violating_rows": violations}
                fail_message = f'Business rule "{rule.name}" violated by {violations} row(s){suffix}'
            result = _with_source(ClauseResult.check(
                "business_rule", rule.name, passed,
                expected=_expected(rule), observed=observed, fail_message=fail_message,
            ), rule)
            if rule.key:
                result.violating_keys = _violating_keys(df, violated, rule.key, max_keys)
            failed_rows.record_failing(result, violated)
            results.extend(apply_on_fail([result], rule.on_fail))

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


def _violating_keys(df: pd.DataFrame, violated: np.ndarray | pd.Series, key: list[str], max_keys: int) -> list[dict[str, Any]]:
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


def _expected(rule: BusinessRule) -> dict[str, Any]:
    """``expected`` of every clause of *rule*: no violating row and the
    expression, plus the rule's violation limit if it sets one."""
    return {"violating_rows": 0, "assertion": rule.expression, **violation_limits(rule)}


def _with_source(result: ClauseResult, rule: BusinessRule) -> ClauseResult:
    """Name the rule and its source clause in the result, if it declares one."""
    if rule.sources:
        result.rule_id = rule.name
        result.source = [s.model_dump(mode="json", exclude_none=True) for s in rule.sources]
    return result
