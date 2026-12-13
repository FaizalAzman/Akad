"""Regression tests for Issue #47: ``on_error: fail`` is enforced on its own,
also when another clause failed and the overall status is BREACH."""
from __future__ import annotations

import pandas as pd
import pytest
from typer.testing import CliRunner

import akad
from akad import DataContractBreachError, DataContractEvaluationError, DataContractValidator
from akad.cli import app
from akad.models.result import ClauseStatus, OverallStatus
from akad.validators.base import Validator
from tests.conftest import make_contract

FAILING = {"name": "positive", "expression": "x > 0"}
BROKEN = {"name": "broken", "expression": "no_such_col > 0"}

# (on_breach, on_error, with a failing clause) -> exception expected, or None.
# The result always has one errored clause; with a failing clause it is a BREACH,
# without one it is an ERROR.
MATRIX = [
    ("fail", "fail", True, DataContractBreachError),
    ("fail", "warn", True, DataContractBreachError),
    ("warn", "fail", True, DataContractEvaluationError),
    ("warn", "warn", True, None),
    ("fail", "fail", False, DataContractEvaluationError),
    ("fail", "warn", False, None),
    ("warn", "fail", False, DataContractEvaluationError),
    ("warn", "warn", False, None),
]


def _frame(with_fail: bool) -> pd.DataFrame:
    return pd.DataFrame({"id": [1, 2], "x": [-7, 2] if with_fail else [1, 2]})


def _contract(location: str = "/tmp/unused.parquet", *, on_breach="warn", on_error=None, rules=None):
    contract = make_contract(location=location, on_breach=on_breach, business_rules=rules or [FAILING, BROKEN])
    return contract.model_copy(update={"on_error": on_error})


def _run(entry, tmp_path, contract_kwargs, validator_kwargs, with_fail):
    df = _frame(with_fail)
    if entry == "validate":
        path = tmp_path / "data.parquet"
        df.to_parquet(path, index=False)
        contract = _contract(path.as_posix(), **contract_kwargs)
        return DataContractValidator(contract=contract, **validator_kwargs).validate()
    contract = _contract(**contract_kwargs)
    return DataContractValidator(contract=contract, **validator_kwargs).validate_dataframe(df)


@pytest.mark.parametrize("entry", ["validate", "validate_dataframe"])
@pytest.mark.parametrize(("on_breach", "on_error", "with_fail", "expected"), MATRIX)
class TestGatingMatrix:
    def _check(self, entry, tmp_path, contract_kwargs, validator_kwargs, with_fail, expected):
        if expected is None:
            result = _run(entry, tmp_path, contract_kwargs, validator_kwargs, with_fail)
            assert result.overall_status == (OverallStatus.BREACH if with_fail else OverallStatus.ERROR)
            assert [c.clause_target for c in result.errored_clauses] == ["broken"]
            return
        with pytest.raises(expected) as info:
            _run(entry, tmp_path, contract_kwargs, validator_kwargs, with_fail)
        assert type(info.value) is expected
        assert "business_rule.error(broken)" in str(info.value)
        if with_fail:
            assert "business_rule(positive)" in str(info.value)
        else:
            assert "business_rule(positive)" not in str(info.value)

    def test_contract_settings(self, entry, tmp_path, on_breach, on_error, with_fail, expected):
        self._check(entry, tmp_path, {"on_breach": on_breach, "on_error": on_error}, {}, with_fail, expected)

    def test_validator_overrides(self, entry, tmp_path, on_breach, on_error, with_fail, expected):
        # The contract says the opposite; the constructor arguments win.
        flip = {"fail": "warn", "warn": "fail"}
        self._check(
            entry, tmp_path,
            {"on_breach": flip[on_breach], "on_error": flip[on_error]},
            {"on_breach": on_breach, "on_error": on_error},
            with_fail, expected,
        )


