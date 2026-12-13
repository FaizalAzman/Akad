from __future__ import annotations

from akad.models.contract import DataContract, ReconciliationRule, ReconciliationSide
from akad.models.result import ClauseResult
from akad.rules.context import RuleContext, RuleEvaluationError
from akad.rules.expr import Scope, Tolerance, guard, quote, violated
from akad.rules.runner import (
    CompiledRule,
    all_null_sql,
    columns,
    measure_sql,
    missing_side,
    need,
    run_rule,
    same_key,
)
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
        key present on any side (an outer join). Each periodic side counts the
        rows of its batch and its rows without a period (a NULL period, like
        any NULL `by` value, is a key of its own). A side with no rows for a
        key counts as 0 (SUM, COUNT) or NULL (MIN, MAX), unless `missing:
        violation`; a side whose rows hold only NULL values gives NULL (see
        measure_sql)."""
        ctes: list[str] = []
        names: dict[str | tuple[str, str], str] = {c: f"k.{quote(c)}" for c in rule.by}
        joins: list[str] = []
        absent: list[str] = []
        null_measures: dict[str, str] = {}
        flags: list[str] = []

        for side_name, side in sides.items():
            table = ctx.table(side.dataset)
            ctx.require_columns(side.dataset, rule.by)
            cte = quote(f"__side_{side_name}")
            scope = ctx.scope("t", t=(side.dataset, "t"))
            period = ctx.period_ref(side.dataset, "t")
            selected = [f"t.{quote(c)} AS {quote(c)}" for c in rule.by]
            selected += [f"{measure_sql(m, 't', scope)} AS {quote(n)}" for n, m in side.measures.items()]
            for measure_name, measure in side.measures.items():
                if measure.function == "count" or measure.null_as_zero:
                    continue
                flag = f"__akad_null_{len(null_measures)}"
                label = side_name if rule.kind == "equal" else f"{side_name}.{measure_name}"
                null_measures[label] = flag
                selected.append(f"{all_null_sql(measure, 't', scope)} AS {quote(flag)}")
                flags.append(f"COALESCE({cte}.{quote(flag)}, FALSE) AS {quote(flag)}")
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
                names[(side_name, measure_name)] = missing_side(
                    measure, f"{cte}.{quote(measure_name)}", f'{cte}."__present"',
                )

        if rule.by:
            by = ", ".join(quote(c) for c in rule.by)
            keys = " UNION ".join(f"SELECT {by} FROM {quote(f'__side_{n}')}" for n in sides)
        else:
            keys = 'SELECT 1 AS "__all"'
        ctes.append(f'"__keys" AS ({keys})')

        failed = violated(expect, Scope(names=names, grain=ctx.grain), _tolerance(rule))
        if rule.missing == "violation":
            failed = f"({failed} OR {' OR '.join(absent)})"
        selected_keys = ", ".join([columns("k", rule.by), *flags])
        sql = f"WITH {', '.join(ctes)} SELECT {selected_keys} FROM \"__keys\" k {' '.join(joins)} WHERE {failed}"
        return CompiledRule(sql, rule.by, expect, null_measures=null_measures)

    # ── exists, not_exists ──────────────────────────────────────────────────

    def _exists(self, rule: ReconciliationRule, ctx: RuleContext) -> CompiledRule:
        """Every selected left row needs (exists) or must not have (not_exists)
        a right row with equal `on` keys (NULL matching NULL) that satisfies
        `match_where`. The match condition is tested inside the sub-query, not
        afterwards. The left rows are those of the batch (and those without a
        period); the right rows are the whole right dataset, history included."""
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
        return CompiledRule(
            sql, keys, f"{verb} in {rside.dataset} on {rule.on}",
            null_keys=[(lside.dataset, rule.on), (rside.dataset, rule.on)],
        )

    # ── lookup ──────────────────────────────────────────────────────────────

    def _lookup(self, rule: ReconciliationRule, ctx: RuleContext) -> CompiledRule:
        """For each selected left row, compute the measures of every lookup
        from its matching rows, then assert `expect` on the row. Lookups are
        independent: one cannot use the result of another. As for exists, the
        left rows are those of the batch, the lookups read every row and NULL
        matches NULL in `on`. Left rows are told apart by their row number
        (``__akad_row``), so a lookup's measures always belong to its row."""
        lside, expect = need(rule.left, "left"), need(rule.expect, "expect")
        left = ctx.table(lside.dataset)
        left_scope = ctx.scope("left", left=(lside.dataset, "l"))
        period = ctx.period_ref(lside.dataset, "l")
        ctes = [
            f'"__left" AS (SELECT l.* FROM {left} l '
            f"WHERE {ctx.in_batch(lside.dataset, 'l', keep_missing=True)} "
            f"AND {guard(lside.where, left_scope)} AND {ctx.effective(rule, period)} "
            f"AND {ctx.not_overridden(rule, lside.dataset, 'l')})"
        ]
        joins: list[str] = []
        names: dict[str | tuple[str, str], str] = {}
        null_measures: dict[str, str] = {}
        flags: list[str] = []
        null_keys: list[tuple[str, list[str]]] = []

        for lookup in rule.lookups:
            right = ctx.table(lookup.dataset)
            ctx.require_columns(lside.dataset, lookup.on)
            ctx.require_columns(lookup.dataset, lookup.on)
            cte = quote(f"__lookup_{lookup.name}")
            right_scope = ctx.scope("right", right=(lookup.dataset, "r"))
            both = ctx.scope(left=(lside.dataset, "l"), right=(lookup.dataset, "r"))
            null_keys += [(lside.dataset, lookup.on), (lookup.dataset, lookup.on)]
            measures = [f"{measure_sql(m, 'r', right_scope)} AS {quote(n)}" for n, m in lookup.measures.items()]
            for measure_name, measure in lookup.measures.items():
                if measure.function == "count" or measure.null_as_zero:
                    continue
                flag = f"__akad_null_{len(null_measures)}"
                null_measures[f"{lookup.name}.{measure_name}"] = flag
                measures.append(f"{all_null_sql(measure, 'r', right_scope)} AS {quote(flag)}")
                flags.append(f"COALESCE({cte}.{quote(flag)}, FALSE) AS {quote(flag)}")
            ctes.append(
                f'{cte} AS (SELECT l."__akad_row", {", ".join(measures)}, TRUE AS "__present" '
                f'FROM "__left" l JOIN {right} r '
                f"ON {same_key('l', 'r', lookup.on)} AND {guard(lookup.where, right_scope)} "
                f'AND {guard(lookup.match_where, both)} GROUP BY l."__akad_row")'
            )
            joins.append(f'LEFT JOIN {cte} ON {cte}."__akad_row" = l."__akad_row"')
            for measure_name, measure in lookup.measures.items():
                names[(lookup.name, measure_name)] = missing_side(
                    measure, f"{cte}.{quote(measure_name)}", f'{cte}."__present"',
                )

        keys = ctx.row_key(lside.dataset) or list(dict.fromkeys(c for lk in rule.lookups for c in lk.on))
        if not keys:
            raise RuleEvaluationError(f"no key to report for dataset {lside.dataset!r}")
        row_scope = ctx.scope("left", left=(lside.dataset, "l"))
        row_scope.names = names
        selected = ", ".join([columns("l", keys), *flags])
        sql = (
            f"WITH {', '.join(ctes)} SELECT {selected} FROM \"__left\" l {' '.join(joins)} "
            f"WHERE {violated(expect, row_scope, _tolerance(rule))}"
        )
        return CompiledRule(sql, keys, expect, null_measures=null_measures, null_keys=null_keys)
