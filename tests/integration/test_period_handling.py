"""Period handling across the engine and the SQL rules (issue #45).

1. Rows with a NULL period are kept for the row-level checks.
2. Integer periods with a NULL are read as months; unreadable values are ERROR.
3. Each dataset has its own batch bounds.
4. periods.grain (day, week, month, quarter, year) is honoured.
5. Datasets other than the primary keep their history; the primary keeps the
   period before the batch for temporal and transition rules.
"""
from __future__ import annotations

from typing import Any, ClassVar

import pandas as pd
import pytest

from akad import engine
from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ValidationResult

pytest.importorskip("duckdb")


def contract(grain: str = "month", **sections: Any) -> DataContract:
    raw: dict[str, Any] = {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "unused"},
        "datasets": {n: {"format": "parquet", "location": "unused"} for n in ("gl", "restructuring")},
        "periods": {"column": "period", "grain": grain, "keys": {"snapshot": ["fid"], "gl": ["account"]}},
        **sections,
    }
    return DataContract.model_validate(raw)


def clause(result: ValidationResult, target: str) -> ClauseResult:
    found = [c for c in result.clause_results if c.clause_target == target]
    assert found, f"no clause for {target}: {[c.clause_target for c in result.clause_results]}"
    return found[0]


def statuses(result: ValidationResult) -> dict[str, str]:
    return {f"{c.clause_type}:{c.clause_target}": c.status.value for c in result.clause_results}


CONTINUITY = {"name": "cont", "kind": "continuity", "when_previous": "bal > 0"}
COMPARE = {"name": "cmp", "kind": "compare_previous", "expect": "cur.bal == prev.bal"}


# ─── 1. NULL periods ──────────────────────────────────────────────────────────


class TestNullPeriods:
    DATA = pd.DataFrame({
        "fid": ["a", "b", "c"],
        "period": ["2024-06", "2024-06", None],
        "bal": [1.0, 2.0, -999.0],
        "seg": ["retail", "sme", "BOGUS"],
    })
    SECTIONS: ClassVar[dict[str, Any]] = {
        "schema": {"columns": [
            {"name": "period", "type": "string", "nullable": False},
            {"name": "seg", "type": "string", "allowed_values": ["retail", "sme"]},
        ]},
        "quality": [{"column": "bal", "min_value": 0}],
        "business_rules": [{"name": "br", "expression": "bal >= 0"}],
        "row_rules": [{"name": "rr", "expect": "bal >= 0"}],
    }

    def test_row_level_checks_see_null_period_rows_with_periods(self):
        c = contract(**self.SECTIONS)
        with_batch = engine.validate_dataframe(self.DATA, c, periods="2024-06")
        without = engine.validate_dataframe(self.DATA, c)
        assert with_batch.overall_status.value == "BREACH"
        assert statuses(with_batch) == statuses(without)
        assert with_batch.row_count == 3
        failed = {k for k, v in statuses(with_batch).items() if v == "FAIL"}
        assert failed == {
            "schema.column_nullable:period", "schema.allowed_values:seg", "quality.min_value:bal",
            "business_rule:br", "row_rule:rr",
        }
        assert clause(with_batch, "rr").violating_keys == [{"fid": "c", "period": None}]

    def test_rules_that_step_through_periods_say_how_many_rows_they_skipped(self):
        df = pd.DataFrame({"fid": ["a", "a", "c"], "period": ["2024-05", "2024-06", None], "bal": [1, 1, 3]})
        result = engine.validate_dataframe(df, contract(temporal_rules=[CONTINUITY, COMPARE]))
        for name in ("cont", "cmp"):
            c = clause(result, name)
            assert c.status.value == "PASS"
            assert "1 row(s) of 'snapshot' have no month" in c.message

    def test_no_note_without_null_periods(self):
        df = pd.DataFrame({"fid": ["a", "a"], "period": ["2024-05", "2024-06"], "bal": [1, 1]})
        assert clause(engine.validate_dataframe(df, contract(temporal_rules=[CONTINUITY])), "cont").message == ""

    def test_null_period_rows_still_count_in_aggregates(self):
        # A NULL period is its own group, with or without --periods.
        df = pd.DataFrame({"fid": ["a", "a", "a"], "period": ["2024-06", None, None], "bal": [1, 1, 1]})
        rule = {"name": "u", "unique": ["fid", "period"]}
        for periods in (None, "2024-06"):
            c = clause(engine.validate_dataframe(df, contract(aggregate_rules=[rule]), periods=periods), "u")
            assert c.violating_keys == [{"fid": "a", "period": None}]


