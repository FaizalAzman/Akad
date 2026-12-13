"""Periods of one grain: reading them, naming them and stepping between them.

A contract's ``periods.grain`` is one of :data:`GRAINS`. Every period is
stored as a timestamp at the start of the period: the day itself, the Monday
of an ISO week, the first day of a month, of a quarter (January, April, July,
October) or of a year.

Reading. A period value may be a date or timestamp (time-zone-aware ones keep
their wall-clock time), a pandas ``Period``, or text or a number written as:

- ``2024`` (a year), ``202406`` or ``'2024-06'`` (a month), ``20240617`` or
  ``'2024-06-17'`` (a day);
- ``'2024-Q2'`` or ``'2024Q2'`` (a quarter), ``'2024-W25'`` (an ISO week);
- any other ISO 8601 date or timestamp text.

A number must be whole (``202406.0`` is read as ``202406``). The value is then
moved to the start of its period of the contract's grain. A value that cannot
be read is never guessed: :func:`normalise` marks it unreadable, and
:func:`to_period_start` raises :class:`PeriodParseError`.

Each distinct value is parsed once and the result mapped back to the rows, so
a column of millions of rows with a few hundred periods is parsed quickly.

SQL. The ``sql_*`` helpers give the DuckDB expressions the rules use for the
same grain: the previous and next period, a consecutive index of periods,
and ``period_of`` / ``period_end`` / ``days_in_period``.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Any, Literal, cast

import numpy as np
import pandas as pd

from akad.errors import AkadError

Grain = Literal["day", "week", "month", "quarter", "year"]

#: The supported values of ``periods.grain``.
GRAINS: tuple[Grain, ...] = ("day", "week", "month", "quarter", "year")

# How each grain writes a period: for an error message and the CLI help.
_EXAMPLES: dict[str, str] = {
    "day":     "'2024-06-17', 20240617 or a date",
    "week":    "'2024-W25' or any date in the week",
    "month":   "'2024-06', 202406 or a date",
    "quarter": "'2024-Q2' or a date",
    "year":    "'2024', 2024 or a date",
}


_NAT = np.datetime64("NaT", "ns")


class PeriodParseError(AkadError, ValueError):
    """A period value cannot be read as a period of the grain."""


def check_grain(grain: str) -> Grain:
    if grain not in GRAINS:
        raise ValueError(f"periods.grain must be one of {', '.join(GRAINS)}, got {grain!r}")
    return cast(Grain, grain)


def examples(grain: str) -> str:
    """How a period of *grain* may be written, for a message."""
    return _EXAMPLES[check_grain(grain)]


# ── reading values ─────────────────────────────────────────────────────────

# The text forms of a period, tried in order: (pattern, the span it names).
# Other text is read as an ISO 8601 date or timestamp (a day).
_TEXT_FORMS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\d{4}"), "year"),
    (re.compile(r"\d{6}"), "month"),
    (re.compile(r"\d{8}"), "day"),
    (re.compile(r"\d{4}-\d{1,2}"), "month"),
    (re.compile(r"(\d{4})-?[Qq]([1-4])"), "quarter"),
    (re.compile(r"(\d{4})-?W(\d{2})"), "week"),
]
_TEXT_FORMATS = {r"\d{4}": "%Y", r"\d{6}": "%Y%m", r"\d{8}": "%Y%m%d", r"\d{4}-\d{1,2}": "%Y-%m"}


def _parse_text(texts: pd.Series) -> tuple[np.ndarray, np.ndarray]:
    """Parse text periods. Returns (datetime64[ns] start of the value, the
    span each value names: 'year', 'month', 'quarter', 'week' or 'day')."""
    texts = texts.astype(object).map(lambda v: v.strip() if isinstance(v, str) else v)
    out = np.full(len(texts), _NAT, dtype="datetime64[ns]")
    spans = np.full(len(texts), "day", dtype=object)
    todo = np.ones(len(texts), dtype=bool)
    as_str = texts.astype(str)
    for pattern, span in _TEXT_FORMS:
        hit = (as_str.str.fullmatch(pattern.pattern).to_numpy(dtype=bool)) & todo
        if not hit.any():
            continue
        todo &= ~hit
        spans[hit] = span
        chunk = as_str[hit]
        if pattern.pattern in _TEXT_FORMATS:
            out[hit] = _to_ns(pd.to_datetime(chunk, format=_TEXT_FORMATS[pattern.pattern], errors="coerce"))
        else:
            out[hit] = [_special_start(pattern, text, span) for text in chunk]
    if todo.any():
        out[todo] = _parse_iso(as_str[todo])
    return out, spans


def _special_start(pattern: re.Pattern[str], text: str, span: str) -> np.datetime64:
    match = pattern.fullmatch(text)
    if match is None:  # pragma: no cover - the caller matched it
        return _NAT
    year, number = int(match.group(1)), int(match.group(2))
    try:
        if span == "quarter":
            start = dt.date(year, (number - 1) * 3 + 1, 1)
        else:
            start = dt.date.fromisocalendar(year, number, 1)
        return np.datetime64(pd.Timestamp(start).to_datetime64(), "ns")
    except (ValueError, OverflowError, pd.errors.OutOfBoundsDatetime):
        return _NAT


def _parse_iso(texts: pd.Series) -> np.ndarray:
    """ISO 8601 dates and timestamps; anything else is NaT."""
    try:
        parsed = pd.to_datetime(texts, format="ISO8601", errors="coerce")
    except (ValueError, TypeError):
        # Different UTC offsets in one column: read them all in UTC.
        parsed = pd.to_datetime(texts, format="ISO8601", errors="coerce", utc=True)
    if isinstance(parsed.dtype, pd.DatetimeTZDtype):
        parsed = parsed.dt.tz_localize(None)
    return _to_ns(parsed)


def _to_ns(parsed: pd.Series) -> np.ndarray:
    """datetime64[ns] values; a date outside 1677-2262 (such as year 1) is NaT."""
    inside = parsed.notna() & (parsed >= pd.Timestamp.min) & (parsed <= pd.Timestamp.max)
    out = np.full(len(parsed), _NAT, dtype="datetime64[ns]")
    mask = inside.to_numpy(dtype=bool)
    if mask.any():
        out[mask] = parsed[mask].to_numpy(dtype="datetime64[ns]")
    return out


def _parse_uniques(uniques: pd.Series) -> tuple[np.ndarray, np.ndarray]:
    """Parse distinct, non-missing period values.

    Returns (datetime64[ns] start of each value, its span). A value that
    cannot be read is NaT."""
    n = len(uniques)
    out = np.full(n, _NAT, dtype="datetime64[ns]")
    spans = np.full(n, "day", dtype=object)
    if n == 0:
        return out, spans
    if pd.api.types.is_bool_dtype(uniques.dtype):
        return out, spans
    if pd.api.types.is_numeric_dtype(uniques.dtype):
        numbers = pd.to_numeric(uniques, errors="coerce").astype("float64").to_numpy()
        whole = np.isfinite(numbers) & (numbers == np.floor(numbers)) & (numbers >= 0)
        digits = pd.Series([str(int(v)) if ok else "" for v, ok in zip(numbers, whole, strict=True)], dtype=object)
        parsed, spans = _parse_text(digits)
        out[whole] = parsed[whole]
        return out, spans

    if pd.api.types.infer_dtype(uniques, skipna=False) == "string":
        return _parse_text(uniques)

    # A column of mixed Python objects: read each distinct value.
    is_text = np.zeros(n, dtype=bool)
    texts: list[str] = [""] * n
    for i, value in enumerate(uniques.astype(object).tolist()):
        read = _read_object(value)
        if isinstance(read, str):
            is_text[i], texts[i] = True, read
        elif read is not None:
            out[i] = read
    if is_text.any():
        parsed, text_spans = _parse_text(pd.Series([t for t, ok in zip(texts, is_text, strict=True) if ok]))
        out[is_text] = parsed
        spans[is_text] = text_spans
    return out, spans


def _read_object(value: Any) -> str | np.datetime64 | None:
    """One period value of an object column: text to parse (numbers become
    their digits), a timestamp, or None if it is not a period at all."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool | np.bool_):
        return None
    if isinstance(value, int | np.integer) or (
        isinstance(value, float | np.floating) and np.isfinite(value) and float(value).is_integer()
    ):
        return str(int(value)) if value >= 0 else None
    if isinstance(value, pd.Period):
        return np.datetime64(value.start_time.to_datetime64(), "ns")
    if isinstance(value, dt.date | np.datetime64):
        try:
            stamp = pd.Timestamp(value)
        except (ValueError, OverflowError, pd.errors.OutOfBoundsDatetime):
            return None
        if stamp.tzinfo is not None:
            stamp = stamp.tz_localize(None)
        return np.datetime64(stamp.to_datetime64(), "ns")
    return None


