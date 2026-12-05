"""Reading the reporting month (akad.rules.context)."""
from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest

from akad.rules.context import month_start, parse_periods, to_month_start

JUNE = pd.Timestamp("2024-06-01")

SERIES = {
    "year-month strings": pd.Series(["2024-06"]),
    "date strings": pd.Series(["2024-06-17"]),
    "datetime64 mid-month": pd.Series(pd.to_datetime(["2024-06-17 13:45:00"])),
    "python dates": pd.Series([dt.date(2024, 6, 17)]),
    "yyyymm integers": pd.Series([202406]),
    "period dtype": pd.Series(pd.period_range("2024-06", periods=1, freq="M")),
    "tz-aware datetimes": pd.Series(pd.to_datetime(["2024-06-17 23:30:00"]).tz_localize("UTC")),
}


class TestToMonthStart:
    @pytest.mark.parametrize("values", SERIES.values(), ids=SERIES.keys())
    def test_every_representation_gives_the_first_day(self, values):
        result = to_month_start(values)
        assert result.iloc[0] == JUNE
        assert result.dt.tz is None

    def test_many_values_keep_their_order(self):
        result = to_month_start(pd.Series(["2024-03-31", "2023-12-01", "2024-03-01"]))
        assert list(result) == [pd.Timestamp("2024-03-01"), pd.Timestamp("2023-12-01"), pd.Timestamp("2024-03-01")]

    def test_missing_values_stay_missing(self):
        result = to_month_start(pd.Series(["2024-06", None]))
        assert result.iloc[0] == JUNE
        assert pd.isna(result.iloc[1])

    def test_last_day_of_month_stays_in_its_month(self):
        assert to_month_start(pd.Series(pd.to_datetime(["2024-02-29 23:59:59"]))).iloc[0] == pd.Timestamp("2024-02-01")

    def test_integer_months_across_a_year_end(self):
        result = to_month_start(pd.Series([202312, 202401]))
        assert list(result) == [pd.Timestamp("2023-12-01"), pd.Timestamp("2024-01-01")]

    def test_original_series_is_not_changed(self):
        values = pd.Series(["2024-06-17"])
        to_month_start(values)
        assert values.iloc[0] == "2024-06-17"


class TestMonthStart:
    @pytest.mark.parametrize("value", ["2024-06", "2024-06-17", 202406, dt.date(2024, 6, 30)])
    def test_single_values(self, value):
        assert month_start(value) == dt.date(2024, 6, 1)


class TestParsePeriods:
    def test_range(self):
        assert parse_periods("2023-12..2024-12") == (dt.date(2023, 12, 1), dt.date(2024, 12, 1))

    def test_single_month_gives_the_same_month_twice(self):
        assert parse_periods("2024-06") == (dt.date(2024, 6, 1), dt.date(2024, 6, 1))

    def test_pair(self):
        assert parse_periods(("2024-01", "2024-03")) == (dt.date(2024, 1, 1), dt.date(2024, 3, 1))

    def test_pair_of_other_types(self):
        assert parse_periods((202401, dt.date(2024, 3, 15))) == (dt.date(2024, 1, 1), dt.date(2024, 3, 1))

    def test_none(self):
        assert parse_periods(None) is None

    def test_same_month_range_is_valid(self):
        assert parse_periods("2024-06..2024-06") == (dt.date(2024, 6, 1), dt.date(2024, 6, 1))

    def test_reversed_range(self):
        with pytest.raises(ValueError, match="before"):
            parse_periods("2024-12..2023-12")

    def test_reversed_pair(self):
        with pytest.raises(ValueError, match="before"):
            parse_periods(("2024-03", "2024-01"))
