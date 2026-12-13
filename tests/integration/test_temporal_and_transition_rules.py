"""Integration tests: temporal rules, transition rules, period handling and the
optional rule fields of business rules, on small hand-built frames.

Every test builds a few facilities by hand and asserts the exact violating keys.
Semantics follow design.md section 12 (S2, S4, S8-S11, S15, S16).
"""
from __future__ import annotations

import datetime as dt
from typing import Any, ClassVar

import pandas as pd
import pytest

from akad import engine
from akad.models.contract import DataContract

# â”€â”€â”€ Helpers â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


def contract(with_periods: bool = True, **sections: Any) -> DataContract:
    raw: dict[str, Any] = {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "book", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "unused"},
        "datasets": {name: {"format": "parquet", "location": "unused"} for name in ("gl", "movement", "restructuring")},
        **sections,
    }
    if with_periods:
        raw["periods"] = {
            "column": "period",
            "keys": {"snapshot": ["facility_id"], "movement": ["stage", "line"], "gl": ["account"]},
        }
    return DataContract.model_validate(raw)


def months(start: str, n: int) -> list[str]:
    """n consecutive 'YYYY-MM' strings from *start*."""
    return [str(p) for p in pd.period_range(start, periods=n, freq="M")]


def flags(n: int, first: int, last: int) -> list[bool]:
    """n booleans, True for the 1-based positions first..last."""
    return [first <= i <= last for i in range(1, n + 1)]


def _column(values: Any, n: int) -> Any:
    if not isinstance(values, list):
        return [values] * n
    if any(v is None for v in values) and all(v is None or isinstance(v, bool) for v in values):
        return pd.array(values, dtype="boolean")
    if any(v is None for v in values) and all(v is None or isinstance(v, int) for v in values):
        return pd.array(values, dtype="Int64")
    return values


def rows(fid: str, ms: list[str], **columns: Any) -> pd.DataFrame:
    """One facility's rows: scalars are repeated, lists give one value per month."""
    data: dict[str, Any] = {"facility_id": [fid] * len(ms), "period": ms}
    data.update({name: _column(values, len(ms)) for name, values in columns.items()})
    return pd.DataFrame(data)


def frame(*parts: pd.DataFrame) -> pd.DataFrame:
    return pd.concat(parts, ignore_index=True)


def live() -> dict[str, Any]:
    return {"outstanding_balance": 100.0, "status": "active"}


def run(df: pd.DataFrame, c: DataContract, **kwargs: Any) -> Any:
    return engine.validate_dataframe(df, c, **kwargs)


def clause(result: Any, target: str) -> Any:
    return next(c for c in result.clause_results if c.clause_target == target)


def keys(fid: str, *periods: str) -> list[dict[str, str]]:
    return [{"facility_id": fid, "period": p} for p in periods]


CONTINUITY = {
    "name": "RI-38", "kind": "continuity", "dataset": "snapshot",
    "when_previous": "outstanding_balance > 0 and status == 'active'",
}


def continuity_clause(df: pd.DataFrame, rule: dict[str, Any] | None = None, **kwargs: Any) -> Any:
    rule = rule or CONTINUITY
    return clause(run(df, contract(temporal_rules=[rule]), **kwargs), rule["name"])


def max_run_clause(df: pd.DataFrame, limit: int = 6, **kwargs: Any) -> Any:
    rule = {"name": "RI-45", "kind": "max_run", "dataset": "snapshot", "cond": "moratorium_flag", "max": limit}
    return clause(run(df, contract(temporal_rules=[rule]), **kwargs), "RI-45")


def moratorium(fid: str, flag_values: list[Any], first: str = "2024-01") -> pd.DataFrame:
    return rows(fid, months(first, len(flag_values)), moratorium_flag=flag_values)


RI42 = {
    "name": "RI-42", "dataset": "snapshot", "state": "impaired_flag", "from": True, "to": False,
    "when": "rr_flag", "requires_run": {"cond": "period_paid_in_full and on_revised_terms", "min": 6},
}


def cure(fid: str, cure_month: int, paid: set[int], n: int = 13, rr: Any = True) -> pd.DataFrame:
    """Impaired up to month cure_month-1, not impaired from cure_month on.
    "Paid in full" holds in the 1-based months listed in *paid*; revised terms always."""
    return rows(
        fid, months("2024-01", n),
        impaired_flag=flags(n, 1, cure_month - 1),
        rr_flag=rr,
        period_paid_in_full=[i in paid for i in range(1, n + 1)],
        on_revised_terms=True,
    )