# ─── 2. Integer and unreadable periods ────────────────────────────────────────


class TestIntegerAndUnreadablePeriods:
    def test_integer_periods_with_a_null_are_months(self):
        df = pd.DataFrame({"fid": ["a", "a", "b"], "period": [202405, 202406, None], "bal": [1, 2, 3]})
        assert df["period"].dtype == "float64"
        result = engine.validate_dataframe(df, contract(temporal_rules=[COMPARE]))
        assert clause(result, "cmp").violating_keys == [{"fid": "a", "period": "2024-06"}]
        june = engine.validate_dataframe(df, contract(row_rules=[{"name": "r", "expect": "bal > 0"}]),
                                         periods="2024-06")
        assert june.row_count == 2  # June and the row without a period

    def test_unreadable_period_is_an_error_clause_naming_column_and_value(self):
        df = pd.DataFrame({"fid": ["a", "a"], "period": ["2024-06", "2024-13"], "bal": [1, -1]})
        result = engine.validate_dataframe(
            df, contract(row_rules=[{"name": "r", "expect": "bal > 0"}], temporal_rules=[CONTINUITY]),
            periods="2024-06",
        )
        error = clause(result, "period")
        assert error.clause_type == "periods"
        assert error.status.value == "ERROR"
        assert "column 'period'" in error.message and "'2024-13'" in error.message
        assert clause(result, "cont").status.value == "ERROR"
        # The row with the unreadable period is still checked by row-level rules.
        assert clause(result, "r").violating_keys == [{"fid": "a", "period": None}]
        assert result.overall_status.value == "BREACH"

    def test_unreadable_period_in_another_dataset(self):
        gl = pd.DataFrame({"account": ["A", "A"], "period": ["2024-05", "bogus"], "amount": [1, 2]})
        rule = {"name": "glc", "kind": "continuity", "dataset": "gl", "when_previous": "amount > 0"}
        snap = pd.DataFrame({"fid": ["a"], "period": ["2024-05"], "bal": [1]})
        result = engine.validate_dataframe(snap, contract(temporal_rules=[rule]), datasets={"gl": gl})
        error = clause(result, "gl.period")
        assert error.status.value == "ERROR" and "'bogus'" in error.message
        assert clause(result, "glc").status.value == "ERROR"

    def test_unreadable_periods_bound(self):
        df = pd.DataFrame({"fid": ["a"], "period": ["2024-06"], "bal": [1]})
        result = engine.validate_dataframe(df, contract(), periods="2024-13")
        assert result.overall_status.value == "ERROR"
        assert "cannot read '2024-13' as a month" in (result.error_message or "")


# ─── 3. Batch bounds per dataset ──────────────────────────────────────────────

SNAP = pd.DataFrame({
    "fid": ["F1", "F1", "F2", "F2"],
    "period": ["2024-01", "2024-02", "2024-01", "2024-02"],
    "bal": [100.0, 90.0, 50.0, 40.0],
    "impaired": [True, False, True, True],
    "paid": [True, True, True, True],
})


class TestBatchBoundsPerDataset:
    def test_a_later_month_in_another_dataset_does_not_extend_continuity(self):
        gl = pd.DataFrame({"account": ["A"] * 3, "period": ["2024-01", "2024-02", "2024-03"], "amount": [1, 2, 3]})
        result = engine.validate_dataframe(SNAP, contract(temporal_rules=[CONTINUITY]), datasets={"gl": gl})
        assert clause(result, "cont").violating_keys == []

    def test_an_earlier_month_in_another_dataset_does_not_make_requires_run_evaluable(self):
        # F1 cures in February after 2 paid months; min 3 cannot be verified from a January start.
        gl = pd.DataFrame({"account": ["A"] * 3, "period": ["2023-11", "2023-12", "2024-01"], "amount": [1, 2, 3]})
        rule = {"name": "cure", "dataset": "snapshot", "state": "impaired", "from": True, "to": False,
                "requires_run": {"cond": "paid", "min": 3}}
        for datasets in ({"gl": gl.iloc[:0]}, {"gl": gl}):
            result = engine.validate_dataframe(SNAP, contract(transition_rules=[rule]), datasets=datasets)
            assert clause(result, "cure").violating_keys == []


