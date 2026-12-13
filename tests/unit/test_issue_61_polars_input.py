"""Issue #61: Polars DataFrame and LazyFrame input.

A Polars frame becomes Arrow and takes the PyArrow path, so every test
compares its result with the same data given as pandas or PyArrow. These
tests need the ``polars`` extra; tests/unit/test_issue_61_polars_optional.py
covers a run without it.
"""
from __future__ import annotations

import datetime as dt
import decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from akad import DataContractBreachError, DataContractValidator, engine, polars_input
from akad.readers.base import arrow_to_pandas
from tests.unit.test_issue_73_read_pushdown import (
    FILTERED_KINDS,
    PUSHDOWN_CONTRACT,
    _contract,
    _dump,
    _events,
    _gl,
    _pushdown_table,
    _snapshot,
    _write_every_family,
)

pl = pytest.importorskip("polars")
pytest.importorskip("duckdb")


def _lazy(table: pa.Table) -> Any:
    return pl.from_arrow(table).lazy()


def _without_freshness(result: dict[str, Any]) -> dict[str, Any]:
    result["clause_results"] = [r for r in result["clause_results"] if r["clause_type"] != "freshness"]
    return result


# ── one contract, every rule family, four kinds of input ────────────────────

@pytest.mark.parametrize("periods", [None, "2024-03..2024-04", "2024-06", "2024-01"])
def test_pandas_arrow_polars_eager_and_lazy_give_identical_results(tmp_path: Path, periods: str | None) -> None:
    """The every-family contract of #73 (NULL keys, NULL periods, NaN, a
    repeated key, an unused column) gives the same to_dict() for every input."""
    contract = _write_every_family(tmp_path)
    snapshot, gl, events = _snapshot(), _gl(), _events()

    def run(convert: Any) -> dict[str, Any]:
        return _dump(engine.validate_dataframe(
            convert(snapshot), contract, datasets={"gl": convert(gl), "events": convert(events)}, periods=periods,
        ))

    by_arrow = run(lambda t: t)
    by_pandas = run(arrow_to_pandas)
    by_eager = run(pl.from_arrow)
    by_lazy = run(_lazy)
    by_path = _dump(engine.validate(contract, periods=periods))
    assert by_arrow == by_pandas == by_eager == by_lazy == by_path
    statuses = {r["clause_target"]: r["status"] for r in by_lazy["clause_results"] if r.get("rule_id")}
    assert {"RW-1", "AG-1", "RC-LK", "TP-CONT", "TR-3"} <= set(statuses)
    if periods is None:
        assert "FAIL" in statuses.values()


def test_gated_validator_accepts_polars_frames() -> None:
    contract = _contract({"quality": [{"column": "amount", "min_value": 0}],
                          "periods": {"column": "period", "keys": {"snapshot": ["fid"]}},
                          "row_rules": [{"name": "RW", "expect": "amount >= 0", "key": ["fid"]}]})
    validator = DataContractValidator(contract=contract, on_breach="fail")
    for frame in (pl.from_arrow(_snapshot()), _lazy(_snapshot())):
        with pytest.raises(DataContractBreachError) as caught:
            validator.validate_dataframe(frame)
        assert "row_rule(RW)" in str(caught.value)
    warn = DataContractValidator(contract=contract, on_breach="warn")
    assert _dump(warn.validate_dataframe(_lazy(_snapshot()))) == _dump(warn.validate_dataframe(_snapshot()))


# ── LazyFrame: projection and period filter in the query ────────────────────

def _spy_collect(monkeypatch: pytest.MonkeyPatch) -> list[polars_input.LazyPrimary]:
    collected: list[polars_input.LazyPrimary] = []
    original = polars_input.collect_primary

    def spy(*args: Any, **kwargs: Any) -> polars_input.LazyPrimary:
        out = original(*args, **kwargs)
        collected.append(out)
        return out

    monkeypatch.setattr(polars_input, "collect_primary", spy)
    return collected


def test_lazyframe_collects_only_the_columns_the_contract_reads(tmp_path: Path, monkeypatch) -> None:
    contract = _write_every_family(tmp_path)
    collected = _spy_collect(monkeypatch)
    engine.validate_dataframe(_lazy(_snapshot()), contract, datasets={"gl": _lazy(_gl()), "events": _events()})
    names = set(collected[0].table.column_names)
    assert "unused_col" not in names
    assert {"fid", "period", "amount", "stage", "flag", "seg"} <= names


