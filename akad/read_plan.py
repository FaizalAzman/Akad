"""What one validation run reads.

Columns. :func:`read_plan` derives, from the whole contract, the columns each
dataset needs: the schema, freshness, periods, quality, distribution and
business-rule columns of the primary dataset, and every column the SQL rules can refer to
in each dataset they use (the names in their expressions, keys, ``group_by``,
``by`` and ``on`` lists, measures, ``state`` and ``override_column``). The
period column and the ``periods.keys`` of every dataset used are always kept,
since they decide which rows a rule sees and which key it reports. A further
dataset that no rule uses is not read at all.

The column sets may hold more names than a dataset has (a name in a rule can
belong to another dataset of the rule, or be a measure); readers keep only
the columns that exist, so a missing column is still reported by the check
that needs it.

Periods. :func:`period_filter` turns the periods of a run into a filter on the
period column of the primary dataset, for the reader to apply while it scans.
It never drops a row the run keeps: the rows of the window (the batch, plus
the period before it when the contract has SQL rules), and the rows whose
period is missing or cannot be read. The engine then selects the batch
exactly as it does for data in memory, so the result is the same as without
the filter.
"""
from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as _pc
import pyarrow.dataset as ds
from pydantic import BaseModel

from akad.models.contract import PRIMARY_ALIAS, CustomCheckSpec, DataContract, MeasureSpec
from akad.readers.base import arrow_to_pandas
from akad.rules import grain as grains
from akad.rules.business_expr import referenced_columns
from akad.rules.expr import ExpressionError, expression_names

# pyarrow.compute builds its functions at import time, so type checkers cannot see them.
pc: Any = _pc

# How each field of a SQL rule (and of the specs nested in it) is read. A
# field of a rule model must be in exactly one of these sets: an unknown field
# makes the rule's datasets read whole (see _rule_names), and a unit test keeps
# the sets complete.
_EXPRESSION_FIELDS = frozenset({"where", "expect", "cond", "when", "requires", "match_where", "when_previous"})
_COLUMN_LIST_FIELDS = frozenset({"key", "group_by", "unique", "by", "on"})
_COLUMN_FIELDS = frozenset({"state", "override_column"})
_NESTED_FIELDS = frozenset({
    "measure", "measures", "left", "right", "sides", "lookups", "current", "previous", "when_exists",
    "requires_run",
})
_OTHER_FIELDS = frozenset({
    "dataset", "name", "description", "source", "severity", "effective_from", "effective_to", "tolerance",
    "kind", "missing", "from_", "to", "forbid", "allowed_transitions", "max", "min",
    "on_fail", "max_violations", "max_violation_percentage",
})

#: The most distinct values of a text or integer period column a filter lists;
#: a column with more is read whole and the batch selected in memory.
MAX_FILTER_VALUES = 100_000


class _UnknownFieldError(Exception):
    pass


def _rule_names(model: BaseModel, names: set[str], datasets: set[str]) -> None:
    """Add the column names *model* can refer to and the datasets it reads.
    Raises :class:`_UnknownFieldError` for a field this module does not know."""
    if isinstance(model, MeasureSpec):
        if model.column != "*":
            names.add(model.column)
        if model.where is not None:
            names.update(expression_names(model.where))
        return
    for name in type(model).model_fields:
        value = getattr(model, name)
        if value is None:
            continue
        if name == "dataset":
            datasets.add(value)
        elif name in _NESTED_FIELDS:
            for item in _items(value):
                _rule_names(item, names, datasets)
        elif name not in _OTHER_FIELDS:
            names.update(_field_names(name, value))


def _items(value: Any) -> Iterable[Any]:
    if isinstance(value, dict):
        return value.values()
    return value if isinstance(value, list) else [value]


def _field_names(name: str, value: Any) -> set[str]:
    """The column names one field of a rule holds."""
    if name in _EXPRESSION_FIELDS:
        return expression_names(value)
    if name in _COLUMN_LIST_FIELDS:
        return set(value)
    if name in _COLUMN_FIELDS:
        return {value}
    raise _UnknownFieldError(name)


def rule_names(rule: BaseModel) -> set[str] | None:
    """Every column name a SQL rule can refer to, in any dataset it uses
    (with measure names and the like, so it may hold more), or None if that
    cannot be told (an expression that does not parse, an unknown field)."""
    names: set[str] = set()
    try:
        _rule_names(rule, names, set())
    except (_UnknownFieldError, ExpressionError):
        return None
    return names


def rule_columns(contract: DataContract) -> dict[str, set[str] | None]:
    """The datasets the SQL rules use, each with the columns they can refer
    to (None: every column). Each set holds the period column and the
    dataset's ``periods.keys``."""
    out: dict[str, set[str] | None] = {}
    for rule in contract.context_rules:
        names: set[str] = set()
        datasets: set[str] = set()
        try:
            _rule_names(rule, names, datasets)
            whole = False
        except (_UnknownFieldError, ExpressionError):
            _rule_datasets(rule, datasets)
            whole = True
        for alias in datasets:
            current = out.get(alias, set())
            out[alias] = None if whole or current is None else current | names
    if contract.periods is not None:
        for alias, columns in out.items():
            if columns is not None:
                columns.add(contract.periods.column)
                columns.update(contract.periods.keys.get(alias, []))
    return out


