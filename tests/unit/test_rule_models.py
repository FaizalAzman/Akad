"""Model validation of the aggregate, reconciliation, temporal and transition
rule sections (akad.models.contract). The valid examples are those of
research/design.md section 9.2."""
from __future__ import annotations

import copy
import datetime as dt
from typing import Any

import pytest
from pydantic import ValidationError

from akad.models.contract import (
    AggregateRule,
    BusinessRule,
    DataContract,
    MeasureSpec,
    PeriodsSpec,
    ReconciliationRule,
    RuleMeta,
    RuleSource,
    SourceStatus,
    TemporalRule,
    ToleranceSpec,
    TransitionRule,
    UnknownContractKeyWarning,
)

BASE: dict[str, Any] = {
    "apiVersion": "datacontract/v1",
    "kind": "DataContract",
    "metadata": {"name": "x", "version": "1.0.0", "owner": {"team": "t", "email": "e"}},
    "dataset": {"format": "parquet", "location": "data/snapshot/"},
}

# ─── The example rules of design.md 9.2 ──────────────────────────────────────

RI_27 = {
    "name": "RI-27", "dataset": "gl", "group_by": ["period"],
    "measures": {
        "ecl12": {"sum": "amount", "where": "account in ('ECL_S1', 'ECL_S2')"},
        "rr":    {"sum": "amount", "where": "account == 'REG_RESERVE'"},
        "base":  {"sum": "amount", "where": "account == 'FLOOR_BASE'"},
        "ecl3":  {"sum": "amount", "where": "account == 'ECL_S3'"},
    },
    "expect": "ecl12 + rr >= 0.01 * (base - ecl3)",
    "effective_from": "2023-01-01",
}
RI_24 = {"name": "RI-24", "dataset": "snapshot", "unique": ["facility_id", "period"]}
RI_28 = {
    "name": "RI-28", "kind": "equal",
    "left":  {"dataset": "snapshot", "measure": {"sum": "outstanding_balance"}},
    "right": {"dataset": "gl", "where": "account == 'GROSS_FINANCING'", "measure": {"sum": "amount"}},
    "by": ["period"], "tolerance": {"abs": 0.0, "round": 2},
}
RI_29 = {
    "name": "RI-29", "kind": "compare", "by": ["period"],
    "sides": {
        "s": {"dataset": "snapshot", "measures": {
            "ecl12": {"sum": "ecl_amount", "where": "stage in (1, 2)"},
            "base":  {"sum": "outstanding_balance", "where": "not floor_excluded"},
            "ecl3":  {"sum": "ecl_amount", "where": "stage == 3"},
        }},
        "g": {"dataset": "gl", "measures": {"rr": {"sum": "amount", "where": "account == 'REG_RESERVE'"}}},
    },
    "expect": "s.ecl12 + g.rr >= 0.01 * (s.base - s.ecl3)",
}
RI_33 = {
    "name": "RI-33", "kind": "exists",
    "left": {"dataset": "snapshot", "where": "rr_flag"},
    "right": {"dataset": "restructuring"},
    "on": ["facility_id"],
    "match_where": "right.event_date <= period_end(left.period)",
}
RI_34 = {
    "name": "RI-34", "kind": "not_exists",
    "left":  {"dataset": "snapshot", "where": "stage >= 2 and not ccris_rr_flag"},
    "right": {"dataset": "restructuring", "where": "not moratorium_only and not akpk_flag"},
    "on": ["facility_id"],
    "match_where": (
        "period_of(right.event_date) == left.period "
        "and not (left.segment == 'retail' and right.retail_rate_increase_rm < 50)"
    ),
}
RI_36 = {
    "name": "RI-36", "kind": "lookup",
    "left": {"dataset": "snapshot"},
    "lookups": [
        {
            "name": "u", "dataset": "repayment", "on": ["facility_id"],
            "match_where": (
                "right.due_date <= period_end(left.period) "
                "and (isnull(right.paid_date) or right.paid_date > period_end(left.period) "
                "or right.amount_paid < right.amount_due)"
            ),
            "measures": {"oldest_due": {"min": "due_date"}},
        },
        {
            "name": "mor", "dataset": "restructuring", "on": ["facility_id"],
            "match_where": "notnull(right.moratorium_start)",
            "measures": {"n": {"count": "event_id"}},
        },
    ],
    "expect": "mor.n > 0 or dpd == coalesce(days_between(u.oldest_due, period_end(period)), 0)",
}
RI_38 = {
    "name": "RI-38", "kind": "continuity", "dataset": "snapshot",
    "when_previous": "outstanding_balance > 0 and status == 'active'",
}
RI_39 = {
    "name": "RI-39", "kind": "compare_previous", "dataset": "movement", "key": ["stage"],
    "current": {"where": "line == 'opening'"}, "previous": {"where": "line == 'closing'"},
    "expect": "cur.amount == prev.amount",
}
RI_45 = {"name": "RI-45", "kind": "max_run", "dataset": "snapshot", "cond": "moratorium_flag", "max": 6}
RI_41 = {
    "name": "RI-41", "dataset": "snapshot", "state": "impaired_flag", "from": True, "to": False,
    "when_exists": {"dataset": "restructuring", "on": ["facility_id"],
                    "match_where": "period_of(right.event_date) == left.period"},
    "forbid": True,
}
RI_42 = {
    "name": "RI-42", "dataset": "snapshot", "state": "impaired_flag", "from": True, "to": False,
    "when": "rr_flag", "requires_run": {"cond": "period_paid_in_full and on_revised_terms", "min": 6},
}
RI_44 = {
    "name": "RI-44", "dataset": "snapshot", "state": "ccris_rr_flag", "from": True, "to": False,
    "when": "segment == 'retail'", "requires_run": {"cond": "period_paid_in_full", "min": 12},
    "effective_from": "2024-12-05",
}
RI_05 = {
    "name": "RI-05", "expression": "not (dpd > 90) or impaired_flag",
    "source": {"doc": "bnm2022financialreporting", "ref": "BNM/RH/PD 032-13",
               "clause": "FR22-S10.6(a)", "status": "VERIFIED"},
}
RI_11 = {
    "name": "RI-11", "expression": "not (dpd > 30) or stage >= 2", "severity": "soft",
    "override_column": "sicr_override_flag",
    "source": {"doc": "ifrs2014ifrs9", "ref": "MFRS 9", "clause": "MFRS9-5.5.11", "status": "SECONDARY"},
}