def transition_clause(df: pd.DataFrame, rule: dict[str, Any], **kwargs: Any) -> Any:
    datasets = kwargs.pop("datasets", None)
    result = run(df, contract(transition_rules=[rule]), datasets=datasets, **kwargs)
    return clause(result, rule["name"])


# â”€â”€â”€ Temporal: continuity â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


class TestContinuity:
    def test_missing_month_is_reported_for_the_missing_month(self) -> None:
        # F1 is live in March and has no April row; the key carries April.
        df = frame(rows("F1", months("2024-01", 3), **live()), rows("F2", months("2024-01", 6), **live()))
        c = continuity_clause(df)
        assert c.status.value == "FAIL"
        assert c.clause_type == "temporal_rule"
        assert c.violating_keys == keys("F1", "2024-04")

    def test_derecognised_facility_without_later_rows_is_not_reported(self) -> None:
        # F1's last row is 'derecognised' (balance 0) and nothing follows: no violation.
        f1 = rows("F1", months("2024-01", 3), outstanding_balance=[100.0, 100.0, 0.0],
                  status=["active", "active", "derecognised"])
        c = continuity_clause(frame(f1, rows("F2", months("2024-01", 6), **live())))
        assert c.status.value == "PASS"
        assert c.violating_keys == []

    def test_live_in_last_month_is_not_reported_for_month_after_batch(self) -> None:
        # Both facilities are live in the last month of the batch; month 7 is outside it.
        df = frame(rows("F1", months("2024-01", 6), **live()), rows("F2", months("2024-01", 6), **live()))
        assert continuity_clause(df).violating_keys == []

    def test_two_month_gap_is_reported_once_for_first_missing_month(self) -> None:
        # Live in Feb, rows missing for Mar and Apr, back in May: only March is reported.
        f1 = rows("F1", ["2024-01", "2024-02", "2024-05", "2024-06"], **live())
        c = continuity_clause(f1)
        assert c.status.value == "FAIL"
        assert c.violating_keys == keys("F1", "2024-03")

    def test_without_when_previous_any_previous_row_requires_a_row(self) -> None:
        # A derecognised row at March needs a row in April when there is no when_previous.
        f1 = rows("F1", months("2024-01", 3), outstanding_balance=[100.0, 100.0, 0.0],
                  status=["active", "active", "derecognised"])
        df = frame(f1, rows("F2", months("2024-01", 5), **live()))
        rule = {"name": "RI-38", "kind": "continuity", "dataset": "snapshot"}
        assert continuity_clause(df, rule).violating_keys == keys("F1", "2024-04")

    def test_blind_spot_facility_absent_from_whole_batch_is_not_reported(self) -> None:
        # F1 exists in no month of the batch, so nothing can show that it vanished (S11).
        c = continuity_clause(rows("F2", months("2024-01", 6), **live()))
        assert c.status.value == "PASS"


# â”€â”€â”€ Temporal: compare_previous â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

RI39 = {
    "name": "RI-39", "kind": "compare_previous", "dataset": "movement", "key": ["stage"],
    "current": {"where": "line == 'opening'"}, "previous": {"where": "line == 'closing'"},
    "expect": "cur.amount == prev.amount",
}


def movement(entries: list[tuple[str, int, str, float]]) -> pd.DataFrame:
    return pd.DataFrame(entries, columns=["period", "stage", "line", "amount"])


def stub_snapshot(ms: list[str]) -> pd.DataFrame:
    return rows("F1", ms, **live())


def mov_clause(mov: pd.DataFrame, rule: dict[str, Any] | None = None, snap_months: list[str] | None = None) -> Any:
    rule = rule or RI39
    snap = stub_snapshot(snap_months or sorted(mov["period"].unique()))
    result = run(snap, contract(temporal_rules=[rule]), datasets={"movement": mov})
    return clause(result, rule["name"])


