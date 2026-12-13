"""Run a compiled rule and build its clause result.

Every rule type compiles to one SQL query that returns the *violating keys*:
one row per group, entity-month or row that breaks the rule. This module adds
the part that is the same for all of them: run the query, count and sort the
keys, keep the first ``max_keys``, and attach the rule's source. A rule that
cannot be compiled or run gives ERROR, never PASS.

NULL semantics shared by every rule type:

- Key joins (same entity, same ``on`` / ``by`` keys) use ``IS NOT DISTINCT
  FROM``: a NULL key value matches another NULL, so the rows whose key holds
  NULL form one entity of their own. The result says how many rows that is.
- A measure (sum, min, max) over rows whose values are all NULL is NULL, so
  the assertion fails; the result names the measure. ``null_as_zero: true``
  counts NULL values as 0 instead. A sum or count over no rows is 0.
"""
from __future__ import annotations

import datetime as dt
import decimal
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

import numpy as np

from akad import failed_rows
from akad.models.contract import MeasureSpec, RuleMeta, violation_limits
from akad.models.result import ClauseResult, ClauseStatus, apply_on_fail
from akad.rules import grain as grains
from akad.rules.context import ENV_RULE_TIMEOUT, RuleContext, RuleEvaluationError
from akad.rules.expr import Scope, guard, quote
from akad.validators.percent import limit_observed, limit_text, percentage, within_violation_limit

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
    expected:    str        # what the rule asserts: expected["assertion"] of the result
    # the datasets whose rows without a period the rule skips (it groups them
    # by period); the result says how many rows that was
    skips_unperiodised: list[str] = field(default_factory=list)
    # measure label -> a BOOLEAN column of the SELECT, true where that measure
    # is NULL because every value it read was NULL (see all_null_sql)
    null_measures: dict[str, str] = field(default_factory=dict)
    # (BOOLEAN column, message): a key where the column is true makes the rule
    # an ERROR; "{n}" in the message is replaced by the number of such keys
    error_flag: tuple[str, str] | None = None
    # (dataset, key columns) joined by the rule: rows with a NULL key value
    # are counted and reported in the result's message
    null_keys: list[tuple[str, list[str]]] = field(default_factory=list)
    # for a rule with a violation limit: SELECT (violating rows, rows checked),
    # one row; the limit is applied to these counts instead of the keys
    row_counts: str | None = None
    # SELECT of the "__akad_row" numbers of the primary dataset's rows behind
    # the violations, for a row-level rule (see akad.failed_rows); run only
    # when the rule found violations during a split or a failed-row export
    rows_sql: str | None = None


def columns(sql_alias: str, names: list[str]) -> str:
    """``l."a" AS "a", l."b" AS "b"`` (or a constant when there is no key)."""
    if not names:
        return 'TRUE AS "violated"'
    return ", ".join(f"{sql_alias}.{quote(n)} AS {quote(n)}" for n in names)


def same_key(left: str, right: str, names: list[str]) -> str:
    """Join condition: the same value in every key column, NULL matching NULL
    (a NULL key value is an entity of its own, not a key that matches nothing)."""
    return " AND ".join(f"{left}.{quote(n)} IS NOT DISTINCT FROM {right}.{quote(n)}" for n in names) or "TRUE"


def measure_sql(measure: MeasureSpec, sql_alias: str, scope: Scope) -> str:
    """One aggregate. NULL values are skipped. COUNT is never NULL; SUM of no
    rows is 0; MIN and MAX of no rows are NULL; SUM, MIN and MAX of rows that
    are all NULL are NULL. With ``null_as_zero``, a NULL value counts as 0."""
    where = guard(measure.where, scope)
    if measure.function == "count":
        column = "*" if measure.column == "*" else f"{sql_alias}.{quote(measure.column)}"
        return f"COUNT({column}) FILTER (WHERE {where})"
    column = f"{sql_alias}.{quote(measure.column)}"
    value = f"COALESCE({column}, 0)" if measure.null_as_zero else column
    call = f"{measure.function.upper()}({value}) FILTER (WHERE {where})"
    if measure.function == "sum":
        return f"(CASE WHEN COUNT(*) FILTER (WHERE {where}) = 0 THEN 0 ELSE {call} END)"
    return call


def all_null_sql(measure: MeasureSpec, sql_alias: str, scope: Scope) -> str:
    """True where *measure* read at least one row and every value was NULL
    (so it is NULL); always false for COUNT and for ``null_as_zero``."""
    if measure.function == "count" or measure.null_as_zero:
        return "FALSE"
    where = guard(measure.where, scope)
    column = f"{sql_alias}.{quote(measure.column)}"
    return f"(COUNT(*) FILTER (WHERE {where}) > 0 AND COUNT({column}) FILTER (WHERE {where}) = 0)"


