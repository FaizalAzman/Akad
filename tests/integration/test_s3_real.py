"""ParquetReader against a real S3-compatible server (MinIO in CI).

The other Parquet tests read local files. These run where an S3-compatible
server is available: set ``AKAD_TEST_S3_ENDPOINT`` (for example
``http://127.0.0.1:9000``) and the server's credentials in
``AWS_ACCESS_KEY_ID`` and ``AWS_SECRET_ACCESS_KEY``. The CI ``s3`` job starts
MinIO and sets them; elsewhere the tests skip.

They also check how an operator points Akad at such a server. The contract
names only ``s3://bucket/path``; the endpoint comes from the worker's
environment (``AWS_ENDPOINT_URL``, read by pyarrow's S3 client), never from
the contract, whose ``?endpoint_override=`` the default security policy
refuses (#41).

Each test module run writes under a fresh bucket, so a server may be shared.
"""
from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import urlsplit

import pyarrow as pa
import pyarrow.fs as pafs
import pyarrow.parquet as pq
import pytest

from akad.engine import validate
from akad.models.contract import DataContract, DatasetSpec
from akad.models.result import ClauseStatus, OverallStatus
from akad.policy import SecurityPolicy, SecurityPolicyError, use_policy
from akad.readers.parquet_reader import ParquetReader

ENDPOINT = os.environ.get("AKAD_TEST_S3_ENDPOINT")

pytestmark = [
    pytest.mark.s3,
    pytest.mark.skipif(not ENDPOINT, reason="set AKAD_TEST_S3_ENDPOINT to run the S3 tests"),
]

BIG = 2**53 + 1


@dataclass(frozen=True)
class Bucket:
    name: str

    def uri(self, path: str) -> str:
        return f"s3://{self.name}/{path}"


def _admin_filesystem() -> pafs.S3FileSystem:
    """A client configured explicitly (not through the environment), used
    only to create the test data."""
    assert ENDPOINT is not None
    parts = urlsplit(ENDPOINT)
    return pafs.S3FileSystem(
        access_key=os.environ.get("AWS_ACCESS_KEY_ID"),
        secret_key=os.environ.get("AWS_SECRET_ACCESS_KEY"),
        endpoint_override=parts.netloc,
        scheme=parts.scheme or "http",
        region=os.environ.get("AWS_REGION", "us-east-1"),
        allow_bucket_creation=True,
        allow_bucket_deletion=True,
    )


@pytest.fixture(autouse=True)
def operator_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """The operator configures the endpoint in the worker's environment."""
    assert ENDPOINT is not None
    monkeypatch.setenv("AWS_ENDPOINT_URL", ENDPOINT)
    monkeypatch.setenv("AWS_REGION", os.environ.get("AWS_REGION", "us-east-1"))
    for name in ("AKAD_ALLOW_URI_OPTIONS", "AKAD_ALLOWED_LOCATIONS"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="module")
def bucket() -> Iterator[Bucket]:
    fs = _admin_filesystem()
    name = f"akad-{uuid.uuid4().hex[:12]}"
    fs.create_dir(name)
    # one file
    pq.write_table(
        pa.table({
            "loan_id": pa.array([1, 2, 3], pa.int64()),
            "amount": pa.array([BIG, None, 7], pa.int64()),
            "status": pa.array(["active", None, "closed"]),
        }),
        f"{name}/single/loans.parquet",
        filesystem=fs,
    )
    # a hive-partitioned directory: period=2024-05/..., period=2024-06/...
    sales = pa.table({
        "sale_id": pa.array(range(6), pa.int64()),
        "amount": pa.array([10.0, 20.0, 30.0, 40.0, 50.0, 60.0]),
        "period": pa.array(["2024-05", "2024-05", "2024-06", "2024-06", "2024-06", "2024-06"]),
    })
    pq.write_to_dataset(sales, f"{name}/sales", partition_cols=["period"], filesystem=fs)
    # a plain directory of several files
    for part in range(3):
        pq.write_table(
            pa.table({"id": pa.array([part * 10 + i for i in range(4)], pa.int64())}),
            f"{name}/parts/part-{part}.parquet",
            filesystem=fs,
        )
    try:
        yield Bucket(name)
    finally:
        fs.delete_dir(name)


