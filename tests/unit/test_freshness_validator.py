from __future__ import annotations

import time

import pandas as pd

from akad.models.result import ClauseStatus
from akad.validators.freshness_validator import FreshnessValidator
from tests.conftest import make_contract


class TestFreshnessViaFileModifiedTime:
    def test_pass_when_file_is_fresh(self):
        df = pd.DataFrame({"x": [1]})
        contract = make_contract(freshness={"max_age_hours": 24})
        recent_ts = time.time() - 3600  # 1 hour ago
        results = FreshnessValidator().validate(df, contract, recent_ts)
        assert results[0].status == ClauseStatus.PASS

    def test_fail_when_file_is_stale(self):
        df = pd.DataFrame({"x": [1]})
        contract = make_contract(freshness={"max_age_hours": 1})
        stale_ts = time.time() - 7200  # 2 hours ago
        results = FreshnessValidator().validate(df, contract, stale_ts)
        assert results[0].status == ClauseStatus.FAIL
        assert "2.0h" in results[0].observed


class TestFreshnessViaCheckColumn:
    def test_pass_when_column_is_recent(self):
        recent = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=1)
        df = pd.DataFrame({"ts": [recent]})
        contract = make_contract(freshness={"max_age_hours": 24, "check_column": "ts"})
        results = FreshnessValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.PASS

    def test_fail_when_column_is_stale(self):
        stale = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=48)
        df = pd.DataFrame({"ts": [stale]})
        contract = make_contract(freshness={"max_age_hours": 24, "check_column": "ts"})
        results = FreshnessValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.FAIL

    def test_error_when_no_column_and_no_last_modified(self):
        df = pd.DataFrame({"x": [1]})
        contract = make_contract(freshness={"max_age_hours": 24})
        results = FreshnessValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.ERROR

    def test_error_when_check_column_unparseable_instead_of_raising(self):
        df = pd.DataFrame({"ts": ["not-a-date", "also-not-a-date"]})
        contract = make_contract(freshness={"max_age_hours": 24, "check_column": "ts"})
        results = FreshnessValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.ERROR

    def test_mixed_parseable_and_unparseable_values_uses_latest_valid(self):
        recent = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=1)
        df = pd.DataFrame({"ts": ["garbage", recent.isoformat()]})
        contract = make_contract(freshness={"max_age_hours": 24, "check_column": "ts"})
        results = FreshnessValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.PASS

    def test_naive_and_tz_aware_values_do_not_raise(self):
        naive = pd.Timestamp.now() - pd.Timedelta(hours=1)
        aware = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=2)
        df = pd.DataFrame({"ts": [naive, aware]})
        contract = make_contract(freshness={"max_age_hours": 24, "check_column": "ts"})
        results = FreshnessValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.PASS


class TestFreshnessNoSpec:
    def test_returns_empty_when_no_freshness_spec(self):
        df = pd.DataFrame({"x": [1]})
        contract = make_contract()
        results = FreshnessValidator().validate(df, contract, None)
        assert results == []


class TestFreshnessAuditFixes:
    """Issue #18: S3 mtime, future-dated rows, missing check_column, and source timezone."""

    def test_missing_check_column_fails_instead_of_falling_back_to_mtime(self):
        df = pd.DataFrame({"other": [1]})
        contract = make_contract(freshness={"max_age_hours": 24, "check_column": "updated_at"})
        results = FreshnessValidator().validate(df, contract, reader_last_modified=time.time() - 60)
        assert results[0].status == ClauseStatus.FAIL
        assert "not found" in results[0].message

    def test_future_dated_row_does_not_hide_stale_data(self):
        now_utc = pd.Timestamp.now(tz="UTC")
        df = pd.DataFrame({
            "ts": [now_utc - pd.Timedelta(days=10), now_utc + pd.Timedelta(days=5)],
        })
        contract = make_contract(freshness={"max_age_hours": 24, "check_column": "ts"})
        results = FreshnessValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.FAIL
        assert "240." in results[0].observed

    def test_all_future_dated_rows_fail(self):
        now_utc = pd.Timestamp.now(tz="UTC")
        df = pd.DataFrame({"ts": [now_utc + pd.Timedelta(days=2)]})
        contract = make_contract(freshness={"max_age_hours": 24, "check_column": "ts"})
        results = FreshnessValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.FAIL
        assert "future" in results[0].message

    def test_source_timezone_localizes_naive_timestamps(self):
        now_la_naive = pd.Timestamp.now(tz="America/Los_Angeles").tz_localize(None) - pd.Timedelta(hours=1)
        df = pd.DataFrame({"ts": [now_la_naive]})
        contract = make_contract(freshness={
            "max_age_hours": 3, "check_column": "ts", "timezone": "America/Los_Angeles",
        })
        results = FreshnessValidator().validate(df, contract, None)
        assert results[0].status == ClauseStatus.PASS

    def test_parquet_reader_remote_s3_last_modified(self):
        from unittest.mock import MagicMock, patch

        import pyarrow.fs as pafs

        from akad.models.contract import DatasetSpec
        from akad.readers.parquet_reader import ParquetReader

        fake_info = MagicMock()
        fake_info.type = pafs.FileType.File
        fake_info.mtime_ns = 1_700_000_000_000_000_000
        fake_fs = MagicMock()
        fake_fs.get_file_info.return_value = fake_info

        with patch("akad.readers.parquet_reader._fs_from_uri", return_value=(fake_fs, "bucket/a.parquet")):
            ts = ParquetReader().get_last_modified(DatasetSpec(format="parquet", location="s3://bucket/a.parquet"))
        assert ts == 1_700_000_000.0
