"""Tests for Issue #14: pluggable reader registry, S3-native Parquet, and Iceberg reader."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pandas as pd
import pyarrow as pa
import pyarrow.dataset as ds
import pyarrow.fs as pafs
import pyarrow.parquet as pq
import pytest

from akad.engine import validate
from akad.models.contract import DataContract, DatasetSpec
from akad.models.result import OverallStatus
from akad.readers.base import DataReader, DataReadError
from akad.readers.iceberg_reader import IcebergReader
from akad.readers.parquet_reader import ParquetReader
from akad.readers.registry import get_reader, register_reader, registered_formats, unregister_reader


class _MemoryCsvReader(DataReader):
    def read(self, _spec: DatasetSpec) -> pd.DataFrame:
        return pd.DataFrame({"id": [1, 2], "val": [10.0, 20.0]})

    def get_last_modified(self, _spec: DatasetSpec) -> float:
        return 1_700_000_000.0


class TestPluggableReaderRegistry:
    def test_builtin_formats_are_registered(self):
        fmts = registered_formats()
        assert "parquet" in fmts
        assert "sql" in fmts
        assert "iceberg" in fmts

    def test_custom_reader_registration_and_engine_validation(self):
        register_reader("memcsv", _MemoryCsvReader)
        try:
            assert get_reader("memcsv") is _MemoryCsvReader
            contract = DataContract.model_validate({
                "apiVersion": "datacontract/v1",
                "kind": "DataContract",
                "metadata": {"name": "c", "version": "1.0.0", "owner": {"team": "T", "email": "t@e.com"}},
                "dataset": {"format": "memcsv", "location": "mem://test"},
                "volume": {"min_rows": 2},
            })
            res = validate(contract)
            assert res.overall_status == OverallStatus.COMPLIANT
        finally:
            unregister_reader("memcsv")


class TestS3NativeParquetAndIcebergReader:
    def test_parquet_reader_uses_pyarrow_fs_for_s3_uri(self, tmp_path):
        # A local filesystem stands in for S3: the reader must open the dataset
        # through the filesystem _fs_from_uri returns for the URI.
        local = tmp_path / "data.parquet"
        pq.write_table(pa.table({"a": [1, 2, 3]}), local)
        fs = pafs.LocalFileSystem()
        with patch("akad.readers.parquet_reader._fs_from_uri", return_value=(fs, local.as_posix())), \
             patch("akad.readers.parquet_reader.ds.dataset", wraps=ds.dataset) as open_ds:
            df = ParquetReader().read(DatasetSpec(format="parquet", location="s3://bucket/data.parquet"))
        assert list(df["a"]) == [1, 2, 3]
        assert open_ds.call_args.kwargs["filesystem"] is fs

    def test_iceberg_reader_reads_table_and_snapshot_timestamp(self):
        fake_snap = MagicMock()
        fake_snap.timestamp_ms = 1_700_000_500_000
        fake_scan = MagicMock()
        fake_scan.to_arrow.return_value = pa.table({"id": [10, 20]})
        fake_table = MagicMock()
        fake_table.scan.return_value = fake_scan
        fake_table.current_snapshot.return_value = fake_snap

        spec = DatasetSpec(format="iceberg", table_name="analytics.orders", catalog_name="prod")
        with patch("akad.readers.iceberg_reader._load_iceberg_table", return_value=fake_table):
            df = IcebergReader().read(spec, columns=["id"])
            ts = IcebergReader().get_last_modified(spec)

        assert list(df["id"]) == [10, 20]
        assert fake_table.scan.call_args.kwargs["selected_fields"] == ("id",)
        assert ts == 1_700_000_500.0

    def test_iceberg_reader_missing_pyiceberg_raises_clear_error(self):
        spec = DatasetSpec(format="iceberg", table_name="analytics.orders")
        with patch.dict("sys.modules", {"pyiceberg": None, "pyiceberg.catalog": None}), \
             pytest.raises(DataReadError, match="pyiceberg"):
            IcebergReader().read(spec)
