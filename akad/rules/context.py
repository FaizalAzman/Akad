"""The datasets of one validation run.

A :class:`RuleContext` maps each dataset alias to a pandas DataFrame or a
PyArrow Table and registers them as views in an in-process DuckDB connection,
so that a compiled rule can join, group and look back across them. DuckDB
scans a registered Arrow table in place, without a copy. Either kind gives
the same results: in an Arrow table a floating-point NaN is read as NULL, as
DuckDB reads NaN in a DataFrame.

Periods. A dataset that has the contract's period column is *periodic*. Its
period column may hold ``'2024-06'`` strings, dates, timestamps, pandas
``Period`` values or ``202406`` integers (see :mod:`akad.rules.grain`); the
context moves each value to the start of its period of ``periods.grain``
(day, ISO week, month, quarter or year). A value that is missing or cannot be
read gives a row *without a period*.

The batch. Each periodic dataset has a batch: the periods given at run time,
or else every period from its own earliest to its own latest one. Rules see:

- row rules, aggregate rules, ``equal`` / ``compare`` reconciliations and
  the left side of ``exists``, ``not_exists`` and ``lookup``: the rows in the
  batch and the rows without a period (grouped by period, those form a NULL
  group of their own);
- temporal and transition rules: the rows in the batch as the current
  period, joined to the period before it, which may lie before the batch.
  They skip rows without a period and say how many they skipped;
- the right side of ``exists``, ``not_exists``, ``lookup`` and
  ``when_exists``: every row of the dataset, so a record from before the
  batch is still on record.

Keys. Rules join rows by key with ``IS NOT DISTINCT FROM``: a NULL key value
matches another NULL, so rows whose key holds NULL form one entity of their
own. A rule says in its message how many rows of a dataset have such a key.

The primary dataset is only kept for the batch, the period before it, and its
rows without a period.

The DuckDB session. The connection is in-memory and locked down: it cannot
read or write files, reach the network or install or load extensions, its
time zone is UTC (so a verdict never depends on the machine's time zone), and
its settings cannot be changed once it is open. :class:`RuleLimits` caps its
memory, its threads and the time one rule may run.
"""
from __future__ import annotations

import datetime as dt
import math
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, TypeAlias

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as _pc

from akad.errors import AkadError
from akad.models.contract import PRIMARY_ALIAS, DataContract, RuleMeta
from akad.readers.base import arrow_to_pandas
from akad.rules import grain as grains
from akad.rules.expr import ExpressionError, Scope, quote

# pyarrow.compute builds its functions at import time, so type checkers cannot see them.
pc: Any = _pc


class RuleEvaluationError(AkadError):
    """A rule cannot be evaluated: a dataset, column or backend is missing."""


def month_start(value: Any) -> dt.date:
    """Parse one month given as '2024-06', a date or 202406."""
    return grains.period_start(value, "month")


def to_month_start(values: pd.Series) -> pd.Series:
    """Normalise a period column to timestamps at the first day of the month.

    Raises :class:`~akad.rules.grain.PeriodParseError` if a value cannot be
    read (see :func:`akad.rules.grain.to_period_start` for other grains)."""
    return grains.to_period_start(values, "month")


def parse_periods(
    spec: str | tuple[Any, Any] | None, grain: str = "month",
) -> tuple[dt.date, dt.date] | None:
    """Parse the periods of a run: ``'2023-12..2024-12'``, ``'2024-06'`` or a
    (first, last) pair. Returns (first period, last period), both inclusive,
    as the start of each period of *grain*.

    A value coarser than the grain covers all of its periods: at day grain
    ``'2024-06'`` is 2024-06-01 to 2024-06-30."""
    if spec is None:
        return None
    if isinstance(spec, str):
        first, _, last = spec.partition("..")
        spec = (first.strip(), (last or first).strip())
    try:
        first_period = grains.value_bounds(spec[0], grain)[0]
        last_period = grains.value_bounds(spec[1], grain)[1]
    except grains.PeriodParseError as exc:
        raise ValueError(f"periods: {exc}") from None
    if last_period < first_period:
        raise ValueError(f"periods: {spec[1]} is before {spec[0]}")
    return first_period, last_period


def _sql_date(value: dt.date) -> str:
    return f"TIMESTAMP '{value.isoformat()} 00:00:00'"


