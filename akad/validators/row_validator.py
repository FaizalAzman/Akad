from __future__ import annotations

from akad.models.contract import DataContract, RowRule
from akad.models.result import ClauseResult
from akad.rules.context import RuleContext
from akad.rules.expr import Tolerance, guard, violated
from akad.rules.runner import CompiledRule, columns, run_rule
from akad.validators.base import ContextValidator


class RowValidator(ContextValidator):
    """Rules on each row of one dataset (see RowRule).

    One query per rule: the rows that ``where`` selects, that the rule is in
    force for and that are not overridden, and on which ``expect`` does not
    hold. A guard that is NULL selects nothing; an assertion that is NULL is a
    violation.
    """

    def validate(self, ctx: RuleContext, contract: DataContract) -> list[ClauseResult]:
        return [run_rule(ctx, "row_rule", rule, self.compile) for rule in contract.row_rules]

    def compile(self, rule: RowRule, ctx: RuleContext) -> CompiledRule:
        table = ctx.table(rule.dataset)
        scope = ctx.scope("t", t=(rule.dataset, "t"))
        period = ctx.period_ref(rule.dataset, "t")
        tolerance = Tolerance(rule.tolerance.abs, rule.tolerance.round) if rule.tolerance else None
        failing = (
            f"{guard(rule.where, scope)} AND {ctx.effective(rule, period)} "
            f"AND {ctx.not_overridden(rule, rule.dataset, 't')} "
            f"AND {violated(rule.expect, scope, tolerance)}"
        )

        if rule.key:
            ctx.require_columns(rule.dataset, rule.key)
            keys = list(rule.key)
        else:
            keys = ctx.row_key(rule.dataset)
        if keys:
            return CompiledRule(f"SELECT {columns('t', keys)} FROM {table} t WHERE {failing}", keys, rule.expect)

        # No key is declared: report the position of the row among the rows checked.
        numbered = f'(SELECT *, ROW_NUMBER() OVER () AS "__row" FROM {table})'
        return CompiledRule(f'SELECT t."__row" AS "row" FROM {numbered} t WHERE {failing}', ["row"], rule.expect)
