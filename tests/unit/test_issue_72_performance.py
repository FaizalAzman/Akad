"""Issue #72: the schema and quality hot paths are vectorised, Arrow input is
pruned to the columns the contract reads, and the batch is not copied when it
holds every row. Every change must give the same results as before: each
test compares the new code with the old formula on seeded random data."""
from __future__ import annotations

import random
from datetime import date, datetime
from decimal import Decimal

import numpy as np
import pandas as pd
import pyarrow as pa
import pytest

from akad import engine
from akad.models.contract import DataContract
from akad.validators.quality_validator import ColumnStats, QualityValidator
from akad.validators.schema_validator import SchemaValidator, object_values_are, unexpected_values


def _contract(**sections: object) -> DataContract:
    return DataContract.model_validate({
        "apiVersion": "datacontract/v1", "kind": "DataContract",
        "metadata": {"name": "perf72", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "unused.parquet"},
        **sections,
    })


def _dump(results: list) -> list[tuple]:
    return [(r.clause_type, r.clause_target, r.status, r.expected, r.observed, r.message) for r in results]


# ── object_values_are ────────────────────────────────────────────────────────

# Values pandas holds in object columns, nulls of every kind included.
_POOL = [
    None, np.nan, pd.NA, pd.NaT, float("nan"), Decimal("NaN"), np.datetime64("NaT", "ns"),
    Decimal("1.25"), Decimal("-3"), date(2024, 1, 31), datetime(2024, 1, 31, 12), pd.Timestamp("2024-02-01"),
    np.datetime64("2024-03-01"), "text", np.str_("np-text"), "", True, False, np.bool_(True),
    1, 2.5, np.int64(3), [1, 2], (1,), np.array([1]), {"a": 1}, b"bytes",
]
_TYPES: list[type | tuple[type, ...]] = [str, bool, Decimal, date, (list, tuple, np.ndarray), dict]


def _old_object_values_are(s: pd.Series, types: type | tuple[type, ...]) -> bool:
    if s.dtype != object:
        return False
    return all(isinstance(v, types) for v in s.dropna())


def _object_series(values: list) -> pd.Series:
    s = pd.Series([None] * len(values), dtype=object)
    for i, v in enumerate(values):
        s.iat[i] = v  # keeps lists and arrays as single cells
    return s


