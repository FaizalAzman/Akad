"""Distribution checks: statistics of whole columns (``distribution`` in a contract).

Each statistic is computed with PyArrow compute (a core dependency, so no
DuckDB is needed) on the batch the row-level checks see. A numeric column is
handed to Arrow without copying its values (pandas NaN becomes Arrow NULL
through a validity bitmap), and the statistics of one column are each one
vectorised pass over it; a column is converted once however many checks use
it. Distinct counts use pandas' hash pass on the column itself.

Semantics, as SQL aggregates: NULL and NaN are ignored; a column with no
non-null value has no statistic, so every bound on it fails (fail-closed).
``stddev`` is the sample standard deviation (ddof = 1, DuckDB's
``stddev_samp``), undefined below two values. Quantiles use linear
interpolation between the two nearest values (numpy's ``linear``, DuckDB's
``quantile_cont``, pandas' ``Series.quantile``). The sum of an integer column
is exact (no int64 overflow) and its mean is that exact sum divided by the
count. PSI is ``sum((a - e) * ln(a / e))`` over the bins, with each share
below :data:`~akad.models.contract.PSI_EPSILON` counted as that value.

These checks describe a column as a whole: they name no rows, so
:meth:`akad.DataContractValidator.split` and the failed-row export leave them
to the result ("not a row-level check").
"""
from __future__ import annotations

import math
from collections.abc import Callable
from fractions import Fraction
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as _pc

from akad.models.contract import (
    PSI_EPSILON,
    DataContract,
    DistributionCheck,
    PsiSpec,
    StatBounds,
    quantile_level,
)
from akad.models.result import ClauseResult, ClauseStatus, apply_on_fail
from akad.validators.base import Validator
from akad.validators.schema_validator import first_occurrences

# pyarrow.compute builds its functions at import time, so type checkers cannot see them.
pc: Any = _pc

_INT64_MAX = 2**63 - 1
_UINT64_MAX = 2**64 - 1


class _NotComputableError(Exception):
    """The statistic cannot be computed for this column (wrong type, unhashable values)."""


class _Column:
    """The statistics of one column, each computed at most once."""

    def __init__(self, series: pd.Series) -> None:
        self.series = series
        self.total = len(series)
        self._non_null: int | None = None
        self._numeric: pa.Array | pa.ChunkedArray | None = None
        self._cache: dict[str, Any] = {}

    @property
    def non_null(self) -> int:
        if self._non_null is None:
            self._non_null = int(self.series.count())
        return self._non_null

    def numeric(self) -> pa.Array | pa.ChunkedArray:
        """The column as an Arrow integer, floating or decimal array, NaN as NULL."""
        if self._numeric is None:
            s = self.series
            dtype = s.dtype
            if pd.api.types.is_bool_dtype(dtype) or not (pd.api.types.is_numeric_dtype(dtype) or s.dtype.kind == "O"):
                raise _NotComputableError(f"the column is not numeric (dtype {dtype})")
            try:
                arr = pa.array(s, from_pandas=True)
            except (pa.ArrowException, TypeError, ValueError) as exc:
                raise _NotComputableError(f"the column is not numeric (dtype {dtype}): {exc}") from exc
            type_ = arr.type
            if not (pa.types.is_integer(type_) or pa.types.is_floating(type_) or pa.types.is_decimal(type_)):
                raise _NotComputableError(f"the column is not numeric (values of type {type_})")
            if pa.types.is_floating(type_) and pc.any(pc.is_nan(arr)).as_py():
                # pandas reads NaN as a missing value; so do these statistics.
                arr = pc.if_else(pc.is_nan(arr), pa.scalar(None, type_), arr)
            self._numeric = arr
        return self._numeric

    def _cached(self, key: str, compute: Callable[[], Any]) -> Any:
        if key not in self._cache:
            self._cache[key] = compute()
        return self._cache[key]

    def _count(self) -> int:
        arr = self.numeric()
        return int(len(arr) - arr.null_count)

    def _as_float(self) -> pa.Array | pa.ChunkedArray:
        """Integers and floats as they are (Arrow's kernels take both), decimals as float64."""
        arr = self.numeric()
        return arr.cast(pa.float64()) if pa.types.is_decimal(arr.type) else arr

    def sum(self) -> int | float | None:
        value: int | float | None = self._cached("sum", self._sum)
        return value

    def _sum(self) -> int | float | None:
        arr = self.numeric()
        count = self._count()
        if count == 0:
            return None
        if pa.types.is_integer(arr.type):
            return _exact_int_sum(arr, count)
        value = pc.sum(arr).as_py()
        return None if value is None else float(value)

    def mean(self) -> float | None:
        value: float | None = self._cached("mean", self._mean)
        return value

    def _mean(self) -> float | None:
        arr = self.numeric()
        count = self._count()
        if count == 0:
            return None
        if pa.types.is_integer(arr.type):
            total = self.sum()
            return None if total is None else int(total) / count   # correctly rounded, any size
        value = pc.mean(self._as_float()).as_py()
        return None if value is None else float(value)

    def stddev(self) -> float | None:
        def compute() -> float | None:
            if self._count() < 2:
                return None
            value = pc.stddev(self._as_float(), ddof=1).as_py()
            return None if value is None else float(value)
        result: float | None = self._cached("stddev", compute)
        return result

    def quantiles(self, levels: list[float]) -> list[float | None]:
        if self._count() == 0:
            return [None] * len(levels)
        values = pc.quantile(self._as_float(), q=levels, interpolation="linear").to_pylist()
        return [None if v is None else float(v) for v in values]

    def distinct(self) -> int:
        def compute() -> int:
            try:
                return int(self.series.nunique(dropna=True))
            except TypeError as exc:
                raise _NotComputableError(f"the values cannot be counted as distinct values: {exc}") from exc
        return int(self._cached("distinct", compute))


