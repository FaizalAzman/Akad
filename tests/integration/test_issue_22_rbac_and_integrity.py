"""Integration tests for Issue #22: RBAC/scoped tokens, Dashboard auth, and contract SHA-256 hashes."""
from __future__ import annotations

import base64
import json
import logging
from datetime import UTC, datetime
from unittest.mock import patch

from fastapi.testclient import TestClient

from registry.schemas import canonical_content_hash


def _contract(name: str, version: str = "1.0.0") -> dict:
    return {
        "name": name,
        "version": version,
        "content": {
            "apiVersion": "datacontract/v1",
            "kind": "DataContract",
            "metadata": {"name": name, "version": version, "owner": {"team": "T", "email": "t@e.com"}},
            "dataset": {"format": "parquet", "location": f"/data/{name}.parquet"},
        },
    }


def _result(name: str) -> dict:
    return {
        "contract_name": name,
        "contract_version": "1.0.0",
        "dataset_location": f"/data/{name}.parquet",
        "validated_at": datetime.now(UTC).isoformat(),
        "overall_status": "COMPLIANT",
        "row_count": 5,
        "clause_results": [],
    }


class TestScopedRBACTokens:
    def test_worker_reporter_cannot_publish_contract_but_can_post_results(self, registry_client, monkeypatch):
        monkeypatch.delenv("AKAD_API_TOKENS", raising=False)
        monkeypatch.setenv("AKAD_API_TOKENS_JSON", json.dumps([
            {"id": "worker-1", "token": "worker-tok", "role": "reporter"},
            {"id": "ci-pub", "token": "pub-tok", "role": "publisher"},
            {"id": "old-tok", "token": "revoked-tok", "role": "admin", "revoked": True},
        ]))

        # Worker can post validation results
        r_res = registry_client.post(
            "/validation-results/",
            json=_result("sales"),
            headers={"Authorization": "Bearer worker-tok"},
        )
        assert r_res.status_code == 201

        # Worker CANNOT publish contracts (403 Forbidden)
        r_pub_denied = registry_client.post(
            "/contracts/",
            json=_contract("sales"),
            headers={"Authorization": "Bearer worker-tok"},
        )
        assert r_pub_denied.status_code == 403

        # Revoked admin token is rejected with 401
        r_revoked = registry_client.post(
            "/contracts/",
            json=_contract("sales"),
            headers={"Authorization": "Bearer revoked-tok"},
        )
        assert r_revoked.status_code == 401

        # Publisher CAN publish contracts, but CANNOT purge results (admin only)
        r_pub = registry_client.post(
            "/contracts/",
            json=_contract("sales"),
            headers={"Authorization": "Bearer pub-tok"},
        )
        assert r_pub.status_code == 201
        r_purge_denied = registry_client.delete(
            "/validation-results/purge?older_than_days=1",
            headers={"Authorization": "Bearer pub-tok"},
        )
        assert r_purge_denied.status_code == 403


class TestContractIntegrityHashAndAudit:
    def test_publish_and_get_include_sha256_and_audit_log(self, registry_client, caplog):
        payload = _contract("hashed_contract")
        expected_hash = canonical_content_hash(payload["content"])
        with caplog.at_level(logging.INFO):
            pub = registry_client.post("/contracts/", json=payload)
        assert pub.status_code == 201
        assert pub.headers["x-contract-sha256"] == expected_hash
        assert f"sha256={expected_hash}" in caplog.text

        fetched = registry_client.get("/contracts/hashed_contract")
        assert fetched.status_code == 200
        assert fetched.headers["x-contract-sha256"] == expected_hash
        assert fetched.json()["content_sha256"] == expected_hash


class TestDashboardAuth:
    def test_dashboard_requires_auth_when_configured(self, monkeypatch):
        from dashboard.main import app as dash_app

        monkeypatch.setenv("AKAD_DASHBOARD_TOKEN", "dash-secret")
        monkeypatch.setenv("AKAD_DASHBOARD_AUTH", "admin:s3cr3t")
        client = TestClient(dash_app)

        assert client.get("/").status_code == 401

        with patch("dashboard.main._get", return_value=[]):
            assert client.get("/", headers={"Authorization": "Bearer dash-secret"}).status_code == 200
            basic = base64.b64encode(b"admin:s3cr3t").decode()
            assert client.get("/", headers={"Authorization": f"Basic {basic}"}).status_code == 200
