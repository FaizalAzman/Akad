"""Regression tests for Issue #23: secret interpolation and result redaction."""
from __future__ import annotations

import pytest

from akad.models.contract import DatasetSpec
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus
from akad.readers.base import DataReadError
from akad.readers.sql_reader import SQLReader
from akad.secrets import redact_result, resolve_env_vars
from tests.conftest import make_validation_result


class TestEnvVarInterpolation:
    # Since #41 a contract may interpolate only variables the operator allows.
    @pytest.fixture(autouse=True)
    def _allow_test_vars(self, monkeypatch):
        monkeypatch.setenv("AKAD_ALLOWED_ENV_VARS", "DB_PASS,MISSING_SECRET,TEST_SQLITE_PATH,NO_SUCH_DB_URL")

    def test_resolves_set_env_vars(self, monkeypatch):
        monkeypatch.setenv("DB_PASS", "s3cr3t")
        assert resolve_env_vars("postgresql://u:${DB_PASS}@h/db") == "postgresql://u:s3cr3t@h/db"

    def test_raises_on_unset_env_var(self, monkeypatch):
        monkeypatch.delenv("MISSING_SECRET", raising=False)
        with pytest.raises(ValueError, match="MISSING_SECRET"):
            resolve_env_vars("Bearer ${MISSING_SECRET}")

    def test_sql_reader_interpolates_connection_string(self, tmp_path, monkeypatch):
        from sqlalchemy import create_engine, text

        db_path = tmp_path / "t.db"
        eng = create_engine(f"sqlite:///{db_path}")
        with eng.begin() as conn:
            conn.execute(text("CREATE TABLE items (id INTEGER)"))
            conn.execute(text("INSERT INTO items VALUES (1)"))
        eng.dispose()

        monkeypatch.setenv("TEST_SQLITE_PATH", db_path.as_posix())
        spec = DatasetSpec(format="sql", table_name="items", connection_string="sqlite:///${TEST_SQLITE_PATH}")
        df = SQLReader().read(spec)
        assert list(df["id"]) == [1]

    def test_sql_reader_raises_data_read_error_on_missing_env_var(self, monkeypatch):
        monkeypatch.delenv("NO_SUCH_DB_URL", raising=False)
        spec = DatasetSpec(format="sql", table_name="items", connection_string="${NO_SUCH_DB_URL}")
        with pytest.raises(DataReadError, match="NO_SUCH_DB_URL"):
            SQLReader().read(spec)


class TestRedaction:
    def test_redact_result_masks_violating_keys_and_observed_values(self):
        res = make_validation_result(
            status=OverallStatus.BREACH,
            clauses=[ClauseResult(
                clause_type="row_rule", clause_target="r1", status=ClauseStatus.FAIL,
                expected="amount > 0", observed="1 row: customer_ssn=123-45-6789",
                message="rule r1 failed",
                violating_keys=[{"customer_ssn": "123-45-6789"}],
            )],
        )
        red = redact_result(res)
        assert red.clause_results[0].observed == "[REDACTED]"
        assert red.clause_results[0].violating_keys == [{"customer_ssn": "[REDACTED]"}]
