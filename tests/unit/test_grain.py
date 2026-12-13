"""Periods of each grain (akad.rules.grain): reading, naming and stepping (issue #45)."""
from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd
import pytest

from akad.rules import grain as g
from akad.rules.context import parse_periods, to_month_start

D = dt.date


class TestReading:
    def test_integer_months_with_a_null_are_not_year_one(self):
        # A NULL turns an integer column into float64: 202406.0 is still June 2024.
        values = pd.Series([202406, 202407, None])
        assert values.dtype == "float64"
        start, unreadable = g.normalise(values)
        assert list(start[:2]) == [pd.Timestamp("2024-06-01"), pd.Timestamp("2024-07-01")]
        assert pd.isna(start.iloc[2])
        assert not unreadable.any()

    def test_nullable_integers_and_numeric_strings(self):
        start, _ = g.normalise(pd.Series(pd.array([202406, None], dtype="Int64")))
        assert start.iloc[0] == pd.Timestamp("2024-06-01")
        assert g.to_period_start(pd.Series(["202406"])).iloc[0] == pd.Timestamp("2024-06-01")

    @pytest.mark.parametrize("bad", ["2024-13", "0001-01", "last month", 202406.5, 202413, -202406])
    def test_unreadable_values_are_flagged_never_guessed(self, bad):
        start, unreadable = g.normalise(pd.Series(["2024-06", bad], dtype=object))
        assert list(unreadable) == [False, True]
        assert pd.isna(start.iloc[1])

    def test_to_period_start_names_the_column_and_an_example(self):
        with pytest.raises(g.PeriodParseError, match=r"column 'period' cannot be read as a month, e.g. 202413"):
            g.to_period_start(pd.Series([202406, 202413]), column="period")
        with pytest.raises(g.PeriodParseError, match="'2024-13'"):
            to_month_start(pd.Series(["2024-13"]))

    def test_missing_and_blank_values_are_missing_not_unreadable(self):
        start, unreadable = g.normalise(pd.Series(["2024-06", None, "", "  "], dtype=object))
        assert start.isna().tolist() == [False, True, True, True]
        assert not unreadable.any()

    def test_each_distinct_value_is_parsed_once(self, monkeypatch):
        seen: list[int] = []
        original = g._parse_uniques

        def spy(uniques):
            seen.append(len(uniques))
            return original(uniques)

        monkeypatch.setattr(g, "_parse_uniques", spy)
        g.normalise(pd.Series(["2024-06", "2024-07"] * 5000))
        assert seen == [2]

    def test_quarter_and_week_text(self):
        start, _ = g.normalise(pd.Series(["2024-Q2", "2024q3", "2024-W25"]), "day")
        assert list(start) == [pd.Timestamp("2024-04-01"), pd.Timestamp("2024-07-01"), pd.Timestamp("2024-06-17")]


class TestGrains:
    VALUES = pd.Series(pd.to_datetime(["2024-06-17 13:45", "2024-01-01 00:00", "2023-12-31 23:59"]))

    @pytest.mark.parametrize(("grain", "expected"), [
        ("day",     ["2024-06-17", "2024-01-01", "2023-12-31"]),
        ("week",    ["2024-06-17", "2024-01-01", "2023-12-25"]),   # Mondays
        ("month",   ["2024-06-01", "2024-01-01", "2023-12-01"]),
        ("quarter", ["2024-04-01", "2024-01-01", "2023-10-01"]),
        ("year",    ["2024-01-01", "2024-01-01", "2023-01-01"]),
    ])
    def test_values_move_to_the_start_of_their_period(self, grain, expected):
        assert list(g.to_period_start(self.VALUES, grain)) == [pd.Timestamp(e) for e in expected]

    def test_weeks_before_1970_start_on_monday(self):
        start = g.floor(np.array(["1969-12-31"], dtype="datetime64[ns]"), "week")
        assert pd.Timestamp(start[0]) == pd.Timestamp("1969-12-29")

    def test_unknown_grain(self):
        with pytest.raises(ValueError, match="fortnight"):
            g.check_grain("fortnight")

    @pytest.mark.parametrize(("grain", "text"), [
        ("day", "2024-06-17"), ("week", "2024-06-17"), ("month", "2024-06"), ("quarter", "2024-Q2"), ("year", "2024"),
    ])
    def test_a_formatted_period_reads_back_as_itself(self, grain, text):
        start = g.period_start("2024-06-17", grain)
        assert g.format_period(start, grain) == text
        assert g.period_start(text, grain) == start

    @pytest.mark.parametrize(("grain", "steps", "expected"), [
        ("day", -1, D(2024, 5, 31)), ("week", 1, D(2024, 6, 8)), ("month", -1, D(2024, 5, 1)),
        ("quarter", 1, D(2024, 9, 1)), ("year", -1, D(2023, 6, 1)),
    ])
    def test_shift_date(self, grain, steps, expected):
        assert g.shift_date(D(2024, 6, 1), grain, steps) == expected


