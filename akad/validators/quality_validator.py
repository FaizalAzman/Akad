from __future__ import annotations

import math
from functools import partial
from typing import Any

import numpy as np
import pandas as pd

from akad import failed_rows
from akad.models.contract import DataContract, QualityRule, violation_limits
from akad.models.result import ClauseResult, ClauseStatus, apply_on_fail
from akad.validators.base import Validator
from akad.validators.percent import (
    limit_observed,
    limit_text,
    percentage,
    reported,
    within_percentage,
    within_violation_limit,
)
from akad.validators.schema_validator import first_occurrences


class ColumnStats:
    """The quality statistics of one column, each computed at most once and
    without copying the column: several rules (and several fields of one
    rule) read the same null count.

    ``non_null_duplicates`` is the number of non-null values that repeat an
    earlier one, i.e. ``series.dropna().duplicated().sum()``, computed as
    (non-null count - distinct non-null values) from one hash pass."""

    def __init__(self, series: pd.Series) -> None:
        self.series = series
        self.total = len(series)
        self._nulls: int | None = None
        self._duplicates: int | None = None

    @property
    def nulls(self) -> int:
        if self._nulls is None:
            self._nulls = int(self.series.isna().sum())
        return self._nulls

    @property
    def non_null_duplicates(self) -> int:
        if self._duplicates is None:
            s = self.series
            if isinstance(s.dtype, np.dtype) and s.dtype.kind == "f":
                # NaN is the only null of a NumPy float column, and duplicated()
                # treats every NaN as one value: of the nulls, all but the first
                # are counted as duplicates.
                self._duplicates = int(s.duplicated().sum()) - max(self.nulls - 1, 0)
            else:
                self._duplicates = (self.total - self.nulls) - int(s.nunique(dropna=True))
        return self._duplicates

    def extreme(self, *, is_min: bool) -> Any:
        """The smallest or largest non-null value. Raises TypeError if the
        values cannot be ordered."""
        s = self.series
        if s.dtype == object:
            # Python objects: compare only the non-null ones, as min() over a
            # column holding None would fail.
            s = s.dropna()
        return s.min() if is_min else s.max()

    def outside(self, bound: float, *, is_min: bool) -> int:
        """The non-null values below *bound* (``is_min``) or above it.
        Integer columns are compared exactly, also beyond 2**53. Raises
        TypeError if the values cannot be compared with a number."""
        return int(self.outside_mask(bound, is_min=is_min).sum())

    def outside_mask(self, bound: float, *, is_min: bool) -> np.ndarray:
        """True for each row whose non-null value is below *bound*
        (``is_min``) or above it, compared as :meth:`outside` compares."""
        s = self.series
        present = np.asarray(s.notna(), dtype=bool)
        values = s[present] if s.dtype == object else s
        if pd.api.types.is_integer_dtype(values.dtype) and math.isfinite(bound):
            # v < 2.5 is v < 3 for an integer v. Compare with a Python int,
            # which NumPy does exactly, instead of rounding v to a float.
            if is_min:
                threshold = math.ceil(bound)
                if threshold > _INT64_MAX:
                    return present
                mask = values < max(threshold, _INT64_MIN)
            else:
                threshold = math.floor(bound)
                if threshold < _INT64_MIN:
                    return present
                mask = values > min(threshold, _INT64_MAX)
        else:
            mask = (values < bound) if is_min else (values > bound)
        found = np.asarray(pd.Series(mask, copy=False).fillna(False), dtype=bool)
        if s.dtype == object:
            full = np.zeros(len(s), dtype=bool)
            full[present] = found
            return full
        return found & present

    def repeated_rows(self) -> pd.Series:
        """True for each row whose non-null value occurs more than once."""
        return self.series.duplicated(keep=False) & self.series.notna()


_INT64_MIN, _INT64_MAX = -(2**63), 2**63 - 1


class QualityValidator(Validator):
    def validate(
        self,
        df: pd.DataFrame,
        contract: DataContract,
        _reader_last_modified: float | None,
    ) -> list[ClauseResult]:
        results: list[ClauseResult] = []
        # Repeated column names are reported by SchemaValidator; check the first.
        df = first_occurrences(df)
        stats: dict[str, ColumnStats] = {}

        for rule in contract.quality:
            results.extend(apply_on_fail(_rule_results(df, rule, stats), rule.on_fail))

        return results


