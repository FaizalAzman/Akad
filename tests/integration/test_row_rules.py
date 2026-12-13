"""Integration tests for row rules (`row_rules`, release 2.2).

A row rule states "on the rows that `where` selects, `expect` holds". It is
compiled to SQL like the other rule sections, so NULL is read the same way
(a NULL guard selects nothing, a NULL assertion is a violation), money can be
rounded, and the violating rows are reported by key.
"""
from __future__ import annotations

from typing import Any, ClassVar

import pandas as pd
import pytest
from pydantic import ValidationError

from akad import engine
from akad.differ import DiffSeverity, diff_contracts
from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus, ValidationResult
from akad.trace import trace_rows


def contract(**sections: Any) -> DataContract:
    raw: dict[str, Any] = {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "book", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "unused"},
        "periods": {"column": "period", "keys": {"snapshot": ["facility_id"]}},
        **sections,
    }
    return DataContract.model_validate(raw)


def clause(result: ValidationResult, target: str) -> ClauseResult:
    return next(c for c in result.clause_results if c.clause_target == target)


def check(rule: dict, snapshot: pd.DataFrame, **kwargs: Any) -> ClauseResult:
    sections = kwargs.pop("sections", {})
    result = engine.validate_dataframe(snapshot, contract(row_rules=[{"name": "R", **rule}], **sections), **kwargs)
    return clause(result, "R")


def keys(c: ClauseResult) -> list[Any]:
    return [k["facility_id"] for k in c.violating_keys or []]


def book(rows: list[tuple], columns: list[str] | None = None) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=columns or ["facility_id", "period", "dpd", "impaired_flag"])


class TestGuardAndAssertion:
    def test_passes_when_every_selected_row_holds(self):
        c = check({"where": "dpd > 90", "expect": "impaired_flag"},
                  book([("F1", "2024-06", 120, True), ("F2", "2024-06", 10, False)]))
        assert c.status is ClauseStatus.PASS
        assert c.clause_type == "row_rule"
        assert c.observed == {"violating_keys": 0}

    def test_reports_the_violating_keys(self):
        c = check({"where": "dpd > 90", "expect": "impaired_flag"},
                  book([("F1", "2024-06", 120, False), ("F2", "2024-06", 95, True), ("F3", "2024-06", 91, False)]))
        assert c.status is ClauseStatus.FAIL
        assert c.violating_keys == [
            {"facility_id": "F1", "period": "2024-06"}, {"facility_id": "F3", "period": "2024-06"},
        ]

    def test_without_where_every_row_is_checked(self):
        c = check({"expect": "dpd >= 0"}, book([("F1", "2024-06", -1, False), ("F2", "2024-06", 0, False)]))
        assert keys(c) == ["F1"]

    def test_null_guard_selects_nothing(self):
        c = check({"where": "dpd > 90", "expect": "impaired_flag"}, book([("F1", "2024-06", None, False)]))
        assert c.status is ClauseStatus.PASS

    def test_null_assertion_is_a_violation(self):
        c = check({"where": "dpd > 90", "expect": "impaired_flag"}, book([("F1", "2024-06", 120, None)]))
        assert keys(c) == ["F1"]

    def test_null_in_a_boolean_guard_under_not(self):
        # The case business_rules cannot state: "not weak or impaired" with a
        # NULL in `weak` stopped the pandas path with an error.
        rows = [("F1", "2024-06", True, False), ("F2", "2024-06", False, False), ("F3", "2024-06", None, False)]
        c = check({"where": "weak", "expect": "imp"}, book(rows, ["facility_id", "period", "weak", "imp"]))
        assert c.status is ClauseStatus.FAIL
        assert keys(c) == ["F1"]

    def test_null_boolean_assertion_counts(self):
        # ... and the other half: a NULL consequent on a selected row is a violation
        rows = [("F1", "2024-06", 100, False), ("F2", "2024-06", 100, None), ("F3", "2024-06", 100, True)]
        c = check({"where": "dpd > 90", "expect": "impaired_flag"}, book(rows))
        assert keys(c) == ["F1", "F2"]

    def test_isnull_lets_the_author_accept_null(self):
        c = check({"expect": "isnull(dpd) or dpd >= 0"}, book([("F1", "2024-06", None, False)]))
        assert c.status is ClauseStatus.PASS

    def test_in_and_strings(self):
        rows = [("F1", "2024-06", "retail", 1), ("F2", "2024-06", "sme", 4), ("F3", "2024-06", "bank", 9)]
        c = check({"where": "segment in ('retail', 'sme')", "expect": "stage in (1, 2, 3)"},
                  book(rows, ["facility_id", "period", "segment", "stage"]))
        assert keys(c) == ["F2"]


