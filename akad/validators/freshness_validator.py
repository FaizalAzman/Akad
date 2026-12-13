"""Freshness: is the newest timestamp (or the file) recent enough?

How ``check_column`` values become UTC instants:

* tz-aware values are converted to UTC; ``timezone`` does not change them.
* naive values are local times in the contract's ``timezone`` (UTC when it is
  not set). A local time that occurs twice (the hour repeated when daylight
  saving time ends) is read as the earlier, daylight-time instant, so the value
  looks older and the check fails closed rather than open. A local time
  that does not exist (the hour skipped when daylight saving time starts) is
  moved forward to the first valid time after the gap. No value is dropped for
  either reason.
* text values are parsed row by row when their formats differ, so every
  parseable value counts. A column may mix naive and tz-aware text.
* numbers are epoch timestamps only when ``unit`` (s, ms, us or ns) is set.
  Without ``unit`` a numeric column is an ERROR, never a date in 1970.
"""
from __future__ import annotations

import numbers
import time
import warnings
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd

from akad.models.contract import DataContract, FreshnessSpec
from akad.models.result import ClauseResult, ClauseStatus, apply_on_fail
from akad.validators.base import Validator
from akad.validators.percent import reported

# Epoch units accepted by ``freshness.unit``, as divisors to seconds.
_UNIT_PER_SECOND = {"s": 1, "ms": 1_000, "us": 1_000_000, "ns": 1_000_000_000}

# Seconds either side of 1970 that every pandas datetime resolution can hold.
_MAX_EPOCH_SECONDS = 9.2e9

# infer_dtype results that cannot contain a number, so need no element scan.
_NON_NUMERIC_INFERRED = frozenset({"string", "datetime", "datetime64", "date", "empty"})


class FreshnessColumnError(ValueError):
    """The check_column cannot be read as timestamps under the contract's settings."""

    def __init__(self, observed: str, message: str) -> None:
        super().__init__(message)
        self.observed = observed
        self.message = message


def _localise_to_utc(values: pd.Series, source_tz: str | None) -> pd.Series:
    """Convert a datetime64 series to UTC at microsecond resolution.

    Naive values are local times in *source_tz* (UTC when None). Ambiguous
    local times take the daylight-time (earlier) instant; nonexistent ones
    shift forward to the first valid time.
    """
    # NumPy-backed copy: pyarrow-backed timestamps reject an array for `ambiguous`.
    values = pd.Series(pd.DatetimeIndex(values), index=values.index)
    if not isinstance(values.dtype, pd.DatetimeTZDtype):
        values = values.dt.tz_localize(
            source_tz or "UTC",
            # True = the DST occurrence, the earlier of the two instants.
            ambiguous=np.ones(len(values), dtype=bool),
            nonexistent="shift_forward",
        )
    return values.dt.tz_convert("UTC").dt.as_unit("us")


