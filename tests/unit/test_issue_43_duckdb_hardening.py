"""Regression tests for Issue #43: the DuckDB session and expression edge cases.

- The rule session has no file, network or extension access, runs in UTC and
  cannot be reconfigured by a query.
- Operators can cap its memory, threads and the time one rule may run.
- Verdicts do not depend on the machine's time zone.
- Non-finite numbers, identifiers with a trailing newline and oversized
  expressions are rejected when the contract loads, with a clear message.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd
import pyarrow as pa
import pytest
import yaml
from pydantic import ValidationError

from akad import engine
from akad.models.contract import DataContract, RuleMeta
from akad.models.result import ClauseResult, ClauseStatus, ValidationResult
from akad.rules import expr as expr_module
from akad.rules.context import (
    ENV_MEMORY_LIMIT,
    ENV_RULE_TIMEOUT,
    ENV_THREADS,
    RuleContext,
    RuleEvaluationError,
    RuleLimits,
    RuleWatchdog,
    connect_duckdb,
)
from akad.rules.expr import (
    MAX_EXPRESSION_DEPTH,
    MAX_EXPRESSION_LENGTH,
    ExpressionError,
    Scope,
    Tolerance,
    check_expression,
    literal,
    quote,
    to_sql,
)
from akad.rules.runner import CompiledRule, run_rule


@pytest.fixture(autouse=True)
def _no_limit_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (ENV_MEMORY_LIMIT, ENV_THREADS, ENV_RULE_TIMEOUT):
        monkeypatch.delenv(name, raising=False)


def raw_contract(**sections: Any) -> dict[str, Any]:
    return {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "book", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "unused"},
        "periods": {"column": "period", "keys": {"snapshot": ["facility_id"], "gl": ["facility_id"]}},
        **sections,
    }


def contract(**sections: Any) -> DataContract:
    return DataContract.model_validate(raw_contract(**sections))


def clause(result: ValidationResult, target: str) -> ClauseResult:
    return next(c for c in result.clause_results if c.clause_target == target)


def book() -> pd.DataFrame:
    return pd.DataFrame({"facility_id": ["F1", "F2"], "period": ["2024-06", "2024-06"], "amount": [1.0, 2.0]})


def build(limits: RuleLimits | None = None, **frames: pd.DataFrame) -> RuleContext:
    return RuleContext.build(contract(), frames or {"snapshot": book()}, limits=limits)


# ─── 1. The session is locked down ───────────────────────────────────────────

class TestLockedDownSession:
    def test_files_cannot_be_read(self, tmp_path: Path) -> None:
        path = tmp_path / "secret.csv"
        path.write_text("a\n1\n", encoding="utf-8")
        ctx = build()
        try:
            for query in (
                f"SELECT * FROM read_csv('{path.as_posix()}')",  # noqa: S608
                f"SELECT * FROM '{path.as_posix()}'",  # noqa: S608
                f"COPY (SELECT 1) TO '{(tmp_path / 'out.csv').as_posix()}'",
            ):
                with pytest.raises(duckdb.Error):
                    ctx.con.execute(query).fetchall()
            assert not (tmp_path / "out.csv").exists()
        finally:
            ctx.close()

    def test_extensions_cannot_be_installed_or_loaded(self) -> None:
        ctx = build()
        try:
            with pytest.raises(duckdb.Error):
                ctx.con.execute("INSTALL httpfs")
            with pytest.raises(duckdb.Error):
                ctx.con.execute("LOAD httpfs")
        finally:
            ctx.close()

    def test_settings_are_off_and_locked(self) -> None:
        ctx = build()
        try:
            settings = dict(ctx.con.execute(
                "SELECT name, value FROM duckdb_settings() WHERE name IN "
                "('enable_external_access', 'autoinstall_known_extensions', 'autoload_known_extensions', "
                "'lock_configuration', 'TimeZone')"
            ).fetchall())
            assert settings["enable_external_access"] == "false"
            assert settings["autoinstall_known_extensions"] == "false"
            assert settings["autoload_known_extensions"] == "false"
            assert settings["lock_configuration"] == "true"
            assert settings["TimeZone"] == "UTC"
            for statement in (
                "SET enable_external_access = true",
                "SET TimeZone = 'Asia/Kuala_Lumpur'",
                "SET lock_configuration = false",
                "SET memory_limit = '100GB'",
            ):
                with pytest.raises(duckdb.Error):
                    ctx.con.execute(statement)
        finally:
            ctx.close()

    def test_pandas_and_arrow_frames_still_register_and_every_rule_family_runs(self) -> None:
        snapshot = pa.table({
            "facility_id": ["F1", "F1", "F2", "F2"],
            "period":      ["2024-05", "2024-06", "2024-05", "2024-06"],
            "amount":      [10.0, 12.0, 5.0, 5.0],
            "stage":       [1, 1, 1, 2],
        })
        gl = pd.DataFrame({
            "facility_id": pd.array(["F1", "F1", "F2", "F2"], dtype="string[pyarrow]"),
            "period": ["2024-05", "2024-06", "2024-05", "2024-06"],
            "amount": [10.0, 12.0, 5.0, 5.0],
        })
        c = contract(
            datasets={"gl": {"format": "parquet", "location": "unused"}},
            row_rules=[{"name": "row", "expect": "amount >= 0"}],
            aggregate_rules=[{"name": "agg", "group_by": ["period"], "measures": {"total": {"sum": "amount"}},
                              "expect": "total > 0"}],
            reconciliation_rules=[{"name": "rec", "kind": "equal", "by": ["facility_id", "period"],
                                   "left": {"dataset": "snapshot", "measure": {"sum": "amount"}},
                                   "right": {"dataset": "gl", "measure": {"sum": "amount"}}}],
            temporal_rules=[{"name": "tmp", "kind": "compare_previous", "expect": "cur.amount >= prev.amount"}],
            transition_rules=[{"name": "trn", "state": "stage", "from": 2, "to": 1, "forbid": True}],
        )
        result = engine.validate_dataframe(snapshot, c, datasets={"gl": gl})
        for name in ("row", "agg", "rec", "tmp", "trn"):
            assert clause(result, name).status is ClauseStatus.PASS, clause(result, name).message


# ─── 2. Verdicts do not depend on the machine's time zone ────────────────────

# 20:00 UTC on 30 June is already 1 July in Kuala Lumpur (UTC+8).
_EVENT = "2024-06-30 20:00:00+00:00"
_RULE = {"name": "tz", "expect": "period_of(event_at) == period"}


def _tz_frame() -> pd.DataFrame:
    return pd.DataFrame({
        "facility_id": ["F1"], "period": ["2024-06"], "event_at": pd.to_datetime([_EVENT], utc=True),
    })


class TestTimeZoneIndependence:
    def test_session_is_utc_and_the_verdict_is_the_utc_one(self) -> None:
        result = engine.validate_dataframe(_tz_frame(), contract(row_rules=[_RULE]))
        assert clause(result, "tz").status is ClauseStatus.PASS

    def test_the_same_sql_gives_the_other_verdict_in_kuala_lumpur_time(self) -> None:
        # Shows the rule above is sensitive to the zone: it is the session
        # setting, not luck, that makes it pass.
        sql = to_sql(_RULE["expect"], Scope(tables={"t": ("t", frozenset(_tz_frame().columns))}, default="t"))
        frame = _tz_frame().assign(period=pd.Timestamp("2024-06-01"))
        con = duckdb.connect(":memory:")
        try:
            con.register("t", frame)
            con.execute("SET TimeZone = 'Asia/Kuala_Lumpur'")
            assert con.execute(f"SELECT {sql} FROM t").fetchone()[0] is False  # noqa: S608
            con.execute("SET TimeZone = 'UTC'")
            assert con.execute(f"SELECT {sql} FROM t").fetchone()[0] is True  # noqa: S608
        finally:
            con.close()

    def test_verdict_is_unchanged_when_the_process_time_zone_is_kuala_lumpur(self) -> None:
        script = f"""