def _spec(location: str) -> DatasetSpec:
    return DatasetSpec(format="parquet", location=location)


def test_reads_one_file_with_the_endpoint_from_the_environment(bucket: Bucket) -> None:
    with use_policy(SecurityPolicy()):
        df = ParquetReader().read(_spec(bucket.uri("single/loans.parquet")))
    assert df["loan_id"].tolist() == [1, 2, 3]
    assert str(df["amount"].dtype) == "Int64"
    assert df["amount"].tolist()[0] == BIG
    assert df["amount"].isna().tolist() == [False, True, False]


def test_reads_a_hive_partitioned_directory(bucket: Bucket) -> None:
    reader = ParquetReader()
    with use_policy(SecurityPolicy()):
        df = reader.read(_spec(bucket.uri("sales/")))
        june = reader.read(_spec(bucket.uri("sales")), filters=[("period", "=", "2024-06")])
        pruned = reader.read(_spec(bucket.uri("sales/")), columns=["amount", "period"])
        count = reader.read_metadata_row_count(_spec(bucket.uri("sales/")))
    assert sorted(df["sale_id"].tolist()) == list(range(6))
    assert sorted(df["period"].astype(str).unique().tolist()) == ["2024-05", "2024-06"]
    assert sorted(june["sale_id"].tolist()) == [2, 3, 4, 5]
    assert sorted(pruned.columns) == ["amount", "period"]
    assert count == 6


def test_reads_a_directory_of_files(bucket: Bucket) -> None:
    with use_policy(SecurityPolicy()):
        df = ParquetReader().read(_spec(bucket.uri("parts")))
    assert sorted(df["id"].tolist()) == sorted(p * 10 + i for p in range(3) for i in range(4))


def test_last_modified_of_a_file_and_a_directory(bucket: Bucket) -> None:
    reader = ParquetReader()
    with use_policy(SecurityPolicy()):
        one = reader.get_last_modified(_spec(bucket.uri("single/loans.parquet")))
        many = reader.get_last_modified(_spec(bucket.uri("sales/")))
    assert one > 1_600_000_000
    assert many > 1_600_000_000


def test_contract_may_not_set_the_endpoint(bucket: Bucket) -> None:
    location = bucket.uri("single/loans.parquet") + "?endpoint_override=attacker.example:9000&scheme=http"
    with use_policy(SecurityPolicy()), pytest.raises(SecurityPolicyError) as caught:
        ParquetReader().read(_spec(location))
    message = str(caught.value)
    assert "endpoint_override" in message
    assert "attacker.example" not in message   # option values are never quoted


def test_contract_may_not_embed_credentials(bucket: Bucket) -> None:
    location = f"s3://AKIAEXAMPLE:secret-value@{bucket.name}/single/loans.parquet"
    with use_policy(SecurityPolicy()), pytest.raises(SecurityPolicyError) as caught:
        ParquetReader().read(_spec(location))
    assert "secret-value" not in str(caught.value)


def test_allowed_locations_limit_the_bucket_prefixes(bucket: Bucket) -> None:
    policy = SecurityPolicy(allowed_locations=(bucket.uri("sales"),))
    reader = ParquetReader()
    with use_policy(policy):
        assert len(reader.read(_spec(bucket.uri("sales/")))) == 6
        with pytest.raises(SecurityPolicyError, match="outside the locations"):
            reader.read(_spec(bucket.uri("single/loans.parquet")))
        with pytest.raises(SecurityPolicyError):
            reader.read(_spec(bucket.uri("sales/../single/loans.parquet")))


