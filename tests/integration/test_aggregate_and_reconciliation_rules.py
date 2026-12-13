"""Integration tests for aggregate and reconciliation rules.

Every frame is a few hand-built rows. The semantics under test are the ones of
design.md section 12 (S2, S4, S5, S6, S7, S12, S15, S16).
"""
from __future__ import annotations

import decimal
from pathlib import Path
from typing import Any, ClassVar

import pandas as pd
import pytest

from akad import engine
from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ValidationResult

ALIASES = ("gl", "movement", "restructuring", "repayment", "facility")


def contract(**sections: Any) -> DataContract:
    raw: dict[str, Any] = {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "book", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "unused"},
        "datasets": {name: {"format": "parquet", "location": "unused"} for name in ALIASES},
        "periods": {
            "column": "period",
            "keys": {"snapshot": ["facility_id"], "movement": ["stage", "line"], "gl": ["account"]},
        },
        **sections,
    }
    return DataContract.model_validate(raw)


def run(snapshot: pd.DataFrame, datasets: dict[str, pd.DataFrame] | None = None, **kwargs: Any) -> ValidationResult:
    """Validate; the contract sections are passed as keyword arguments named `sections`."""
    sections = kwargs.pop("sections")
    return engine.validate_dataframe(snapshot, contract(**sections), datasets=datasets, **kwargs)


def clause(result: ValidationResult, target: str) -> ClauseResult:
    return next(c for c in result.clause_results if c.clause_target == target)


def frame(columns: list[str], rows: list[tuple]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=columns)


def dates(values: list[str | None]) -> pd.Series:
    return pd.to_datetime(pd.Series(values))


def gl(rows: list[tuple]) -> pd.DataFrame:
    return frame(["period", "account", "amount"], rows)


def agg(rule: dict, gl_rows: list[tuple], name: str = "R", **kwargs: Any) -> ClauseResult:
    result = run(
        frame(["facility_id", "period"], [("F1", "2024-01")]), {"gl": gl(gl_rows)},
        sections={"aggregate_rules": [{"name": name, "dataset": "gl", **rule}]}, **kwargs,
    )
    return clause(result, name)


def rec(rule: dict, snapshot: pd.DataFrame, datasets: dict[str, pd.DataFrame], name: str = "R", **kwargs: Any
        ) -> ClauseResult:
    result = run(snapshot, datasets, sections={"reconciliation_rules": [{"name": name, **rule}]}, **kwargs)
    return clause(result, name)


RI_27 = {
    "group_by": ["period"],
    "measures": {
        "ecl12": {"sum": "amount", "where": "account in ('ECL_S1', 'ECL_S2')"},
        "rr": {"sum": "amount", "where": "account == 'REG_RESERVE'"},
        "base": {"sum": "amount", "where": "account == 'FLOOR_BASE'"},
        "ecl3": {"sum": "amount", "where": "account == 'ECL_S3'"},
    },
    "expect": "ecl12 + rr >= 0.01 * (base - ecl3)",
    "effective_from": "2023-01-01",
}


class TestAggregateMeasures:
    def test_ledger_floor_reports_only_the_month_below_the_floor(self):
        # RI-27: 40 + 20 = 60 < 0.01 * (10000 - 500) = 95 in January; February has 100 >= 95.
        rows = [
            ("2024-01", "ECL_S1", 25), ("2024-01", "ECL_S2", 15), ("2024-01", "REG_RESERVE", 20),
            ("2024-01", "FLOOR_BASE", 10000), ("2024-01", "ECL_S3", 500),
            ("2024-02", "ECL_S1", 25), ("2024-02", "ECL_S2", 15), ("2024-02", "REG_RESERVE", 60),
            ("2024-02", "FLOOR_BASE", 10000), ("2024-02", "ECL_S3", 500),
        ]
        c = agg(RI_27, rows, name="RI-27")
        assert c.status.value == "FAIL"
        assert c.violating_keys == [{"period": "2024-01"}]
        assert c.rule_id == "RI-27"
        assert c.clause_type == "aggregate_rule"

    def test_ledger_floor_passes_when_every_month_meets_it(self):
        # Both months have 100 >= 95.
        rows = [
            (p, a, v) for p in ("2024-01", "2024-02")
            for a, v in (("ECL_S1", 25), ("ECL_S2", 15), ("REG_RESERVE", 60), ("FLOOR_BASE", 10000), ("ECL_S3", 500))
        ]
        c = agg(RI_27, rows, name="RI-27")
        assert c.status.value == "PASS"
        assert c.violating_keys == []

    def test_sum_over_no_rows_is_zero_and_the_rule_is_still_evaluated(self):
        # S5: January has no ECL_S3 row; ecl3 counts as 0, so 10 >= 0.01 * 1000 holds. NULL would violate.
        rows = [("2024-01", "ECL_S1", 5), ("2024-01", "ECL_S2", 5), ("2024-01", "FLOOR_BASE", 1000)]
        assert agg(RI_27, rows, name="RI-27").status.value == "PASS"

    def test_empty_sum_is_evaluated_not_skipped(self):
        # S5: a month whose ECL_S3 sum is 0 still fails when 10 < 0.01 * 2000 = 20.
        rows = [("2024-01", "ECL_S1", 5), ("2024-01", "ECL_S2", 5), ("2024-01", "FLOOR_BASE", 2000)]
        c = agg(RI_27, rows, name="RI-27")
        assert c.violating_keys == [{"period": "2024-01"}]

    def test_max_over_no_rows_is_null_and_violates(self):
        # S4/S5: max over no rows is NULL, an assertion on NULL is a violation; every group is reported.
        rows = [("2024-01", "A", 1), ("2024-02", "A", 2)]
        rule = {"group_by": ["period"], "measures": {"m": {"max": "amount", "where": "account == 'NOPE'"}},
                "expect": "m <= 10"}
        c = agg(rule, rows)
        assert c.status.value == "FAIL"
        assert c.violating_keys == [{"period": "2024-01"}, {"period": "2024-02"}]

    def test_min_over_no_rows_is_null_and_violates(self):
        # S4/S5: the same for min.
        rule = {"group_by": ["period"], "measures": {"m": {"min": "amount", "where": "account == 'NOPE'"}},
                "expect": "m >= 0"}
        assert agg(rule, [("2024-01", "A", 1)]).violating_keys == [{"period": "2024-01"}]

    def test_isnull_in_the_assertion_accepts_an_empty_max(self):
        # S4: authors who mean "NULL is fine" write isnull(x) or ...
        rows = [("2024-01", "A", 1), ("2024-02", "A", 2)]
        rule = {"group_by": ["period"], "measures": {"m": {"max": "amount", "where": "account == 'NOPE'"}},
                "expect": "isnull(m) or m <= 10"}
        assert agg(rule, rows).status.value == "PASS"

    def test_count_star_and_count_column_with_filter(self):
        # count: "*" counts rows, count: col with where counts the selected ones; February breaks "<".
        snapshot = frame(["facility_id", "period", "impaired"], [
            ("F1", "2024-01", True), ("F2", "2024-01", False), ("F3", "2024-01", False),
            ("F4", "2024-02", True), ("F5", "2024-02", True),
        ])
        rule = {"name": "R", "dataset": "snapshot", "group_by": ["period"],
                "measures": {"n_all": {"count": "*"}, "n_impaired": {"count": "facility_id", "where": "impaired"}}}
        ok = run(snapshot, sections={"aggregate_rules": [{**rule, "expect": "n_impaired <= n_all"}]})
        assert clause(ok, "R").status.value == "PASS"
        strict = run(snapshot, sections={"aggregate_rules": [{**rule, "expect": "n_impaired < n_all"}]})
        assert clause(strict, "R").violating_keys == [{"period": "2024-02"}]

    def test_no_group_by_is_one_global_group(self):
        # A rule without group_by checks the whole dataset once and reports one key.
        rows = [("2024-01", "A", -5), ("2024-02", "A", -7)]
        rule = {"measures": {"tot": {"sum": "amount"}}, "expect": "tot >= 0"}
        c = agg(rule, rows)
        assert c.status.value == "FAIL"
        assert c.violating_keys == [{"violated": True}]
        assert agg({**rule, "expect": "tot <= 0"}, rows).status.value == "PASS"

    def test_null_guard_is_false(self):
        # S4: rows whose account is NULL are not selected by where: "account == 'X'".
        rows = [("2024-01", "X", 1), ("2024-01", None, 1), ("2024-01", None, 1)]
        rule = {"group_by": ["period"], "measures": {"n": {"count": "*", "where": "account == 'X'"}},
                "expect": "n == 1"}
        assert agg(rule, rows).status.value == "PASS"

    def test_null_guard_is_false_also_under_negation(self):
        # S4: NOT (NULL == 'X') is still NULL, so the NULL-account rows are not selected by "not (...)" either.
        rows = [("2024-01", "X", 1), ("2024-01", "Y", 1), ("2024-01", None, 1)]
        rule = {"group_by": ["period"], "measures": {"n": {"count": "*", "where": "not (account == 'X')"}},
                "expect": "n == 1"}
        assert agg(rule, rows).status.value == "PASS"