_NUMERIC_TYPES = (
    "TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT",
    "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT",
    "FLOAT", "DOUBLE", "DECIMAL",
)


_INTERNAL_ROW_COL = "__akad_row"


def find_case_collisions(columns: list[str]) -> list[tuple[str, str]]:
    seen: dict[str, str] = {}
    collisions: list[tuple[str, str]] = []
    for col in columns:
        low = col.lower()
        if low in seen and seen[low] != col:
            collisions.append((seen[low], col))
        else:
            seen[low] = col
    return collisions


#: A dataset of the rule context: a pandas DataFrame or a PyArrow Table.
Frame: TypeAlias = pd.DataFrame | pa.Table


@dataclass
class _Prepared:
    frame:      Frame | None = None
    error:      str | None = None        # the frame cannot be used at all
    unreadable: str | None = None        # some period values cannot be read
    missing:    int = 0                  # rows without a period


def _prepare_frame(
    frame: Frame,
    column: str | None,
    grain: str,
    window: tuple[dt.date, dt.date] | None,
) -> _Prepared:
    """Number the rows and normalise the period column. With *window*, keep
    only the rows of those periods and the rows without a period."""
    if isinstance(frame, pa.Table):
        return _prepare_table(frame, column, grain, window)
    collisions = find_case_collisions([str(c) for c in frame.columns])
    if collisions:
        pairs = ", ".join(f"{a!r}/{b!r}" for a, b in collisions)
        return _Prepared(error=f"case-insensitive column name collision: {pairs}")
    # Shallow copy avoids duplicating every column buffer in memory.
    prepared = frame.copy(deep=False)
    prepared[_INTERNAL_ROW_COL] = range(1, len(prepared) + 1)
    result = _Prepared()
    if column is not None and column in prepared.columns:
        try:
            periods, unreadable = grains.normalise(prepared[column], grain)
        except Exception as exc:
            return _Prepared(error=f"cannot read column {column!r} as {grain}s: {exc}")
        if unreadable.any():
            result.unreadable = grains.unreadable_message(prepared[column], unreadable, grain, column)
        prepared[column] = periods
        if window is not None:
            keep = (periods >= pd.Timestamp(window[0])) & (periods <= pd.Timestamp(window[1])) | periods.isna()
            if not keep.all():  # no copy when the window holds every row
                prepared = prepared[keep]
        result.missing = int(prepared[column].isna().sum())
    result.frame = prepared
    return result


def period_timestamps(periods: pd.Series) -> pa.Array:
    """Normalised periods (``datetime64[ns]``, NaT for none) as an Arrow
    ``timestamp[ns]`` array with nulls, the type DuckDB gives the same
    column of a DataFrame."""
    return pa.array(periods.to_numpy(dtype="datetime64[ns]"), type=pa.timestamp("ns"), from_pandas=True)


def nan_as_null(table: pa.Table) -> pa.Table:
    """*table* with NaN in its floating-point columns replaced by null.

    DuckDB reads NaN in a pandas column as NULL but keeps it as NaN in an
    Arrow column; this makes an Arrow table read like the same DataFrame.
    Only a column that holds a NaN is rewritten."""
    for i, field_ in enumerate(table.schema):
        if not pa.types.is_floating(field_.type):
            continue
        values = table.column(i)
        nan = pc.is_nan(values)
        if pc.any(nan).as_py():
            table = table.set_column(i, field_, pc.if_else(nan, pa.scalar(None, field_.type), values))
    return table


