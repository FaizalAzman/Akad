from __future__ import annotations

from akad.models.contract import DataContract, TemporalRule
from akad.models.result import ClauseResult
from akad.rules.context import RuleContext
from akad.rules.expr import Tolerance, guard, quote, violated
from akad.rules.runner import CompiledRule, columns, need, run_lengths, run_rule, same_key
from akad.validators.base import ContextValidator


class TemporalValidator(ContextValidator):
    """Rules over the periods of one entity (see TemporalRule).

    The previous period is always found by key (same entity, period minus one
    period of the contract's grain), never by row order, so a missing period
    is not bridged. The current period is one of the batch; the previous one
    may lie just before it. Rows without a period are skipped. NULL matches
    NULL in the key, so rows whose key holds NULL form one entity.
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
        """An entity whose row in period t-1 satisfies `when_previous` must
        have a row in period t. The missing period t is reported. Only periods
        t of the dataset's batch are checked: t-1 may be the period before the
        batch, and the period after the batch is never checked."""
        table = ctx.table(rule.dataset)
        period = quote(ctx.require_periodic(rule.dataset))
        key = ctx.entity_key(rule.dataset, rule.key)
        missing_period = ctx.shift(f"p.{period}", 1)
        select_keys = ", ".join(f"p.{quote(k)} AS {quote(k)}" for k in key)
        sql = (
            f"SELECT {select_keys}, {missing_period} AS {period} FROM {table} p "
            f"WHERE {guard(rule.when_previous, ctx.scope('prev', prev=(rule.dataset, 'p')))} "
            f"AND {ctx.batch_contains(rule.dataset, missing_period)} "
            f"AND {ctx.effective(rule, missing_period)} AND {ctx.not_overridden(rule, rule.dataset, 'p')} "
            f"AND NOT EXISTS (SELECT 1 FROM {table} c WHERE {same_key('c', 'p', key)} "
            f"AND c.{period} = {missing_period})"
        )
        return CompiledRule(
            sql, [*key, ctx.require_periodic(rule.dataset)], f"a row in the {ctx.grain} after a live {ctx.grain}",
            [rule.dataset], null_keys=[(rule.dataset, key)],
        )

    def _compare_previous(self, rule: TemporalRule, ctx: RuleContext) -> CompiledRule:
        """`expect` over the current row (cur.) and the row with the same key
        one period earlier (prev.). Where no earlier row exists the rule is not
        checked. A checked row that finds two earlier rows is an error: the
        check is part of the rule's query (a count over the previous rows the
        rule can use), not a separate scan of the dataset."""
        table = ctx.table(rule.dataset)
        period = quote(ctx.require_periodic(rule.dataset))
        key = ctx.entity_key(rule.dataset, rule.key)
        cur = ctx.scope("cur", cur=(rule.dataset, "cur"))
        prev = ctx.scope("prev", prev=(rule.dataset, "prev"))
        cur_where = guard(rule.current.where if rule.current else None, cur)
        prev_where = guard(rule.previous.where if rule.previous else None, prev)

        by = ", ".join(f"prev.{quote(k)}" for k in key)
        # Only the previous rows the rule can use: those of the period before
        # a batch period. Each counts the usable rows of its key and period.
        usable = ctx.batch_contains(rule.dataset, ctx.shift(f"prev.{period}", 1))
        previous = (
            f'(SELECT prev.*, COUNT(*) OVER (PARTITION BY {by}, prev.{period}) AS "__akad_previous" '
            f"FROM {table} prev WHERE {prev_where} AND {usable}) prev"
        )
        repeated = 'prev."__akad_previous" > 1'

        both = ctx.scope("cur", cur=(rule.dataset, "cur"), prev=(rule.dataset, "prev"))
        tolerance = Tolerance(rule.tolerance.abs, rule.tolerance.round) if rule.tolerance else None
        expect = need(rule.expect, "expect")
        report = [*key, ctx.require_periodic(rule.dataset)]
        sql = (
            f'SELECT {columns("cur", report)}, {repeated} AS "__akad_repeated" FROM {table} cur JOIN {previous} '
            f"ON {same_key('prev', 'cur', key)} AND prev.{period} = {ctx.shift(f'cur.{period}', -1)} "
            f"WHERE {ctx.in_batch(rule.dataset, 'cur')} AND {cur_where} "
            f"AND {ctx.effective(rule, f'cur.{period}')} AND {ctx.not_overridden(rule, rule.dataset, 'cur')} "
            f"AND ({repeated} OR {violated(expect, both, tolerance)})"
        )
        return CompiledRule(
            sql, report, expect, [rule.dataset], null_keys=[(rule.dataset, key)],
            error_flag=(
                "__akad_repeated",
                f"{{n}} key(s) of {rule.dataset!r} have more than one previous row; narrow `key` or `previous.where`",
            ),
        )

    def _max_run(self, rule: TemporalRule, ctx: RuleContext) -> CompiledRule:
        """`cond` may hold for at most `max` consecutive periods. Every period
        beyond the limit is reported. Runs are counted inside the batch, so a
        run that began before it is under-counted."""
        table = ctx.table(rule.dataset)
        period_name = ctx.require_periodic(rule.dataset)
        key = ctx.entity_key(rule.dataset, rule.key)
        cond = guard(need(rule.cond, "cond"), ctx.scope("t", t=(rule.dataset, "t")))
        cond = f"{ctx.in_batch(rule.dataset, 't')} AND {cond}"
        report = [*key, period_name]
        sql = (
            f"SELECT {columns('r', report)} FROM ({run_lengths(table, key, period_name, cond, ctx.grain)}) r "
            f'WHERE r."__run" > {int(need(rule.max, "max"))} '
            f"AND {ctx.effective(rule, f'r.{quote(period_name)}')} AND {ctx.not_overridden(rule, rule.dataset, 'r')}"
        )
        return CompiledRule(
            sql, report, f"at most {rule.max} consecutive {ctx.grain}(s) of: {rule.cond}", [rule.dataset],
            null_keys=[(rule.dataset, key)],
        )