PERIODS = {
    "column": "period", "grain": "month",
    "keys": {"snapshot": ["facility_id"], "movement": ["stage", "line"], "gl": ["account"]},
}
DATASETS = {
    "facility": {"format": "parquet", "location": "data/facility/"},
    "gl": {"format": "parquet", "location": "data/gl/"},
    "movement": {"format": "parquet", "location": "data/movement/"},
    "repayment": {"format": "parquet", "location": "data/repayment/"},
    "restructuring": {"format": "parquet", "location": "data/restructuring/"},
}


def full_contract() -> dict[str, Any]:
    return {
        **copy.deepcopy(BASE),
        "datasets": copy.deepcopy(DATASETS),
        "periods": copy.deepcopy(PERIODS),
        "business_rules": [copy.deepcopy(RI_05), copy.deepcopy(RI_11)],
        "aggregate_rules": [copy.deepcopy(RI_27), copy.deepcopy(RI_24)],
        "reconciliation_rules": [copy.deepcopy(r) for r in (RI_28, RI_29, RI_33, RI_34, RI_36)],
        "temporal_rules": [copy.deepcopy(r) for r in (RI_38, RI_39, RI_45)],
        "transition_rules": [copy.deepcopy(r) for r in (RI_41, RI_42, RI_44)],
    }