def _rule_datasets(model: Any, datasets: set[str]) -> None:
    """Every ``dataset`` field anywhere inside *model*."""
    if isinstance(model, BaseModel):
        for name in type(model).model_fields:
            value = getattr(model, name)
            if name == "dataset" and isinstance(value, str):
                datasets.add(value)
            else:
                _rule_datasets(value, datasets)
    elif isinstance(model, dict):
        for item in model.values():
            _rule_datasets(item, datasets)
    elif isinstance(model, list | tuple):
        for item in model:
            _rule_datasets(item, datasets)


def row_level_columns(contract: DataContract, extra_validators: list | None = None) -> set[str] | None:
    """The columns of the primary dataset that the row-level validators read
    (schema, freshness, volume, quality, distribution, business rules, custom
    checks), or None if they may read any column: with extra validators,
    ``enforce_no_extra_columns``, a business rule whose expression does not
    parse, or a custom check that does not declare its columns."""
    if extra_validators:
        return None
    if contract.schema_ and contract.schema_.enforce_no_extra_columns:
        return None
    cols = _custom_checks_columns(contract)
    if cols is None:
        return None
    if contract.schema_:
        cols.update(c.name for c in contract.schema_.columns)
    if contract.freshness and contract.freshness.check_column:
        cols.add(contract.freshness.check_column)
    if contract.periods:
        cols.add(contract.periods.column)
    cols.update(q.column for q in contract.quality)
    cols.update(d.column for d in contract.distribution)
    for br in contract.business_rules:
        if br.override_column:
            cols.add(br.override_column)
        cols.update(br.key or [])
        expr_cols = referenced_columns(br.expression)
        if expr_cols is None:
            return None
        cols.update(expr_cols)
    return cols


def known_columns(contract: DataContract) -> set[str]:
    """The columns of the primary dataset the contract itself names, also when
    a run reads every column (:func:`read_plan` then gives None for them)."""
    schema = contract.schema_ and contract.schema_.model_copy(update={"enforce_no_extra_columns": False})
    named = contract.model_copy(update={"schema_": schema, "custom_checks": []})
    return (row_level_columns(named) or set()) | (rule_columns(contract).get(PRIMARY_ALIAS) or set())


def _custom_checks_columns(contract: DataContract) -> set[str] | None:
    """The columns all ``custom_checks`` read together, or None for every column."""
    cols: set[str] = set()
    for check in contract.custom_checks:
        needed = custom_check_columns(check)
        if needed is None:
            return None
        cols.update(needed)
    return cols


def custom_check_columns(check: CustomCheckSpec) -> set[str] | None:
    """The columns a ``custom_checks`` entry reads
    (:meth:`akad.checks.CustomCheck.required_columns`), or None for every
    column: when it declares none, or when asking it fails (fail safe)."""
    try:
        needed = check.check().required_columns()
        return None if needed is None else {str(c) for c in needed}
    except Exception:
        return None


@dataclass(frozen=True)
class ReadPlan:
    """The columns to read per dataset; None means every column."""

    primary:   set[str] | None                 # the primary dataset: row-level and SQL rule columns
    row_level: set[str] | None                 # the part the row-level validators read
    datasets:  dict[str, set[str] | None] = field(default_factory=dict)   # further datasets a rule uses


def read_plan(contract: DataContract, extra_validators: list | None = None) -> ReadPlan:
    """What a run of *contract* reads (see the module docstring)."""
    row_level = row_level_columns(contract, extra_validators)
    by_rules = rule_columns(contract)
    primary: set[str] | None = row_level
    if PRIMARY_ALIAS in by_rules:
        rules_primary = by_rules[PRIMARY_ALIAS]
        primary = None if row_level is None or rules_primary is None else row_level | rules_primary
    further = {alias: cols for alias, cols in by_rules.items() if alias in contract.datasets}
    return ReadPlan(primary=primary, row_level=row_level, datasets=further)


# ── the period filter ───────────────────────────────────────────────────────

# Inside these dates a stored date or timestamp is read exactly as a period;
# outside them (beyond pandas' nanosecond range) a value may not be readable,
# so the filter keeps such rows and the engine decides, as without a filter.
_SAFE_FIRST = dt.date(1678, 1, 1)
_SAFE_LAST = dt.date(2262, 1, 1)


def _is_text_or_integer(type_: pa.DataType) -> bool:
    if pa.types.is_dictionary(type_):
        type_ = type_.value_type
    return bool(
        pa.types.is_string(type_) or pa.types.is_large_string(type_)
        or (hasattr(pa.types, "is_string_view") and pa.types.is_string_view(type_))
        or pa.types.is_integer(type_)
    )


