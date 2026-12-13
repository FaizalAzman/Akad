"""Regression tests for Issue #29: redact_result() leaked raw values through
clause messages, errored clauses and the run-level error message."""
from __future__ import annotations

import json

import pandas as pd

from akad import DataContractValidator
from akad.engine import validate_dataframe
from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus
from akad.secrets import REDACTED, redact_result
from tests.conftest import make_contract, make_validation_result

SECRETS = ("INVALID_CCY", "-250.0", "SSN-123-45-6789", "77777.5")


def _leaky_frame() -> pd.DataFrame:
    return pd.DataFrame({
        "sale_id": ["S-1", "S-2", "SSN-123-45-6789", "SSN-123-45-6789"],
        "amount": [10.0, -250.0, 77777.5, 20.0],
        "currency_code": ["MYR", "INVALID_CCY", "USD", "MYR"],
    })


def _leaky_contract() -> DataContract:
    return make_contract(
        schema_columns=[
            {"name": "sale_id", "type": "string"},
            {"name": "amount", "type": "float"},
            {"name": "currency_code", "type": "string", "allowed_values": ["MYR", "USD"]},
        ],
        quality=[
            {"column": "sale_id", "max_duplicate_percentage": 0.0},
            {"column": "amount", "min_value": 0.01, "max_value": 1000.0},
        ],
        business_rules=[{"name": "positive_amount", "expression": "amount > 0"}],
    )


def _rule_contract() -> DataContract:
    return DataContract.model_validate({
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "rules", "version": "1.0.0", "owner": {"team": "t", "email": "e@example.com"}},
        "dataset": {"format": "parquet", "location": "x.parquet"},
        "row_rules": [{"name": "RI-01", "expect": "amount > 0", "key": ["sale_id"]}],
    })


def _all_text(result) -> str:
    return json.dumps(result.to_dict(), default=str)


def _assert_no_secrets(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked: {text}"


class TestFailedClauses:
    def test_raw_result_does_contain_the_values(self):
        # Guards the test itself: the values are there before redaction.
        raw = _all_text(validate_dataframe(_leaky_frame(), _leaky_contract()))
        assert "INVALID_CCY" in raw and "-250.0" in raw

    def test_no_value_survives_in_any_field(self):
        result = validate_dataframe(_leaky_frame(), _leaky_contract())
        assert result.overall_status == OverallStatus.BREACH
        _assert_no_secrets(_all_text(redact_result(result)))

    def test_messages_keep_what_the_contract_says(self):
        red = redact_result(validate_dataframe(_leaky_frame(), _leaky_contract()))
        by_type = {(c.clause_type, c.clause_target): c for c in red.failed_clauses}
        allowed = by_type[("schema.allowed_values", "currency_code")]
        assert allowed.observed == REDACTED
        assert "currency_code" in allowed.message
        assert "['MYR', 'USD']" in allowed.message
        assert "observed values redacted" in allowed.message
        assert "positive_amount" in by_type[("business_rule", "positive_amount")].message

    def test_rule_sections_mask_keys_and_messages(self):
        result = validate_dataframe(_leaky_frame(), _rule_contract())
        assert result.failed_clauses[0].violating_keys == [{"sale_id": "S-2"}]
        red = redact_result(result)
        clause = red.failed_clauses[0]
        assert clause.violating_keys == [{"sale_id": REDACTED}]
        assert clause.rule_id == "RI-01"
        assert "S-2" not in _all_text(red)

    def test_passing_clauses_are_unchanged(self):
        result = validate_dataframe(_leaky_frame(), _leaky_contract())
        red = redact_result(result)
        for before, after in zip(result.clause_results, red.clause_results, strict=True):
            if before.status == ClauseStatus.PASS:
                assert after == before

    def test_input_result_is_not_modified(self):
        result = validate_dataframe(_leaky_frame(), _leaky_contract())
        before = _all_text(result)
        redact_result(result)
        assert _all_text(result) == before


class TestErroredClauses:
    def test_exception_text_is_masked(self):
        res = make_validation_result(
            status=OverallStatus.ERROR,
            clauses=[ClauseResult(
                clause_type="business_rule.error", clause_target="r1", status=ClauseStatus.ERROR,
                expected="expression to evaluate against every row",
                observed="evaluation failed: could not convert string to float: 'SSN-123-45-6789'",
                message="Business rule \"r1\" failed to evaluate: could not convert 'SSN-123-45-6789'",
            )],
        )
        clause = redact_result(res).clause_results[0]
        assert clause.observed == REDACTED
        assert clause.message == 'business_rule.error on "r1" could not be evaluated (details redacted)'
        assert clause.expected == "expression to evaluate against every row"

    def test_errored_business_rule_from_a_real_run(self):
        contract = make_contract(business_rules=[{"name": "bad", "expression": "sale_id > 5"}])
        result = validate_dataframe(_leaky_frame(), contract)
        assert result.errored_clauses
        _assert_no_secrets(_all_text(redact_result(result)))


class TestRunLevelError:
    def test_keeps_akads_prefix_and_drops_exception_text(self):
        res = make_validation_result(status=OverallStatus.ERROR)
        res.error_message = "Failed to read dataset: bad value 'SSN-123-45-6789' in row 3"
        assert redact_result(res).error_message == f"Failed to read dataset: {REDACTED}"

    def test_message_without_prefix_is_masked_whole(self):
        res = make_validation_result(status=OverallStatus.ERROR)
        res.error_message = "SSN-123-45-6789"
        assert redact_result(res).error_message == REDACTED

    def test_none_stays_none(self):
        assert redact_result(make_validation_result()).error_message is None


class TestValidatorCallback:
    def test_callback_receives_a_result_without_values(self):
        seen = []
        DataContractValidator(
            contract=_leaky_contract(), redact_values=True,
            on_breach_callback=lambda _c, r: seen.append(r),
        ).validate_dataframe(_leaky_frame())
        assert seen
        _assert_no_secrets(_all_text(seen[0]))
