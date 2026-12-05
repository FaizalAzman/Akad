from __future__ import annotations

import pandas as pd

from akad.models.contract import BusinessRule, DataContract
from akad.models.result import ClauseResult, ClauseStatus
from akad.validators.base import Validator


def _exempt_rows(df: pd.DataFrame, rule: BusinessRule, contract: DataContract) -> pd.Series | None:
    """Rows the rule does not apply to: a soft rule's overridden rows, and
    rows of months in which the rule is not in force. None if there are none."""
    exempt: pd.Series | None = None
    if rule.override_column is not None:
        exempt = df[rule.override_column].fillna(False).astype(bool)
    if rule.effective_from or rule.effective_to:
        column = contract.periods.column if contract.periods else None
        if column is None or column not in df.columns:
            raise ValueError("effective_from/effective_to need a `periods` section and its period column")
        from akad.rules.context import to_month_start

        first_day = to_month_start(df[column])
        last_day = first_day + pd.offsets.MonthEnd(0)
        out_of_force = pd.Series(False, index=df.index)
        if rule.effective_from:
            out_of_force |= last_day < pd.Timestamp(rule.effective_from)
        if rule.effective_to:
            out_of_force |= first_day > pd.Timestamp(rule.effective_to)
        exempt = out_of_force if exempt is None else (exempt | out_of_force)
    return exempt


class BusinessRuleValidator(Validator):
    """Evaluates cross-column/conditional rules expressed as pandas boolean
    expressions — e.g. "status != 'COMPLETED' or ship_date.notnull()" or
    "end_date >= start_date". A rule passes only if every row satisfies it.

    Expressions run through pandas' own restricted expression grammar
    (df.eval(..., engine="python")), not Python's builtin eval() — it has no
    access to builtins, imports, or arbitrary function calls. As with every
    other contract field, the expression text is assumed to come from a
    trusted contract author, not untrusted end-user input.
    """

    def validate(
        self,
        df: pd.DataFrame,
        contract: DataContract,
        _reader_last_modified: float | None,
    ) -> list[ClauseResult]:
        results: list[ClauseResult] = []
        if df.empty:
            return results

        for rule in contract.business_rules:
            try:
                mask = df.eval(rule.expression, engine="python")
                exempt = _exempt_rows(df, rule, contract)
                if exempt is not None:
                    mask = mask | exempt
            except Exception as exc:
                results.append(_with_source(ClauseResult(
                    clause_type="business_rule.error",
                    clause_target=rule.name,
                    status=ClauseStatus.ERROR,
                    expected="expression to evaluate against every row",
                    observed=f"evaluation failed: {exc}",
                    message=f'Business rule "{rule.name}" failed to evaluate: {exc}',
                ), rule))
                continue

            violations = int((~mask).sum())
            suffix = f" — {rule.description}" if rule.description else ""
            results.append(_with_source(ClauseResult.check(
                "business_rule", rule.name, violations == 0,
                expected="0 violating rows", observed=f"{violations} violating row(s)",
                fail_message=f'Business rule "{rule.name}" violated by {violations} row(s){suffix}',
            ), rule))

        return results


def _with_source(result: ClauseResult, rule: BusinessRule) -> ClauseResult:
    """Name the rule and its source clause in the result, if it declares one."""
    if rule.sources:
        result.rule_id = rule.name
        result.source = [s.model_dump(mode="json", exclude_none=True) for s in rule.sources]
    return result
