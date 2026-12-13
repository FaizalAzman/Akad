"""The datasets of one validation run.

A :class:`RuleContext` maps each dataset alias to a DataFrame and registers
the frames as views in an in-process DuckDB connection, so that a compiled
rule can join, group and look back across them.

Months. A dataset that has the contract's period column is *periodic*. Its
period column may hold ``'2024-06'`` strings, dates, timestamps or ``202406``
integers; the context normalises all of them to the first day of the month.
The *batch* is the set of months a run checks: the months given at run time,
or else every month from the earliest to the latest one present. Rows outside
the batch are ignored on every side of every rule.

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
from typing import Any

import pandas as pd

from akad.models.contract import DataContract, RuleMeta
from akad.rules.expr import ExpressionError, Scope, quote


class RuleEvaluationError(Exception):
    """A rule cannot be evaluated: a dataset, column or backend is missing."""


def month_start(value: Any) -> dt.date:
    """Parse one month given as '2024-06', a date or 202406."""
    first_day: dt.date = to_month_start(pd.Series([value])).iloc[0].date()
    return first_day


def to_month_start(values: pd.Series) -> pd.Series:
    """Normalise a period column to timestamps at the first day of the month."""
    if isinstance(values.dtype, pd.PeriodDtype):
        return values.dt.to_timestamp(how="start").dt.normalize()
    if pd.api.types.is_integer_dtype(values.dtype):
        parsed = pd.to_datetime(values.astype("string"), format="%Y%m")
    elif pd.api.types.is_datetime64_any_dtype(values.dtype):
        parsed = values.dt.tz_localize(None) if values.dt.tz is not None else values
    else:
        text = values.astype("string")
        fmt = "%Y-%m" if text.dropna().str.fullmatch(r"\d{4}-\d{2}").all() else None
        parsed = pd.to_datetime(text, format=fmt)
    return parsed.dt.to_period("M").dt.to_timestamp(how="start")


def parse_periods(spec: str | tuple[Any, Any] | None) -> tuple[dt.date, dt.date] | None:
    """Parse the months of a run: ``'2023-12..2024-12'``, ``'2024-06'`` or a
    (first, last) pair. Returns (first month, last month), both inclusive."""
    if spec is None:
        return None
    if isinstance(spec, str):
        first, _, last = spec.partition("..")
        spec = (first, last or first)
    first_month, last_month = month_start(spec[0]), month_start(spec[1])
    if last_month < first_month:
        raise ValueError(f"periods: {spec[1]} is before {spec[0]}")
    return first_month, last_month


def _sql_date(value: dt.date) -> str:
    return f"TIMESTAMP '{value.isoformat()} 00:00:00'"


_NUMERIC_TYPES = (
    "TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT",
    "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT",
    "FLOAT", "DOUBLE", "DECIMAL",
)


_INTERNAL_ROW_COL = "__akad_row"


def _find_case_collisions(columns: list[str]) -> list[tuple[str, str]]:
    seen: dict[str, str] = {}
    collisions: list[tuple[str, str]] = []
    for col in columns:
        low = col.lower()
        if low in seen and seen[low] != col:
            collisions.append((seen[low], col))
        else:
            seen[low] = col
    return collisions


def _prepare_frame(
    frame: pd.DataFrame,
    column: str | None,
    batch: tuple[dt.date, dt.date] | None,
) -> tuple[pd.DataFrame | None, str | None]:
    collisions = _find_case_collisions([str(c) for c in frame.columns])
    if collisions:
        pairs = ", ".join(f"{a!r}/{b!r}" for a, b in collisions)
        return None, f"case-insensitive column name collision: {pairs}"
    # Shallow copy avoids duplicating every column buffer in memory.
    prepared = frame.copy(deep=False)
    prepared[_INTERNAL_ROW_COL] = range(1, len(prepared) + 1)
    if column is not None and column in prepared.columns:
        try:
            prepared[column] = to_month_start(prepared[column])
        except Exception as exc:
            return None, f"cannot read column {column!r} as months: {exc}"
        if batch is not None:
            months = prepared[column]
            prepared = prepared[(months >= pd.Timestamp(batch[0])) & (months <= pd.Timestamp(batch[1]))]
    return prepared, None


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
    frames:        dict[str, pd.DataFrame]
    con:           Any = None                       # duckdb connection
    first_period:  dt.date | None = None
    last_period:   dt.date | None = None
    max_keys:      int = 20                         # 0 = report every violating key
    limits:        RuleLimits = field(default_factory=RuleLimits)
    load_errors:   dict[str, str] = field(default_factory=dict)
    backend_error: str | None = None
    _non_numeric:  dict[str, frozenset[str]] = field(default_factory=dict, repr=False)

    # ── construction ────────────────────────────────────────────────────────

    @classmethod
    def build(
        cls,
        contract: DataContract,
        frames: dict[str, pd.DataFrame],
        *,
        periods: str | tuple[Any, Any] | None = None,
        max_keys: int = 20,
        load_errors: dict[str, str] | None = None,
        limits: RuleLimits | None = None,
    ) -> RuleContext:
        """Normalise the period columns, fix the batch and register the views.

        *limits* caps the DuckDB session; fields left ``None`` are read from
        the environment (see :class:`RuleLimits`).
        """
        ctx = cls(
            contract=contract, frames={}, max_keys=max_keys, load_errors=dict(load_errors or {}),
            limits=RuleLimits.resolve(limits),
        )
        column = ctx.period_column
        batch = parse_periods(periods)

        for alias, frame in frames.items():
            prepared, err = _prepare_frame(frame, column, batch)
            if err is not None or prepared is None:
                ctx.load_errors[alias] = err or "failed to prepare frame"
            else:
                ctx.frames[alias] = prepared

        if batch is not None:
            ctx.first_period, ctx.last_period = batch
        elif column is not None:
            months = [f[column] for f in ctx.frames.values() if column in f.columns and len(f)]
            if months:
                ctx.first_period = min(m.min() for m in months).date()
                ctx.last_period = max(m.max() for m in months).date()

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
        return frozenset(str(c) for c in self.frames[alias].columns if str(c) != _INTERNAL_ROW_COL)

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
        """The period column of *alias*; an error if the dataset has none."""
        if self.period_column is None:
            raise RuleEvaluationError("the contract declares no `periods` section")
        if not self.is_periodic(alias):
            raise RuleEvaluationError(f"dataset {alias!r} has no period column {self.period_column!r}")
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
        )

    # ── conditions shared by every rule type ────────────────────────────────

    def effective(self, rule: RuleMeta, period_sql: str | None) -> str:
        """True for the months in which *rule* is in force.

        A rule applies to month t if ``effective_from`` is not after the last
        day of t, and ``effective_to`` is not before its first day.
        """
        if period_sql is None:
            return "TRUE"
        parts = []
        if rule.effective_from:
            parts.append(f"last_day({period_sql}) >= DATE '{rule.effective_from.isoformat()}'")
        if rule.effective_to:
            parts.append(f"CAST({period_sql} AS DATE) <= DATE '{rule.effective_to.isoformat()}'")
        return "(" + " AND ".join(parts) + ")" if parts else "TRUE"

    def not_overridden(self, rule: RuleMeta, alias: str, sql_alias: str) -> str:
        """True for the rows a soft rule still applies to (override not set)."""
        if rule.override_column is None:
            return "TRUE"
        self.require_columns(alias, [rule.override_column])
        return f"(NOT COALESCE({sql_alias}.{quote(rule.override_column)}, FALSE))"

    def first_period_sql(self) -> str:
        if self.first_period is None:
            raise RuleEvaluationError("the batch has no periods")
        return _sql_date(self.first_period)

    def last_period_sql(self) -> str:
        if self.last_period is None:
            raise RuleEvaluationError("the batch has no periods")
        return _sql_date(self.last_period)


__all__ = [
    "ENV_MEMORY_LIMIT", "ENV_RULE_TIMEOUT", "ENV_THREADS",
    "ExpressionError", "RuleContext", "RuleEvaluationError", "RuleLimits", "RuleWatchdog",
    "connect_duckdb", "month_start", "parse_periods", "to_month_start",
]