class TestDesignExamplesLoad:
    @pytest.mark.parametrize(("model", "raw"), [
        (AggregateRule, RI_27), (AggregateRule, RI_24),
        (ReconciliationRule, RI_28), (ReconciliationRule, RI_29), (ReconciliationRule, RI_33),
        (ReconciliationRule, RI_34), (ReconciliationRule, RI_36),
        (TemporalRule, RI_38), (TemporalRule, RI_39), (TemporalRule, RI_45),
        (TransitionRule, RI_41), (TransitionRule, RI_42), (TransitionRule, RI_44),
        (BusinessRule, RI_05), (BusinessRule, RI_11),
    ], ids=lambda v: v if isinstance(v, str) else getattr(v, "__name__", None) or v.get("name"))
    def test_example_loads(self, model, raw):
        rule = model.model_validate(raw)
        assert rule.name == raw["name"]

    def test_transition_from_and_to_keep_falsy_values(self):
        rule = TransitionRule.model_validate(RI_41)
        assert rule.from_ is True
        assert rule.to is False
        assert rule.forbid is True

    def test_transition_accepts_the_python_field_name(self):
        raw = {k: v for k, v in RI_41.items() if k != "from"} | {"from_": True}
        assert TransitionRule.model_validate(raw).from_ is True

    def test_ri_27_details(self):
        rule = AggregateRule.model_validate(RI_27)
        assert rule.effective_from == dt.date(2023, 1, 1)
        assert rule.measures["rr"].function == "sum"
        assert rule.measures["rr"].column == "amount"
        assert rule.group_by == ["period"]

    def test_ri_28_tolerance(self):
        rule = ReconciliationRule.model_validate(RI_28)
        assert rule.tolerance == ToleranceSpec(abs=0.0, round=2)

    def test_ri_39_row_filters(self):
        rule = TemporalRule.model_validate(RI_39)
        assert rule.current.where == "line == 'opening'"
        assert rule.previous.where == "line == 'closing'"

    def test_allowed_transitions_alone_is_valid(self):
        rule = TransitionRule.model_validate(
            {"name": "t", "state": "stage", "allowed_transitions": [[1, 2], [2, 3]]},
        )
        assert rule.allowed_transitions == [(1, 2), (2, 3)]

    def test_allowed_transitions_may_be_empty(self):
        rule = TransitionRule.model_validate({"name": "t", "state": "stage", "allowed_transitions": []})
        assert rule.allowed_transitions == []

    def test_requires_alone_is_valid(self):
        rule = TransitionRule.model_validate(
            {"name": "t", "state": "s", "from": 1, "to": 2, "requires": "paid"},
        )
        assert rule.requires == "paid"


class TestFullContract:
    def test_loads(self):
        contract = DataContract.model_validate(full_contract())
        assert set(contract.datasets) == set(DATASETS)
        assert contract.periods == PeriodsSpec.model_validate(PERIODS)
        assert len(contract.aggregate_rules) == 2
        assert len(contract.reconciliation_rules) == 5
        assert len(contract.temporal_rules) == 3
        assert len(contract.transition_rules) == 3

    def test_context_rules_order(self):
        contract = DataContract.model_validate(full_contract())
        names = [r.name for r in contract.context_rules]
        assert names == [
            "RI-27", "RI-24",
            "RI-28", "RI-29", "RI-33", "RI-34", "RI-36",
            "RI-38", "RI-39", "RI-45",
            "RI-41", "RI-42", "RI-44",
        ]

    def test_context_rules_exclude_business_rules(self):
        contract = DataContract.model_validate(full_contract())
        assert all(not isinstance(r, BusinessRule) for r in contract.context_rules)
        assert all(isinstance(r, RuleMeta) for r in contract.context_rules)

    def test_all_rules_pairs_start_with_business_rules(self):
        contract = DataContract.model_validate(full_contract())
        pairs = contract.all_rules
        assert [(s, r.name) for s, r in pairs[:2]] == [("business_rules", "RI-05"), ("business_rules", "RI-11")]
        assert [s for s, _ in pairs] == (
            ["business_rules"] * 2 + ["aggregate_rules"] * 2 + ["reconciliation_rules"] * 5
            + ["temporal_rules"] * 3 + ["transition_rules"] * 3
        )
        assert len(pairs) == 15

    def test_empty_sections_by_default(self):
        contract = DataContract.model_validate(BASE)
        assert contract.context_rules == []
        assert contract.all_rules == []
        assert contract.datasets == {}
        assert contract.periods is None


