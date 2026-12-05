from __future__ import annotations

from akad.models.contract import DataContract, TemporalRule
from akad.models.result import ClauseResult
from akad.rules.context import RuleContext, RuleEvaluationError
from akad.rules.expr import Tolerance, guard, quote, violated
from akad.rules.runner import CompiledRule, columns, need, previous_month, run_lengths, run_rule, same_key
from akad.validators.base import ContextValidator


class TemporalValidator(ContextValidator):
    """Rules over the months of one entity (see TemporalRule).

    The previous month is always found by key (same entity, period minus one
    month), never by row order, so a missing month is not bridged.
    """

    def validate(self, ctx: RuleContext, contract: DataContract) -> list[ClauseResult]:
        return [run_rule(ctx, "temporal_rule", rule, self.compile) for rule in contract.temporal_rules]

    def compile(self, rule: TemporalRule, ctx: RuleContext) -> CompiledRule:
        if rule.kind == "continuity":
            return self._continuity(rule, ctx)
        if rule.kind == "compare_previous":
            return self._compare_previous(rule, ctx)
        return self._max_run(rule, ctx)

    def _continuity(self, rule: TemporalRule, ctx: RuleContext) -> CompiledRule:
        """An entity whose row in month t-1 satisfies `when_previous` must have
        a row in month t. The missing month t is reported. Not checked for the
        month after the last month of the batch."""
        table = ctx.table(rule.dataset)
        period = quote(ctx.require_periodic(rule.dataset))
        key = ctx.entity_key(rule.dataset, rule.key)
        missing_month = f"(p.{period} + INTERVAL 1 MONTH)"
        select_keys = ", ".join(f"p.{quote(k)} AS {quote(k)}" for k in key)
        sql = (
            f"SELECT {select_keys}, {missing_month} AS {period} FROM {table} p "
            f"WHERE {guard(rule.when_previous, ctx.scope('prev', prev=(rule.dataset, 'p')))} "
            f"AND p.{period} < {ctx.last_period_sql()} "
            f"AND {ctx.effective(rule, missing_month)} AND {ctx.not_overridden(rule, rule.dataset, 'p')} "
            f"AND NOT EXISTS (SELECT 1 FROM {table} c WHERE {same_key('c', 'p', key)} "
            f"AND c.{period} = {missing_month})"
        )
        return CompiledRule(sql, [*key, ctx.require_periodic(rule.dataset)], "a row in the month after a live month")

    def _compare_previous(self, rule: TemporalRule, ctx: RuleContext) -> CompiledRule:
        """`expect` over the current row (cur.) and the row with the same key
        one month earlier (prev.). Where no earlier row exists the rule is not
        checked. Two earlier rows for one key are an error."""
        table = ctx.table(rule.dataset)
        period = quote(ctx.require_periodic(rule.dataset))
        key = ctx.entity_key(rule.dataset, rule.key)
        cur = ctx.scope("cur", cur=(rule.dataset, "cur"))
        prev = ctx.scope("prev", prev=(rule.dataset, "prev"))
        cur_where = guard(rule.current.where if rule.current else None, cur)
        prev_where = guard(rule.previous.where if rule.previous else None, prev)

        by = ", ".join(f"prev.{quote(k)}" for k in [*key])
        repeated = ctx.con.execute(
            f"SELECT COUNT(*) FROM (SELECT 1 FROM {table} prev WHERE {prev_where} "
            f"GROUP BY {by}, prev.{period} HAVING COUNT(*) > 1)"
        ).fetchone()[0]
        if repeated:
            raise RuleEvaluationError(
                f"{repeated} key(s) of {rule.dataset!r} have more than one previous row; "
                f"narrow `key` or `previous.where`"
            )

        both = ctx.scope("cur", cur=(rule.dataset, "cur"), prev=(rule.dataset, "prev"))
        tolerance = Tolerance(rule.tolerance.abs, rule.tolerance.round) if rule.tolerance else None
        expect = need(rule.expect, "expect")
        report = [*key, ctx.require_periodic(rule.dataset)]
        sql = (
            f"SELECT {columns('cur', report)} FROM {table} cur JOIN {table} prev "
            f"ON {same_key('prev', 'cur', key)} AND prev.{period} = {previous_month(f'cur.{period}')} "
            f"WHERE {cur_where} AND {prev_where} "
            f"AND {ctx.effective(rule, f'cur.{period}')} AND {ctx.not_overridden(rule, rule.dataset, 'cur')} "
            f"AND {violated(expect, both, tolerance)}"
        )
        return CompiledRule(sql, report, expect)

    def _max_run(self, rule: TemporalRule, ctx: RuleContext) -> CompiledRule:
        """`cond` may hold for at most `max` consecutive months. Every month
        beyond the limit is reported. Runs are counted inside the batch, so a
        run that began before it is under-counted."""
        table = ctx.table(rule.dataset)
        period_name = ctx.require_periodic(rule.dataset)
        key = ctx.entity_key(rule.dataset, rule.key)
        cond = guard(need(rule.cond, "cond"), ctx.scope("t", t=(rule.dataset, "t")))
        report = [*key, period_name]
        sql = (
            f"SELECT {columns('r', report)} FROM ({run_lengths(table, key, period_name, cond)}) r "
            f'WHERE r."__run" > {int(need(rule.max, "max"))} '
            f"AND {ctx.effective(rule, f'r.{quote(period_name)}')} AND {ctx.not_overridden(rule, rule.dataset, 'r')}"
        )
        return CompiledRule(sql, report, f"at most {rule.max} consecutive month(s) of: {rule.cond}")