def needs_values(type_: pa.DataType) -> bool:
    """True if a filter on a period column of this type is built from the
    column's distinct values (:func:`period_filter`'s *values*)."""
    return _is_text_or_integer(type_)


def _scalar(value: dt.date, type_: pa.DataType) -> pa.Scalar:
    if pa.types.is_timestamp(type_):
        moment = dt.datetime(value.year, value.month, value.day, tzinfo=dt.UTC if type_.tz else None)
        return pa.scalar(moment, type=type_)
    return pa.scalar(value, type=type_)


def period_range(type_: pa.DataType, grain: str, window: tuple[dt.date, dt.date]) -> tuple[dt.date, dt.date]:
    """The stored-value range (first day included, last excluded) that holds
    every row of *window* in a date or timestamp period column of *type_*:
    with a time zone, the range is widened by a day on each side, since a
    period is read from the wall-clock time."""
    first, last = window
    after = grains.shift_date(last, grain, 1)
    if pa.types.is_timestamp(type_) and type_.tz is not None:
        return first - dt.timedelta(days=1), after + dt.timedelta(days=1)
    return first, after


#: Inside these dates (first included, last excluded) a stored date or
#: timestamp is read exactly as a period; a filter keeps the rows outside them.
SAFE_RANGE = (_SAFE_FIRST, _SAFE_LAST)


def kept_period_values(
    column: str,
    type_: pa.DataType,
    grain: str,
    window: tuple[dt.date, dt.date],
    values: pa.ChunkedArray | pa.Array,
) -> pa.Array | None:
    """For a text or integer period column: the distinct non-null stored
    values of *values* whose period lies in *window* or cannot be read. None
    if every value is kept, if there are more than :data:`MAX_FILTER_VALUES`,
    or if *type_* is not text or integer."""
    if not _is_text_or_integer(type_):
        return None
    first, last = window
    if pa.types.is_dictionary(values.type):
        values = values.cast(values.type.value_type)
    distinct = pc.unique(values).drop_null()
    if len(distinct) == 0 or len(distinct) > MAX_FILTER_VALUES:
        return None
    starts, unreadable = grains.normalise(arrow_to_pandas(pa.table({column: distinct}))[column], grain)
    stamps = starts.to_numpy(dtype="datetime64[ns]")
    in_window = (stamps >= np.datetime64(first, "ns")) & (stamps <= np.datetime64(last, "ns"))
    keep = in_window | np.isnat(stamps) | unreadable.to_numpy(dtype=bool)
    if keep.all():
        return None
    kept: pa.Array = distinct.filter(pa.array(keep))
    return kept


def period_filter(
    column: str,
    type_: pa.DataType,
    grain: str,
    window: tuple[dt.date, dt.date],
    values: pa.ChunkedArray | pa.Array | None = None,
) -> ds.Expression | None:
    """A filter on period column *column* (stored as *type_*) that keeps every
    row whose period, read at *grain*, lies in *window* (first and last
    period start, both included) and every row whose period is missing or
    cannot be read. It may keep a few more rows (see below), never fewer.

    - date, and timestamp without a time zone: a range on the stored value
      (values outside 1678-2261 are kept, since pandas may not read them);
    - timestamp with a time zone: the same range widened by a day on each
      side, since a period is read from the wall-clock time;
    - text and integers: the distinct stored values that fall in the window
      or cannot be read, given as *values* (the whole column, or its distinct
      values); None if every value is kept or there are more than
      :data:`MAX_FILTER_VALUES`;
    - any other type: None (no filter can be written exactly).

    :func:`period_range` and :func:`kept_period_values` give the same bounds
    for a reader that writes the filter in its own expression language.
    """
    field_ = pc.field(column)
    if pa.types.is_date(type_) or pa.types.is_timestamp(type_):
        low, high = period_range(type_, grain, window)
        inside = (field_ >= _scalar(low, type_)) & (field_ < _scalar(high, type_))
        outside_safe = (field_ < _scalar(_SAFE_FIRST, type_)) | (field_ >= _scalar(_SAFE_LAST, type_))
        expression: ds.Expression = inside | field_.is_null() | outside_safe
        return expression
    if values is None:
        return None
    kept = kept_period_values(column, type_, grain, window, values)
    if kept is None:
        return None
    expression = field_.isin(kept) | field_.is_null()
    return expression


def volume_needs_all_rows(contract: DataContract) -> bool:
    """True if the volume checks count rows outside the batch: ``min_rows`` /
    ``max_rows`` with ``scope: full``, or a trend limit (which looks back for
    the last earlier period with rows)."""
    volume = contract.volume
    if volume is None:
        return False
    counts_all = volume.scope == "full" and (volume.min_rows is not None or volume.max_rows is not None)
    trend = volume.max_drop_percentage is not None or volume.max_spike_percentage is not None
    return counts_all or trend


__all__ = [
    "MAX_FILTER_VALUES", "SAFE_RANGE", "ReadPlan", "custom_check_columns", "kept_period_values", "needs_values", "period_filter",
    "period_range", "read_plan", "row_level_columns", "rule_columns", "volume_needs_all_rows",
]