class TestComparePrevious:
    def test_opening_must_equal_previous_closing(self) -> None:
        # Stage 1 opens March at 135 but closed February at 130; stage 2 is consistent.
        mov = movement([
            ("2024-01", 1, "opening", 100.0), ("2024-01", 1, "closing", 120.0),
            ("2024-02", 1, "opening", 120.0), ("2024-02", 1, "closing", 130.0),
            ("2024-03", 1, "opening", 135.0), ("2024-03", 1, "closing", 140.0),
            ("2024-01", 2, "opening", 10.0), ("2024-01", 2, "closing", 20.0),
            ("2024-02", 2, "opening", 20.0), ("2024-02", 2, "closing", 30.0),
            ("2024-03", 2, "opening", 30.0), ("2024-03", 2, "closing", 40.0),
        ])
        c = mov_clause(mov)
        assert c.status.value == "FAIL"
        assert c.clause_type == "temporal_rule"
        assert c.violating_keys == [{"stage": 1, "period": "2024-03"}]

    def test_missing_previous_month_is_not_checked_and_not_bridged(self) -> None:
        # Stage 1 has no February. Its March opening (999) differs from January's closing (100),
        # which a row-order lag would report; the keyed join finds no February row and skips March.
        mov = movement([
            ("2024-01", 1, "opening", 90.0), ("2024-01", 1, "closing", 100.0),
            ("2024-03", 1, "opening", 999.0), ("2024-03", 1, "closing", 5.0),
            ("2024-01", 2, "opening", 1.0), ("2024-01", 2, "closing", 2.0),
            ("2024-02", 2, "opening", 2.0), ("2024-02", 2, "closing", 3.0),
            ("2024-03", 2, "opening", 3.0), ("2024-03", 2, "closing", 4.0),
        ])
        c = mov_clause(mov)
        assert c.status.value == "PASS"
        assert c.violating_keys == []

    def test_first_month_of_batch_is_never_reported(self) -> None:
        # January's opening has no previous month; February's opening matches January's closing.
        mov = movement([
            ("2024-01", 1, "opening", 5.0), ("2024-01", 1, "closing", 6.0),
            ("2024-02", 1, "opening", 6.0), ("2024-02", 1, "closing", 7.0),
        ])
        assert mov_clause(mov).violating_keys == []

    def test_more_than_one_previous_row_is_an_error(self) -> None:
        # key [stage] without previous.where matches several lines per stage and month.
        rule = {"name": "RI-39", "kind": "compare_previous", "dataset": "movement", "key": ["stage"],
                "current": {"where": "line == 'opening'"}, "expect": "cur.amount == prev.amount"}
        mov = movement([
            ("2024-01", 1, "opening", 1.0), ("2024-01", 1, "closing", 2.0),
            ("2024-02", 1, "opening", 2.0), ("2024-02", 1, "closing", 3.0),
        ])
        c = mov_clause(mov, rule)
        assert c.status.value == "ERROR"
        assert c.clause_type == "temporal_rule.error"
        assert "more than one previous row" in c.message

    def test_bare_names_refer_to_current_row(self) -> None:
        # dpd may grow by at most the days of the current month (June has 30).
        rule = {"name": "RI-40", "kind": "compare_previous", "dataset": "snapshot",
                "expect": "dpd <= prev.dpd + days_in_period(period)"}
        df = frame(
            rows("F1", ["2024-05", "2024-06"], dpd=[10, 40]),   # 10 + 30 = 40: allowed
            rows("F2", ["2024-05", "2024-06"], dpd=[10, 41]),   # 41 > 40: violation
        )
        c = clause(run(df, contract(temporal_rules=[rule])), "RI-40")
        assert c.status.value == "FAIL"
        assert c.violating_keys == keys("F2", "2024-06")

    def test_null_on_either_side_of_expect_is_a_violation(self) -> None:
        # S4: an assertion that evaluates to NULL is a violation (current NULL, previous NULL).
        rule = {"name": "RI-40", "kind": "compare_previous", "dataset": "snapshot",
                "expect": "dpd <= prev.dpd + 31"}
        df = frame(
            rows("F1", ["2024-05", "2024-06"], dpd=[10, None]),
            rows("F2", ["2024-05", "2024-06"], dpd=[None, 10]),
            rows("F3", ["2024-05", "2024-06"], dpd=[10, 12]),
        )
        c = clause(run(df, contract(temporal_rules=[rule])), "RI-40")
        assert c.violating_keys == keys("F1", "2024-06") + keys("F2", "2024-06")

    def test_default_key_is_entity_key_of_periods(self) -> None:
        # Without `key`, snapshot rows are matched on facility_id (periods.keys).
        rule = {"name": "RI-40", "kind": "compare_previous", "dataset": "snapshot",
                "expect": "balance <= prev.balance"}
        df = frame(
            rows("F1", ["2024-01", "2024-02"], balance=[5.0, 6.0]),
            rows("F2", ["2024-01", "2024-02"], balance=[5.0, 4.0]),
        )
        c = clause(run(df, contract(temporal_rules=[rule])), "RI-40")
        assert c.violating_keys == keys("F1", "2024-02")

    def test_immutability_via_compare_previous(self) -> None:
        # RI-46 style: poci_flag must equal last month's value.
        rule = {"name": "RI-46", "kind": "compare_previous", "dataset": "snapshot",
                "expect": "cur.poci_flag == prev.poci_flag"}
        df = frame(
            rows("F1", months("2024-01", 3), poci_flag=[False, False, True]),
            rows("F2", months("2024-01", 3), poci_flag=True),
        )
        c = clause(run(df, contract(temporal_rules=[rule])), "RI-46")
        assert c.violating_keys == keys("F1", "2024-03")


