"""Integration tests for Issue #25: Registry & Dashboard operational hardening."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from registry.database import _resolve_database_url, engine


def _contract_payload(name: str, version: str, min_rows: int = 1) -> dict:
    return {
        "name": name,
        "version": version,
        "content": {
            "apiVersion": "datacontract/v1",
            "kind": "DataContract",
            "metadata": {"name": name, "version": version, "owner": {"team": "T", "email": "t@e.com"}},
            "dataset": {"format": "parquet", "location": f"/data/{name}.parquet"},
            "volume": {"min_rows": min_rows},
        },
    }


def _result_payload(name: str, validated_at: datetime, status: str = "COMPLIANT") -> dict:
    return {
        "contract_name": name,
        "contract_version": "1.0.0",
        "dataset_location": f"/data/{name}.parquet",
        "validated_at": validated_at.isoformat(),
        "overall_status": status,
        "row_count": 10,
        "clause_results": [],
        "error_message": None,
    }


class TestHealthAndDatabaseConfig:
    def test_health_returns_503_when_db_unavailable(self, registry_client):
        with patch("registry.routers.health.engine.connect", side_effect=RuntimeError("db down")):
            resp = registry_client.get("/health/")
        assert resp.status_code == 503
        assert resp.json() == {"status": "degraded", "db": "unavailable"}

    def test_require_database_url_fails_when_unset(self, monkeypatch):
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("AKAD_REQUIRE_DATABASE_URL", "1")
        with pytest.raises(RuntimeError, match="DATABASE_URL is required"):
            _resolve_database_url()

    def test_engine_enables_pool_pre_ping(self):
        assert engine.pool._pre_ping is True


class TestPayloadLimitsAndPagination:
    def test_rejects_oversized_payload_with_413(self, registry_client, monkeypatch):
        monkeypatch.setenv("AKAD_MAX_BODY_BYTES", "50")
        resp = registry_client.post("/contracts/", json=_contract_payload("big", "1.0.0"))
        assert resp.status_code == 413

    def test_contracts_and_versions_pagination(self, registry_client):
        for name in ("alpha", "beta", "gamma"):
            assert registry_client.post("/contracts/", json=_contract_payload(name, "1.0.0")).status_code == 201
        page = registry_client.get("/contracts/?limit=2&offset=1").json()
        assert [c["name"] for c in page] == ["beta", "gamma"]


class TestPublishingSemverOrdering:
    def test_publishing_older_version_does_not_downgrade_current(self, registry_client):
        assert registry_client.post("/contracts/", json=_contract_payload("orders", "2.0.0", 10)).status_code == 201
        r_old = registry_client.post("/contracts/", json=_contract_payload("orders", "1.5.0", 5))
        assert r_old.status_code == 201
        assert r_old.json()["is_current"] is False

        current = registry_client.get("/contracts/orders").json()
        assert current["version"] == "2.0.0"

    def test_promote_flag_allows_explicit_rollback_to_older_version(self, registry_client):
        assert registry_client.post("/contracts/", json=_contract_payload("orders2", "2.0.0", 10)).status_code == 201
        r_old = registry_client.post("/contracts/?promote=true", json=_contract_payload("orders2", "1.5.0", 5))
        assert r_old.status_code == 201
        assert r_old.json()["is_current"] is True
        assert registry_client.get("/contracts/orders2").json()["version"] == "1.5.0"


class TestResultsIdempotencyValidationAndPurge:
    def test_invalid_overall_status_rejected_with_422(self, registry_client):
        resp = registry_client.post("/validation-results/", json=_result_payload("c", datetime.now(UTC), "INVALID"))
        assert resp.status_code == 422

    def test_identical_result_retry_is_idempotent(self, registry_client):
        ts = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        payload = _result_payload("idem", ts)
        r1 = registry_client.post("/validation-results/", json=payload)
        r2 = registry_client.post("/validation-results/", json=payload)
        assert r1.status_code == 201
        assert r2.status_code == 200
        assert r1.json()["id"] == r2.json()["id"]

    def test_purge_deletes_old_results_only(self, registry_client):
        old_ts = datetime.now(UTC) - timedelta(days=120)
        new_ts = datetime.now(UTC) - timedelta(days=1)
        assert registry_client.post("/validation-results/", json=_result_payload("purge_c", old_ts)).status_code == 201
        assert registry_client.post("/validation-results/", json=_result_payload("purge_c", new_ts)).status_code == 201

        purged = registry_client.delete("/validation-results/purge?older_than_days=90")
        assert purged.status_code == 200
        assert purged.json()["deleted"] == 1
        remaining = registry_client.get("/validation-results/?contract_name=purge_c").json()
        assert len(remaining) == 1
