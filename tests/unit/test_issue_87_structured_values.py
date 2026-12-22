"""Issue #87: built-in clauses put structured values in expected/observed.

1. Every built-in clause type reports ``expected`` and ``observed`` as JSON
   objects of a fixed shape (``akad.result_schema.BUILTIN_CLAUSE_TYPES``); the
   result JSON Schema holds each type to it.
2. ``message`` and the CLI text output are unchanged.
3. Redaction masks every value read from the data, in every clause type:
   for each type a case below puts a sentinel value in the data, and the
   sentinel must not survive ``redact_result()``, ``akad validate --redact -o
   json`` or ``akad validate --redact -o text``.
"""
from __future__ import annotations

import json
import math
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import jsonschema
import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from akad import engine, validate
from akad.cli import app
from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus, ValidationResult
from akad.result_schema import BUILTIN_CLAUSE_TYPES, load_result_schema
from akad.secrets import REDACTED, SAFE_OBSERVED_KEYS, describe_expected, redact_result
from akad.validators.aggregate_validator import AggregateValidator
from akad.validators.business_rule_validator import BusinessRuleValidator
from akad.validators.distribution_validator import DistributionValidator
from akad.validators.freshness_validator import FreshnessValidator
from akad.validators.quality_validator import QualityValidator
from akad.validators.reconciliation_validator import ReconciliationValidator
from akad.validators.row_validator import RowValidator
from akad.validators.schema_validator import SchemaValidator
from akad.validators.temporal_validator import TemporalValidator
from akad.validators.transition_validator import TransitionValidator
from akad.validators.volume_validator import VolumeValidator

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "website" / "content" / "docs" / "result-format.mdx"
runner = CliRunner()

TEXT = "SENTINEL-TXT-7Q"          # a text cell value
KEY = "SENTINEL-KEY-4F"           # a key cell value
LOW, HIGH, PASSING = -987654.25, 123456789.75, 424242.125   # numeric cell values
PERIOD_BEFORE, PERIOD = "1987-02", "1987-03"                # period values
UNREADABLE = "SENTINEL-PERIOD-9Z"                           # an unreadable period value
STALE = "2001-02-03 04:05:06"                               # a timestamp cell value
FUTURE = "2099-07-08 09:10:11"
EXC = "SENTINEL-EXC-2K"                                     # text of an exception


@pytest.fixture(autouse=True)
def _no_env_redaction(monkeypatch):
    monkeypatch.delenv("AKAD_REDACT_VALUES", raising=False)


def _contract(**sections: Any) -> DataContract:
    return DataContract.model_validate({
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "t87", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "unused.parquet"},
        **sections,
    })


def _rules_contract(**sections: Any) -> DataContract:
    return _contract(
        datasets={"other": {"format": "parquet", "location": "unused"}},
        periods={"column": "period", "keys": {"snapshot": ["acct"]}},
        **sections,
    )


# ── one case per family of clause types ──────────────────────────────────────
# Each returns the raw result and the sentinels it must hold before redaction.

Case = Callable[[pytest.MonkeyPatch], tuple[ValidationResult, list[str]]]