# â”€â”€â”€ Temporal: max_run â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


class TestMaxRun:
    def test_six_months_pass_seven_report_only_the_seventh(self) -> None:
        # Limit 6: a run of 6 is fine, a run of 7 reports month 7 only.
        assert max_run_clause(moratorium("F1", [True] * 6)).status.value == "PASS"
        c = max_run_clause(moratorium("F1", [True] * 7))
        assert c.status.value == "FAIL"
        assert c.violating_keys == keys("F1", "2024-07")

    def test_nine_months_report_months_seven_eight_and_nine(self) -> None:
        # Every month beyond the limit is reported.
        c = max_run_clause(moratorium("F1", [True] * 9))
        assert c.violating_keys == keys("F1", "2024-07", "2024-08", "2024-09")

    def test_a_false_month_breaks_the_run(self) -> None:
        # 4 true, 1 false, 4 true: no run reaches 7.
        assert max_run_clause(moratorium("F1", [True] * 4 + [False] + [True] * 4)).violating_keys == []

    def test_a_missing_month_breaks_the_run(self) -> None:
        # True in months 1-4 and 6-9, no row for month 5: two runs of 4.
        ms = months("2024-01", 4) + months("2024-06", 4)
        df = rows("F1", ms, moratorium_flag=True)
        assert max_run_clause(df).violating_keys == []

    def test_a_null_condition_breaks_the_run(self) -> None:
        # 4 true, NULL, 4 true: NULL is not true, so the runs are 4 and 4.
        c = max_run_clause(moratorium("F1", [True] * 4 + [None] + [True] * 4))
        assert c.status.value == "PASS"

    def test_runs_are_counted_per_entity(self) -> None:
        # Two facilities with 4 true months each are not one run of 8.
        df = frame(moratorium("F1", [True] * 4), moratorium("F2", [True] * 4))
        assert max_run_clause(df).violating_keys == []

    def test_a_duplicated_month_counts_once(self) -> None:
        # Six true months with month 3 present twice: still a run of 6, not 7, and not two short runs.
        six = moratorium("F1", [True] * 6)
        assert max_run_clause(frame(six, six.iloc[[2]])).status.value == "PASS"
        # Seven months with a duplicate: only month 7 is reported, once.
        seven = moratorium("F1", [True] * 7)
        c = max_run_clause(frame(seven, seven.iloc[[2]]))
        assert c.violating_keys == keys("F1", "2024-07")


# â”€â”€â”€ Transition rules: requires_run â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


