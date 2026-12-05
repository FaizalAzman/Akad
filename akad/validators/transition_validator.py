from __future__ import annotations

from akad.models.contract import DataContract, TransitionRule
from akad.models.result import ClauseResult
from akad.rules.context import RuleContext
from akad.rules.expr import guard, literal, quote, violated
from akad.rules.runner import CompiledRule, columns, previous_month, run_lengths, run_rule, same_key
from akad.validators.base import ContextValidator


class TransitionValidator(ContextValidator):
    """Rules on the change of a state column between consecutive months.

    The row of month t (``cur``) is joined by key to the row of month t-1
    (``prev``). A change that matches the rule's ``from``/``to`` and guards is
    reported when it is forbidden, when ``requires`` fails on the later row,
    or when the required run is too short.
    """

    def validate(self, ctx: RuleContext, contract: DataContract) -> list[ClauseResult]:
        return [run_rule(ctx, "transition_rule", rule, self.compile) for rule in contract.transition_rules]

    def compile(self, rule: TransitionRule, ctx: RuleContext) -> CompiledRule:
        table = ctx.table(rule.dataset)
        period_name = ctx.require_periodic(rule.dataset)
        period = quote(period_name)
        key = ctx.entity_key(rule.dataset)
        ctx.require_columns(rule.dataset, [rule.state])
        state = quote(rule.state)
        both = ctx.scope("cur", cur=(rule.dataset, "cur"), prev=(rule.dataset, "prev"))

        joins = (
            f"FROM {table} cur JOIN {table} prev ON {same_key('prev', 'cur', key)} "
            f"AND prev.{period} = {previous_month(f'cur.{period}')}"
        )
        where = [
            guard(rule.when, both),
            ctx.effective(rule, f"cur.{period}"),
            ctx.not_overridden(rule, rule.dataset, "cur"),
        ]

        if rule.when_exists is not None:
            other = rule.when_exists
            other_table = ctx.table(other.dataset)
            ctx.require_columns(rule.dataset, other.on)
            ctx.require_columns(other.dataset, other.on)
            match_scope = ctx.scope(left=(rule.dataset, "cur"), right=(other.dataset, "r"))
            where.append(
                f"EXISTS (SELECT 1 FROM {other_table} r WHERE {same_key('cur', 'r', other.on)} "
                f"AND {guard(other.where, ctx.scope('right', right=(other.dataset, 'r')))} "
                f"AND {guard(other.match_where, match_scope)})"
            )

        if rule.allowed_transitions is not None:
            allowed = [
                f"(prev.{state} IS NOT DISTINCT FROM {literal(a)} AND cur.{state} IS NOT DISTINCT FROM {literal(b)})"
                for a, b in rule.allowed_transitions
            ]
            where.append(f"prev.{state} IS DISTINCT FROM cur.{state}")
            if allowed:
                where.append(f"NOT ({' OR '.join(allowed)})")
            expected = f"{rule.state} changes only by {rule.allowed_transitions}"
        else:
            where.append(f"prev.{state} IS NOT DISTINCT FROM {literal(rule.from_)}")
            where.append(f"cur.{state} IS NOT DISTINCT FROM {literal(rule.to)}")
            failures: list[str] = []
            expected_parts: list[str] = []
            if rule.forbid:
                failures.append("TRUE")
                expected_parts.append("never")
            if rule.requires is not None:
                failures.append(violated(rule.requires, both))
                expected_parts.append(rule.requires)
            if rule.requires_run is not None:
                # RUN(cond) at t = consecutive months ending at t in which cond
                # held. It can only reach `min` from month `min` of the batch
                # on, so earlier months are not checked.
                run = rule.requires_run
                cond = guard(run.cond, ctx.scope("t", t=(rule.dataset, "t")))
                joins += (
                    f" LEFT JOIN ({run_lengths(table, key, period_name, cond)}) run "
                    f"ON {same_key('run', 'cur', key)} AND run.{period} = cur.{period}"
                )
                evaluable = f"cur.{period} >= {ctx.first_period_sql()} + INTERVAL {run.min - 1} MONTH"
                failures.append(f'({evaluable} AND COALESCE(run."__run", 0) < {run.min})')
                expected_parts.append(f"{run.min} consecutive month(s) of: {run.cond}")
            where.append(f"({' OR '.join(failures)})")
            expected = f"{rule.state} {rule.from_} -> {rule.to}: {'; '.join(expected_parts)}"

        report = [*key, period_name]
        sql = f"SELECT {columns('cur', report)} {joins} WHERE {' AND '.join(where)}"
        return CompiledRule(sql, report, expected)