def _prepare_table(
    table: pa.Table,
    column: str | None,
    grain: str,
    window: tuple[dt.date, dt.date] | None,
) -> _Prepared:
    """:func:`_prepare_frame` for an Arrow table. Columns are shared with
    *table*, not copied, except the period column, a column with NaN and,
    when *window* drops rows, the rows kept."""
    names = [str(c) for c in table.column_names]
    collisions = find_case_collisions(names)
    if collisions:
        pairs = ", ".join(f"{a!r}/{b!r}" for a, b in collisions)
        return _Prepared(error=f"case-insensitive column name collision: {pairs}")
    table = nan_as_null(table)
    numbers = pa.array(np.arange(1, table.num_rows + 1, dtype=np.int64))
    if _INTERNAL_ROW_COL in names:
        table = table.set_column(names.index(_INTERNAL_ROW_COL), _INTERNAL_ROW_COL, numbers)
    else:
        table = table.append_column(_INTERNAL_ROW_COL, numbers)
    result = _Prepared()
    if column is not None and column in names:
        values = arrow_to_pandas(table.select([column]))[column]
        try:
            periods, unreadable = grains.normalise(values, grain)
        except Exception as exc:
            return _Prepared(error=f"cannot read column {column!r} as {grain}s: {exc}")
        if unreadable.any():
            result.unreadable = grains.unreadable_message(values, unreadable, grain, column)
        del values
        table = table.set_column(names.index(column), column, period_timestamps(periods))
        if window is not None:
            keep = (periods >= pd.Timestamp(window[0])) & (periods <= pd.Timestamp(window[1])) | periods.isna()
            if not keep.all():  # no copy when the window holds every row
                table = table.filter(pa.array(keep.to_numpy(dtype=bool)))
        result.missing = table.column(column).null_count
    result.frame = table
    return result


def _column_names(frame: Frame) -> list[str]:
    return [str(c) for c in (frame.column_names if isinstance(frame, pa.Table) else frame.columns)]


#: Environment variables read by :meth:`RuleLimits.from_env`.
ENV_MEMORY_LIMIT = "AKAD_DUCKDB_MEMORY_LIMIT"
ENV_THREADS = "AKAD_DUCKDB_THREADS"
ENV_RULE_TIMEOUT = "AKAD_RULE_TIMEOUT_SECONDS"


@dataclass(frozen=True)
class RuleLimits:
    """Operator limits for the DuckDB session that runs the SQL rules.

    ``memory_limit``: the most memory DuckDB may use, as a DuckDB size such as
    ``"2GB"`` or ``"512MiB"``. ``threads``: the number of threads DuckDB may
    use. ``timeout_seconds``: the longest one rule may run; a rule that runs
    longer is stopped and reported as ERROR. ``None`` keeps DuckDB's default
    (about 80% of RAM, every core) or sets no time limit.

    A field left as ``None`` falls back to its environment variable:
    ``AKAD_DUCKDB_MEMORY_LIMIT``, ``AKAD_DUCKDB_THREADS`` and
    ``AKAD_RULE_TIMEOUT_SECONDS`` (see :meth:`resolve`).
    """

    memory_limit:    str | None = None
    threads:         int | None = None
    timeout_seconds: float | None = None

    def __post_init__(self) -> None:
        if self.memory_limit is not None and (
            not isinstance(self.memory_limit, str) or not self.memory_limit.strip()
        ):
            raise ValueError(f"memory_limit must be a DuckDB size such as '2GB', got {self.memory_limit!r}")
        if self.threads is not None and (
            isinstance(self.threads, bool) or not isinstance(self.threads, int) or self.threads < 1
        ):
            raise ValueError(f"threads must be a whole number of 1 or more, got {self.threads!r}")
        if self.timeout_seconds is not None and (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, int | float)
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds <= 0
        ):
            raise ValueError(f"timeout_seconds must be a number of seconds above 0, got {self.timeout_seconds!r}")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> RuleLimits:
        """The limits set in the environment; unset or empty variables give ``None``."""
        env = os.environ if environ is None else environ

        def read(name: str) -> str | None:
            value = env.get(name, "").strip()
            return value or None

        memory, threads, timeout = read(ENV_MEMORY_LIMIT), read(ENV_THREADS), read(ENV_RULE_TIMEOUT)
        try:
            thread_count = int(threads) if threads is not None else None
        except ValueError:
            raise ValueError(f"{ENV_THREADS} must be a whole number of 1 or more, got {threads!r}") from None
        try:
            seconds = float(timeout) if timeout is not None else None
        except ValueError:
            raise ValueError(f"{ENV_RULE_TIMEOUT} must be a number of seconds above 0, got {timeout!r}") from None
        try:
            return cls(memory_limit=memory, threads=thread_count, timeout_seconds=seconds)
        except ValueError as exc:
            raise ValueError(
                f"{exc} (from {ENV_MEMORY_LIMIT}, {ENV_THREADS} or {ENV_RULE_TIMEOUT})"
            ) from None

    @classmethod
    def resolve(cls, given: RuleLimits | None = None, environ: Mapping[str, str] | None = None) -> RuleLimits:
        """*given*, with each ``None`` field taken from the environment."""
        env = cls.from_env(environ)
        if given is None:
            return env
        return cls(
            memory_limit=given.memory_limit if given.memory_limit is not None else env.memory_limit,
            threads=given.threads if given.threads is not None else env.threads,
            timeout_seconds=given.timeout_seconds if given.timeout_seconds is not None else env.timeout_seconds,
        )