def _with(section: str, rule: dict[str, Any]) -> dict[str, Any]:
    return {**copy.deepcopy(BASE), section: [rule]}


def _without(raw: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {k: v for k, v in raw.items() if k not in keys}


class TestRejections:
    @pytest.mark.parametrize(("model", "raw", "fragment"), [
        # measures
        (MeasureSpec, {"sum": "a", "count": "b"}, "exactly one of"),
        (MeasureSpec, {"where": "a > 1"}, "exactly one of"),
        (MeasureSpec, {"sum": "a b"}, "not a valid column"),
        (MeasureSpec, {"sum": "a", "where": "__import__('os').system('x')"}, "only these functions"),
        # aggregate
        (AggregateRule, {"name": "r"}, "give measures and expect, or unique"),
        (AggregateRule, {"name": "r", "measures": {"m": {"sum": "a"}}}, "give measures and expect, or unique"),
        (AggregateRule, {"name": "r", "unique": ["a"], "expect": "m > 1"}, "unique cannot be combined"),
        (AggregateRule, {"name": "r", "unique": []}, "unique needs at least one column"),
        (AggregateRule, {"name": "r", "group_by": ["a b"], "measures": {"m": {"sum": "a"}}, "expect": "m > 1"},
         "not a valid column or dataset name"),
        (AggregateRule, {"name": "r", "measures": {"m": {"sum": "a"}}, "expect": "__import__('os').system('x')"},
         "only these functions"),
        # reconciliation
        (ReconciliationRule, _without(RI_28, "right"), "needs left and right"),
        (ReconciliationRule,
         {**RI_28, "left": {"dataset": "snapshot"}}, "needs left and right, each with one measure"),
        (ReconciliationRule,
         {**RI_29, "sides": {"s": RI_29["sides"]["s"]}}, "needs at least two sides and expect"),
        (ReconciliationRule, _without(RI_29, "expect"), "needs at least two sides and expect"),
        (ReconciliationRule, _without(RI_33, "on"), "needs left, right and on"),
        (ReconciliationRule, _without(RI_36, "lookups"), "needs left, lookups and expect"),
        (ReconciliationRule,
         {**RI_36, "lookups": [RI_36["lookups"][0], {**RI_36["lookups"][1], "name": "u"}]},
         "lookup names must be unique"),
        (ReconciliationRule, {**RI_28, "override_column": "flag", "severity": "soft"},
         "override_column applies to rows"),
        (ReconciliationRule, {**RI_33, "match_where": "x ** 2 > 1"}, "not allowed"),
        (ReconciliationRule, {**RI_36, "expect": "len(x) > 1"}, "only these functions"),
        # temporal
        (TemporalRule, _without(RI_39, "expect"), "needs expect"),
        (TemporalRule, _without(RI_45, "max"), "needs cond and max"),
        (TemporalRule, _without(RI_45, "cond"), "needs cond and max"),
        (TemporalRule, {**RI_45, "cond": "f(x)"}, "only these functions"),
        (TemporalRule, {**RI_38, "when_previous": "x is None"}, "not allowed"),
        # transition
        (TransitionRule, _without(RI_41, "from"), "needs from and to"),
        (TransitionRule, _without(RI_41, "forbid"), "needs forbid, requires or requires_run"),
        (TransitionRule, {**RI_41, "allowed_transitions": [[True, False]], "from": None, "to": None},
         "cannot be combined"),
        (TransitionRule, {"name": "t", "state": "s", "allowed_transitions": [[1, 2]], "forbid": True},
         "cannot be combined"),
        (TransitionRule, {**RI_42, "requires_run": {"cond": "paid", "min": 0}}, "greater than or equal to 1"),
        (TransitionRule, {**RI_42, "when": "__import__('os').system('x')"}, "only these functions"),
        (TransitionRule, {**RI_41, "requires": "a ** 2"}, "not allowed"),
        # rule metadata
        (AggregateRule, {**RI_24, "override_column": "flag"}, "needs severity: soft"),
        (BusinessRule, {"name": "r", "expression": "a > 1", "override_column": "flag"},
         "needs severity: soft"),
        (AggregateRule, {**RI_27, "effective_from": "2024-06-01", "effective_to": "2024-05-31"},
         "effective_to is before effective_from"),
        (AggregateRule, {**RI_24, "source": {"doc": "d", "status": "MAYBE"}}, "status"),
        (AggregateRule, {**RI_24, "tolerance": {"abs": -1}}, "greater than or equal to 0"),
        (AggregateRule, {**RI_24, "tolerance": {"round": 11}}, "less than or equal to 10"),
        (AggregateRule, {**RI_24, "severity": "medium"}, "severity"),
    ])
    def test_rule_is_rejected(self, model, raw, fragment):
        with pytest.raises(ValidationError, match=fragment):
            model.model_validate(raw)

    def test_equal_to_the_boundary_dates_is_fine(self):
        rule = AggregateRule.model_validate(
            {**RI_24, "effective_from": "2024-06-01", "effective_to": "2024-06-01"},
        )
        assert rule.effective_from == rule.effective_to

    def test_soft_rule_may_name_an_override_column(self):
        rule = AggregateRule.model_validate({**RI_24, "severity": "soft", "override_column": "ovr"})
        assert rule.override_column == "ovr"

    def test_reconciliation_rule_unknown_kind(self):
        with pytest.raises(ValidationError, match="kind"):
            ReconciliationRule.model_validate({**RI_28, "kind": "between"})

    def test_contract_rejects_snapshot_in_datasets(self):
        raw = {**copy.deepcopy(BASE), "datasets": {"snapshot": {"format": "parquet", "location": "x"}}}
        with pytest.raises(ValidationError, match="primary dataset"):
            DataContract.model_validate(raw)

    def test_contract_rejects_a_bad_dataset_name(self):
        raw = {**copy.deepcopy(BASE), "datasets": {"my gl": {"format": "parquet", "location": "x"}}}
        with pytest.raises(ValidationError, match="not a valid column or dataset name"):
            DataContract.model_validate(raw)

    def test_contract_rejects_the_same_rule_name_in_two_sections(self):
        raw = {**copy.deepcopy(BASE), "aggregate_rules": [{**RI_24, "name": "dup"}],
               "temporal_rules": [{**RI_45, "name": "dup"}]}
        with pytest.raises(ValidationError, match="rule names must be unique"):
            DataContract.model_validate(raw)

    def test_contract_rejects_the_same_rule_name_twice_in_a_section(self):
        raw = {**copy.deepcopy(BASE), "aggregate_rules": [RI_24, RI_24]}
        with pytest.raises(ValidationError, match="rule names must be unique"):
            DataContract.model_validate(raw)

    def test_contract_rejects_a_bad_rule_inside_a_section(self):
        with pytest.raises(ValidationError, match="needs left and right"):
            DataContract.model_validate(_with("reconciliation_rules", _without(RI_28, "right")))

    def test_periods_reject_a_bad_column(self):
        with pytest.raises(ValidationError, match="not a valid column"):
            PeriodsSpec.model_validate({"column": "a b"})

    def test_periods_reject_another_grain(self):
        with pytest.raises(ValidationError, match="grain"):
            PeriodsSpec.model_validate({"grain": "fortnight"})


class TestRuleSources:
    def test_one_mapping_is_a_one_item_list(self):
        rule = BusinessRule.model_validate(RI_05)
        assert len(rule.sources) == 1
        assert rule.sources[0].clause == "FR22-S10.6(a)"
        assert rule.sources[0].status is SourceStatus.VERIFIED

    def test_a_list_of_two(self):
        raw = {**RI_24, "source": [
            {"doc": "d1", "status": "VERIFIED"},
            {"doc": "d2", "status": "INFERRED"},
        ]}
        sources = AggregateRule.model_validate(raw).sources
        assert [s.doc for s in sources] == ["d1", "d2"]

    def test_absent_is_an_empty_list(self):
        assert AggregateRule.model_validate(RI_24).sources == []

    def test_source_fields(self):
        source = RuleSource.model_validate(
            {"doc": "d", "ref": "r", "clause": "c", "status": "SECONDARY",
             "version_date": "2024-01-31", "quote_sha256": "ab"},
        )
        assert source.version_date == dt.date(2024, 1, 31)

    def test_unverified_num_status(self):
        assert SourceStatus("UNVERIFIED-NUM") is SourceStatus.UNVERIFIED_NUM
        assert SourceStatus.UNVERIFIED_NUM.value == "UNVERIFIED-NUM"
        rule = AggregateRule.model_validate({**RI_24, "source": {"doc": "d", "status": "UNVERIFIED-NUM"}})
        assert rule.sources[0].status is SourceStatus.UNVERIFIED_NUM

    def test_source_needs_doc_and_status(self):
        with pytest.raises(ValidationError):
            RuleSource.model_validate({"status": "VERIFIED"})
        with pytest.raises(ValidationError):
            RuleSource.model_validate({"doc": "d"})


class TestMeasureSpec:
    def test_count_star(self):
        measure = MeasureSpec(count="*")
        assert measure.function == "count"
        assert measure.column == "*"

    def test_star_only_for_count(self):
        with pytest.raises(ValidationError, match="not a valid column"):
            MeasureSpec(sum="*")

    @pytest.mark.parametrize("function", ["sum", "count", "min", "max"])
    def test_each_function(self, function):
        measure = MeasureSpec.model_validate({function: "amount", "where": "stage == 3"})
        assert measure.function == function
        assert measure.column == "amount"


class TestUnknownKeysStillWarn:
    def test_extra_key_on_an_aggregate_rule_warns(self):
        raw = _with("aggregate_rules", {**RI_24, "notes": "x"})
        with pytest.warns(UnknownContractKeyWarning, match=r"AggregateRule: unknown key\(s\) \['notes'\]"):
            DataContract.model_validate(raw)

    def test_extra_key_on_a_nested_measure_warns(self):
        rule = {**RI_27, "measures": {"m": {"sum": "amount", "colour": "red"}}, "expect": "m > 0"}
        with pytest.warns(UnknownContractKeyWarning, match="colour"):
            DataContract.model_validate(_with("aggregate_rules", rule))

    def test_misspelt_required_key_warns_and_fails(self):
        rule = {"name": "r", "measures": {"m": {"sum": "a"}}, "expcet": "m > 1"}
        with pytest.warns(UnknownContractKeyWarning, match="expcet"), pytest.raises(ValidationError):
            DataContract.model_validate(_with("aggregate_rules", rule))


class TestYamlOnKey:
    """YAML 1.1 parses a bare `on:` key as the boolean True."""

    def test_bare_on_key_loads_from_yaml(self):
        import yaml

        from akad.models.contract import ReconciliationRule

        raw = yaml.safe_load(
            "name: RI-33\n"
            "kind: exists\n"
            "left: {dataset: snapshot, where: rr_flag}\n"
            "right: {dataset: restructuring}\n"
            "on: [facility_id]\n"
        )
        assert True in raw  # what PyYAML hands over
        assert ReconciliationRule.model_validate(raw).on == ["facility_id"]

    def test_bare_on_key_in_nested_lookup_and_when_exists(self):
        import yaml

        from akad.models.contract import ExistsSpec, LookupSpec

        lookup = yaml.safe_load("name: u\ndataset: repayment\non: [facility_id]\nmeasures: {n: {count: '*'}}\n")
        assert LookupSpec.model_validate(lookup).on == ["facility_id"]
        exists = yaml.safe_load("dataset: restructuring\non: [facility_id]\n")
        assert ExistsSpec.model_validate(exists).on == ["facility_id"]