def _parse_one(value: object) -> pd.Timestamp | None:
    """Parse one value of any format; None when it is not a timestamp."""
    try:
        with warnings.catch_warnings():
            # pandas 2.2 warns (pandas 3 raises) on unknown zone abbreviations.
            warnings.simplefilter("ignore")
            # pd.Timestamp is ~100x faster per value than scalar pd.to_datetime.
            ts = pd.Timestamp(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if pd.isna(ts):
        return None
    return ts


def _parse_each(values: pd.Series, source_tz: str | None) -> pd.Series:
    """Parse values one by one, so formats and naive/aware may differ per row."""
    aware: dict[object, pd.Timestamp] = {}
    naive_index: list[object] = []
    naive_values: list[pd.Timestamp] = []
    for idx, value in values.items():
        ts = _parse_one(value)
        if ts is None:
            continue
        if ts.tzinfo is None:
            naive_index.append(idx)
            naive_values.append(ts)
        else:
            aware[idx] = ts.tz_convert("UTC")

    out = pd.Series(pd.NaT, index=values.index, dtype="datetime64[us, UTC]")
    if naive_values:
        naive = pd.Series(pd.DatetimeIndex(naive_values), index=naive_index)
        out.loc[naive_index] = _localise_to_utc(naive, source_tz)
    if aware:
        aware_index = list(aware)
        out.loc[aware_index] = pd.DatetimeIndex(list(aware.values())).as_unit("us")
    return out


def _parse_text(values: pd.Series, source_tz: str | None) -> pd.Series:
    """Parse a text/object series to UTC.

    One vectorised pass reads every value in the format pandas infers from the
    first one. Values it cannot read (another format, or a naive/aware mix) are
    then parsed one by one, so a row is only lost when it is not a timestamp.
    """
    try:
        with warnings.catch_warnings():
            # pandas 2.2 warns on mixed offsets and on per-element fallback.
            warnings.simplefilter("ignore")
            fast = pd.to_datetime(values, errors="coerce")
    except (TypeError, ValueError, OverflowError):
        # pandas 3 raises on mixed time zones in one pass.
        fast = None

    if fast is not None and pd.api.types.is_datetime64_any_dtype(fast):
        # copy(): pandas 2.2 treats an accessor result as a view and warns on assignment.
        result = _localise_to_utc(fast, source_tz).copy()
        todo = result.isna() & values.notna()
    else:
        # pandas 2.2 returns an object series for mixed time zones.
        result = pd.Series(pd.NaT, index=values.index, dtype="datetime64[us, UTC]")
        todo = values.notna()
    if todo.any():
        result.loc[todo] = _parse_each(values[todo], source_tz)
    return result


def _parse_epoch(values: pd.Series, unit: str) -> pd.Series:
    """Read numbers (or numeric text) as epoch timestamps in *unit*."""
    numeric = pd.to_numeric(values, errors="coerce")
    seconds = pd.Series(numeric.to_numpy(dtype="float64", na_value=np.nan), index=values.index)
    seconds = seconds / _UNIT_PER_SECOND[unit]
    seconds = seconds.where(seconds.abs() <= _MAX_EPOCH_SECONDS)
    return pd.to_datetime(seconds, unit="s", utc=True, errors="coerce").dt.as_unit("us")


def _holds_numbers(values: pd.Series) -> bool:
    """True when an object/text series contains numeric (non-bool) elements."""
    if pd.api.types.infer_dtype(values, skipna=True) in _NON_NUMERIC_INFERRED:
        return False
    return any(
        isinstance(v, numbers.Number) and not isinstance(v, (bool, np.bool_)) and not pd.isna(v)
        for v in values
    )


def _unit_hint(column: str) -> str:
    return (
        f'If "{column}" holds epoch timestamps, set freshness.unit to s, ms, us or ns; '
        f"otherwise point freshness.check_column at a date or timestamp column."
    )


def _parse_timestamps_utc(series: pd.Series, source_tz: str | None, unit: str | None = None) -> pd.Series:
    """Parse *series* into timezone-aware UTC Timestamps (NaT where unparseable).

    See the module docstring for the rules. Raises FreshnessColumnError when the
    column's type does not fit the settings (numbers without *unit*, booleans,
    or datetimes with *unit*).
    """
    column = "check_column" if series.name is None else str(series.name)
    # Parse on a positional index, so duplicate labels cannot misalign rows.
    parsed = _parse_values(series.reset_index(drop=True), column, source_tz, unit)
    return parsed.set_axis(series.index)


def _parse_values(values: pd.Series, column: str, source_tz: str | None, unit: str | None) -> pd.Series:
    dtype = values.dtype
    is_datetime = pd.api.types.is_datetime64_any_dtype(dtype)
    if pd.api.types.is_bool_dtype(dtype):
        raise FreshnessColumnError(
            "boolean column",
            f'Freshness check_column "{column}" holds boolean values, not dates or timestamps',
        )
    if unit is not None:
        if is_datetime:
            raise FreshnessColumnError(
                f"datetime column with unit={unit}",
                f'Freshness check_column "{column}" already holds datetimes ({dtype}); '
                f"freshness.unit is only for numeric epoch columns, so remove it",
            )
        return _parse_epoch(values, unit)

    if is_datetime:
        return _localise_to_utc(values, source_tz)

    if pd.api.types.is_numeric_dtype(dtype) or _holds_numbers(values):
        raise FreshnessColumnError(
            "numeric values without freshness.unit",
            f'Freshness check_column "{column}" holds numbers ({dtype}), which are not read as dates '
            f"without a unit. {_unit_hint(column)}",
        )
    parsed = _parse_text(values, source_tz)
    is_text = pd.api.types.is_string_dtype(dtype) or pd.api.types.is_object_dtype(dtype)
    if is_text and parsed.isna().all() and pd.to_numeric(values, errors="coerce").notna().any():
        raise FreshnessColumnError(
            "numeric text without freshness.unit",
            f'Freshness check_column "{column}" holds numbers as text and no date values. {_unit_hint(column)}',
        )
    return parsed


class FreshnessValidator(Validator):
    def validate(
        self,
        df: pd.DataFrame,
        contract: DataContract,
        reader_last_modified: float | None,
    ) -> list[ClauseResult]:
        if not contract.freshness:
            return []
        return apply_on_fail(self._check(df, contract.freshness, reader_last_modified), contract.freshness.on_fail)

    def _check(
        self,
        df: pd.DataFrame,
        spec: FreshnessSpec,
        reader_last_modified: float | None,
    ) -> list[ClauseResult]:
        now  = time.time()

        if spec.check_column:
            expected: dict[str, Any] = {
                "max_age_hours": spec.max_age_hours,
                "max_future_skew_minutes": spec.max_future_skew_minutes,
                "via": f"max({spec.check_column})",
            }
            if spec.check_column not in df.columns:
                return [ClauseResult(
                    clause_type="freshness",
                    clause_target=spec.check_column,
                    status=ClauseStatus.FAIL,
                    expected=expected,
                    observed={"age_hours": None, "latest": None},
                    message=f'Freshness check_column "{spec.check_column}" not found in dataset',
                )]

            try:
                parsed = _parse_timestamps_utc(df[spec.check_column], spec.timezone, spec.unit).dropna()
            except FreshnessColumnError as exc:
                return [ClauseResult(
                    clause_type="freshness",
                    clause_target=spec.check_column,
                    status=ClauseStatus.ERROR,
                    expected=expected,
                    observed={"error": exc.observed},
                    message=exc.message,
                )]
            if parsed.empty:
                return [ClauseResult(
                    clause_type="freshness",
                    clause_target=spec.check_column,
                    status=ClauseStatus.ERROR,
                    expected=expected,
                    observed={"error": "no parseable date values"},
                    message=f'Column "{spec.check_column}" has no parseable date values',
                )]

            cutoff = pd.Timestamp(datetime.fromtimestamp(now + spec.max_future_skew_minutes * 60, tz=UTC))
            non_future = parsed[parsed <= cutoff]
            if non_future.empty:
                max_val = parsed.max()
                ahead_h = (max_val.timestamp() - now) / 3600
                return [ClauseResult(
                    clause_type="freshness",
                    clause_target=spec.check_column,
                    status=ClauseStatus.FAIL,
                    expected=expected,
                    observed=_age(now, max_val.timestamp()),
                    message=f'Column "{spec.check_column}" contains only future-dated timestamps (+{ahead_h:.1f}h ahead of now)',
                )]

            last_ts = non_future.max().timestamp()
        elif reader_last_modified is not None:
            last_ts = reader_last_modified
            expected = {"max_age_hours": spec.max_age_hours, "via": _VIA_FILE}
        else:
            return [ClauseResult(
                clause_type="freshness",
                clause_target=None,
                status=ClauseStatus.ERROR,
                expected={"max_age_hours": spec.max_age_hours, "via": _VIA_FILE},
                observed={"error": "could not determine last update time"},
                message="No check_column and no file modification time available",
            )]

        age_hours = (now - last_ts) / 3600

        return [ClauseResult.check(
            "freshness", None, age_hours <= spec.max_age_hours,
            expected=expected, observed=_age(now, last_ts),
            fail_message=f"Dataset is {age_hours:.1f}h old, exceeds max_age_hours={spec.max_age_hours}",
        )]


_VIA_FILE = "file last-modified time"


def _age(now: float, latest: float) -> dict[str, Any]:
    """``observed`` of a freshness clause: the age in hours of the newest
    timestamp (negative when it lies in the future) and that timestamp in UTC."""
    return {
        "age_hours": reported((now - latest) / 3600),
        "latest": datetime.fromtimestamp(latest, tz=UTC).isoformat(),
    }
