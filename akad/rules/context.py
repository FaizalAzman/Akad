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
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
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
    ) -> RuleContext:
        """Normalise the period columns, fix the batch and register the views."""
        ctx = cls(contract=contract, frames={}, max_keys=max_keys, load_errors=dict(load_errors or {}))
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
            import duckdb
        except ImportError:
            ctx.backend_error = (
                "aggregate, reconciliation, temporal and transition rules need DuckDB: "
                "pip install 'akad-framework[rules]'"
            )
            return ctx
        ctx.con = duckdb.connect(":memory:")
        for alias, frame in ctx.frames.items():
            ctx.con.register(alias, frame)
        return ctx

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


__all__ = ["ExpressionError", "RuleContext", "RuleEvaluationError", "month_start", "parse_periods", "to_month_start"]