class TestTolerance:
    two_sums: ClassVar = {
        "group_by": ["period"],
        "measures": {"a": {"sum": "amount", "where": "account == 'A'"},
                     "b": {"sum": "amount", "where": "account == 'B'"}},
        "expect": "a == b",
    }

    def rows(self, a: list[float], b: float) -> list[tuple]:
        return [("2024-01", "A", v) for v in a] + [("2024-01", "B", b)]

    def test_round_two_makes_float_noise_equal(self):
        # 0.1 + 0.2 is 0.30000000000000004 in floating point: unequal without rounding, equal with round: 2.
        rows = self.rows([0.1, 0.2], 0.3)
        assert agg(self.two_sums, rows).status.value == "FAIL"
        assert agg({**self.two_sums, "tolerance": {"round": 2}}, rows).status.value == "PASS"

    def test_sub_cent_difference_without_tolerance_fails(self):
        # 100.004 vs 100.00 differ by 0.004: a violation when no tolerance is given.
        assert agg(self.two_sums, self.rows([100.004], 100.0)).status.value == "FAIL"

    def test_sub_cent_difference_is_absorbed_by_round_two(self):
        # 100.004 rounds to 100.00.
        rule = {**self.two_sums, "tolerance": {"round": 2}}
        assert agg(rule, self.rows([100.004], 100.0)).status.value == "PASS"

    def test_difference_that_rounds_to_a_cent_still_fails(self):
        # 100.006 rounds to 100.01, which is not 100.00.
        rule = {**self.two_sums, "tolerance": {"round": 2}}
        assert agg(rule, self.rows([100.006], 100.0)).violating_keys == [{"period": "2024-01"}]

    def test_abs_tolerance_accepts_up_to_the_limit_and_rejects_beyond(self):
        # abs: 0.01 accepts a difference of 0.01 and rejects 0.02.
        rule = {**self.two_sums, "tolerance": {"abs": 0.01}}
        assert agg(rule, self.rows([0.01], 0.0)).status.value == "PASS"
        assert agg(rule, self.rows([0.02], 0.0)).status.value == "FAIL"


class TestEffectiveDates:
    rule: ClassVar = {"group_by": ["period"], "measures": {"tot": {"sum": "amount"}}, "expect": "tot >= 0"}
    rows: ClassVar = [("2024-02", "A", -5), ("2024-03", "A", -5)]

    def test_effective_from_ignores_earlier_months(self):
        # S15: effective_from 2024-03-01 is after the last day of February, so only March is checked.
        c = agg({**self.rule, "effective_from": "2024-03-01"}, self.rows)
        assert c.violating_keys == [{"period": "2024-03"}]

    def test_effective_from_in_the_middle_of_a_month_includes_that_month(self):
        # S15: effective_from <= last day of t, so a rule starting on 2024-02-29 applies to February.
        c = agg({**self.rule, "effective_from": "2024-02-29"}, self.rows)
        assert c.violating_keys == [{"period": "2024-02"}, {"period": "2024-03"}]

    def test_effective_to_in_the_middle_of_a_month_includes_that_month(self):
        # S15: effective_to 2024-02-15 >= first day of February, so February is checked and March is not.
        c = agg({**self.rule, "effective_to": "2024-02-15"}, self.rows)
        assert c.violating_keys == [{"period": "2024-02"}]


