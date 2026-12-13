from __future__ import annotations

import heapq
from datetime import date
from decimal import Decimal
from functools import partial
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa

from akad import failed_rows
from akad.models.contract import ColumnSpec, ColumnType, DataContract, OnFail, violation_limits
from akad.models.result import ClauseResult, ClauseStatus, apply_on_fail
from akad.validators.base import Validator
from akad.validators.percent import limit_observed, limit_text, percentage, within_violation_limit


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


# pandas' infer_dtype() labels that prove every non-null value of an object
# column is an instance of the type: infer_dtype checks the values in C.
_INFERRED_LABELS: dict[type, str] = {Decimal: "decimal", date: "date", str: "string"}


def object_values_are(s: pd.Series, types: type | tuple[type, ...]) -> bool:
    """True for an object-dtype column whose every non-null value is an
    instance of *types*. This is how pandas holds Parquet decimal128 and date32
    columns after pyarrow's to_pandas() (as Python objects, not a native
    dtype), how pandas 2 holds a string column, and how a hand-built frame
    holds a boolean column with ``None`` in it.

    No Python-level loop runs over the values: pandas' ``infer_dtype`` settles
    the common case (all decimals, all dates, all strings) in C, and otherwise
    the check runs once per distinct Python type of the non-null values."""
    if s.dtype != object:
        return False
    values = s.to_numpy()
    label = _INFERRED_LABELS.get(types) if isinstance(types, type) else None
    if label is not None and pd.api.types.infer_dtype(values, skipna=True) == label:
        return True
    present = values[~pd.isna(values)]
    return all(issubclass(t, types) for t in set(map(type, present)))


def arrow_type(s: pd.Series) -> pa.DataType | None:
    """The Arrow type of an ArrowDtype-backed column (``dtype_backend="pyarrow"``),
    else None."""
    return s.dtype.pyarrow_dtype if isinstance(s.dtype, pd.ArrowDtype) else None


def duplicate_column_results(df: pd.DataFrame, on_fail: OnFail | None = None) -> list[ClauseResult]:
    """One FAIL per column name the frame holds more than once (WARN with
    *on_fail* ``"warn"``, the contract's ``schema.on_fail``).

    Checks then run on the first column of that name (see
    :func:`first_occurrences`), so a duplicate never hides other breaches."""
    if not df.columns.has_duplicates:
        return []
    results: list[ClauseResult] = []
    for name in df.columns[df.columns.duplicated()].unique():
        count = int((df.columns == name).sum())
        results.append(ClauseResult(
            clause_type="schema.duplicate_columns",
            clause_target=str(name),
            status=ClauseStatus.FAIL,
            expected={"count": 1},
            observed={"count": count},
            message=(
                f'Column name "{name}" appears {count} times in the dataset; the checks used the first '
                "of them. Rename or drop the others."
            ),
        ))
    return apply_on_fail(results, on_fail)


def first_occurrences(df: pd.DataFrame) -> pd.DataFrame:
    """*df* with only the first column of each name."""
    return df.loc[:, ~df.columns.duplicated()] if df.columns.has_duplicates else df


def _is_string_like(s: pd.Series) -> bool:
    if s.dtype == object:
        return object_values_are(s, str)
    return str(s.dtype) in ("string", "str") or bool(pd.api.types.is_string_dtype(s))


def _is_boolean_like(s: pd.Series) -> bool:
    return bool(pd.api.types.is_bool_dtype(s)) or object_values_are(s, bool)


def _is_decimal_like(s: pd.Series) -> bool:
    at = arrow_type(s)
    if at is not None:
        return bool(pa.types.is_decimal(at))
    return object_values_are(s, Decimal)


def _is_date_like(s: pd.Series) -> bool:
    at = arrow_type(s)
    if at is not None:
        return bool(pa.types.is_date(at) or pa.types.is_timestamp(at))
    return bool(pd.api.types.is_datetime64_any_dtype(s)) or object_values_are(s, date)


def _is_timestamp_like(s: pd.Series, *, timezone_aware: bool | None = None) -> bool:
    at = arrow_type(s)
    if at is not None:
        # pandas reports an Arrow date32 column as datetime-like too; only an
        # Arrow timestamp is a timestamp.
        if not pa.types.is_timestamp(at):
            return False
        is_tz = at.tz is not None
    elif pd.api.types.is_datetime64_any_dtype(s):
        is_tz = isinstance(s.dtype, pd.DatetimeTZDtype)
    else:
        return False
    if timezone_aware is None:
        return True
    return is_tz if timezone_aware else not is_tz


def _is_array_like(s: pd.Series) -> bool:
    at = arrow_type(s)
    if at is not None:
        return bool(pa.types.is_list(at) or pa.types.is_large_list(at) or pa.types.is_fixed_size_list(at))
    return object_values_are(s, (list, tuple, np.ndarray))