def _as_datetimes(values: pd.Series) -> tuple[np.ndarray, np.ndarray]:
    """Parse a column of periods. Returns (datetime64[ns] per row, True where
    a present value could not be read)."""
    if isinstance(values.dtype, pd.PeriodDtype):
        stamps = values.dt.start_time.to_numpy(dtype="datetime64[ns]")
        return stamps, np.zeros(len(values), dtype=bool)
    if pd.api.types.is_datetime64_any_dtype(values.dtype):
        if isinstance(values.dtype, pd.DatetimeTZDtype):
            values = values.dt.tz_localize(None)
        return values.to_numpy(dtype="datetime64[ns]"), np.zeros(len(values), dtype=bool)
    codes, uniques = pd.factorize(values, use_na_sentinel=True)
    distinct = pd.Series(uniques)
    parsed, _ = _parse_uniques(distinct)
    # Empty text counts as a missing period, as it always has.
    blank = np.array([isinstance(u, str) and not u.strip() for u in distinct.astype(object)], dtype=bool)
    unreadable_unique = np.isnat(parsed) & ~blank
    stamps = np.full(len(values), _NAT, dtype="datetime64[ns]")
    present = codes >= 0
    stamps[present] = parsed[codes[present]]
    unreadable = np.zeros(len(values), dtype=bool)
    unreadable[present] = unreadable_unique[codes[present]]
    return stamps, unreadable