class TestParsePeriods:
    def test_a_day_at_day_grain_is_that_day(self):
        assert parse_periods("2024-06-02", "day") == (D(2024, 6, 2), D(2024, 6, 2))

    def test_a_month_at_day_grain_covers_every_day(self):
        assert parse_periods("2024-06", "day") == (D(2024, 6, 1), D(2024, 6, 30))

    def test_week_grain(self):
        # 2024-06-05 is a Wednesday: its week starts on Monday 3 June.
        assert parse_periods("2024-06-05..2024-W25", "week") == (D(2024, 6, 3), D(2024, 6, 17))

    def test_quarter_and_year_grain(self):
        assert parse_periods("2024-Q1..2024-05", "quarter") == (D(2024, 1, 1), D(2024, 4, 1))
        assert parse_periods("2024", "quarter") == (D(2024, 1, 1), D(2024, 10, 1))
        assert parse_periods("2023..2024", "year") == (D(2023, 1, 1), D(2024, 1, 1))

    def test_month_grain_is_unchanged(self):
        assert parse_periods("2023-12..2024-12") == (D(2023, 12, 1), D(2024, 12, 1))
        assert parse_periods("2024-06-17") == (D(2024, 6, 1), D(2024, 6, 1))

    def test_unreadable_bound_names_the_value(self):
        with pytest.raises(ValueError, match="periods: cannot read '2024-13' as a month"):
            parse_periods("2024-13")


class TestSql:
    @pytest.fixture
    def con(self):
        duckdb = pytest.importorskip("duckdb")
        con = duckdb.connect()
        yield con
        con.close()

    def one(self, con, sql):
        return con.execute(f"SELECT {sql}").fetchone()[0]

    @pytest.mark.parametrize(("grain", "previous", "following"), [
        ("day", "2024-02-29", "2024-03-02"), ("week", "2024-02-23", "2024-03-08"),
        ("month", "2024-02-01", "2024-04-01"), ("quarter", "2023-12-01", "2024-06-01"),
        ("year", "2023-03-01", "2025-03-01"),
    ])
    def test_shift(self, con, grain, previous, following):
        start = "TIMESTAMP '2024-03-01 00:00:00'"
        assert self.one(con, g.sql_shift(start, grain, -1)).date() == dt.date.fromisoformat(previous)
        assert self.one(con, g.sql_shift(start, grain, 1)).date() == dt.date.fromisoformat(following)

    @pytest.mark.parametrize("grain", g.GRAINS)
    def test_index_counts_consecutive_periods(self, con, grain):
        first = f"TIMESTAMP '{g.period_start('2024-03-04', grain).isoformat()} 00:00:00'"
        here = g.sql_index(first, grain)
        following = g.sql_index(g.sql_shift(first, grain, 1), grain)
        assert self.one(con, f"{following} - {here}") == 1

    @pytest.mark.parametrize(("grain", "of", "end", "days"), [
        ("day", "2024-02-10", "2024-02-10", 1), ("week", "2024-02-05", "2024-02-11", 7),
        ("month", "2024-02-01", "2024-02-29", 29), ("quarter", "2024-01-01", "2024-03-31", 91),
        ("year", "2024-01-01", "2024-12-31", 366),
    ])
    def test_period_functions(self, con, grain, of, end, days):
        value = "TIMESTAMP '2024-02-10 15:00:00'"
        start = self.one(con, g.sql_period_of(value, grain))  # a DATE on some DuckDB versions
        assert (start.date() if isinstance(start, dt.datetime) else start) == dt.date.fromisoformat(of)
        assert self.one(con, g.sql_period_end(value, grain)) == dt.date.fromisoformat(end)
        assert self.one(con, g.sql_days_in_period(value, grain)) == days