class TestRoundingAndFunctions:
    MONEY: ClassVar = ["facility_id", "period", "ecl", "balance", "segment"]

    def test_tolerance_rounds_money(self):
        rows = [("F1", "2024-06", 10.004, 10.0, "a"), ("F2", "2024-06", 10.006, 10.0, "a")]
        c = check({"expect": "ecl <= balance", "tolerance": {"round": 2}}, book(rows, self.MONEY))
        assert keys(c) == ["F2"]

    def test_tolerance_leaves_text_comparisons_alone(self):
        rows = [("F1", "2024-06", 10.004, 10.0, "a"), ("F2", "2024-06", 10.006, 10.0, "x")]
        c = check({"expect": "segment == 'x' or ecl <= balance", "tolerance": {"round": 2}}, book(rows, self.MONEY))
        assert c.status is ClauseStatus.PASS

    def test_round_in_a_guard(self):
        rows = [("F1", "2024-06", 0.004, 5.0, "a"), ("F2", "2024-06", 0.006, 5.0, "a")]
        c = check({"where": "round(ecl, 2) == 0", "expect": "balance == 0"}, book(rows, self.MONEY))
        assert keys(c) == ["F1"]

    def test_min_and_max(self):
        rows = [("F1", "2024-06", 3.0, 7.0, "a"), ("F2", "2024-06", 9.0, 7.0, "a")]
        c = check({"expect": "max(0, ecl - balance) == 0 and min(ecl, balance) >= 3"}, book(rows, self.MONEY))
        assert keys(c) == ["F2"]

    def test_add_months(self):
        rows = [("F1", "2024-06", pd.Timestamp("2024-01-15"), pd.Timestamp("2024-07-15")),
                ("F2", "2024-06", pd.Timestamp("2024-01-15"), pd.Timestamp("2024-07-14"))]
        c = check({"expect": "ended >= add_months(started, 6)"},
                  book(rows, ["facility_id", "period", "started", "ended"]))
        assert keys(c) == ["F2"]


class TestSoftRulesAndEffectiveDates:
    def test_override_column_exempts_a_row(self):
        rows = [("F1", "2024-06", 40, 1, True), ("F2", "2024-06", 40, 1, False), ("F3", "2024-06", 40, 1, None)]
        c = check({"where": "dpd > 30", "expect": "stage >= 2", "severity": "soft", "override_column": "override"},
                  book(rows, ["facility_id", "period", "dpd", "stage", "override"]))
        assert keys(c) == ["F2", "F3"]

    def test_effective_from_skips_earlier_months(self):
        rows = [("F1", "2024-11", 120, False), ("F1", "2024-12", 120, False)]
        c = check({"where": "dpd > 90", "expect": "impaired_flag", "effective_from": "2024-12-05"}, book(rows))
        assert c.violating_keys == [{"facility_id": "F1", "period": "2024-12"}]

    def test_periods_restrict_the_batch(self):
        rows = [("F1", "2024-05", 120, False), ("F1", "2024-06", 120, False)]
        c = check({"where": "dpd > 90", "expect": "impaired_flag"}, book(rows), periods="2024-06")
        assert c.violating_keys == [{"facility_id": "F1", "period": "2024-06"}]


class TestKeys:
    def test_a_duplicated_row_is_one_key(self):
        rows = [("F1", "2024-06", 120, False), ("F1", "2024-06", 120, False)]
        c = check({"where": "dpd > 90", "expect": "impaired_flag"}, book(rows))
        assert c.observed == {"violating_keys": 1}

    def test_key_given_on_the_rule(self):
        rows = [("E1", "A", 5), ("E2", "A", -1)]
        frame = pd.DataFrame(rows, columns=["event_id", "kind", "amount"])
        c = check({"expect": "amount >= 0", "key": ["event_id"]}, frame, sections={"periods": None})
        assert c.violating_keys == [{"event_id": "E2"}]

    def test_without_a_key_rows_are_reported_by_position(self):
        frame = pd.DataFrame({"amount": [5, -1, 3, -2]})
        c = check({"expect": "amount >= 0"}, frame, sections={"periods": None})
        assert c.observed == {"violating_keys": 2}
        assert c.violating_keys == [{"row": 2}, {"row": 4}]

    def test_position_follows_the_frame_order_on_a_large_frame(self):
        frame = pd.DataFrame({"amount": range(200_000)})
        c = check({"expect": "amount != 123456 and amount != 7"}, frame, sections={"periods": None})
        assert c.violating_keys == [{"row": 8}, {"row": 123457}]

    def test_max_keys_caps_the_list_but_not_the_count(self):
        rows = [(f"F{i}", "2024-06", 120, False) for i in range(30)]
        c = check({"where": "dpd > 90", "expect": "impaired_flag"}, book(rows), max_keys=5)
        assert c.observed == {"violating_keys": 30}
        assert len(c.violating_keys or []) == 5

    def test_another_dataset(self):
        events = pd.DataFrame({"facility_id": ["F1", "F2"], "amount": [10.0, -4.0]})
        result = engine.validate_dataframe(
            book([("F1", "2024-06", 0, False)]),
            contract(datasets={"events": {"format": "parquet", "location": "unused"}},
                     row_rules=[{"name": "R", "dataset": "events", "expect": "amount >= 0", "key": ["facility_id"]}]),
            datasets={"events": events},
        )
        assert clause(result, "R").violating_keys == [{"facility_id": "F2"}]

    def test_two_runs_give_the_same_result(self):
        rows = [(f"F{i % 7}", "2024-06", 120, i % 3 == 0) for i in range(50)]
        rule = {"where": "dpd > 90", "expect": "impaired_flag"}
        first, second = check(rule, book(rows)), check(rule, book(rows))
        assert first == second
        assert first.violating_keys == second.violating_keys


