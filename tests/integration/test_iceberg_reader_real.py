"""IcebergReader against a real pyiceberg catalog (SQLite catalog, local warehouse).

The unit tests mock pyiceberg; this one runs only where the ``iceberg`` extra is
installed (the CI ``extras`` job) and checks the reader against the real API.
"""
from __future__ import annotations

from pathlib import Path

import pyarrow as pa
import pytest

from akad.models.contract import DatasetSpec
from akad.policy import SecurityPolicyError
from akad.readers.iceberg_reader import IcebergReader

pytest.importorskip("pyiceberg")


@pytest.fixture
def iceberg_spec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DatasetSpec:
    from pyiceberg.catalog.sql import SqlCatalog

    # Relative paths: pyiceberg before 0.12 reads the "C:" of an absolute
    # Windows path (or file:///C:/ URI) as a URI scheme and refuses it.
    monkeypatch.chdir(tmp_path)
    # The contract below sets the catalog's uri and warehouse itself, which the
    # default security policy refuses (#41); this operator allows it.
    monkeypatch.setenv("AKAD_ALLOW_ICEBERG_CATALOG_OVERRIDES", "1")
    (tmp_path / "warehouse").mkdir()
    props = {"type": "sql", "uri": "sqlite:///catalog.db", "warehouse": "warehouse"}
    catalog = SqlCatalog("local", **{k: v for k, v in props.items() if k != "type"})
    catalog.create_namespace("analytics")
    data = pa.table({"id": pa.array([1, 2, 3], pa.int64()), "amount": pa.array([9.5, 3.0, 1.25])})
    table = catalog.create_table("analytics.orders", schema=data.schema)
    table.append(data)
    return DatasetSpec(
        format="iceberg",
        table_name="analytics.orders",
        catalog_name="local",
        catalog_properties=props,
    )


def test_reads_rows_from_a_real_iceberg_table(iceberg_spec: DatasetSpec) -> None:
    df = IcebergReader().read(iceberg_spec)
    assert sorted(df["id"].tolist()) == [1, 2, 3]
    assert sorted(df.columns) == ["amount", "id"]


def test_column_projection_on_a_real_iceberg_table(iceberg_spec: DatasetSpec) -> None:
    df = IcebergReader().read(iceberg_spec, columns=["id"])
    assert list(df.columns) == ["id"]


def test_last_modified_comes_from_the_current_snapshot(iceberg_spec: DatasetSpec) -> None:
    ts = IcebergReader().get_last_modified(iceberg_spec)
    assert ts > 1_600_000_000  # a real epoch timestamp in seconds, not milliseconds


def test_default_policy_refuses_contract_catalog_settings(
    iceberg_spec: DatasetSpec, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AKAD_ALLOW_ICEBERG_CATALOG_OVERRIDES")
    with pytest.raises(SecurityPolicyError, match="uri, warehouse"):
        IcebergReader().read(iceberg_spec)
