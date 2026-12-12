from __future__ import annotations

import pandas as pd

from akad.models.contract import DataContract
from akad.models.result import ClauseResult
from akad.validators.base import Validator


class VolumeValidator(Validator):
    def validate(
        self,
        df: pd.DataFrame,
        contract: DataContract,
        _reader_last_modified: float | None,
    ) -> list[ClauseResult]:
        if not contract.volume:
            return []

        results: list[ClauseResult] = []
        row_count = len(df)

        if contract.volume.min_rows is not None:
            results.append(ClauseResult.check(
                "volume.min_rows", None, row_count >= contract.volume.min_rows,
                expected=f">= {contract.volume.min_rows} rows", observed=f"{row_count} rows",
                fail_message=f"Row count {row_count} is below minimum {contract.volume.min_rows}",
            ))

        if contract.volume.max_rows is not None:
            results.append(ClauseResult.check(
                "volume.max_rows", None, row_count <= contract.volume.max_rows,
                expected=f"<= {contract.volume.max_rows} rows", observed=f"{row_count} rows",
                fail_message=f"Row count {row_count} exceeds maximum {contract.volume.max_rows}",
            ))

        if (
            (contract.volume.max_drop_percentage is not None or contract.volume.max_spike_percentage is not None)
            and contract.periods is not None
            and contract.periods.column in df.columns
        ):
            results.extend(_check_volume_trends(df, contract))

        return results


def _check_volume_trends(df: pd.DataFrame, contract: DataContract) -> list[ClauseResult]:
    assert contract.volume is not None and contract.periods is not None  # noqa: S101
    counts = df.groupby(contract.periods.column, sort=True).size()
    if len(counts) < 2:
        return []
    prev_count = int(counts.iloc[-2])
    curr_count = int(counts.iloc[-1])
    if prev_count == 0:
        return []
    pct_change = ((curr_count - prev_count) / prev_count) * 100.0
    results: list[ClauseResult] = []
    if contract.volume.max_drop_percentage is not None:
        drop_pct = max(0.0, -pct_change)
        results.append(ClauseResult.check(
            "volume.max_drop_percentage",
            None,
            drop_pct <= contract.volume.max_drop_percentage,
            expected=f"drop <= {contract.volume.max_drop_percentage}%",
            observed=f"drop = {drop_pct:.1f}% ({prev_count} -> {curr_count})",
            fail_message=(
                f"Period row count dropped by {drop_pct:.1f}% ({prev_count} -> {curr_count}), "
                f"exceeds max_drop_percentage={contract.volume.max_drop_percentage}%"
            ),
        ))
    if contract.volume.max_spike_percentage is not None:
        spike_pct = max(0.0, pct_change)
        results.append(ClauseResult.check(
            "volume.max_spike_percentage",
            None,
            spike_pct <= contract.volume.max_spike_percentage,
            expected=f"spike <= {contract.volume.max_spike_percentage}%",
            observed=f"spike = {spike_pct:.1f}% ({prev_count} -> {curr_count})",
            fail_message=(
                f"Period row count spiked by {spike_pct:.1f}% ({prev_count} -> {curr_count}), "
                f"exceeds max_spike_percentage={contract.volume.max_spike_percentage}%"
            ),
        ))
    return results