def floor(stamps: np.ndarray, grain: str) -> np.ndarray:
    """Move datetime64 values to the start of their period of *grain*."""
    grain = check_grain(grain)
    stamps = np.array(stamps, dtype="datetime64[ns]")
    missing = np.isnat(stamps)
    # Integer arithmetic on NaT gives nonsense: work on a placeholder date.
    stamps[missing] = np.datetime64("1970-01-01", "ns")
    if grain == "day":
        out = stamps.astype("datetime64[D]")
    elif grain == "week":
        days = stamps.astype("datetime64[D]").astype(np.int64)
        # 1970-01-01 was a Thursday: (days + 3) % 7 is 0 on a Monday.
        out = (days - (days + 3) % 7).astype("datetime64[D]")
    elif grain == "month":
        out = stamps.astype("datetime64[M]")
    elif grain == "quarter":
        months = stamps.astype("datetime64[M]").astype(np.int64)
        out = (months - months % 3).astype("datetime64[M]")
    else:
        out = stamps.astype("datetime64[Y]")
    result = out.astype("datetime64[ns]")
    result[missing] = _NAT
    return result


def normalise(values: pd.Series, grain: str = "month") -> tuple[pd.Series, pd.Series]:
    """Read a period column and move every value to the start of its period.

    Returns (timestamps, unreadable): missing values and values that cannot
    be read are NaT in the first, and *unreadable* is True for the latter.
    """
    stamps, unreadable = _as_datetimes(values)
    start = pd.Series(floor(stamps, grain), index=values.index, name=values.name)
    return start, pd.Series(unreadable, index=values.index, name=values.name)


def unreadable_message(values: pd.Series, unreadable: pd.Series, grain: str, column: str | None) -> str:
    """'3 value(s) of column 'period' cannot be read as a month, e.g. '2024-13' ...'"""
    count = int(unreadable.sum())
    example = values[unreadable.to_numpy()].iloc[0]
    if isinstance(example, np.generic):
        example = example.item()
    where = f"column {column!r}" if column else "the period column"
    return (
        f"{count} value(s) of {where} cannot be read as a {grain}, e.g. {example!r}; "
        f"write a {grain} as {examples(grain)}"
    )


def to_period_start(values: pd.Series, grain: str = "month", column: str | None = None) -> pd.Series:
    """Normalise a period column to timestamps at the start of each period.

    Missing values stay missing. Raises :class:`PeriodParseError`, naming an
    example, if any present value cannot be read.
    """
    start, unreadable = normalise(values, grain)
    if unreadable.any():
        raise PeriodParseError(unreadable_message(values, unreadable, grain, column))
    return start


def _span_end(start: pd.Timestamp, span: str) -> pd.Timestamp:
    if span == "year":
        return start + pd.offsets.YearEnd(0)
    if span == "quarter":
        return start + pd.offsets.QuarterEnd(0)
    if span == "month":
        return start + pd.offsets.MonthEnd(0)
    if span == "week":
        return start + pd.Timedelta(days=6)
    return start


def value_bounds(value: Any, grain: str = "month") -> tuple[dt.date, dt.date]:
    """The first and last period of *grain* that one written value covers.

    ``'2024-06'`` covers the days 2024-06-01 to 2024-06-30 at day grain and
    the month 2024-06 at month grain; ``'2024-06-17'`` covers only the month
    of that day at month grain. Raises :class:`PeriodParseError`."""
    grain = check_grain(grain)
    if isinstance(value, pd.Period):
        start, end = value.start_time, value.end_time
    else:
        stamps, spans = _parse_uniques(pd.Series([value], dtype=object))
        if np.isnat(stamps[0]):
            raise PeriodParseError(f"cannot read {value!r} as a {grain}; write a {grain} as {examples(grain)}")
        start = pd.Timestamp(stamps[0])
        end = _span_end(start, str(spans[0]))
    first, last = floor(np.array([start.to_datetime64(), end.to_datetime64()]), grain)
    return pd.Timestamp(first).date(), pd.Timestamp(last).date()