def test_further_polars_datasets_are_cut_to_the_planned_columns(tmp_path: Path, monkeypatch) -> None:
    contract = _write_every_family(tmp_path)
    seen: dict[tuple[str, ...], int] = {}
    original = polars_input.frame_to_arrow

    def spy(frame: Any, columns: set[str] | None) -> pa.Table:
        out = original(frame, columns)
        seen[tuple(out.column_names)] = out.num_rows
        return out

    monkeypatch.setattr(polars_input, "frame_to_arrow", spy)
    engine.validate_dataframe(_snapshot(), contract, datasets={"gl": _lazy(_gl()), "events": pl.from_arrow(_events())})
    gl_columns = next(c for c in seen if "account" in c)
    assert "note" not in gl_columns


@pytest.mark.parametrize("kind", [*FILTERED_KINDS, "float"])
@pytest.mark.parametrize("periods", ["2024-03", "2024-02..2024-03", "2024-06"])
@pytest.mark.parametrize("sql_rules", [True, False])
def test_lazyframe_period_filter_gives_the_same_result(monkeypatch, kind: str, periods: str, sql_rules: bool) -> None:
    table = _pushdown_table(kind)
    sections = dict(PUSHDOWN_CONTRACT)
    if not sql_rules:
        sections = {k: v for k, v in sections.items() if not k.endswith("_rules")}
    contract = _contract(sections)
    collected = _spy_collect(monkeypatch)
    lazy = _dump(engine.validate_dataframe(_lazy(table), contract, periods=periods))
    eager = _dump(engine.validate_dataframe(pl.from_arrow(table), contract, periods=periods))
    arrow = _dump(engine.validate_dataframe(table, contract, periods=periods))
    assert lazy == eager == arrow
    if kind == "float":
        assert collected[0].table.num_rows == table.num_rows  # no exact filter on floats
    else:
        assert collected[0].table.num_rows < table.num_rows


def test_scan_parquet_lazyframe_matches_the_parquet_reader(tmp_path: Path) -> None:
    contract = _write_every_family(tmp_path)
    for periods in (None, "2024-04"):
        by_path = _without_freshness(_dump(engine.validate(contract, periods=periods)))
        by_scan = _dump(engine.validate_dataframe(
            pl.scan_parquet(tmp_path / "snapshot.parquet"), contract, periods=periods,
            datasets={"gl": pl.scan_parquet(tmp_path / "gl.parquet"),
                      "events": pl.scan_parquet(tmp_path / "events.parquet")},
        ))
        assert by_scan == by_path


def test_volume_counts_every_row_when_a_lazyframe_is_filtered(monkeypatch) -> None:
    table = pa.table({"period": ["2024-01"] * 5 + ["2024-04"] * 2, "x": list(range(7))})
    contract = _contract({"volume": {"min_rows": 6, "max_drop_percentage": 50}, "periods": {"column": "period"}})
    collected = _spy_collect(monkeypatch)
    result = engine.validate_dataframe(_lazy(table), contract, periods="2024-04")
    assert collected[0].table.num_rows == 2 and collected[0].volume is not None
    by_type = {r.clause_type: r for r in result.clause_results}
    assert by_type["volume.min_rows"].observed == {"rows": 7}
    assert by_type["volume.max_drop_percentage"].observed["earlier_period"] == "2024-01"
    assert result.row_count == 2
    assert _dump(result) == _dump(engine.validate_dataframe(table, contract, periods="2024-04"))


def test_unreadable_periods_survive_the_lazy_filter() -> None:
    table = pa.table({"period": ["2024-01", "2024-02", "bad", None, "2024-13"], "x": [1, 2, 3, 4, 5]})
    contract = _contract({"periods": {"column": "period"}, "row_rules": [{"name": "r", "expect": "x > 0"}],
                          "temporal_rules": [{"name": "c", "kind": "continuity", "key": ["x"]}]})
    lazy = engine.validate_dataframe(_lazy(table), contract, periods="2024-02")
    assert _dump(lazy) == _dump(engine.validate_dataframe(arrow_to_pandas(table), contract, periods="2024-02"))
    assert lazy.row_count == 4