# ─── 4. Grains ────────────────────────────────────────────────────────────────


class TestGrain:
    DAILY = pd.DataFrame({"fid": ["A"] * 3, "period": ["2024-06-01", "2024-06-02", "2024-06-03"], "x": [1, 2, 3]})

    def test_daily_rows_are_not_merged_into_months(self):
        c = contract("day", aggregate_rules=[{"name": "one_a_day", "unique": ["fid", "period"]}],
                     temporal_rules=[{"name": "cont", "kind": "continuity", "when_previous": "x > 0"}])
        result = engine.validate_dataframe(self.DAILY, c)
        assert result.overall_status.value == "COMPLIANT"
        one_day = engine.validate_dataframe(self.DAILY, c, periods="2024-06-02")
        assert one_day.row_count == 1

    def test_a_month_at_day_grain_selects_every_day_of_it(self):
        result = engine.validate_dataframe(self.DAILY, contract("day"), periods="2024-06")
        assert result.row_count == 3

    @pytest.mark.parametrize(("grain", "periods", "missing", "over_run"), [
        ("day",     ["2024-06-01", "2024-06-02", "2024-06-04"], "2024-06-03", "2024-06-02"),
        ("week",    ["2024-06-03", "2024-06-12", "2024-06-24"], "2024-06-17", "2024-06-10"),
        ("month",   ["2024-04", "2024-05", "2024-07"],          "2024-06",    "2024-05"),
        ("quarter", ["2024-Q1", "2024-04-15", "2024-Q4"],       "2024-Q3",    "2024-Q2"),
        ("year",    [2022, 2023, 2025],                          "2024",       "2023"),
    ])
    def test_previous_period_and_runs_follow_the_grain(self, grain, periods, missing, over_run):
        df = pd.DataFrame({"fid": ["A"] * 3, "period": periods, "x": [1, 2, 3]})
        c = contract(grain, temporal_rules=[
            {"name": "cont", "kind": "continuity", "when_previous": "x > 0"},
            {"name": "run", "kind": "max_run", "cond": "x > 0", "max": 1},
        ])
        result = engine.validate_dataframe(df, c)
        assert clause(result, "cont").violating_keys == [{"fid": "A", "period": missing}]
        assert clause(result, "run").violating_keys == [{"fid": "A", "period": over_run}]
        assert grain in clause(result, "run").expected["assertion"]

    def test_transition_at_week_grain(self):
        df = pd.DataFrame({"fid": ["A", "A"], "period": ["2024-06-05", "2024-06-12"], "impaired": [True, False]})
        rule = {"name": "t", "dataset": "snapshot", "state": "impaired", "from": True, "to": False, "forbid": True}
        result = engine.validate_dataframe(df, contract("week", transition_rules=[rule]))
        assert clause(result, "t").violating_keys == [{"fid": "A", "period": "2024-06-10"}]

    def test_period_functions_follow_the_grain(self):
        df = pd.DataFrame({"fid": ["A"], "period": ["2024-05-15"], "event": pd.to_datetime(["2024-06-20"])})
        rule = {"name": "same_quarter", "expect": "period_of(event) == period and period_end(event) == period_end(period)"}
        assert clause(engine.validate_dataframe(df, contract("quarter", row_rules=[rule])), "same_quarter").status.value == "PASS"
        assert clause(engine.validate_dataframe(df, contract("month", row_rules=[rule])), "same_quarter").status.value == "FAIL"

    def test_effective_dates_follow_the_grain(self):
        # In force from 2024-03-15: the quarter 2024-Q1 ends after that date, so the rule applies to it.
        df = pd.DataFrame({"fid": ["A"], "period": ["2024-01-10"], "x": [-1]})
        rule = {"name": "pos", "expect": "x > 0", "effective_from": "2024-03-15"}
        br = {"name": "bpos", "expression": "x > 0", "effective_from": "2024-03-15"}
        quarterly = engine.validate_dataframe(df, contract("quarter", row_rules=[rule], business_rules=[br]))
        assert clause(quarterly, "pos").status.value == "FAIL"
        assert clause(quarterly, "bpos").status.value == "FAIL"
        monthly = engine.validate_dataframe(df, contract("month", row_rules=[rule], business_rules=[br]))
        assert clause(monthly, "pos").status.value == "PASS"
        assert clause(monthly, "bpos").status.value == "PASS"

    def test_quarter_grain_is_accepted_by_the_contract(self):
        assert contract("quarter").periods.grain == "quarter"