def test_missing_object_is_a_read_error_without_secrets(bucket: Bucket) -> None:
    from akad.readers.base import DataReadError

    with use_policy(SecurityPolicy()), pytest.raises(DataReadError) as caught:
        ParquetReader().read(_spec(bucket.uri("no/such/file.parquet")))
    assert os.environ.get("AWS_SECRET_ACCESS_KEY", "unset-secret") not in str(caught.value)


def test_validate_end_to_end_with_periods(bucket: Bucket) -> None:
    contract = DataContract.model_validate({
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "sales", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": bucket.uri("sales/")},
        "periods": {"column": "period", "grain": "month"},
        "schema": {"columns": [
            {"name": "sale_id", "type": "integer", "nullable": False},
            {"name": "amount", "type": "float", "nullable": False},
            {"name": "period", "type": "string", "nullable": False},
        ]},
        "volume": {"min_rows": 1},
        "row_rules": [{"name": "positive", "expect": "amount > 0", "key": ["sale_id"]}],
        "aggregate_rules": [
            {"name": "unique", "unique": ["sale_id"]},
        ],
    })
    result = validate(contract, periods="2024-06", policy=SecurityPolicy())
    assert result.overall_status is OverallStatus.COMPLIANT, [
        (c.clause_type, c.clause_target, c.message) for c in result.clause_results if c.status is not ClauseStatus.PASS
    ]


def _failing_contract(tmp_path, location: str):
    path = tmp_path / "c.yaml"
    path.write_text(
        "apiVersion: datacontract/v1\nkind: DataContract\n"
        "metadata: {name: t, version: 1.0.0, owner: {team: a, email: a@example.com}}\n"
        f"dataset: {{format: parquet, location: '{location}'}}\n"
        "on_breach: warn\nquality: [{column: sale_id, min_value: 1}]\n", encoding="utf-8",
    )
    return path


def test_results_report_and_failed_rows_are_written_to_the_bucket(bucket: Bucket, tmp_path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from akad.cli import app

    monkeypatch.chdir(tmp_path)
    contract = _failing_contract(tmp_path, bucket.uri("sales/"))
    run = CliRunner().invoke(app, [
        "validate", "-c", str(contract), "--results-dir", bucket.uri("out/results"),
        "--report", bucket.uri("out/evidence.html"), "--failed-rows", bucket.uri("out/failed/"),
    ])
    assert run.exit_code == 1, run.output
    found = _admin_filesystem().get_file_info(pafs.FileSelector(f"{bucket.name}/out", recursive=True))
    names = {f.base_name for f in found if f.type == pafs.FileType.File}
    assert {"junit.xml", "evidence.html", "manifest.json"} <= names
    assert any(n.endswith(".parquet") for n in names)
    assert [p.name for p in tmp_path.iterdir()] == ["c.yaml"]   # nothing local


def test_a_missing_bucket_exits_2(bucket: Bucket, tmp_path) -> None:
    from typer.testing import CliRunner

    from akad.cli import app

    contract = _failing_contract(tmp_path, bucket.uri("sales/"))
    run = CliRunner().invoke(app, ["validate", "-c", str(contract), "--results-dir", "s3://akad-no-such-bucket/x"])
    assert run.exit_code == 2
    assert "cannot write" in run.output


def test_schema_drift_between_objects_is_reported(bucket: Bucket) -> None:
    fs = _admin_filesystem()
    pq.write_table(pa.table({"id": [1], "amt": [1.0]}), f"{bucket.name}/drift/p1.parquet", filesystem=fs)
    pq.write_table(pa.table({"id": [2], "amount": [2.0]}), f"{bucket.name}/drift/p2.parquet", filesystem=fs)
    contract = DataContract.model_validate({
        "apiVersion": "datacontract/v1", "kind": "DataContract",
        "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "a", "email": "a@example.com"}},
        "dataset": {"format": "parquet", "location": bucket.uri("drift/")},
        "schema": {"columns": [{"name": "id", "type": "integer"}, {"name": "amt", "type": "float"}]},
    })
    (clause,) = [c for c in validate(contract).clause_results if c.clause_type == "schema.file_schema"]
    assert clause.observed["files"] == ["p2.parquet"]