def _schema_case(_mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    df = pd.DataFrame(
        [["MYR", None, "x", 1, 1, 9], [TEXT, None, "y", 2, 2, 9]],
        columns=["ccy", "nn", "typed", "dup", "dup", "SENTINEL_EXTRA_COL"],
    )
    contract = _contract(schema={
        "columns": [
            {"name": "ccy", "type": "string", "allowed_values": ["MYR"]},
            {"name": "nn", "type": "string", "nullable": False},
            {"name": "typed", "type": "integer"},
            {"name": "dup", "type": "integer"},
            {"name": "missing", "type": "string"},
        ],
        "enforce_no_extra_columns": True,
    })
    return engine.validate_dataframe(df, contract), [TEXT, "SENTINEL_EXTRA_COL"]


def _quality_case(_mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    df = pd.DataFrame({
        "amt": [LOW, HIGH, None, LOW],
        "pos": [PASSING, 500000.0, 600000.0, 700000.0],
        "txt": ["a", "b", "c", "d"],
        "blank": [None, None, None, None],
    })
    contract = _contract(quality=[
        {"column": "amt", "min_value": 0, "max_value": 1000, "max_null_percentage": 0,
         "max_duplicate_percentage": 0},
        {"column": "pos", "min_value": 0},                   # passes: the minimum is a cell value
        {"column": "txt", "min_value": 0},                   # ERROR: text against a number
        {"column": "blank", "max_value": 1},                 # SKIPPED: all null
        {"column": "absent", "max_null_percentage": 1},      # FAIL: column missing
    ])
    return engine.validate_dataframe(df, contract), ["987654", "123456789", "424242"]


def _quality_rows_case(_mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    """The row-level quality checks of #57: each one fails, passes, errors or skips."""
    df = pd.DataFrame({
        "code": ["AB-1", "SENTINEL-PAT-3K", "AB-2", None],
        "dup": ["SENTINEL-DUP-9Z", "SENTINEL-DUP-9Z", "x", None],
        "amt": [1.25, 31337.12345, None, 2.0],
        "num": [1, 2, 3, 4],
        "blank": [None, None, None, None],
    })
    contract = _contract(quality=[
        {"column": "code", "pattern": "AB-[0-9]", "min_length": 5, "max_length": 10},
        {"column": "code", "pattern": "AB-[0-9]", "max_violations": 1, "on_fail": "warn"},
        {"column": "dup", "unique": True},
        {"column": "amt", "precision": 5, "scale": 2},
        {"column": "num", "pattern": "[0-9]+", "unique": True},   # ERROR: not text; unique passes
        {"column": "blank", "max_length": 3},                    # SKIPPED: all null
    ])
    return engine.validate_dataframe(df, contract), ["SENTINEL-PAT-3K", "SENTINEL-DUP-9Z", "31337.12345"]


def _distribution_case(_mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    df = pd.DataFrame({
        "amt": [LOW, HIGH, None, LOW],
        "pos": [PASSING] * 4,
        "txt": ["a", "b", "c", "d"],
    })
    bounds = {"min": 0, "max": 1}
    contract = _contract(distribution=[
        {"column": "amt", "mean": bounds, "stddev": bounds, "quantiles": {"p50": bounds},
         "distinct_count": {"max": 1}, "distinct_ratio": {"max": 0.1}, "sum": bounds,
         "psi": {"max_psi": 0.1, "edges": [0, 1, 2], "proportions": [0.5, 0.5]}},
        {"column": "pos", "mean": {"min": 0}, "quantiles": {"p95": {"min": 0}}},   # passes: the value is a cell value
        {"column": "txt", "mean": bounds},                                         # ERROR: text has no mean
        {"column": "absent", "sum": bounds},                                       # FAIL: column missing
    ])
    return engine.validate_dataframe(df, contract), ["987654", "424242"]


def _empty_case(_mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    contract = _contract(
        quality=[{"column": "amt", "min_value": 0}],
        business_rules=[{"name": "b", "expression": "amt > 0"}],
    )
    return engine.validate_dataframe(pd.DataFrame({"amt": pd.Series([], dtype=float)}), contract), []


def _trend(periods: list[str], **volume: Any) -> ValidationResult:
    contract = _contract(volume=volume, periods={"column": "period"})
    return engine.validate_dataframe(pd.DataFrame({"period": periods}), contract)


def _volume_case(_mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    result = _trend(
        [PERIOD_BEFORE] * 100 + [PERIOD] * 10,
        min_rows=1000, max_rows=5, max_drop_percentage=50, max_spike_percentage=10,
    )
    return result, [PERIOD_BEFORE, PERIOD]


def _volume_spike_case(_mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    result = _trend([PERIOD_BEFORE] * 10 + [PERIOD] * 100, max_drop_percentage=50, max_spike_percentage=10)
    return result, [PERIOD_BEFORE, PERIOD]


def _volume_skipped_case(_mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    return _trend([PERIOD] * 3, max_drop_percentage=50, max_spike_percentage=50), [PERIOD]


def _volume_error_case(_mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    return _trend([PERIOD, UNREADABLE], max_drop_percentage=50), [UNREADABLE]


def _freshness(values: list[Any], **spec: Any) -> list[ClauseResult]:
    contract = _contract(freshness={"max_age_hours": 24, "check_column": "ts", **spec})
    return engine.validate_dataframe(pd.DataFrame({"ts": values}), contract).clause_results


def _freshness_case(_mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    fresh = pd.Timestamp.now(tz="UTC").floor("s") - pd.Timedelta(hours=1) + pd.Timedelta(microseconds=123457)
    clauses = [
        *_freshness([STALE]),                       # FAIL
        *_freshness([FUTURE]),                      # FAIL: only future timestamps
        *_freshness([fresh.isoformat()]),           # PASS: latest is a cell value
        *_freshness([1, 2]),                        # ERROR: numbers without unit
    ]
    contract = _contract(freshness={"max_age_hours": 24, "check_column": "absent"})
    clauses += engine.validate_dataframe(pd.DataFrame({"x": [1]}), contract).clause_results
    result = engine.validate_dataframe(pd.DataFrame({"x": [1]}), _contract())
    result.clause_results = clauses
    return result, ["2001-02-03", "2099-07-08", ".123457"]


def _business_rule_case(_mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    df = pd.DataFrame({"acct": [KEY, "ok"], "amt": [-1.0, 5.0]})
    contract = _contract(business_rules=[
        {"name": "positive", "expression": "amt > 0", "key": ["acct"]},
        {"name": "broken", "expression": "acct > 5"},
    ])
    return engine.validate_dataframe(df, contract), [KEY]


def _sql_rules_case(_mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    df = pd.DataFrame({
        "acct":   [KEY, KEY, "ok", "ok"],
        "period": [PERIOD_BEFORE, PERIOD, PERIOD_BEFORE, PERIOD],
        "bal":    [10.0, -5.0, 1.0, 2.0],
        "stage":  [1, 3, 1, 1],
    })
    other = pd.DataFrame({"acct": ["ok"]})
    contract = _rules_contract(
        row_rules=[{"name": "row", "expect": "bal >= 0"}],
        aggregate_rules=[{"name": "agg", "group_by": ["acct"], "measures": {"m": {"sum": "bal"}},
                          "expect": "m <= 4"}],
        reconciliation_rules=[{"name": "rec", "kind": "exists", "left": {"dataset": "snapshot"},
                               "right": {"dataset": "other"}, "on": ["acct"]}],
        temporal_rules=[{"name": "tmp", "kind": "compare_previous", "expect": "cur.bal >= prev.bal"}],
        transition_rules=[{"name": "trn", "state": "stage", "from": 1, "to": 3, "forbid": True}],
    )
    return engine.validate_dataframe(df, contract, datasets={"other": other}), [KEY, PERIOD]


def _sql_rule_errors_case(_mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    df = pd.DataFrame({"acct": ["a", "b"], "period": [PERIOD, UNREADABLE], "bal": [1.0, 2.0], "stage": [1, 2]})
    contract = _rules_contract(
        row_rules=[{"name": "row", "expect": "no_such_column > 0"}],
        aggregate_rules=[{"name": "agg", "group_by": ["acct"], "measures": {"m": {"sum": "no_such_column"}},
                          "expect": "m >= 0"}],
        reconciliation_rules=[{"name": "rec", "kind": "exists", "left": {"dataset": "snapshot"},
                               "right": {"dataset": "other"}, "on": ["no_such_column"]}],
        temporal_rules=[{"name": "tmp", "kind": "compare_previous", "expect": "cur.bal >= prev.bal"}],
        transition_rules=[{"name": "trn", "state": "stage", "from": 1, "to": 2, "forbid": True}],
    )
    other = pd.DataFrame({"acct": ["a"]})
    return engine.validate_dataframe(df, contract, datasets={"other": other}), [UNREADABLE]


def _context_error_case(_mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    contract = _rules_contract(row_rules=[{"name": "row", "expect": "bal >= 0"}])
    df = pd.DataFrame({"acct": ["a"], "period": [PERIOD], "bal": [1.0]})
    return engine.validate_dataframe(df, contract, datasets={"snapshot": df}), []


_VALIDATORS = (
    SchemaValidator, FreshnessValidator, VolumeValidator, QualityValidator, DistributionValidator,
    BusinessRuleValidator, RowValidator, AggregateValidator, ReconciliationValidator, TemporalValidator, TransitionValidator,
)


def _validator_error_case(mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    def boom(self, *_args: Any, **_kwargs: Any) -> list[ClauseResult]:
        raise ValueError(f"{EXC} from {type(self).__name__}")

    for cls in _VALIDATORS:
        mp.setattr(cls, "validate", boom)
    contract = _rules_contract(row_rules=[{"name": "row", "expect": "bal >= 0"}])
    return engine.validate_dataframe(pd.DataFrame({"acct": ["a"], "period": [PERIOD], "bal": [1.0]}), contract), [EXC]


def _compat_case(mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    # akad compat (#63): the producer schema, not the data; nothing to redact.
    from akad.compat import ProducerColumn, check_compatibility

    columns = [
        ProducerColumn("id", "int64", "integer", None, True),
        ProducerColumn("code", "string", "string", None, False),
        ProducerColumn("untyped", "null", None, None, None, "it is a hive partition key"),
    ]
    mp.setattr("akad.compat.producer_schema", lambda _contract: columns)
    contract = _contract(dataset={"format": "iceberg", "table_name": "db.t"}, schema={"columns": [
        {"name": "id", "type": "integer", "nullable": False},
        {"name": "code", "type": "string", "nullable": False},
        {"name": "untyped", "type": "string", "nullable": False},
    ]})
    return check_compatibility(contract), []


def _missing_periods_case(_mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    df = pd.DataFrame({"period": ["2024-01"]})
    return engine.validate_dataframe(df, _contract(periods={"column": "period"}), periods="2031-07"), ["2031-07"]


def _file_schema_case(_mp: pytest.MonkeyPatch) -> tuple[ValidationResult, list[str]]:
    with tempfile.TemporaryDirectory() as tmp:
        pd.DataFrame({"id": [1], "amt": [1.0]}).to_parquet(f"{tmp}/a.parquet")
        pd.DataFrame({"id": [2]}).to_parquet(f"{tmp}/b-S3NTINEL.parquet")
        contract = _contract(
            dataset={"format": "parquet", "location": Path(tmp).as_posix()},
            schema={"columns": [{"name": "id", "type": "integer"}, {"name": "amt", "type": "float"}]},
        )
        return validate(contract), ["b-S3NTINEL.parquet"]


CASES: dict[str, Case] = {
    "missing_periods": _missing_periods_case,
    "file_schema": _file_schema_case,
    "compat": _compat_case,
    "schema": _schema_case,
    "quality": _quality_case,
    "quality_rows": _quality_rows_case,
    "distribution": _distribution_case,
    "empty": _empty_case,
    "volume": _volume_case,
    "volume_spike": _volume_spike_case,
    "volume_skipped": _volume_skipped_case,
    "volume_error": _volume_error_case,
    "freshness": _freshness_case,
    "business_rule": _business_rule_case,
    "sql_rules": _sql_rules_case,
    "sql_rule_errors": _sql_rule_errors_case,
    "context_error": _context_error_case,
    "validator_error": _validator_error_case,
}


def _text(result: ValidationResult) -> str:
    return json.dumps(result.to_dict())


def _assert_clean(text: str, sentinels: list[str]) -> None:
    for sentinel in sentinels:
        assert sentinel not in text, f"{sentinel!r} leaked: {text}"


@pytest.fixture(scope="module")
def schema() -> dict[str, Any]:
    return load_result_schema()


# ── every clause type is covered and has its shape ───────────────────────────

class TestCoverage:
    def test_the_cases_produce_every_builtin_clause_type(self, monkeypatch):
        seen: set[str] = set()
        for case in CASES.values():
            with monkeypatch.context() as mp:
                seen |= {c.clause_type for c in case(mp)[0].clause_results}
        assert seen == set(BUILTIN_CLAUSE_TYPES)

    def test_every_status_a_type_can_have_is_covered(self, monkeypatch):
        seen: set[tuple[str, str]] = set()
        for case in CASES.values():
            with monkeypatch.context() as mp:
                seen |= {(c.clause_type, c.status.value) for c in case(mp)[0].clause_results}
        for clause_type, (_expected, observed) in BUILTIN_CLAUSE_TYPES.items():
            if observed is not None:
                assert (clause_type, "FAIL") in seen, clause_type
        for pair in [("quality.min_value", "PASS"), ("quality.min_value", "ERROR"), ("quality.max_value", "SKIPPED"),
                     ("volume.max_spike_percentage", "SKIPPED"), ("volume.max_drop_percentage", "ERROR"),
                     ("freshness", "PASS"), ("freshness", "ERROR"), ("business_rule", "SKIPPED"),
                     ("quality", "SKIPPED")]:
            assert pair in seen, pair

    def test_schema_and_redaction_use_the_same_marker(self):
        from akad import result_schema

        assert result_schema.REDACTED == REDACTED

    def test_validator_class_names_match_the_engine(self):
        names = {type(v).__name__ for v in engine._DEFAULT_VALIDATORS + engine._CONTEXT_VALIDATORS}
        assert names == {cls.__name__ for cls in _VALIDATORS}
        assert names <= set(BUILTIN_CLAUSE_TYPES)


@pytest.mark.parametrize("name", list(CASES))
class TestShapes:
    def test_expected_and_observed_are_objects_of_the_documented_shape(self, name, monkeypatch):
        result, _ = CASES[name](monkeypatch)
        for clause in result.to_dict()["clause_results"]:
            expected_keys, observed_keys = BUILTIN_CLAUSE_TYPES[clause["clause_type"]]
            assert isinstance(clause["expected"], dict) and set(expected_keys) <= set(clause["expected"])
            observed = clause["observed"]
            assert isinstance(observed, dict), clause
            if clause["status"] == "ERROR":
                assert isinstance(observed["error"], str)
            elif clause["status"] == "SKIPPED":
                assert isinstance(observed["reason"], str)
            else:
                assert observed_keys is not None and set(observed_keys) <= set(observed), clause
            json.dumps(clause, allow_nan=False)

    def test_raw_and_redacted_results_validate_against_the_schema(self, name, monkeypatch, schema):
        result, _ = CASES[name](monkeypatch)
        jsonschema.validate(result.to_dict(), schema)
        jsonschema.validate(redact_result(result).to_dict(), schema)


# ── no data value survives redaction ─────────────────────────────────────────

@pytest.mark.parametrize("name", list(CASES))
class TestRedactionInEveryClauseType:
    def test_the_raw_result_holds_the_sentinels(self, name, monkeypatch):
        # Guards the test itself.
        result, sentinels = CASES[name](monkeypatch)
        text = _text(result)
        for sentinel in sentinels:
            assert sentinel in text, sentinel

    def test_no_sentinel_survives_redact_result(self, name, monkeypatch):
        result, sentinels = CASES[name](monkeypatch)
        _assert_clean(_text(redact_result(result)), sentinels)

    def test_failed_and_errored_observed_is_masked_whole(self, name, monkeypatch):
        result, _ = CASES[name](monkeypatch)
        for clause in redact_result(result).clause_results:
            if clause.status in (ClauseStatus.FAIL, ClauseStatus.ERROR):
                assert clause.observed == REDACTED

    def test_passed_and_skipped_observed_keeps_only_safe_values(self, name, monkeypatch):
        result, _ = CASES[name](monkeypatch)
        for before, after in zip(result.clause_results, redact_result(result).clause_results, strict=True):
            if before.status in (ClauseStatus.PASS, ClauseStatus.SKIPPED):
                assert after.observed.keys() == before.observed.keys()
                for key, value in after.observed.items():
                    if key in SAFE_OBSERVED_KEYS or value in ([], None):
                        assert value == before.observed[key]
                    else:
                        assert value == REDACTED, (before.clause_type, key)

    @pytest.mark.parametrize("output", ["json", "text"])
    def test_no_sentinel_survives_the_cli(self, name, output, monkeypatch, tmp_path):
        result, sentinels = CASES[name](monkeypatch)
        contract = tmp_path / "contract.json"
        contract.write_text(json.dumps(_contract().model_dump(by_alias=True, mode="json")), encoding="utf-8")
        monkeypatch.setattr("akad.sdk.DataContractValidator.validate", lambda _self: result)
        redacted = runner.invoke(app, ["validate", "-c", str(contract), "-o", output, "--redact"])
        _assert_clean(redacted.output, sentinels)
        plain = runner.invoke(app, ["validate", "-c", str(contract), "-o", output, "--no-redact"])
        if output == "json":
            assert json.loads(plain.stdout) == result.to_dict() | {"run_id": result.run_id}


# ── values, messages and output in detail ────────────────────────────────────

def _clauses(result: ValidationResult) -> dict[tuple[str, str | None], ClauseResult]:
    return {(c.clause_type, c.clause_target): c for c in result.clause_results}


class TestValues:
    def test_schema(self, monkeypatch):
        by = _clauses(_schema_case(monkeypatch)[0])
        assert by[("schema.allowed_values", "ccy")].expected == {"allowed": ["MYR"]}
        assert by[("schema.allowed_values", "ccy")].observed == {"unexpected": [TEXT], "count": 1}
        assert by[("schema.column_nullable", "nn")].expected == {"nulls": 0}
        assert by[("schema.column_nullable", "nn")].observed == {"nulls": 2}
        assert by[("schema.column_type", "typed")].expected == {"type": "integer"}
        assert by[("schema.column_type", "typed")].observed["dtype"] in ("str", "object")
        assert by[("schema.column_exists", "missing")].observed == {"present": False}
        assert by[("schema.duplicate_columns", "dup")].observed == {"count": 2}
        assert by[("schema.no_extra_columns", None)].observed == {"extra_columns": ["SENTINEL_EXTRA_COL"]}

    def test_timestamp_type_names_the_timezone_setting(self):
        contract = _contract(schema={"columns": [{"name": "ts", "type": "timestamp", "timezone_aware": True}]})
        df = pd.DataFrame({"ts": pd.to_datetime(["2024-01-01"])})
        clause = engine.validate_dataframe(df, contract).clause_results[0]
        assert clause.expected == {"type": "timestamp", "timezone_aware": True}
        assert clause.message.startswith('Column "ts" type mismatch: expected timestamp (timezone-aware), got datetime64[')

    def test_allowed_values_counts_every_distinct_unexpected_value(self):
        contract = _contract(schema={"columns": [{"name": "c", "type": "integer", "allowed_values": [0]}]})
        clause = engine.validate_dataframe(pd.DataFrame({"c": list(range(1, 31)) * 2}), contract).clause_results[1]
        assert clause.observed["count"] == 30
        assert len(clause.observed["unexpected"]) == 10

    def test_quality(self, monkeypatch):
        by = _clauses(_quality_case(monkeypatch)[0])
        assert by[("quality.min_value", "amt")].expected == {"min": 0}
        assert by[("quality.min_value", "amt")].observed == {"min": LOW}
        assert by[("quality.max_value", "amt")].observed == {"max": HIGH}
        assert by[("quality.null_percentage", "amt")].expected == {"max_percentage": 0}
        assert by[("quality.null_percentage", "amt")].observed == {"percentage": 25.0, "count": 1, "total": 4}
        assert by[("quality.duplicate_percentage", "amt")].observed == {"percentage": 25.0, "count": 1, "total": 4}
        assert by[("quality.min_value", "pos")].observed == {"min": PASSING}
        assert by[("quality.min_value", "txt")].observed["error"].startswith("incomparable column dtype")
        assert by[("quality.max_value", "blank")].observed == {"reason": "all values are null"}
        assert by[("quality", "absent")].observed == {"present": False}

    def test_percentage_is_rounded_but_count_and_total_are_exact(self):
        df = pd.DataFrame({"x": [None, 0, 1]})
        clause = engine.validate_dataframe(df, _contract(quality=[{"column": "x", "max_null_percentage": 50}]))
        assert clause.clause_results[0].observed == {"percentage": 33.333333, "count": 1, "total": 3}

    def test_volume(self, monkeypatch):
        by = _clauses(_volume_case(monkeypatch)[0])
        assert by[("volume.min_rows", None)].expected == {"min_rows": 1000}
        assert by[("volume.min_rows", None)].observed == {"rows": 110}
        assert by[("volume.max_rows", None)].expected == {"max_rows": 5}
        drop = by[("volume.max_drop_percentage", None)]
        assert drop.expected == {"max_percentage": 50.0}
        assert drop.observed == {
            "percentage": 90.0, "previous_period": PERIOD_BEFORE, "previous_rows": 100,
            "current_period": PERIOD, "current_rows": 10,
        }
        assert drop.message == (
            f"Period row count dropped by 90.0% ({PERIOD_BEFORE}: 100 -> {PERIOD}: 10), "
            "exceeds max_drop_percentage=50.0%"
        )

    def test_volume_not_checked(self, monkeypatch):
        skipped = _volume_skipped_case(monkeypatch)[0].clause_results[0]
        assert skipped.observed == {"reason": "no earlier rows", "current_period": PERIOD}
        error = _volume_error_case(monkeypatch)[0].clause_results[0]
        assert error.observed == {"error": "unreadable period value(s)"}
        no_periods = engine.validate_dataframe(pd.DataFrame({"x": [1]}), _contract(volume={"max_drop_percentage": 5}))
        assert no_periods.clause_results[0].observed == {"reason": "no periods section"}

    def test_spike_from_an_empty_period_is_infinity(self):
        result = _trend(["2024-04"] * 10 + ["2024-06"] * 10, max_spike_percentage=10)
        clause = result.clause_results[0]
        assert clause.observed["percentage"] == math.inf
        assert clause.observed["earlier_period"] == "2024-04" and clause.observed["earlier_rows"] == 10
        assert clause.to_dict()["observed"]["percentage"] == "Infinity"

    def test_freshness(self, monkeypatch):
        stale, future, fresh, error, missing = _freshness_case(monkeypatch)[0].clause_results
        assert stale.expected == {"max_age_hours": 24, "max_future_skew_minutes": 5, "via": "max(ts)"}
        assert stale.observed["latest"] == "2001-02-03T04:05:06+00:00"
        assert stale.observed["age_hours"] > 24
        assert future.status == ClauseStatus.FAIL and future.observed["age_hours"] < 0
        assert fresh.status == ClauseStatus.PASS and fresh.observed["age_hours"] == pytest.approx(1.0, abs=0.01)
        assert error.observed == {"error": "numeric values without freshness.unit"}
        assert missing.status == ClauseStatus.FAIL and missing.observed == {"age_hours": None, "latest": None}

    def test_freshness_from_the_file_time(self):
        contract = _contract(freshness={"max_age_hours": 1})
        clause = FreshnessValidator().validate(pd.DataFrame({"x": [1]}), contract, time.time() - 7200)[0]
        assert clause.expected == {"max_age_hours": 1, "via": "file last-modified time"}
        assert clause.observed["age_hours"] == pytest.approx(2.0, abs=0.01)

    def test_business_rule(self, monkeypatch):
        by = _clauses(_business_rule_case(monkeypatch)[0])
        assert by[("business_rule", "positive")].expected == {"violating_rows": 0, "assertion": "amt > 0"}
        assert by[("business_rule", "positive")].observed == {"violating_rows": 1}
        assert by[("business_rule.error", "broken")].observed["error"].startswith("evaluation failed: ")

    def test_sql_rules(self, monkeypatch):
        by = _clauses(_sql_rules_case(monkeypatch)[0])
        row = by[("row_rule", "row")]
        assert row.expected == {"violating_keys": 0, "assertion": "bal >= 0"}
        assert row.observed == {"violating_keys": 1}
        # exists reports the left rows: both rows of the key without a match
        for clause_type, target, count in [("aggregate_rule", "agg", 1), ("reconciliation_rule", "rec", 2),
                                           ("temporal_rule", "tmp", 1), ("transition_rule", "trn", 1)]:
            assert by[(clause_type, target)].observed == {"violating_keys": count}, clause_type
            assert by[(clause_type, target)].expected["violating_keys"] == 0

    def test_sql_rule_errors(self, monkeypatch):
        for clause in _sql_rule_errors_case(monkeypatch)[0].clause_results:
            if clause.clause_type.endswith("_rule.error"):
                assert clause.expected == {"violating_keys": 0}
                assert clause.observed["error"].startswith("evaluation failed: ")

    def test_engine_errors(self, monkeypatch):
        for clause in _validator_error_case(monkeypatch)[0].clause_results:
            assert clause.expected == {} and clause.observed == {"error": "validator raised exception"}
        context = _context_error_case(monkeypatch)[0]
        clause = next(c for c in context.clause_results if c.clause_type == "RuleContext")
        assert clause.observed == {"error": "context could not be built"}

    def test_numpy_and_decimal_values_become_json(self):
        from decimal import Decimal

        df = pd.DataFrame({"i": np.array([5, 7], dtype="int64"), "d": [Decimal("12.50"), Decimal("3.25")]})
        contract = _contract(quality=[{"column": "i", "min_value": 0}, {"column": "d", "max_value": 1}])
        out = [c["observed"] for c in engine.validate_dataframe(df, contract).to_dict()["clause_results"]]
        assert out == [{"min": 5}, {"max": "12.50"}]


class TestMessagesAndRedactedText:
    def test_failed_message_is_rebuilt_from_expected(self):
        df = pd.DataFrame({"amount": [-250.0]})
        red = redact_result(engine.validate_dataframe(df, _contract(quality=[{"column": "amount", "min_value": 0.0}])))
        assert red.clause_results[0].message == (
            'quality.min_value on "amount" failed: expected min=0.0 (observed values redacted)'
        )

    def test_describe_expected(self):
        assert describe_expected({"violating_keys": 0, "assertion": "amt > 0"}) == "violating_keys=0, assertion=amt > 0"
        assert describe_expected({"allowed": ["MYR", "USD"]}) == "allowed=['MYR', 'USD']"
        assert describe_expected({}) == "{}"
        assert describe_expected("legacy text") == "legacy text"

    def test_skipped_message_that_names_a_period_is_rebuilt(self, monkeypatch):
        result, _ = _volume_skipped_case(monkeypatch)
        assert PERIOD in result.clause_results[0].message
        assert redact_result(result).clause_results[0].message == (
            "volume.max_drop_percentage skipped: no earlier rows (details redacted)"
        )

    def test_skipped_message_without_data_is_kept(self, monkeypatch):
        result, _ = _empty_case(monkeypatch)
        for before, after in zip(result.clause_results, redact_result(result).clause_results, strict=True):
            assert after == before

    @pytest.mark.parametrize("observed", ["7.5", {"total": 7.5}, [7.5]])
    def test_custom_validator_values_are_masked_whole_when_passed(self, observed):
        # A custom validator's keys mean what it likes: "total" may be a sum of amounts.
        clause = ClauseResult("custom.sum", None, ClauseStatus.PASS, expected={"max": 10}, observed=observed,
                              message="")
        result, _ = _empty_case(pytest.MonkeyPatch())
        result.clause_results = [clause]
        red = redact_result(result).clause_results[0]
        assert red.observed == REDACTED and red.expected == {"max": 10}

    def test_empty_custom_observed_stays(self):
        clause = ClauseResult("custom.x", None, ClauseStatus.PASS, expected=None, observed=None, message="")
        result, _ = _empty_case(pytest.MonkeyPatch())
        result.clause_results = [clause]
        assert redact_result(result).clause_results[0].observed is None

    def test_cli_text_output_is_unchanged(self, tmp_path):
        """The text output prints each clause's message, which #87 did not change."""
        data = tmp_path / "d.parquet"
        pd.DataFrame({"amount": [-250.0, 5.0], "ccy": ["MYR", "XYZ"]}).to_parquet(data)
        contract = _contract(
            dataset={"format": "parquet", "location": data.as_posix()},
            schema={"columns": [{"name": "ccy", "type": "string", "allowed_values": ["MYR"]}]},
            quality=[{"column": "amount", "min_value": 0.0}],
        )
        path = tmp_path / "c.json"
        path.write_text(json.dumps(contract.model_dump(by_alias=True, mode="json")), encoding="utf-8")
        out = runner.invoke(app, ["validate", "-c", str(path)]).output
        assert out.splitlines()[1:] == [
            "Failed clauses:",
            "  - [schema.allowed_values] [ccy] Column \"ccy\" contains values not in allowed list: ['XYZ']",
            '  - [quality.min_value] [amount] Column "amount" min value -250.0 is below 0.0',
        ]
        redacted = runner.invoke(app, ["validate", "-c", str(path), "--redact"]).output
        assert redacted.splitlines()[1:] == [
            "Failed clauses:",
            "  - [schema.allowed_values] [ccy] schema.allowed_values on \"ccy\" failed: "
            "expected allowed=['MYR'] (observed values redacted)",
            '  - [quality.min_value] [amount] quality.min_value on "amount" failed: '
            "expected min=0.0 (observed values redacted)",
        ]


class TestDocs:
    def test_every_builtin_clause_type_is_documented(self):
        text = DOCS.read_text(encoding="utf-8")
        assert "a validator's class name" in text   # the ERROR of a validator that raised
        for clause_type in BUILTIN_CLAUSE_TYPES:
            if not clause_type.endswith("Validator"):
                assert f"`{clause_type}`" in text, clause_type

    def test_every_safe_key_is_documented(self):
        text = DOCS.read_text(encoding="utf-8")
        for key in SAFE_OBSERVED_KEYS:
            assert f"`{key}`" in text, key
