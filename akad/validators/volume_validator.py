from __future__ import annotations

import datetime as dt
from typing import Any

import pandas as pd

from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus, apply_on_fail
from akad.rules import grain as grains
from akad.validators.base import Validator
from akad.validators.percent import percentage, reported, within_percentage

_TREND_CLAUSES = (
    ("volume.max_drop_percentage", "max_drop_percentage", "drop"),
    ("volume.max_spike_percentage", "max_spike_percentage", "spike"),
)


class VolumeValidator(Validator):
    """Row-count limits and the period-over-period trend.

    ``min_rows`` / ``max_rows`` count *df*: the whole dataset (``scope:
    full``) or the batch of periods being checked (``scope: filtered``); the
    engine passes the matching frame.

    ``max_drop_percentage`` / ``max_spike_percentage`` compare the row count
    of one period with the row count of the immediately previous calendar
    period of the contract's ``periods.grain``. The period checked is the
    last period of *batch* when periods were given, otherwise the latest
    period in the data. Both counts come from *full_df* (the whole dataset),
    so a one-period batch is still compared with the period before it, and
    with either scope. See :func:`_check_volume_trends` for the gap rules.
    """

    def validate(
        self,
        df: pd.DataFrame,
        contract: DataContract,
        _reader_last_modified: float | None,
        *,
        full_df: pd.DataFrame | None = None,
        batch: tuple[dt.date, dt.date] | None = None,
    ) -> list[ClauseResult]:
        if not contract.volume:
            return []

        results: list[ClauseResult] = []
        row_count = len(df)

        if contract.volume.min_rows is not None:
            results.append(ClauseResult.check(
                "volume.min_rows", None, row_count >= contract.volume.min_rows,
                expected={"min_rows": contract.volume.min_rows}, observed={"rows": row_count},
                fail_message=f"Row count {row_count} is below minimum {contract.volume.min_rows}",
            ))

        if contract.volume.max_rows is not None:
            results.append(ClauseResult.check(
                "volume.max_rows", None, row_count <= contract.volume.max_rows,
                expected={"max_rows": contract.volume.max_rows}, observed={"rows": row_count},
                fail_message=f"Row count {row_count} exceeds maximum {contract.volume.max_rows}",
            ))

        if contract.volume.max_drop_percentage is not None or contract.volume.max_spike_percentage is not None:
            results.extend(_check_volume_trends(df if full_df is None else full_df, contract, batch))

        return apply_on_fail(results, contract.volume.on_fail)


def _trend_limits(contract: DataContract) -> list[tuple[str, float, str]]:
    """(clause type, limit, 'drop' or 'spike') of each configured trend limit."""
    assert contract.volume is not None  # noqa: S101
    out: list[tuple[str, float, str]] = []
    for clause_type, field, kind in _TREND_CLAUSES:
        limit = getattr(contract.volume, field)
        if limit is not None:
            out.append((clause_type, float(limit), kind))
    return out


def _not_checked(
    contract: DataContract, status: ClauseStatus, observed: dict[str, Any], message: str,
) -> list[ClauseResult]:
    """One SKIPPED or ERROR clause per configured trend limit. *observed* is
    ``{"reason": ...}`` for SKIPPED, ``{"error": ...}`` for ERROR."""
    return [
        ClauseResult(
            clause_type=clause_type,
            clause_target=None,
            status=status,
            expected={"max_percentage": limit},
            observed=dict(observed),
            message=f"{clause_type} not checked: {message}",
        )
        for clause_type, limit, _kind in _trend_limits(contract)
    ]