class TestErrors:
    good: ClassVar = {"name": "G", "dataset": "gl", "group_by": ["period"], "measures": {"t": {"sum": "amount"}},
            "expect": "t >= 0"}
    bad: ClassVar = [
        {"name": "E1", "dataset": "nope", "group_by": ["period"], "measures": {"t": {"sum": "amount"}},
         "expect": "t >= 0"},
        {"name": "E2", "dataset": "gl", "group_by": ["period"], "measures": {"t": {"sum": "no_such_column"}},
         "expect": "t >= 0"},
        {"name": "E3", "dataset": "gl", "group_by": ["period"], "measures": {"t": {"sum": "amount"}},
         "expect": "zzz >= 0"},
    ]

    def test_unresolvable_rules_give_error_and_do_not_stop_the_good_rule(self):
        # S16: unknown dataset, column or name is ERROR (never PASS); the good rule still passes; overall ERROR.
        snapshot = frame(["facility_id", "period"], [("F1", "2024-01")])
        result = run(snapshot, {"gl": gl([("2024-01", "A", 1)])}, sections={"aggregate_rules": [self.good, *self.bad]})
        for name in ("E1", "E2", "E3"):
            c = clause(result, name)
            assert c.status.value == "ERROR"
            assert c.clause_type == "aggregate_rule.error"
        assert "nope" in clause(result, "E1").message
        assert clause(result, "G").status.value == "PASS"
        assert result.overall_status.value == "ERROR"

    def test_a_failing_rule_next_to_errors_reports_normally_and_makes_a_breach(self):
        # The failing rule is reported with its key; overall is BREACH, not ERROR.
        snapshot = frame(["facility_id", "period"], [("F1", "2024-01")])
        failing = {**self.good, "name": "F"}
        result = run(snapshot, {"gl": gl([("2024-01", "A", -1)])}, sections={"aggregate_rules": [failing, *self.bad]})
        assert clause(result, "F").violating_keys == [{"period": "2024-01"}]
        assert clause(result, "E1").status.value == "ERROR"
        assert result.overall_status.value == "BREACH"


class TestUnique:
    rule: ClassVar = {"name": "RI-24", "dataset": "snapshot", "unique": ["facility_id", "period"]}

    def test_duplicate_pair_is_reported_once_with_both_key_columns(self):
        # RI-24: (F1, 2024-01) occurs twice and is reported once, with both columns.
        snapshot = frame(["facility_id", "period"], [
            ("F1", "2024-01"), ("F1", "2024-01"), ("F1", "2024-02"), ("F2", "2024-01"),
        ])
        c = clause(run(snapshot, sections={"aggregate_rules": [self.rule]}), "RI-24")
        assert c.status.value == "FAIL"
        assert c.violating_keys == [{"facility_id": "F1", "period": "2024-01"}]

    def test_triplicate_is_still_one_key(self):
        # A key occurring three times is one violating key, not two.
        snapshot = frame(["facility_id", "period"], [("F1", "2024-01")] * 3 + [("F2", "2024-01")])
        c = clause(run(snapshot, sections={"aggregate_rules": [self.rule]}), "RI-24")
        assert len(c.violating_keys) == 1

    def test_no_duplicates_passes(self):
        # Same facility in different months and different facilities in the same month are unique pairs.
        snapshot = frame(["facility_id", "period"], [("F1", "2024-01"), ("F1", "2024-02"), ("F2", "2024-01")])
        assert clause(run(snapshot, sections={"aggregate_rules": [self.rule]}), "RI-24").status.value == "PASS"


# ─── Reconciliation ──────────────────────────────────────────────────────────

RI_28 = {
    "kind": "equal",
    "left": {"dataset": "snapshot", "measure": {"sum": "outstanding_balance"}},
    "right": {"dataset": "gl", "where": "account == 'GROSS_FINANCING'", "measure": {"sum": "amount"}},
    "by": ["period"],
    "tolerance": {"abs": 0.0, "round": 2},
}


def book() -> tuple[pd.DataFrame, pd.DataFrame]:
    snapshot = frame(["facility_id", "period", "outstanding_balance"], [
        ("F1", "2024-01", 100.0), ("F2", "2024-01", 200.0),
        ("F1", "2024-02", 150.0), ("F2", "2024-02", 250.0),
    ])
    ledger = gl([
        ("2024-01", "GROSS_FINANCING", 300.0), ("2024-01", "ECL_S1", 999.0),
        ("2024-02", "GROSS_FINANCING", 400.0), ("2024-02", "ECL_S1", 999.0),
    ])
    return snapshot, ledger


