from __future__ import annotations

from akad.models.contract import AggregateRule, DataContract
from akad.models.result import ClauseResult
from akad.rules.context import RuleContext
from akad.rules.expr import Scope, Tolerance, quote, violated
from akad.rules.runner import CompiledRule, columns, measure_sql, need, run_rule
from akad.validators.base import ContextValidator


class AggregateValidator(ContextValidator):
    """Rules over groups of rows of one dataset.

    ``measures`` + ``expect``: one grouped aggregation with a filter per
    measure; the assertion is evaluated once per group and the violating
    groups are reported. ``unique``: the keys that occur more than once.
    The rows of the batch count, and rows without a period too: grouped by
    period, they form a group of their own (a NULL period).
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
            return CompiledRule(sql, rule.unique, f"unique {rule.unique}")

        ctx.require_columns(rule.dataset, rule.group_by)
        row_scope = ctx.scope("t", t=(rule.dataset, "t"))
        selected = [f"t.{quote(c)} AS {quote(c)}" for c in rule.group_by]
        selected += [f"{measure_sql(m, 't', row_scope)} AS {quote(name)}" for name, m in rule.measures.items()]
        group_by = f" GROUP BY {', '.join(f't.{quote(c)}' for c in rule.group_by)}" if rule.group_by else ""

        # In `expect`, a name is a measure or a group_by column of the group.
        group_scope = Scope(names={n: f"g.{quote(n)}" for n in [*rule.group_by, *rule.measures]}, grain=ctx.grain)
        tolerance = Tolerance(rule.tolerance.abs, rule.tolerance.round) if rule.tolerance else None
        expect = need(rule.expect, "expect")
        sql = (
            f"SELECT {columns('g', rule.group_by)} "
            f"FROM (SELECT {', '.join(selected)} FROM {table} t WHERE {rows}{group_by}) g "
            f"WHERE {violated(expect, group_scope, tolerance)}"
        )
        return CompiledRule(sql, rule.group_by, expect)
