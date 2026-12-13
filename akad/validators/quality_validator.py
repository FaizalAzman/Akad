from __future__ import annotations

import numpy as np
import pandas as pd

from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus
from akad.validators.base import Validator
from akad.validators.percent import percentage, within_percentage
from akad.validators.schema_validator import first_occurrences


class QualityValidator(Validator):
    def validate(
        self,
        df: pd.DataFrame,
        contract: DataContract,
        _reader_last_modified: float | None,
    ) -> list[ClauseResult]:
        results: list[ClauseResult] = []
        # Repeated column names are reported by SchemaValidator; check the first.
        df = first_occurrences(df)

        for rule in contract.quality:
            if rule.column not in df.columns:
                results.append(ClauseResult(
                    clause_type="quality",
                    clause_target=rule.column,
                    status=ClauseStatus.FAIL,
                    expected="column present",
                    observed="column missing",
                    message=f'Quality rule failed: column "{rule.column}" not found',
                ))
                continue

            series = df[rule.column]
            total  = len(series)
            if total == 0:
                results.append(ClauseResult(
                    clause_type="quality",
                    clause_target=rule.column,
                    status=ClauseStatus.SKIPPED,
                    expected="non-empty dataset",
                    observed="0 rows",
                    message=f'Quality rule skipped: column "{rule.column}" has 0 rows',
                ))
                continue

            if rule.max_null_percentage is not None:
                nulls = int(series.isnull().sum())
                null_pct = percentage(nulls, total)
                results.append(ClauseResult.check(
                    "quality.null_percentage", rule.column,
                    within_percentage(nulls, total, rule.max_null_percentage),
                    expected=f"<= {rule.max_null_percentage}%", observed=f"{null_pct:.2f}%",
                    fail_message=f'Column "{rule.column}" null rate {null_pct:.2f}% exceeds {rule.max_null_percentage}%',
                ))

            if rule.max_duplicate_percentage is not None:
                non_null_dups = int(series.dropna().duplicated().sum())
                dup_pct = percentage(non_null_dups, total)
                results.append(ClauseResult.check(
                    "quality.duplicate_percentage", rule.column,
                    within_percentage(non_null_dups, total, rule.max_duplicate_percentage),
                    expected=f"<= {rule.max_duplicate_percentage}%", observed=f"{dup_pct:.2f}%",
                    fail_message=f'Column "{rule.column}" duplicate rate {dup_pct:.2f}% exceeds {rule.max_duplicate_percentage}%',
                ))

            if rule.min_value is not None:
                results.append(_check_bound(series, rule.column, rule.min_value, is_min=True))

            if rule.max_value is not None:
                results.append(_check_bound(series, rule.column, rule.max_value, is_min=False))

        return results


def _check_bound(series: pd.Series, column: str, bound: float, *, is_min: bool) -> ClauseResult:
    clause_type = "quality.min_value" if is_min else "quality.max_value"
    op_label = ">=" if is_min else "<="
    non_null = series.dropna()
    if non_null.empty:
        return ClauseResult(
            clause_type=clause_type,
            clause_target=column,
            status=ClauseStatus.SKIPPED,
            expected=f"{op_label} {bound}",
            observed="all values are null",
            message=f'Column "{column}" has no non-null values to check {clause_type}',
        )
    try:
        obs = non_null.min() if is_min else non_null.max()
        if isinstance(obs, np.integer):
            # Compare as a Python int: int-to-float comparison is exact there,
            # while NumPy rounds an int64 above 2**53 to the nearest float first.
            obs = int(obs)
        passed = bool(obs >= bound) if is_min else bool(obs <= bound)
    except TypeError as exc:
        return ClauseResult(
            clause_type=clause_type,
            clause_target=column,
            status=ClauseStatus.ERROR,
            expected=f"{op_label} {bound}",
            observed=f"incomparable column dtype ({series.dtype})",
            message=f'Column "{column}" cannot be compared with numeric bound {bound}: {exc}',
        )
    verb = "min value" if is_min else "max value"
    relation = "is below" if is_min else "exceeds"
    return ClauseResult.check(
        clause_type, column, passed,
        expected=f"{op_label} {bound}", observed=str(obs),
        fail_message=f'Column "{column}" {verb} {obs} {relation} {bound}',
    )