class TestEqual:
    def test_balances_summing_to_the_ledger_pass(self):
        # RI-28: per period, the snapshot balances equal the GROSS_FINANCING amount (other accounts ignored).
        snapshot, ledger = book()
        c = rec(RI_28, snapshot, {"gl": ledger}, name="RI-28")
        assert c.status.value == "PASS"
        assert c.clause_type == "reconciliation_rule"

    def test_one_lowered_balance_reports_its_period(self):
        # RI-28: F2's February balance is 240 instead of 250, so February is reported.
        snapshot, ledger = book()
        snapshot.loc[3, "outstanding_balance"] = 240.0
        c = rec(RI_28, snapshot, {"gl": ledger}, name="RI-28")
        assert c.status.value == "FAIL"
        assert c.violating_keys == [{"period": "2024-02"}]

    def test_period_in_ledger_with_zero_and_absent_from_snapshot_passes(self):
        # S6: the missing snapshot side counts as 0, and the ledger amount is 0.00.
        snapshot, ledger = book()
        ledger = pd.concat([ledger, gl([("2024-03", "GROSS_FINANCING", 0.0)])], ignore_index=True)
        assert rec(RI_28, snapshot, {"gl": ledger}).status.value == "PASS"

    def test_missing_violation_makes_the_one_sided_period_fail(self):
        # S6: with missing: violation the same one-sided period is reported.
        snapshot, ledger = book()
        ledger = pd.concat([ledger, gl([("2024-03", "GROSS_FINANCING", 0.0)])], ignore_index=True)
        c = rec({**RI_28, "missing": "violation"}, snapshot, {"gl": ledger})
        assert c.violating_keys == [{"period": "2024-03"}]

    def test_period_in_snapshot_without_ledger_row_fails(self):
        # S6: snapshot sum 50 against a missing ledger side (0).
        snapshot = frame(["facility_id", "period", "outstanding_balance"], [("F1", "2024-01", 100.0),
                                                                            ("F1", "2024-02", 50.0)])
        ledger = gl([("2024-01", "GROSS_FINANCING", 100.0)])
        assert rec(RI_28, snapshot, {"gl": ledger}).violating_keys == [{"period": "2024-02"}]

    def test_truncated_extract_makes_the_month_fail(self):
        # Dropping F2's February row lowers the snapshot sum to 150 against 400.
        snapshot, ledger = book()
        snapshot = snapshot.drop(index=3)
        assert rec(RI_28, snapshot, {"gl": ledger}).violating_keys == [{"period": "2024-02"}]

    def test_sub_cent_difference_is_not_a_violation_but_a_cent_is(self):
        # S7: 100.004 rounds to 100.00; 100.006 rounds to 100.01.
        snapshot = lambda v: frame(["facility_id", "period", "outstanding_balance"], [("F1", "2024-01", v)])  # noqa: E731
        ledger = gl([("2024-01", "GROSS_FINANCING", 100.0)])
        assert rec(RI_28, snapshot(100.004), {"gl": ledger}).status.value == "PASS"
        assert rec(RI_28, snapshot(100.006), {"gl": ledger}).violating_keys == [{"period": "2024-01"}]

    def test_null_by_keys_match_each_other(self):
        # Rows with a NULL period on both sides reconcile with each other (IS NOT DISTINCT FROM).
        snapshot = frame(["facility_id", "period", "outstanding_balance"], [("F1", "2024-01", 100.0),
                                                                            ("F2", None, 50.0)])
        ledger = gl([("2024-01", "GROSS_FINANCING", 100.0), (None, "GROSS_FINANCING", 50.0)])
        assert rec(RI_28, snapshot, {"gl": ledger}).status.value == "PASS"
        ledger = gl([("2024-01", "GROSS_FINANCING", 100.0), (None, "GROSS_FINANCING", 40.0)])
        assert rec(RI_28, snapshot, {"gl": ledger}).violating_keys == [{"period": None}]

    def test_decimal_money_column_works(self):
        # Money stored as decimal.Decimal objects (object dtype) reconciles like floats.
        d = decimal.Decimal
        snapshot = frame(["facility_id", "period", "outstanding_balance"], [
            ("F1", "2024-01", d("100.10")), ("F2", "2024-01", d("200.20")),
        ])
        ledger = gl([("2024-01", "GROSS_FINANCING", d("300.30"))])
        assert snapshot["outstanding_balance"].dtype == object
        assert rec(RI_28, snapshot, {"gl": ledger}).status.value == "PASS"
        ledger = gl([("2024-01", "GROSS_FINANCING", d("300.40"))])
        assert rec(RI_28, snapshot, {"gl": ledger}).violating_keys == [{"period": "2024-01"}]

    def test_batch_periods_ignore_months_outside_on_both_sides(self):
        # S2: with periods 2024-02..2024-03 the violations in 2023-12 (gl only), 2024-01, 2024-04 and
        # 2024-05 (snapshot only) are ignored, and row_count counts only the snapshot rows of the batch.
        snapshot = frame(["facility_id", "period", "outstanding_balance"], [
            ("F1", "2024-01", 100.0), ("F2", "2024-01", 100.0),
            ("F1", "2024-02", 100.0), ("F2", "2024-02", 100.0),
            ("F1", "2024-03", 100.0), ("F2", "2024-03", 100.0),
            ("F1", "2024-04", 100.0), ("F2", "2024-04", 100.0),
            ("F1", "2024-05", 100.0),
        ])
        ledger = gl([
            ("2023-12", "GROSS_FINANCING", 10.0), ("2024-01", "GROSS_FINANCING", 150.0),
            ("2024-02", "GROSS_FINANCING", 200.0), ("2024-03", "GROSS_FINANCING", 200.0),
            ("2024-04", "GROSS_FINANCING", 50.0),
        ])
        sections = {"reconciliation_rules": [{"name": "R", **RI_28}]}
        everything = run(snapshot, {"gl": ledger}, sections=sections)
        assert clause(everything, "R").violating_keys == [
            {"period": p} for p in ("2023-12", "2024-01", "2024-04", "2024-05")]
        assert everything.row_count == 9
        batch = run(snapshot, {"gl": ledger}, sections=sections, periods="2024-02..2024-03")
        assert clause(batch, "R").status.value == "PASS"
        assert batch.row_count == 4

    def test_batch_still_reports_violations_inside_it(self):
        # S2: a violation in 2024-03 is reported when the batch is 2024-02..2024-03.
        snapshot = frame(["facility_id", "period", "outstanding_balance"], [
            ("F1", "2024-01", 1.0), ("F1", "2024-02", 100.0), ("F1", "2024-03", 100.0), ("F1", "2024-04", 1.0)])
        ledger = gl([("2024-01", "GROSS_FINANCING", 9.0), ("2024-02", "GROSS_FINANCING", 100.0),
                     ("2024-03", "GROSS_FINANCING", 90.0), ("2024-04", "GROSS_FINANCING", 9.0)])
        c = rec(RI_28, snapshot, {"gl": ledger}, periods="2024-02..2024-03")
        assert c.violating_keys == [{"period": "2024-03"}]


RI_29 = {
    "kind": "compare",
    "by": ["period"],
    "sides": {
        "s": {"dataset": "snapshot", "measures": {
            "ecl12": {"sum": "ecl_amount", "where": "stage in (1, 2)"},
            "base": {"sum": "outstanding_balance", "where": "not floor_excluded"},
            "ecl3": {"sum": "ecl_amount", "where": "stage == 3"},
        }},
        "g": {"dataset": "gl", "measures": {"rr": {"sum": "amount", "where": "account == 'REG_RESERVE'"}}},
    },
    "expect": "s.ecl12 + g.rr >= 0.01 * (s.base - s.ecl3)",
}