class TestErrorsNeverPass:
    def test_unknown_column_is_an_error(self):
        c = check({"expect": "no_such_column > 0"}, book([("F1", "2024-06", 1, True)]))
        assert c.status is ClauseStatus.ERROR
        assert c.clause_type == "row_rule.error"

    def test_unknown_key_column_is_an_error(self):
        c = check({"expect": "dpd >= 0", "key": ["nope"]}, book([("F1", "2024-06", 1, True)]))
        assert c.status is ClauseStatus.ERROR

    def test_expression_outside_the_grammar_is_rejected_on_load(self):
        with pytest.raises(ValidationError):
            contract(row_rules=[{"name": "R", "expect": "__import__('os').system('x')"}])

    def test_expect_is_required(self):
        with pytest.raises(ValidationError):
            contract(row_rules=[{"name": "R", "where": "dpd > 0"}])

    def test_empty_key_is_rejected(self):
        with pytest.raises(ValidationError):
            contract(row_rules=[{"name": "R", "expect": "dpd > 0", "key": []}])

    def test_rule_names_are_unique_across_sections(self):
        with pytest.raises(ValidationError):
            contract(
                row_rules=[{"name": "R", "expect": "dpd >= 0"}],
                aggregate_rules=[{"name": "R", "unique": ["facility_id", "period"]}],
            )

    def test_a_second_dataset_named_snapshot_is_refused(self):
        frame = book([("F1", "2024-06", 120, False)])
        result = engine.validate_dataframe(
            frame, contract(row_rules=[{"name": "R", "expect": "dpd >= 0"}]), datasets={"snapshot": frame.head(0)},
        )
        assert result.clause_results[-1].status is ClauseStatus.ERROR
        assert "primary dataset" in (result.clause_results[-1].message or "")


class TestSourceTraceAndDiff:
    SOURCE: ClassVar = {"doc": "bnm2022financialreporting", "clause": "FR22-S10.6(a)", "status": "VERIFIED"}

    def test_source_is_copied_into_the_result(self):
        c = check({"where": "dpd > 90", "expect": "impaired_flag", "source": self.SOURCE},
                  book([("F1", "2024-06", 120, False)]))
        assert c.rule_id == "R"
        assert c.source == [self.SOURCE]
        assert "FR22-S10.6(a)" in (c.message or "")

    def test_trace_lists_row_rules(self):
        rows = trace_rows(contract(row_rules=[{"name": "R", "expect": "dpd >= 0", "source": self.SOURCE}]))
        assert [(r["clause"], r["rule"], r["rule_type"]) for r in rows] == [("FR22-S10.6(a)", "R", "row")]

    def test_diff_treats_row_rules_like_the_other_sections(self):
        old = contract(row_rules=[{"name": "A", "expect": "dpd >= 0"}, {"name": "B", "expect": "dpd >= 0"}])
        new = contract(row_rules=[{"name": "A", "expect": "dpd >= 1"}, {"name": "C", "expect": "dpd >= 0"}])
        entries = {(e.path, e.severity) for e in diff_contracts(old, new)}
        assert ("row_rules.A", DiffSeverity.BREAKING) in entries
        assert ("row_rules.B", DiffSeverity.BREAKING) in entries
        assert ("row_rules.C", DiffSeverity.NON_BREAKING) in entries

    def test_a_contract_without_row_rules_serialises_as_before(self):
        dumped = contract().model_dump(mode="json", by_alias=True)
        assert "row_rules" not in dumped


class TestBusinessRulesAreUnchanged:
    """The pandas path of release 2.0.0 stays as it was (backward compatibility)."""

    def test_business_rule_still_counts_rows(self):
        result = engine.validate_dataframe(
            book([("F1", "2024-06", -1, False), ("F2", "2024-06", 5, False)]),
            contract(business_rules=[{"name": "B", "expression": "dpd >= 0"}]),
        )
        c = clause(result, "B")
        assert c.clause_type == "business_rule"
        assert c.observed == {"violating_rows": 1}

    def test_both_sections_can_be_used_together(self):
        result = engine.validate_dataframe(
            book([("F1", "2024-06", -1, False)]),
            contract(business_rules=[{"name": "B", "expression": "dpd >= 0"}],
                     row_rules=[{"name": "R", "expect": "dpd >= 0"}]),
        )
        assert clause(result, "B").status is ClauseStatus.FAIL
        assert clause(result, "R").status is ClauseStatus.FAIL
