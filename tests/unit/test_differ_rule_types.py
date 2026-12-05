"""Tests for the differ's handling of the multi-row rule sections, datasets,
periods and the enforcement fields of business rules."""
from __future__ import annotations

from typing import Any

from akad.differ import DiffSeverity, diff_contracts
from akad.models.contract import DataContract
from tests.conftest import make_contract

_SRC = {"doc": "BNM Policy", "ref": "para 1", "status": "VERIFIED"}


def _with(base: DataContract | None = None, **sections: Any) -> DataContract:
    base = base or make_contract()
    return DataContract.model_validate({**base.model_dump(by_alias=True), **sections})


def _agg(**over: Any) -> dict[str, Any]:
    rule = {
        "name": "agg1", "group_by": ["branch"],
        "measures": {"total": {"sum": "amount"}}, "expect": "total >= 0",
    }
    return {**rule, **over}


def _rec(**over: Any) -> dict[str, Any]:
    rule = {
        "name": "rec1", "kind": "equal",
        "left": {"dataset": "snapshot", "measure": {"sum": "amount"}},
        "right": {"dataset": "gl", "measure": {"sum": "balance"}},
    }
    return {**rule, **over}


def _tmp(**over: Any) -> dict[str, Any]:
    rule = {
        "name": "tmp1", "kind": "continuity", "key": ["id"], "when_previous": "amount > 0",
    }
    return {**rule, **over}


def _trn(**over: Any) -> dict[str, Any]:
    rule = {"name": "trn1", "state": "stage", "from": 1, "to": 3, "forbid": True}
    return {**rule, **over}


_GL = {"gl": {"format": "parquet", "location": "/tmp/gl.parquet"}}

_BUILDERS = {
    "aggregate_rules": _agg, "reconciliation_rules": _rec,
    "temporal_rules": _tmp, "transition_rules": _trn,
}


def _sec(section: str, **over: Any) -> dict[str, Any]:
    out: dict[str, Any] = {section: [_BUILDERS[section](**over)]}
    if section == "reconciliation_rules":
        out["datasets"] = _GL
    return out


def _entry(entries, path):
    return next(e for e in entries if e.path == path)


class TestNoChanges:
    def test_identical_contracts_give_no_entries(self):
        c = _with(**_sec("aggregate_rules"))
        assert diff_contracts(c, c) == []

    def test_contract_without_new_sections_diffs_as_before(self):
        old = make_contract(
            schema_columns=[{"name": "id", "type": "string"}, {"name": "x", "type": "string"}],
            volume={"min_rows": 10},
            business_rules=[{"name": "r", "expression": "id != ''"}],
        )
        new = make_contract(
            schema_columns=[{"name": "id", "type": "string"}],
            volume={"min_rows": 5},
            business_rules=[{"name": "r", "expression": "id != 'x'"}],
        )
        entries = diff_contracts(old, new)
        assert [(e.path, e.severity) for e in entries] == [
            ("schema.columns.x", DiffSeverity.BREAKING),
            ("volume.min_rows", DiffSeverity.BREAKING),
            ("business_rules.r", DiffSeverity.BREAKING),
        ]
        assert entries[2].message == "expression changed from \"id != ''\" to \"id != 'x'\""


class TestRuleSections:
    def test_rule_removed_is_breaking(self):
        for section in _BUILDERS:
            old = _with(**_sec(section))
            new = _with(**({"datasets": _GL} if section == "reconciliation_rules" else {}))
            e = _entry(diff_contracts(old, new), f"{section}.{_BUILDERS[section]()['name']}")
            assert e.severity == DiffSeverity.BREAKING
            assert e.message == "rule removed"

    def test_rule_added_is_non_breaking(self):
        for section in _BUILDERS:
            old = _with(**({"datasets": _GL} if section == "reconciliation_rules" else {}))
            new = _with(**_sec(section))
            e = _entry(diff_contracts(old, new), f"{section}.{_BUILDERS[section]()['name']}")
            assert e.severity == DiffSeverity.NON_BREAKING
            assert e.message == "rule added"

    def test_aggregate_expect_changed_is_breaking(self):
        old = _with(**_sec("aggregate_rules"))
        new = _with(**_sec("aggregate_rules", expect="total >= 10"))
        e = _entry(diff_contracts(old, new), "aggregate_rules.agg1")
        assert e.severity == DiffSeverity.BREAKING
        assert e.message == "definition changed: expect"

    def test_changed_keys_are_listed_sorted(self):
        old = _with(**_sec("aggregate_rules"))
        new = _with(**_sec("aggregate_rules", expect="total >= 10", group_by=["region"]))
        e = _entry(diff_contracts(old, new), "aggregate_rules.agg1")
        assert e.message == "definition changed: expect, group_by"

    def test_tolerance_changed_is_breaking(self):
        old = _with(**_sec("reconciliation_rules", tolerance={"abs": 0.01}))
        new = _with(**_sec("reconciliation_rules", tolerance={"abs": 1.0}))
        e = _entry(diff_contracts(old, new), "reconciliation_rules.rec1")
        assert e.severity == DiffSeverity.BREAKING
        assert e.message == "definition changed: tolerance"

    def test_temporal_key_changed_is_breaking(self):
        old = _with(**_sec("temporal_rules"))
        new = _with(**_sec("temporal_rules", key=["id", "branch"]))
        e = _entry(diff_contracts(old, new), "temporal_rules.tmp1")
        assert e.severity == DiffSeverity.BREAKING
        assert e.message == "definition changed: key"

    def test_transition_effective_from_changed_is_breaking(self):
        old = _with(**_sec("transition_rules", effective_from="2024-01-01"))
        new = _with(**_sec("transition_rules", effective_from="2025-01-01"))
        e = _entry(diff_contracts(old, new), "transition_rules.trn1")
        assert e.severity == DiffSeverity.BREAKING
        assert e.message == "definition changed: effective_from"

    def test_severity_changed_is_breaking(self):
        old = _with(**_sec("aggregate_rules"))
        new = _with(**_sec("aggregate_rules", severity="soft"))
        e = _entry(diff_contracts(old, new), "aggregate_rules.agg1")
        assert e.severity == DiffSeverity.BREAKING
        assert e.message == "definition changed: severity"

    def test_only_source_changed_is_non_breaking(self):
        old = _with(**_sec("aggregate_rules", source=_SRC))
        new = _with(**_sec("aggregate_rules", source={**_SRC, "ref": "para 2"}))
        e = _entry(diff_contracts(old, new), "aggregate_rules.agg1")
        assert e.severity == DiffSeverity.NON_BREAKING
        assert e.message == "source or description changed"

    def test_only_description_changed_is_non_breaking(self):
        old = _with(**_sec("transition_rules", description="a"))
        new = _with(**_sec("transition_rules", description="b"))
        e = _entry(diff_contracts(old, new), "transition_rules.trn1")
        assert e.severity == DiffSeverity.NON_BREAKING
        assert e.message == "source or description changed"

    def test_source_and_definition_changed_is_breaking_only(self):
        old = _with(**_sec("aggregate_rules", source=_SRC))
        new = _with(**_sec("aggregate_rules", expect="total > 5", source=None))
        entries = [e for e in diff_contracts(old, new) if e.path == "aggregate_rules.agg1"]
        assert len(entries) == 1
        assert entries[0].message == "definition changed: expect"


