"""Issue #46: percentage limits pass at their exact value, and the volume
trend reads periods with the contract's grain and compares the batch's last
period with the immediately previous calendar period."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from akad.engine import validate_dataframe
from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus
from akad.validators.percent import percentage, within_percentage
from akad.validators.quality_validator import QualityValidator
from akad.validators.volume_validator import VolumeValidator

DROP = "volume.max_drop_percentage"
SPIKE = "volume.max_spike_percentage"


def _contract(**extra: object) -> DataContract:
    raw: dict[str, object] = {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "T", "email": "t@e.com"}},
        "dataset": {"format": "parquet", "location": "x.parquet"},
    }
    raw.update(extra)
    return DataContract.model_validate(raw)


def _trend_contract(grain: str = "month", **volume: object) -> DataContract:
    return _contract(periods={"column": "period", "grain": grain}, volume=volume)


def _trend(
    pct: float, prev: str, prev_rows: int, cur: str, cur_rows: int,
    earlier: str | None = None, earlier_rows: int | None = None,
) -> dict[str, object]:
    """``observed`` of a volume trend clause."""
    out: dict[str, object] = {
        "percentage": pct, "previous_period": prev, "previous_rows": prev_rows,
        "current_period": cur, "current_rows": cur_rows,
    }
    if earlier is not None:
        out.update(earlier_period=earlier, earlier_rows=earlier_rows)
    return out


def _periods(**counts: int) -> pd.DataFrame:
    """A frame with *count* rows for each period, in the order given. Keys use
    '_' for '-' (``p2024_9=3``)."""
    values: list[str] = []
    for key, count in counts.items():
        values += [key[1:].replace("_", "-")] * count
    return pd.DataFrame({"period": values})


def _clause(results: list[ClauseResult], clause_type: str) -> ClauseResult:
    found = [r for r in results if r.clause_type == clause_type]
    assert len(found) == 1, [(r.clause_type, r.status) for r in results]
    return found[0]


# ── exact percentage arithmetic ────────────────────────────────────────────

class TestWithinPercentage:
    def test_every_exact_integer_percentage_passes_its_own_limit(self):
        # 7 of 100 is 7.000000000000001% in floating point.
        assert (7 / 100) * 100 > 7
        for whole in range(1, 201):
            for part in range(whole + 1):
                if (part * 100) % whole == 0:
                    assert within_percentage(part, whole, (part * 100) // whole), (part, whole)

    def test_just_above_the_limit_fails(self):
        assert not within_percentage(8, 100, 7)
        assert not within_percentage(701, 10000, 7)

    def test_decimal_limit_is_read_as_written(self):
        # 71 of 1000 is exactly 7.1%; the float 7.1 is slightly below 7.1.
        assert within_percentage(71, 1000, 7.1)
        assert not within_percentage(72, 1000, 7.1)
        assert within_percentage(1, 3, 33.333333333333336)  # repr of 100/3

    def test_zero_whole_and_non_finite_limits(self):
        assert within_percentage(0, 0, 0)
        assert not within_percentage(1, 0, 1e9)
        assert within_percentage(1, 0, math.inf)
        assert within_percentage(5, 10, math.inf)
        assert not within_percentage(0, 10, math.nan)

    def test_percentage_for_display(self):
        assert percentage(7, 100) == pytest.approx(7)
        assert percentage(0, 0) == 0.0
        assert percentage(1, 0) == math.inf


class TestQualityPercentBoundary:
    def test_null_percentage_at_exact_limit_passes(self):
        df = pd.DataFrame({"x": [np.nan] * 7 + list(range(93))})
        res = QualityValidator().validate(df, _contract(quality=[{"column": "x", "max_null_percentage": 7}]), None)
        assert res[0].status == ClauseStatus.PASS
        assert res[0].observed == {"percentage": 7.0, "count": 7, "total": 100}

    def test_null_percentage_above_limit_fails_with_same_message(self):
        df = pd.DataFrame({"x": [np.nan] * 8 + list(range(92))})
        res = QualityValidator().validate(df, _contract(quality=[{"column": "x", "max_null_percentage": 7}]), None)
        assert res[0].status == ClauseStatus.FAIL
        assert res[0].message == 'Column "x" null rate 8.00% exceeds 7.0%'

    def test_duplicate_percentage_at_exact_limit_passes(self):
        # 7 of 25 rows are repeats: 28%, which is 28.000000000000004 as a float.
        df = pd.DataFrame({"x": [1] * 8 + list(range(100, 117))})
        assert (7 / 25) * 100 > 28
        rule = {"column": "x", "max_duplicate_percentage": 28}
        res = QualityValidator().validate(df, _contract(quality=[rule]), None)
        assert res[0].status == ClauseStatus.PASS
        assert res[0].observed == {"percentage": 28.0, "count": 7, "total": 25}
        rule = {"column": "x", "max_duplicate_percentage": 27.99}
        assert QualityValidator().validate(df, _contract(quality=[rule]), None)[0].status == ClauseStatus.FAIL


# ── volume trend: exact limits ─────────────────────────────────────────────

class TestTrendExactLimits:
    def test_drop_at_exact_limit_passes(self):
        res = validate_dataframe(_periods(p2024_01=100, p2024_02=93), _trend_contract(max_drop_percentage=7))
        drop = _clause(res.clause_results, DROP)
        assert drop.status == ClauseStatus.PASS
        assert drop.observed == _trend(7.0, "2024-01", 100, "2024-02", 93)

    def test_drop_above_limit_fails(self):
        res = validate_dataframe(_periods(p2024_01=100, p2024_02=92), _trend_contract(max_drop_percentage=7))
        assert _clause(res.clause_results, DROP).status == ClauseStatus.FAIL

    def test_spike_at_exact_limit_passes(self):
        contract = _trend_contract(max_spike_percentage=7)
        res = validate_dataframe(_periods(p2024_01=100, p2024_02=107), contract)
        assert _clause(res.clause_results, SPIKE).status == ClauseStatus.PASS
        res = validate_dataframe(_periods(p2024_01=100, p2024_02=108), contract)
        assert _clause(res.clause_results, SPIKE).status == ClauseStatus.FAIL


# ── volume trend: period order and grains ──────────────────────────────────

class TestTrendPeriodOrder:
    def test_unpadded_month_sorts_as_a_date(self):
        # As text, "2024-10" sorts before "2024-9" and a 90% drop read as a spike.
        res = validate_dataframe(
            _periods(p2024_9=100, p2024_10=10), _trend_contract(max_drop_percentage=10, max_spike_percentage=10),
        )
        drop = _clause(res.clause_results, DROP)
        assert drop.status == ClauseStatus.FAIL
        assert drop.observed == _trend(90.0, "2024-09", 100, "2024-10", 10)
        assert _clause(res.clause_results, SPIKE).status == ClauseStatus.PASS

    def test_padded_and_unpadded_spellings_are_one_month(self):
        df = pd.DataFrame({"period": ["2024-9"] * 50 + ["2024-09"] * 50 + ["2024-10"] * 100})
        res = validate_dataframe(df, _trend_contract(max_drop_percentage=0, max_spike_percentage=0))
        assert _clause(res.clause_results, DROP).status == ClauseStatus.PASS
        assert _clause(res.clause_results, SPIKE).observed == _trend(0.0, "2024-09", 100, "2024-10", 100)

    def test_quarter_grain_crosses_the_year(self):
        df = pd.DataFrame({"period": ["2024-Q3"] * 10 + ["2024-Q4"] * 100 + ["2025Q1"] * 50})
        res = validate_dataframe(df, _trend_contract("quarter", max_drop_percentage=50))
        drop = _clause(res.clause_results, DROP)
        assert drop.status == ClauseStatus.PASS
        assert drop.observed == _trend(50.0, "2024-Q4", 100, "2025-Q1", 50)

    def test_quarter_grain_reads_dates_and_detects_a_missing_quarter(self):
        df = pd.DataFrame({"period": pd.to_datetime(["2024-01-15"] * 10 + ["2024-07-03"] * 10)})
        res = validate_dataframe(df, _trend_contract("quarter", max_drop_percentage=10))
        drop = _clause(res.clause_results, DROP)
        assert drop.status == ClauseStatus.FAIL
        assert "2024-Q2 has no rows" in drop.message

    def test_day_grain_compares_with_the_previous_day(self):
        df = pd.DataFrame({"period": ["2024-02-28"] * 10 + ["2024-02-29"] * 10 + ["2024-03-01"] * 5})
        res = validate_dataframe(df, _trend_contract("day", max_drop_percentage=50))
        drop = _clause(res.clause_results, DROP)
        assert drop.status == ClauseStatus.PASS
        assert drop.observed == _trend(50.0, "2024-02-29", 10, "2024-03-01", 5)

    def test_day_grain_missing_day_is_not_bridged(self):
        df = pd.DataFrame({"period": ["2024-02-27"] * 10 + ["2024-02-29"] * 10})
        res = validate_dataframe(df, _trend_contract("day", max_drop_percentage=50))
        drop = _clause(res.clause_results, DROP)
        assert drop.status == ClauseStatus.FAIL
        assert drop.observed == _trend(100.0, "2024-02-28", 0, "2024-02-29", 10, "2024-02-27", 10)

    def test_week_grain(self):
        df = pd.DataFrame({"period": ["2024-W52"] * 10 + ["2025-W01"] * 10})
        res = validate_dataframe(df, _trend_contract("week", max_drop_percentage=0))
        drop = _clause(res.clause_results, DROP)
        assert drop.status == ClauseStatus.PASS
        assert drop.observed == _trend(0.0, "2024-12-23", 10, "2024-12-30", 10)


# ── volume trend: gaps and missing history ─────────────────────────────────

class TestTrendGaps:
    def test_missing_previous_month_fails_both_limits(self):
        res = validate_dataframe(
            _periods(p2024_04=100, p2024_06=100), _trend_contract(max_drop_percentage=10, max_spike_percentage=10),
        )
        drop = _clause(res.clause_results, DROP)
        spike = _clause(res.clause_results, SPIKE)
        assert drop.status == ClauseStatus.FAIL
        assert drop.observed == _trend(100.0, "2024-05", 0, "2024-06", 100, "2024-04", 100)
        assert "2024-05 has no rows" in drop.message and "never bridges a gap" in drop.message
        assert spike.status == ClauseStatus.FAIL
        assert spike.observed == _trend(math.inf, "2024-05", 0, "2024-06", 100, "2024-04", 100)
        assert spike.to_dict()["observed"]["percentage"] == "Infinity"

    def test_gap_passes_a_drop_limit_of_100_percent(self):
        res = validate_dataframe(_periods(p2024_04=100, p2024_06=100), _trend_contract(max_drop_percentage=100))
        assert _clause(res.clause_results, DROP).status == ClauseStatus.PASS

    def test_single_period_without_history_is_skipped(self):
        res = validate_dataframe(
            _periods(p2024_06=100), _trend_contract(max_drop_percentage=10, max_spike_percentage=10),
        )
        for clause_type in (DROP, SPIKE):
            clause = _clause(res.clause_results, clause_type)
            assert clause.status == ClauseStatus.SKIPPED
            assert "no rows in 2024-05 or any earlier month to compare 2024-06 with" in clause.message

    def test_skipped_counts_with_fail_on_skipped(self):
        res = validate_dataframe(_periods(p2024_06=1), _trend_contract(max_drop_percentage=10), fail_on_skipped=True)
        assert res.overall_status.value == "BREACH"

    def test_no_period_values_is_skipped(self):
        df = pd.DataFrame({"period": pd.Series([None, None], dtype=object)})
        res = validate_dataframe(df, _trend_contract(max_drop_percentage=10))
        assert _clause(res.clause_results, DROP).status == ClauseStatus.SKIPPED

    def test_no_periods_section_is_skipped_with_a_fix(self):
        res = validate_dataframe(_periods(p2024_06=1), _contract(volume={"max_spike_percentage": 10}))
        clause = _clause(res.clause_results, SPIKE)
        assert clause.status == ClauseStatus.SKIPPED
        assert "add periods.column" in clause.message

    def test_missing_period_column_is_an_error(self):
        res = validate_dataframe(pd.DataFrame({"x": [1]}), _trend_contract(max_drop_percentage=10))
        clause = _clause(res.clause_results, DROP)
        assert clause.status == ClauseStatus.ERROR
        assert "'period'" in clause.message

    def test_unreadable_period_is_an_error(self):
        df = pd.DataFrame({"period": ["2024-05", "2024-13"]})
        res = validate_dataframe(df, _trend_contract(max_drop_percentage=10))
        clause = _clause(res.clause_results, DROP)
        assert clause.status == ClauseStatus.ERROR
        assert "'2024-13'" in clause.message


# ── volume trend: the batch and the scope ──────────────────────────────────

class TestTrendBatch:
    def test_scope_full_uses_the_batch_period_not_the_latest_data(self):
        df = _periods(p2024_04=100, p2024_05=10, p2024_06=10)
        res = validate_dataframe(df, _trend_contract(max_drop_percentage=10), periods="2024-05")
        drop = _clause(res.clause_results, DROP)
        assert drop.status == ClauseStatus.FAIL
        assert drop.observed == _trend(90.0, "2024-04", 100, "2024-05", 10)

    def test_scope_filtered_one_period_batch_compares_with_previous_period_in_full_data(self):
        df = _periods(p2024_05=100, p2024_06=10)
        contract = _trend_contract(scope="filtered", max_drop_percentage=10, min_rows=11)
        res = validate_dataframe(df, contract, periods="2024-06")
        drop = _clause(res.clause_results, DROP)
        assert drop.status == ClauseStatus.FAIL
        assert drop.observed == _trend(90.0, "2024-05", 100, "2024-06", 10)
        # min_rows still counts only the batch.
        assert _clause(res.clause_results, "volume.min_rows").observed == {"rows": 10}

    def test_scope_filtered_without_earlier_data_is_skipped(self):
        res = validate_dataframe(
            _periods(p2024_06=10), _trend_contract(scope="filtered", max_drop_percentage=10), periods="2024-06",
        )
        assert _clause(res.clause_results, DROP).status == ClauseStatus.SKIPPED

    def test_range_batch_checks_its_last_period(self):
        df = _periods(p2024_01=100, p2024_02=100, p2024_03=50, p2024_04=1)
        res = validate_dataframe(df, _trend_contract(max_drop_percentage=10), periods="2024-01..2024-03")
        assert _clause(res.clause_results, DROP).observed == _trend(50.0, "2024-02", 100, "2024-03", 50)

    def test_batch_period_without_rows_is_a_full_drop(self):
        res = validate_dataframe(
            _periods(p2024_05=100), _trend_contract(max_drop_percentage=10), periods="2024-06",
        )
        drop = _clause(res.clause_results, DROP)
        assert drop.status == ClauseStatus.FAIL
        assert drop.observed == _trend(100.0, "2024-05", 100, "2024-06", 0)

    def test_batch_at_quarter_grain(self):
        df = pd.DataFrame({"period": ["2024-Q1"] * 100 + ["2024-Q2"] * 100 + ["2024-Q3"] * 1})
        res = validate_dataframe(df, _trend_contract("quarter", max_drop_percentage=0), periods="2024-Q2")
        assert _clause(res.clause_results, DROP).status == ClauseStatus.PASS

    def test_direct_call_without_engine_arguments(self):
        df = _periods(p2024_9=100, p2024_10=10)
        res = VolumeValidator().validate(df, _trend_contract(max_drop_percentage=10), None)
        assert _clause(res, DROP).status == ClauseStatus.FAIL
