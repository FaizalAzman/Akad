"""Contracts written before the aggregate, reconciliation, temporal and
transition rules existed load unchanged and give identical results.

The golden files in tests/fixtures/golden were captured from the original code
before any of these rules were added. The result golden file gained the
result-format fields of #52 (schema_version, run_id, duration_ms,
clause_counts), and #87 replaced the display strings in each clause's
expected/observed with structured values; result format 1.1 (#58) added the
WARN count to clause_counts. Status and message of every clause are unchanged.
"""
from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest

from akad import engine
from akad.contract_loader import load_contract
from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus
from tests.conftest import make_contract

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "tests" / "fixtures" / "golden"

NEW_TOP_LEVEL_KEYS = (
    "datasets", "periods", "aggregate_rules", "reconciliation_rules", "temporal_rules", "transition_rules",
)
NEW_RULE_KEYS = (
    "source", "severity", "override_column", "effective_from", "effective_to", "tolerance",
    "on_fail", "max_violations", "max_violation_percentage",
)

CONTRACT_GOLDEN = [
    ("tests/fixtures/contracts/valid_transactions.yaml", "valid_transactions.contract.json"),
    ("contracts/example_transactions.yaml", "example_transactions.contract.json"),
]


class TestContractDumpsAreUnchanged:
    @pytest.mark.parametrize(("contract_path", "golden"), CONTRACT_GOLDEN)
    def test_dump_equals_golden(self, contract_path, golden):
        contract = load_contract(ROOT / contract_path)
        expected = json.loads((GOLDEN / golden).read_text(encoding="utf-8"))
        assert contract.model_dump(by_alias=True, mode="json") == expected

    @pytest.mark.parametrize("golden", [g for _, g in CONTRACT_GOLDEN])
    def test_golden_has_no_new_keys(self, golden):
        expected = json.loads((GOLDEN / golden).read_text(encoding="utf-8"))
        assert not set(NEW_TOP_LEVEL_KEYS) & set(expected)


def _legacy_contract():
    return load_contract(ROOT / "tests/fixtures/contracts/valid_transactions.yaml")


def _legacy_frame() -> pd.DataFrame:
    return pd.DataFrame({
        "transaction_id": ["T1", "T2", "T2", "T4"],
        "amount": [100.0, 200.0, None, 400.0],
        "currency_code": ["MYR", "JPY", "USD", "SGD"],
        "status": ["COMPLETED", "PENDING", "COMPLETED", None],
    })


def _legacy_contract_with_rules():
    contract = _legacy_contract()
    raw = contract.model_dump(by_alias=True)
    raw["business_rules"] = [
        {"name": "completed_has_amount", "expression": "status != 'COMPLETED' or amount > 150",
         "description": "completed transactions are above 150"},
        {"name": "broken_rule", "expression": "no_such_column > 1"},
    ]
    return type(contract).model_validate(raw)


def _golden_result() -> dict:
    """The golden validation result, adjusted for the installed pandas.

    It was captured on pandas 3, which reports text columns as dtype "str";
    pandas 2 reports the same columns as "object". Nothing else differs.
    """
    expected = json.loads((GOLDEN / "valid_transactions.result.json").read_text(encoding="utf-8"))
    if int(pd.__version__.split(".")[0]) < 3:
        for clause in expected["clause_results"]:
            if clause["clause_type"] == "schema.column_type" and clause["observed"] == {"dtype": "str"}:
                clause["observed"] = {"dtype": "object"}
    return expected


def _stable(data: dict) -> dict:
    """*data* with the two fields that differ per run checked and blanked."""
    assert re.fullmatch(r"[0-9a-f]{32}", data["run_id"])
    assert data["duration_ms"] >= 0
    return {**data, "run_id": None, "duration_ms": None}


class TestValidationResultIsUnchanged:
    def test_result_equals_golden(self):
        contract = _legacy_contract_with_rules()
        result = engine.validate_dataframe(
            _legacy_frame(), contract, _now=datetime(2026, 1, 1, tzinfo=UTC),
        )
        expected = _golden_result()
        assert _stable(result.to_dict()) == expected


class TestNothingNewInALegacyDump:
    def test_no_new_top_level_keys(self):
        contract = _legacy_contract_with_rules()
        dump = contract.model_dump(by_alias=True)
        assert not set(NEW_TOP_LEVEL_KEYS) & set(dump)

    def test_no_new_rule_keys(self):
        contract = _legacy_contract_with_rules()
        for rule in contract.model_dump(by_alias=True)["business_rules"]:
            assert not set(NEW_RULE_KEYS) & set(rule)

    def test_json_mode_dump_matches(self):
        contract = _legacy_contract_with_rules()
        dump = contract.model_dump(by_alias=True, mode="json")
        assert not set(NEW_TOP_LEVEL_KEYS) & set(dump)
        assert all(not set(NEW_RULE_KEYS) & set(r) for r in dump["business_rules"])

    def test_a_default_valued_new_field_is_still_left_out(self):
        contract = make_contract(business_rules=[{"name": "r", "expression": "a > 1", "severity": "hard"}])
        assert "severity" not in contract.model_dump(by_alias=True)["business_rules"][0]