class TestCompare:
    def test_ledger_reserve_against_snapshot_floor(self):
        # RI-29: ecl12 = 40, base = 10000, ecl3 = 500 -> floor 95. January reserve 60 passes (100), February 20 fails (60).
        cols = ["facility_id", "period", "stage", "ecl_amount", "outstanding_balance", "floor_excluded"]
        one_month = [("F1", 1, 10.0, 5000.0, False), ("F2", 2, 30.0, 5000.0, False), ("F3", 3, 500.0, 0.0, False)]
        snapshot = frame(cols, [(f, p, *rest) for p in ("2024-01", "2024-02") for f, *rest in one_month])
        ledger = gl([("2024-01", "REG_RESERVE", 60.0), ("2024-02", "REG_RESERVE", 20.0)])
        c = rec(RI_29, snapshot, {"gl": ledger}, name="RI-29")
        assert c.status.value == "FAIL"
        assert c.violating_keys == [{"period": "2024-02"}]

    def test_three_sides(self):
        # More than two sides: snapshot, ledger and movement closing balances must agree; February's movement is 290.
        snapshot = frame(["facility_id", "period", "outstanding_balance"], [
            ("F1", "2024-01", 100.0), ("F2", "2024-01", 200.0), ("F1", "2024-02", 100.0), ("F2", "2024-02", 200.0)])
        ledger = gl([("2024-01", "GROSS_FINANCING", 300.0), ("2024-02", "GROSS_FINANCING", 300.0)])
        movement = frame(["period", "stage", "line", "amount"], [
            ("2024-01", 1, "closing", 100.0), ("2024-01", 2, "closing", 200.0), ("2024-01", 1, "opening", 7.0),
            ("2024-02", 1, "closing", 100.0), ("2024-02", 2, "closing", 190.0), ("2024-02", 1, "opening", 7.0),
        ])
        rule = {
            "kind": "compare", "by": ["period"],
            "sides": {
                "s": {"dataset": "snapshot", "measures": {"bal": {"sum": "outstanding_balance"}}},
                "g": {"dataset": "gl", "where": "account == 'GROSS_FINANCING'", "measures": {"amt": {"sum": "amount"}}},
                "m": {"dataset": "movement", "where": "line == 'closing'", "measures": {"amt": {"sum": "amount"}}},
            },
            "expect": "s.bal == g.amt and g.amt == m.amt",
        }
        c = rec(rule, snapshot, {"gl": ledger, "movement": movement})
        assert c.violating_keys == [{"period": "2024-02"}]

    def test_by_period_and_stage_reports_both_columns(self):
        # RI-30 style: movement closing per stage equals snapshot ECL per stage; stage 2 in February is off.
        snapshot = frame(["facility_id", "period", "stage", "ecl_amount"], [
            ("F1", "2024-01", 1, 10.0), ("F2", "2024-01", 2, 30.0),
            ("F1", "2024-02", 1, 10.0), ("F2", "2024-02", 2, 30.0),
        ])
        movement = frame(["period", "stage", "line", "amount"], [
            ("2024-01", 1, "closing", 10.0), ("2024-01", 2, "closing", 30.0), ("2024-01", 2, "opening", 99.0),
            ("2024-02", 1, "closing", 10.0), ("2024-02", 2, "closing", 35.0), ("2024-02", 2, "opening", 99.0),
        ])
        rule = {
            "kind": "compare", "by": ["period", "stage"],
            "sides": {
                "m": {"dataset": "movement", "where": "line == 'closing'", "measures": {"closing": {"sum": "amount"}}},
                "s": {"dataset": "snapshot", "measures": {"ecl": {"sum": "ecl_amount"}}},
            },
            "expect": "m.closing == s.ecl",
        }
        c = rec(rule, snapshot, {"movement": movement}, name="RI-30")
        assert c.violating_keys == [{"period": "2024-02", "stage": 2}]


# ─── exists / not_exists ─────────────────────────────────────────────────────

RI_33 = {
    "kind": "exists",
    "left": {"dataset": "snapshot", "where": "rr_flag"},
    "right": {"dataset": "restructuring"},
    "on": ["facility_id"],
    "match_where": "right.event_date <= period_end(left.period)",
}

RI_34 = {
    "kind": "not_exists",
    "left": {"dataset": "snapshot", "where": "stage >= 2 and not ccris_rr_flag"},
    "right": {"dataset": "restructuring", "where": "not moratorium_only and not akpk_flag"},
    "on": ["facility_id"],
    "match_where": (
        "period_of(right.event_date) == left.period "
        "and not (left.segment == 'retail' and right.retail_rate_increase_rm < 50)"
    ),
}


def flags(values: list[bool | None]) -> pd.Series:
    return pd.array(values, dtype="boolean")


def events(rows: list[tuple]) -> pd.DataFrame:
    out = frame(["event_id", "facility_id", "event_date"], rows)
    out["event_date"] = pd.to_datetime(out["event_date"])
    return out


class TestExists:
    def snapshot(self, rows: list[tuple]) -> pd.DataFrame:
        out = frame(["facility_id", "period", "rr_flag"], rows)
        out["rr_flag"] = flags(out["rr_flag"].tolist())
        return out

    def test_event_on_or_before_period_end_is_required(self):
        # RI-33: F1 event on 30 June passes; F2 event on 1 July fails June but passes July; F3 has no event;
        # F4 (flag false) and F5 (flag NULL) are not checked.
        snapshot = self.snapshot([
            ("F1", "2024-06", True), ("F2", "2024-06", True), ("F2", "2024-07", True),
            ("F3", "2024-06", True), ("F4", "2024-06", False), ("F5", "2024-06", None),
        ])
        restructuring = events([("E1", "F1", "2024-06-30"), ("E2", "F2", "2024-07-01")])
        c = rec(RI_33, snapshot, {"restructuring": restructuring}, name="RI-33")
        assert c.status.value == "FAIL"
        assert c.violating_keys == [
            {"facility_id": "F2", "period": "2024-06"}, {"facility_id": "F3", "period": "2024-06"}]

    def test_right_where_filters_the_candidate_rows(self):
        # right.where: F1 has only a pending event, F2 an approved one; only approved events count.
        snapshot = self.snapshot([("F1", "2024-06", True), ("F2", "2024-06", True)])
        restructuring = events([("E1", "F1", "2024-06-01"), ("E2", "F2", "2024-06-01")])
        restructuring["status"] = ["pending", "approved"]
        rule = {**RI_33, "right": {"dataset": "restructuring", "where": "status == 'approved'"}}
        c = rec(rule, snapshot, {"restructuring": restructuring})
        assert c.violating_keys == [{"facility_id": "F1", "period": "2024-06"}]

    def test_match_condition_is_evaluated_inside_the_search(self):
        # S12: F1 has two events, one too late and one in time; the one in time satisfies exists.
        # F2 has only the late one and fails.
        snapshot = self.snapshot([("F1", "2024-06", True), ("F2", "2024-06", True)])
        restructuring = events([("E1", "F1", "2024-07-15"), ("E2", "F1", "2024-06-10"), ("E3", "F2", "2024-07-15")])
        c = rec(RI_33, snapshot, {"restructuring": restructuring})
        assert c.violating_keys == [{"facility_id": "F2", "period": "2024-06"}]

    def test_left_where_restricts_checked_rows(self):
        # left.where "rr_flag and active": the inactive facility without an event is not checked.
        snapshot = self.snapshot([("F1", "2024-06", True), ("F2", "2024-06", True)])
        snapshot["active"] = [True, False]
        rule = {**RI_33, "left": {"dataset": "snapshot", "where": "rr_flag and active"}}
        c = rec(rule, snapshot, {"restructuring": events([("E9", "F9", "2024-01-01")])})
        assert c.violating_keys == [{"facility_id": "F1", "period": "2024-06"}]

    def test_bare_column_in_match_where_is_an_error(self):
        # An unqualified column in match_where is ambiguous: ERROR with "must be qualified".
        snapshot = self.snapshot([("F1", "2024-06", True)])
        rule = {**RI_33, "match_where": "event_date <= period_end(left.period)"}
        c = rec(rule, snapshot, {"restructuring": events([("E1", "F1", "2024-06-01")])})
        assert c.status.value == "ERROR"
        assert c.clause_type == "reconciliation_rule.error"
        assert "must be qualified" in c.message

    def test_soft_rule_skips_overridden_rows_and_treats_null_as_false(self):
        # S15: override true is skipped; override NULL and false are checked.
        snapshot = self.snapshot([("F1", "2024-06", True), ("F2", "2024-06", True), ("F3", "2024-06", True)])
        snapshot["ovr"] = flags([True, None, False])
        rule = {**RI_33, "severity": "soft", "override_column": "ovr"}
        c = rec(rule, snapshot, {"restructuring": events([("E9", "F9", "2024-01-01")])})
        assert c.violating_keys == [
            {"facility_id": "F2", "period": "2024-06"}, {"facility_id": "F3", "period": "2024-06"}]


