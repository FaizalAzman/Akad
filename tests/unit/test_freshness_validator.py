from __future__ import annotations

import datetime as dt
import time

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from akad.models.result import ClauseStatus
from akad.validators.freshness_validator import (
    FreshnessColumnError,
    FreshnessValidator,
    _parse_timestamps_utc,
)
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
        assert results[0].observed["age_hours"] == pytest.approx(2.0, abs=0.01)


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
        assert results[0].observed["age_hours"] == pytest.approx(240.0, abs=0.01)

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


# --- Issue #49: text formats, naive/aware mixes, epoch columns, DST -----------

def _utc(text: str) -> pd.Timestamp:
    return pd.Timestamp(text, tz="UTC")


def _run(values, **spec) -> list:
    df = pd.DataFrame({"ts": values})
    contract = make_contract(freshness={"max_age_hours": 24, "check_column": "ts", **spec})
    return FreshnessValidator().validate(df, contract, None)


class TestMixedTextFormats:
    def test_fresh_row_in_another_format_counts(self):
        """Before #49 the second row became NaT and the check read 240h old."""
        old = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
        fresh = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        results = _run(pd.Series([old, fresh], dtype=object))
        assert results[0].status == ClauseStatus.PASS
        assert results[0].observed["age_hours"] == pytest.approx(1.0, abs=0.01)

    def test_every_format_is_parsed(self):
        s = pd.Series(["2024-01-01", "2024-06-01 10:00:00", "June 3, 2024 10:00", "garbage", None], dtype=object)
        out = _parse_timestamps_utc(s, None)
        assert out.tolist()[:3] == [_utc("2024-01-01"), _utc("2024-06-01 10:00"), _utc("2024-06-03 10:00")]
        assert out.iloc[3:].isna().all()

    def test_string_dtype_column(self):
        s = pd.Series(["2024-01-01", "2024-01-02 10:00"], dtype="string")
        assert _parse_timestamps_utc(s, None).tolist() == [_utc("2024-01-01"), _utc("2024-01-02 10:00")]

    def test_duplicate_index_labels_keep_rows_aligned(self):
        s = pd.Series(["2024-01-01", "2024-01-02 10:00", "x"], index=[7, 7, 7], dtype=object)
        out = _parse_timestamps_utc(s, None)
        assert list(out.index) == [7, 7, 7]
        assert out.iloc[1] == _utc("2024-01-02 10:00")
        assert pd.isna(out.iloc[2])

    def test_unparseable_objects_are_skipped(self):
        s = pd.Series([object(), {"a": 1}, "2024-01-02"], dtype=object)
        assert _parse_timestamps_utc(s, None).dropna().tolist() == [_utc("2024-01-02")]

    def test_empty_strings_and_nulls_only_is_error(self):
        results = _run(pd.Series(["", None, ""], dtype=object))
        assert results[0].status == ClauseStatus.ERROR
        assert results[0].observed == {"error": "no parseable date values"}