# ─── 5. History and look-back ─────────────────────────────────────────────────


class TestHistoryAndLookBack:
    def test_exists_finds_a_record_from_before_the_batch(self):
        snap = pd.DataFrame({"fid": ["F1"], "period": ["2024-06"], "rr_flag": [True]})
        events = pd.DataFrame({"fid": ["F1"], "period": ["2023-03"], "event_date": pd.to_datetime(["2023-03-10"])})
        rule = {"name": "RI-33", "kind": "exists", "left": {"dataset": "snapshot", "where": "rr_flag"},
                "right": {"dataset": "restructuring"}, "on": ["fid"],
                "match_where": "right.event_date <= period_end(left.period)"}
        for periods in (None, "2024-06"):
            result = engine.validate_dataframe(snap, contract(reconciliation_rules=[rule]),
                                               datasets={"restructuring": events}, periods=periods)
            assert clause(result, "RI-33").status.value == "PASS"

    def test_lookup_reads_the_whole_other_dataset(self):
        snap = pd.DataFrame({"fid": ["F1"], "account": ["G"], "period": ["2024-06"]})
        gl = pd.DataFrame({"account": ["G", "G"], "period": ["2024-05", "2024-06"], "amount": [1, 2]})
        rule = {"name": "lk", "kind": "lookup", "left": {"dataset": "snapshot"},
                "lookups": [{"name": "g", "dataset": "gl", "on": ["account"], "measures": {"n": {"count": "*"}}}],
                "expect": "g.n == 2"}
        result = engine.validate_dataframe(snap, contract(reconciliation_rules=[rule]), datasets={"gl": gl},
                                           periods="2024-06")
        assert clause(result, "lk").status.value == "PASS"

    def test_totals_compare_only_the_batch(self):
        snap = pd.DataFrame({"fid": ["A"], "period": ["2024-06"], "bal": [10.0]})
        gl = pd.DataFrame({"account": ["G", "G"], "period": ["2024-05", "2024-06"], "amount": [99.0, 10.0]})
        rule = {"name": "eq", "kind": "equal", "by": ["period"],
                "left": {"dataset": "snapshot", "measure": {"sum": "bal"}},
                "right": {"dataset": "gl", "measure": {"sum": "amount"}}}
        result = engine.validate_dataframe(snap, contract(reconciliation_rules=[rule]), datasets={"gl": gl},
                                           periods="2024-06")
        assert clause(result, "eq").status.value == "PASS"

    def test_temporal_rules_look_back_one_period_before_the_batch(self):
        # A is live in May and missing in June; B's balance changes from May to June.
        df = pd.DataFrame({"fid": ["A", "B", "B"], "period": ["2024-05", "2024-05", "2024-06"], "bal": [1, 1, 5]})
        result = engine.validate_dataframe(df, contract(temporal_rules=[CONTINUITY, COMPARE]), periods="2024-06")
        assert clause(result, "cont").violating_keys == [{"fid": "A", "period": "2024-06"}]
        assert clause(result, "cmp").violating_keys == [{"fid": "B", "period": "2024-06"}]
        assert result.row_count == 1  # the row-level checks see June only
        may = engine.validate_dataframe(df, contract(temporal_rules=[CONTINUITY, COMPARE]), periods="2024-05")
        assert may.overall_status.value == "COMPLIANT"

    def test_transition_into_the_first_batch_month_is_checked(self):
        df = pd.DataFrame({"fid": ["F1", "F1"], "period": ["2024-05", "2024-06"], "impaired": [True, False]})
        rule = {"name": "t", "dataset": "snapshot", "state": "impaired", "from": True, "to": False, "forbid": True}
        result = engine.validate_dataframe(df, contract(transition_rules=[rule]), periods="2024-06")
        assert clause(result, "t").violating_keys == [{"fid": "F1", "period": "2024-06"}]

    def test_runs_are_still_counted_inside_the_batch(self):
        df = pd.DataFrame({"fid": ["A"] * 3, "period": ["2024-04", "2024-05", "2024-06"], "flag": [True] * 3})
        rule = {"name": "run", "kind": "max_run", "cond": "flag", "max": 1}
        result = engine.validate_dataframe(df, contract(temporal_rules=[rule]), periods="2024-05..2024-06")
        assert clause(result, "run").violating_keys == [{"fid": "A", "period": "2024-06"}]
