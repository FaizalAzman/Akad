"""Issue #94: every SQL rule family runs in time roughly linear in the rows.

After #50, ``lookup`` rule RI-36 took 0.3 s at 1M rows before and 20-30 s
after. The cause was the query that reports the violating keys: with a flag
column (a measure that can be all NULL, or compare_previous' repeated-row
check) it counted the flagged keys with ``COUNT(*) FILTER (...) OVER ()``,
which DuckDB evaluates in time quadratic in the number of keys.

The scaling test runs one rule of each family on seeded data at two sizes,
with many violating keys and NULL key values so that the report query, the
NULL-safe key joins and the all-NULL measure flags all do real work. It fails
when the larger run takes clearly more than linear time: more than
``SLACK`` times the row ratio times the smaller run (the fastest of ``REPS``
runs after a warm-up), plus ``NOISE_S`` seconds, in each of up to ``REPS``
tries, so a busy CI runner does not fail it. A quadratic regression at these
sizes is several times over that limit.
"""
from __future__ import annotations

import time
from typing import Any

import numpy as np
import pandas as pd
import pytest

from akad.models.contract import DataContract
from akad.models.result import ClauseStatus
from akad.rules.context import RuleContext
from akad.rules.runner import CompiledRule, run_rule
from akad.validators.aggregate_validator import AggregateValidator
from akad.validators.reconciliation_validator import ReconciliationValidator
from akad.validators.temporal_validator import TemporalValidator
from akad.validators.transition_validator import TransitionValidator

pytest.importorskip("duckdb")

SMALL, LARGE = 20_000, 320_000
SLACK = 2.5      # allowed factor over the row ratio
NOISE_S = 0.25   # absolute allowance for scheduler noise, seconds
REPS = 3         # timed runs per size; the fastest counts
PERIODS = [f"2024-{m:02d}" for m in range(1, 13)]

RULES: dict[str, list[dict[str, Any]]] = {
    "aggregate_rules": [
        # one key per row, a SUM that is NULL where bal is NULL: flag column
        {"name": "agg_by_key", "dataset": "snapshot", "group_by": ["fid", "period"],
         "measures": {"b": {"sum": "bal"}}, "expect": "b > 1e12"},
        # grouped by period: the periods without rows are added
        {"name": "agg_by_period", "dataset": "snapshot", "group_by": ["period"],
         "measures": {"b": {"sum": "bal"}, "top": {"max": "bal"}}, "expect": "b < 0 or top < 0"},
        {"name": "agg_unique", "dataset": "snapshot", "unique": ["fid", "period"]},
    ],
    "reconciliation_rules": [
        {"name": "rec_equal", "kind": "equal", "by": ["fid"],
         "left": {"dataset": "snapshot", "measure": {"sum": "bal"}},
         "right": {"dataset": "other", "measure": {"sum": "amount"}}},
        {"name": "rec_compare", "kind": "compare", "by": ["fid", "period"],
         "sides": {"s": {"dataset": "snapshot", "measures": {"b": {"sum": "bal"}}},
                   "o": {"dataset": "other", "measures": {"a": {"sum": "amount"}, "n": {"count": "*"}}}},
         "expect": "s.b >= o.a + o.n * 1e12"},
        {"name": "rec_exists", "kind": "exists", "left": {"dataset": "snapshot"},
         "right": {"dataset": "other"}, "on": ["fid"], "match_where": "right.period == left.period"},
        {"name": "rec_not_exists", "kind": "not_exists", "left": {"dataset": "snapshot"},
         "right": {"dataset": "other"}, "on": ["fid"], "match_where": "right.period == left.period"},
        # the shape of RI-36: a non-equi match condition and a MIN that can be all NULL
        {"name": "rec_lookup", "kind": "lookup", "left": {"dataset": "snapshot"},
         "lookups": [{"name": "o", "dataset": "other", "on": ["fid"],
                      "match_where": "right.period <= left.period",
                      "measures": {"first": {"min": "amount"}, "n": {"count": "*"}}}],
         "expect": "o.n == 0 or o.first > 1e12"},
    ],
    "temporal_rules": [
        {"name": "tmp_continuity", "kind": "continuity", "dataset": "snapshot", "when_previous": "bal > 0"},
        {"name": "tmp_compare_previous", "kind": "compare_previous", "dataset": "snapshot",
         "expect": "cur.bal >= prev.bal"},
        {"name": "tmp_max_run", "kind": "max_run", "dataset": "snapshot", "cond": "flag", "max": 1},
    ],
    "transition_rules": [
        {"name": "tr_forbid", "state": "state", "from": 3, "to": 1, "forbid": True},
        {"name": "tr_when_exists", "state": "state", "from": 3, "to": 1, "forbid": True,
         "when_exists": {"dataset": "other", "on": ["fid"], "match_where": "right.period == left.period"}},
        {"name": "tr_allowed", "state": "state", "allowed_transitions": [[1, 2], [2, 3], [None, 1], [1, None]]},
    ],
}