class TestNaiveAwareMix:
    def test_naive_and_aware_text_with_timezone(self):
        """Before #49 this mix with a timezone gave ERROR "no parseable date values"."""
        s = pd.Series(["2024-07-01 08:00:00", "2024-07-01T08:00:00+00:00"], dtype=object)
        out = _parse_timestamps_utc(s, "Asia/Kuala_Lumpur")
        assert out.tolist() == [_utc("2024-07-01 00:00"), _utc("2024-07-01 08:00")]

    def test_aware_first_then_naive_text(self):
        s = pd.Series(["2024-07-01T08:00:00+00:00", "2024-07-01 08:00:00"], dtype=object)
        out = _parse_timestamps_utc(s, "Asia/Kuala_Lumpur")
        assert out.tolist() == [_utc("2024-07-01 08:00"), _utc("2024-07-01 00:00")]

    def test_naive_values_default_to_utc(self):
        s = pd.Series(["2024-07-01 08:00:00", "2024-07-01T08:00:00+08:00"], dtype=object)
        assert _parse_timestamps_utc(s, None).tolist() == [_utc("2024-07-01 08:00"), _utc("2024-07-01 00:00")]

    def test_mixed_offsets(self):
        s = pd.Series(["2024-12-01T10:00:00+08:00", "2024-12-01T10:00:00+00:00"], dtype=object)
        assert _parse_timestamps_utc(s, None).tolist() == [_utc("2024-12-01 02:00"), _utc("2024-12-01 10:00")]

    def test_python_datetime_objects_naive_and_aware(self):
        s = pd.Series([
            dt.datetime(2024, 7, 1, 8), dt.datetime(2024, 7, 1, 8, tzinfo=dt.UTC),
        ], dtype=object)
        out = _parse_timestamps_utc(s, "Asia/Kuala_Lumpur")
        assert out.tolist() == [_utc("2024-07-01 00:00"), _utc("2024-07-01 08:00")]

    def test_aware_datetime_column_ignores_timezone(self):
        s = pd.Series(pd.to_datetime(["2024-07-01 08:00"]).tz_localize("UTC"))
        assert _parse_timestamps_utc(s, "Asia/Kuala_Lumpur").tolist() == [_utc("2024-07-01 08:00")]

    def test_pyarrow_backed_columns(self):
        naive = pd.Series(pd.to_datetime(["2024-11-03 01:30"])).astype("timestamp[us][pyarrow]")
        assert _parse_timestamps_utc(naive, "America/New_York").tolist() == [_utc("2024-11-03 05:30")]
        text = pd.Series(["2024-01-01", "2024-01-02 10:00"], dtype="string[pyarrow]")
        assert _parse_timestamps_utc(text, None).tolist() == [_utc("2024-01-01"), _utc("2024-01-02 10:00")]
        epoch = pd.Series([1_700_000_000, None], dtype="int64[pyarrow]")
        assert _parse_timestamps_utc(epoch, None, "s").iloc[0] == _utc("2023-11-14 22:13:20")

    def test_non_date_columns_without_numbers_are_unparseable(self):
        results = _run(pd.to_timedelta(["1h"]))
        assert results[0].status == ClauseStatus.ERROR
        assert results[0].observed == {"error": "no parseable date values"}

    def test_date_objects_are_local_midnight(self):
        s = pd.Series([dt.date(2024, 7, 1)], dtype=object)
        assert _parse_timestamps_utc(s, "Asia/Kuala_Lumpur").tolist() == [_utc("2024-06-30 16:00")]

    def test_validator_passes_on_fresh_aware_row_next_to_naive(self):
        fresh = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=1)).isoformat()
        results = _run(pd.Series(["2024-11-03 01:30:00", fresh], dtype=object), timezone="America/New_York")
        assert results[0].status == ClauseStatus.PASS