def period_start(value: Any, grain: str = "month") -> dt.date:
    """The start of the period of *grain* that contains one written value."""
    return value_bounds(value, grain)[0]


def format_period(value: dt.date | dt.datetime, grain: str = "month") -> str:
    """A period as text that ``--periods`` reads back: ``2024-06-17`` (day,
    and the Monday of a week), ``2024-06``, ``2024-Q2``, ``2024``."""
    if grain == "month":
        return value.strftime("%Y-%m")
    if grain == "quarter":
        return f"{value.year}-Q{(value.month - 1) // 3 + 1}"
    if grain == "year":
        return f"{value.year:04d}"
    return value.strftime("%Y-%m-%d")


def shift_date(value: dt.date, grain: str, steps: int) -> dt.date:
    """The start of the period *steps* periods after the one starting at *value*."""
    grain = check_grain(grain)
    if grain in ("day", "week"):
        return value + dt.timedelta(days=steps * (7 if grain == "week" else 1))
    months = steps * {"month": 1, "quarter": 3, "year": 12}[grain]
    shifted: dt.date = (pd.Timestamp(value) + pd.DateOffset(months=months)).date()
    return shifted


# ── SQL for the rules ──────────────────────────────────────────────────────

_STEP: dict[str, tuple[int, str]] = {
    "day": (1, "DAY"), "week": (7, "DAY"), "month": (1, "MONTH"), "quarter": (3, "MONTH"), "year": (1, "YEAR"),
}
_TRUNC = {"day": "day", "week": "week", "month": "month", "quarter": "quarter", "year": "year"}


def sql_shift(period_sql: str, grain: str, steps: int) -> str:
    """The period *steps* periods after (negative: before) *period_sql*."""
    size, unit = _STEP[check_grain(grain)]
    amount = size * steps
    sign = "+" if amount >= 0 else "-"
    return f"({period_sql} {sign} INTERVAL {abs(amount)} {unit})"


def sql_series(first_sql: str, last_sql: str, grain: str) -> str:
    """A table function giving every period from *first_sql* to *last_sql*
    (both period starts, both included), one row per period."""
    size, unit = _STEP[check_grain(grain)]
    return f"generate_series({first_sql}, {last_sql}, INTERVAL {size} {unit})"


def sql_index(period_sql: str, grain: str) -> str:
    """Periods as consecutive integers, so that a gap shows as a jump."""
    grain = check_grain(grain)
    if grain == "day":
        return f"date_diff('day', DATE '1970-01-01', CAST({period_sql} AS DATE))"
    if grain == "week":
        # 1970-01-05 was a Monday; a week period always starts on a Monday.
        return f"(date_diff('day', DATE '1970-01-05', CAST({period_sql} AS DATE)) // 7)"
    if grain == "month":
        return f"(year({period_sql}) * 12 + month({period_sql}))"
    if grain == "quarter":
        return f"(year({period_sql}) * 4 + quarter({period_sql}))"
    return f"year({period_sql})"


def sql_period_of(value_sql: str, grain: str) -> str:
    """The period (its first day) that contains a date."""
    return f"date_trunc('{_TRUNC[check_grain(grain)]}', CAST({value_sql} AS TIMESTAMP))"


def sql_period_end(value_sql: str, grain: str) -> str:
    """The last calendar day of the period that contains a date."""
    grain = check_grain(grain)
    if grain == "month":
        return f"last_day(CAST({value_sql} AS TIMESTAMP))"
    if grain == "day":
        return f"CAST(CAST({value_sql} AS TIMESTAMP) AS DATE)"
    start = sql_period_of(value_sql, grain)
    return f"CAST({sql_shift(start, grain, 1)} - INTERVAL 1 DAY AS DATE)"


def sql_days_in_period(value_sql: str, grain: str) -> str:
    """The number of days in the period that contains a date."""
    grain = check_grain(grain)
    if grain == "month":
        return f"day(last_day(CAST({value_sql} AS TIMESTAMP)))"
    if grain == "day":
        return f"(CASE WHEN {value_sql} IS NULL THEN NULL ELSE 1 END)"
    if grain == "week":
        return f"(CASE WHEN {value_sql} IS NULL THEN NULL ELSE 7 END)"
    start = sql_period_of(value_sql, grain)
    return f"date_diff('day', {start}, {sql_shift(start, grain, 1)})"


__all__ = [
    "GRAINS", "Grain", "PeriodParseError",
    "check_grain", "examples", "floor", "format_period", "normalise", "period_start", "shift_date",
    "sql_days_in_period", "sql_index", "sql_period_end", "sql_period_of", "sql_series", "sql_shift",
    "to_period_start", "unreadable_message", "value_bounds",
]
