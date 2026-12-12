from __future__ import annotations

import time
from datetime import UTC, datetime

import pandas as pd

from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus
from akad.validators.base import Validator


def _parse_timestamps_utc(series: pd.Series, source_tz: str | None) -> pd.Series:
    """Parse *series* into timezone-aware UTC Timestamps.

    When *source_tz* is given, naive timestamps are localized to *source_tz*
    before converting to UTC instead of being assumed UTC.
    """
    if source_tz is None:
        return pd.to_datetime(series, errors="coerce", utc=True)

    if isinstance(series.dtype, pd.DatetimeTZDtype):
        return series.dt.tz_convert("UTC")

    if pd.api.types.is_datetime64_any_dtype(series):
        return series.dt.tz_localize(source_tz, ambiguous="NaT", nonexistent="shift_forward").dt.tz_convert("UTC")

    # Object/string series may contain naive values, tz-aware values, or garbage.
    parsed = pd.to_datetime(series, errors="coerce")
    if isinstance(parsed.dtype, pd.DatetimeTZDtype):
        return parsed.dt.tz_convert("UTC")
    if pd.api.types.is_datetime64_any_dtype(parsed):
        return parsed.dt.tz_localize(source_tz, ambiguous="NaT", nonexistent="shift_forward").dt.tz_convert("UTC")

    # Fallback for mixed naive/tz-aware object values
    converted: list[pd.Timestamp] = []
    for val in series:
        ts = pd.to_datetime(val, errors="coerce")
        if pd.isna(ts):
            converted.append(pd.NaT)
        elif ts.tzinfo is None:
            converted.append(ts.tz_localize(source_tz).tz_convert("UTC"))
        else:
            converted.append(ts.tz_convert("UTC"))
    return pd.Series(converted, index=series.index, dtype="datetime64[ns, UTC]")


class FreshnessValidator(Validator):
    def validate(
        self,
        df: pd.DataFrame,
        contract: DataContract,
        reader_last_modified: float | None,
    ) -> list[ClauseResult]:
        if not contract.freshness:
            return []

        spec = contract.freshness
        now  = time.time()

        if spec.check_column:
            if spec.check_column not in df.columns:
                return [ClauseResult(
                    clause_type="freshness",
                    clause_target=spec.check_column,
                    status=ClauseStatus.FAIL,
                    expected=f'column "{spec.check_column}" present for freshness check',
                    observed="column missing",
                    message=f'Freshness check_column "{spec.check_column}" not found in dataset',
                )]

            parsed = _parse_timestamps_utc(df[spec.check_column], spec.timezone).dropna()
            if parsed.empty:
                return [ClauseResult(
                    clause_type="freshness",
                    clause_target=spec.check_column,
                    status=ClauseStatus.ERROR,
                    expected=f"age <= {spec.max_age_hours}h",
                    observed="no parseable date values",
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
                    expected=f"age <= {spec.max_age_hours}h (no future timestamps beyond {spec.max_future_skew_minutes}m)",
                    observed=f"all timestamps in future (latest is +{ahead_h:.1f}h ahead)",
                    message=f'Column "{spec.check_column}" contains only future-dated timestamps (+{ahead_h:.1f}h ahead of now)',
                )]

            last_ts = non_future.max().timestamp()
            method  = f"max({spec.check_column})"
        elif reader_last_modified is not None:
            last_ts = reader_last_modified
            method  = "file last-modified time"
        else:
            return [ClauseResult(
                clause_type="freshness",
                clause_target=None,
                status=ClauseStatus.ERROR,
                expected=f"age <= {spec.max_age_hours}h",
                observed="could not determine last update time",
                message="No check_column and no file modification time available",
            )]

        age_hours = (now - last_ts) / 3600

        return [ClauseResult.check(
            "freshness", None, age_hours <= spec.max_age_hours,
            expected=f"age <= {spec.max_age_hours}h (via {method})", observed=f"age = {age_hours:.1f}h",
            fail_message=f"Dataset is {age_hours:.1f}h old, exceeds max_age_hours={spec.max_age_hours}",
        )]
