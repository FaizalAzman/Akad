"""The ``quality`` section: shares of nulls and repeats, value bounds and,
since 3.4.0, row-level checks of each non-null value (``pattern``,
``min_length``, ``max_length``, ``unique``, ``precision`` / ``scale``).

The row-level checks are vectorised: text checks run ``pyarrow.compute``
(RE2 regular expressions, lengths in Unicode code points), decimal checks
run on Arrow decimals or NumPy arrays. :func:`quality_violation_masks` gives
the violating rows of each row-level check as a boolean mask.
"""
from __future__ import annotations

import heapq
import math
from collections.abc import Callable
from functools import partial
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc

from akad import failed_rows
from akad.models.contract import DataContract, QualityRule, violation_limits
from akad.models.result import ClauseResult, ClauseStatus, apply_on_fail
from akad.rules.business_expr import round_doubles
from akad.rules.regex import full_match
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

#: How many distinct violating values a row-level check lists in ``observed.unexpected``.
SAMPLE_VALUES = 10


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

    results.extend(_row_checks(col, rule))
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


# ─── row-level checks (3.4.0) ────────────────────────────────────────────────

def _arrow_values(series: pd.Series) -> pa.Array:
    """*series* as one Arrow array (NULLs kept, dictionaries decoded).
    Raises TypeError if Arrow cannot read the values as one type."""
    try:
        array = pa.array(series, from_pandas=True)
    except (pa.ArrowInvalid, pa.ArrowTypeError) as exc:
        raise TypeError(f"the values of dtype {series.dtype} are not all of one type") from exc
    if isinstance(array, pa.ChunkedArray):
        array = array.combine_chunks()
    if pa.types.is_dictionary(array.type):
        array = array.dictionary_decode()
    return array


def _text_values(series: pd.Series, check: str) -> pa.Array:
    """*series* as an Arrow text array. Raises TypeError for other values."""
    array = _arrow_values(series)
    if pa.types.is_null(array.type):
        return array.cast(pa.string())
    if pa.types.is_string(array.type) or pa.types.is_large_string(array.type):
        return array
    if hasattr(pa.types, "is_string_view") and pa.types.is_string_view(array.type):
        return array.cast(pa.large_string())
    raise TypeError(f"{check} applies to text columns; this column has dtype {series.dtype}")


def _mask(flags: pa.Array) -> np.ndarray:
    """A boolean Arrow array as a NumPy mask; NULL (a NULL value) is False."""
    return np.asarray(pc.fill_null(flags, False).to_numpy(zero_copy_only=False), dtype=bool)


def pattern_violations(series: pd.Series, pattern: str) -> np.ndarray:
    """True for each non-null value of *series* that does not fully match
    the RE2 *pattern*. Raises TypeError if *series* does not hold text."""
    return _mask(pc.invert(full_match(_text_values(series, "pattern"), pattern)))


def length_violations(series: pd.Series, bound: int, *, is_min: bool) -> np.ndarray:
    """True for each non-null value shorter than *bound* (``is_min``) or
    longer than it, counted in characters (Unicode code points, not bytes).
    Raises TypeError if *series* does not hold text."""
    lengths = pc.utf8_length(_text_values(series, "min_length" if is_min else "max_length"))
    return _mask(pc.less(lengths, bound) if is_min else pc.greater(lengths, bound))


def duplicate_rows(series: pd.Series) -> np.ndarray:
    """True for each row whose non-null value occurs more than once in *series*
    (every occurrence, the first included)."""
    return np.asarray(ColumnStats(series).repeated_rows(), dtype=bool)


