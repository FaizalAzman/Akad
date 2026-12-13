"""Regression tests for Issue #42: redaction was bypassed by `akad validate`
output, engine logs and DataContractError.result."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from akad import DataContractValidator
from akad.cli import app
from akad.models.contract import DataContract
from akad.models.result import OverallStatus
from akad.sdk import DataContractBreachError, DataContractError, DataContractEvaluationError
from akad.secrets import REDACTED, redaction_scope, should_redact

runner = CliRunner()

SECRET_KEY = "ACC-SECRET-1"
SECRET_VALUE = "-5.0"
SECRET_PATH = "SECRET-PATH-77"


@pytest.fixture(autouse=True)
def _no_env_redaction(monkeypatch):
    monkeypatch.delenv("AKAD_REDACT_VALUES", raising=False)


def _frame() -> pd.DataFrame:
    return pd.DataFrame({"acct": [SECRET_KEY, "ACC-SECRET-2"], "amount": [-5.0, 10.0]})


def _contract_dict(location: str, on_breach: str = "warn") -> dict:
    return {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "t", "email": "e@example.com"}},
        "dataset": {"format": "parquet", "location": location},
        "on_breach": on_breach,
        "quality": [{"column": "amount", "min_value": 0}],
        "business_rules": [{"name": "pos", "expression": "amount > 0", "key": ["acct"]}],
    }


def _contract(location: str = "x.parquet", on_breach: str = "warn") -> DataContract:
    return DataContract.model_validate(_contract_dict(location, on_breach))


def _missing_location(tmp_path: Path) -> str:
    return (tmp_path / SECRET_PATH / "missing.parquet").as_posix()


def _write_case(tmp_path: Path, *, on_breach: str = "warn", readable: bool = True) -> Path:
    if readable:
        data = tmp_path / "data.parquet"
        _frame().to_parquet(data)
        location = data.as_posix()
    else:
        location = _missing_location(tmp_path)
    path = tmp_path / "contract.json"  # JSON is valid YAML and needs no quoting care
    path.write_text(json.dumps(_contract_dict(location, on_breach)), encoding="utf-8")
    return path


def _assert_clean(text: str) -> None:
    for secret in (SECRET_KEY, SECRET_VALUE, SECRET_PATH):
        assert secret not in text, f"{secret!r} leaked: {text}"


# ─── akad validate output ─────────────────────────────────────────────────────

class TestCliOutput:
    @pytest.mark.parametrize("output", ["json", "text"])
    def test_env_var_redacts_output(self, tmp_path, monkeypatch, output):
        monkeypatch.setenv("AKAD_REDACT_VALUES", "1")
        res = runner.invoke(app, ["validate", "-c", str(_write_case(tmp_path)), "-o", output])
        assert res.exit_code == 1
        _assert_clean(res.output)
        assert REDACTED in res.output

    @pytest.mark.parametrize("output", ["json", "text"])
    def test_redact_flag_redacts_output(self, tmp_path, output):
        res = runner.invoke(app, ["validate", "-c", str(_write_case(tmp_path)), "-o", output, "--redact"])
        assert res.exit_code == 1
        _assert_clean(res.output)

    def test_json_keeps_what_the_contract_says(self, tmp_path):
        res = runner.invoke(app, ["validate", "-c", str(_write_case(tmp_path)), "-o", "json", "--redact"])
        payload = json.loads(res.stdout)
        by_type = {c["clause_type"]: c for c in payload["clause_results"] if c["status"] == "FAIL"}
        assert by_type["quality.min_value"]["observed"] == REDACTED
        assert by_type["quality.min_value"]["clause_target"] == "amount"
        assert by_type["business_rule"]["violating_keys"] == [{"acct": REDACTED}]

    def test_no_redact_flag_overrides_env_var(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AKAD_REDACT_VALUES", "1")
        res = runner.invoke(app, ["validate", "-c", str(_write_case(tmp_path)), "--no-redact"])
        assert SECRET_KEY in res.output

    @pytest.mark.parametrize("output", ["json", "text"])
    def test_default_output_is_unchanged(self, tmp_path, output):
        res = runner.invoke(app, ["validate", "-c", str(_write_case(tmp_path)), "-o", output])
        assert SECRET_KEY in res.output

    @pytest.mark.parametrize("output", ["json", "text"])
    def test_fail_mode_output_is_redacted(self, tmp_path, output):
        # on_breach: fail goes through DataContractError.result.
        res = runner.invoke(
            app, ["validate", "-c", str(_write_case(tmp_path, on_breach="fail")), "-o", output, "--redact"],
        )
        assert res.exit_code == 1
        _assert_clean(res.output)

    @pytest.mark.parametrize("on_breach", ["warn", "fail"])
    @pytest.mark.parametrize("output", ["json", "text"])
    def test_run_level_error_is_redacted(self, tmp_path, monkeypatch, output, on_breach):
        monkeypatch.setenv("AKAD_REDACT_VALUES", "true")
        path = _write_case(tmp_path, readable=False, on_breach=on_breach)
        res = runner.invoke(app, ["validate", "-c", str(path), "-o", output])
        assert res.exit_code == 2
        assert f"Failed to read dataset: {REDACTED}" in res.output
        text = res.output
        if output == "json":
            # The JSON is the full result (#52), so it carries dataset_location,
            # which comes from the contract and is documented as not masked.
            location = json.loads(res.stdout)["dataset_location"]
            assert location == _missing_location(tmp_path)
            text = text.replace(location, "<location>")
        _assert_clean(text)  # covers what the engine logs to stderr as well


# ─── engine and SDK logs ──────────────────────────────────────────────────────

def _run_unreadable(tmp_path: Path, **kwargs):
    return DataContractValidator(contract=_contract(_missing_location(tmp_path)), **kwargs).validate()


class TestLogs:
    def test_error_level_carries_only_akads_prefix_when_redacting(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger="akad")
        result = _run_unreadable(tmp_path, redact_values=True)
        assert SECRET_PATH in result.error_message  # the caller still gets the detail
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors
        for record in errors:
            assert SECRET_PATH not in record.getMessage()
        assert f"message=Failed to read dataset: {REDACTED}" in errors[0].getMessage()

    def test_error_level_keeps_detail_without_redaction(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger="akad")
        _run_unreadable(tmp_path)
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert any(SECRET_PATH in m for m in errors)

    def test_env_var_redacts_debug_detail(self, tmp_path, caplog, monkeypatch):
        monkeypatch.setenv("AKAD_REDACT_VALUES", "1")
        caplog.set_level(logging.DEBUG, logger="akad")
        _run_unreadable(tmp_path)
        assert caplog.records
        _assert_clean(caplog.text)
        assert f"Failed to read dataset: {REDACTED}" in caplog.text

    def test_redact_values_argument_reaches_engine_logs(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger="akad")
        _run_unreadable(tmp_path, redact_values=True)
        _assert_clean(caplog.text)

    def test_redact_values_false_overrides_env_var_in_logs(self, tmp_path, caplog, monkeypatch):
        monkeypatch.setenv("AKAD_REDACT_VALUES", "1")
        caplog.set_level(logging.DEBUG, logger="akad")
        _run_unreadable(tmp_path, redact_values=False)
        assert SECRET_PATH in caplog.text

    def test_failing_callback_is_logged_without_its_text_when_redacting(self, caplog):
        def callback(_contract, _result):
            raise RuntimeError(f"could not post {SECRET_KEY}")

        caplog.set_level(logging.DEBUG, logger="akad")
        DataContractValidator(
            contract=_contract(), redact_values=True, on_breach_callback=callback,
        ).validate_dataframe(_frame())
        warnings = [r for r in caplog.records if "on_breach_callback failed" in r.getMessage()]
        assert len(warnings) == 1
        assert "RuntimeError" in warnings[0].getMessage()
        assert warnings[0].exc_info is None
        _assert_clean(caplog.text)

    def test_failing_callback_keeps_its_text_without_redaction(self, caplog):
        def callback(_contract, _result):
            raise RuntimeError("post failed: 503")

        caplog.set_level(logging.WARNING, logger="akad")
        DataContractValidator(contract=_contract(), on_breach_callback=callback).validate_dataframe(_frame())
        assert "post failed: 503" in caplog.text


# ─── DataContractError.result and the returned result ────────────────────────

class TestExceptionResult:
    def test_breach_error_carries_redacted_result(self):
        with pytest.raises(DataContractBreachError) as info:
            DataContractValidator(contract=_contract(), on_breach="fail", redact_values=True).validate_dataframe(
                _frame()
            )
        _assert_clean(json.dumps(info.value.result.to_dict(), default=str))
        _assert_clean(str(info.value))
        assert info.value.result.overall_status == OverallStatus.BREACH
        assert info.value.result.run_id is not None

    def test_evaluation_error_carries_redacted_result(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AKAD_REDACT_VALUES", "1")
        with pytest.raises(DataContractEvaluationError) as info:
            _run_unreadable(tmp_path, on_error="fail")
        assert info.value.result.error_message == f"Failed to read dataset: {REDACTED}"
        _assert_clean(str(info.value))

    def test_error_carries_full_result_without_redaction(self):
        with pytest.raises(DataContractError) as info:
            DataContractValidator(contract=_contract(), on_breach="fail").validate_dataframe(_frame())
        assert SECRET_KEY in json.dumps(info.value.result.to_dict(), default=str)

    def test_returned_result_stays_raw_for_the_caller(self):
        # Documented: the caller already holds the data, so validate() returns
        # the full result and the caller redacts before sending it anywhere.
        result = DataContractValidator(contract=_contract(), redact_values=True).validate_dataframe(_frame())
        assert SECRET_KEY in json.dumps(result.to_dict(), default=str)


class TestRedactionScope:
    def test_scope_overrides_env_and_is_reset(self, monkeypatch):
        monkeypatch.setenv("AKAD_REDACT_VALUES", "1")
        with redaction_scope(False):
            assert should_redact() is False
        assert should_redact() is True

    def test_none_defers_to_env(self, monkeypatch):
        with redaction_scope(None):
            assert should_redact() is False
            monkeypatch.setenv("AKAD_REDACT_VALUES", "yes")
            assert should_redact() is True

    def test_validator_does_not_leak_its_setting(self):
        DataContractValidator(contract=_contract(), redact_values=True).validate_dataframe(_frame())
        with pytest.raises(DataContractError):
            DataContractValidator(contract=_contract(), on_breach="fail", redact_values=True).validate_dataframe(
                _frame()
            )
        assert should_redact() is False
