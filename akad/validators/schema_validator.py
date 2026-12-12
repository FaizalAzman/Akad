from __future__ import annotations

from datetime import date
from decimal import Decimal

import numpy as np
import pandas as pd
import pyarrow as pa

from akad.models.contract import ColumnType, DataContract
from akad.models.result import ClauseResult, ClauseStatus
from akad.validators.base import Validator


def is_integer_like(s: pd.Series) -> bool:
    """True for real integer dtypes, and for nullable float columns where
    pandas promoted an integer column to float64 solely because of nulls and
    every non-null value is a finite whole number.

    A non-null float64 column (even with whole numbers like ``[1.0, 2.0]``) is
    a genuine float column and returns False.
    """
    if pd.api.types.is_integer_dtype(s):
        return True
    if pd.api.types.is_float_dtype(s) and bool(s.isna().any()):
        non_null = s.dropna()
        return non_null.empty or bool(((non_null % 1) == 0).all())
    return False


def object_values_are(s: pd.Series, types: type | tuple[type, ...]) -> bool:
    """True for an object-dtype column whose every non-null value is an
    instance of *types*. This is how pandas holds Parquet decimal128, date32,
    and nullable bool columns after pyarrow's to_pandas(): as Python objects,
    not a native dtype."""
    if s.dtype != object:
        return False
    return all(isinstance(v, types) for v in s.dropna())


def _is_string_like(s: pd.Series) -> bool:
    if s.dtype == object:
        return object_values_are(s, str)
    return str(s.dtype) in ("string", "str") or bool(pd.api.types.is_string_dtype(s))


def _is_boolean_like(s: pd.Series) -> bool:
    return bool(pd.api.types.is_bool_dtype(s)) or object_values_are(s, bool)


def _is_decimal_like(s: pd.Series) -> bool:
    if object_values_are(s, Decimal):
        return True
    return isinstance(s.dtype, pd.ArrowDtype) and pa.types.is_decimal(s.dtype.pyarrow_dtype)


def _is_date_like(s: pd.Series) -> bool:
    return bool(pd.api.types.is_datetime64_any_dtype(s)) or object_values_are(s, date)


def _is_timestamp_like(s: pd.Series, *, timezone_aware: bool | None = None) -> bool:
    if not pd.api.types.is_datetime64_any_dtype(s):
        return False
    if timezone_aware is None:
        return True
    is_tz = isinstance(s.dtype, pd.DatetimeTZDtype)
    return is_tz if timezone_aware else not is_tz


def _is_array_like(s: pd.Series) -> bool:
    if isinstance(s.dtype, pd.ArrowDtype):
        dt = s.dtype.pyarrow_dtype
        return bool(pa.types.is_list(dt) or pa.types.is_large_list(dt) or pa.types.is_fixed_size_list(dt))
    return object_values_are(s, (list, tuple, np.ndarray))


def _is_struct_like(s: pd.Series) -> bool:
    if isinstance(s.dtype, pd.ArrowDtype):
        dt = s.dtype.pyarrow_dtype
        return bool(pa.types.is_struct(dt) or pa.types.is_map(dt))
    return object_values_are(s, dict)


_TYPE_CHECKS = {
    # pandas 3.x uses StringDtype (str(dtype)=="str"); older uses object dtype
    ColumnType.STRING:    _is_string_like,
    ColumnType.INTEGER:   is_integer_like,
    ColumnType.LONG:      is_integer_like,
    ColumnType.FLOAT:     lambda s: bool(pd.api.types.is_float_dtype(s)),
    ColumnType.BOOLEAN:   _is_boolean_like,
    ColumnType.DATE:      _is_date_like,
    ColumnType.TIMESTAMP: lambda s: _is_timestamp_like(s),
    ColumnType.DECIMAL:   _is_decimal_like,
    ColumnType.ARRAY:     _is_array_like,
    ColumnType.STRUCT:    _is_struct_like,
}


class SchemaValidator(Validator):
    def validate(
        self,
        df: pd.DataFrame,
        contract: DataContract,
        _reader_last_modified: float | None,
    ) -> list[ClauseResult]:
        results: list[ClauseResult] = []
        if not contract.schema_:
            return results

        actual_cols = set(df.columns)

        for col in contract.schema_.columns:
            if col.name not in actual_cols:
                results.append(ClauseResult(
                    clause_type="schema.column_exists",
                    clause_target=col.name,
                    status=ClauseStatus.FAIL,
                    expected="column present",
                    observed="column missing",
                    message=f'Column "{col.name}" not found in dataset',
                ))
                continue

            series = df[col.name]

            if col.type == ColumnType.TIMESTAMP:
                type_ok = _is_timestamp_like(series, timezone_aware=col.timezone_aware)
                tz_hint = ""
                if col.timezone_aware is True:
                    tz_hint = " (timezone-aware)"
                elif col.timezone_aware is False:
                    tz_hint = " (timezone-naive)"
                expected_label = f"{col.type.value}{tz_hint}"
            else:
                type_ok = _TYPE_CHECKS[col.type](series)
                expected_label = col.type.value
            results.append(ClauseResult.check(
                "schema.column_type", col.name, type_ok,
                expected=expected_label, observed=str(series.dtype),
                fail_message=f'Column "{col.name}" type mismatch: expected {expected_label}, got {series.dtype}',
            ))

            if not col.nullable:
                null_count = int(series.isnull().sum())
                results.append(ClauseResult.check(
                    "schema.column_nullable", col.name, null_count == 0,
                    expected="non-nullable (0 nulls)", observed=f"{null_count} nulls found",
                    fail_message=f'Column "{col.name}" has {null_count} null value(s) but is declared non-nullable',
                ))

            if col.allowed_values is not None:
                allowed_set = set(col.allowed_values)
                invalid = sorted(
                    (v for v in series.dropna().unique() if v not in allowed_set),
                    key=str,
                )[:10]
                results.append(ClauseResult.check(
                    "schema.allowed_values", col.name, not invalid,
                    expected=f"values in {col.allowed_values}", observed=f"unexpected values: {invalid}",
                    fail_message=f'Column "{col.name}" contains values not in allowed list: {invalid}',
                ))

        if contract.schema_.enforce_no_extra_columns:
            expected_cols = {c.name for c in contract.schema_.columns}
            extra = sorted(actual_cols - expected_cols)
            results.append(ClauseResult.check(
                "schema.no_extra_columns", None, not extra,
                expected="no extra columns", observed=f"extra columns: {extra}",
                fail_message=f"Unexpected columns found: {extra}",
            ))

        return results