def _decimal_violations(array: pa.Array, precision: int | None, scale: int) -> pa.Array:
    t = array.type
    if scale < t.scale:
        # Truncating towards zero never adds a digit, so the wider type cannot overflow.
        wide_type = pa.decimal128(38, t.scale) if pa.types.is_decimal128(t) else pa.decimal256(76, t.scale)
        wide = array.cast(wide_type)
        bad = pc.not_equal(pc.round(wide, scale, round_mode="towards_zero"), wide)
    else:
        bad = pc.not_equal(array, array)   # nothing to round off: False (NULL for NULL)
    if precision is not None and precision - scale < t.precision - t.scale:
        from decimal import Decimal

        limit = Decimal(10) ** (precision - scale)
        bad = pc.or_(bad, pc.or_(
            pc.greater_equal(array, pa.scalar(limit, t)), pc.less_equal(array, pa.scalar(-limit, t)),
        ))
    return bad


def _integer_violations(array: pa.Array, precision: int | None, scale: int) -> pa.Array:
    bad = pc.not_equal(array, array)   # whole numbers have no digits after the point
    if precision is not None:
        limit = 10 ** (precision - scale)
        info = np.iinfo(array.type.to_pandas_dtype())
        if limit <= info.max:
            bad = pc.greater_equal(array, pa.scalar(limit, array.type))
            if -limit >= info.min:
                bad = pc.or_(bad, pc.less_equal(array, pa.scalar(-limit, array.type)))
    return bad


def _float_violations(array: pa.Array, precision: int | None, scale: int) -> np.ndarray:
    values = array.cast(pa.float64()).to_numpy(zero_copy_only=False)   # NULL is NaN
    present = ~np.isnan(values)
    with np.errstate(all="ignore"):
        # A float has the digits of the decimal it reads back from: the value
        # rounded to `scale` places (as DuckDB's ROUND) must be the value itself.
        ok = np.isfinite(values) & (round_doubles(values, scale) == values)
        if precision is not None:
            ok &= np.abs(values) < 10.0 ** (precision - scale)
    return present & ~ok


def precision_violations(series: pd.Series, precision: int | None, scale: int) -> np.ndarray:
    """True for each non-null value that does not fit ``DECIMAL(precision, scale)``:
    more than *scale* digits after the decimal point, or (with *precision*)
    ``precision - scale`` digits or more before it. Decimal values are checked
    exactly; a float has the digits of the shortest decimal that reads back
    as it (``0.1`` has one); infinity never fits. Raises TypeError for a
    column that does not hold numbers."""
    array = _arrow_values(series)
    t = array.type
    if pa.types.is_null(t):
        return np.zeros(len(series), dtype=bool)
    if pa.types.is_decimal(t):
        return _mask(_decimal_violations(array, precision, scale))
    if pa.types.is_integer(t):
        return _mask(_integer_violations(array, precision, scale))
    if pa.types.is_floating(t):
        return _float_violations(array, precision, scale)
    raise TypeError(f"precision and scale apply to decimal, integer and float columns; this column has dtype {series.dtype}")


def quality_violation_masks(series: pd.Series, rule: QualityRule) -> dict[str, np.ndarray]:
    """The violating rows of each row-level check *rule* sets, by clause
    type (``quality.pattern``, ``quality.min_length``, ``quality.max_length``,
    ``quality.unique``, ``quality.precision``), as boolean masks in the
    position order of *series* (*series* is the rule's column). NULL values
    never violate. For ``quality.unique`` every occurrence of a repeated
    value is marked. Raises TypeError if a check does not apply to the dtype."""
    return {clause_type: compute() for clause_type, compute, _expected in _row_check_specs(series, rule)}


_Spec = tuple[str, Callable[[], np.ndarray], dict[str, Any]]


def _row_check_specs(series: pd.Series, rule: QualityRule) -> list[_Spec]:
    specs: list[_Spec] = []
    if rule.pattern is not None:
        pattern = rule.pattern
        specs.append(("quality.pattern", lambda: pattern_violations(series, pattern), {"pattern": pattern}))
    if rule.min_length is not None:
        low = rule.min_length
        specs.append(("quality.min_length", lambda: length_violations(series, low, is_min=True), {"min_length": low}))
    if rule.max_length is not None:
        high = rule.max_length
        specs.append(("quality.max_length", lambda: length_violations(series, high, is_min=False), {"max_length": high}))
    if rule.unique:
        specs.append(("quality.unique", lambda: duplicate_rows(series), {"unique": True}))
    if rule.scale is not None:
        precision, scale = rule.precision, rule.scale
        specs.append((
            "quality.precision", lambda: precision_violations(series, precision, scale),
            {"precision": precision, "scale": scale},
        ))
    return specs


