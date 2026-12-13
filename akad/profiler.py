"""Profile a dataset and scaffold a starter DataContract.

`akad infer` (see akad.cli) wraps this module for command-line use. The
output is a STARTING POINT — every inferred rule reflects only what the
data looked like at profiling time, not the business rules it's supposed
to follow. Review and tighten before relying on it in CI or production.
"""
from __future__ import annotations

import math
import warnings
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any, get_args

import numpy as np
import pandas as pd
import pyarrow as pa

from akad.models.contract import Classification, ColumnType, DataContract
from akad.validators.schema_validator import (
    arrow_type,
    column_type_matches,
    is_integer_like,
    object_values_are,
)

DEFAULT_MAX_ALLOWED_VALUES_CARDINALITY = 20
_SENSITIVE = frozenset({"pii", "confidential"})


class ProfilerWarning(UserWarning):
    """An inferred rule that the profiled data itself will not satisfy, or a
    column the profiler could only partly describe."""


def _infer_arrow_type(at: pa.DataType) -> ColumnType:
    if pa.types.is_boolean(at):
        return ColumnType.BOOLEAN
    if pa.types.is_integer(at):
        return ColumnType.INTEGER
    if pa.types.is_floating(at):
        return ColumnType.FLOAT
    if pa.types.is_timestamp(at):
        return ColumnType.TIMESTAMP
    if pa.types.is_date(at):
        return ColumnType.DATE
    if pa.types.is_decimal(at):
        return ColumnType.DECIMAL
    if pa.types.is_list(at) or pa.types.is_large_list(at) or pa.types.is_fixed_size_list(at):
        return ColumnType.ARRAY
    if pa.types.is_struct(at) or pa.types.is_map(at):
        return ColumnType.STRUCT
    return ColumnType.STRING


def _infer_column_type(s: pd.Series) -> ColumnType:
    at = arrow_type(s)
    if at is not None:
        return _infer_arrow_type(at)
    if pd.api.types.is_bool_dtype(s):
        return ColumnType.BOOLEAN
    if pd.api.types.is_integer_dtype(s):
        return ColumnType.INTEGER
    if pd.api.types.is_float_dtype(s):
        # Same leniency as SchemaValidator: a float column of whole numbers is an
        # int column pandas promoted because it has a null. An all-null column
        # stays FLOAT, since there's nothing to suggest it's an integer.
        return ColumnType.INTEGER if not s.dropna().empty and is_integer_like(s) else ColumnType.FLOAT
    if pd.api.types.is_datetime64_any_dtype(s):
        return ColumnType.TIMESTAMP
    if s.dtype == object:
        return _infer_object_type(s)
    return ColumnType.STRING


_OBJECT_TYPES: tuple[tuple[type | tuple[type, ...], ColumnType], ...] = (
    (bool, ColumnType.BOOLEAN),
    (Decimal, ColumnType.DECIMAL),
    (date, ColumnType.DATE),
    ((list, tuple, np.ndarray), ColumnType.ARRAY),
    (dict, ColumnType.STRUCT),
)


def _infer_object_type(s: pd.Series) -> ColumnType:
    """Type of an object column of Python values: Parquet decimal128/date32
    (Decimal/date), list and struct columns (arrays/dicts), and hand-built
    frames with None in a boolean column. An all-null column stays a string."""
    if not s.dropna().empty:
        for python_types, col_type in _OBJECT_TYPES:
            if object_values_are(s, python_types):
                return col_type
    return ColumnType.STRING


def _value_types(s: pd.Series) -> str:
    """The Python types of a column's non-null values, as 'int, str'."""
    return ", ".join(sorted({type(v).__name__ for v in s.dropna()}))


def _infer_column_spec(
    name: str,
    s: pd.Series,
    *,
    max_allowed_values_cardinality: int,
) -> dict[str, Any]:
    col_type = _infer_column_type(s)
    spec: dict[str, Any] = {
        "name": name,
        "type": col_type.value,
        "nullable": bool(s.isnull().any()),
    }
    if not column_type_matches(s, col_type):
        # STRING is the fallback for columns no contract type describes: an
        # object column mixing Python types (str and int, say), bytes, or a
        # category column of non-strings.
        held = _value_types(s) if s.dtype == object else str(s.dtype)
        warnings.warn(
            f'Column "{name}" holds {held} values; inferred as {col_type.value}, but this data fails that '
            "type check. Convert the column to one supported type, or set its type in the contract by hand.",
            ProfilerWarning,
            stacklevel=3,
        )
        return spec
    if col_type == ColumnType.STRING:
        nunique = s.nunique(dropna=True)
        # Require values to actually repeat — an all-unique column (an
        # identifier) shouldn't be mistaken for a small fixed category set
        # just because the sample happens to be small.
        if 0 < nunique < len(s) and nunique <= max_allowed_values_cardinality:
            spec["allowed_values"] = sorted(s.dropna().unique().tolist())
    return spec


def _bound_at_most(value: Any) -> float:
    """*value* as a float no greater than it (an int above 2**53 has no exact float)."""
    if isinstance(value, (int, np.integer)):
        exact = int(value)
        bound = float(exact)
        return math.nextafter(bound, -math.inf) if bound > exact else bound
    return float(value)


def _bound_at_least(value: Any) -> float:
    """*value* as a float no smaller than it."""
    if isinstance(value, (int, np.integer)):
        exact = int(value)
        bound = float(exact)
        return math.nextafter(bound, math.inf) if bound < exact else bound
    return float(value)


