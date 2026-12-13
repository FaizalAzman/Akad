from __future__ import annotations

from akad.models.contract import PRIMARY_ALIAS, AggregateRule, DataContract
from akad.models.result import ClauseResult
from akad.rules import grain as grains
from akad.rules.context import RuleContext
from akad.rules.expr import Scope, Tolerance, quote, violated
from akad.rules.runner import (
    CompiledRule,
    all_null_sql,
    columns,
    measure_sql,
    missing_side,
    need,
    run_rule,
)
from akad.validators.base import ContextValidator


class AggregateValidator(ContextValidator):
    """Rules over groups of rows of one dataset.

    ``measures`` + ``expect``: one grouped aggregation with a filter per
    measure; the assertion is evaluated once per group and the violating
    groups are reported. ``unique``: the keys that occur more than once.
    The rows of the batch count, and rows without a period too: grouped by
    period, they form a group of their own (a NULL period).

    Grouped by period, every period of the batch is checked: a period in
    which the dataset has no rows is evaluated as empty groups (a sum or count
    of 0, a min or max of NULL), one per combination of the other ``group_by``
    values that occurs in the batch, or a single group if the period is the
    only ``group_by`` column.
    """

    def validate(self, ctx: RuleContext, contract: DataContract) -> list[ClauseResult]:
        return [run_rule(ctx, "aggregate_rule", rule, self.compile) for rule in contract.aggregate_rules]

    def compile(self, rule: AggregateRule, ctx: RuleContext) -> CompiledRule:
        table = ctx.table(rule.dataset)
        period = ctx.period_ref(rule.dataset, "t")
        rows = (
            f"{ctx.in_batch(rule.dataset, 't', keep_missing=True)} AND {ctx.effective(rule, period)} "
            f"AND {ctx.not_overridden(rule, rule.dataset, 't')}"
        )

        if rule.unique is not None:
            ctx.require_columns(rule.dataset, rule.unique)
            keys = ", ".join(f"t.{quote(c)}" for c in rule.unique)
            sql = (
                f"SELECT {columns('t', rule.unique)} FROM {table} t WHERE {rows} "
                f"GROUP BY {keys} HAVING COUNT(*) > 1"
            )
            # Every row of a repeated key (NULL matching NULL, as GROUP BY
            # does), for a split or a failed-row export.
            rows_sql = (
                f'SELECT "__akad_row" FROM (SELECT t."__akad_row", COUNT(*) OVER (PARTITION BY {keys}) AS "__akad_n" '
                f'FROM {table} t WHERE {rows}) WHERE "__akad_n" > 1'
            ) if rule.dataset == PRIMARY_ALIAS else None
            return CompiledRule(sql, rule.unique, f"unique {rule.unique}", rows_sql=rows_sql)

        ctx.require_columns(rule.dataset, rule.group_by)
        row_scope = ctx.scope("t", t=(rule.dataset, "t"))
        # a flag per measure that can be NULL because all its values are
        null_flags = {
            name: f"__akad_null_{i}" for i, (name, m) in enumerate(rule.measures.items())
            if m.function != "count" and not m.null_as_zero
        }
        selected = [f"t.{quote(c)} AS {quote(c)}" for c in rule.group_by]
        selected += [f"{measure_sql(m, 't', row_scope)} AS {quote(name)}" for name, m in rule.measures.items()]
        selected += [
            f"{all_null_sql(rule.measures[name], 't', row_scope)} AS {quote(flag)}"
            for name, flag in null_flags.items()
        ]
        group_by = f" GROUP BY {', '.join(f't.{quote(c)}' for c in rule.group_by)}" if rule.group_by else ""
        groups = f'SELECT {", ".join(selected)}, TRUE AS "__present" FROM {table} t WHERE {rows}{group_by}'

        tolerance = Tolerance(rule.tolerance.abs, rule.tolerance.round) if rule.tolerance else None
        expect = need(rule.expect, "expect")
        empty = self._empty_periods(rule, ctx)
        flags = "".join(f", COALESCE(g.{quote(f)}, FALSE) AS {quote(f)}" for f in null_flags.values())
        names: dict[str | tuple[str, str], str]
        if empty is None:
            # In `expect`, a name is a measure or a group_by column of the group.
            names = {n: f"g.{quote(n)}" for n in [*rule.group_by, *rule.measures]}
            sql = (
                f"SELECT {columns('g', rule.group_by)}{flags} FROM ({groups}) g "
                f"WHERE {violated(expect, Scope(names=names, grain=ctx.grain), tolerance)}"
            )
        else:
            # Every group of the data plus the empty groups of the periods
            # without rows; the measures of an empty group are those of no rows.
            names = {n: f"k.{quote(n)}" for n in rule.group_by}
            names.update({
                n: missing_side(m, f"g.{quote(n)}", 'g."__present"') for n, m in rule.measures.items()
            })
            by = ", ".join(quote(c) for c in rule.group_by)
            on = " AND ".join(f"k.{quote(c)} IS NOT DISTINCT FROM g.{quote(c)}" for c in rule.group_by)
            sql = (
                f'WITH "__groups" AS ({groups}), '
                f'"__keys" AS (SELECT {by} FROM "__groups" UNION {empty}) '
                f'SELECT {columns("k", rule.group_by)}{flags} FROM "__keys" k LEFT JOIN "__groups" g ON {on} '
                f"WHERE {violated(expect, Scope(names=names, grain=ctx.grain), tolerance)}"
            )
        return CompiledRule(sql, rule.group_by, expect, null_measures=null_flags)

    @staticmethod
    def _empty_periods(rule: AggregateRule, ctx: RuleContext) -> str | None:
        """A SELECT of the group_by columns of the empty groups (see the class
        docstring) for the CTE "__groups", or None when the rule is not
        grouped by the period of a dataset that has a batch."""
        period = ctx.period_column
        if period is None or period not in rule.group_by or rule.dataset not in ctx.bounds:
            return None
        if not ctx.is_periodic(rule.dataset):
            return None
        series = grains.sql_series(
            ctx.first_period_sql(rule.dataset), ctx.last_period_sql(rule.dataset), ctx.grain,
        )
        step = 's."__p"'
        empty = (
            f"SELECT CAST({step} AS TIMESTAMP) AS {quote(period)} FROM {series} s(\"__p\") "
            f"WHERE {ctx.effective(rule, step)} "
            f'AND NOT EXISTS (SELECT 1 FROM "__groups" g WHERE g.{quote(period)} = {step})'
        )
        others = [c for c in rule.group_by if c != period]
        if not others:
            return f"SELECT {quote(period)} FROM ({empty})"
        picked = ", ".join(f"e.{quote(c)}" if c == period else f"o.{quote(c)}" for c in rule.group_by)
        seen = ", ".join(quote(c) for c in others)
        return f'SELECT {picked} FROM ({empty}) e CROSS JOIN (SELECT DISTINCT {seen} FROM "__groups") o'