def _samples(series: pd.Series, mask: np.ndarray) -> list[Any]:
    """Up to :data:`SAMPLE_VALUES` distinct values of the rows of *mask*, in ``str`` order."""
    if not mask.any():
        return []
    values = pd.unique(series[mask]).tolist()
    return heapq.nsmallest(SAMPLE_VALUES, values, key=str)


_FAIL_TEXT = {
    "quality.pattern":    "do not match the pattern {pattern!r}",
    "quality.min_length": "are shorter than {min_length} characters",
    "quality.max_length": "are longer than {max_length} characters",
    "quality.precision":  "do not fit {decimal}",
}


def _row_checks(col: ColumnStats, rule: QualityRule) -> list[ClauseResult]:
    """The clauses of the row-level checks of *rule*. A violation limit
    (``max_violations`` / ``max_violation_percentage``) applies to each check
    but ``unique``, whose share of repeats ``max_duplicate_percentage`` limits."""
    results: list[ClauseResult] = []
    series, column = col.series, rule.column
    limits = violation_limits(rule)
    for clause_type, compute, own in _row_check_specs(series, rule):
        if clause_type == "quality.unique":
            results.append(_unique_result(col, column))
            continue
        expected = {**own, **limits}
        if col.nulls == col.total:
            results.append(ClauseResult(
                clause_type=clause_type,
                clause_target=column,
                status=ClauseStatus.SKIPPED,
                expected=expected,
                observed={"reason": "all values are null"},
                message=f'Column "{column}" has no non-null values to check {clause_type}',
            ))
            continue
        try:
            mask = compute()
        except TypeError as exc:
            results.append(ClauseResult(
                clause_type=clause_type,
                clause_target=column,
                status=ClauseStatus.ERROR,
                expected=expected,
                observed={"error": str(exc)},
                message=f'Column "{column}": {clause_type} could not be checked: {exc}',
            ))
            continue
        count = int(mask.sum())
        decimal = (
            f"DECIMAL({own['precision']}, {own['scale']})" if own.get("precision") is not None
            else f"{own.get('scale')} decimal places"
        )
        text = _FAIL_TEXT[clause_type].format(**own, decimal=decimal)
        observed: dict[str, Any] = {"count": count, "total": col.total, "unexpected": _samples(series, mask)}
        message = f'Column "{column}": {count} of {col.total} row(s) {text}'
        if limits:
            observed.update(limit_observed(count, col.total))
            message += f", more than the {limit_text(rule.max_violations, rule.max_violation_percentage)} allowed"
        result = ClauseResult.check(
            clause_type, column,
            within_violation_limit(count, col.total, rule.max_violations, rule.max_violation_percentage),
            expected=expected, observed=observed, fail_message=message,
        )
        results.append(result)
        failed_rows.record_failing(result, mask)
    return results


def _unique_result(col: ColumnStats, column: str) -> ClauseResult:
    """``unique: true``: no non-null value repeats. The count is that of
    ``max_duplicate_percentage`` (rows that repeat an earlier value)."""
    repeats = col.non_null_duplicates
    samples = _samples(col.series, duplicate_rows(col.series)) if repeats else []
    result = ClauseResult.check(
        "quality.unique", column, repeats == 0,
        expected={"unique": True},
        observed={"count": repeats, "total": col.total, "unexpected": samples},
        fail_message=f'Column "{column}": {repeats} row(s) repeat a non-null value; expected unique values',
    )
    # Every row of a repeated value, the first one too, as for max_duplicate_percentage.
    failed_rows.record_failing(result, col.repeated_rows)
    return result