def _check_volume_trends(
    df: pd.DataFrame, contract: DataContract, batch: tuple[dt.date, dt.date] | None,
) -> list[ClauseResult]:
    """Compare the row count of the period checked with the previous period.

    Periods are read with the contract's grain (``'2024-9'`` and
    ``'2024-09'`` are the same month, and ``'2024-9'`` comes before
    ``'2024-10'``). The previous period is always the immediately previous
    calendar period: a gap is never bridged.

    - The previous period has rows: the change is checked against the limits.
    - The previous period has no rows but earlier periods do: the data has a
      gap. The drop limit sees a 100% drop and the spike limit a rise from 0
      rows (unbounded), so both FAIL unless the limit allows it.
    - No rows at all before the period checked: nothing to compare with,
      SKIPPED with the reason.

    A configured trend limit always yields a clause: SKIPPED when there is no
    ``periods`` section or no period in the data, ERROR when the period
    column is missing or holds values that cannot be read.
    """
    if contract.periods is None:
        return _not_checked(
            contract, ClauseStatus.SKIPPED, {"reason": "no periods section"},
            "the contract has no 'periods' section; add periods.column (and periods.grain) "
            "to name the column that holds each row's period",
        )
    column, grain = contract.periods.column, contract.periods.grain
    if column not in df.columns:
        return _not_checked(
            contract, ClauseStatus.ERROR, {"error": f"column {column!r} missing"},
            f"period column {column!r} (periods.column) not found in the dataset",
        )
    start, unreadable = grains.normalise(df[column], grain)
    if unreadable.any():
        return _not_checked(
            contract, ClauseStatus.ERROR, {"error": "unreadable period value(s)"},
            grains.unreadable_message(df[column], unreadable, grain, column),
        )
    present = start.dropna()
    if batch is not None:
        current = pd.Timestamp(batch[1])
    elif present.empty:
        return _not_checked(
            contract, ClauseStatus.SKIPPED, {"reason": "no periods"}, f"column {column!r} has no period values",
        )
    else:
        current = pd.Timestamp(present.max())
    return _compare_with_previous(contract, present, current, grain)


def _compare_with_previous(
    contract: DataContract, present: pd.Series, current: pd.Timestamp, grain: str,
) -> list[ClauseResult]:
    """The trend clauses for period *current*, given every row's period start
    (*present*, without missing values)."""
    previous = pd.Timestamp(grains.shift_date(current.date(), grain, -1))
    counts = present.value_counts()
    curr_count = int(counts.get(current, 0))
    prev_count = int(counts.get(previous, 0))
    curr_name = grains.format_period(current, grain)
    prev_name = grains.format_period(previous, grain)

    gap = gap_change = ""
    counts_seen: dict[str, Any] = {
        "previous_period": prev_name, "previous_rows": prev_count,
        "current_period": curr_name, "current_rows": curr_count,
    }
    if prev_count == 0:
        earlier = present[present < previous]
        if earlier.empty:
            return _not_checked(
                contract, ClauseStatus.SKIPPED, {"reason": "no earlier rows", "current_period": curr_name},
                f"no rows in {prev_name} or any earlier {grain} to compare {curr_name} with",
            )
        last_earlier = pd.Timestamp(earlier.max())
        counts_seen["earlier_period"] = grains.format_period(last_earlier, grain)
        counts_seen["earlier_rows"] = int(counts[last_earlier])
        gap_change = f"{grains.format_period(last_earlier, grain)}: {int(counts[last_earlier])} -> {prev_name}: 0"
        gap = (
            f"{prev_name} has no rows; the last earlier {grain} with rows is "
            f"{grains.format_period(last_earlier, grain)} ({int(counts[last_earlier])} rows). "
            f"The trend compares {curr_name} with the immediately previous {grain} and never bridges a gap"
        )

    results: list[ClauseResult] = []
    change = f"{prev_name}: {prev_count} -> {curr_name}: {curr_count}"
    for clause_type, limit, kind in _trend_limits(contract):
        shown_change = change
        if kind == "drop" and gap:
            # The empty previous period is itself a 100% drop.
            moved, base, shown_change = 1, 1, gap_change
        elif kind == "drop":
            moved, base = max(0, prev_count - curr_count), prev_count
        else:
            moved, base = max(0, curr_count - prev_count), prev_count
        pct = percentage(moved, base)
        shown = "unbounded" if base == 0 and moved else f"{pct:.1f}%"
        verb = "dropped" if kind == "drop" else "spiked"
        fail_message = (
            f"Period row count {verb} by {shown} ({shown_change}), exceeds max_{kind}_percentage={limit}%"
        )
        if gap:
            fail_message += f": {gap}"
        results.append(ClauseResult.check(
            clause_type,
            None,
            within_percentage(moved, base, limit),
            expected={"max_percentage": limit},
            observed={"percentage": reported(pct), **counts_seen},
            fail_message=fail_message,
        ))
    return results