class TestTransitionRuns:
    def test_ri42_run_of_four_is_reported_at_the_cure_month(self) -> None:
        # Impaired through month 8, cured in month 9; the run ending at month 9 is 4 (months 6-9).
        c = transition_clause(cure("F1", 9, {6, 7, 8, 9}), RI42)
        assert c.status.value == "FAIL"
        assert c.clause_type == "transition_rule"
        assert c.violating_keys == keys("F1", "2024-09")

    def test_ri42_run_of_six_passes(self) -> None:
        # Months 4 to 9 all "paid in full on revised terms": run of 6 ending at the cure month.
        c = transition_clause(cure("F1", 9, {4, 5, 6, 7, 8, 9}), RI42)
        assert c.status.value == "PASS"
        assert c.violating_keys == []

    def test_ri42_run_of_exactly_five_is_reported(self) -> None:
        # One month short of the minimum.
        c = transition_clause(cure("F1", 9, {5, 6, 7, 8, 9}), RI42)
        assert c.violating_keys == keys("F1", "2024-09")

    def test_run_must_end_at_the_cure_month(self) -> None:
        # Six good months that end one month before the cure leave a run of 0 at the cure month.
        c = transition_clause(cure("F1", 9, {2, 3, 4, 5, 6, 7, 8}), RI42)
        assert c.violating_keys == keys("F1", "2024-09")

    def test_months_before_min_are_not_evaluable(self) -> None:
        # S10, min 6: month 3 is not evaluable even with no good run at all.
        df = frame(
            cure("F1", 3, set()),                       # cure in month 3: not evaluable
            cure("F2", 6, {1, 2, 3, 4, 5, 6}),          # cure in month 6, full run: passes
            cure("F3", 6, {1, 2, 4, 5, 6}),             # cure in month 6, run broken at 3 (run = 3): reported
        )
        c = transition_clause(df, RI42)
        assert c.violating_keys == keys("F3", "2024-06")

    def test_min_twelve_makes_only_months_twelve_and_thirteen_evaluable(self) -> None:
        # RI-44 style, 13-month batch: cures in month 11 are skipped, 12 and 13 are checked.
        rule = {**RI42, "name": "RI-44", "requires_run": {"cond": "period_paid_in_full", "min": 12}}
        df = frame(cure("F1", 11, set()), cure("F2", 12, set()), cure("F3", 13, set()),
                   cure("F4", 13, set(range(2, 14))))
        c = transition_clause(df, rule)
        assert c.violating_keys == keys("F2", "2024-12") + keys("F3", "2025-01")