def _contract_using_new_features() -> DataContract:
    return DataContract.model_validate({
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "new", "version": "1.0.0", "owner": {"team": "t", "email": "e@example.com"}},
        "dataset": {"format": "parquet", "location": "data/snapshot/"},
        "datasets": {"gl": {"format": "parquet", "location": "data/gl/"}},
        "periods": {"column": "period", "grain": "month", "keys": {"snapshot": ["facility_id"]}},
        "business_rules": [{
            "name": "RI-11", "expression": "not (dpd > 30) or stage >= 2",
            "severity": "soft", "override_column": "sicr_override_flag",
            "source": {"doc": "ifrs2014ifrs9", "clause": "MFRS9-5.5.11", "status": "SECONDARY"},
        }],
        "aggregate_rules": [{"name": "RI-24", "dataset": "snapshot", "unique": ["facility_id", "period"]}],
        "reconciliation_rules": [{
            "name": "RI-28", "kind": "equal", "by": ["period"],
            "left": {"dataset": "snapshot", "measure": {"sum": "outstanding_balance"}},
            "right": {"dataset": "gl", "measure": {"sum": "amount"}},
            "tolerance": {"abs": 0.0, "round": 2},
        }],
        "temporal_rules": [{"name": "RI-45", "kind": "max_run", "cond": "moratorium_flag", "max": 6}],
        "transition_rules": [{
            "name": "RI-41", "state": "impaired_flag", "from": True, "to": False, "forbid": True,
            "effective_from": "2024-12-05",
        }],
    })


class TestNewFeaturesStayInTheDump:
    def test_new_sections_are_present(self):
        dump = _contract_using_new_features().model_dump(by_alias=True)
        for key in NEW_TOP_LEVEL_KEYS:
            assert key in dump

    def test_business_rule_keeps_its_new_fields(self):
        rule = _contract_using_new_features().model_dump(by_alias=True)["business_rules"][0]
        assert rule["severity"] == "soft"
        assert rule["override_column"] == "sicr_override_flag"
        assert rule["source"]["doc"] == "ifrs2014ifrs9"

    def test_transition_keeps_the_yaml_key_from(self):
        rule = _contract_using_new_features().model_dump(by_alias=True)["transition_rules"][0]
        assert rule["from"] is True
        assert "from_" not in rule

    def test_round_trip_is_stable(self):
        contract = _contract_using_new_features()
        dump = contract.model_dump(by_alias=True)
        again = DataContract.model_validate(dump)
        assert again.model_dump(by_alias=True) == dump

    def test_round_trip_through_json_mode(self):
        contract = _contract_using_new_features()
        dump = contract.model_dump(by_alias=True, mode="json")
        again = DataContract.model_validate(json.loads(json.dumps(dump)))
        assert again.model_dump(by_alias=True, mode="json") == dump


class TestClauseResultDict:
    def _clause(self, **extra) -> ClauseResult:
        return ClauseResult(
            clause_type="business_rule", clause_target="r", status=ClauseStatus.PASS,
            expected="e", observed="o", message="m", **extra,
        )

    def test_original_six_keys_when_unset(self):
        assert set(self._clause().to_dict()) == {
            "clause_type", "clause_target", "status", "expected", "observed", "message",
        }

    def test_new_keys_when_set(self):
        data = self._clause(
            rule_id="RI-1", source=[{"doc": "d"}], violating_keys=[{"facility_id": "F1"}],
        ).to_dict()
        assert data["rule_id"] == "RI-1"
        assert data["source"] == [{"doc": "d"}]
        assert data["violating_keys"] == [{"facility_id": "F1"}]

    def test_each_new_key_is_independent(self):
        data = self._clause(rule_id="RI-1").to_dict()
        assert "rule_id" in data
        assert "source" not in data
        assert "violating_keys" not in data


class TestDuckDbIsOnlyNeededForNewRules:
    @pytest.fixture(autouse=True)
    def no_duckdb(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "duckdb", None)

    def test_legacy_contract_does_not_need_duckdb(self):
        contract = _legacy_contract_with_rules()
        result = engine.validate_dataframe(
            _legacy_frame(), contract, _now=datetime(2026, 1, 1, tzinfo=UTC),
        )
        expected = _golden_result()
        assert _stable(result.to_dict()) == expected

    def test_new_rule_without_duckdb_is_an_error_not_a_pass(self):
        contract = make_contract()
        raw = contract.model_dump(by_alias=True)
        raw["aggregate_rules"] = [{"name": "RI-24", "dataset": "snapshot", "unique": ["transaction_id"]}]
        contract = DataContract.model_validate(raw)
        result = engine.validate_dataframe(_legacy_frame(), contract, _now=datetime(2026, 1, 1, tzinfo=UTC))

        clause = next(c for c in result.clause_results if c.clause_target == "RI-24")
        assert clause.status is ClauseStatus.ERROR
        assert "akad-framework[rules]" in clause.message
        assert result.overall_status is OverallStatus.ERROR
        assert result.overall_status is not OverallStatus.COMPLIANT