class TestNotExists:
    def test_forbidden_matches(self):
        # RI-34: a June event on a stage 2+ facility without CCRIS flag is reported (A, and retail E with +60);
        # excluded: moratorium (B), AKPK (C), retail +30 (D), other month (F), flagged (G), stage 1 (H).
        snapshot = frame(["facility_id", "period", "stage", "ccris_rr_flag", "segment"], [
            ("A", "2024-06", 2, False, "corporate"), ("B", "2024-06", 2, False, "corporate"),
            ("C", "2024-06", 2, False, "corporate"), ("D", "2024-06", 2, False, "retail"),
            ("E", "2024-06", 2, False, "retail"), ("F", "2024-06", 2, False, "corporate"),
            ("G", "2024-06", 3, True, "corporate"), ("H", "2024-06", 1, False, "corporate"),
        ])
        ev = frame(["event_id", "facility_id", "event_date", "moratorium_only", "akpk_flag",
                    "retail_rate_increase_rm"], [
            ("1", "A", "2024-06-15", False, False, 0.0), ("2", "B", "2024-06-15", True, False, 0.0),
            ("3", "C", "2024-06-15", False, True, 0.0), ("4", "D", "2024-06-15", False, False, 30.0),
            ("5", "E", "2024-06-15", False, False, 60.0), ("6", "F", "2024-05-15", False, False, 0.0),
            ("7", "G", "2024-06-15", False, False, 0.0), ("8", "H", "2024-06-15", False, False, 0.0),
        ])
        ev["event_date"] = pd.to_datetime(ev["event_date"])
        c = rec(RI_34, snapshot, {"restructuring": ev}, name="RI-34")
        assert c.status.value == "FAIL"
        assert c.violating_keys == [
            {"facility_id": "A", "period": "2024-06"}, {"facility_id": "E", "period": "2024-06"}]

    def test_no_events_passes(self):
        # Without any restructuring row nothing is forbidden.
        snapshot = frame(["facility_id", "period", "stage", "ccris_rr_flag", "segment"],
                         [("A", "2024-06", 2, False, "corporate")])
        ev = frame(["event_id", "facility_id", "event_date", "moratorium_only", "akpk_flag",
                    "retail_rate_increase_rm"], [])
        ev["event_date"] = pd.to_datetime(ev["event_date"])
        assert rec(RI_34, snapshot, {"restructuring": ev}).status.value == "PASS"


# ─── lookup ──────────────────────────────────────────────────────────────────

RI_36 = {
    "kind": "lookup",
    "left": {"dataset": "snapshot"},
    "lookups": [
        {"name": "u", "dataset": "repayment", "on": ["facility_id"],
         "match_where": (
             "right.due_date <= period_end(left.period) and (isnull(right.paid_date) "
             "or right.paid_date > period_end(left.period) or right.amount_paid < right.amount_due)"),
         "measures": {"oldest_due": {"min": "due_date"}}},
        {"name": "mor", "dataset": "restructuring", "on": ["facility_id"],
         "match_where": "notnull(right.moratorium_start)",
         "measures": {"n": {"count": "event_id"}}},
    ],
    "expect": "mor.n > 0 or dpd == coalesce(days_between(u.oldest_due, period_end(period)), 0)",
}


def repayment(rows: list[tuple]) -> pd.DataFrame:
    out = frame(["facility_id", "instalment_no", "due_date", "amount_due", "amount_paid", "paid_date"], rows)
    out["due_date"] = pd.to_datetime(out["due_date"])
    out["paid_date"] = pd.to_datetime(out["paid_date"])
    return out


def moratoria(rows: list[tuple]) -> pd.DataFrame:
    out = frame(["event_id", "facility_id", "moratorium_start"], rows)
    out["moratorium_start"] = pd.to_datetime(out["moratorium_start"])
    return out


def snap(rows: list[tuple]) -> pd.DataFrame:
    return frame(["facility_id", "period", "dpd"], rows)


NO_MORATORIA = moratoria([("M0", "ZZ", None)])