VALIDATORS: dict[str, tuple[str, Any]] = {
    "aggregate_rules": ("aggregate_rule", AggregateValidator()),
    "reconciliation_rules": ("reconciliation_rule", ReconciliationValidator()),
    "temporal_rules": ("temporal_rule", TemporalValidator()),
    "transition_rules": ("transition_rule", TransitionValidator()),
}


def _contract() -> DataContract:
    return DataContract.model_validate({
        "apiVersion": "datacontract/v1", "kind": "DataContract",
        "metadata": {"name": "scaling94", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "unused"},
        "datasets": {"other": {"format": "parquet", "location": "unused"}},
        "periods": {"column": "period", "keys": {"snapshot": ["fid"], "other": ["fid"]}},
        **RULES,
    })


def _frames(n: int, seed: int = 94) -> dict[str, pd.DataFrame]:
    """About *n* snapshot rows (each facility over 12 months, without June so
    that aggregate rules grouped by period fill in an empty period, and with
    about 2% of the rows dropped to leave gaps), and n/2 rows of ``other``.
    The first facility has a NULL id, the second only NULL balances; other
    values are random."""
    rng = np.random.default_rng(seed)
    facilities = max(n // len(PERIODS), 2)
    fac = np.repeat(np.arange(facilities), len(PERIODS))
    per = np.tile(np.arange(len(PERIODS)), facilities)
    keep = (rng.random(fac.size) >= 0.02) & (per != PERIODS.index("2024-06"))
    fac, per = fac[keep], per[keep]
    ids = np.array([f"F{i:07d}" for i in range(facilities)], dtype=object)
    ids[0] = None
    bal = np.round(rng.lognormal(8, 1, fac.size), 2)
    bal[rng.random(fac.size) < 0.03] = np.nan
    bal[fac == 1] = np.nan
    state = pd.array(rng.integers(1, 4, fac.size), dtype="Int64")
    state[rng.random(fac.size) < 0.02] = pd.NA
    snapshot = pd.DataFrame({
        "fid": ids[fac], "period": np.array(PERIODS, dtype=object)[per], "bal": bal,
        "state": state, "flag": rng.random(fac.size) < 0.4,
    })
    m = n // 2
    amount = np.round(rng.lognormal(6, 1, m), 2)
    amount[rng.random(m) < 0.05] = np.nan
    other = pd.DataFrame({
        "fid": ids[rng.integers(0, facilities, m)],
        "period": np.array(PERIODS, dtype=object)[rng.integers(0, len(PERIODS), m)],
        "amount": amount,
    })
    return {"snapshot": snapshot, "other": other}


def _time_rules(ctx: RuleContext, contract: DataContract, reps: int) -> dict[str, float]:
    """The fastest of *reps* runs of each rule, in seconds."""
    best: dict[str, float] = {}
    for section, (clause_type, validator) in VALIDATORS.items():
        for rule in getattr(contract, section):
            for _ in range(reps):
                start = time.perf_counter()
                result = run_rule(ctx, clause_type, rule, validator.compile)
                elapsed = time.perf_counter() - start
                assert result.status is not ClauseStatus.ERROR, result.message
                best[rule.name] = min(best.get(rule.name, elapsed), elapsed)
    return best


def _within_limits(ctx: RuleContext, contract: DataContract, limits: dict[str, float]) -> dict[str, float]:
    """Each rule's run time: up to REPS runs, stopping at the first within
    its limit (a run spoilt by a busy machine gets another chance) or at one
    so far over it that noise cannot explain it."""
    best: dict[str, float] = {}
    for section, (clause_type, validator) in VALIDATORS.items():
        for rule in getattr(contract, section):
            for _ in range(REPS):
                start = time.perf_counter()
                result = run_rule(ctx, clause_type, rule, validator.compile)
                elapsed = time.perf_counter() - start
                assert result.status is not ClauseStatus.ERROR, result.message
                best[rule.name] = min(best.get(rule.name, elapsed), elapsed)
                if elapsed <= limits[rule.name] or elapsed > 4 * limits[rule.name]:
                    break
    return best


@pytest.mark.perf
def test_sql_rule_families_scale_linearly() -> None:
    contract = _contract()
    ctx = RuleContext.build(contract, _frames(SMALL))
    try:
        _time_rules(ctx, contract, reps=1)  # warm-up: imports, DuckDB caches
        small = _time_rules(ctx, contract, reps=REPS)
    finally:
        ctx.close()
    limits = {name: SLACK * (LARGE / SMALL) * seconds + NOISE_S for name, seconds in small.items()}
    ctx = RuleContext.build(contract, _frames(LARGE))
    try:
        large = _within_limits(ctx, contract, limits)
    finally:
        ctx.close()
    slow = {name: (round(small[name], 4), round(large[name], 4)) for name in small if large[name] > limits[name]}
    assert not slow, (
        f"superlinear from {SMALL} to {LARGE} rows (seconds at each size): {slow}; "
        f"all: { {name: (round(small[name], 4), round(large[name], 4)) for name in small} }"
    )


# ── the report query itself ──────────────────────────────────────────────────


def _report(compiled: CompiledRule, max_keys: int = 2) -> tuple[list[tuple], list[str]]:
    import duckdb

    from akad.rules.runner import _report_query

    con = duckdb.connect()
    cursor = con.execute(_report_query(compiled, max_keys))
    names = [d[0] for d in cursor.description]
    return cursor.fetchall(), names


def test_report_query_counts_keys_and_flags_past_the_key_limit() -> None:
    # 5 distinct keys (k=3 twice), flag true for keys 2 and 3 (once of two rows for 3)
    sql = ("SELECT * FROM (VALUES (1, FALSE), (2, TRUE), (3, FALSE), (3, TRUE), (4, FALSE), (5, FALSE)) "
           "v(k, f)")
    rows, names = _report(CompiledRule(sql, ["k"], "x", null_measures={"m": "f"}))
    assert [r[names.index("k")] for r in rows] == [1, 2]
    assert [r[names.index("f")] for r in rows] == [False, True]
    assert {r[names.index("__n")] for r in rows} == {5}
    assert {r[names.index("__n_f")] for r in rows} == {2}


def test_report_query_without_violations_returns_no_rows() -> None:
    sql = "SELECT * FROM (VALUES (1, TRUE)) v(k, f) WHERE FALSE"
    rows, _ = _report(CompiledRule(sql, ["k"], "x", null_measures={"m": "f"}))
    assert rows == []


def test_report_query_with_two_flags_and_no_key_columns() -> None:
    sql = "SELECT TRUE AS violated, TRUE AS a, FALSE AS e"
    rows, names = _report(CompiledRule(sql, [], "x", null_measures={"m": "a"}, error_flag=("e", "{n}")))
    assert len(rows) == 1
    assert rows[0][names.index("__n")] == 1
    assert rows[0][names.index("__n_a")] == 1
    assert rows[0][names.index("__n_e")] == 0
