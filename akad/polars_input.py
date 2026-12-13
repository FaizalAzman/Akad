"""Polars input: ``polars.DataFrame`` and ``polars.LazyFrame`` as Arrow tables.

Polars is optional (``pip install "akad-framework[polars]"``). This module
never imports it to recognise a Polars object: :func:`is_polars` looks at
the class's module name, so a run without Polars installed pays nothing.
Only when a Polars object is passed (and Polars is therefore loaded) does it
build Polars expressions.

A Polars frame becomes an Arrow table with ``to_arrow()`` and then follows
the PyArrow path of :func:`akad.engine.validate_dataframe`, so the results
are those of the same data as a PyArrow table. Before that:

- a ``DataFrame`` is cut to the columns the contract reads (selecting
  columns copies no data);
- a ``LazyFrame`` gets the column projection and, with ``periods``, the
  period filter of :func:`akad.read_plan.period_filter`, written as Polars
  expressions, in the lazy query; it is then collected once. Polars pushes
  both into its scans (``scan_parquet`` reads only those columns and skips
  row groups outside the periods).

:func:`normalise_types` then maps the Arrow types Polars writes to the
types the Arrow path reads (see its docstring).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

import pandas as pd
import pyarrow as pa

from akad.read_plan import SAFE_RANGE, kept_period_values, needs_values, period_range
from akad.readers.base import arrow_to_pandas

#: The lowest Polars major version Akad accepts (the ``[polars]`` extra's floor).
MIN_POLARS = (1, 0)


def _polars_class(obj: Any) -> str | None:
    """``"DataFrame"`` or ``"LazyFrame"`` for a Polars frame (or a subclass of
    one), any other class name for another Polars object, else None."""
    for cls in type(obj).__mro__:
        if cls.__module__.split(".")[0] == "polars":
            return cls.__name__ if cls.__name__ in ("DataFrame", "LazyFrame") else type(obj).__name__
    return None


def is_polars(obj: Any) -> bool:
    """True for any Polars object. Never imports Polars."""
    return _polars_class(obj) is not None


def check_supported(obj: Any) -> str:
    """``"DataFrame"`` or ``"LazyFrame"`` for a Polars frame Akad accepts.
    Raises TypeError for another Polars object or a Polars release older
    than :data:`MIN_POLARS`."""
    kind = _polars_class(obj)
    if kind not in ("DataFrame", "LazyFrame"):
        raise TypeError(
            f"Expected a polars DataFrame or LazyFrame, got polars {kind}. "
            "Convert it with .to_frame() (a Series) or pass the frame it came from."
        )
    import polars as pl

    version = tuple(int(p) for p in pl.__version__.split(".")[:2] if p.isdigit())
    if version < MIN_POLARS:
        raise TypeError(
            f"polars {pl.__version__} is too old for Akad, which needs polars "
            f">={'.'.join(map(str, MIN_POLARS))}: pip install \"akad-framework[polars]\""
        )
    return kind


def column_names(frame: Any) -> list[str]:
    """The column names of a Polars DataFrame or LazyFrame (a LazyFrame
    resolves its schema, which reads no data)."""
    if check_supported(frame) == "LazyFrame":
        return list(frame.collect_schema().names())
    return list(frame.columns)


def _string_type(type_: pa.DataType) -> pa.DataType:
    """*type_* with string and binary views replaced by large strings and
    large binaries, also inside lists and structs."""
    if hasattr(pa.types, "is_string_view") and pa.types.is_string_view(type_):
        return pa.large_string()
    if hasattr(pa.types, "is_binary_view") and pa.types.is_binary_view(type_):
        return pa.large_binary()
    if pa.types.is_dictionary(type_):
        return _string_type(type_.value_type)
    if pa.types.is_list(type_) or pa.types.is_large_list(type_) or pa.types.is_fixed_size_list(type_):
        item = type_.value_field
        new_item = item.with_type(_string_type(item.type))
        if new_item.type == item.type:
            return type_
        if pa.types.is_fixed_size_list(type_):
            return pa.list_(new_item, type_.list_size)
        return pa.large_list(new_item) if pa.types.is_large_list(type_) else pa.list_(new_item)
    if pa.types.is_struct(type_):
        fields = [type_.field(i) for i in range(type_.num_fields)]
        new_fields = [f.with_type(_string_type(f.type)) for f in fields]
        return type_ if new_fields == fields else pa.struct(new_fields)
    return type_


def _cast(column: pa.ChunkedArray, target: pa.DataType) -> pa.ChunkedArray:
    """*column* as *target*. A dictionary column becomes its values: the
    dictionary is cast first (pyarrow can neither cast a dictionary of
    string views nor take from string views), then indexed."""
    if not pa.types.is_dictionary(column.type):
        return column.cast(target)
    chunks = [chunk.dictionary.cast(target).take(chunk.indices) for chunk in column.chunks]
    return pa.chunked_array(chunks, type=target)


def normalise_types(table: pa.Table) -> pa.Table:
    """*table*, written by Polars, with the Arrow types the Arrow path reads:

    - ``Categorical`` and ``Enum`` (Arrow dictionaries) become their string
      values, so ``type: string``, ``allowed_values`` and the SQL rules read
      them as text, as they read a Parquet string column;
    - string and binary views (``CompatLevel.newest()`` in some Polars
      versions) become ``large_string`` / ``large_binary``, which every
      supported pyarrow, pandas and DuckDB version reads; inside lists and
      structs too;
    - Polars' field metadata (``_PL_...``) is dropped.

    Every other type is kept: ``Decimal`` as ``decimal128``, ``Datetime``
    with or without a time zone as ``timestamp``, ``Date`` as ``date32``,
    ``Duration`` as ``duration``, ``Time`` as ``time64``, ``List`` and
    ``Struct`` as Arrow lists and structs, the ``Null`` dtype as Arrow
    ``null``. Integer and boolean columns become pandas nullable dtypes
    (``Int64``, ``boolean``) where the row-level checks read them, as for
    any Arrow input. Columns that need no change are not copied.
    """
    for i, field_ in enumerate(table.schema):
        target = _string_type(field_.type)
        if target != field_.type:
            column = _cast(table.column(i), target)
            table = table.set_column(i, pa.field(field_.name, target, field_.nullable), column)
        elif field_.metadata:
            table = table.set_column(i, field_.remove_metadata(), table.column(i))
    return table.replace_schema_metadata(None) if table.schema.metadata else table


def _projection(names: list[str], columns: set[str] | None) -> list[str] | None:
    """The columns of *names* to keep for *columns* (None: all), in frame
    order; one column if none is wanted, so the row count survives."""
    if columns is None:
        return None
    return [n for n in names if n in columns] or names[:1]


def frame_to_arrow(frame: Any, columns: set[str] | None) -> pa.Table:
    """A Polars ``DataFrame`` or ``LazyFrame`` as an Arrow table with only
    *columns* (None: every column). A LazyFrame is collected once, with the
    projection pushed into its query."""
    kind = check_supported(frame)
    if kind == "LazyFrame":
        names = list(frame.collect_schema().names())
        keep = _projection(names, columns)
        query = frame if keep is None or keep == names else frame.select(keep)
        return normalise_types(query.collect().to_arrow())
    names = list(frame.columns)
    keep = _projection(names, columns)
    if keep is not None and keep != names:
        frame = frame.select(keep)
    return normalise_types(frame.to_arrow())


@dataclass
class LazyPrimary:
    """A collected primary LazyFrame."""

    table:  pa.Table
    # every row's period, collected without the period filter: what the
    # volume checks count when they look beyond the batch (as the Parquet
    # reader's volume frame)
    volume: pd.DataFrame | None = None


def collect_primary(
    frame: Any,
    columns: set[str] | None,
    period_column: str | None,
    grain: str,
    window: tuple[dt.date, dt.date] | None,
    volume_needs_all_rows: bool,
) -> LazyPrimary:
    """Collect the primary dataset given as a Polars LazyFrame: only
    *columns* and, with *window* (see :func:`akad.engine._read_window`),
    only the rows :func:`akad.read_plan.period_filter` keeps. With a filter
    and *volume_needs_all_rows*, the period column of every row is collected
    too, in its own query.

    A text or integer period column is filtered by its distinct values,
    which takes one more query (``unique()`` on the period column)."""
    check_supported(frame)
    schema = frame.collect_schema()
    names = list(schema.names())
    keep = _projection(names, columns)
    query = frame if keep is None or keep == names else frame.select(keep)
    volume: pd.DataFrame | None = None
    if window is not None and period_column is not None and period_column in names:
        period_only = frame.select(period_column)
        type_ = normalise_types(period_only.head(0).collect().to_arrow()).schema.field(0).type
        values = None
        if needs_values(type_):
            values = normalise_types(period_only.unique().collect().to_arrow()).column(0)
        condition = _polars_filter(period_column, schema[period_column], type_, grain, window, values)
        if condition is not None:
            query = query.filter(condition)
            if volume_needs_all_rows:
                volume = arrow_to_pandas(normalise_types(period_only.collect().to_arrow()))
    return LazyPrimary(normalise_types(query.collect().to_arrow()), volume)


def _polars_filter(
    column: str,
    dtype: Any,
    type_: pa.DataType,
    grain: str,
    window: tuple[dt.date, dt.date],
    values: pa.ChunkedArray | None,
) -> Any:
    """:func:`akad.read_plan.period_filter` as a Polars expression (or None
    where it writes no filter): the same rows, from the same bounds."""
    import polars as pl

    col = pl.col(column)
    if pa.types.is_date(type_) or pa.types.is_timestamp(type_):
        low, high = period_range(type_, grain, window)

        def bound(day: dt.date) -> Any:
            if pa.types.is_date(type_):
                return pl.lit(day, dtype=pl.Date)
            # The instant midnight UTC for a column with a time zone (as the
            # Arrow filter compares it), the wall-clock midnight without one.
            moment = dt.datetime(day.year, day.month, day.day, tzinfo=dt.UTC if type_.tz else None)
            return pl.lit(moment).cast(dtype)

        inside = (col >= bound(low)) & (col < bound(high))
        outside_safe = (col < bound(SAFE_RANGE[0])) | (col >= bound(SAFE_RANGE[1]))
        return inside | col.is_null() | outside_safe
    kept = None if values is None else kept_period_values(column, type_, grain, window, values)
    if kept is None:
        return None
    target = col.cast(pl.String) if pa.types.is_string(type_) or pa.types.is_large_string(type_) else col
    return target.is_in(kept.to_pylist()) | col.is_null()


__all__ = [
    "MIN_POLARS", "LazyPrimary", "check_supported", "collect_primary", "column_names", "frame_to_arrow",
    "is_polars", "normalise_types",
]
