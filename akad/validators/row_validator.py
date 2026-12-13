from __future__ import annotations

from akad.models.contract import PRIMARY_ALIAS, DataContract, RowRule, violation_limits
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
    violation. Rows without a period are checked too.

    A rule with ``max_violations`` or ``max_violation_percentage`` also counts
    its violating rows and the rows it checks (those ``where`` selects in the
    batch), and passes while the violating rows are within the limit.
    """

    def validate(self, ctx: RuleContext, contract: DataContract) -> list[ClauseResult]:
        return [run_rule(ctx, "row_rule", rule, self.compile) for rule in contract.row_rules]

    def compile(self, rule: RowRule, ctx: RuleContext) -> CompiledRule:
        table = ctx.table(rule.dataset)
        scope = ctx.scope("t", t=(rule.dataset, "t"))
        period = ctx.period_ref(rule.dataset, "t")
        tolerance = Tolerance(rule.tolerance.abs, rule.tolerance.round) if rule.tolerance else None
        failing = (
            f"{ctx.in_batch(rule.dataset, 't', keep_missing=True)} "
            f"AND {guard(rule.where, scope)} AND {ctx.effective(rule, period)} "
            f"AND {ctx.not_overridden(rule, rule.dataset, 't')} "
            f"AND {violated(rule.expect, scope, tolerance)}"
        )

        row_counts = None
        if violation_limits(rule):
            selected = f"{ctx.in_batch(rule.dataset, 't', keep_missing=True)} AND {guard(rule.where, scope)}"
            row_counts = (
                f"SELECT COUNT(*) FILTER (WHERE {failing}), COUNT(*) FILTER (WHERE {selected}) FROM {table} t"
            )

        # The rows themselves, for a split or a failed-row export.
        rows_sql = f'SELECT t."__akad_row" FROM {table} t WHERE {failing}' if rule.dataset == PRIMARY_ALIAS else None
        if rule.key:
            ctx.require_columns(rule.dataset, rule.key)
            keys = list(rule.key)
        else:
            keys = ctx.row_key(rule.dataset)
        if keys:
            return CompiledRule(
                f"SELECT {columns('t', keys)} FROM {table} t WHERE {failing}", keys, rule.expect,
                row_counts=row_counts, rows_sql=rows_sql,
            )

        # No key is declared: report the deterministic 1-based source row number.
        return CompiledRule(
            f'SELECT t."__akad_row" AS "row" FROM {table} t WHERE {failing} ORDER BY t."__akad_row"',
            ["row"],
            rule.expect,
            row_counts=row_counts,
            rows_sql=rows_sql,
        )