class TestLookup:
    def check(self, snapshot: pd.DataFrame, rep: pd.DataFrame, mor: pd.DataFrame = NO_MORATORIA) -> ClauseResult:
        return rec(RI_36, snapshot, {"repayment": rep, "restructuring": mor}, name="RI-36")

    def test_all_instalments_paid_on_time_needs_dpd_zero(self):
        # RI-36: nothing unpaid -> expected dpd 0.
        rep = repayment([("F1", 1, "2024-05-10", 100.0, 100.0, "2024-05-10")])
        assert self.check(snap([("F1", "2024-06", 0)]), rep).status.value == "PASS"
        assert self.check(snap([("F1", "2024-06", 3)]), rep).violating_keys == [
            {"facility_id": "F1", "period": "2024-06"}]

    def test_oldest_unpaid_instalment_sets_the_expected_dpd(self):
        # Oldest unpaid due 10 May, period June: 10 May to 30 June is 51 days; dpd 51 passes, dpd 0 fails.
        rep = repayment([("F1", 1, "2024-05-10", 100.0, 0.0, None), ("F2", 1, "2024-05-10", 100.0, 0.0, None),
                         ("F1", 2, "2024-06-10", 100.0, 0.0, None)])
        c = self.check(snap([("F1", "2024-06", 51), ("F2", "2024-06", 0)]), rep)
        assert c.violating_keys == [{"facility_id": "F2", "period": "2024-06"}]

    def test_late_payment_counts_as_unpaid_until_it_is_made(self):
        # S14: paid on 5 July is unpaid at end of June (dpd 51) and paid at end of July (dpd 0).
        rep = repayment([("F1", 1, "2024-05-10", 100.0, 100.0, "2024-07-05")])
        ok = self.check(snap([("F1", "2024-06", 51), ("F1", "2024-07", 0)]), rep)
        assert ok.status.value == "PASS"
        bad = self.check(snap([("F1", "2024-06", 0), ("F1", "2024-07", 51)]), rep)
        assert bad.violating_keys == [
            {"facility_id": "F1", "period": "2024-06"}, {"facility_id": "F1", "period": "2024-07"}]

    def test_partial_payment_counts_as_unpaid(self):
        # S14: amount_paid 40 < amount_due 100, so the instalment is unpaid even though paid_date is set.
        rep = repayment([("F1", 1, "2024-05-10", 100.0, 40.0, "2024-05-10")])
        assert self.check(snap([("F1", "2024-06", 0)]), rep).status.value == "FAIL"
        assert self.check(snap([("F1", "2024-06", 51)]), rep).status.value == "PASS"

    def test_moratorium_exempts_whatever_the_dpd(self):
        # A recorded moratorium makes the facility exempt; a restructuring row without moratorium does not.
        rep = repayment([("F1", 1, "2024-05-10", 100.0, 0.0, None), ("F2", 1, "2024-05-10", 100.0, 0.0, None)])
        mor = moratoria([("M1", "F1", "2024-04-01"), ("M2", "F2", None)])
        c = self.check(snap([("F1", "2024-06", 0), ("F2", "2024-06", 0)]), rep, mor)
        assert c.violating_keys == [{"facility_id": "F2", "period": "2024-06"}]

    def test_facility_without_repayment_rows_needs_dpd_zero(self):
        # No repayment rows: oldest_due is NULL, coalesce gives 0 days.
        rep = repayment([("OTHER", 1, "2024-05-10", 100.0, 0.0, None)])
        c = self.check(snap([("F1", "2024-06", 0), ("F2", "2024-06", 5)]), rep)
        assert c.violating_keys == [{"facility_id": "F2", "period": "2024-06"}]

    def test_measures_without_matching_rows_are_zero_count_and_null_min(self):
        # S5 for lookups: F1 has no repayment row (n = 0, oldest NULL); F2 has one.
        rep = repayment([("F2", 1, "2024-05-10", 100.0, 0.0, None)])
        lookups = [{"name": "u", "dataset": "repayment", "on": ["facility_id"],
                    "measures": {"n": {"count": "instalment_no"}, "lo": {"min": "due_date"}}}]
        rules = [
            {"name": "A", "kind": "lookup", "left": {"dataset": "snapshot"}, "lookups": lookups,
             "expect": "u.n == 0 and isnull(u.lo)"},
            {"name": "B", "kind": "lookup", "left": {"dataset": "snapshot"}, "lookups": lookups,
             "expect": "notnull(u.lo)"},
        ]
        result = run(snap([("F1", "2024-06", 0), ("F2", "2024-06", 0)]), {"repayment": rep},
                     sections={"reconciliation_rules": rules})
        assert clause(result, "A").violating_keys == [{"facility_id": "F2", "period": "2024-06"}]
        assert clause(result, "B").violating_keys == [{"facility_id": "F1", "period": "2024-06"}]

    def test_left_where_restricts_checked_rows(self):
        # left.where: the inactive facility has a wrong dpd but is not checked.
        rep = repayment([("OTHER", 1, "2024-05-10", 100.0, 0.0, None)])
        snapshot = snap([("F1", "2024-06", 5), ("F2", "2024-06", 5)])
        snapshot["active"] = [True, False]
        rule = {**RI_36, "left": {"dataset": "snapshot", "where": "active"}}
        c = rec(rule, snapshot, {"repayment": rep, "restructuring": NO_MORATORIA})
        assert c.violating_keys == [{"facility_id": "F1", "period": "2024-06"}]


# ─── shared behaviour ────────────────────────────────────────────────────────

SOURCE = {"doc": "bnm2022", "ref": "BNM/RH/PD 032-13", "clause": "FR22-S10.6(a)", "status": "VERIFIED"}