def _exact_int_sum(arr: pa.Array | pa.ChunkedArray, count: int) -> int:
    """The exact sum of a non-empty integer array. Arrow's int64 sum wraps
    around on overflow, so a sum that could overflow is taken in decimal."""
    extremes = pc.min_max(arr)
    low, high = extremes["min"].as_py(), extremes["max"].as_py()
    biggest = max(abs(low), abs(high))
    limit = _UINT64_MAX if pa.types.is_unsigned_integer(arr.type) else _INT64_MAX
    if biggest * count <= limit:
        return int(pc.sum(arr).as_py())
    return int(pc.sum(arr.cast(pa.decimal128(38, 0))).as_py())


class DistributionValidator(Validator):
    """Runs the ``distribution`` section. A contract without one costs nothing."""

    def validate(
        self,
        df: pd.DataFrame,
        contract: DataContract,
        _reader_last_modified: float | None,
    ) -> list[ClauseResult]:
        if not contract.distribution:
            return []
        df = first_occurrences(df)
        columns: dict[str, _Column] = {}
        results: list[ClauseResult] = []
        for check in contract.distribution:
            results.extend(apply_on_fail(_check_results(df, check, columns), check.on_fail))
        return results


def _check_results(df: pd.DataFrame, check: DistributionCheck, columns: dict[str, _Column]) -> list[ClauseResult]:
    """The clauses of one ``distribution`` entry; *columns* is shared by the entries."""
    name = check.column
    if name not in df.columns:
        return [ClauseResult(
            clause_type="distribution",
            clause_target=name,
            status=ClauseStatus.FAIL,
            expected={"present": True},
            observed={"present": False},
            message=f'Distribution check failed: column "{name}" not found',
        )]
    col = columns.get(name)
    if col is None:
        col = columns[name] = _Column(df[name])

    results: list[ClauseResult] = []
    for metric in ("mean", "stddev"):
        bounds = getattr(check, metric)
        if bounds is not None:
            results.append(_bounded(col, name, metric, metric, bounds, getattr(col, metric)))
    if check.quantiles is not None:
        results.extend(_quantile_results(col, name, check.quantiles))
    if check.distinct_count is not None:
        results.append(_bounded(
            col, name, "distinct_count", "distinct_count", check.distinct_count,
            lambda: None if col.non_null == 0 else col.distinct(),   # no data, no statistic (not 0)
        ))
    if check.distinct_ratio is not None:
        results.append(_distinct_ratio(col, name, check.distinct_ratio))
    if check.sum is not None:
        results.append(_bounded(col, name, "sum", "sum", check.sum, col.sum))
    if check.psi is not None:
        results.append(_psi_result(col, name, check.psi))
    return results


