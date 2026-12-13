"""IcebergReader against a real pyiceberg catalog (SQLite catalog, local warehouse).

The unit tests mock pyiceberg; this one runs only where the ``iceberg`` extra is
installed (the CI ``extras`` job) and checks the reader against the real API:
contract-set catalog properties (allowed by the operator), the operator's own
catalog configuration (``PYICEBERG_CATALOG__*``, the default policy's way),
nullable integers, snapshots and a full ``validate()`` run.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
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


# ─── nullable integers, snapshots, the engine ────────────────────────────────

BIG = 2**53 + 1   # no float64 holds it exactly


def _nullable_table(catalog_props: dict[str, str]) -> None:
    from pyiceberg.catalog.sql import SqlCatalog

    catalog = SqlCatalog("local", **{k: v for k, v in catalog_props.items() if k != "type"})
    data = pa.table({
        "id": pa.array([1, 2, 3], pa.int64()),
        "big": pa.array([BIG, None, 5], pa.int64()),
        "flag": pa.array([True, None, False], pa.bool_()),
        "period": pa.array(["2024-06", "2024-06", "2024-07"]),
    })
    table = catalog.create_table("analytics.facts", schema=data.schema)
    table.append(data.slice(0, 2))
    table.append(data.slice(2))   # a second snapshot


def test_nullable_integers_stay_exact(iceberg_spec: DatasetSpec) -> None:
    assert iceberg_spec.catalog_properties is not None
    _nullable_table(dict(iceberg_spec.catalog_properties))
    spec = iceberg_spec.model_copy(update={"table_name": "analytics.facts"})
    df = IcebergReader().read(spec).sort_values("id").reset_index(drop=True)
    assert str(df["big"].dtype) == "Int64"
    assert df["big"].tolist()[0] == BIG
    assert df["big"].isna().tolist() == [False, True, False]
    assert str(df["flag"].dtype) == "boolean"


def test_last_modified_follows_the_latest_snapshot(iceberg_spec: DatasetSpec) -> None:
    from pyiceberg.catalog import load_catalog

    assert iceberg_spec.catalog_properties is not None
    _nullable_table(dict(iceberg_spec.catalog_properties))
    spec = iceberg_spec.model_copy(update={"table_name": "analytics.facts"})
    table = load_catalog("local", **iceberg_spec.catalog_properties).load_table("analytics.facts")
    snapshots = sorted(s.timestamp_ms for s in table.snapshots())
    assert len(snapshots) == 2
    assert IcebergReader().get_last_modified(spec) == snapshots[-1] / 1000.0


def test_impl_keys_are_refused_even_when_overrides_are_allowed(iceberg_spec: DatasetSpec) -> None:
    assert iceberg_spec.catalog_properties is not None
    props = {**iceberg_spec.catalog_properties, "py-io-impl": "os.system"}
    spec = iceberg_spec.model_copy(update={"catalog_properties": props})
    with pytest.raises(SecurityPolicyError, match="py-io-impl"):
        IcebergReader().read(spec)


def test_validate_end_to_end(iceberg_spec: DatasetSpec) -> None:
    from akad.engine import validate
    from akad.models.contract import DataContract
    from akad.models.result import OverallStatus

    assert iceberg_spec.catalog_properties is not None
    _nullable_table(dict(iceberg_spec.catalog_properties))
    contract = DataContract.model_validate({
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "facts", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {**iceberg_spec.model_dump(exclude_none=True), "table_name": "analytics.facts"},
        "periods": {"column": "period", "grain": "month"},
        "schema": {"columns": [
            {"name": "id", "type": "integer", "nullable": False},
            {"name": "big", "type": "integer", "nullable": True},
        ]},
        "business_rules": [{"name": "exact", "expression": f"isnull(big) or big != {BIG - 1}"}],
        "row_rules": [{"name": "exact_sql", "expect": f"isnull(big) or big != {BIG - 1}", "key": ["id"]}],
    })
    result = validate(contract, periods="2024-06")
    assert result.overall_status is OverallStatus.COMPLIANT, [
        (c.clause_target, c.message) for c in result.clause_results if c.status.value != "PASS"
    ]
    assert result.row_count == 2   # the batch: June only


# ─── the operator's catalog configuration (default policy) ───────────────────

_OPERATOR_SCRIPT = textwrap.dedent("""
    import json
    from akad.engine import validate
    from akad.models.contract import DataContract, DatasetSpec
    from akad.policy import SecurityPolicy, use_policy
    from akad.readers.iceberg_reader import IcebergReader

    spec = DatasetSpec(format="iceberg", catalog_name="ops", table_name="analytics.orders")
    with use_policy(SecurityPolicy()):   # the default: no catalog overrides
        df = IcebergReader().read(spec)
    contract = DataContract.model_validate({
        "apiVersion": "datacontract/v1", "kind": "DataContract",
        "metadata": {"name": "o", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": spec.model_dump(exclude_none=True),
        "volume": {"min_rows": 3, "max_rows": 3},
    })
    result = validate(contract, policy=SecurityPolicy())
    print(json.dumps({"ids": sorted(df["id"].tolist()), "status": result.overall_status.value}))
""")


def test_operator_configured_catalog_needs_no_contract_properties(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The setup the security docs recommend: the operator defines the catalog
    (here with PYICEBERG_CATALOG__OPS__* variables) and the contract names it
    with catalog_name only, under the default policy.

    Runs in a subprocess because pyiceberg reads its environment
    configuration once, when it is first imported.
    """
    from pyiceberg.catalog.sql import SqlCatalog

    monkeypatch.chdir(tmp_path)
    (tmp_path / "warehouse").mkdir()
    catalog = SqlCatalog("ops", uri="sqlite:///catalog.db", warehouse="warehouse")
    catalog.create_namespace("analytics")
    data = pa.table({"id": pa.array([1, 2, 3], pa.int64())})
    catalog.create_table("analytics.orders", schema=data.schema).append(data)

    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYICEBERG_", "AKAD_"))}
    env.update({
        "PYICEBERG_CATALOG__OPS__TYPE": "sql",
        "PYICEBERG_CATALOG__OPS__URI": "sqlite:///catalog.db",
        "PYICEBERG_CATALOG__OPS__WAREHOUSE": "warehouse",
        "PYICEBERG_HOME": str(tmp_path),   # no .pyiceberg.yaml of the developer's
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
    })
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _OPERATOR_SCRIPT],
        capture_output=True, text=True, timeout=120, cwd=tmp_path, env=env, check=False,
    )
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == {"ids": [1, 2, 3], "status": "COMPLIANT"}