def test_case_colliding_polars_columns_are_kept_and_reported() -> None:
    contract = _contract(
        {"periods": {"column": "period"}, "row_rules": [{"name": "r", "expect": "x > 0"}],
         "aggregate_rules": [{"name": "a", "dataset": "other", "unique": ["k"]}]},
        datasets={"other": {"format": "parquet", "location": "/tmp/o.parquet"}},
    )
    snapshot = pa.table({"period": ["2024-01"], "x": [1], "X": [2]})
    other = pa.table({"k": [1], "v": [1], "V": [2]})
    lazy = _dump(engine.validate_dataframe(_lazy(snapshot), contract, datasets={"other": _lazy(other)}))
    assert lazy == _dump(engine.validate_dataframe(snapshot, contract, datasets={"other": other}))
    messages = {r["clause_target"]: r["message"] for r in lazy["clause_results"]}
    assert "collision" in messages["a"]


# ── errors ──────────────────────────────────────────────────────────────────

def test_a_lazyframe_that_cannot_be_collected_is_an_error_result(tmp_path: Path) -> None:
    contract = _contract({"quality": [{"column": "amount", "min_value": 0}]})
    result = engine.validate_dataframe(pl.scan_parquet(tmp_path / "missing.parquet"), contract)
    assert result.overall_status.value == "ERROR"
    assert (result.error_message or "").startswith("Failed to read dataset:")
    assert result.run_id is not None


def test_a_further_lazyframe_that_cannot_be_collected_errors_its_rules(tmp_path: Path) -> None:
    contract = _contract(
        {"periods": {"column": "period"}, "aggregate_rules": [{"name": "a", "dataset": "other", "unique": ["k"]}]},
        datasets={"other": {"format": "parquet", "location": "/tmp/o.parquet"}},
    )
    result = engine.validate_dataframe(_snapshot(), contract,
                                       datasets={"other": pl.scan_parquet(tmp_path / "missing.parquet")})
    rule = next(r for r in result.clause_results if r.rule_id == "a")
    assert rule.status.value == "ERROR"


def test_other_polars_objects_are_refused_with_a_clear_message() -> None:
    contract = _contract({"quality": [{"column": "amount", "min_value": 0}]})
    with pytest.raises(TypeError, match=r"polars DataFrame or LazyFrame, got polars Series.*to_frame"):
        engine.validate_dataframe(pl.Series("amount", [1.0]), contract)


def test_an_old_polars_release_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(pl, "__version__", "0.20.31")
    contract = _contract({"quality": [{"column": "amount", "min_value": 0}]})
    with pytest.raises(TypeError, match=r"polars 0\.20\.31 is too old.*akad-framework\[polars\]"):
        engine.validate_dataframe(pl.DataFrame({"amount": [1.0]}), contract)


# ── Polars types ────────────────────────────────────────────────────────────

def _typed_frame() -> Any:
    return pl.DataFrame({
        "fid": ["F1", "F2", None, "F4"],
        "period": ["2024-01", "2024-01", "2024-02", None],
        "cat": pl.Series(["x", "y", None, "x"], dtype=pl.Categorical),
        "enum": pl.Series(["lo", "hi", "lo", None], dtype=pl.Enum(["lo", "hi"])),
        "dec": pl.Series([decimal.Decimal("1.10"), None, decimal.Decimal("-2.25"), decimal.Decimal("3.00")],
                         dtype=pl.Decimal(10, 2)),
        "ts": pl.Series([dt.datetime(2024, 1, 1, 9), None, dt.datetime(2024, 2, 1), dt.datetime(2024, 2, 2)])
              .dt.replace_time_zone("Asia/Kuala_Lumpur"),
        "day": [dt.date(2024, 1, 1), None, dt.date(2024, 2, 1), dt.date(2024, 2, 2)],
        "dur": [dt.timedelta(hours=1), None, dt.timedelta(days=2), dt.timedelta(0)],
        "items": [[1, 2], None, [], [3]],
        "info": [{"a": 1, "b": "p"}, None, {"a": 2, "b": None}, {"a": None, "b": "q"}],
        "nothing": pl.Series([None] * 4, dtype=pl.Null),
        "n": pl.Series([2**60 + 1, None, 3, 4], dtype=pl.Int64),
        "ok": [True, None, False, True],
        "raw": [b"a", None, b"c", b"d"],
    })