class TestBusinessRuleEnforcement:
    @staticmethod
    def _rule(**over: Any) -> list[dict[str, Any]]:
        return [{"name": "r", "expression": "amount > 0", **over}]

    def test_severity_changed_is_breaking(self):
        old = make_contract(business_rules=self._rule())
        new = make_contract(business_rules=self._rule(severity="soft"))
        e = _entry(diff_contracts(old, new), "business_rules.r")
        assert e.severity == DiffSeverity.BREAKING
        assert e.message == "enforcement changed: severity"

    def test_override_column_changed_is_breaking(self):
        old = make_contract(business_rules=self._rule(severity="soft"))
        new = make_contract(business_rules=self._rule(severity="soft", override_column="ok"))
        e = _entry(diff_contracts(old, new), "business_rules.r")
        assert e.severity == DiffSeverity.BREAKING
        assert e.message == "enforcement changed: override_column"

    def test_effective_dates_changed_is_breaking_and_sorted(self):
        old = make_contract(business_rules=self._rule())
        new = make_contract(business_rules=self._rule(
            effective_from="2024-01-01", effective_to="2025-01-01",
        ))
        e = _entry(diff_contracts(old, new), "business_rules.r")
        assert e.severity == DiffSeverity.BREAKING
        assert e.message == "enforcement changed: effective_from, effective_to"

    def test_only_source_changed_is_non_breaking(self):
        old = make_contract(business_rules=self._rule())
        new = make_contract(business_rules=self._rule(source=_SRC))
        e = _entry(diff_contracts(old, new), "business_rules.r")
        assert e.severity == DiffSeverity.NON_BREAKING
        assert e.message == "source changed"

    def test_expression_change_keeps_original_message(self):
        old = make_contract(business_rules=self._rule())
        new = make_contract(business_rules=self._rule(expression="amount > 1", severity="soft"))
        entries = diff_contracts(old, new)
        assert len(entries) == 1
        assert entries[0].message == "expression changed from 'amount > 0' to 'amount > 1'"


class TestDatasetsAndPeriods:
    def test_dataset_removed_is_breaking(self):
        old = _with(datasets=_GL)
        e = _entry(diff_contracts(old, _with()), "datasets.gl")
        assert e.severity == DiffSeverity.BREAKING
        assert e.message == "dataset removed"

    def test_dataset_added_is_non_breaking(self):
        e = _entry(diff_contracts(_with(), _with(datasets=_GL)), "datasets.gl")
        assert e.severity == DiffSeverity.NON_BREAKING
        assert e.message == "dataset added"

    def test_periods_changed_is_breaking(self):
        old = _with(periods={"column": "period", "keys": {"snapshot": ["id"]}})
        new = _with(periods={"column": "month", "keys": {"snapshot": ["id"]}})
        e = _entry(diff_contracts(old, new), "periods")
        assert e.severity == DiffSeverity.BREAKING
        assert e.message == "period definition changed"

    def test_periods_keys_changed_is_breaking(self):
        old = _with(periods={"keys": {"snapshot": ["id"]}})
        new = _with(periods={"keys": {"snapshot": ["id", "branch"]}})
        assert _entry(diff_contracts(old, new), "periods").message == "period definition changed"

    def test_periods_added_is_non_breaking(self):
        e = _entry(diff_contracts(_with(), _with(periods={"keys": {"snapshot": ["id"]}})), "periods")
        assert e.severity == DiffSeverity.NON_BREAKING
        assert e.message == "period definition added"

    def test_periods_removed_is_breaking(self):
        e = _entry(diff_contracts(_with(periods={"keys": {"snapshot": ["id"]}}), _with()), "periods")
        assert e.severity == DiffSeverity.BREAKING
        assert e.message == "period definition removed"