class TestTransitionGuards:
    def _control(self) -> pd.DataFrame:
        # A facility that violates, so that the tests show the rule was running.
        return cure("F0", 9, {9})

    def test_when_guard_false_or_null_is_not_checked(self) -> None:
        # The same bad cure with rr_flag false or NULL is not selected (S4: NULL guard is false).
        df = frame(self._control(), cure("F1", 9, {9}, rr=False), cure("F2", 9, {9}, rr=[None] * 13))
        c = transition_clause(df, RI42)
        assert c.violating_keys == keys("F0", "2024-09")

    def test_other_direction_is_not_checked(self) -> None:
        # false -> true in month 9 is not a cure.
        flipped = rows("F1", months("2024-01", 13), impaired_flag=flags(13, 9, 13), rr_flag=True,
                       period_paid_in_full=False, on_revised_terms=True)
        c = transition_clause(frame(self._control(), flipped), RI42)
        assert c.violating_keys == keys("F0", "2024-09")

    def test_no_previous_row_is_not_checked(self) -> None:
        # F1 has no row for month 8, so its month-9 "cure" has no previous state to compare to (S8).
        gap = cure("F1", 9, {9})
        gap = gap[gap["period"] != "2024-08"]
        c = transition_clause(frame(self._control(), gap), RI42)
        assert c.violating_keys == keys("F0", "2024-09")

    def test_when_exists_forbid_flags_cure_in_month_with_restructuring_event(self) -> None:
        # RI-41: an impaired facility becomes unimpaired in the month of its restructuring event.
        ri41 = {
            "name": "RI-41", "dataset": "snapshot", "state": "impaired_flag", "from": True, "to": False,
            "when_exists": {"dataset": "restructuring", "on": ["facility_id"],
                            "match_where": "period_of(right.event_date) == left.period"},
            "forbid": True,
        }
        ms = months("2024-01", 6)
        df = frame(
            rows("F1", ms, impaired_flag=flags(6, 1, 4)),    # cured in May, event in May: reported
            rows("F2", ms, impaired_flag=flags(6, 1, 4)),    # cured in May, event in July: fine
            rows("F3", ms, impaired_flag=True),              # never cured, event in May: fine
            rows("F4", ms, impaired_flag=flags(6, 1, 4)),    # cured in May, no event at all: fine
        )
        events = pd.DataFrame({
            "facility_id": ["F1", "F2", "F3"],
            "event_date": pd.to_datetime(["2024-05-10", "2024-07-10", "2024-05-10"]),
        })
        c = transition_clause(df, ri41, datasets={"restructuring": events})
        assert c.status.value == "FAIL"
        assert c.violating_keys == keys("F1", "2024-05")

    def test_requires_applies_even_when_run_is_long_or_month_not_evaluable(self) -> None:
        # RI-43: lifting ccris_rr_flag needs "not impaired_flag" on the later row plus a 6-month run.
        ri43 = {
            "name": "RI-43", "dataset": "snapshot", "state": "ccris_rr_flag", "from": True, "to": False,
            "requires": "not impaired_flag", "requires_run": {"cond": "period_paid_in_full", "min": 6},
        }
        ms = months("2024-01", 13)
        paid_long = [i >= 4 for i in range(1, 14)]
        df = frame(
            # A: lifted month 9, still impaired, long run: reported (requires fails)
            rows("A", ms, ccris_rr_flag=flags(13, 1, 8), impaired_flag=True, period_paid_in_full=paid_long),
            # B: lifted month 3 (not evaluable for the run), still impaired: reported
            rows("B", ms, ccris_rr_flag=flags(13, 1, 2), impaired_flag=True, period_paid_in_full=False),
            # C: lifted month 9, not impaired, long run: passes
            rows("C", ms, ccris_rr_flag=flags(13, 1, 8), impaired_flag=False, period_paid_in_full=paid_long),
        )
        c = transition_clause(df, ri43)
        assert c.violating_keys == keys("A", "2024-09") + keys("B", "2024-03")

    def test_effective_from_applies_to_months_ending_on_or_after_it(self) -> None:
        # RI-44 style: effective 2024-12-05. A lift in November is ignored; December and later apply.
        rule = {
            "name": "RI-44", "dataset": "snapshot", "state": "ccris_rr_flag", "from": True, "to": False,
            "forbid": True, "effective_from": dt.date(2024, 12, 5),
        }
        ms = months("2024-01", 13)
        df = frame(
            rows("F1", ms, ccris_rr_flag=flags(13, 1, 10)),   # lifted 2024-11: ignored
            rows("F2", ms, ccris_rr_flag=flags(13, 1, 11)),   # lifted 2024-12: reported
        )
        c = transition_clause(df, rule)
        assert c.violating_keys == keys("F2", "2024-12")

    def test_soft_rule_skips_rows_with_override_on_current_row(self) -> None:
        # Override true on the later row skips it; false and NULL are still checked.
        rule = {
            "name": "RI-90", "dataset": "snapshot", "state": "impaired_flag", "from": True, "to": False,
            "forbid": True, "severity": "soft", "override_column": "manual_override",
        }
        ms = months("2024-01", 4)
        impaired = flags(4, 1, 2)
        df = frame(
            rows("F1", ms, impaired_flag=impaired, manual_override=[False, False, True, False]),
            rows("F2", ms, impaired_flag=impaired, manual_override=False),
            rows("F3", ms, impaired_flag=impaired, manual_override=[False, False, None, False]),
        )
        c = transition_clause(df, rule)
        assert c.violating_keys == keys("F2", "2024-03") + keys("F3", "2024-03")


class TestAllowedTransitions:
    LABELS: ClassVar[dict[str, list[str]]] = {
        "F1": ["S1", "S1", "S3", "S3"],   # S1 -> S3
        "F2": ["S1", "S2", "S2", "S2"],   # S1 -> S2
        "F3": ["S1", "S1", "S1", "S1"],   # no change
        "F4": ["S2", "S1", "S1", "S1"],   # S2 -> S1
    }

    def _df(self) -> pd.DataFrame:
        return frame(*(rows(fid, months("2024-01", 4), stage_label=v) for fid, v in self.LABELS.items()))

    def test_only_listed_changes_are_allowed(self) -> None:
        # S1->S3 is not listed and is reported; S1->S2 and S2->S1 are allowed; no change is fine.
        rule = {"name": "T-1", "dataset": "snapshot", "state": "stage_label",
                "allowed_transitions": [["S1", "S2"], ["S2", "S3"], ["S2", "S1"]]}
        c = transition_clause(self._df(), rule)
        assert c.status.value == "FAIL"
        assert c.violating_keys == keys("F1", "2024-03")

    def test_empty_list_makes_the_column_immutable(self) -> None:
        # Any change is reported; unchanged F3 is not.
        rule = {"name": "T-2", "dataset": "snapshot", "state": "stage_label", "allowed_transitions": []}
        c = transition_clause(self._df(), rule)
        assert c.violating_keys == keys("F1", "2024-03") + keys("F2", "2024-02") + keys("F4", "2024-02")