def _is_struct_like(s: pd.Series) -> bool:
    at = arrow_type(s)
    if at is not None:
        return bool(pa.types.is_struct(at) or pa.types.is_map(at))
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


_INT64_MIN, _INT64_MAX = -(2**63), 2**63 - 1


def _isin_is_exact(s: pd.Series, allowed: list[Any]) -> bool:
    """True if ``isin`` on *s* matches exactly what Python's ``in`` would: a
    string column with string values, or an integer column with integer values
    (bool and integers beyond int64 excluded, since pandas may coerce them)."""
    if s.dtype != object and pd.api.types.is_string_dtype(s.dtype):
        return all(isinstance(v, str) for v in allowed)
    if pd.api.types.is_integer_dtype(s.dtype):
        return all(
            isinstance(v, int) and not isinstance(v, bool) and _INT64_MIN <= v <= _INT64_MAX for v in allowed
        )
    return False


def unexpected_values(s: pd.Series, allowed: list[Any], limit: int = 10) -> list[Any]:
    """Up to *limit* distinct non-null values of *s* that are not in *allowed*,
    in ``str`` order (the ``schema.allowed_values`` check)."""
    return count_unexpected_values(s, allowed, limit)[0]


def count_unexpected_values(s: pd.Series, allowed: list[Any], limit: int = 10) -> tuple[list[Any], int]:
    """:func:`unexpected_values`, and the number of distinct values of *s*
    outside *allowed* (all of them, not only the first *limit*).

    The column is hashed once (``unique``). The distinct values are then
    tested with a vectorised ``isin`` where that compares exactly as Python's
    ``in`` does, and with a set lookup otherwise."""
    uniques = s.unique()
    uniques = uniques[~pd.isna(uniques)]
    invalid: Any   # an array or a list
    if _isin_is_exact(s, allowed):
        inside = pd.Series(uniques, copy=False).isin(allowed).to_numpy(dtype=bool)
        invalid = uniques[~inside]
    else:
        allowed_set = set(allowed)
        invalid = [v for v in uniques if v not in allowed_set]
    # nsmallest(k) equals sorted(...)[:k], without sorting every bad value.
    return heapq.nsmallest(limit, invalid, key=str), len(invalid)


def count_unexpected_rows(s: pd.Series, allowed: list[Any]) -> int:
    """The non-null rows of *s* whose value is not in *allowed*, compared as
    :func:`count_unexpected_values` compares (one hash pass, ``value_counts``)."""
    counts = s.value_counts(dropna=True)
    if counts.empty:
        return 0
    if _isin_is_exact(s, allowed):
        inside = counts.index.isin(allowed)
    else:
        allowed_set = set(allowed)
        inside = np.fromiter((v in allowed_set for v in counts.index), dtype=bool, count=len(counts))
    return int(counts.to_numpy()[~inside].sum())


# The Python types an object column must hold for the types checked value by
# value (object_values_are); a value of another type is a row-level failure.
_OBJECT_VALUE_TYPES: dict[ColumnType, type | tuple[type, ...]] = {
    ColumnType.STRING:  str,
    ColumnType.BOOLEAN: bool,
    ColumnType.DECIMAL: Decimal,
    ColumnType.DATE:    date,
    ColumnType.ARRAY:   (list, tuple, np.ndarray),
    ColumnType.STRUCT:  dict,
}


def wrong_type_mask(s: pd.Series, col_type: ColumnType) -> np.ndarray | None:
    """For an object column of a type checked value by value, True for each
    non-null value of another Python type; None otherwise (the column's dtype
    is wrong as a whole, so no row is to blame)."""
    types = _OBJECT_VALUE_TYPES.get(col_type)
    if s.dtype != object or types is None:
        return None
    values = s.to_numpy()
    return np.fromiter(
        (not (v is None or isinstance(v, types) or _is_missing(v)) for v in values), dtype=bool, count=len(values),
    )


def _is_missing(value: Any) -> bool:
    missing = pd.isna(value)
    return bool(missing) if isinstance(missing, bool | np.bool_) else False


def unexpected_mask(s: pd.Series, allowed: list[Any]) -> np.ndarray:
    """True for each non-null value of *s* outside *allowed*, decided the
    way :func:`count_unexpected_values` decides it, once per distinct value."""
    codes, uniques = pd.factorize(s, use_na_sentinel=True)
    uniques = np.asarray(uniques, dtype=object)
    if _isin_is_exact(s, allowed):
        bad = ~pd.Series(uniques, dtype=object, copy=False).isin(allowed).to_numpy(dtype=bool)
    else:
        allowed_set = set(allowed)
        bad = np.fromiter((v not in allowed_set for v in uniques), dtype=bool, count=len(uniques))
    mask = np.zeros(len(s), dtype=bool)
    present = codes >= 0
    mask[present] = bad[codes[present]]
    return mask


