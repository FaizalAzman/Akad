"""Issue #51: the differ compares every contract field.

The first test is the guard against new fields being missed: it walks the
contract model and fails for any field the classification table in
akad.differ does not cover.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar, get_args

import pytest
from pydantic import BaseModel

from akad import differ
from akad.contract_loader import load_contract
from akad.differ import DiffSeverity, diff_contracts
from akad.models.contract import DataContract
from tests.conftest import make_contract

B, NB = DiffSeverity.BREAKING, DiffSeverity.NON_BREAKING
ROOT = Path(__file__).resolve().parents[2]


def _model_in(annotation: Any) -> type[BaseModel] | None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for arg in get_args(annotation):
        found = _model_in(arg)
        if found is not None:
            return found
    return None


def _field_patterns(cls: type[BaseModel], prefix: str = "") -> list[str]:
    """Every field path of *cls*, descending where the table says the differ descends."""
    out: list[str] = []
    for name, info in cls.model_fields.items():
        path = f"{prefix}{info.alias or name}"
        out.append(path)
        policy = differ._POLICY.get(path)
        nested = _model_in(info.annotation)
        if isinstance(policy, differ._Section):
            assert nested is not None, f"{path} is a _Section but holds no model"
            out += _field_patterns(nested, f"{path}.")
        elif isinstance(policy, differ._Keyed):
            assert nested is not None, f"{path} is _Keyed but holds no model"
            out += _field_patterns(nested, f"{path}.*.")
    return out


def _diff(old: dict[str, Any], new: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(e.severity, e.path, e.message) for e in diff_contracts(_c(**old), _c(**new))]


def _c(**extra: Any) -> DataContract:
    raw: dict[str, Any] = {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "x", "email": "x@example.com"}},
        "dataset": {"format": "parquet", "location": "x.parquet"},
    }
    raw.update(extra)
    return DataContract.model_validate(raw)


class TestTableCoversTheModel:
    def test_every_contract_field_has_a_diff_policy(self):
        missing = [p for p in _field_patterns(DataContract) if p not in differ._POLICY]
        assert not missing, (
            f"contract field(s) {missing} have no entry in akad.differ._POLICY. Add one, saying "
            f"whether a change is breaking (loosens a guarantee) or not"
        )

    def test_table_has_no_entries_for_fields_that_do_not_exist(self):
        assert set(differ._POLICY) - set(_field_patterns(DataContract)) == set()

    def test_a_field_missing_from_the_table_is_still_reported_as_breaking(self, monkeypatch):
        monkeypatch.delitem(differ._POLICY, "volume.scope")
        entries = _diff({"volume": {"scope": "filtered"}}, {"volume": {}})
        assert entries == [(B, "volume.scope",
                            "changed; this field has no diff classification, so the change is treated as breaking")]

    @pytest.mark.parametrize("name", ["example_financing_book.yaml", "example_transactions.yaml"])
    def test_full_example_contract_has_no_changes_against_itself(self, name):
        c = load_contract(ROOT / "contracts" / name)
        assert diff_contracts(c, c) == []
        assert diff_contracts(c, DataContract.model_validate(c.model_dump(by_alias=True))) == []


class TestVolume:
    def test_drop_limit_removed_is_breaking(self):
        assert _diff({"volume": {"max_drop_percentage": 5}}, {"volume": {}}) == [
            (B, "volume.max_drop_percentage", "removed constraint (was 5.0)")]

    def test_drop_limit_lowered_is_non_breaking(self):
        assert _diff({"volume": {"max_drop_percentage": 50}}, {"volume": {"max_drop_percentage": 5}}) == [
            (NB, "volume.max_drop_percentage", "changed from 50.0 to 5.0")]

    def test_spike_limit_raised_is_breaking(self):
        assert _diff({"volume": {"max_spike_percentage": 5}}, {"volume": {"max_spike_percentage": 500}}) == [
            (B, "volume.max_spike_percentage", "changed from 5.0 to 500.0")]

    def test_scope_change_is_breaking_either_way(self):
        assert _diff({"volume": {"min_rows": 1, "scope": "filtered"}}, {"volume": {"min_rows": 1}}) == [
            (B, "volume.scope", "changed from 'filtered' to 'full'")]
        assert _diff({"volume": {"min_rows": 1}}, {"volume": {"min_rows": 1, "scope": "filtered"}})[0][0] == B

    def test_adding_a_volume_section_is_non_breaking_whatever_it_holds(self):
        entries = _diff({}, {"volume": {"min_rows": 1, "scope": "filtered", "max_drop_percentage": 5}})
        assert {(s, p) for s, p, _ in entries} == {
            (NB, "volume.min_rows"), (NB, "volume.scope"), (NB, "volume.max_drop_percentage")}


class TestFreshness:
    BASE: ClassVar[dict[str, Any]] = {"max_age_hours": 1, "check_column": "a"}

    def test_check_column_changed_is_breaking(self):
        assert _diff({"freshness": self.BASE}, {"freshness": {**self.BASE, "check_column": "b"}}) == [
            (B, "freshness.check_column", "changed from 'a' to 'b'")]

    def test_future_skew_raised_is_breaking_and_lowered_is_not(self):
        raised = _diff({"freshness": self.BASE}, {"freshness": {**self.BASE, "max_future_skew_minutes": 1e5}})
        assert raised == [(B, "freshness.max_future_skew_minutes", "changed from 5.0 to 100000.0")]
        lowered = _diff({"freshness": self.BASE}, {"freshness": {**self.BASE, "max_future_skew_minutes": 1}})
        assert lowered[0][0] == NB

    def test_timezone_added_or_changed_is_breaking(self):
        assert _diff({"freshness": self.BASE}, {"freshness": {**self.BASE, "timezone": "Asia/Tokyo"}}) == [
            (B, "freshness.timezone", "set to 'Asia/Tokyo'")]

    def test_adding_freshness_with_a_wide_skew_is_non_breaking(self):
        entries = _diff({}, {"freshness": {**self.BASE, "max_future_skew_minutes": 60}})
        assert entries and all(s == NB for s, _, _ in entries)

    def test_removing_freshness_reports_only_the_fields_it_set(self):
        assert [(s, p) for s, p, _ in _diff({"freshness": self.BASE}, {})] == [
            (B, "freshness.max_age_hours"), (B, "freshness.check_column")]


class TestColumns:
    @staticmethod
    def _col(**over: Any) -> dict[str, Any]:
        return {"schema": {"columns": [{"name": "t", "type": "timestamp", **over}]}}

    def test_timezone_aware_removed_is_breaking(self):
        assert _diff(self._col(timezone_aware=True), self._col()) == [
            (B, "schema.columns.t.timezone_aware", "removed constraint (was True)")]

    def test_timezone_aware_flipped_is_breaking(self):
        assert _diff(self._col(timezone_aware=True), self._col(timezone_aware=False))[0][0] == B

    def test_timezone_aware_added_is_non_breaking(self):
        assert _diff(self._col(), self._col(timezone_aware=True))[0][0] == NB

    def test_description_change_is_non_breaking(self):
        assert _diff(self._col(description="a"), self._col(description="b")) == [
            (NB, "schema.columns.t.description", "changed from 'a' to 'b'")]

    def test_removing_the_schema_removes_each_column(self):
        assert _diff({"schema": {"columns": [{"name": "a", "type": "string"}]}}, {}) == [
            (B, "schema.columns.a", "column removed")]


class TestOnError:
    def test_fail_to_warn_is_breaking(self):
        assert _diff({"on_error": "fail"}, {"on_error": "warn"}) == [
            (B, "on_error", "changed from 'fail' to 'warn'")]

    def test_warn_to_fail_is_non_breaking(self):
        assert _diff({"on_error": "warn"}, {"on_error": "fail"})[0][0] == NB

    def test_unset_falls_back_to_on_breach(self):
        # Unset on_error follows on_breach: fail. Setting it to warn loosens the gate.
        assert _diff({"on_breach": "fail"}, {"on_breach": "fail", "on_error": "warn"}) == [
            (B, "on_error", "changed from None to 'warn' (in effect: 'fail' -> 'warn')")]
        assert _diff({"on_breach": "warn"}, {"on_breach": "warn", "on_error": "warn"})[0][0] == NB
        assert _diff({"on_error": "fail", "on_breach": "warn"}, {"on_breach": "warn"})[0][0] == B


class TestDatasets:
    GL: ClassVar[dict[str, Any]] = {"format": "parquet", "location": "a"}

    def test_change_inside_an_auxiliary_dataset_is_reported(self):
        assert _diff({"datasets": {"gl": self.GL}}, {"datasets": {"gl": {**self.GL, "location": "b"}}}) == [
            (B, "datasets.gl.location", "changed from 'a' to 'b'")]

    @pytest.mark.parametrize(("field", "value"), [
        ("format", "iceberg"), ("table_name", "t"), ("partition_column", "p"), ("catalog_name", "c"),
    ])
    def test_every_dataset_field_is_compared(self, field, value):
        entries = _diff({"datasets": {"gl": self.GL}}, {"datasets": {"gl": {**self.GL, field: value}}})
        assert [(s, p) for s, p, _ in entries] == [(B, f"datasets.gl.{field}")]

    def test_connection_string_change_is_breaking_and_hides_values(self):
        old = {"dataset": {"format": "sql", "table_name": "t", "connection_string": "sqlite:///prod.db"}}
        new = {"dataset": {"format": "sql", "table_name": "t", "connection_string": "sqlite:///test.db"}}
        assert _diff(old, new) == [(B, "dataset.connection_string", "changed (values not shown)")]

    def test_catalog_properties_values_are_hidden(self):
        old = {"datasets": {"gl": {**self.GL, "catalog_properties": {"token": "s3cret"}}}}
        new = {"datasets": {"gl": {**self.GL, "catalog_properties": {"token": "other"}}}}
        entries = _diff(old, new)
        assert entries == [(B, "datasets.gl.catalog_properties", "changed (values not shown)")]


class TestQualityRulesOnOneColumn:
    @staticmethod
    def _q(*rules: dict[str, Any]) -> dict[str, Any]:
        return {"quality": [{"column": "a", **r} for r in rules]}

    def test_removing_the_second_rule_is_breaking(self):
        assert _diff(self._q({"max_null_percentage": 0}, {"min_value": 0}), self._q({"max_null_percentage": 0})) == [
            (B, "quality.a[2]", "quality rule removed")]

    def test_removing_the_first_rule_reports_that_rule_only(self):
        assert _diff(self._q({"max_null_percentage": 0}, {"min_value": 0}), self._q({"min_value": 0})) == [
            (B, "quality.a[1]", "quality rule removed")]

    def test_reordering_rules_is_no_change(self):
        assert _diff(self._q({"max_null_percentage": 0}, {"min_value": 0}),
                     self._q({"min_value": 0}, {"max_null_percentage": 0})) == []

    def test_loosening_one_of_two_rules_is_breaking(self):
        assert _diff(self._q({"max_null_percentage": 0}, {"min_value": 0}),
                     self._q({"max_null_percentage": 0}, {"min_value": -5})) == [
            (B, "quality.a[2].min_value", "changed from 0.0 to -5.0")]

    def test_adding_a_second_rule_is_non_breaking(self):
        assert _diff(self._q({"max_null_percentage": 0}), self._q({"max_null_percentage": 0}, {"min_value": 0})) == [
            (NB, "quality.a[2]", "quality rule added")]


class TestOtherFields:
    def test_metadata_and_consumers_are_reported_as_non_breaking(self):
        old = {"consumers": [{"team": "risk", "email": "r@example.com"}]}
        new = {"metadata": {"name": "t", "version": "1.1.0", "owner": {"team": "x", "email": "x@example.com"}},
               "consumers": [{"team": "risk", "email": "r2@example.com"}, {"team": "fin", "email": "f@example.com"}]}
        assert _diff(old, new) == [
            (NB, "metadata.version", "changed from '1.0.0' to '1.1.0'"),
            (NB, "consumers.fin", "consumer added"),
            (NB, "consumers.risk.email", "changed from 'r@example.com' to 'r2@example.com'"),
        ]

    def test_periods_grain_changed_is_breaking(self):
        assert _diff({"periods": {"grain": "month"}}, {"periods": {"grain": "quarter"}}) == [
            (B, "periods", "period definition changed")]

    def test_business_rule_description_is_non_breaking_and_tolerance_breaking(self):
        rule = {"name": "r", "expression": "amount > 0"}
        assert _diff({"business_rules": [rule]}, {"business_rules": [{**rule, "description": "d"}]}) == [
            (NB, "business_rules.r", "description changed")]
        assert _diff({"business_rules": [rule]}, {"business_rules": [{**rule, "tolerance": {"abs": 1}}]}) == [
            (B, "business_rules.r", "enforcement changed: tolerance")]

    def test_make_contract_helper_contracts_still_diff_cleanly(self):
        c = make_contract(schema_columns=[{"name": "id", "type": "string"}], volume={"min_rows": 1})
        assert diff_contracts(c, c) == []
