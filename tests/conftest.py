"""Shared pytest fixtures for all Akad tests.

Design goals:
- Zero external dependencies (no real files, no real DB, no real network)
- Factories that produce minimal valid objects so tests only set what they care about
- Parquet file fixture for integration tests that need real storage reads
"""
from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from hypothesis import HealthCheck, settings

from akad.models.contract import DataContract
from akad.models.result import ClauseResult, OverallStatus, ValidationResult

# ─── Hypothesis profiles ──────────────────────────────────────────────────────
# The property tests (tests/property/) run a bounded number of examples so the
# suite stays fast. Profiles, chosen with HYPOTHESIS_PROFILE:
#   dev       the default: few examples, random each run;
#   ci        chosen when the CI environment variable is set (GitHub Actions):
#             more examples, derandomized so a pull request is never failed by
#             a case an earlier run did not try;
#   thorough  many random examples, for hunting bugs locally.
# No deadline in any profile: the first DuckDB or pandas call of a run is
# slow, and Windows runners vary.
settings.register_profile(
    "dev", max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow],
)
settings.register_profile(
    "ci", max_examples=200, deadline=None, derandomize=True, database=None, print_blob=True,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.register_profile(
    "thorough", max_examples=2000, deadline=None, suppress_health_check=[HealthCheck.too_slow],
)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE") or ("ci" if os.environ.get("CI") else "dev"))


@pytest.fixture(autouse=True)
def _restore_akad_logger():
    """`akad` CLI runs configure the ``akad`` logger (level and a stderr
    handler); undo that after each test so later tests see the default."""
    import logging

    logger = logging.getLogger("akad")
    level, handlers = logger.level, list(logger.handlers)
    yield
    logger.setLevel(level)
    logger.handlers[:] = handlers


# ─── Contract factory ─────────────────────────────────────────────────────────

def make_contract(
    *,
    name: str = "test_contract",
    version: str = "1.0.0",
    fmt: str = "parquet",
    location: str = "/tmp/test.parquet",
    on_breach: str = "warn",
    schema_columns: list[dict] | None = None,
    freshness: dict | None = None,
    volume: dict | None = None,
    quality: list[dict] | None = None,
    business_rules: list[dict] | None = None,
    consumers: list[dict] | None = None,
) -> DataContract:
    """Build a minimal valid DataContract for testing."""
    raw: dict[str, Any] = {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {
            "name": name,
            "version": version,
            "owner": {"team": "Test Team", "email": "test@example.com"},
        },
        "dataset": {"format": fmt, "location": location},
        "on_breach": on_breach,
    }
    if schema_columns is not None:
        raw["schema"] = {"columns": schema_columns}
    if freshness is not None:
        raw["freshness"] = freshness
    if volume is not None:
        raw["volume"] = volume
    if quality is not None:
        raw["quality"] = quality
    if business_rules is not None:
        raw["business_rules"] = business_rules
    if consumers is not None:
        raw["consumers"] = consumers
    return DataContract.model_validate(raw)


# ─── DataFrame factory ────────────────────────────────────────────────────────

def make_transactions_df(
    n: int = 5,
    *,
    include_nulls: bool = False,
    bad_currency: bool = False,
    bad_status: bool = False,
) -> pd.DataFrame:
    """Return a clean transactions DataFrame. Flags inject specific breaches."""
    ids      = [f"TXN{i:04d}" for i in range(n)]
    amounts  = [float(100 + i * 10) for i in range(n)]
    currency = ["MYR"] * n
    status   = ["COMPLETED"] * n

    if bad_currency:
        currency[0] = "JPY"
    if bad_status:
        status[0] = "UNKNOWN"

    df = pd.DataFrame({
        "transaction_id": ids,
        "amount":         amounts,
        "currency_code":  currency,
        "status":         status,
    })

    if include_nulls:
        df.at[0, "transaction_id"] = None

    return df


# ─── Security policy isolation ───────────────────────────────────────────────

_POLICY_ENV_VARS = (
    "AKAD_ALLOWED_ENV_VARS",
    "AKAD_ALLOWED_LOCATIONS",
    "AKAD_ALLOW_URI_OPTIONS",
    "AKAD_ALLOWED_CONNECTION_PARAMS",
    "AKAD_ALLOW_ICEBERG_CATALOG_OVERRIDES",
)


@pytest.fixture(autouse=True)
def _default_security_policy(monkeypatch):
    """Run every test under the default policy, whatever the shell sets."""
    for name in _POLICY_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


# ─── Parquet file fixture ─────────────────────────────────────────────────────

@pytest.fixture()
def tmp_parquet(tmp_path: Path) -> Path:
    """Write a clean transactions Parquet file and return its path."""
    df   = make_transactions_df(n=10)
    path = tmp_path / "transactions.parquet"
    table = pa.Table.from_pandas(df)
    pq.write_table(table, str(path))
    return path


# ─── Contract fixtures ────────────────────────────────────────────────────────

@pytest.fixture()
def basic_schema_contract(tmp_parquet: Path) -> DataContract:
    """Contract with schema + volume pointing to the tmp_parquet fixture."""
    return make_contract(
        location=str(tmp_parquet),
        schema_columns=[
            {"name": "transaction_id", "type": "string", "nullable": False},
            {"name": "amount",         "type": "float",  "nullable": False},
            {"name": "currency_code",  "type": "string", "nullable": False,
             "allowed_values": ["MYR", "USD", "SGD"]},
            {"name": "status",         "type": "string", "nullable": True,
             "allowed_values": ["COMPLETED", "PENDING", "FAILED"]},
        ],
        volume={"min_rows": 1, "max_rows": 1000},
    )


@pytest.fixture()
def fixture_contract_path() -> Path:
    """Return path to the valid_transactions.yaml fixture contract."""
    return Path(__file__).parent / "fixtures" / "contracts" / "valid_transactions.yaml"


# ─── ValidationResult factory ─────────────────────────────────────────────────

def make_validation_result(
    *,
    status: OverallStatus = OverallStatus.COMPLIANT,
    clauses: list[ClauseResult] | None = None,
    contract_name: str = "test_contract",
) -> ValidationResult:
    return ValidationResult(
        contract_name=contract_name,
        contract_version="1.0.0",
        dataset_location="/tmp/test.parquet",
        validated_at=datetime.now(UTC),
        overall_status=status,
        clause_results=clauses or [],
        row_count=10,
    )