def column_type_matches(s: pd.Series, col_type: ColumnType) -> bool:
    """True if *s* passes the ``schema.column_type`` check for *col_type*
    (a timestamp check with no ``timezone_aware`` setting)."""
    return bool(_TYPE_CHECKS[col_type](s))


class SchemaValidator(Validator):
    def validate(
        self,
        df: pd.DataFrame,
        contract: DataContract,
        _reader_last_modified: float | None,
    ) -> list[ClauseResult]:
        # A frame from validate_dataframe() has had its duplicate columns
        # reported and dropped already; this covers direct callers.
        schema = contract.schema_
        results: list[ClauseResult] = duplicate_column_results(df, schema.on_fail if schema else None)
        df = first_occurrences(df)
        if not schema:
            return results

        actual_cols = set(df.columns)

        for col in schema.columns:
            results.extend(apply_on_fail(_column_results(df, col, actual_cols), schema.column_on_fail(col)))

        if schema.enforce_no_extra_columns:
            expected_cols = {c.name for c in schema.columns}
            extra = sorted(actual_cols - expected_cols)
            results.extend(apply_on_fail([ClauseResult.check(
                "schema.no_extra_columns", None, not extra,
                expected={"extra_columns": []}, observed={"extra_columns": extra},
                fail_message=f"Unexpected columns found: {extra}",
            )], schema.on_fail))

        return results


def _column_results(df: pd.DataFrame, col: ColumnSpec, actual_cols: set[str]) -> list[ClauseResult]:
    """The clauses of one column: exists, type, nullable, allowed values."""
    if col.name not in actual_cols:
        return [ClauseResult(
            clause_type="schema.column_exists",
            clause_target=col.name,
            status=ClauseStatus.FAIL,
            expected={"present": True},
            observed={"present": False},
            message=f'Column "{col.name}" not found in dataset',
        )]

    results: list[ClauseResult] = []
    series = df[col.name]

    expected_type: dict[str, Any] = {"type": col.type.value}
    if col.type == ColumnType.TIMESTAMP:
        type_ok = _is_timestamp_like(series, timezone_aware=col.timezone_aware)
        tz_hint = ""
        if col.timezone_aware is not None:
            expected_type["timezone_aware"] = col.timezone_aware
            tz_hint = " (timezone-aware)" if col.timezone_aware else " (timezone-naive)"
        expected_label = f"{col.type.value}{tz_hint}"
    else:
        type_ok = _TYPE_CHECKS[col.type](series)
        expected_label = col.type.value
    type_result = ClauseResult.check(
        "schema.column_type", col.name, type_ok,
        expected=expected_type, observed={"dtype": str(series.dtype)},
        fail_message=f'Column "{col.name}" type mismatch: expected {expected_label}, got {series.dtype}',
    )
    results.append(type_result)
    failed_rows.record_failing(type_result, partial(wrong_type_mask, series, col.type))

    if not col.nullable:
        null_count = int(series.isnull().sum())
        null_result = ClauseResult.check(
            "schema.column_nullable", col.name, null_count == 0,
            expected={"nulls": 0}, observed={"nulls": null_count},
            fail_message=f'Column "{col.name}" has {null_count} null value(s) but is declared non-nullable',
        )
        results.append(null_result)
        failed_rows.record_failing(null_result, series.isna)

    if col.allowed_values is not None:
        allowed_result = _allowed_values_result(series, col)
        results.append(allowed_result)
        failed_rows.record_failing(allowed_result, partial(unexpected_mask, series, list(col.allowed_values)))

    return results


def _allowed_values_result(series: pd.Series, col: ColumnSpec) -> ClauseResult:
    """``schema.allowed_values``. With a violation limit, the rows outside the
    list are counted and the check passes while they are within the limit."""
    allowed = list(col.allowed_values or [])
    invalid, distinct = count_unexpected_values(series, allowed)
    limits = violation_limits(col)
    if not limits:
        return ClauseResult.check(
            "schema.allowed_values", col.name, not invalid,
            expected={"allowed": allowed},
            observed={"unexpected": invalid, "count": distinct},
            fail_message=f'Column "{col.name}" contains values not in allowed list: {invalid}',
        )
    rows = count_unexpected_rows(series, allowed) if invalid else 0
    total = len(series)
    return ClauseResult.check(
        "schema.allowed_values", col.name,
        within_violation_limit(rows, total, col.max_violations, col.max_violation_percentage),
        expected={"allowed": allowed, **limits},
        observed={"unexpected": invalid, "count": distinct, **limit_observed(rows, total)},
        fail_message=(
            f'Column "{col.name}" has {rows} row(s) ({percentage(rows, total):.2f}%) with values not in '
            f"allowed list, more than the {limit_text(col.max_violations, col.max_violation_percentage)} "
            f"allowed: {invalid}"
        ),
    )
