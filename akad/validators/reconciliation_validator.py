from __future__ import annotations

from akad.models.contract import DataContract, MeasureSpec, ReconciliationRule, ReconciliationSide
from akad.models.result import ClauseResult
from akad.rules.context import RuleContext, RuleEvaluationError
from akad.rules.expr import Scope, Tolerance, guard, quote, violated
from akad.rules.runner import CompiledRule, columns, measure_sql, need, run_rule, same_key, zero_if_missing
from akad.validators.base import ContextValidator


def _tolerance(rule: ReconciliationRule) -> Tolerance | None:
    return Tolerance(rule.tolerance.abs, rule.tolerance.round) if rule.tolerance else None


class ReconciliationValidator(ContextValidator):
    """Rules that relate two or more datasets (see ReconciliationRule)."""

    def validate(self, ctx: RuleContext, contract: DataContract) -> list[ClauseResult]:
        return [run_rule(ctx, "reconciliation_rule", rule, self.compile) for rule in contract.reconciliation_rules]

    def compile(self, rule: ReconciliationRule, ctx: RuleContext) -> CompiledRule:
        if rule.kind == "equal":
            left, right = need(rule.left, "left"), need(rule.right, "right")
            sides = {
                "left":  left.model_copy(update={"measures": {"value": need(left.measure, "left.measure")}}),
                "right": right.model_copy(update={"measures": {"value": need(right.measure, "right.measure")}}),
            }
            return self._compare(rule, ctx, sides, "left.value == right.value")
        if rule.kind == "compare":
            return self._compare(rule, ctx, rule.sides, need(rule.expect, "expect"))
        if rule.kind in ("exists", "not_exists"):
            return self._exists(rule, ctx)
        return self._lookup(rule, ctx)

    # ── equal, compare ──────────────────────────────────────────────────────

    def _compare(
        self, rule: ReconciliationRule, ctx: RuleContext, sides: dict[str, ReconciliationSide], expect: str,
    ) -> CompiledRule:
        """Aggregate each side by the `by` keys, then assert `expect` for every
        key present on any side. Each periodic side counts the rows of its
        batch and its rows without a period (a NULL period is a key of its own). A side with no rows for a key counts as 0
        (SUM, COUNT) or NULL (MIN, MAX), unless `missing: violation`."""
        ctes: list[str] = []
        names: dict[str | tuple[str, str], str] = {c: f"k.{quote(c)}" for c in rule.by}
        joins: list[str] = []
        absent: list[str] = []

        for side_name, side in sides.items():
            table = ctx.table(side.dataset)
            ctx.require_columns(side.dataset, rule.by)
            cte = quote(f"__side_{side_name}")
            scope = ctx.scope("t", t=(side.dataset, "t"))
            period = ctx.period_ref(side.dataset, "t")
            selected = [f"t.{quote(c)} AS {quote(c)}" for c in rule.by]
            selected += [f"{measure_sql(m, 't', scope)} AS {quote(n)}" for n, m in side.measures.items()]
            group_by = f" GROUP BY {', '.join(f't.{quote(c)}' for c in rule.by)}" if rule.by else ""
            ctes.append(
                f"{cte} AS (SELECT {', '.join(selected)}, TRUE AS \"__present\" FROM {table} t "
                f"WHERE {ctx.in_batch(side.dataset, 't', keep_missing=True)} AND {guard(side.where, scope)} "
                f"AND {ctx.effective(rule, period)}{group_by})"
            )
            on = " AND ".join(f"k.{quote(c)} IS NOT DISTINCT FROM {cte}.{quote(c)}" for c in rule.by) or "TRUE"
            joins.append(f"LEFT JOIN {cte} ON {on}")
            absent.append(f'{cte}."__present" IS NULL')
            for measure_name, measure in side.measures.items():
                names[(side_name, measure_name)] = zero_if_missing(measure, f"{cte}.{quote(measure_name)}")

        if rule.by:
            by = ", ".join(quote(c) for c in rule.by)
            keys = " UNION ".join(f"SELECT {by} FROM {quote(f'__side_{n}')}" for n in sides)
        else:
            keys = 'SELECT 1 AS "__all"'
        ctes.append(f'"__keys" AS ({keys})')

        failed = violated(expect, Scope(names=names, grain=ctx.grain), _tolerance(rule))
        if rule.missing == "violation":
            failed = f"({failed} OR {' OR '.join(absent)})"
        sql = f"WITH {', '.join(ctes)} SELECT {columns('k', rule.by)} FROM \"__keys\" k {' '.join(joins)} WHERE {failed}"
        return CompiledRule(sql, rule.by, expect)

    # ── exists, not_exists ──────────────────────────────────────────────────

    def _exists(self, rule: ReconciliationRule, ctx: RuleContext) -> CompiledRule:
        """Every selected left row needs (exists) or must not have (not_exists)
        a right row with equal `on` keys that satisfies `match_where`. The
        match condition is tested inside the sub-query, not afterwards. The
        left rows are those of the batch (and those without a period); the
        right rows are the whole right dataset, history included."""
        lside, rside = need(rule.left, "left"), need(rule.right, "right")
        left, right = ctx.table(lside.dataset), ctx.table(rside.dataset)
        ctx.require_columns(lside.dataset, rule.on)
        ctx.require_columns(rside.dataset, rule.on)
        both = ctx.scope(left=(lside.dataset, "l"), right=(rside.dataset, "r"))
        match = (
            f"SELECT 1 FROM {right} r WHERE {same_key('l', 'r', rule.on)} "
            f"AND {guard(rside.where, ctx.scope('right', right=(rside.dataset, 'r')))} "
            f"AND {guard(rule.match_where, both)}"
        )
        keys = ctx.row_key(lside.dataset) or rule.on
        period = ctx.period_ref(lside.dataset, "l")
        wanted = "NOT EXISTS" if rule.kind == "exists" else "EXISTS"
        sql = (
            f"SELECT {columns('l', keys)} FROM {left} l "
            f"WHERE {ctx.in_batch(lside.dataset, 'l', keep_missing=True)} "
            f"AND {guard(lside.where, ctx.scope('left', left=(lside.dataset, 'l')))} "
            f"AND {ctx.effective(rule, period)} AND {ctx.not_overridden(rule, lside.dataset, 'l')} "
            f"AND {wanted} ({match})"
        )
        verb = "a matching row" if rule.kind == "exists" else "no matching row"
        return CompiledRule(sql, keys, f"{verb} in {rside.dataset} on {rule.on}")

    # ── lookup ──────────────────────────────────────────────────────────────

    def _lookup(self, rule: ReconciliationRule, ctx: RuleContext) -> CompiledRule:
        """For each selected left row, compute the measures of every lookup
        from its matching rows, then assert `expect` on the row. Lookups are
        independent: one cannot use the result of another. As for exists, the
        left rows are those of the batch and the lookups read every row."""
        lside, expect = need(rule.left, "left"), need(rule.expect, "expect")
        left = ctx.table(lside.dataset)
        left_scope = ctx.scope("left", left=(lside.dataset, "l"))
        period = ctx.period_ref(lside.dataset, "l")
        ctes = [
            f'"__left" AS (SELECT l.*, ROW_NUMBER() OVER () AS "__row" FROM {left} l '
            f"WHERE {ctx.in_batch(lside.dataset, 'l', keep_missing=True)} "
            f"AND {guard(lside.where, left_scope)} AND {ctx.effective(rule, period)} "
            f"AND {ctx.not_overridden(rule, lside.dataset, 'l')})"
        ]
        joins: list[str] = []
        names: dict[str | tuple[str, str], str] = {}

        for lookup in rule.lookups:
            right = ctx.table(lookup.dataset)
            ctx.require_columns(lside.dataset, lookup.on)
            ctx.require_columns(lookup.dataset, lookup.on)
            cte = quote(f"__lookup_{lookup.name}")
            right_scope = ctx.scope("right", right=(lookup.dataset, "r"))
            both = ctx.scope(left=(lside.dataset, "l"), right=(lookup.dataset, "r"))
            measures = ", ".join(
                f"{measure_sql(m, 'r', right_scope)} AS {quote(n)}" for n, m in lookup.measures.items()
            )
            ctes.append(
                f'{cte} AS (SELECT l."__row", {measures} FROM "__left" l JOIN {right} r '
                f"ON {same_key('l', 'r', lookup.on)} AND {guard(lookup.where, right_scope)} "
                f'AND {guard(lookup.match_where, both)} GROUP BY l."__row")'
            )
            joins.append(f'LEFT JOIN {cte} ON {cte}."__row" = l."__row"')
            for measure_name, measure in lookup.measures.items():
                names[(lookup.name, measure_name)] = _lookup_value(measure, f"{cte}.{quote(measure_name)}")

        keys = ctx.row_key(lside.dataset) or list(dict.fromkeys(c for lk in rule.lookups for c in lk.on))
        if not keys:
            raise RuleEvaluationError(f"no key to report for dataset {lside.dataset!r}")
        row_scope = ctx.scope("left", left=(lside.dataset, "l"))
        row_scope.names = names
        sql = (
            f"WITH {', '.join(ctes)} SELECT {columns('l', keys)} FROM \"__left\" l {' '.join(joins)} "
            f"WHERE {violated(expect, row_scope, _tolerance(rule))}"
        )
        return CompiledRule(sql, keys, expect)


def _lookup_value(measure: MeasureSpec, sql: str) -> str:
    return zero_if_missing(measure, sql)
