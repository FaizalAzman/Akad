"""Issue #68: ``akad.testing.assert_contract`` and the pytest plugin that
offers it as the ``akad_assert_contract`` fixture."""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
import pytest
import yaml

from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus
from akad.testing import MAX_LISTED, assert_contract, failure_message
from tests.conftest import make_validation_result


def _raw(**sections: Any) -> dict[str, Any]:
    return {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "orders", "version": "1.2.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "unused"},
        **sections,
    }


def _contract(**sections: Any) -> DataContract:
    return DataContract.model_validate(_raw(**sections))


_MIN_AMOUNT = {"quality": [{"column": "amount", "min_value": 0}]}


class TestAssertContract:
    def test_compliant_data_returns_the_result(self) -> None:
        result = assert_contract(pd.DataFrame({"amount": [1.0, 2.0]}), _contract(**_MIN_AMOUNT))
        assert result.overall_status == OverallStatus.COMPLIANT

    def test_contract_path_is_loaded(self, tmp_path: Path) -> None:
        path = tmp_path / "orders.yaml"
        path.write_text(yaml.safe_dump(_raw(**_MIN_AMOUNT)), encoding="utf-8")
        assert_contract(pa.table({"amount": [1.0]}), path)
        with pytest.raises(AssertionError, match=r"quality\.min_value"):
            assert_contract(pa.table({"amount": [-1.0]}), str(path))

    def test_strict_loading_refuses_unknown_keys_unless_turned_off(self, tmp_path: Path) -> None:
        from akad.errors import ContractLoadError

        path = tmp_path / "orders.yaml"
        path.write_text(yaml.safe_dump({**_raw(**_MIN_AMOUNT), "qualty": []}), encoding="utf-8")
        with pytest.raises(ContractLoadError):
            assert_contract(pd.DataFrame({"amount": [1.0]}), path)
        with pytest.warns(UserWarning):
            assert_contract(pd.DataFrame({"amount": [1.0]}), path, strict=False)

    def test_breach_lists_the_failing_clauses_and_counts(self) -> None:
        contract = _contract(
            schema={"columns": [{"name": "amount", "type": "float", "nullable": False}]}, **_MIN_AMOUNT,
        )
        with pytest.raises(AssertionError) as info:
            assert_contract(pd.DataFrame({"amount": [5.0, -250.0, None]}), contract)
        message = str(info.value)
        lines = message.splitlines()
        assert lines[0].startswith('Contract "orders" 1.2.0: BREACH (run_id ')
        assert lines[1].startswith("2 failed, 0 errored, 0 warned, 0 skipped, ")
        assert any(line.startswith("  FAIL    quality.min_value(amount): ") and "-250" in line for line in lines)
        assert any(line.startswith("  FAIL    schema.column_nullable(amount): ") for line in lines)

    def test_warn_clauses_pass_unless_fail_on_warn(self) -> None:
        contract = _contract(quality=[{"column": "amount", "min_value": 0, "on_fail": "warn"}])
        frame = pd.DataFrame({"amount": [-1.0]})
        result = assert_contract(frame, contract)
        assert result.warned_clauses
        with pytest.raises(AssertionError) as info:
            assert_contract(frame, contract, fail_on_warn=True)
        assert "  WARN    quality.min_value(amount): " in str(info.value)
        assert "COMPLIANT" in str(info.value).splitlines()[0]

    def test_errored_clause_fails_the_assertion(self) -> None:
        contract = _contract(row_rules=[{"name": "r", "expect": "no_such_column > 0"}])
        with pytest.raises(AssertionError) as info:
            assert_contract(pd.DataFrame({"amount": [1.0]}), contract)
        assert "  ERROR   " in str(info.value)

    def test_validate_kwargs_are_passed_through(self) -> None:
        contract = _contract(volume={"min_rows": 5})
        frame = pd.DataFrame({"amount": [1.0]})
        with pytest.raises(AssertionError, match=r"volume\.min_rows"):
            assert_contract(frame, contract)
        # an unknown keyword reaches validate_dataframe, which refuses it
        with pytest.raises(TypeError):
            assert_contract(frame, contract, no_such_option=True)

    def test_fail_on_skipped_is_passed_through(self) -> None:
        contract = _contract(**_MIN_AMOUNT)
        frame = pd.DataFrame({"amount": pd.Series([], dtype="float64")})
        assert_contract(frame, contract)   # the quality rule is SKIPPED on 0 rows
        with pytest.raises(AssertionError, match=r"SKIPPED quality\(amount\)"):
            assert_contract(frame, contract, fail_on_skipped=True)

    def test_redaction_keeps_data_values_out_of_the_message(self, monkeypatch: pytest.MonkeyPatch) -> None:
        contract = _contract(**_MIN_AMOUNT)
        frame = pd.DataFrame({"amount": [-98765.4321]})
        with pytest.raises(AssertionError) as info:
            assert_contract(frame, contract, redact_values=True)
        assert "98765" not in str(info.value)
        assert "observed values redacted" in str(info.value)

        monkeypatch.setenv("AKAD_REDACT_VALUES", "1")
        with pytest.raises(AssertionError) as info:
            assert_contract(frame, contract)
        assert "98765" not in str(info.value)
        with pytest.raises(AssertionError) as info:
            assert_contract(frame, contract, redact_values=False)
        assert "98765" in str(info.value)

    def test_classified_redaction_masks_only_classified_columns(self) -> None:
        contract = _contract(
            schema={"columns": [
                {"name": "email", "type": "string", "classification": "pii", "allowed_values": ["a@x.io"]},
                {"name": "amount", "type": "float"},
            ]},
            **_MIN_AMOUNT,
        )
        frame = pd.DataFrame({"email": ["leaked@secret.example"], "amount": [-98765.4321]})
        with pytest.raises(AssertionError) as info:
            assert_contract(frame, contract, redact_values="classified")
        message = str(info.value)
        assert "leaked@secret.example" not in message   # pii column: masked
        assert "98765" in message                      # unclassified column: kept for diagnosis