def _infer_quality_rule(name: str, s: pd.Series, col_type: ColumnType) -> dict[str, Any] | None:
    """Mirror QualityValidator's own null/duplicate-percentage formulas so
    that validating the same data against the inferred rule always passes.
    """
    total = len(s)
    if total == 0:
        return None

    rule: dict[str, Any] = {"column": name}
    has_rule = False

    null_pct = (s.isnull().sum() / total) * 100
    if null_pct == 0.0:
        rule["max_null_percentage"] = 0.0
        has_rule = True

    # Arrays and structs are unhashable, so duplicates cannot be counted.
    if col_type not in (ColumnType.ARRAY, ColumnType.STRUCT):
        try:
            dup_pct = (s.dropna().duplicated().sum() / total) * 100
        except TypeError:
            dup_pct = None
        if dup_pct == 0.0:
            rule["max_duplicate_percentage"] = 0.0
            has_rule = True

    numeric = col_type in (ColumnType.INTEGER, ColumnType.FLOAT)
    if numeric and pd.api.types.is_numeric_dtype(s) and not s.dropna().empty:
        rule["min_value"] = _bound_at_most(s.min())
        rule["max_value"] = _bound_at_least(s.max())
        has_rule = True

    return rule if has_rule else None


def _check_classification(df: pd.DataFrame, classification: Mapping[str, str]) -> None:
    levels = get_args(Classification)
    for column, level in classification.items():
        if level not in levels:
            raise ValueError(f"classification of column {column!r}: {level!r} is not one of {', '.join(levels)}")
        if column not in df.columns:
            raise ValueError(f"classification names column {column!r}, which the dataset does not have")


def _without_sample_values(spec: dict[str, Any], rule: dict[str, Any] | None) -> dict[str, Any] | None:
    """Drop what repeats values of the data: ``allowed_values`` and the
    ``min_value`` / ``max_value`` bounds. Null and duplicate shares stay."""
    spec.pop("allowed_values", None)
    if rule is None:
        return None
    rule.pop("min_value", None)
    rule.pop("max_value", None)
    return rule if set(rule) - {"column"} else None


def profile_dataframe(
    df: pd.DataFrame,
    *,
    max_allowed_values_cardinality: int = DEFAULT_MAX_ALLOWED_VALUES_CARDINALITY,
    classification: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Profile *df* and return schema/volume/quality fragments for a
    starter DataContract. Pure function — no I/O.

    *classification* maps column names to ``pii``, ``confidential`` or
    ``public``, written to each column's ``classification``. A ``pii`` or
    ``confidential`` column gets no sample values: no ``allowed_values`` and
    no ``min_value`` / ``max_value``. The profiler never guesses a
    classification; columns not named stay unclassified.

    Validating *df* against the result passes, except where a
    :class:`ProfilerWarning` says otherwise (a column no contract type
    describes, such as one mixing str and int values).
    A frame with repeated column names is refused: name each column once.
    """
    if df.columns.has_duplicates:
        repeated = sorted({str(c) for c in df.columns[df.columns.duplicated()]})
        raise ValueError(f"Cannot profile a dataset with repeated column names: {repeated}. Name each column once.")
    classification = dict(classification or {})
    _check_classification(df, classification)
    row_count = len(df)
    columns = []
    quality = []
    for col in df.columns:
        spec = _infer_column_spec(col, df[col], max_allowed_values_cardinality=max_allowed_values_cardinality)
        rule = _infer_quality_rule(col, df[col], ColumnType(spec["type"]))
        level = classification.get(col)
        if level is not None:
            spec["classification"] = level
            if level in _SENSITIVE:
                rule = _without_sample_values(spec, rule)
        columns.append(spec)
        if rule is not None:
            quality.append(rule)

    profile: dict[str, Any] = {
        "schema": {"columns": columns},
        "quality": quality,
    }
    # A zero-row sample gives no usable signal — and a naive band around it
    # (e.g. max_rows: 0) would reject all future, legitimately non-empty data.
    if row_count > 0:
        profile["volume"] = {
            "min_rows": int(row_count * 0.5),
            "max_rows": int(row_count * 2),
        }
    return profile


def generate_contract(
    df: pd.DataFrame,
    *,
    name: str,
    dataset_format: str,
    owner_team: str,
    owner_email: str,
    location: str | None = None,
    table_name: str | None = None,
    connection_string: str | None = None,
    version: str = "0.1.0",
    max_allowed_values_cardinality: int = DEFAULT_MAX_ALLOWED_VALUES_CARDINALITY,
    classification: Mapping[str, str] | None = None,
) -> DataContract:
    """Profile *df* and assemble a full, validated starter DataContract.

    *connection_string* is written into the contract as given, so pass a
    ``${VAR}`` placeholder (as `akad infer` does), never a literal DSN.
    *classification* is passed to :func:`profile_dataframe`.
    """
    profile = profile_dataframe(
        df, max_allowed_values_cardinality=max_allowed_values_cardinality, classification=classification,
    )

    dataset: dict[str, Any] = {"format": dataset_format}
    if location is not None:
        dataset["location"] = location
    if table_name is not None:
        dataset["table_name"] = table_name
    if connection_string is not None:
        dataset["connection_string"] = connection_string

    raw: dict[str, Any] = {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {
            "name": name,
            "version": version,
            "owner": {"team": owner_team, "email": owner_email},
        },
        "dataset": dataset,
        "on_breach": "warn",
        **profile,
    }
    return DataContract.model_validate(raw)


def contract_to_yaml_dict(contract: DataContract) -> dict[str, Any]:
    """Render *contract* as a plain dict for clean YAML dumping: every field that
    differs from its default, under its YAML name, with enums as plain strings.
    `on_breach` is always kept so a reader sees the mode even when it's the default.
    """
    d = contract.model_dump(by_alias=True, exclude_none=True, exclude_defaults=True, mode="json")
    d["apiVersion"] = contract.api_version
    d.setdefault("on_breach", contract.on_breach)
    return d
