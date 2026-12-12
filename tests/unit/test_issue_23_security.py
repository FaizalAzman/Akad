"""Regression tests for Issue #23: security hardening, secrets, SSRF, TLS, redaction."""
from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from akad.models.contract import DatasetSpec
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus
from akad.notifiers.email_notifier import EmailNotifier
from akad.notifiers.webhook_notifier import WebhookNotifier
from akad.readers.base import DataReadError
from akad.readers.sql_reader import SQLReader
from akad.secrets import redact_result, resolve_env_vars, validate_webhook_url
from tests.conftest import make_contract, make_validation_result


class TestEnvVarInterpolation:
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


class TestWebhookSSRFAndSecrets:
    @pytest.mark.parametrize("url", [
        "http://127.0.0.1:8000/hook",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "http://localhost:9000/hook",
        "ftp://hooks.example.com/hook",
    ])
    def test_blocks_private_and_non_http_urls(self, url, monkeypatch):
        monkeypatch.delenv("AKAD_ALLOW_PRIVATE_WEBHOOKS", raising=False)
        with pytest.raises(ValueError):
            validate_webhook_url(url)

    def test_allowlist_enforced_when_configured(self, monkeypatch):
        monkeypatch.setenv("AKAD_WEBHOOK_ALLOWLIST", "hooks.slack.com")
        validate_webhook_url("https://hooks.slack.com/services/123")
        with pytest.raises(ValueError, match="AKAD_WEBHOOK_ALLOWLIST"):
            validate_webhook_url("https://evil.example.com/exfil")

    def test_webhook_resolves_header_env_vars(self, monkeypatch):
        monkeypatch.setenv("HOOK_TOKEN", "tok-xyz")
        contract = make_contract(notifications={
            "webhook": {"url": "https://hooks.example.com/a", "headers": {"Authorization": "Bearer ${HOOK_TOKEN}"}},
        })
        result = make_validation_result(status=OverallStatus.BREACH)
        with patch("akad.notifiers.webhook_notifier.httpx.post") as post:
            WebhookNotifier().notify(contract, result)
        assert post.call_args.kwargs["headers"] == {"Authorization": "Bearer tok-xyz"}


class TestEmailHardening:
    def test_missing_smtp_password_env_skips_instead_of_empty_string(self, caplog, monkeypatch):
        monkeypatch.delenv("SMTP_PW", raising=False)
        contract = make_contract(notifications={
            "email": {
                "smtp_host": "smtp.example.com", "smtp_port": 587,
                "smtp_user": "a@example.com", "smtp_password_env": "SMTP_PW",
                "recipients": ["b@example.com"],
            },
        })
        with caplog.at_level(logging.WARNING), patch("akad.notifiers.email_notifier.smtplib.SMTP") as smtp_cls:
            EmailNotifier().notify(contract, make_validation_result(status=OverallStatus.BREACH))
        smtp_cls.assert_not_called()
        assert "not set" in caplog.text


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


class TestHardenedConfigsAndApps:
    def test_compose_has_no_hardcoded_secrets_or_exposed_db_port(self):
        compose = Path("docker-compose.yml").read_text(encoding="utf-8")
        assert "akad_secret" not in compose
        assert "dev-token-change-me" not in compose
        assert "5432:5432" not in compose

    def test_dockerfiles_use_non_root_and_pinned_python(self):
        for name in ("Dockerfile.registry", "Dockerfile.dashboard", "Dockerfile.lab"):
            text = Path(name).read_text(encoding="utf-8")
            assert "FROM python:3.12.10-slim" in text
            assert "USER akad" in text
        assert "COPY akad/" in Path("Dockerfile.dashboard").read_text(encoding="utf-8")

    def test_dashboard_has_no_cdn_script_and_sanitizes_errors(self):
        base_html = Path("dashboard/templates/base.html").read_text(encoding="utf-8")
        assert "cdn.tailwindcss.com" not in base_html

        from dashboard.main import app as dash_app

        client = TestClient(dash_app)
        with patch("dashboard.main._get", side_effect=RuntimeError("http://internal-registry:8000 refused")):
            resp = client.get("/")
        assert resp.status_code == 200
        assert "internal-registry" not in resp.text
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"

    def test_health_endpoint_sanitizes_db_error(self):
        from registry.main import app as reg_app

        client = TestClient(reg_app)
        with patch("registry.routers.health.engine.connect", side_effect=RuntimeError("password=secret_db_err")):
            resp = client.get("/health/")
        assert "secret_db_err" not in resp.text
        assert resp.json()["db"] == "unavailable"
        assert resp.headers["x-content-type-options"] == "nosniff"