def connect_duckdb(limits: RuleLimits | None = None) -> Any:
    """Open the locked-down in-memory DuckDB session the rules run on.

    No file, network or extension access; time zone UTC; *limits* applied;
    the configuration is then locked so that no query can change it.
    """
    import duckdb

    limits = limits or RuleLimits()
    config: dict[str, Any] = {
        "enable_external_access":       False,
        "autoinstall_known_extensions": False,
        "autoload_known_extensions":    False,
    }
    if limits.memory_limit is not None:
        config["memory_limit"] = limits.memory_limit.strip()
    if limits.threads is not None:
        config["threads"] = limits.threads
    try:
        con = duckdb.connect(":memory:", config=config)
    except duckdb.Error as exc:
        raise RuleEvaluationError(
            f"cannot open the DuckDB session (memory_limit={limits.memory_limit!r}, threads={limits.threads!r}): "
            f"{exc}. Check {ENV_MEMORY_LIMIT} and {ENV_THREADS}"
        ) from exc
    try:
        # TimeZone comes from the built-in ICU extension and cannot be given in
        # the connect config, so it is set before the configuration is locked.
        con.execute("SET TimeZone = 'UTC'")
        con.execute("SET lock_configuration = true")
    except Exception:
        con.close()
        raise
    return con


class RuleWatchdog:
    """Stops the running query once a rule has run for longer than allowed.

    Used as a context manager around everything one rule runs. After
    *seconds* a background thread calls ``con.interrupt()`` (repeatedly, until
    the rule ends) and sets :attr:`expired`, so the caller can report the
    failure as a time-out. With *seconds* ``None`` it does nothing.
    """

    def __init__(self, con: Any, seconds: float | None):
        self.seconds = seconds
        self.expired = False
        self._con = con
        self._done = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> RuleWatchdog:
        if self.seconds is not None and self._con is not None:
            self._thread = threading.Thread(target=self._watch, name="akad-rule-watchdog", daemon=True)
            self._thread.start()
        return self

    def _watch(self) -> None:
        if self._done.wait(self.seconds):
            return
        self.expired = True
        # An interrupt that arrives between two queries of one rule is lost,
        # so keep interrupting until the rule gives up.
        while not self._done.is_set():
            self._con.interrupt()
            self._done.wait(0.05)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._done.set()
        if self._thread is not None:
            self._thread.join()


def _is_numeric_type(sql_type: str) -> bool:
    """True for the SQL types that ROUND and subtraction accept."""
    return sql_type.upper().split("(")[0].strip() in _NUMERIC_TYPES