class TestMessagesAndDefaults:
    def test_evaluation_error_names_errored_then_failed_clauses(self):
        contract = _contract(on_breach="warn", on_error="fail")
        with pytest.raises(DataContractEvaluationError) as info:
            DataContractValidator(contract=contract).validate_dataframe(_frame(True))
        assert str(info.value) == (
            'Contract "test_contract" could not be evaluated: 1 clause(s) errored: '
            "business_rule.error(broken); 1 clause(s) also failed: business_rule(positive)"
        )
        assert info.value.result.overall_status == OverallStatus.BREACH

    def test_on_error_unset_follows_on_breach_warn(self):
        result = DataContractValidator(contract=_contract(on_breach="warn")).validate_dataframe(_frame(True))
        assert result.overall_status == OverallStatus.BREACH

    def test_on_error_unset_follows_on_breach_fail(self):
        with pytest.raises(DataContractEvaluationError):
            DataContractValidator(contract=_contract(on_breach="fail")).validate_dataframe(_frame(False))

    def test_fail_on_skipped_breach_with_errored_clause(self):
        # A BREACH from fail_on_skipped alone, plus an errored clause from a
        # plug-in validator that raises.
        class Raising(Validator):
            def validate(self, df, contract, reader_last_modified):  # noqa: ARG002
                raise RuntimeError("boom")

        contract = make_contract(
            on_breach="warn", quality=[{"column": "x", "min_value": 0}],
        ).model_copy(update={"on_error": "fail"})
        empty = pd.DataFrame({"id": pd.Series([], dtype="int64"), "x": pd.Series([], dtype="float64")})
        validator = DataContractValidator(contract=contract, fail_on_skipped=True, extra_validators=[Raising()])
        with pytest.raises(DataContractEvaluationError) as info:
            validator.validate_dataframe(empty)
        assert info.value.result.overall_status == OverallStatus.BREACH
        assert "1 clause(s) errored: Raising" in str(info.value)

    def test_redacted_result_and_no_values_in_message(self):
        contract = _contract(on_breach="warn", on_error="fail")
        with pytest.raises(DataContractEvaluationError) as info:
            DataContractValidator(contract=contract, redact_values=True).validate_dataframe(_frame(True))
        assert "-7" not in str(info.value)
        failed = info.value.result.failed_clauses[0]
        assert "-7" not in str(failed.observed) and "-7" not in failed.message

    def test_callback_still_runs_once(self):
        calls = []
        contract = _contract(on_breach="warn", on_error="fail")
        validator = DataContractValidator(contract=contract, on_breach_callback=lambda _c, r: calls.append(r))
        with pytest.raises(DataContractEvaluationError):
            validator.validate_dataframe(_frame(True))
        assert len(calls) == 1


class TestFunctionalApiIsNotGated:
    """``akad.validate`` / ``akad.validate_dataframe`` return the result and
    never raise for on_breach / on_error; only DataContractValidator gates."""

    def test_validate_dataframe(self):
        result = akad.validate_dataframe(_frame(True), _contract(on_breach="fail", on_error="fail"))
        assert result.overall_status == OverallStatus.BREACH
        assert [c.status for c in result.clause_results] == [ClauseStatus.FAIL, ClauseStatus.ERROR]

    def test_validate(self, tmp_path):
        path = tmp_path / "data.parquet"
        _frame(True).to_parquet(path, index=False)
        result = akad.validate(_contract(path.as_posix(), on_breach="fail", on_error="fail"))
        assert result.overall_status == OverallStatus.BREACH
        assert len(result.errored_clauses) == 1


class TestCliExitCode:
    """A result with failed and errored clauses is a BREACH: exit 1, whatever
    on_breach / on_error say, with both lists printed."""

    def _write(self, tmp_path, on_breach, on_error):
        data = tmp_path / "data.parquet"
        _frame(True).to_parquet(data, index=False)
        path = tmp_path / "contract.yaml"
        path.write_text(f"""\
apiVersion: datacontract/v1
kind: DataContract
metadata:
  name: cli_mixed
  version: "1.0.0"
  owner:
    team: Test Team
    email: test@example.com
dataset:
  format: parquet
  location: {data.as_posix()}
on_breach: {on_breach}
on_error: {on_error}
business_rules:
  - name: positive
    expression: "x > 0"
  - name: broken
    expression: "no_such_col > 0"
""")
        return path

    @pytest.mark.parametrize("on_breach", ["warn", "fail"])
    @pytest.mark.parametrize("on_error", ["warn", "fail"])
    @pytest.mark.parametrize("redact", [[], ["--redact"]])
    def test_failed_and_errored_exits_one(self, tmp_path, on_breach, on_error, redact):
        path = self._write(tmp_path, on_breach, on_error)
        result = CliRunner().invoke(app, ["validate", "--contract", str(path), *redact])
        assert result.exit_code == 1, result.output
        assert "BREACH" in result.output
        assert "Failed clauses" in result.output
        assert "Errored clauses" in result.output
        assert "broken" in result.output