class TestEpochColumns:
    def test_integer_column_without_unit_is_error(self):
        """Before #49 epoch seconds were read as nanoseconds: a 1970 date and a false breach."""
        results = _run([int(time.time()) - 60])
        assert results[0].status == ClauseStatus.ERROR
        assert results[0].clause_target == "ts"
        assert "freshness.unit" in results[0].message
        assert "1970" not in str(results[0].observed)

    @pytest.mark.parametrize("values", [
        [1.7e9, np.nan],
        pd.array([1_700_000_000, None], dtype="Int64"),
        pd.Series([1_700_000_000, "2024-01-01"], dtype=object),
    ])
    def test_other_numeric_columns_without_unit_are_error(self, values):
        results = _run(values)
        assert results[0].status == ClauseStatus.ERROR
        assert "set freshness.unit to s, ms, us or ns" in results[0].message

    @pytest.mark.parametrize("unit,factor", [("s", 1), ("ms", 10**3), ("us", 10**6), ("ns", 10**9)])
    def test_unit_reads_epoch(self, unit, factor):
        epoch_s = int(time.time()) - 2 * 3600
        results = _run([epoch_s * factor, (epoch_s - 86400) * factor], unit=unit)
        assert results[0].status == ClauseStatus.PASS
        assert results[0].observed["age_hours"] == pytest.approx(2.0, abs=0.01)

    def test_numeric_text_without_unit_is_error(self):
        results = _run(pd.Series(["1700000000", "1700000060"], dtype=object))
        assert results[0].status == ClauseStatus.ERROR
        assert results[0].observed == {"error": "numeric text without freshness.unit"}
        assert "set freshness.unit" in results[0].message

    def test_unit_ignores_timezone(self):
        s = pd.Series([1_700_000_000])
        assert _parse_timestamps_utc(s, "Asia/Kuala_Lumpur", "s").tolist() == [_utc("2023-11-14 22:13:20")]

    def test_unit_with_float_nullable_and_numeric_text(self):
        assert _parse_timestamps_utc(pd.Series([1.7e9, np.nan]), None, "s").iloc[0] == _utc("2023-11-14 22:13:20")
        ints = pd.Series(pd.array([1_700_000_000_000, None], dtype="Int64"))
        assert _parse_timestamps_utc(ints, None, "ms").iloc[0] == _utc("2023-11-14 22:13:20")
        text = pd.Series(["1700000000", "n/a"], dtype=object)
        out = _parse_timestamps_utc(text, None, "s")
        assert out.iloc[0] == _utc("2023-11-14 22:13:20")
        assert pd.isna(out.iloc[1])

    def test_out_of_range_epoch_values_are_skipped(self):
        out = _parse_timestamps_utc(pd.Series([10**15, 1_700_000_000]), None, "s")
        assert pd.isna(out.iloc[0])
        assert out.iloc[1] == _utc("2023-11-14 22:13:20")
        results = _run([10**18], unit="s")
        assert results[0].status == ClauseStatus.ERROR

    def test_unit_on_datetime_column_is_error(self):
        results = _run(pd.to_datetime(["2024-01-01"]), unit="s")
        assert results[0].status == ClauseStatus.ERROR
        assert "remove it" in results[0].message

    def test_boolean_column_is_error(self):
        results = _run([True, False])
        assert results[0].status == ClauseStatus.ERROR
        assert "boolean" in results[0].message

    def test_error_carries_observed_and_message(self):
        with pytest.raises(FreshnessColumnError) as exc:
            _parse_timestamps_utc(pd.Series([1, 2]), None)
        assert exc.value.observed == "numeric values without freshness.unit"
        assert 'check_column "check_column"' in exc.value.message


class TestDaylightSavingTime:
    NY = "America/New_York"

    def test_ambiguous_naive_datetime_is_kept_as_earlier_daylight_time(self):
        """Before #49 the repeated 01:30 became NaT and was dropped from max()."""
        s = pd.Series(pd.to_datetime(["2024-11-03 01:30:00", "2024-11-02 00:00:00"]))
        out = _parse_timestamps_utc(s, self.NY)
        # 01:30 EDT (05:30 UTC), not 01:30 EST (06:30 UTC): the older reading fails closed.
        assert out.tolist() == [_utc("2024-11-03 05:30"), _utc("2024-11-02 04:00")]

    def test_nonexistent_naive_datetime_shifts_forward(self):
        s = pd.Series(pd.to_datetime(["2024-03-10 02:30:00"]))
        assert _parse_timestamps_utc(s, self.NY).tolist() == [_utc("2024-03-10 07:00")]

    def test_ambiguous_and_nonexistent_text_in_mixed_column(self):
        s = pd.Series(["2024-11-03 01:30:00", "2024-03-10 02:30:00", "2024-01-01T00:00:00Z"], dtype=object)
        out = _parse_timestamps_utc(s, self.NY)
        assert out.tolist() == [_utc("2024-11-03 05:30"), _utc("2024-03-10 07:00"), _utc("2024-01-01")]
        assert out.notna().all()


class TestFreshnessSpecUnit:
    def test_unit_rejects_unknown_value(self):
        with pytest.raises(ValidationError):
            make_contract(freshness={"max_age_hours": 1, "check_column": "ts", "unit": "minutes"})

    def test_unit_needs_check_column(self):
        with pytest.raises(ValidationError, match=r"freshness\.unit applies to check_column"):
            make_contract(freshness={"max_age_hours": 1, "unit": "s"})

    def test_unit_omitted_from_dump_when_unset(self):
        contract = make_contract(freshness={"max_age_hours": 1, "check_column": "ts"})
        assert "unit" not in contract.model_dump(by_alias=True)["freshness"]
        contract = make_contract(freshness={"max_age_hours": 1, "check_column": "ts", "unit": "ms"})
        assert contract.model_dump(by_alias=True)["freshness"]["unit"] == "ms"
