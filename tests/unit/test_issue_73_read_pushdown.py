"""Issue #73: read only what the contract uses, push the periods of a run
down to the Parquet scan, and run the SQL rules on Arrow data.

Every test that changes how data is read compares the result with the same
data validated in memory, so the change is checked to give identical results.
"""
from __future__ import annotations

import datetime as dt
import math
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest

from akad import engine
from akad.models import contract as models
from akad.models.contract import DataContract
from akad.read_plan import (
    _COLUMN_FIELDS,
    _COLUMN_LIST_FIELDS,
    _EXPRESSION_FIELDS,
    _NESTED_FIELDS,
    _OTHER_FIELDS,
    MAX_FILTER_VALUES,
    period_filter,
    read_plan,
    rule_columns,
)
from akad.readers.base import arrow_to_pandas
from akad.readers.parquet_reader import ParquetReader
from akad.rules.context import RuleContext
from akad.rules.expr import ExpressionError, expression_names

pytest.importorskip("duckdb")

MONTHS = [f"2024-{m:02d}" for m in range(1, 7)]
SOURCE = {"doc": "t", "status": "VERIFIED"}


def _contract(sections: dict[str, Any], location: str = "/tmp/x.parquet", datasets: dict | None = None) -> DataContract:
    raw: dict[str, Any] = {
        "apiVersion": "datacontract/v1", "kind": "DataContract",
        "metadata": {"name": "t73", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": location},
    }
    if datasets:
        raw["datasets"] = datasets
    raw.update(sections)
    return DataContract.model_validate(raw)


def _dump(result: Any) -> dict[str, Any]:
    out = result.to_dict()
    for key in ("run_id", "duration_ms", "validated_at"):
        out.pop(key, None)
    return out


# ── the contract and data of the equivalence tests ───────────────────────────

def _snapshot() -> pa.Table:
    """Three facilities over six months, with a NULL key, NULL periods, a
    NaN amount, a repeated key and a column no rule reads."""
    rows: list[tuple[Any, ...]] = []
    for i, month in enumerate(MONTHS):
        for fid in ("F1", "F2", "F3"):
            if fid == "F3" and month == "2024-04":
                continue  # a gap: continuity breaks for F3
            amount = 100.0 + 10 * i if fid != "F2" else 500.0 - 50 * i
            stage = 3 if (fid == "F2" and i >= 3) else (1 if i < 2 or fid == "F1" else 2)
            flag = fid == "F1" and i in (1, 2, 3)
            rows.append((fid, month, amount, stage, flag, "retail" if fid != "F3" else "sme"))
    rows += [
        (None, "2024-03", 50.0, 1, False, "retail"),        # NULL key
        ("F1", None, -5.0, 2, True, "retail"),               # NULL period, negative amount
        ("F4", "2024-05", float("nan"), None, None, "sme"),  # NaN amount, NULL stage and flag
        ("F1", "2024-05", 1.0, 1, False, "retail"),          # a second F1 row in 2024-05
    ]
    fid, period, amount, stage, flag, seg = (list(c) for c in zip(*rows, strict=True))
    return pa.table({
        "fid": pa.array(fid, pa.string()),
        "period": pa.array(period, pa.string()),
        "amount": pa.array(amount, pa.float64()),  # from a list, NaN stays NaN (not null)
        "stage": pa.array(stage, pa.int64()),
        "flag": pa.array(flag, pa.bool_()),
        "seg": pa.array(seg, pa.string()),
        "unused_col": pa.array([f"u{i}" for i in range(len(fid))]),
    })


def _gl() -> pa.Table:
    periods, accounts, amounts = [], [], []
    for month in MONTHS:
        for account, amount in (("GROSS", 400.0), ("RESERVE", 4.0)):
            periods.append(month)
            accounts.append(account)
            amounts.append(amount)
    periods.append(None)
    accounts.append("GROSS")
    amounts.append(1.0)
    return pa.table({"period": periods, "account": accounts, "amount": amounts, "note": ["n"] * len(periods)})


def _events() -> pa.Table:
    return pa.table({
        "fid": pa.array(["F1", "F2", None, "F3"]),
        "event_date": pa.array([dt.date(2024, 2, 10), dt.date(2024, 4, 3), dt.date(2024, 3, 1), dt.date(2023, 12, 1)]),
        "kind": pa.array(["A", "B", "A", "B"]),
        "amount": pa.array([1.0, None, 2.0, 3.0]),
    })


EVERY_FAMILY: dict[str, Any] = {
    "schema": {"columns": [
        {"name": "fid", "type": "string"}, {"name": "period", "type": "string"},
        {"name": "amount", "type": "float"}, {"name": "stage", "type": "integer", "allowed_values": [1, 2, 3]},
    ]},
    "volume": {"min_rows": 1, "max_drop_percentage": 50, "max_spike_percentage": 50},
    "quality": [{"column": "amount", "min_value": 0, "max_null_percentage": 0}],
    "business_rules": [{"name": "BR-1", "expression": "stage <= 2 or flag", "key": ["fid", "period"]}],
    "periods": {"column": "period", "grain": "month", "keys": {"snapshot": ["fid"], "gl": ["account"]}},
    "row_rules": [
        {"name": "RW-1", "expect": "amount >= 0"},
        {"name": "RW-2", "where": "stage >= 2", "expect": "flag or col('seg') == 'sme'", "key": ["fid"]},
    ],
    "aggregate_rules": [
        {"name": "AG-1", "unique": ["fid", "period"]},
        {"name": "AG-2", "group_by": ["period"], "measures": {"total": {"sum": "amount"}}, "expect": "total <= 1000"},
        {"name": "AG-3", "dataset": "gl", "group_by": ["period"],
         "measures": {"g": {"sum": "amount", "where": "account == 'GROSS'"}}, "expect": "g >= 400"},
    ],
    "reconciliation_rules": [
        {"name": "RC-EQ", "kind": "equal", "by": ["period"],
         "left": {"dataset": "snapshot", "measure": {"sum": "amount"}},
         "right": {"dataset": "gl", "where": "account == 'GROSS'", "measure": {"sum": "amount"}},
         "tolerance": {"abs": 0.5}, "source": SOURCE},
        {"name": "RC-CMP", "kind": "compare", "by": ["period"],
         "sides": {"s": {"dataset": "snapshot", "measures": {"n": {"count": "*"}}},
                   "g": {"dataset": "gl", "measures": {"r": {"max": "amount", "where": "account == 'RESERVE'"}}}},
         "expect": "s.n <= g.r"},
        {"name": "RC-EX", "kind": "exists", "left": {"dataset": "snapshot", "where": "flag"},
         "right": {"dataset": "events"}, "on": ["fid"],
         "match_where": "right.event_date <= period_end(left.period)"},
        {"name": "RC-NEX", "kind": "not_exists", "left": {"dataset": "snapshot", "where": "stage == 3"},
         "right": {"dataset": "events", "where": "kind == 'B'"}, "on": ["fid"]},
        {"name": "RC-LK", "kind": "lookup", "left": {"dataset": "snapshot"},
         "lookups": [{"name": "e", "dataset": "events", "on": ["fid"],
                      "measures": {"n": {"count": "*"}, "s": {"sum": "amount"}}}],
         "expect": "e.n == 0 or e.s < amount"},
    ],
    "temporal_rules": [
        {"name": "TP-CONT", "kind": "continuity", "when_previous": "amount > 0"},
        {"name": "TP-PREV", "kind": "compare_previous", "expect": "cur.amount >= prev.amount - 60"},
        {"name": "TP-RUN", "kind": "max_run", "cond": "flag", "max": 2},
    ],
    "transition_rules": [
        {"name": "TR-1", "state": "stage", "from": 2, "to": 3, "forbid": True},
        {"name": "TR-2", "state": "stage", "allowed_transitions": [[1, 1], [1, 2], [2, 2], [3, 3]]},
        {"name": "TR-3", "state": "stage", "from": 1, "to": 2, "forbid": True,
         "when_exists": {"dataset": "events", "on": ["fid"], "match_where": "right.kind == 'A'"}},
    ],
}


def _write_every_family(tmp_path: Path) -> DataContract:
    for name, table in (("snapshot", _snapshot()), ("gl", _gl()), ("events", _events())):
        pq.write_table(table, tmp_path / f"{name}.parquet")
    datasets = {
        "gl": {"format": "parquet", "location": (tmp_path / "gl.parquet").as_posix()},
        "events": {"format": "parquet", "location": (tmp_path / "events.parquet").as_posix()},
        # declared but used by no rule: never read, so its missing file is no error
        "unused": {"format": "parquet", "location": (tmp_path / "missing.parquet").as_posix()},
    }
    return _contract(EVERY_FAMILY, (tmp_path / "snapshot.parquet").as_posix(), datasets)


@pytest.mark.parametrize("periods", [None, "2024-03..2024-04", "2024-06", "2024-01"])
def test_path_pandas_and_arrow_input_give_identical_results(tmp_path: Path, periods: str | None) -> None:
    contract = _write_every_family(tmp_path)
    snapshot, gl, events = _snapshot(), _gl(), _events()

    by_path = _dump(engine.validate(contract, periods=periods))
    by_arrow = _dump(engine.validate_dataframe(snapshot, contract, datasets={"gl": gl, "events": events},
                                               periods=periods))
    by_pandas = _dump(engine.validate_dataframe(
        arrow_to_pandas(snapshot), contract,
        datasets={"gl": arrow_to_pandas(gl), "events": arrow_to_pandas(events)}, periods=periods,
    ))
    assert by_path == by_arrow == by_pandas
    statuses = {r["clause_target"]: r["status"] for r in by_path["clause_results"] if r.get("rule_id")}
    # every rule ran; TP-PREV is an ERROR when 2024-05 (two F1 rows) is a previous period
    assert {rule for rule, status in statuses.items() if status == "ERROR"} <= {"TP-PREV"}, statuses
    assert {"RW-1", "AG-1", "RC-LK", "TP-CONT", "TR-3"} <= set(statuses)
    if periods is None:
        assert "FAIL" in statuses.values()


def test_every_family_contract_reads_only_used_columns_and_datasets(tmp_path: Path, monkeypatch) -> None:
    contract = _write_every_family(tmp_path)
    calls: list[tuple[str, list[str] | None, bool]] = []
    original = ParquetReader.read_arrow

    def spy(self, spec, *, columns=None, filters=None, dataset=None):
        calls.append((Path(spec.location).stem, columns, filters is not None))
        return original(self, spec, columns=columns, filters=filters, dataset=dataset)

    monkeypatch.setattr(ParquetReader, "read_arrow", spy)
    engine.validate(contract)
    read = {name: columns for name, columns, _ in calls}
    assert set(read) == {"snapshot", "gl", "events"}  # "unused" is never opened
    assert read["snapshot"] is not None and "unused_col" not in read["snapshot"]
    assert {"fid", "period", "amount", "stage", "flag", "seg"} <= set(read["snapshot"])
    assert read["gl"] is not None and "note" not in read["gl"]
    assert read["events"] is not None and {"fid", "event_date", "kind", "amount"} <= set(read["events"])


def test_arrow_input_converts_only_row_level_columns_to_pandas(monkeypatch) -> None:
    contract = _contract({
        "quality": [{"column": "amount", "min_value": 0}],
        "periods": {"column": "period", "keys": {"snapshot": ["fid"]}},
        "row_rules": [{"name": "RW", "expect": "stage >= 1"}],
    })
    converted: list[list[str]] = []
    original = engine.arrow_to_pandas

    def spy(table):
        converted.append(table.column_names)
        return original(table)

    monkeypatch.setattr(engine, "arrow_to_pandas", spy)
    result = engine.validate_dataframe(_snapshot(), contract)
    # pandas sees the columns of the row-level checks; the SQL rule reads Arrow
    assert converted == [["period", "amount"]]
    assert next(r for r in result.clause_results if r.rule_id == "RW").status.value == "FAIL"  # NULL stage


def test_nan_in_arrow_reads_as_null_like_pandas() -> None:
    table = pa.table({"period": ["2024-01"] * 3, "x": pa.array([1.0, float("nan"), None])})
    contract = _contract({
        "periods": {"column": "period"},
        "row_rules": [{"name": "NULL-X", "where": "isnull(x)", "expect": "False"},
                      {"name": "POS", "expect": "x > 0"}],
        "aggregate_rules": [{"name": "CNT", "measures": {"n": {"count": "x"}}, "expect": "n == 1"}],
    })
    assert pc.is_nan(table["x"]).to_pylist()[1] is True
    arrow = _dump(engine.validate_dataframe(table, contract))
    pandas = _dump(engine.validate_dataframe(arrow_to_pandas(table), contract))
    assert arrow == pandas
    counts = {r["clause_target"]: r["observed"]["violating_keys"] for r in arrow["clause_results"]}
    assert counts == {"NULL-X": 1, "POS": 1, "CNT": 0}


# ── the read plan ───────────────────────────────────────────────────────────

def test_rule_columns_per_dataset() -> None:
    contract = _contract(EVERY_FAMILY, datasets={
        "gl": {"format": "parquet", "location": "/tmp/gl.parquet"},
        "events": {"format": "parquet", "location": "/tmp/e.parquet"},
        "unused": {"format": "parquet", "location": "/tmp/u.parquet"},
    })
    columns = rule_columns(contract)
    assert set(columns) == {"snapshot", "gl", "events"}
    assert {"fid", "period", "amount", "stage", "flag", "seg"} <= columns["snapshot"]  # type: ignore[operator]
    assert "unused_col" not in columns["snapshot"]  # type: ignore[operator]
    assert {"period", "account", "amount"} <= columns["gl"]  # type: ignore[operator]
    assert {"fid", "event_date", "kind", "amount"} <= columns["events"]  # type: ignore[operator]
    plan = read_plan(contract)
    assert set(plan.datasets) == {"gl", "events"}
    assert plan.row_level == {"fid", "period", "amount", "stage", "flag"}
    assert plan.primary is not None and plan.row_level < plan.primary
    assert engine.required_columns(contract) == sorted(plan.primary)


def test_contract_with_sql_rules_is_pruned() -> None:
    contract = _contract({"periods": {"column": "p", "keys": {"snapshot": ["k"]}},
                          "row_rules": [{"name": "r", "expect": "a.b > 0 or c > col('odd name')"}]})
    assert engine.required_columns(contract) == ["b", "c", "k", "odd name", "p"]


def test_extra_validators_or_no_extra_columns_read_every_column() -> None:
    contract = _contract({"schema": {"columns": [], "enforce_no_extra_columns": True},
                          "row_rules": [{"name": "r", "expect": "x > 0"}]})
    assert engine.required_columns(contract) is None
    assert engine.required_columns(_contract({"row_rules": [{"name": "r", "expect": "x > 0"}]}), [object()]) is None


_RULE_MODELS = [
    models.RowRule, models.AggregateRule, models.ReconciliationRule, models.ReconciliationSide,
    models.LookupSpec, models.TemporalRule, models.RowFilter, models.ExistsSpec, models.RunSpec,
    models.TransitionRule, models.ToleranceSpec,
]


@pytest.mark.parametrize("model", _RULE_MODELS, ids=lambda m: m.__name__)
def test_every_rule_field_is_classified(model) -> None:
    """A field added to a rule model must say whether it names columns, or the
    read plan reads the rule's datasets whole (correct, but slower)."""
    if model is models.ToleranceSpec:
        return  # read through RuleMeta.tolerance, which holds no column names
    known = _EXPRESSION_FIELDS | _COLUMN_LIST_FIELDS | _COLUMN_FIELDS | _NESTED_FIELDS | _OTHER_FIELDS
    unknown = set(model.model_fields) - known
    assert not unknown, f"{model.__name__}: classify {sorted(unknown)} in akad/read_plan.py"


def test_expression_names() -> None:
    assert expression_names("a > 1 and left.b == coalesce(c, 0) or col('x y') == col('p', 'z')") == {
        "a", "b", "c", "x y", "z",
    }
    with pytest.raises(ExpressionError):
        expression_names("a >")


def test_unused_dataset_with_a_broken_spec_is_not_reported(tmp_path: Path) -> None:
    pq.write_table(pa.table({"period": ["2024-01"], "x": [1]}), tmp_path / "s.parquet")
    contract = _contract(
        {"periods": {"column": "period"}, "row_rules": [{"name": "r", "expect": "x > 0"}]},
        (tmp_path / "s.parquet").as_posix(),
        {"other": {"format": "parquet", "location": (tmp_path / "nope.parquet").as_posix()}},
    )
    result = engine.validate(contract)
    assert result.overall_status.value == "COMPLIANT", result.clause_results


# ── the period filter, per stored type ──────────────────────────────────────

def _month_values(kind: str) -> tuple[pa.Array, list[int | None]]:
    """A period column of *kind* and the month (1-6, None = no period) of each row."""
    months: list[int | None] = [1, 2, 2, 3, 3, 4, 5, 6, 6, None]
    if kind == "text":
        values: list[Any] = [None if m is None else f"2024-{m:02d}" for m in months]
        values[2] = " 2024-2"  # another spelling of 2024-02
        return pa.array([*values, "", "bad"]), [*months, None, None]
    if kind == "int":
        return pa.array([None if m is None else 202400 + m for m in months] + [-1], pa.int64()), [*months, None]
    if kind == "dictionary":
        return pa.array([None if m is None else f"2024-{m:02d}" for m in months]).dictionary_encode(), months
    if kind == "date":
        return pa.array([None if m is None else dt.date(2024, m, 28 if m % 2 else 1) for m in months]), months
    if kind == "timestamp":
        stamps = [None if m is None else dt.datetime(2024, m, 1) + dt.timedelta(days=27, hours=23) for m in months]
        return pa.array(stamps, pa.timestamp("us")), months
    if kind == "timestamp_tz":
        # 20:00 UTC on the last day of the previous month is 04:00 on the
        # first of the month in Kuala Lumpur (UTC+8): the month is read from
        # the wall-clock time, so these rows belong to month m.
        stamps = [
            None if m is None else dt.datetime(2024, m, 1, tzinfo=dt.UTC) - dt.timedelta(hours=4) for m in months
        ]
        return pa.array(stamps, pa.timestamp("us", tz="Asia/Kuala_Lumpur")), months
    if kind == "float":
        return pa.array([None if m is None else 202400.0 + m for m in months]), months
    raise AssertionError(kind)


FILTERED_KINDS = ["text", "int", "dictionary", "date", "timestamp", "timestamp_tz"]


@pytest.mark.parametrize("kind", [*FILTERED_KINDS, "float"])
def test_period_filter_keeps_window_and_rows_without_a_period(kind: str) -> None:
    values, months = _month_values(kind)
    table = pa.table({"period": values, "row": list(range(len(values)))})
    window = (dt.date(2024, 2, 1), dt.date(2024, 3, 1))
    expression = period_filter("period", values.type, "month", window, values)
    if kind == "float":
        assert expression is None  # no exact filter on floats: read whole, select in memory
        return
    assert expression is not None
    kept = set(table.filter(expression)["row"].to_pylist())
    wanted = {i for i, m in enumerate(months) if m is None or 2 <= m <= 3}
    assert wanted <= kept
    assert not ({i for i, m in enumerate(months) if m in (1, 5, 6)} & kept)


def test_period_filter_gives_up_on_too_many_distinct_values(monkeypatch) -> None:
    monkeypatch.setattr("akad.read_plan.MAX_FILTER_VALUES", 3)
    values = pa.array([f"2024-{m:02d}" for m in range(1, 7)])
    assert period_filter("period", values.type, "month", (dt.date(2024, 1, 1), dt.date(2024, 1, 1)), values) is None
    assert MAX_FILTER_VALUES == 100_000


def test_period_filter_is_none_when_every_value_is_kept() -> None:
    values = pa.array(["2024-02", "2024-03", None])
    assert period_filter("period", values.type, "month", (dt.date(2024, 1, 1), dt.date(2024, 6, 1)), values) is None


PUSHDOWN_CONTRACT: dict[str, Any] = {
    "schema": {"columns": [{"name": "fid", "type": "string"}, {"name": "amount", "type": "float"}]},
    "volume": {"min_rows": 3, "max_drop_percentage": 10, "max_spike_percentage": 10},
    "periods": {"column": "period", "keys": {"snapshot": ["fid"]}},
    "row_rules": [{"name": "POS", "expect": "amount > 0"}],
    "temporal_rules": [{"name": "CONT", "kind": "continuity"}],
}


def _pushdown_table(kind: str) -> pa.Table:
    values, months = _month_values(kind)
    n = len(values)
    return pa.table({
        "fid": ["F1" if i % 2 else "F2" for i in range(n)],
        "period": values,
        "amount": [float(i) - 0.5 * (months[i] == 3) for i in range(n)],
    })


@pytest.mark.parametrize("kind", [*FILTERED_KINDS, "float"])
@pytest.mark.parametrize("periods", ["2024-03", "2024-02..2024-03", "2024-06"])
@pytest.mark.parametrize("sql_rules", [True, False])
def test_pushdown_gives_the_same_result_as_reading_everything(
    tmp_path: Path, monkeypatch, kind: str, periods: str, sql_rules: bool,
) -> None:
    table = _pushdown_table(kind)
    path = tmp_path / "s.parquet"
    pq.write_table(table, path)
    sections = dict(PUSHDOWN_CONTRACT)
    if not sql_rules:
        sections = {k: v for k, v in sections.items() if not k.endswith("_rules")}
    contract = _contract(sections, path.as_posix())

    scanned: list[int] = []
    original = ParquetReader.read_arrow

    def spy(self, spec, *, columns=None, filters=None, dataset=None):
        out = original(self, spec, columns=columns, filters=filters, dataset=dataset)
        if filters is not None:
            scanned.append(out.num_rows)
        return out

    monkeypatch.setattr(ParquetReader, "read_arrow", spy)
    pushed = _dump(engine.validate(contract, periods=periods))
    in_memory = _dump(engine.validate_dataframe(
        arrow_to_pandas(pq.read_table(path)), contract, periods=periods,
        reader_last_modified=None,
    ))
    pushed["clause_results"] = [r for r in pushed["clause_results"] if r["clause_type"] != "freshness"]
    assert pushed == in_memory
    if kind == "float":
        assert scanned == []
    else:
        assert scanned and scanned[0] < table.num_rows


def test_pushdown_on_hive_partitions_reads_only_the_window(tmp_path: Path) -> None:
    table = pa.table({
        "period": [m for m in MONTHS for _ in range(3)],
        "fid": [f"F{i}" for _ in MONTHS for i in range(3)],
        "amount": [1.0] * 18,
    })
    root = tmp_path / "book"
    pq.write_to_dataset(table, root, partition_cols=["period"])
    contract = _contract(PUSHDOWN_CONTRACT, root.as_posix())
    reader = ParquetReader()
    dataset = reader.open_dataset(contract.dataset)
    window = engine._read_window(contract, "2024-04")
    assert window == (dt.date(2024, 3, 1), dt.date(2024, 4, 1))
    values = reader.read_arrow(contract.dataset, columns=["period"], dataset=dataset).column(0)
    expression = period_filter("period", dataset.schema.field("period").type, "month", window, values)
    assert expression is not None
    fragments = list(dataset.get_fragments(filter=expression))
    assert len(fragments) == 2  # 2024-03 and 2024-04 only
    pushed = _dump(engine.validate(contract, periods="2024-04"))
    in_memory = _dump(engine.validate_dataframe(arrow_to_pandas(reader.read_arrow(contract.dataset)), contract,
                                                periods="2024-04"))
    assert pushed == in_memory


def test_volume_counts_every_row_when_the_batch_is_pushed_down(tmp_path: Path) -> None:
    """min_rows (scope: full) counts the whole dataset and the trend looks back
    past a gap, although only the window is read."""
    table = pa.table({"period": ["2024-01"] * 5 + ["2024-04"] * 2, "x": list(range(7))})
    pq.write_table(table, tmp_path / "s.parquet")
    contract = _contract({"volume": {"min_rows": 6, "max_drop_percentage": 50},
                          "periods": {"column": "period"}}, (tmp_path / "s.parquet").as_posix())
    result = engine.validate(contract, periods="2024-04")
    by_type = {r.clause_type: r for r in result.clause_results}
    assert by_type["volume.min_rows"].observed == {"rows": 7}
    assert by_type["volume.max_drop_percentage"].observed["earlier_period"] == "2024-01"
    assert result.row_count == 2


def test_unreadable_periods_are_kept_and_reported(tmp_path: Path) -> None:
    table = pa.table({"period": ["2024-01", "2024-02", "bad", None, "2024-13"], "x": [1, 2, 3, 4, 5]})
    pq.write_table(table, tmp_path / "s.parquet")
    contract = _contract({"periods": {"column": "period"}, "row_rules": [{"name": "r", "expect": "x > 0"}],
                          "temporal_rules": [{"name": "c", "kind": "continuity", "key": ["x"]}]},
                         (tmp_path / "s.parquet").as_posix())
    pushed = engine.validate(contract, periods="2024-02")
    in_memory = engine.validate_dataframe(arrow_to_pandas(table), contract, periods="2024-02")
    assert _dump(pushed) == _dump(in_memory)
    assert pushed.row_count == 4  # 2024-02, 'bad', NULL and '2024-13'
    periods_clause = next(r for r in pushed.clause_results if r.clause_type == "periods")
    assert "2 value(s)" in periods_clause.message


def test_unreadable_periods_argument_still_reports_the_error(tmp_path: Path) -> None:
    pq.write_table(pa.table({"period": ["2024-01"], "x": [1]}), tmp_path / "s.parquet")
    contract = _contract({"periods": {"column": "period"}}, (tmp_path / "s.parquet").as_posix())
    result = engine.validate(contract, periods="not-a-month")
    assert result.overall_status.value == "ERROR"
    assert "Cannot apply periods" in (result.error_message or "")


# ── the rule context on Arrow ───────────────────────────────────────────────

def test_rule_context_on_arrow_matches_pandas() -> None:
    contract = _contract({"periods": {"column": "period", "keys": {"snapshot": ["fid"]}},
                          "row_rules": [{"name": "r", "expect": "amount > 0"}]})
    snapshot = _snapshot()
    contexts = [
        RuleContext.build(contract, {"snapshot": frame}, periods="2024-03..2024-04")
        for frame in (snapshot, arrow_to_pandas(snapshot))
    ]
    try:
        arrow, pandas = contexts
        assert isinstance(arrow.frames["snapshot"], pa.Table)
        assert arrow.bounds == pandas.bounds
        assert arrow.rows_without_period == pandas.rows_without_period == {"snapshot": 1}
        assert arrow.null_key_rows("snapshot", ["fid"]) == pandas.null_key_rows("snapshot", ["fid"]) == 1
        assert arrow.columns("snapshot") == pandas.columns("snapshot")
        assert arrow.frames["snapshot"].num_rows == len(pandas.frames["snapshot"])
        query = 'SELECT * FROM snapshot ORDER BY "__akad_row"'
        assert arrow.con.execute(query).fetchall() == pandas.con.execute(query).fetchall()
        assert arrow.con.execute("DESCRIBE snapshot").fetchall() == pandas.con.execute("DESCRIBE snapshot").fetchall()
    finally:
        for ctx in contexts:
            ctx.close()


def test_rule_context_bounds_without_periods_on_arrow() -> None:
    contract = _contract({"periods": {"column": "period"}})
    ctx = RuleContext.build(contract, {"snapshot": _snapshot()})
    try:
        assert ctx.bounds["snapshot"] == (dt.date(2024, 1, 1), dt.date(2024, 6, 1))
        assert not math.isnan(ctx.con.execute('SELECT SUM(amount) FROM snapshot').fetchone()[0])
    finally:
        ctx.close()


def test_arrow_dataset_with_a_repeated_column_name_is_converted_to_pandas() -> None:
    other = pa.table([pa.array([1]), pa.array([2])], names=["k", "k"])
    assert isinstance(engine._context_dataset(other), pd.DataFrame)
    assert isinstance(engine._context_dataset(pa.table({"k": [1]})), pa.Table)


def test_a_field_the_read_plan_does_not_know_reads_the_rules_datasets_whole(monkeypatch) -> None:
    monkeypatch.setattr("akad.read_plan._OTHER_FIELDS", _OTHER_FIELDS - {"severity"})
    contract = _contract({"row_rules": [{"name": "r", "dataset": "gl", "expect": "x > 0"}],
                          "aggregate_rules": [{"name": "a", "unique": ["k"]}]},
                         datasets={"gl": {"format": "parquet", "location": "/tmp/gl.parquet"}})
    assert rule_columns(contract) == {"gl": None, "snapshot": None}
    assert read_plan(contract).datasets == {"gl": None}


def test_case_colliding_columns_are_read_whole_and_reported(tmp_path: Path) -> None:
    pq.write_table(pa.table({"period": ["2024-01"], "x": [1], "X": [2]}), tmp_path / "s.parquet")
    pq.write_table(pa.table({"k": [1], "v": [1], "V": [2]}), tmp_path / "o.parquet")
    contract = _contract(
        {"periods": {"column": "period"},
         "row_rules": [{"name": "r", "expect": "x > 0"}],
         "aggregate_rules": [{"name": "a", "dataset": "other", "unique": ["k"]}]},
        (tmp_path / "s.parquet").as_posix(),
        {"other": {"format": "parquet", "location": (tmp_path / "o.parquet").as_posix()}},
    )
    messages = {r.rule_id: r.message for r in engine.validate(contract).clause_results}
    assert "collision" in messages["a"]
    assert "collision" in messages["r"] or "could not be read" in messages["r"]


def test_further_sql_dataset_is_read_by_its_reader(tmp_path: Path) -> None:
    import sqlalchemy as sa

    url = f"sqlite:///{(tmp_path / 'o.db').as_posix()}"
    with sa.create_engine(url).begin() as conn:
        conn.execute(sa.text("CREATE TABLE o (k INTEGER, v REAL)"))
        conn.execute(sa.text("INSERT INTO o VALUES (1, 1.0), (1, 2.0), (2, 3.0)"))
    pq.write_table(pa.table({"k": [1, 2]}), tmp_path / "s.parquet")
    contract = _contract(
        {"aggregate_rules": [{"name": "a", "dataset": "other", "unique": ["k"]}]},
        (tmp_path / "s.parquet").as_posix(),
        {"other": {"format": "sql", "connection_string": url, "table_name": "o", "where": "v < 3"}},
    )
    result = engine.validate(contract)
    rule = next(r for r in result.clause_results if r.rule_id == "a")
    assert rule.violating_keys == [{"k": 1}]