class TestFailureMessage:
    def test_run_error_is_shown(self) -> None:
        result = make_validation_result(status=OverallStatus.ERROR)
        result.error_message = "Failed to read dataset: no such file"
        assert "  run error: Failed to read dataset: no such file" in failure_message(result)

    def test_long_lists_are_cut(self) -> None:
        clauses = [
            ClauseResult("business_rule", f"r{i}", ClauseStatus.FAIL, {}, {}, "") for i in range(MAX_LISTED + 7)
        ]
        message = failure_message(make_validation_result(status=OverallStatus.BREACH, clauses=clauses))
        assert message.endswith("... and 7 more clause(s) that did not pass")
        # a clause without a message falls back to what was expected
        assert "  FAIL    business_rule(r0): expected {}" in message

    def test_failures_come_first_and_multi_line_messages_are_indented(self) -> None:
        clauses = [
            ClauseResult("volume.min_rows", None, ClauseStatus.WARN, {"min_rows": 1}, {}, "low"),
            ClauseResult("quality.min_value", "a", ClauseStatus.FAIL, {"min": 0}, {}, "line one\nline two"),
        ]
        lines = failure_message(make_validation_result(status=OverallStatus.BREACH, clauses=clauses)).splitlines()
        assert lines[2:] == [
            "  FAIL    quality.min_value(a): line one",
            "          line two",
            "  WARN    volume.min_rows: low",
        ]


# ─── the pytest plugin ───────────────────────────────────────────────────────

_CONTRACT = textwrap.dedent("""
    apiVersion: datacontract/v1
    kind: DataContract
    metadata: {name: orders, version: 1.0.0, owner: {team: t, email: t@example.com}}
    dataset: {format: parquet, location: unused}
    quality: [{column: amount, min_value: 0}]
""")


def _pytest(tmp_path: Path, test_source: str, *args: str) -> subprocess.CompletedProcess[str]:
    (tmp_path / "contract.yaml").write_text(_CONTRACT, encoding="utf-8")
    (tmp_path / "test_sample.py").write_text(textwrap.dedent(test_source), encoding="utf-8")
    return subprocess.run(  # noqa: S603 - this interpreter, a fixed test file
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", *args, str(tmp_path)],
        capture_output=True, text=True, check=False, timeout=180, cwd=tmp_path,
    )


class TestPytestPlugin:
    def test_fixture_is_available_and_reports_failing_clauses(self, tmp_path: Path) -> None:
        done = _pytest(tmp_path, """
            import pandas as pd

            def test_good(akad_assert_contract):
                akad_assert_contract(pd.DataFrame({"amount": [1.0]}), "contract.yaml")

            def test_bad(akad_assert_contract):
                akad_assert_contract(pd.DataFrame({"amount": [-3.0]}), "contract.yaml")
        """)
        assert done.returncode == 1, done.stdout + done.stderr
        assert "1 failed, 1 passed" in done.stdout
        assert 'AssertionError: Contract "orders" 1.0.0: BREACH' in done.stdout
        assert "FAIL    quality.min_value(amount)" in done.stdout
        # __tracebackhide__: the traceback stops at the test's own line
        assert "akad/testing.py" not in done.stdout.replace("\\", "/")

    def test_a_run_that_does_not_use_it_never_imports_akad(self, tmp_path: Path) -> None:
        done = _pytest(tmp_path, """
            import sys

            def test_unrelated():
                assert "akad" not in sys.modules
                assert "_akad_pytestplugin" in sys.modules   # the plugin is registered
        """)
        assert done.returncode == 0, done.stdout + done.stderr

    def test_plugin_adds_only_the_fixture(self) -> None:
        import _akad_pytestplugin

        hooks = [name for name in vars(_akad_pytestplugin) if name.startswith("pytest_")]
        assert hooks == []

    def test_plugin_can_be_disabled(self, tmp_path: Path) -> None:
        done = _pytest(tmp_path, """
            def test_uses_it(akad_assert_contract):
                pass
        """, "-p", "no:akad")
        assert done.returncode == 1
        assert "fixture 'akad_assert_contract' not found" in done.stdout