import json, duckdb, pandas as pd
from akad import engine
from akad.models.contract import DataContract
raw = json.loads({json.dumps(json.dumps(raw_contract(row_rules=[_RULE])))})
frame = pd.DataFrame({{"facility_id": ["F1"], "period": ["2024-06"],
                      "event_at": pd.to_datetime([{_EVENT!r}], utc=True)}})
result = engine.validate_dataframe(frame, DataContract.model_validate(raw))
status = next(c.status.value for c in result.clause_results if c.clause_target == "tz")
zone = duckdb.connect().execute("SELECT current_setting('TimeZone')").fetchone()[0]
print(json.dumps({{"status": status, "host_zone": zone}}))
"""
        env = {**os.environ, "TZ": "Asia/Kuala_Lumpur"}
        out = subprocess.run(  # noqa: S603
            [sys.executable, "-c", script], env=env, capture_output=True, text=True, check=True, timeout=120,
        )
        report = json.loads(out.stdout.strip().splitlines()[-1])
        assert report["status"] == "PASS"
        if report["host_zone"] in ("UTC", "Etc/UTC", "GMT", "Etc/GMT"):
            pytest.skip("the TZ variable did not change DuckDB's default zone on this platform")
        assert report["host_zone"] != "UTC"


# ─── 3. Memory, thread and time limits ───────────────────────────────────────

class TestRuleLimits:
    def test_defaults_are_unset(self) -> None:
        assert RuleLimits.resolve() == RuleLimits(None, None, None)

    def test_read_from_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ENV_MEMORY_LIMIT, "512MB")
        monkeypatch.setenv(ENV_THREADS, "2")
        monkeypatch.setenv(ENV_RULE_TIMEOUT, "1.5")
        assert RuleLimits.resolve() == RuleLimits("512MB", 2, 1.5)

    def test_parameters_win_over_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ENV_THREADS, "2")
        monkeypatch.setenv(ENV_RULE_TIMEOUT, "9")
        assert RuleLimits.resolve(RuleLimits(threads=1)) == RuleLimits(None, 1, 9.0)

    @pytest.mark.parametrize(("name", "value", "match"), [
        (ENV_THREADS, "many", ENV_THREADS), (ENV_THREADS, "0", ENV_THREADS),
        (ENV_RULE_TIMEOUT, "soon", ENV_RULE_TIMEOUT), (ENV_RULE_TIMEOUT, "-1", ENV_RULE_TIMEOUT),
        (ENV_RULE_TIMEOUT, "inf", ENV_RULE_TIMEOUT),
    ])
    def test_bad_environment_values_are_named(self, monkeypatch, name, value, match) -> None:
        monkeypatch.setenv(name, value)
        with pytest.raises(ValueError, match=match):
            RuleLimits.from_env()

    @pytest.mark.parametrize("kwargs", [
        {"threads": 0}, {"threads": True}, {"threads": 1.5}, {"memory_limit": " "},
        {"timeout_seconds": 0}, {"timeout_seconds": float("nan")},
    ])
    def test_bad_parameters_are_rejected(self, kwargs: dict[str, Any]) -> None:
        with pytest.raises(ValueError):
            RuleLimits(**kwargs)

    def test_memory_and_threads_reach_the_session(self) -> None:
        ctx = build(RuleLimits(memory_limit="256MB", threads=1))
        try:
            threads, memory = ctx.con.execute(
                "SELECT current_setting('threads'), current_setting('memory_limit')"
            ).fetchone()
            assert int(threads) == 1
            assert memory.startswith("244") or memory.startswith("256")
        finally:
            ctx.close()

    def test_environment_limits_reach_the_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ENV_THREADS, "1")
        ctx = build()
        try:
            assert int(ctx.con.execute("SELECT current_setting('threads')").fetchone()[0]) == 1
        finally:
            ctx.close()

    def test_bad_memory_limit_is_an_error_naming_the_setting(self) -> None:
        with pytest.raises(RuleEvaluationError, match=ENV_MEMORY_LIMIT):
            connect_duckdb(RuleLimits(memory_limit="lots"))

    def test_engine_reports_bad_limits_as_an_error_clause(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ENV_THREADS, "zero")
        result = engine.validate_dataframe(book(), contract(row_rules=[{"name": "R", "expect": "amount > 0"}]))
        assert result.overall_status.value == "ERROR"
        assert any(ENV_THREADS in c.message for c in result.clause_results if c.status is ClauseStatus.ERROR)

    def test_engine_passes_rule_limits_to_the_session(self) -> None:
        result = engine.validate_dataframe(
            book(), contract(row_rules=[{"name": "R", "expect": "amount > 0"}]),
            rule_limits=RuleLimits(memory_limit="256MB", threads=1, timeout_seconds=60),
        )
        assert clause(result, "R").status is ClauseStatus.PASS


_SLOW_SQL = (
    "SELECT a.range AS facility_id FROM range(100000000) a, range(100000) b "
    "WHERE a.range * b.range = -1"
)


class TestRuleTimeout:
    def test_a_slow_rule_is_stopped_and_reported_as_error_by_name(self) -> None:
        ctx = build(RuleLimits(timeout_seconds=0.3))
        rule = RuleMeta(name="slow_rule")
        try:
            started = time.monotonic()
            result = run_rule(ctx, "row_rule", rule, lambda _rule, _ctx: CompiledRule(_SLOW_SQL, ["facility_id"], "x"))
            assert time.monotonic() - started < 30
            assert result.status is ClauseStatus.ERROR
            assert result.clause_target == "slow_rule"
            assert result.rule_id == "slow_rule"
            assert result.observed == {"error": "timed out after 0.3 s"}
            assert 'Rule "slow_rule" was stopped after 0.3 s' in result.message
            assert ENV_RULE_TIMEOUT in result.message

            # The session is still usable for the next rule.
            fast = run_rule(ctx, "row_rule", RuleMeta(name="fast"),
                            lambda _rule, _ctx: CompiledRule("SELECT 1 AS k WHERE FALSE", ["k"], "x"))
            assert fast.status is ClauseStatus.PASS
        finally:
            ctx.close()

    def test_a_fast_rule_under_a_time_limit_is_unaffected(self) -> None:
        ctx = build(RuleLimits(timeout_seconds=30))
        try:
            result = run_rule(ctx, "row_rule", RuleMeta(name="fast"),
                              lambda _rule, _ctx: CompiledRule('SELECT "facility_id" FROM snapshot', ["facility_id"], "x"))
            assert result.status is ClauseStatus.FAIL
            assert result.observed == {"violating_keys": 2}
        finally:
            ctx.close()

    def test_timeout_from_the_environment_applies_through_the_engine(self, monkeypatch) -> None:
        monkeypatch.setenv(ENV_RULE_TIMEOUT, "0.3")
        captured: dict[str, Any] = {}
        original = RuleContext.build.__func__  # type: ignore[attr-defined]

        def spy(cls: type[RuleContext], *args: Any, **kwargs: Any) -> RuleContext:
            ctx = original(cls, *args, **kwargs)
            captured["limits"] = ctx.limits
            return ctx

        monkeypatch.setattr(RuleContext, "build", classmethod(spy))
        engine.validate_dataframe(book(), contract(row_rules=[{"name": "R", "expect": "amount > 0"}]))
        assert captured["limits"].timeout_seconds == 0.3

    def test_watchdog_without_a_limit_starts_no_thread(self) -> None:
        with RuleWatchdog(object(), None) as watch:
            assert watch._thread is None
        assert watch.expired is False


# ─── 4-6. Expression compiler edge cases ─────────────────────────────────────

class TestNonFiniteNumbers:
    @pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
    def test_literal_rejects_non_finite(self, value: float) -> None:
        with pytest.raises(ExpressionError, match="not finite"):
            literal(value)

    @pytest.mark.parametrize("text", ["amount <= 1e999", "amount in (1, -1e999)", "amount > -1e400"])
    def test_overflowing_literal_is_rejected_at_contract_load(self, text: str) -> None:
        with pytest.raises(ValidationError, match="not finite"):
            contract(row_rules=[{"name": "R", "expect": text}])

    @pytest.mark.parametrize("value", [
        yaml.safe_load(".inf"), yaml.safe_load("-.inf"), yaml.safe_load(".nan"), "inf", "nan",
    ])
    def test_non_finite_tolerance_is_rejected_at_contract_load(self, value: Any) -> None:
        with pytest.raises(ValidationError, match="finite number"):
            contract(row_rules=[{"name": "R", "expect": "amount > 0", "tolerance": {"abs": value}}])

    def test_tolerance_object_rejects_non_finite(self) -> None:
        with pytest.raises(ExpressionError, match="finite"):
            Tolerance(abs=float("inf"))

    def test_finite_tolerance_still_works(self) -> None:
        c = contract(row_rules=[{"name": "R", "expect": "amount == 1.05", "tolerance": {"abs": 0.1}}])
        assert c.row_rules[0].tolerance is not None and c.row_rules[0].tolerance.abs == 0.1


class TestIdentifiers:
    @pytest.mark.parametrize("name", ["abc\n", "abc\r\n", "\nabc", "a b", ""])
    def test_quote_rejects_anything_but_a_plain_name(self, name: str) -> None:
        with pytest.raises(ExpressionError):
            quote(name)

    def test_contract_rejects_a_trailing_newline_in_a_name(self) -> None:
        with pytest.raises(ValidationError, match="not a valid column or dataset name"):
            DataContract.model_validate(raw_contract(periods={"column": "period\n"}))
        with pytest.raises(ValidationError, match="not a valid column or dataset name"):
            contract(datasets={"gl\n": {"format": "parquet", "location": "unused"}})


class TestExpressionSize:
    def test_huge_expression_is_a_validation_error_not_a_recursion_error(self) -> None:
        text = " + ".join(["amount"] * 50_000) + " > 0"
        with pytest.raises(ValidationError, match="the limit is"):
            contract(row_rules=[{"name": "R", "expect": text}])

    def test_length_limit(self) -> None:
        text = "amount > " + "1" * MAX_EXPRESSION_LENGTH
        with pytest.raises(ExpressionError, match=f"the limit is {MAX_EXPRESSION_LENGTH}"):
            check_expression(text)

    def test_depth_limit_accepts_the_limit_and_rejects_one_more(self) -> None:
        # n terms of a + a + ... nest n levels (n-1 additions and the last name).
        at_limit = " + ".join(["amount"] * MAX_EXPRESSION_DEPTH)
        check_expression(at_limit)
        with pytest.raises(ExpressionError, match=f"the limit is {MAX_EXPRESSION_DEPTH}"):
            check_expression(at_limit + " + amount")

    def test_expression_at_the_depth_limit_runs(self) -> None:
        text = " + ".join(["amount"] * (MAX_EXPRESSION_DEPTH - 2)) + " > 0"
        result = engine.validate_dataframe(book(), contract(row_rules=[{"name": "R", "expect": text}]))
        assert clause(result, "R").status is ClauseStatus.PASS

    def test_deeply_nested_brackets_are_an_expression_error(self) -> None:
        with pytest.raises(ExpressionError):
            check_expression("(" * 500 + "amount" + ")" * 500)

    def test_recursion_and_memory_errors_while_compiling_become_expression_errors(self, monkeypatch) -> None:
        for error in (RecursionError, MemoryError):
            def boom(*_: Any, error: type[BaseException] = error) -> str:
                raise error()

            monkeypatch.setattr(expr_module._Compiler, "compile", boom)
            with pytest.raises(ExpressionError, match="too large"):
                check_expression("amount > 0")
            with pytest.raises(ValidationError, match="too large"):
                contract(row_rules=[{"name": "R", "expect": "amount > 0"}])

    def test_recursion_error_from_the_checker_becomes_a_validation_error(self, monkeypatch) -> None:
        import akad.models.contract as contract_module

        def boom(*_: Any) -> None:
            raise RecursionError()

        monkeypatch.setattr(contract_module, "check_expression", boom)
        with pytest.raises(ValidationError, match="too large to check"):
            contract(row_rules=[{"name": "R", "expect": "amount > 0"}])