# â”€â”€â”€ Period handling â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


def period_variants(ms: list[str]) -> dict[str, Any]:
    stamps = pd.to_datetime(ms, format="%Y-%m")
    return {
        "string": ms,
        "month_end": list(stamps + pd.offsets.MonthEnd(0)),
        "integer": [int(m.replace("-", "")) for m in ms],
        "date_15th": [dt.date(int(m[:4]), int(m[5:]), 15) for m in ms],
    }


class TestPeriods:
    @pytest.mark.parametrize("fmt", ["string", "month_end", "integer", "date_15th"])
    def test_period_formats_give_identical_violating_keys(self, fmt: str) -> None:
        # Continuity gap (F1, April) and forbidden cure (F3, April) are found for every period format.
        full = months("2024-01", 6)
        def in_format(part: pd.DataFrame) -> pd.DataFrame:
            converted = period_variants(list(part["period"]))[fmt]
            return part.assign(period=pd.Series(converted, index=part.index))

        df = frame(
            in_format(rows("F1", full[:3] + full[4:], **live())),
            in_format(rows("F2", full, **live())),
            in_format(rows("F3", full, impaired_flag=flags(6, 1, 3), **live())),
        )
        forbid = {"name": "T-3", "dataset": "snapshot", "state": "impaired_flag", "from": True, "to": False,
                  "forbid": True}
        result = run(df, contract(temporal_rules=[CONTINUITY], transition_rules=[forbid]))
        assert clause(result, "RI-38").violating_keys == keys("F1", "2024-04")
        assert clause(result, "T-3").violating_keys == keys("F3", "2024-04")

    def test_periods_argument_restricts_the_batch_for_continuity(self) -> None:
        # Gaps in 2024-02 and 2024-09 lie outside 2024-03..2024-08 and are not reported.
        ms = ["2024-01", *months("2024-03", 6), "2024-10"]
        df = rows("F1", ms, **live())
        assert continuity_clause(df).violating_keys == keys("F1", "2024-02", "2024-09")
        assert continuity_clause(df, periods="2024-03..2024-08").violating_keys == []

    def test_evaluable_months_are_counted_from_the_start_of_the_batch(self) -> None:
        # min 6 with batch 2024-03..2024-08: only August is evaluable (first + 5 months).
        df = frame(cure("F1", 7, {7}, n=10), cure("F2", 8, {8}, n=10))
        assert transition_clause(df, RI42).violating_keys == keys("F1", "2024-07") + keys("F2", "2024-08")
        c = transition_clause(df, RI42, periods="2024-03..2024-08")
        assert c.violating_keys == keys("F2", "2024-08")

    def test_unparseable_period_values_give_error_not_pass(self) -> None:
        # "last month" is not a month: every period-based rule must ERROR.
        df = rows("F1", ["2024-01", "last month"], moratorium_flag=True, impaired_flag=True, rr_flag=True,
                  period_paid_in_full=True, on_revised_terms=True, **live())
        forbid = {"name": "T-3", "dataset": "snapshot", "state": "impaired_flag", "from": True, "to": False,
                  "forbid": True}
        runrule = {"name": "RI-45", "kind": "max_run", "dataset": "snapshot", "cond": "moratorium_flag", "max": 6}
        result = run(df, contract(temporal_rules=[CONTINUITY, runrule], transition_rules=[forbid]))
        for name in ("RI-38", "RI-45", "T-3"):
            assert clause(result, name).status.value == "ERROR"

    def test_transition_rule_on_dataset_without_period_column_is_an_error(self) -> None:
        # No period column in the data: the rule cannot find months.
        df = pd.DataFrame({"facility_id": ["F1"], "impaired_flag": [True]})
        rule = {"name": "T-3", "dataset": "snapshot", "state": "impaired_flag", "from": True, "to": False,
                "forbid": True}
        c = clause(run(df, contract(transition_rules=[rule])), "T-3")
        assert c.status.value == "ERROR"
        assert "period column" in c.message

    def test_missing_entity_key_for_dataset_is_an_error(self) -> None:
        # periods.keys declares no key for snapshot.
        c = contract(
            transition_rules=[{"name": "T-3", "dataset": "snapshot", "state": "impaired_flag",
                               "from": True, "to": False, "forbid": True}],
        )
        c.periods.keys.pop("snapshot")
        result = run(rows("F1", months("2024-01", 3), impaired_flag=True), c)
        r = clause(result, "T-3")
        assert r.status.value == "ERROR"
        assert "periods.keys" in r.message

    def test_unknown_state_column_is_an_error(self) -> None:
        # The state column does not exist in the data.
        rule = {"name": "T-3", "dataset": "snapshot", "state": "no_such_column", "from": True, "to": False,
                "forbid": True}
        c = transition_clause(rows("F1", months("2024-01", 3), impaired_flag=True), rule)
        assert c.status.value == "ERROR"
        assert "no_such_column" in c.message

    def test_temporal_rule_without_periods_section_is_an_error(self) -> None:
        # No `periods` in the contract: temporal rules cannot know the period column.
        c = clause(run(rows("F1", months("2024-01", 3), **live()),
                       contract(with_periods=False, temporal_rules=[CONTINUITY])), "RI-38")
        assert c.status.value == "ERROR"
        assert "periods" in c.message