def _rule_results(df: pd.DataFrame, rule: QualityRule, stats: dict[str, ColumnStats]) -> list[ClauseResult]:
    """The clauses of one quality entry; *stats* is shared by the entries."""
    if rule.column not in df.columns:
        return [ClauseResult(
            clause_type="quality",
            clause_target=rule.column,
            status=ClauseStatus.FAIL,
            expected={"present": True},
            observed={"present": False},
            message=f'Quality rule failed: column "{rule.column}" not found',
        )]

    col = stats.get(rule.column)
    if col is None:
        col = stats[rule.column] = ColumnStats(df[rule.column])
    total = col.total
    if total == 0:
        return [ClauseResult(
            clause_type="quality",
            clause_target=rule.column,
            status=ClauseStatus.SKIPPED,
            expected={"present": True},
            observed={"reason": "0 rows"},
            message=f'Quality rule skipped: column "{rule.column}" has 0 rows',
        )]

    results: list[ClauseResult] = []
    if rule.max_null_percentage is not None:
        nulls = col.nulls
        null_pct = percentage(nulls, total)
        null_result = ClauseResult.check(
            "quality.null_percentage", rule.column,
            within_percentage(nulls, total, rule.max_null_percentage),
            expected={"max_percentage": rule.max_null_percentage},
            observed={"percentage": reported(null_pct), "count": nulls, "total": total},
            fail_message=f'Column "{rule.column}" null rate {null_pct:.2f}% exceeds {rule.max_null_percentage}%',
        )
        results.append(null_result)
        # Over the threshold, the rows counted towards it: every null.
        failed_rows.record_failing(null_result, col.series.isna)

    if rule.max_duplicate_percentage is not None:
        non_null_dups = col.non_null_duplicates
        dup_pct = percentage(non_null_dups, total)
        dup_result = ClauseResult.check(
            "quality.duplicate_percentage", rule.column,
            within_percentage(non_null_dups, total, rule.max_duplicate_percentage),
            expected={"max_percentage": rule.max_duplicate_percentage},
            observed={"percentage": reported(dup_pct), "count": non_null_dups, "total": total},
            fail_message=f'Column "{rule.column}" duplicate rate {dup_pct:.2f}% exceeds {rule.max_duplicate_percentage}%',
        )
        results.append(dup_result)
        # Over the threshold, every row of a repeated non-null value, the
        # first one too: Akad cannot tell which of them is right.
        failed_rows.record_failing(dup_result, col.repeated_rows)

    for bound, is_min in ((rule.min_value, True), (rule.max_value, False)):
        if bound is not None:
            bound_result = _check_bound(col, rule, bound, is_min=is_min)
            results.append(bound_result)
            failed_rows.record_failing(bound_result, partial(_outside_rows, col, bound_result, bound, is_min))

    return results


def _outside_rows(col: ColumnStats, result: ClauseResult, bound: float, is_min: bool) -> np.ndarray | None:
    """The rows beyond *bound*, or None (recorded as an error) if the values
    cannot be compared with it."""
    try:
        return col.outside_mask(bound, is_min=is_min)
    except (TypeError, ValueError) as exc:
        failed_rows.record_error(result, f"the values cannot be compared with {bound}: {exc}")
        return None


def _check_bound(col: ColumnStats, rule: QualityRule, bound: float, *, is_min: bool) -> ClauseResult:
    """``quality.min_value`` / ``quality.max_value``. Without a violation
    limit, the column's extreme is compared with *bound*; with one, the
    values beyond *bound* are counted and must be within the limit."""
    column = rule.column
    clause_type = "quality.min_value" if is_min else "quality.max_value"
    key = "min" if is_min else "max"
    limits = violation_limits(rule)
    if col.nulls == col.total:
        return ClauseResult(
            clause_type=clause_type,
            clause_target=column,
            status=ClauseStatus.SKIPPED,
            expected={key: bound, **limits},
            observed={"reason": "all values are null"},
            message=f'Column "{column}" has no non-null values to check {clause_type}',
        )
    try:
        obs = col.extreme(is_min=is_min)
        if isinstance(obs, np.integer):
            # Compare as a Python int: int-to-float comparison is exact there,
            # while NumPy rounds an int64 above 2**53 to the nearest float first.
            obs = int(obs)
        passed = bool(obs >= bound) if is_min else bool(obs <= bound)
        beyond = col.outside(bound, is_min=is_min) if limits else 0
    except TypeError as exc:
        return ClauseResult(
            clause_type=clause_type,
            clause_target=column,
            status=ClauseStatus.ERROR,
            expected={key: bound, **limits},
            observed={"error": f"incomparable column dtype ({col.series.dtype})"},
            message=f'Column "{column}" cannot be compared with numeric bound {bound}: {exc}',
        )
    if limits:
        where = "below the min value" if is_min else "above the max value"
        return ClauseResult.check(
            clause_type, column,
            within_violation_limit(beyond, col.total, rule.max_violations, rule.max_violation_percentage),
            expected={key: bound, **limits}, observed={key: obs, **limit_observed(beyond, col.total)},
            fail_message=(
                f'Column "{column}" has {beyond} row(s) ({percentage(beyond, col.total):.2f}%) {where} {bound}, '
                f"more than the {limit_text(rule.max_violations, rule.max_violation_percentage)} allowed"
            ),
        )
    verb, relation = ("min value", "is below") if is_min else ("max value", "exceeds")
    return ClauseResult.check(
        clause_type, column, passed,
        expected={key: bound}, observed={key: obs},
        fail_message=f'Column "{column}" {verb} {obs} {relation} {bound}',
    )