@dataclass
class RuleContext:
    """Everything a compiled rule needs to run."""

    contract:      DataContract
    frames:        dict[str, Frame]
    con:           Any = None                       # duckdb connection
    # The periods given at run time; without them, the earliest and latest
    # period of any periodic dataset. Rules use bounds[alias] instead.
    first_period:  dt.date | None = None
    last_period:   dt.date | None = None
    max_keys:      int = 20                         # 0 = report every violating key
    limits:        RuleLimits = field(default_factory=RuleLimits)
    load_errors:   dict[str, str] = field(default_factory=dict)
    backend_error: str | None = None
    # The batch of each periodic dataset: (first period, last period). A
    # periodic dataset with no period at all has no entry.
    bounds:        dict[str, tuple[dt.date, dt.date]] = field(default_factory=dict)
    # The rows of each periodic dataset that have no period (missing or unreadable).
    rows_without_period: dict[str, int] = field(default_factory=dict)
    # Per dataset, why some of its period values cannot be read.
    period_errors: dict[str, str] = field(default_factory=dict)
    _non_numeric:  dict[str, frozenset[str]] = field(default_factory=dict, repr=False)
    _null_keys:    dict[tuple[str, tuple[str, ...]], int] = field(default_factory=dict, repr=False)

    # ── construction ────────────────────────────────────────────────────────

    @classmethod
    def build(
        cls,
        contract: DataContract,
        frames: dict[str, Frame],
        *,
        periods: str | tuple[Any, Any] | None = None,
        max_keys: int = 20,
        load_errors: dict[str, str] | None = None,
        limits: RuleLimits | None = None,
        period_errors: dict[str, str] | None = None,
    ) -> RuleContext:
        """Normalise the period columns, fix the batch and register the views.

        Each frame is a pandas DataFrame or a PyArrow Table (registered
        without a copy).

        *limits* caps the DuckDB session; fields left ``None`` are read from
        the environment (see :class:`RuleLimits`). *period_errors* names the
        datasets whose period values the caller already found unreadable
        (and normalised to missing), as :attr:`period_errors` does.
        """
        ctx = cls(
            contract=contract, frames={}, max_keys=max_keys, load_errors=dict(load_errors or {}),
            limits=RuleLimits.resolve(limits), period_errors=dict(period_errors or {}),
        )
        batch = parse_periods(periods, ctx.grain)
        # The primary dataset keeps the batch and the period before it (for
        # the look-back of temporal and transition rules); the other
        # datasets keep their whole history.
        window = None
        if batch is not None:
            window = (grains.shift_date(batch[0], ctx.grain, -1), batch[1])

        for alias, frame in frames.items():
            ctx._add_frame(alias, frame, batch, window if alias == PRIMARY_ALIAS else None)

        if batch is not None:
            ctx.first_period, ctx.last_period = batch
        elif ctx.bounds:
            ctx.first_period = min(first for first, _ in ctx.bounds.values())
            ctx.last_period = max(last for _, last in ctx.bounds.values())

        try:
            import duckdb  # noqa: F401
        except ImportError:
            ctx.backend_error = (
                "aggregate, reconciliation, temporal and transition rules need DuckDB: "
                "pip install 'akad-framework[rules]'"
            )
            return ctx
        ctx.con = connect_duckdb(ctx.limits)
        for alias, frame in ctx.frames.items():
            ctx.con.register(alias, frame)
        return ctx

    def _add_frame(
        self,
        alias: str,
        frame: Frame,
        batch: tuple[dt.date, dt.date] | None,
        window: tuple[dt.date, dt.date] | None,
    ) -> None:
        """Prepare one dataset and record its batch and its rows without a period."""
        column = self.period_column
        prepared = _prepare_frame(frame, column, self.grain, window)
        if prepared.error is not None or prepared.frame is None:
            self.load_errors[alias] = prepared.error or "failed to prepare frame"
            return
        self.frames[alias] = prepared.frame
        if prepared.unreadable is not None:
            self.period_errors.setdefault(alias, prepared.unreadable)
        if column is None or column not in _column_names(prepared.frame):
            return
        self.rows_without_period[alias] = prepared.missing
        if batch is not None:
            self.bounds[alias] = batch
            return
        if isinstance(prepared.frame, pa.Table):
            extremes = pc.min_max(prepared.frame.column(column))
            low, high = extremes["min"].as_py(), extremes["max"].as_py()
            if low is not None:
                self.bounds[alias] = (pd.Timestamp(low).date(), pd.Timestamp(high).date())
            return
        periods_of = prepared.frame[column]
        if periods_of.notna().any():
            self.bounds[alias] = (periods_of.min().date(), periods_of.max().date())

    def watchdog(self) -> RuleWatchdog:
        """A time limit for one rule (see :class:`RuleWatchdog`)."""
        return RuleWatchdog(self.con, self.limits.timeout_seconds)

    def close(self) -> None:
        if self.con is not None:
            self.con.close()
            self.con = None

    # ── lookups used by the validators ──────────────────────────────────────

    @property
    def period_column(self) -> str | None:
        return self.contract.periods.column if self.contract.periods else None

    @property
    def grain(self) -> str:
        """The contract's ``periods.grain`` (``month`` without a periods section)."""
        return self.contract.periods.grain if self.contract.periods else "month"

    def format_period(self, value: dt.date) -> str:
        return grains.format_period(value, self.grain)

    def shift(self, period_sql: str, steps: int) -> str:
        """SQL for the period *steps* periods after *period_sql* (before, if negative)."""
        return grains.sql_shift(period_sql, self.grain, steps)

    def period_index(self, period_sql: str) -> str:
        """SQL numbering the periods consecutively, so a gap shows as a jump."""
        return grains.sql_index(period_sql, self.grain)

    def table(self, alias: str) -> str:
        """The SQL name of a dataset, or an error that explains why it is unusable."""
        if self.backend_error:
            raise RuleEvaluationError(self.backend_error)
        if alias in self.load_errors:
            raise RuleEvaluationError(f"dataset {alias!r} could not be read: {self.load_errors[alias]}")
        if alias not in self.frames:
            known = ", ".join(sorted(self.frames)) or "none"
            raise RuleEvaluationError(f"dataset {alias!r} is not declared (declared: {known})")
        return quote(alias)

    def columns(self, alias: str) -> frozenset[str]:
        self.table(alias)
        return frozenset(c for c in _column_names(self.frames[alias]) if c != _INTERNAL_ROW_COL)

    def require_columns(self, alias: str, names: list[str]) -> None:
        missing = [n for n in names if n not in self.columns(alias)]
        if missing:
            raise RuleEvaluationError(f"dataset {alias!r} has no column(s) {missing}")

    def is_periodic(self, alias: str) -> bool:
        return self.period_column is not None and self.period_column in self.columns(alias)

    def period_ref(self, alias: str, sql_alias: str) -> str | None:
        """SQL for the period column of *alias*, or None if it has none."""
        if self.period_column is None or not self.is_periodic(alias):
            return None
        return f"{sql_alias}.{quote(self.period_column)}"

    def require_periodic(self, alias: str) -> str:
        """The period column of *alias*; an error if the dataset has none, or
        if some of its period values cannot be read (a rule that steps from
        period to period cannot be trusted then)."""
        if self.period_column is None:
            raise RuleEvaluationError("the contract declares no `periods` section")
        if not self.is_periodic(alias):
            raise RuleEvaluationError(f"dataset {alias!r} has no period column {self.period_column!r}")
        if alias in self.period_errors:
            raise RuleEvaluationError(f"dataset {alias!r}: {self.period_errors[alias]}")
        return self.period_column

    def entity_key(self, alias: str, override: list[str] | None = None) -> list[str]:
        """The columns that identify one entity of *alias* across months."""
        key = override or (self.contract.periods.keys.get(alias) if self.contract.periods else None)
        if not key:
            raise RuleEvaluationError(f"periods.keys has no entry for dataset {alias!r}")
        self.require_columns(alias, key)
        return list(key)

    def row_key(self, alias: str) -> list[str]:
        """The columns reported for a violating row of *alias*: its entity key
        (if declared) and its period (if it has one)."""
        declared = self.contract.periods.keys.get(alias, []) if self.contract.periods else []
        key = [c for c in declared if c in self.columns(alias)]
        if self.is_periodic(alias) and self.period_column not in key:
            key.append(str(self.period_column))
        return key

    def non_numeric_columns(self, alias: str) -> frozenset[str]:
        """The columns of *alias* that hold text, truth values or dates, as the
        SQL backend types them. A rule's tolerance leaves their comparisons alone."""
        if alias not in self._non_numeric:
            self.table(alias)
            described = self.con.execute(f"DESCRIBE {quote(alias)}").fetchall()
            self._non_numeric[alias] = frozenset(
                str(name) for name, sql_type, *_ in described if not _is_numeric_type(str(sql_type))
            )
        return self._non_numeric[alias]

    def scope(self, default: str | None = None, **tables: tuple[str, str]) -> Scope:
        """A name scope: each keyword is ``prefix=(dataset alias, SQL alias)``."""
        return Scope(
            tables={prefix: (sql_alias, self.columns(alias)) for prefix, (alias, sql_alias) in tables.items()},
            default=default,
            non_numeric={prefix: self.non_numeric_columns(alias) for prefix, (alias, _) in tables.items()},
            grain=self.grain,
        )

    # ── the batch ───────────────────────────────────────────────────────────

    def batch_contains(self, alias: str, period_sql: str) -> str:
        """True where the period *period_sql* is in the batch of *alias*."""
        bounds = self.bounds.get(alias)
        if bounds is None:
            return "FALSE"
        return f"({period_sql} BETWEEN {_sql_date(bounds[0])} AND {_sql_date(bounds[1])})"

    def in_batch(self, alias: str, sql_alias: str, *, keep_missing: bool = False) -> str:
        """True for the rows of *alias* in its batch. A dataset without a
        period column is never filtered. With *keep_missing*, rows without a
        period are kept too (row-level checks report their defects)."""
        ref = self.period_ref(alias, sql_alias)
        if ref is None:
            return "TRUE"
        inside = self.batch_contains(alias, ref)
        return f"({inside} OR {ref} IS NULL)" if keep_missing else inside

    def skipped_note(self, aliases: list[str]) -> str | None:
        """'3 row(s) of 'snapshot' have no period and were not checked', or None."""
        parts = [
            f"{self.rows_without_period[a]} row(s) of {a!r}"
            for a in dict.fromkeys(aliases) if self.rows_without_period.get(a)
        ]
        if not parts:
            return None
        return f"{' and '.join(parts)} have no {self.grain} (missing or unreadable) and were not checked by this rule"

    def null_key_rows(self, alias: str, key: list[str]) -> int:
        """The rows of *alias* with a NULL in at least one of the *key* columns."""
        cache = (alias, tuple(key))
        if cache not in self._null_keys:
            frame = self.frames.get(alias)
            present = [c for c in key if frame is not None and c in _column_names(frame)]
            if frame is None or not present:
                self._null_keys[cache] = 0
            elif isinstance(frame, pa.Table):
                missing = pc.is_null(frame.column(present[0]))
                for name in present[1:]:
                    missing = pc.or_(missing, pc.is_null(frame.column(name)))
                self._null_keys[cache] = int(pc.sum(missing).as_py() or 0)
            else:
                self._null_keys[cache] = int(frame[present].isna().any(axis=1).sum())
        return self._null_keys[cache]

    def null_key_note(self, keys: list[tuple[str, list[str]]]) -> str | None:
        """"2 row(s) of 'snapshot' have a NULL in key ['fid'] ...", or None."""
        parts = []
        for alias, key in dict.fromkeys((a, tuple(k)) for a, k in keys):
            count = self.null_key_rows(alias, list(key))
            if count:
                parts.append(f"{count} row(s) of {alias!r} have a NULL in key {list(key)}")
        if not parts:
            return None
        return f"{' and '.join(parts)}; NULL is matched as a key value of its own (NULL matches NULL)"

    # ── conditions shared by every rule type ────────────────────────────────

    def effective(self, rule: RuleMeta, period_sql: str | None) -> str:
        """True for the months in which *rule* is in force.

        A rule applies to period t if ``effective_from`` is not after the last
        day of t, and ``effective_to`` is not before its first day.
        """
        if period_sql is None:
            return "TRUE"
        parts = []
        if rule.effective_from:
            end = grains.sql_period_end(period_sql, self.grain)
            parts.append(f"{end} >= DATE '{rule.effective_from.isoformat()}'")
        if rule.effective_to:
            parts.append(f"CAST({period_sql} AS DATE) <= DATE '{rule.effective_to.isoformat()}'")
        return "(" + " AND ".join(parts) + ")" if parts else "TRUE"

    def not_overridden(self, rule: RuleMeta, alias: str, sql_alias: str) -> str:
        """True for the rows a soft rule still applies to (override not set)."""
        if rule.override_column is None:
            return "TRUE"
        self.require_columns(alias, [rule.override_column])
        return f"(NOT COALESCE({sql_alias}.{quote(rule.override_column)}, FALSE))"

    def first_period_sql(self, alias: str | None = None) -> str:
        """The first period of the batch of *alias* (of the run, without one)."""
        first = self.bounds[alias][0] if alias in self.bounds else (None if alias else self.first_period)
        if first is None:
            raise RuleEvaluationError("the batch has no periods")
        return _sql_date(first)

    def last_period_sql(self, alias: str | None = None) -> str:
        """The last period of the batch of *alias* (of the run, without one)."""
        last = self.bounds[alias][1] if alias in self.bounds else (None if alias else self.last_period)
        if last is None:
            raise RuleEvaluationError("the batch has no periods")
        return _sql_date(last)


__all__ = [
    "ENV_MEMORY_LIMIT",
    "ENV_RULE_TIMEOUT",
    "ENV_THREADS",
    "ExpressionError",
    "Frame",
    "RuleContext",
    "RuleEvaluationError",
    "RuleLimits",
    "RuleWatchdog",
    "connect_duckdb",
    "month_start",
    "nan_as_null",
    "parse_periods",
    "period_timestamps",
    "to_month_start",
]