@pytest.mark.parametrize("seed", range(40))
def test_object_values_are_matches_the_old_loop(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311  (test data, not security)
    homogeneous = rng.choice(
        [Decimal("2.5"), date(2024, 5, 1), "s", True, [1], {"k": 1}, datetime(2024, 1, 1)]
    )
    for _ in range(30):
        n = rng.randint(0, 12)
        if rng.random() < 0.5:
            # mostly one type with nulls and the odd intruder: the common case
            values = [homogeneous if rng.random() < 0.8 else rng.choice(_POOL) for _ in range(n)]
        else:
            values = [rng.choice(_POOL) for _ in range(n)]
        s = _object_series(values)
        for types in _TYPES:
            assert object_values_are(s, types) == _old_object_values_are(s, types), (values, types)


def test_object_values_are_is_false_for_non_object_columns() -> None:
    assert not object_values_are(pd.Series([1, 2]), int)
    assert not object_values_are(pd.Series(["a"], dtype="string"), str)


def test_decimal_and_date_columns_from_arrow_still_pass_the_type_check() -> None:
    table = pa.table({
        "rate": pa.array([Decimal("1.5"), None, Decimal("2.25")], pa.decimal128(9, 4)),
        "day": pa.array([date(2024, 1, 1), None, date(2024, 2, 1)], pa.date32()),
    })
    df = table.to_pandas()
    assert object_values_are(df["rate"], Decimal)
    assert object_values_are(df["day"], date)
    assert not object_values_are(df["rate"], date)


# ── allowed values ───────────────────────────────────────────────────────────

def _old_unexpected(s: pd.Series, allowed: list) -> list:
    allowed_set = set(allowed)
    return sorted((v for v in s.dropna().unique() if v not in allowed_set), key=str)[:10]


def _random_columns(rng: np.random.Generator, n: int) -> dict[str, pd.Series]:
    nulls = rng.random(n) < 0.2
    ints = rng.integers(-3, 25, n)
    words = np.array(["a", "b", "c", "d", "1", "10", "x" * 3])[rng.integers(0, 7, n)]
    return {
        "str": pd.Series(np.where(nulls, None, words), dtype="string"),
        "object_str": pd.Series(np.where(nulls, None, words), dtype=object),
        "Int64": pd.Series(pd.array(np.where(nulls, 0, ints), dtype="Int64")).mask(nulls),
        "int64": pd.Series(ints),
        "uint8": pd.Series((ints + 3).astype(np.uint8)),
        "float": pd.Series(np.where(nulls, np.nan, ints / 2)),
        "boolean": pd.Series(pd.array(ints % 2 == 0, dtype="boolean")).mask(nulls),
        "category": pd.Series(np.where(nulls, None, words), dtype="category"),
        "datetime": pd.Series(pd.to_datetime(ints, unit="D")).mask(nulls),
    }


_ALLOWED_LISTS: list[list] = [
    [], ["a", "b"], ["a", "b", 1], [0, 1, 2, 3], [1, 2.5, True], [True], [False, 0],
    [2**70, 1], [-1, 0, 1], [0.5, 1.0], ["2024-01-01"], ["c", "d", "1", "10"], list(range(-3, 25)),
]


@pytest.mark.parametrize("seed", range(10))
def test_unexpected_values_match_the_old_set_lookup(seed: int) -> None:
    rng = np.random.default_rng(seed)
    for name, s in _random_columns(rng, 300).items():
        for allowed in _ALLOWED_LISTS:
            new, old = unexpected_values(s, allowed), _old_unexpected(s, allowed)
            assert repr(new) == repr(old), (name, allowed)


def test_unexpected_values_keep_ten_in_str_order_from_a_high_cardinality_column() -> None:
    s = pd.Series([f"id{i}" for i in range(10_000)] + [None], dtype="string")
    assert repr(unexpected_values(s, ["id5"])) == repr(_old_unexpected(s, ["id5"]))
    assert len(unexpected_values(s, [])) == 10


# ── quality statistics ───────────────────────────────────────────────────────

def _quality_columns(rng: np.random.Generator, n: int) -> dict[str, pd.Series]:
    cols = _random_columns(rng, n)
    nulls = rng.random(n) < 0.3
    floats = rng.choice([0.0, -0.0, 1.5, 2.0, np.inf, -np.inf], n)
    cols["float_signed_zero"] = pd.Series(np.where(nulls, np.nan, floats))
    cols["object_mixed"] = _object_series(
        [rng.choice(np.array([None, np.nan, "a", "b", 1, 1.0, True, Decimal("1")], dtype=object)) for _ in range(n)]
    )
    cols["decimal"] = pd.Series(
        [None if m else Decimal(int(v)) / 4 for m, v in zip(nulls, rng.integers(0, 9, n), strict=True)],
        dtype=object,
    )
    cols["all_null_float"] = pd.Series(np.full(n, np.nan))
    cols["all_null_object"] = pd.Series([None] * n, dtype=object)
    cols["bool"] = pd.Series(rng.random(n) < 0.5)
    return cols


@pytest.mark.parametrize("seed", range(10))
def test_column_stats_match_the_old_per_rule_passes(seed: int) -> None:
    rng = np.random.default_rng(seed)
    for name, s in _quality_columns(rng, 400).items():
        stats = ColumnStats(s)
        assert stats.nulls == int(s.isnull().sum()), name
        assert stats.non_null_duplicates == int(s.dropna().duplicated().sum()), name
        non_null = s.dropna()
        if non_null.empty:
            continue
        for is_min in (True, False):
            try:
                old = non_null.min() if is_min else non_null.max()
            except TypeError:
                with pytest.raises(TypeError):
                    stats.extreme(is_min=is_min)
                continue
            new = stats.extreme(is_min=is_min)
            assert str(new) == str(old) and type(new) is type(old), (name, is_min)


def test_quality_validator_reads_a_column_once_for_several_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"isna": 0}
    real = pd.Series.isna

    def counting_isna(self: pd.Series) -> pd.Series:
        calls["isna"] += 1
        return real(self)

    monkeypatch.setattr(pd.Series, "isna", counting_isna)
    df = pd.DataFrame({"x": [1.0, None, 3.0, 3.0]})
    contract = _contract(quality=[
        {"column": "x", "max_null_percentage": 50, "max_duplicate_percentage": 50, "min_value": 0},
        {"column": "x", "max_value": 10},
    ])
    results = QualityValidator().validate(df, contract, None)
    assert [r.status.value for r in results] == ["PASS"] * 4
    assert calls["isna"] == 1


# ── end to end: the same results on random data, from pandas and from Arrow ──

def _random_frame(seed: int, n: int = 2_000) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    nulls = rng.random(n) < 0.05
    table = pa.table({
        "id": pa.array([f"F{i % (n // 3):05d}" for i in range(n)]),
        "period": pa.array(np.array(["2024-01", "2024-02", "2024-03"])[rng.integers(0, 3, n)]),
        "segment": pa.array(np.array(["retail", "sme", "corp", "other"])[rng.integers(0, 4, n)]),
        "stage": pa.array(rng.integers(1, 5, n), mask=nulls),
        "balance": pa.array(np.round(rng.normal(100, 80, n), 2), mask=rng.random(n) < 0.02),
        "flag": pa.array(rng.random(n) < 0.5, mask=nulls),
        "rate": pa.array([Decimal(int(v)) / 100 for v in rng.integers(0, 900, n)], pa.decimal128(9, 4)),
        "opened": pa.array(rng.integers(18_000, 19_000, n).astype("int32"), pa.int32()).cast(pa.date32()),
        "unused": pa.array(rng.random(n)),
    })
    return table