def _observed(col: _Column, metric: str, value: Any, non_null: int | None = None) -> dict[str, Any]:
    """The ``observed`` of a distribution clause. ``metric`` and ``value``
    are stable keys that later runs (baselines) can read."""
    return {
        "metric": metric,
        "value": value,
        "non_null": col.non_null if non_null is None else non_null,
        "total": col.total,
    }


def _within(value: Any, bounds: StatBounds) -> bool:
    """True if *value* lies inside the inclusive *bounds*. No value (no
    non-null data) and NaN never pass."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return False
    return (bounds.min is None or value >= bounds.min) and (bounds.max is None or value <= bounds.max)


def _range_text(bounds: StatBounds) -> str:
    if bounds.min is not None and bounds.max is not None:
        return f"between {bounds.min} and {bounds.max}"
    return f">= {bounds.min}" if bounds.min is not None else f"<= {bounds.max}"


def _error(clause_type: str, column: str, expected: dict[str, Any], what: str, exc: Exception) -> ClauseResult:
    return ClauseResult(
        clause_type=clause_type,
        clause_target=column,
        status=ClauseStatus.ERROR,
        expected=expected,
        observed={"error": str(exc)},
        message=f'Column "{column}": cannot compute {what}: {exc}',
    )


def _undefined_reason(col: _Column, metric: str) -> str:
    if col.non_null == 0:
        return "has no non-null values"
    if metric == "stddev":
        return "needs at least two non-null values for a sample standard deviation"
    return "has no value for this statistic"


def _judge(
    col: _Column, column: str, clause_type: str, metric: str, value: Any,
    bounds: StatBounds, expected: dict[str, Any],
) -> ClauseResult:
    if value is None:
        message = f'Column "{column}" {_undefined_reason(col, metric)}: {metric} is undefined, expected {_range_text(bounds)}'
    else:
        message = f'Column "{column}" {metric} {value} is not {_range_text(bounds)}'
    return ClauseResult.check(
        clause_type, column, _within(value, bounds),
        expected=expected, observed=_observed(col, metric, value), fail_message=message,
    )


def _bounded(
    col: _Column, column: str, metric: str, label: str, bounds: StatBounds, compute: Callable[[], Any],
) -> ClauseResult:
    clause_type = f"distribution.{metric}"
    expected = bounds.as_expected()
    try:
        value = compute()
    except _NotComputableError as exc:
        return _error(clause_type, column, expected, label, exc)
    return _judge(col, column, clause_type, label, value, bounds, expected)


def _quantile_results(col: _Column, column: str, quantiles: dict[str, StatBounds]) -> list[ClauseResult]:
    """One ``distribution.quantile`` clause per key, in quantile order; the
    quantiles of the entry are computed in one call."""
    keys = sorted(quantiles, key=quantile_level)
    try:
        values = col.quantiles([quantile_level(k) for k in keys])
    except _NotComputableError as exc:
        return [
            _error("distribution.quantile", column, {"quantile": k, **quantiles[k].as_expected()}, k, exc)
            for k in keys
        ]
    return [
        _judge(col, column, "distribution.quantile", k, v, quantiles[k], {"quantile": k, **quantiles[k].as_expected()})
        for k, v in zip(keys, values, strict=True)
    ]


def _exact(bound: float) -> Fraction:
    # The bound as written in the contract (see akad.validators.percent).
    return Fraction(repr(float(bound)))


def _distinct_ratio(col: _Column, column: str, bounds: StatBounds) -> ClauseResult:
    """Distinct non-null values over non-null values, compared exactly."""
    clause_type = "distribution.distinct_ratio"
    expected = bounds.as_expected()
    try:
        distinct = col.distinct()
    except _NotComputableError as exc:
        return _error(clause_type, column, expected, "distinct_ratio", exc)
    if col.non_null == 0:
        return _judge(col, column, clause_type, "distinct_ratio", None, bounds, expected)
    ratio = Fraction(distinct, col.non_null)
    passed = (bounds.min is None or ratio >= _exact(bounds.min)) and (bounds.max is None or ratio <= _exact(bounds.max))
    value = distinct / col.non_null
    return ClauseResult.check(
        clause_type, column, passed,
        expected=expected, observed=_observed(col, "distinct_ratio", value),
        fail_message=(
            f'Column "{column}" distinct_ratio {value:.6g} ({distinct} distinct of {col.non_null} non-null values) '
            f"is not {_range_text(bounds)}"
        ),
    )


# ─── PSI ─────────────────────────────────────────────────────────────────────

def psi_value(actual: list[int], outside: int, expected: list[float]) -> float:
    """PSI of the bin counts *actual* (plus *outside* values in no bin, whose
    expected share is 0) against the *expected* shares. Shares below
    :data:`PSI_EPSILON` count as that value. At least one count must be positive."""
    n = sum(actual) + outside
    pairs = [(count / n, share) for count, share in zip(actual, expected, strict=True)]
    if outside:
        pairs.append((outside / n, 0.0))
    total = 0.0
    for a, e in pairs:
        a, e = max(a, PSI_EPSILON), max(e, PSI_EPSILON)
        total += (a - e) * math.log(a / e)
    return total


def _bin_counts(col: _Column, spec: PsiSpec) -> tuple[list[int], int]:
    """(count per reference bin, non-null values in no bin)."""
    if spec.edges is not None:
        floats = col.numeric().cast(pa.float64())
        values = np.asarray(floats.drop_null(), dtype=float)
        edges = np.asarray(spec.edges, dtype=float)
        bins = len(edges) - 1
        index = np.searchsorted(edges, values, side="right") - 1
        index[values == edges[-1]] = bins - 1      # the last bin holds its right edge
        inside = (index >= 0) & (index < bins)
        counts = np.bincount(index[inside], minlength=bins)
        return [int(c) for c in counts], int(len(values) - int(inside.sum()))
    categories = spec.categories or []
    try:
        found = col.series.value_counts(dropna=True)
        by_value = dict(zip(found.index.tolist(), found.tolist(), strict=True))
    except TypeError as exc:
        raise _NotComputableError(f"the values cannot be counted per category: {exc}") from exc
    counts = [int(by_value.get(c, 0)) for c in categories]
    return counts, int(sum(found.tolist())) - sum(counts)


def _psi_result(col: _Column, column: str, spec: PsiSpec) -> ClauseResult:
    clause_type = "distribution.psi"
    expected = {"max_psi": spec.max_psi}
    try:
        counts, outside = _bin_counts(col, spec)
    except _NotComputableError as exc:
        return _error(clause_type, column, expected, "psi", exc)
    n = sum(counts) + outside
    if n == 0:
        return ClauseResult.check(
            clause_type, column, False, expected=expected,
            observed={**_observed(col, "psi", None, 0), "proportions": None, "outside": 0},
            fail_message=f'Column "{column}" has no non-null values: psi is undefined, expected <= {spec.max_psi}',
        )
    value = psi_value(counts, outside, spec.proportions or [])
    observed = {
        **_observed(col, "psi", value, n),
        "proportions": [c / n for c in counts],
        "outside": outside,
    }
    beyond = f"; {outside} value(s) lie outside the reference bins" if outside else ""
    return ClauseResult.check(
        clause_type, column, value <= spec.max_psi, expected=expected, observed=observed,
        fail_message=f'Column "{column}" psi {value:.6g} exceeds {spec.max_psi}{beyond}',
    )