def missing_side(measure: MeasureSpec, sql: str, present_sql: str) -> str:
    """A measure read through an outer join. Where the joined side has no
    rows (*present_sql* is NULL), SUM and COUNT are 0 and MIN and MAX are
    NULL; otherwise the side's value, which may be NULL (see measure_sql)."""
    if measure.function in ("sum", "count"):
        return f"(CASE WHEN {present_sql} IS NULL THEN 0 ELSE {sql} END)"
    return sql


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
    does a rule that runs longer than the context's time limit. A violated
    rule with ``on_fail: warn`` is WARN instead of FAIL."""
    watchdog = ctx.watchdog()
    error_expected = {"violating_keys": 0}
    try:
        with watchdog:
            compiled = compile_rule(rule, ctx)
            cursor = ctx.con.execute(_report_query(compiled, ctx.max_keys))
            names = [d[0] for d in cursor.description]
            rows = cursor.fetchall()
            flagged = {
                f: int(rows[0][names.index(_flag_count(f))]) if rows else 0 for f in _flags(compiled)
            }
            if compiled.error_flag is not None and flagged[compiled.error_flag[0]]:
                column, message = compiled.error_flag
                raise RuleEvaluationError(message.replace("{n}", str(flagged[column])))
            counts = ctx.con.execute(compiled.row_counts).fetchone() if compiled.row_counts else None
    except Exception as exc:
        if watchdog.expired:
            return attach_rule(ClauseResult(
                clause_type=f"{clause_type}.error",
                clause_target=rule.name,
                status=ClauseStatus.ERROR,
                expected=error_expected,
                observed={"error": f"timed out after {watchdog.seconds:g} s"},
                message=(
                    f'Rule "{rule.name}" was stopped after {watchdog.seconds:g} s, the rule time limit '
                    f"({ENV_RULE_TIMEOUT} or RuleLimits.timeout_seconds). Raise the limit or narrow the rule"
                ),
            ), rule)
        return attach_rule(ClauseResult(
            clause_type=f"{clause_type}.error",
            clause_target=rule.name,
            status=ClauseStatus.ERROR,
            expected=error_expected,
            observed={"error": f"evaluation failed: {exc}"},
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
    passed = total == 0
    observed: dict[str, int | float] = {"violating_keys": total}
    fail_message = f'Rule "{rule.name}" violated by {total} key(s){suffix}'
    if counts is not None:
        # A violation limit counts violating rows against the rows checked.
        violating, checked = int(counts[0] or 0), int(counts[1] or 0)
        max_violations = getattr(rule, "max_violations", None)
        max_percentage = getattr(rule, "max_violation_percentage", None)
        passed = within_violation_limit(violating, checked, max_violations, max_percentage)
        observed = {**observed, **limit_observed(violating, checked)}
        fail_message = (
            f'Rule "{rule.name}" violated by {violating} row(s) ({percentage(violating, checked):.2f}%), '
            f"more than the {limit_text(max_violations, max_percentage)} allowed{suffix}"
        )
    result = ClauseResult.check(
        clause_type, rule.name, passed,
        expected={"violating_keys": 0, "assertion": compiled.expected, **violation_limits(rule)},
        observed=observed,
        fail_message=fail_message,
    )
    notes = [
        f'measure "{label}" is NULL in {flagged[column]} of these key(s) because every value it read is NULL; '
        f"set null_as_zero: true on the measure to count NULL as 0"
        for label, column in compiled.null_measures.items() if flagged[column]
    ]
    notes += [n for n in (ctx.skipped_note(compiled.skips_unperiodised), ctx.null_key_note(compiled.null_keys)) if n]
    for note in notes:
        result.message = f"{result.message}; {note}" if result.message else f'Rule "{rule.name}": {note}'
    apply_on_fail([result], rule.on_fail)
    attach_rule(result, rule, keys)
    # FAIL, WARN or within a violation limit: the rows broke the rule.
    if compiled.rows_sql is not None and total > 0 and failed_rows.collecting() is not None:
        _record_rows(ctx, compiled.rows_sql, result)
    return result


def _record_rows(ctx: RuleContext, rows_sql: str, result: ClauseResult) -> None:
    """Record the primary rows behind a rule's violations, under the rule
    time limit. A query that fails is recorded as such, so a split refuses
    instead of calling the rows valid."""
    watchdog = ctx.watchdog()
    try:
        with watchdog:
            numbers = ctx.con.execute(f'SELECT "__akad_row" FROM ({rows_sql})').fetchnumpy()["__akad_row"]
    except Exception as exc:
        reason = f"timed out after {watchdog.seconds:g} s" if watchdog.expired else str(exc)
        failed_rows.record_error(result, reason)
        return
    failed_rows.record_rows(result, np.asarray(numbers, dtype=np.int64) - 1)


def _flags(compiled: CompiledRule) -> list[str]:
    flags = list(compiled.null_measures.values())
    if compiled.error_flag is not None:
        flags.append(compiled.error_flag[0])
    return list(dict.fromkeys(flags))


def _flag_count(flag: str) -> str:
    return f"__n_{flag}"


def _report_query(compiled: CompiledRule, max_keys: int) -> str:
    """The violating keys, distinct and sorted, the first *max_keys* of them,
    each with the total count; with flag columns, one row per key holding
    whether any of its rows had each flag, and per flag the number of keys
    that had it.

    The counts come from one aggregate joined to every key, not from window
    aggregates: DuckDB evaluates ``COUNT(*) FILTER (...) OVER ()`` in time
    quadratic in the number of keys (issue #94)."""
    limit = f" LIMIT {int(max_keys)}" if max_keys > 0 else ""
    flags = _flags(compiled)
    if not flags:
        return (
            f'SELECT *, COUNT(*) OVER () AS "__n" FROM (SELECT DISTINCT * FROM ({compiled.sql})) '
            f"ORDER BY ALL{limit}"
        )
    keys = ", ".join(quote(c) for c in compiled.key_columns or ["violated"])
    any_row = ", ".join(f"BOOL_OR({quote(f)}) AS {quote(f)}" for f in flags)
    counts = "".join(f", COUNT(*) FILTER (WHERE {quote(f)}) AS {quote(_flag_count(f))}" for f in flags)
    return (
        f'WITH "__akad_keys" AS MATERIALIZED (SELECT {keys}, {any_row} FROM ({compiled.sql}) GROUP BY {keys}) '
        f'SELECT * FROM "__akad_keys" CROSS JOIN (SELECT COUNT(*) AS "__n"{counts} FROM "__akad_keys") '
        f"ORDER BY ALL{limit}"
    )