TYPED_CONTRACT: dict[str, Any] = {
    "schema": {"columns": [
        {"name": "cat", "type": "string", "allowed_values": ["x", "y"]},
        {"name": "enum", "type": "string", "allowed_values": ["lo"]},
        {"name": "dec", "type": "decimal"},
        {"name": "ts", "type": "timestamp", "timezone_aware": True},
        {"name": "day", "type": "date"},
        {"name": "n", "type": "integer"},
        {"name": "ok", "type": "boolean"},
    ]},
    "quality": [{"column": "n", "min_value": 3}, {"column": "dec", "max_null_percentage": 0}],
    "business_rules": [{"name": "BR-DEC", "expression": "dec >= 0", "key": ["fid"]}],
    "periods": {"column": "period", "keys": {"snapshot": ["fid"]}},
    "row_rules": [
        {"name": "RW-CAT", "expect": "cat == 'x'", "key": ["fid"]},
        {"name": "RW-ENUM", "where": "notnull(enum)", "expect": "enum == 'lo'", "key": ["fid"]},
        {"name": "RW-DEC", "expect": "dec >= 0", "key": ["fid"]},
        {"name": "RW-TS", "expect": "days_between(ts, period_end(period)) >= 29", "key": ["fid"]},
        {"name": "RW-DAY", "expect": "days_between(day, period_end(period)) >= 29", "key": ["fid"]},
        {"name": "RW-N", "expect": "n > 3", "key": ["fid"]},
        {"name": "RW-OK", "expect": "ok", "key": ["fid"]},
        {"name": "RW-NULL", "where": "isnull(nothing)", "expect": "True"},
    ],
    "aggregate_rules": [
        {"name": "AG-CAT", "group_by": ["cat"], "measures": {"n": {"count": "*"}}, "expect": "n <= 1"},
        {"name": "AG-DEC", "measures": {"s": {"sum": "dec"}}, "expect": "s >= 0"},
        # (DuckDB 1.1 reads a NULL Arrow struct as a struct of NULLs, so `info`
        # is only carried through, not counted)
        {"name": "AG-ROWS", "measures": {"n": {"count": "items"}, "d": {"count": "dur"}},
         "expect": "n == 3 and d == 3"},
    ],
}


def _statuses(result: dict[str, Any]) -> dict[str, str]:
    return {f"{r['clause_type']}({r['clause_target']})": r["status"] for r in result["clause_results"]}


def test_polars_types_map_to_what_the_arrow_path_expects() -> None:
    frame = _typed_frame()
    contract = _contract(TYPED_CONTRACT)
    eager = _dump(engine.validate_dataframe(frame, contract))
    lazy = _dump(engine.validate_dataframe(frame.lazy(), contract))
    arrow = _dump(engine.validate_dataframe(polars_input.normalise_types(frame.to_arrow()), contract))
    assert eager == lazy == arrow
    statuses = _statuses(eager)
    assert "ERROR" not in statuses.values(), statuses
    for column in ("cat", "enum", "dec", "ts", "day", "n", "ok"):
        assert statuses[f"schema.column_type({column})"] == "PASS", column
    assert statuses["schema.allowed_values(cat)"] == "PASS"
    assert statuses["schema.allowed_values(enum)"] == "FAIL"  # "hi"
    by_rule = {r["clause_target"]: r for r in eager["clause_results"] if r.get("rule_id")}
    assert by_rule["RW-CAT"]["observed"]["violating_keys"] == 2   # "y" and NULL
    assert by_rule["RW-ENUM"]["observed"]["violating_keys"] == 1  # "hi"
    assert by_rule["RW-DEC"]["observed"]["violating_keys"] == 2   # NULL and -2.25
    # NULL ts and NULL period; 2024-02-01 00:00 +08 is 2024-01-31 in UTC (the session time zone)
    assert by_rule["RW-TS"]["observed"]["violating_keys"] == 2
    assert by_rule["RW-DAY"]["observed"]["violating_keys"] == 3   # NULL day, NULL period, 28 days
    assert by_rule["RW-N"]["observed"]["violating_keys"] == 2     # NULL and 3
    assert by_rule["RW-OK"]["observed"]["violating_keys"] == 2    # NULL and False
    assert by_rule["RW-NULL"]["status"] == "PASS"
    assert by_rule["AG-ROWS"]["status"] == "PASS"
    assert by_rule["AG-DEC"]["status"] == "PASS"   # 1.10 - 2.25 + 3.00
    assert by_rule["AG-CAT"]["status"] == "FAIL"   # two "x"