# â”€â”€â”€ Business rules with the optional fields â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

RI11 = {
    "name": "RI-11", "expression": "not (dpd > 30) or stage >= 2",
    "severity": "soft", "override_column": "sicr_override_flag",
}


def business_clause(df: pd.DataFrame, rule: dict[str, Any], **kwargs: Any) -> Any:
    result = run(df, contract(business_rules=[rule], **kwargs))
    return clause(result, rule["name"])


class TestBusinessRuleFields:
    def test_soft_rule_override_skips_row_and_null_counts_as_false(self) -> None:
        # dpd 45 in stage 1 breaks RI-11; override true exempts it, NULL does not.
        def one(override: Any) -> pd.DataFrame:
            return pd.DataFrame({"facility_id": ["F1"], "dpd": [45], "stage": [1],
                                 "sicr_override_flag": pd.array([override], dtype="boolean")})

        assert business_clause(one(False), RI11).status.value == "FAIL"
        assert business_clause(one(True), RI11).status.value == "PASS"
        assert business_clause(one(None), RI11).status.value == "FAIL"

    def test_source_appears_in_clause_and_rule_without_source_has_none(self) -> None:
        # A rule with source carries rule_id and source; one without has neither.
        source = {"doc": "bnm2022financialreporting", "ref": "BNM/RH/PD 032-13",
                  "clause": "FR22-S10.6(a)", "status": "VERIFIED"}
        df = pd.DataFrame({"facility_id": ["F1"], "dpd": [10], "impaired_flag": [False]})
        result = run(df, contract(business_rules=[
            {"name": "RI-05", "expression": "not (dpd > 90) or impaired_flag", "source": source},
            {"name": "BR-PLAIN", "expression": "dpd >= 0"},
        ]))
        with_source, plain = clause(result, "RI-05"), clause(result, "BR-PLAIN")
        assert with_source.rule_id == "RI-05"
        assert with_source.source == [source]
        assert plain.rule_id is None
        assert plain.source is None

    def test_effective_from_skips_rows_of_earlier_months(self) -> None:
        # Effective from 2024-02-15: January ends before it and is skipped; March is checked.
        rule = {"name": "BR-1", "expression": "dpd <= 30", "effective_from": dt.date(2024, 2, 15)}
        early = pd.DataFrame({"facility_id": ["F1", "F2"], "period": ["2024-01", "2024-01"], "dpd": [50, 10]})
        assert business_clause(early, rule).status.value == "PASS"
        late = pd.DataFrame({"facility_id": ["F1", "F2"], "period": ["2024-01", "2024-03"], "dpd": [50, 50]})
        c = business_clause(late, rule)
        assert c.status.value == "FAIL"
        assert c.observed == {"violating_rows": 1}

    def test_effective_from_without_periods_section_is_an_error(self) -> None:
        # effective_from needs the period column; the contract declares none.
        rule = {"name": "BR-1", "expression": "dpd <= 30", "effective_from": dt.date(2024, 2, 15)}
        df = pd.DataFrame({"facility_id": ["F1"], "period": ["2024-03"], "dpd": [10]})
        c = business_clause(df, rule, with_periods=False)
        assert c.status.value == "ERROR"
        assert c.clause_type == "business_rule.error"
