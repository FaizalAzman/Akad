"""Issue #50: NULL semantics of the SQL rules.

1. A sum, min or max over rows whose values are all NULL is NULL (the rule
   fails and says so), not 0, unless the measure sets ``null_as_zero``.
2. Key joins use IS NOT DISTINCT FROM: a NULL key value matches NULL.
3. ``lookup`` tells left rows apart by ``__akad_row``, not ROW_NUMBER().
4. Grouped by period, an aggregate rule checks the periods without rows.
5. Transitions accept ``null`` states; NULL to NULL is not a change.
6. ``compare_previous`` checks for repeated previous rows inside its query.

Every test runs through ``engine.validate_dataframe``.
"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from akad import engine
from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ValidationResult
from akad.rules.context import RuleContext
from akad.validators.reconciliation_validator import ReconciliationValidator
from akad.validators.temporal_validator import TemporalValidator


def contract(keys: dict[str, list[str]] | None = None, **sections: Any) -> DataContract:
    raw: dict[str, Any] = {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "unused"},
        "datasets": {name: {"format": "parquet", "location": "unused"} for name in ("gl", "other")},
        "periods": {"column": "period", "keys": keys if keys is not None else {"snapshot": ["fid"]}},
        **sections,
    }
    return DataContract.model_validate(raw)


def run(snapshot: pd.DataFrame, c: DataContract, **kwargs: Any) -> ValidationResult:
    return engine.validate_dataframe(snapshot, c, **kwargs)


def clause(result: ValidationResult, target: str) -> ClauseResult:
    return next(c for c in result.clause_results if c.clause_target == target)


def snap(rows: list[tuple], columns: tuple[str, ...] = ("fid", "period", "bal")) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=list(columns))


def gl(rows: list[tuple]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["period", "account", "amount"])


def equal_rule(left_measure: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "name": "eq", "kind": "equal", "by": ["period"],
        "left": {"dataset": "snapshot", "measure": left_measure or {"sum": "bal"}},
        "right": {"dataset": "gl", "measure": {"sum": "amount"}},
        **extra,
    }


# ─── 1. all-NULL measures ────────────────────────────────────────────────────


class TestAllNullMeasures:
    def test_equal_fails_when_one_side_is_all_null(self) -> None:
        df = snap([("A", "2024-06", np.nan), ("B", "2024-06", np.nan)])
        c = clause(run(df, contract(reconciliation_rules=[equal_rule()]),
                       datasets={"gl": gl([("2024-06", "X", 0.0)])}), "eq")
        assert c.status.value == "FAIL"
        assert c.violating_keys == [{"period": "2024-06"}]
        assert 'measure "left" is NULL in 1 of these key(s)' in c.message
        assert "null_as_zero: true" in c.message

    def test_null_as_zero_restores_zero(self) -> None:
        df = snap([("A", "2024-06", np.nan), ("B", "2024-06", np.nan)])
        rule = equal_rule({"sum": "bal", "null_as_zero": True})
        c = clause(run(df, contract(reconciliation_rules=[rule]),
                       datasets={"gl": gl([("2024-06", "X", 0.0)])}), "eq")
        assert c.status.value == "PASS"

    def test_some_null_values_are_skipped(self) -> None:
        df = snap([("A", "2024-06", 5.0), ("B", "2024-06", np.nan)])
        c = clause(run(df, contract(reconciliation_rules=[equal_rule()]),
                       datasets={"gl": gl([("2024-06", "X", 5.0)])}), "eq")
        assert c.status.value == "PASS"

    @pytest.mark.parametrize("function", ["sum", "min", "max"])
    def test_aggregate_measure_over_all_null_fails(self, function: str) -> None:
        rule = {"name": "R", "group_by": ["period"], "measures": {"m": {function: "bal"}}, "expect": "m >= 0"}
        df = snap([("A", "2024-06", None), ("B", "2024-06", None), ("C", "2024-07", 1.0)])
        c = clause(run(df, contract(aggregate_rules=[rule])), "R")
        assert c.status.value == "FAIL"
        assert c.violating_keys == [{"period": "2024-06"}]
        assert 'measure "m" is NULL in 1 of these key(s)' in c.message

    def test_null_as_zero_on_min_counts_null_as_zero(self) -> None:
        rule = {"name": "R", "group_by": ["period"], "measures": {"m": {"min": "bal", "null_as_zero": True}},
                "expect": "m == 0"}
        df = snap([("A", "2024-06", None), ("B", "2024-06", 3.0)])
        assert clause(run(df, contract(aggregate_rules=[rule])), "R").status.value == "PASS"

    def test_count_is_unchanged(self) -> None:
        rule = {"name": "R", "measures": {"n": {"count": "bal"}, "rows": {"count": "*"}},
                "expect": "n == 0 and rows == 2"}
        df = snap([("A", "2024-06", None), ("B", "2024-06", None)])
        assert clause(run(df, contract(aggregate_rules=[rule])), "R").status.value == "PASS"

    def test_sum_over_no_selected_rows_is_zero(self) -> None:
        rule = {"name": "R", "measures": {"s": {"sum": "bal", "where": "fid == 'none'"}}, "expect": "s == 0"}
        df = snap([("A", "2024-06", None)])
        c = clause(run(df, contract(aggregate_rules=[rule])), "R")
        assert c.status.value == "PASS"
        assert not c.message

    def test_compare_names_the_side_and_measure(self) -> None:
        rule = {"name": "C", "kind": "compare", "by": ["period"], "expect": "s.total == g.total",
                "sides": {"s": {"dataset": "snapshot", "measures": {"total": {"max": "bal"}}},
                          "g": {"dataset": "gl", "measures": {"total": {"sum": "amount"}}}}}
        df = snap([("A", "2024-06", None)])
        c = clause(run(df, contract(reconciliation_rules=[rule]), datasets={"gl": gl([("2024-06", "X", 0.0)])}), "C")
        assert c.status.value == "FAIL"
        assert 'measure "s.total" is NULL' in c.message

    def test_lookup_over_all_null_matches_fails_and_no_match_is_zero(self) -> None:
        rule = {"name": "L", "kind": "lookup", "left": {"dataset": "snapshot"}, "expect": "o.paid >= 0",
                "lookups": [{"name": "o", "dataset": "other", "on": ["fid"], "measures": {"paid": {"sum": "x"}}}]}
        df = snap([("A", "2024-06", 1.0), ("B", "2024-06", 1.0)])
        other = pd.DataFrame({"fid": ["A", "A"], "x": [np.nan, np.nan]})   # B has no row: paid = 0
        c = clause(run(df, contract(reconciliation_rules=[rule]), datasets={"other": other}), "L")
        assert c.status.value == "FAIL"
        assert c.violating_keys == [{"fid": "A", "period": "2024-06"}]
        assert 'measure "o.paid" is NULL in 1 of these key(s)' in c.message

    def test_null_as_zero_is_refused_on_count(self) -> None:
        rule = {"name": "R", "measures": {"n": {"count": "bal", "null_as_zero": True}}, "expect": "n >= 0"}
        with pytest.raises(ValidationError, match="null_as_zero applies to sum, min and max"):
            contract(aggregate_rules=[rule])


# ─── 2. NULL keys ────────────────────────────────────────────────────────────


KEYS2 = {"snapshot": ["fid", "sub"]}


class TestNullKeys:
    def test_continuity_finds_the_next_row_of_a_null_key(self) -> None:
        df = pd.DataFrame({"fid": ["A", None, "A", None], "sub": ["x"] * 4,
                           "period": ["2024-01", "2024-01", "2024-02", "2024-02"], "bal": [1] * 4})
        rule = {"name": "cont", "kind": "continuity", "when_previous": "bal > 0"}
        c = clause(run(df, contract(KEYS2, temporal_rules=[rule]), periods="2024-01..2024-02"), "cont")
        assert c.status.value == "PASS"
        assert "2 row(s) of 'snapshot' have a NULL in key ['fid', 'sub']" in c.message

    def test_continuity_still_reports_a_missing_null_key(self) -> None:
        df = pd.DataFrame({"fid": ["A", None, "A"], "sub": ["x"] * 3,
                           "period": ["2024-01", "2024-01", "2024-02"], "bal": [1] * 3})
        rule = {"name": "cont", "kind": "continuity", "when_previous": "bal > 0"}
        c = clause(run(df, contract(KEYS2, temporal_rules=[rule]), periods="2024-01..2024-02"), "cont")
        assert c.violating_keys == [{"fid": None, "sub": "x", "period": "2024-02"}]

    def test_compare_previous_checks_a_null_key(self) -> None:
        df = snap([(None, "2024-01", 10), (None, "2024-02", 5), ("A", "2024-01", 1), ("A", "2024-02", 1)])
        rule = {"name": "grow", "kind": "compare_previous", "expect": "cur.bal >= prev.bal"}
        c = clause(run(df, contract(temporal_rules=[rule])), "grow")
        assert c.status.value == "FAIL"
        assert c.violating_keys == [{"fid": None, "period": "2024-02"}]

    def test_transition_checks_a_null_key(self) -> None:
        df = pd.DataFrame({"fid": [None, None], "period": ["2024-01", "2024-02"], "stage": [3, 1]})
        rule = {"name": "T", "state": "stage", "from": 3, "to": 1, "forbid": True}
        c = clause(run(df, contract(transition_rules=[rule])), "T")
        assert c.violating_keys == [{"fid": None, "period": "2024-02"}]
        assert "1 row(s) of 'snapshot'" not in c.message  # both rows have the NULL key
        assert "2 row(s) of 'snapshot' have a NULL in key ['fid']" in c.message

    def test_exists_and_not_exists_match_null_to_null(self) -> None:
        df = snap([(None, "2024-06", 1.0), ("A", "2024-06", 1.0)])
        other = pd.DataFrame({"fid": [None, "A"]})
        rules = [
            {"name": "E", "kind": "exists", "left": {"dataset": "snapshot"},
             "right": {"dataset": "other"}, "on": ["fid"]},
            {"name": "N", "kind": "not_exists", "left": {"dataset": "snapshot"},
             "right": {"dataset": "other"}, "on": ["fid"]},
        ]
        result = run(df, contract(reconciliation_rules=rules), datasets={"other": other})
        assert clause(result, "E").status.value == "PASS"
        assert clause(result, "N").violating_keys == [
            {"fid": "A", "period": "2024-06"}, {"fid": None, "period": "2024-06"},
        ]
        assert "1 row(s) of 'other' have a NULL in key ['fid']" in clause(result, "E").message

    def test_lookup_matches_null_to_null(self) -> None:
        rule = {"name": "L", "kind": "lookup", "left": {"dataset": "snapshot"}, "expect": "o.n == 1",
                "lookups": [{"name": "o", "dataset": "other", "on": ["fid"], "measures": {"n": {"count": "*"}}}]}
        df = snap([(None, "2024-06", 1.0)])
        result = run(df, contract(reconciliation_rules=[rule]), datasets={"other": pd.DataFrame({"fid": [None]})})
        assert clause(result, "L").status.value == "PASS"

    def test_no_note_without_null_keys(self) -> None:
        df = snap([("A", "2024-01", 1), ("A", "2024-02", 1)])
        rule = {"name": "cont", "kind": "continuity", "when_previous": "bal > 0"}
        assert not clause(run(df, contract(temporal_rules=[rule])), "cont").message


# ─── 3. lookup row numbering ─────────────────────────────────────────────────


class TestLookupRowId:
    RULE: dict[str, Any] = {  # noqa: RUF012
        "name": "L", "kind": "lookup", "left": {"dataset": "snapshot"}, "expect": "o.total == bal",
        "lookups": [{"name": "o", "dataset": "other", "on": ["fid"], "measures": {"total": {"sum": "x"}}}],
    }

    def test_uses_the_stable_row_id(self) -> None:
        c = contract(reconciliation_rules=[self.RULE])
        frames = {"snapshot": snap([("A", "2024-06", 3.0)]), "other": pd.DataFrame({"fid": ["A"], "x": [3.0]})}
        ctx = RuleContext.build(c, frames)
        try:
            sql = ReconciliationValidator().compile(c.reconciliation_rules[0], ctx).sql
        finally:
            ctx.close()
        assert "ROW_NUMBER" not in sql
        assert '"__akad_row"' in sql

    def test_each_left_row_gets_its_own_measures(self) -> None:
        # Two left rows share every column but bal; each is checked on its own.
        df = snap([("A", "2024-06", 3.0), ("A", "2024-06", 4.0), ("B", "2024-06", 2.0)])
        other = pd.DataFrame({"fid": ["A", "A", "B"], "x": [1.0, 2.0, 2.0]})
        c = clause(run(df, contract(reconciliation_rules=[self.RULE]), datasets={"other": other}), "L")
        assert c.status.value == "FAIL"
        assert c.violating_keys == [{"fid": "A", "period": "2024-06"}]
        assert c.observed == {"violating_keys": 1}


# ─── 4. empty groups ─────────────────────────────────────────────────────────


def count_rule(group_by: list[str], **extra: Any) -> dict[str, Any]:
    return {"name": "R", "dataset": "gl", "group_by": group_by,
            "measures": {"n": {"count": "*"}}, "expect": "n > 0", **extra}


class TestEmptyGroups:
    def test_a_period_without_rows_is_checked(self) -> None:
        df = snap([("A", "2024-05", 1), ("A", "2024-06", 1)])
        g = gl([("2024-05", "ECL", -5.0)])
        c = clause(run(df, contract(aggregate_rules=[count_rule(["period"])]), datasets={"gl": g},
                       periods="2024-06"), "R")
        assert c.status.value == "FAIL"
        assert c.violating_keys == [{"period": "2024-06"}]

    def test_a_gap_inside_the_data_is_checked(self) -> None:
        g = gl([("2024-04", "ECL", 1.0), ("2024-06", "ECL", 1.0)])
        c = clause(run(snap([("A", "2024-06", 1)]), contract(aggregate_rules=[count_rule(["period"])]),
                       datasets={"gl": g}), "R")
        assert c.violating_keys == [{"period": "2024-05"}]

    def test_sum_of_an_empty_period_is_zero_and_min_is_null(self) -> None:
        g = gl([("2024-04", "ECL", 1.0), ("2024-06", "ECL", 1.0)])
        rule = {"name": "R", "dataset": "gl", "group_by": ["period"],
                "measures": {"s": {"sum": "amount"}, "lo": {"min": "amount"}}, "expect": "s >= 0"}
        rule_min = {**rule, "name": "M", "expect": "lo >= 0"}
        result = run(snap([("A", "2024-06", 1)]), contract(aggregate_rules=[rule, rule_min]), datasets={"gl": g})
        assert clause(result, "R").status.value == "PASS"
        m = clause(result, "M")
        assert m.violating_keys == [{"period": "2024-05"}]
        assert "is NULL in" not in (m.message or "")  # no rows, not NULL values

    def test_other_group_columns_take_the_values_seen(self) -> None:
        g = gl([("2024-04", "ECL", 1.0), ("2024-04", "GROSS", 2.0), ("2024-06", "ECL", 1.0)])
        c = clause(run(snap([("A", "2024-06", 1)]), contract(aggregate_rules=[count_rule(["account", "period"])]),
                       datasets={"gl": g}), "R")
        # 2024-05 has no rows at all; GROSS in 2024-06 is a present period, so not filled in.
        assert c.violating_keys == [
            {"account": "ECL", "period": "2024-05"}, {"account": "GROSS", "period": "2024-05"},
        ]

    def test_periods_before_effective_from_are_not_filled_in(self) -> None:
        g = gl([("2024-04", "ECL", 1.0), ("2024-06", "ECL", 1.0)])
        rule = count_rule(["period"], effective_from="2024-06-01")
        c = clause(run(snap([("A", "2024-06", 1)]), contract(aggregate_rules=[rule]), datasets={"gl": g}), "R")
        assert c.status.value == "PASS"

    def test_rows_without_a_period_stay_a_group(self) -> None:
        g = gl([("2024-06", "ECL", 1.0), (None, "ECL", -1.0)])
        rule = {"name": "R", "dataset": "gl", "group_by": ["period"],
                "measures": {"s": {"sum": "amount"}}, "expect": "s >= 0"}
        c = clause(run(snap([("A", "2024-06", 1)]), contract(aggregate_rules=[rule]), datasets={"gl": g}), "R")
        assert c.violating_keys == [{"period": None}]

    def test_not_grouped_by_period_is_unchanged(self) -> None:
        g = gl([("2024-04", "ECL", 1.0), ("2024-06", "ECL", 1.0)])
        c = clause(run(snap([("A", "2024-06", 1)]), contract(aggregate_rules=[count_rule(["account"])]),
                       datasets={"gl": g}), "R")
        assert c.status.value == "PASS"

    def test_compare_checks_a_period_present_on_one_side_only(self) -> None:
        df = snap([("A", "2024-05", 1.0)])
        g = gl([("2024-05", "X", 1.0), ("2024-06", "X", 2.0)])
        result = run(df, contract(reconciliation_rules=[equal_rule(), equal_rule(name="strict", missing="violation")]),
                     datasets={"gl": g})
        # left has no 2024-06 rows: its sum is 0, which differs from 2.0
        assert clause(result, "eq").violating_keys == [{"period": "2024-06"}]
        assert clause(result, "strict").violating_keys == [{"period": "2024-06"}]


# ─── 5. NULL states in transitions ──────────────────────────────────────────


def states(*values: Any) -> pd.DataFrame:
    """One entity per value pair: entity i goes from values[i][0] to values[i][1]."""
    rows = []
    for i, (a, b) in enumerate(values):
        rows += [(f"F{i}", "2024-01", a), (f"F{i}", "2024-02", b)]
    return pd.DataFrame(rows, columns=["fid", "period", "stage"])


class TestNullStates:
    def test_allowed_transitions_with_null(self) -> None:
        rule = {"name": "T", "state": "stage", "allowed_transitions": [[None, "A"], ["A", "B"]]}
        df = states((None, "A"), (None, "B"), ("A", None), (None, None), ("A", "B"))
        c = clause(run(df, contract(transition_rules=[rule])), "T")
        assert c.violating_keys == [{"fid": "F1", "period": "2024-02"}, {"fid": "F2", "period": "2024-02"}]

    def test_allowed_transitions_from_yaml_null(self) -> None:
        import yaml

        rule = yaml.safe_load("name: T\nstate: stage\nallowed_transitions: [[null, A]]\n")
        df = states((None, "A"), ("A", None))
        assert clause(run(df, contract(transition_rules=[rule])), "T").violating_keys == [
            {"fid": "F1", "period": "2024-02"},
        ]

    def test_from_null_and_to_null(self) -> None:
        rules = [
            {"name": "into", "state": "stage", "from": None, "to": "A", "forbid": True},
            {"name": "out", "state": "stage", "from": "A", "to": None, "forbid": True},
        ]
        df = states((None, "A"), ("A", None), (None, None))
        result = run(df, contract(transition_rules=rules))
        assert clause(result, "into").violating_keys == [{"fid": "F0", "period": "2024-02"}]
        assert clause(result, "out").violating_keys == [{"fid": "F1", "period": "2024-02"}]
        assert clause(result, "into").expected["assertion"].startswith("stage NULL -> A")

    def test_from_or_to_still_required(self) -> None:
        with pytest.raises(ValidationError, match="needs from and to"):
            contract(transition_rules=[{"name": "T", "state": "stage", "to": "A", "forbid": True}])

    def test_null_from_cannot_be_combined_with_allowed_transitions(self) -> None:
        with pytest.raises(ValidationError, match="cannot be combined"):
            contract(transition_rules=[{"name": "T", "state": "stage", "from": None, "allowed_transitions": []}])


# ─── 6. compare_previous: repeated previous rows ────────────────────────────


class _CountingConnection:
    """Wraps a DuckDB connection and records every query but DESCRIBE."""

    def __init__(self, con: Any) -> None:
        self._con = con
        self.queries: list[str] = []

    def execute(self, sql: str, *args: Any) -> Any:
        if not sql.startswith("DESCRIBE"):
            self.queries.append(sql)
        return self._con.execute(sql, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._con, name)


class TestRepeatedPreviousRows:
    RULE: dict[str, Any] = {  # noqa: RUF012
        "name": "P", "kind": "compare_previous", "key": ["fid"], "expect": "cur.bal >= prev.bal",
        "current": {"where": "kind == 'open'"},
    }

    def frame(self) -> pd.DataFrame:
        return snap([
            ("A", "2024-01", 1, "open"), ("A", "2024-01", 2, "close"),
            ("A", "2024-02", 3, "open"),
        ], ("fid", "period", "bal", "kind"))

    def test_still_an_error(self) -> None:
        c = clause(run(self.frame(), contract(temporal_rules=[self.RULE])), "P")
        assert c.status.value == "ERROR"
        assert c.clause_type == "temporal_rule.error"
        assert "1 key(s) of 'snapshot' have more than one previous row" in c.message

    def test_previous_where_resolves_it(self) -> None:
        rule = {**self.RULE, "previous": {"where": "kind == 'open'"}}
        assert clause(run(self.frame(), contract(temporal_rules=[rule])), "P").status.value == "PASS"

    def test_repeated_rows_no_current_row_uses_are_not_an_error(self) -> None:
        # 2024-01 is repeated, but no 2024-02 row passes current.where.
        df = self.frame().assign(kind=["open", "close", "close"])
        assert clause(run(df, contract(temporal_rules=[self.RULE])), "P").status.value == "PASS"

    def test_one_query_per_rule(self) -> None:
        c = contract(temporal_rules=[self.RULE])
        ctx = RuleContext.build(c, {"snapshot": self.frame()})
        counting = _CountingConnection(ctx.con)
        ctx.con = counting
        try:
            [result] = TemporalValidator().validate(ctx, c)
        finally:
            ctx.con = counting._con
            ctx.close()
        assert result.status.value == "ERROR"
        assert len(counting.queries) == 1