def test_large_integers_stay_exact_on_the_pandas_side() -> None:
    """Integers with a NULL reach the row-level checks as Int64 (#48): as
    float64, 2**60 + 1 would equal 2**60 and the rule would count 3 rows."""
    frame = pl.DataFrame({"n": pl.Series([2**60 + 1, 2**60, None], dtype=pl.Int64)})
    contract = _contract({"business_rules": [{"name": "BR", "expression": f"n != {2**60}"}]})
    for data in (frame, frame.lazy()):
        result = engine.validate_dataframe(data, contract)
        assert "violated by 2 row(s)" in result.clause_results[0].message  # 2**60 and NULL


def _casts_views() -> bool:
    try:
        pa.array(["a"], pa.string_view()).cast(pa.large_string())
    except pa.ArrowNotImplementedError:
        return False
    return True


def test_normalise_types_decodes_categoricals() -> None:
    table = pl.DataFrame({
        "c": pl.Series(["x", None, "y"], dtype=pl.Categorical),
        "e": pl.Series(["lo", "hi", None], dtype=pl.Enum(["lo", "hi"])),
    }).to_arrow()
    out = polars_input.normalise_types(table)
    assert out.schema.types == [pa.large_string(), pa.large_string()]
    assert all(not f.metadata for f in out.schema)
    assert out.to_pylist() == table.to_pylist()


@pytest.mark.skipif(not _casts_views(), reason="this pyarrow cannot cast string views")
def test_normalise_types_replaces_string_views() -> None:
    """Polars writes no views by default, but CompatLevel.newest() does."""
    views = pa.table({
        "s": pa.array(["a", None], pa.string_view()),
        "b": pa.array([b"a", None], pa.binary_view()),
        "l": pa.array([["a"], None], pa.list_(pa.string_view())),
        "fl": pa.array([["a"], None], pa.list_(pa.string_view(), 1)),
        "st": pa.array([{"v": "a"}, None], pa.struct([("v", pa.string_view())])),
        "c": pa.array(["x", None]).dictionary_encode(),
        "i": pa.array([1, 2]),
    })
    out = polars_input.normalise_types(views)
    assert out.schema.types == [
        pa.large_string(), pa.large_binary(), pa.list_(pa.large_string()), pa.list_(pa.large_string(), 1),
        pa.struct([("v", pa.large_string())]), pa.string(), pa.int64(),
    ]
    assert out.column("i").chunks[0].buffers()[1].address == views.column("i").chunks[0].buffers()[1].address
    assert out.to_pylist() == views.to_pylist()
    if hasattr(pl, "CompatLevel"):  # polars >= 1.1
        newest = pl.DataFrame({"s": ["a", None], "c": pl.Series(["x", "y"], dtype=pl.Categorical)}).to_arrow(
            compat_level=pl.CompatLevel.newest()
        )
        assert polars_input.normalise_types(newest).schema.types == [pa.large_string(), pa.large_string()]


def test_columns_that_need_no_change_are_shared_not_copied() -> None:
    frame = pl.DataFrame({"x": [1.0, 2.0, 3.0], "n": [1, 2, 3]})
    table = frame.to_arrow()
    table = table.set_column(1, table.schema.field(1).with_metadata({"_PL_X": "1"}), table.column(1))
    out = polars_input.normalise_types(table.replace_schema_metadata({"k": "v"}))
    assert out.schema.metadata is None and out.schema.field("n").metadata is None
    assert out.column("x").chunks[0].buffers()[1].address == table.column("x").chunks[0].buffers()[1].address


def test_is_polars_recognises_frames_and_nothing_else() -> None:
    assert polars_input.is_polars(pl.DataFrame({"a": [1]}))
    assert polars_input.is_polars(pl.LazyFrame({"a": [1]}))
    assert polars_input.is_polars(pl.Series([1]))
    assert not polars_input.is_polars(_snapshot())
    assert not polars_input.is_polars(arrow_to_pandas(_snapshot()))


def test_period_filter_handles_a_parquet_written_period_column(tmp_path: Path, monkeypatch) -> None:
    """The scan's period filter on a date column skips rows outside the window."""
    table = pa.table({"period": [dt.date(2024, m, 1) for m in range(1, 7)], "x": list(range(6))})
    pq.write_table(table, tmp_path / "s.parquet")
    contract = _contract({"periods": {"column": "period"}, "row_rules": [{"name": "r", "expect": "x >= 0"}]})
    collected = _spy_collect(monkeypatch)
    result = engine.validate_dataframe(pl.scan_parquet(tmp_path / "s.parquet"), contract, periods="2024-04")
    assert collected[0].table.num_rows == 2  # 2024-03 (the look-back of the SQL rules) and 2024-04
    assert result.row_count == 1