class TestSharedBehaviour:
    def test_source_is_copied_on_pass_fail_and_error(self):
        # `source` reaches clause.source in every outcome; the FAIL message names the clause in brackets.
        snapshot, ledger = book()
        rule = {**RI_28, "source": SOURCE}
        assert rec(rule, snapshot, {"gl": ledger}).source == [SOURCE]
        snapshot.loc[0, "outstanding_balance"] = 1.0
        failed = rec(rule, snapshot, {"gl": ledger})
        assert failed.status.value == "FAIL"
        assert failed.source == [SOURCE]
        assert "[FR22-S10.6(a)]" in failed.message
        errored = rec({**rule, "right": {**RI_28["right"], "dataset": "nope"}}, snapshot, {"gl": ledger})
        assert errored.status.value == "ERROR"
        assert errored.source == [SOURCE]

    def test_rule_without_source_has_none(self):
        # No source given -> clause.source is None.
        snapshot, ledger = book()
        assert rec(RI_28, snapshot, {"gl": ledger}).source is None

    @staticmethod
    def thirty_months() -> list[tuple]:
        months = pd.period_range("2022-01", periods=30, freq="M").strftime("%Y-%m")
        return [(m, "A", -1) for m in months]

    rule: ClassVar = {"group_by": ["period"], "measures": {"t": {"sum": "amount"}}, "expect": "t >= 0"}

    def test_max_keys_default_caps_at_twenty_but_counts_all(self):
        # 30 violating months: 20 are listed (the first in ascending order), observed says 30.
        rows = self.thirty_months()
        c = agg(self.rule, rows)
        assert c.violating_keys == [{"period": m} for m, _, _ in rows[:20]]
        assert c.observed == {"violating_keys": 30}

    def test_max_keys_zero_reports_all(self):
        # max_keys=0 lists every violating key.
        rows = self.thirty_months()
        assert agg(self.rule, rows, max_keys=0).violating_keys == [{"period": m} for m, _, _ in rows]

    def test_max_keys_five_reports_five(self):
        # max_keys=5 lists the first five and still counts 30.
        rows = self.thirty_months()
        c = agg(self.rule, rows, max_keys=5)
        assert c.violating_keys == [{"period": m} for m, _, _ in rows[:5]]
        assert c.observed == {"violating_keys": 30}

    @staticmethod
    def determinism_case() -> tuple[pd.DataFrame, dict[str, pd.DataFrame], dict]:
        snapshot = frame(["facility_id", "period", "outstanding_balance", "rr_flag"], [
            ("F1", "2024-01", 100.0, True), ("F2", "2024-01", 200.0, False), ("F1", "2024-02", 150.0, True),
            ("F2", "2024-02", 250.0, False), ("F2", "2024-02", 1.0, False), ("F3", "2024-03", 10.0, True),
        ])
        ledger = gl([("2024-01", "GROSS_FINANCING", 300.0), ("2024-02", "GROSS_FINANCING", 400.0),
                     ("2024-03", "GROSS_FINANCING", 10.0)])
        restructuring = events([("E1", "F1", "2024-01-31"), ("E2", "F1", "2024-03-01")])
        sections = {
            "aggregate_rules": [{"name": "RI-24", "dataset": "snapshot", "unique": ["facility_id", "period"]}],
            "reconciliation_rules": [{"name": "RI-28", **RI_28}, {"name": "RI-33", **{
                **RI_33, "left": {"dataset": "snapshot", "where": "rr_flag"}}}],
        }
        return snapshot, {"gl": ledger, "restructuring": restructuring}, sections

    def test_same_call_twice_gives_equal_results(self):
        # Determinism: two identical calls give identical clause results.
        snapshot, datasets, sections = self.determinism_case()
        first = run(snapshot, datasets, sections=sections).to_dict()["clause_results"]
        second = run(snapshot, datasets, sections=sections).to_dict()["clause_results"]
        assert first == second
        assert [c["status"] for c in first if c["clause_target"] in ("RI-24", "RI-28", "RI-33")] == [
            "FAIL", "FAIL", "FAIL"]

    def test_row_order_does_not_change_results(self):
        # Shuffling the rows of every input frame leaves the clause results unchanged.
        snapshot, datasets, sections = self.determinism_case()
        base = run(snapshot, datasets, sections=sections).to_dict()["clause_results"]
        shuffled = {k: v.sample(frac=1, random_state=1) for k, v in datasets.items()}
        again = run(snapshot.sample(frac=1, random_state=1), shuffled, sections=sections).to_dict()["clause_results"]
        assert base == again


class TestFromDisk:
    def write(self, tmp_path: Path) -> tuple[Path, Path]:
        snapshot, ledger = book()
        snap_path, gl_path = tmp_path / "snapshot.parquet", tmp_path / "gl.parquet"
        snapshot.to_parquet(snap_path)
        ledger.to_parquet(gl_path)
        return snap_path, gl_path

    def sections(self, snap_path: Path, gl_path: Path) -> dict:
        return {
            "dataset": {"format": "parquet", "location": str(snap_path)},
            "datasets": {"gl": {"format": "parquet", "location": str(gl_path)}},
            "business_rules": [{"name": "BR-1", "expression": "outstanding_balance >= 0"}],
            "reconciliation_rules": [{"name": "RI-28", **RI_28}],
        }

    def test_validate_reads_snapshot_and_ledger_from_parquet(self, tmp_path):
        # RI-28 gives the same answer when both datasets come from Parquet files.
        snap_path, gl_path = self.write(tmp_path)
        result = engine.validate(contract(**self.sections(snap_path, gl_path)))
        assert clause(result, "RI-28").status.value == "PASS"
        assert result.overall_status.value == "COMPLIANT"

    def test_validate_reports_the_broken_reconciliation_from_disk(self, tmp_path):
        # A wrong balance in the snapshot file is reported for its period.
        snapshot, ledger = book()
        snapshot.loc[0, "outstanding_balance"] = 1.0
        snap_path, gl_path = tmp_path / "snapshot.parquet", tmp_path / "gl.parquet"
        snapshot.to_parquet(snap_path)
        ledger.to_parquet(gl_path)
        result = engine.validate(contract(**self.sections(snap_path, gl_path)))
        assert clause(result, "RI-28").violating_keys == [{"period": "2024-01"}]

    def test_missing_ledger_file_gives_error_naming_the_dataset_and_other_rules_still_run(self, tmp_path):
        # S16: an unreadable `gl` makes RI-28 ERROR (naming gl); the business rule still evaluates.
        snap_path, _ = self.write(tmp_path)
        result = engine.validate(contract(**self.sections(snap_path, tmp_path / "does_not_exist.parquet")))
        c = clause(result, "RI-28")
        assert c.status.value == "ERROR"
        assert "gl" in c.message
        assert clause(result, "BR-1").status.value == "PASS"
        assert result.overall_status.value == "ERROR"


@pytest.mark.parametrize("kind", ["equal", "compare"])
def test_override_column_is_rejected_on_totals(kind):
    # A soft rule's override applies to rows, so it is refused on equal and compare rules at load time.
    with pytest.raises(ValueError, match="override_column"):
        contract(reconciliation_rules=[{
            "name": "R", "kind": kind, "severity": "soft", "override_column": "ovr", "by": ["period"],
            "left": {"dataset": "snapshot", "measure": {"sum": "x"}},
            "right": {"dataset": "gl", "measure": {"sum": "x"}},
            "sides": {"a": {"dataset": "snapshot", "measures": {"m": {"sum": "x"}}},
                      "b": {"dataset": "gl", "measures": {"m": {"sum": "x"}}}},
            "expect": "a.m == b.m",
        }])