_PERF_CONTRACT = {
    "schema": {"columns": [
        {"name": "id", "type": "string", "nullable": False},
        {"name": "segment", "type": "string", "allowed_values": ["retail", "sme", "corp"]},
        {"name": "stage", "type": "integer", "nullable": False, "allowed_values": [1, 2, 3]},
        {"name": "balance", "type": "float", "nullable": False},
        {"name": "flag", "type": "boolean"},
        {"name": "rate", "type": "decimal", "nullable": False},
        {"name": "opened", "type": "date"},
    ]},
    "periods": {"column": "period"},
    "quality": [
        {"column": "id", "max_duplicate_percentage": 50, "max_null_percentage": 0},
        {"column": "balance", "max_null_percentage": 1, "min_value": 0, "max_value": 300},
        {"column": "stage", "max_duplicate_percentage": 99, "min_value": 1},
        {"column": "rate", "min_value": 0, "max_value": 8},
        {"column": "segment", "max_duplicate_percentage": 99},
    ],
    "business_rules": [{"name": "BR", "expression": "stage <= 3 or flag", "key": ["id"]}],
}


@pytest.mark.parametrize("seed", range(3))
def test_arrow_input_gives_the_same_results_as_pandas_input(seed: int) -> None:
    table = _random_frame(seed)
    contract = _contract(**_PERF_CONTRACT)
    from_pandas = engine.validate_dataframe(engine.arrow_to_pandas(table), contract)
    from_arrow = engine.validate_dataframe(table, contract)
    from_batch = engine.validate_dataframe(table.combine_chunks().to_batches()[0], contract)
    assert from_pandas.overall_status.value == "BREACH"
    assert _dump(from_arrow.clause_results) == _dump(from_pandas.clause_results)
    assert _dump(from_batch.clause_results) == _dump(from_pandas.clause_results)
    assert from_arrow.row_count == from_pandas.row_count == table.num_rows


def test_arrow_input_converts_only_the_columns_the_contract_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    converted: list[list[str]] = []
    real = engine.arrow_to_pandas

    def spy(table: pa.Table) -> pd.DataFrame:
        converted.append(table.column_names)
        return real(table)

    monkeypatch.setattr(engine, "arrow_to_pandas", spy)
    table = _random_frame(0)
    engine.validate_dataframe(table, _contract(quality=[{"column": "balance", "min_value": 0}]))
    assert converted == [["balance"]]
    # No column the contract names exists: one column is kept, so the row count survives.
    result = engine.validate_dataframe(table, _contract(quality=[{"column": "missing", "min_value": 0}]))
    assert converted[-1] == ["id"]
    assert result.row_count == table.num_rows
    # A contract that may read any column (here: no extra columns allowed) converts the whole table.
    engine.validate_dataframe(table, _contract(schema={"columns": [], "enforce_no_extra_columns": True}))
    assert converted[-1] == table.column_names


def test_arrow_input_with_a_repeated_column_name_is_converted_whole() -> None:
    table = pa.table([pa.array([1, 2]), pa.array([3, 4])], names=["x", "x"])
    result = engine.validate_dataframe(table, _contract(quality=[{"column": "x", "min_value": 0}]))
    assert [r.clause_type for r in result.clause_results] == ["schema.duplicate_columns", "quality.min_value"]


def test_a_batch_holding_every_row_is_not_copied() -> None:
    df = engine.arrow_to_pandas(_random_frame(1))
    contract = _contract(**_PERF_CONTRACT)
    selection = engine._select_batch(df, contract, "2024-01..2024-03")
    assert selection.rows is df
    narrower = engine._select_batch(df, contract, "2024-02..2024-03")
    assert len(narrower.rows) < len(df)
    whole = engine.validate_dataframe(df, contract, periods="2024-01..2024-03")
    unbounded = engine.validate_dataframe(df, contract)
    assert _dump(whole.clause_results) == _dump(unbounded.clause_results)


def test_schema_results_unchanged_on_random_data() -> None:
    """The schema validator's output on the random frame, written out in full,
    so a change to any check's result or wording shows up here."""
    df = engine.arrow_to_pandas(_random_frame(2, n=300))
    results = SchemaValidator().validate(df, _contract(**_PERF_CONTRACT), None)
    statuses = {(r.clause_type, r.clause_target): r.status.value for r in results}
    assert statuses == {
        ("schema.column_type", "id"): "PASS", ("schema.column_nullable", "id"): "PASS",
        ("schema.column_type", "segment"): "PASS", ("schema.allowed_values", "segment"): "FAIL",
        ("schema.column_type", "stage"): "PASS", ("schema.column_nullable", "stage"): "FAIL",
        ("schema.allowed_values", "stage"): "FAIL",
        ("schema.column_type", "balance"): "PASS", ("schema.column_nullable", "balance"): "FAIL",
        ("schema.column_type", "flag"): "PASS",
        ("schema.column_type", "rate"): "PASS", ("schema.column_nullable", "rate"): "PASS",
        ("schema.column_type", "opened"): "PASS",
    }
    observed = {r.clause_target: r.observed for r in results if r.clause_type == "schema.allowed_values"}
    assert observed == {
        "segment": {"unexpected": ["other"], "count": 1},
        "stage": {"unexpected": _old_unexpected(df["stage"], [1, 2, 3]), "count": 1},
    }
