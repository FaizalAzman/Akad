"""Run a compiled rule and build its clause result.

Every rule type compiles to one SQL query that returns the *violating keys*:
one row per group, entity-month or row that breaks the rule. This module adds
the part that is the same for all of them: run the query, count and sort the
keys, keep the first ``max_keys``, and attach the rule's source. A rule that
cannot be compiled or run gives ERROR, never PASS.
"""
from __future__ import annotations

import datetime as dt
import decimal
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from akad.models.contract import MeasureSpec, RuleMeta
from akad.models.result import ClauseResult, ClauseStatus
from akad.rules import grain as grains
from akad.rules.context import ENV_RULE_TIMEOUT, RuleContext, RuleEvaluationError
from akad.rules.expr import Scope, guard, quote

_T = TypeVar("_T")


def need(value: _T | None, what: str) -> _T:
    """A field the contract model guarantees for this kind of rule."""
    if value is None:
        raise RuleEvaluationError(f"{what} is required")
    return value


@dataclass
class CompiledRule:
    sql:         str        # SELECT returning one row per violating key
    key_columns: list[str]  # the columns of that SELECT, in reporting order
    expected:    str        # what the rule asserts, for the result
    # the datasets whose rows without a period the rule skips (it groups them
    # by period); the result says how many rows that was
    skips_unperiodised: list[str] = field(default_factory=list)


def columns(sql_alias: str, names: list[str]) -> str:
    """``l."a" AS "a", l."b" AS "b"`` (or a constant when there is no key)."""
    if not names:
        return 'TRUE AS "violated"'
    return ", ".join(f"{sql_alias}.{quote(n)} AS {quote(n)}" for n in names)


def same_key(left: str, right: str, names: list[str]) -> str:
    """Join condition: equal values in every key column."""
    return " AND ".join(f"{left}.{quote(n)} = {right}.{quote(n)}" for n in names) or "TRUE"


def measure_sql(measure: MeasureSpec, sql_alias: str, scope: Scope) -> str:
    """One aggregate. SUM and COUNT of no rows are 0; MIN and MAX are NULL."""
    column = "*" if measure.column == "*" else f"{sql_alias}.{quote(measure.column)}"
    call = f"{measure.function.upper()}({column}) FILTER (WHERE {guard(measure.where, scope)})"
    return f"COALESCE({call}, 0)" if measure.function in ("sum", "count") else call


def zero_if_missing(measure: MeasureSpec, sql: str) -> str:
    """A measure read through an outer join: a missing side counts as 0 for
    SUM and COUNT and stays NULL for MIN and MAX."""
    return f"COALESCE({sql}, 0)" if measure.function in ("sum", "count") else sql


def month_index(period_sql: str) -> str:
    """Months as consecutive integers, so that a gap shows as a jump."""
    return grains.sql_index(period_sql, "month")


def previous_month(period_sql: str) -> str:
    return grains.sql_shift(period_sql, "month", -1)


def run_lengths(table: str, key: list[str], period: str, cond_sql: str, grain: str = "month") -> str:
    """Sub-query: the rows where *cond_sql* holds, each with ``__run``, the
    number of consecutive periods of *grain* ending at that row in which it
    has held for the same entity ("islands": period index minus row number is
    constant inside a run). A missing period breaks a run.

    Periods are ranked with DENSE_RANK, so a period that has duplicated rows
    for an entity counts once: duplicates neither shorten nor lengthen a run."""
    by = ", ".join(quote(k) for k in key)
    month = grains.sql_index("t." + quote(period), grain)
    return (
        f'SELECT *, DENSE_RANK() OVER (PARTITION BY {by}, "__island" ORDER BY "__month") AS "__run" FROM ('
        f'SELECT *, "__month" - DENSE_RANK() OVER (PARTITION BY {by} ORDER BY "__month") AS "__island" FROM ('
        f'SELECT t.*, {month} AS "__month" FROM {table} t WHERE {cond_sql}))'
    )


def _json_safe(value: Any, is_period: bool, grain: str = "month") -> Any:
    if isinstance(value, dt.date):  # dt.datetime included
        return grains.format_period(value, grain) if is_period else value.isoformat()
    if isinstance(value, decimal.Decimal):
        return str(value)
    return value


def _source_dicts(rule: RuleMeta) -> list[dict[str, Any]] | None:
    sources = [s.model_dump(mode="json", exclude_none=True) for s in rule.sources]
    return sources or None


def attach_rule(result: ClauseResult, rule: RuleMeta, keys: list[dict[str, Any]] | None = None) -> ClauseResult:
    """Copy the rule identifier, its source and the violating keys into *result*."""
    result.rule_id = rule.name
    result.source = _source_dicts(rule)
    result.violating_keys = keys
    return result


def run_rule(
    ctx: RuleContext,
    clause_type: str,
    rule: RuleMeta,
    compile_rule: Callable[[Any, RuleContext], CompiledRule],
) -> ClauseResult:
    """Compile and run one rule. Any failure becomes an ERROR result, and so
    does a rule that runs longer than the context's time limit."""
    watchdog = ctx.watchdog()
    try:
        with watchdog:
            compiled = compile_rule(rule, ctx)
            limit = f" LIMIT {int(ctx.max_keys)}" if ctx.max_keys > 0 else ""
            query = (
                f'SELECT *, COUNT(*) OVER () AS "__n" FROM (SELECT DISTINCT * FROM ({compiled.sql})) '
                f"ORDER BY ALL{limit}"
            )
            cursor = ctx.con.execute(query)
            names = [d[0] for d in cursor.description]
            rows = cursor.fetchall()
    except Exception as exc:
        if watchdog.expired:
            return attach_rule(ClauseResult(
                clause_type=f"{clause_type}.error",
                clause_target=rule.name,
                status=ClauseStatus.ERROR,
                expected="rule to evaluate",
                observed=f"timed out after {watchdog.seconds:g} s",
                message=(
                    f'Rule "{rule.name}" was stopped after {watchdog.seconds:g} s, the rule time limit '
                    f"({ENV_RULE_TIMEOUT} or RuleLimits.timeout_seconds). Raise the limit or narrow the rule"
                ),
            ), rule)
        return attach_rule(ClauseResult(
            clause_type=f"{clause_type}.error",
            clause_target=rule.name,
            status=ClauseStatus.ERROR,
            expected="rule to evaluate",
            observed=f"evaluation failed: {exc}",
            message=f'Rule "{rule.name}" could not be evaluated: {exc}',
        ), rule)

    total = int(rows[0][names.index("__n")]) if rows else 0
    period = ctx.period_column
    # A rule over the whole table has no key columns: its one violation is
    # reported as {"violated": True} (see columns()).
    reported = compiled.key_columns or ["violated"]
    keys = [
        {n: _json_safe(v, n == period, ctx.grain) for n, v in zip(names, row, strict=True) if n in reported}
        for row in rows
    ]
    clauses = ", ".join(s.clause for s in rule.sources if s.clause)
    suffix = f" [{clauses}]" if clauses else ""
    result = ClauseResult.check(
        clause_type, rule.name, total == 0,
        expected=compiled.expected,
        observed=f"{total} violating key(s)",
        fail_message=f'Rule "{rule.name}" violated by {total} key(s){suffix}',
    )
    note = ctx.skipped_note(compiled.skips_unperiodised)
    if note is not None:
        result.message = f"{result.message}; {note}" if result.message else f'Rule "{rule.name}": {note}'
    return attach_rule(result, rule, keys)
