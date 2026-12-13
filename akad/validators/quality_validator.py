from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus
from akad.validators.base import Validator
from akad.validators.percent import percentage, reported, within_percentage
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
            if rule.column not in df.columns:
                results.append(ClauseResult(
                    clause_type="quality",
                    clause_target=rule.column,
                    status=ClauseStatus.FAIL,
                    expected={"present": True},
                    observed={"present": False},
                    message=f'Quality rule failed: column "{rule.column}" not found',
                ))
                continue

            col = stats.get(rule.column)
            if col is None:
                col = stats[rule.column] = ColumnStats(df[rule.column])
            total = col.total
            if total == 0:
                results.append(ClauseResult(
                    clause_type="quality",
                    clause_target=rule.column,
                    status=ClauseStatus.SKIPPED,
                    expected={"present": True},
                    observed={"reason": "0 rows"},
                    message=f'Quality rule skipped: column "{rule.column}" has 0 rows',
                ))
                continue

            if rule.max_null_percentage is not None:
                nulls = col.nulls
                null_pct = percentage(nulls, total)
                results.append(ClauseResult.check(
                    "quality.null_percentage", rule.column,
                    within_percentage(nulls, total, rule.max_null_percentage),
                    expected={"max_percentage": rule.max_null_percentage},
                    observed={"percentage": reported(null_pct), "count": nulls, "total": total},
                    fail_message=f'Column "{rule.column}" null rate {null_pct:.2f}% exceeds {rule.max_null_percentage}%',
                ))

            if rule.max_duplicate_percentage is not None:
                non_null_dups = col.non_null_duplicates
                dup_pct = percentage(non_null_dups, total)
                results.append(ClauseResult.check(
                    "quality.duplicate_percentage", rule.column,
                    within_percentage(non_null_dups, total, rule.max_duplicate_percentage),
                    expected={"max_percentage": rule.max_duplicate_percentage},
                    observed={"percentage": reported(dup_pct), "count": non_null_dups, "total": total},
                    fail_message=f'Column "{rule.column}" duplicate rate {dup_pct:.2f}% exceeds {rule.max_duplicate_percentage}%',
                ))

            if rule.min_value is not None:
                results.append(_check_bound(col, rule.column, rule.min_value, is_min=True))

            if rule.max_value is not None:
                results.append(_check_bound(col, rule.column, rule.max_value, is_min=False))

        return results


def _check_bound(col: ColumnStats, column: str, bound: float, *, is_min: bool) -> ClauseResult:
    clause_type = "quality.min_value" if is_min else "quality.max_value"
    key = "min" if is_min else "max"
    if col.nulls == col.total:
        return ClauseResult(
            clause_type=clause_type,
            clause_target=column,
            status=ClauseStatus.SKIPPED,
            expected={key: bound},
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
    except TypeError as exc:
        return ClauseResult(
            clause_type=clause_type,
            clause_target=column,
            status=ClauseStatus.ERROR,
            expected={key: bound},
            observed={"error": f"incomparable column dtype ({col.series.dtype})"},
            message=f'Column "{column}" cannot be compared with numeric bound {bound}: {exc}',
        )
    verb = "min value" if is_min else "max value"
    relation = "is below" if is_min else "exceeds"
    return ClauseResult.check(
        clause_type, column, passed,
        expected={key: bound}, observed={key: obs},
        fail_message=f'Column "{column}" {verb} {obs} {relation} {bound}',
    )
