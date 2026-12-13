"""Issue #57: pattern, length, unique and precision/scale checks in `quality`,
and text functions in rule expressions (business rules and the SQL sections).
"""
from __future__ import annotations

import json
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pytest
import yaml
from pydantic import ValidationError

from akad import engine, load_contract
from akad.differ import DiffSeverity, diff_contracts
from akad.errors import ContractLoadError
from akad.models.contract import DataContract, QualityRule
from akad.models.result import ClauseStatus
from akad.rules.business_expr import BusinessExpressionEvaluator
from akad.rules.expr import ExpressionError, check_expression
from akad.rules.regex import MAX_PATTERN_LENGTH, PatternError, check_pattern
from akad.schema import contract_json_schema
from akad.secrets import REDACTED, redact_result
from akad.validators.quality_validator import quality_violation_masks
from tests.unit.test_issue_44_business_rules import PANDAS_3, _contract

BASE: dict[str, Any] = {
    "apiVersion": "datacontract/v1",
    "kind": "DataContract",
    "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
    "dataset": {"format": "parquet", "location": "unused"},
}

TEXT_DTYPES: dict[str, Any] = {
    "object": object,
    "string": "string",
    "string[pyarrow]": "string[pyarrow]",
    "Arrow string": pd.ArrowDtype(pa.string()),
    "Arrow large_string": pd.ArrowDtype(pa.large_string()),
    "category": "category",
    **({"str": "str"} if PANDAS_3 else {}),
}


def _clauses(df: pd.DataFrame, **sections: Any) -> dict[tuple[str, str | None], Any]:
    result = engine.validate_dataframe(df, _contract(**sections))
    return {(c.clause_type, c.clause_target): c for c in result.clause_results}


def _write(tmp_path: Path, **sections: Any) -> Path:
    path = tmp_path / "contract.yaml"
    path.write_text(yaml.safe_dump({**BASE, **sections}), encoding="utf-8")
    return path


# ─── the contract model ──────────────────────────────────────────────────────

class TestContractModel:
    def test_the_checks_live_on_quality_entries(self):
        rule = QualityRule(column="c", pattern="[A-Z]+", min_length=1, max_length=5, unique=True, precision=5, scale=2)
        assert (rule.pattern, rule.min_length, rule.max_length, rule.unique) == ("[A-Z]+", 1, 5, True)
        assert (rule.precision, rule.scale) == (5, 2)

    def test_unset_checks_stay_out_of_the_dump(self):
        # The registry compares stored JSON: a 3.3 contract must dump unchanged.
        dumped = _contract(quality=[{"column": "c", "max_null_percentage": 1}]).model_dump(by_alias=True, mode="json")
        assert set(dumped["quality"][0]) == {
            "column", "max_null_percentage", "max_duplicate_percentage", "min_value", "max_value",
        }

    def test_set_checks_round_trip(self):
        contract = _contract(quality=[{"column": "c", "pattern": "a+", "unique": True, "scale": 2}])
        again = DataContract.model_validate(contract.model_dump(by_alias=True, mode="json"))
        assert again.quality[0] == contract.quality[0]

    @pytest.mark.parametrize(("rule", "message"), [
        ({"pattern": "(?=a)b"}, "not a valid RE2 regular expression"),
        ({"pattern": r"(a)\1"}, "not a valid RE2 regular expression"),
        ({"pattern": "a)(b"}, "not a valid RE2 regular expression"),
        ({"pattern": "[a-"}, "not a valid RE2 regular expression"),
        ({"pattern": "a" * (MAX_PATTERN_LENGTH + 1)}, "the limit is 1000"),
        ({"pattern": "a\x00"}, "NUL"),
        ({"precision": 5}, "precision needs scale"),
        ({"precision": 2, "scale": 3}, "scale (3) is greater than precision (2)"),
        ({"precision": 77, "scale": 2}, "less than or equal to 76"),
        ({"scale": -1}, "greater than or equal to 0"),
        ({"min_length": 5, "max_length": 2}, "min_length (5) is greater than max_length (2)"),
        ({"min_length": -1}, "greater than or equal to 0"),
        ({"unique": True, "max_violations": 1}, "set one of min_value"),
    ])
    def test_invalid_settings_are_refused(self, rule, message):
        with pytest.raises(ValidationError, match=__import__("re").escape(message)):
            _contract(quality=[{"column": "c", **rule}])

    def test_load_contract_names_the_key_of_a_bad_pattern(self, tmp_path):
        path = _write(tmp_path, quality=[{"column": "code", "pattern": "(?<=x)y"}])
        with pytest.raises(ContractLoadError) as info:
            load_contract(path)
        assert "quality[0].pattern" in str(info.value)
        assert "RE2" in str(info.value)

    def test_a_misspelt_key_is_an_error(self, tmp_path):
        path = _write(tmp_path, quality=[{"column": "code", "patern": "a+"}])
        with pytest.raises(ContractLoadError, match="patern"):
            load_contract(path)

    def test_the_json_schema_lists_the_new_keys(self):
        quality = contract_json_schema()["$defs"]["QualityRule"]["properties"]
        assert {"pattern", "min_length", "max_length", "unique", "precision", "scale"} <= set(quality)


# ─── regular expressions ─────────────────────────────────────────────────────

class TestRegex:
    def test_check_pattern_accepts_re2_syntax(self):
        for pattern in ["", "[A-Z]{3}-\\d{4}", "(?i)abc", "\\pL+", "\\p{Han}+", "a|b"]:
            assert check_pattern(pattern) == pattern

    def test_check_pattern_refuses_what_re2_cannot_compile(self):
        with pytest.raises(PatternError):
            check_pattern("((a{1000}){1000}){1000}")   # beyond RE2's program size

    def test_a_backtracking_pattern_runs_in_linear_time(self):
        # (a+)+$ takes exponential time in a backtracking engine such as re.
        df = pd.DataFrame({"s": ["a" * 50_000 + "!"] * 20})
        start = time.perf_counter()
        by = _clauses(df, quality=[{"column": "s", "pattern": "(a+)+"}])
        assert time.perf_counter() - start < 10
        assert by[("quality.pattern", "s")].status is ClauseStatus.FAIL

    def test_the_same_dialect_in_duckdb_and_pyarrow(self):
        duckdb = pytest.importorskip("duckdb")
        values = ["abc", "ABC", "é", "a\nb", "中文", "x1", ""]
        patterns = ["\\w+", "(?i)abc", ".", "a.b", "(?s)a.b", "\\pL+", "[[:alpha:]]+", "\\d?x\\d", ""]
        con = duckdb.connect()
        for pattern in patterns:
            df = pd.DataFrame({"i": range(len(values)), "s": values})
            arrow = (~quality_violation_masks(df["s"], QualityRule(column="s", pattern=pattern))["quality.pattern"])
            con.register("df", pa.table({"i": list(range(len(values))), "s": values}))
            sql = [row[0] for row in con.execute(
                "SELECT regexp_full_match(s, ?) FROM df ORDER BY i", [pattern],
            ).fetchall()]
            assert arrow.tolist() == sql, pattern


# ─── quality checks ──────────────────────────────────────────────────────────

class TestPattern:
    @pytest.mark.parametrize("dtype", list(TEXT_DTYPES))
    def test_full_match_on_every_text_dtype(self, dtype):
        s = pd.Series(["AB-12", "AB-123", None, "xAB-12", "AB-12\n"], dtype=TEXT_DTYPES[dtype])
        clause = _clauses(pd.DataFrame({"c": s}), quality=[{"column": "c", "pattern": "AB-[0-9]{2}"}])[
            ("quality.pattern", "c")
        ]
        assert clause.status is ClauseStatus.FAIL
        assert clause.expected == {"pattern": "AB-[0-9]{2}"}
        assert clause.observed == {"count": 3, "total": 5, "unexpected": ["AB-12\n", "AB-123", "xAB-12"]}
        assert "3 of 5 row(s) do not match the pattern" in clause.message

    def test_non_ascii_values(self):
        df = pd.DataFrame({"c": ["héllo", "中文", "Ünïcødé", "abc1"]})
        clause = _clauses(df, quality=[{"column": "c", "pattern": "\\pL+"}])[("quality.pattern", "c")]
        assert clause.observed["unexpected"] == ["abc1"]

    def test_nulls_never_violate_and_an_all_null_column_is_skipped(self):
        by = _clauses(
            pd.DataFrame({"a": ["x", None], "b": pd.Series([None, None], dtype=object)}),
            quality=[{"column": "a", "pattern": "x"}, {"column": "b", "pattern": "x"}],
        )
        assert by[("quality.pattern", "a")].status is ClauseStatus.PASS
        assert by[("quality.pattern", "b")].status is ClauseStatus.SKIPPED
        assert by[("quality.pattern", "b")].observed == {"reason": "all values are null"}

    def test_a_column_that_is_not_text_is_an_error(self):
        by = _clauses(pd.DataFrame({"n": [1, 2], "m": pd.Series(["a", 1], dtype=object)}),
                      quality=[{"column": "n", "pattern": "1"}, {"column": "m", "max_length": 3}])
        assert by[("quality.pattern", "n")].status is ClauseStatus.ERROR
        assert "applies to text columns" in by[("quality.pattern", "n")].observed["error"]
        assert by[("quality.max_length", "m")].status is ClauseStatus.ERROR

    def test_samples_are_capped_at_ten_distinct_values(self):
        df = pd.DataFrame({"c": [f"v{i:02d}" for i in range(30)] * 2})
        clause = _clauses(df, quality=[{"column": "c", "pattern": "x"}])[("quality.pattern", "c")]
        assert clause.observed["count"] == 60
        assert clause.observed["unexpected"] == [f"v{i:02d}" for i in range(10)]


class TestLength:
    def test_length_counts_characters_not_bytes(self):
        df = pd.DataFrame({"c": ["héllo", "中文字", "ab", "\U0001F1F2\U0001F1FE", None]})
        by = _clauses(df, quality=[{"column": "c", "min_length": 3, "max_length": 4}])
        assert by[("quality.min_length", "c")].observed == {
            "count": 2, "total": 5, "unexpected": ["ab", "\U0001F1F2\U0001F1FE"],
        }
        assert by[("quality.max_length", "c")].observed == {"count": 1, "total": 5, "unexpected": ["héllo"]}
        assert "shorter than 3 characters" in by[("quality.min_length", "c")].message

    @pytest.mark.parametrize("dtype", list(TEXT_DTYPES))
    def test_every_text_dtype(self, dtype):
        s = pd.Series(["a", "abcd", None], dtype=TEXT_DTYPES[dtype])
        by = _clauses(pd.DataFrame({"c": s}), quality=[{"column": "c", "max_length": 3}])
        assert by[("quality.max_length", "c")].observed["count"] == 1


class TestUnique:
    @pytest.mark.parametrize("series", [
        pd.Series([1.0, np.nan, np.nan, 2.0, 1.0]),
        pd.Series([1, None, None, 2, 1], dtype="Int64"),
        pd.Series(["a", None, None, "b", "a"], dtype=object),
        pd.Series(["a", None, None, "b", "a"], dtype=pd.ArrowDtype(pa.string())),
    ])
    def test_nulls_are_excluded_as_in_max_duplicate_percentage(self, series):
        by = _clauses(pd.DataFrame({"c": series}),
                      quality=[{"column": "c", "unique": True, "max_duplicate_percentage": 0}])
        unique, duplicates = by[("quality.unique", "c")], by[("quality.duplicate_percentage", "c")]
        assert unique.status is duplicates.status is ClauseStatus.FAIL
        assert unique.observed["count"] == duplicates.observed["count"] == 1
        assert len(unique.observed["unexpected"]) == 1

    def test_only_nulls_repeat(self):
        by = _clauses(pd.DataFrame({"c": [1.0, None, None]}), quality=[{"column": "c", "unique": True}])
        assert by[("quality.unique", "c")].status is ClauseStatus.PASS


class TestPrecisionScale:
    def test_decimal_objects_are_checked_exactly(self):
        s = pd.Series([Decimal("123.45"), Decimal("1234.5"), Decimal("1.234"), Decimal("-999.99"), None,
                       Decimal("1.20")], dtype=object)
        clause = _clauses(pd.DataFrame({"c": s}), quality=[{"column": "c", "precision": 5, "scale": 2}])[
            ("quality.precision", "c")
        ]
        assert clause.expected == {"precision": 5, "scale": 2}
        assert clause.observed["count"] == 2
        assert clause.observed["unexpected"] == [Decimal("1.234"), Decimal("1234.5")]
        assert "do not fit DECIMAL(5, 2)" in clause.message

    @pytest.mark.parametrize("arrow_type", [pa.decimal128(10, 4), pa.decimal128(38, 10), pa.decimal256(50, 4)])
    def test_arrow_decimals(self, arrow_type):
        values = [Decimal("123.45"), Decimal("1234.5"), Decimal("1.234"), Decimal("-1000"), None]
        s = pd.Series(pa.array(values, arrow_type), dtype=pd.ArrowDtype(arrow_type))
        mask = quality_violation_masks(s, QualityRule(column="c", precision=5, scale=2))["quality.precision"]
        assert mask.tolist() == [False, True, True, True, False]

    def test_scale_alone_limits_the_digits_after_the_point(self):
        s = pd.Series([0.1, 0.29, 1e15, 0.125, -2.5, np.nan, np.inf])
        mask = quality_violation_masks(s, QualityRule(column="c", scale=2))["quality.precision"]
        assert mask.tolist() == [False, False, False, True, False, False, True]
        clause = _clauses(pd.DataFrame({"c": s}), quality=[{"column": "c", "scale": 2}])[("quality.precision", "c")]
        assert clause.expected == {"precision": None, "scale": 2}
        assert "do not fit 2 decimal places" in clause.message

    @pytest.mark.parametrize("dtype", ["int64", "Int64", pd.ArrowDtype(pa.int64()), "uint8"])
    def test_integers(self, dtype):
        s = pd.Series([99, 100, 5, 0], dtype=dtype)
        if dtype != "uint8":
            s = pd.concat([s, pd.Series([-100], dtype=dtype)], ignore_index=True)
        mask = quality_violation_masks(s, QualityRule(column="c", precision=4, scale=2))["quality.precision"]
        assert mask.tolist()[:4] == [False, True, False, False]
        assert all(mask.tolist()[4:])

    def test_int64_extremes_fit_a_wide_precision(self):
        s = pd.Series([np.iinfo(np.int64).min, np.iinfo(np.int64).max])
        mask = quality_violation_masks(s, QualityRule(column="c", precision=19, scale=0))["quality.precision"]
        assert mask.tolist() == [False, False]
        mask = quality_violation_masks(s, QualityRule(column="c", precision=18, scale=0))["quality.precision"]
        assert mask.tolist() == [True, True]

    def test_text_is_an_error(self):
        clause = _clauses(pd.DataFrame({"c": ["1.5"]}), quality=[{"column": "c", "scale": 1}])[
            ("quality.precision", "c")
        ]
        assert clause.status is ClauseStatus.ERROR
        assert "decimal, integer and float" in clause.observed["error"]


class TestLimitsWarnAndRedaction:
    def test_a_violation_limit_applies_to_row_checks(self):
        df = pd.DataFrame({"c": ["ok", "bad1", "bad2", "ok"]})
        by = _clauses(df, quality=[{"column": "c", "pattern": "ok", "max_violations": 2}])
        clause = by[("quality.pattern", "c")]
        assert clause.status is ClauseStatus.PASS
        assert clause.expected == {"pattern": "ok", "max_violations": 2}
        assert clause.observed["violating_rows"] == 2 and clause.observed["total_rows"] == 4
        by = _clauses(df, quality=[{"column": "c", "max_length": 2, "max_violation_percentage": 25}])
        assert by[("quality.max_length", "c")].status is ClauseStatus.FAIL
        assert "more than the 25.0% of the rows allowed" in by[("quality.max_length", "c")].message

    def test_on_fail_warn(self):
        result = engine.validate_dataframe(
            pd.DataFrame({"c": ["a", "a"]}), _contract(quality=[{"column": "c", "unique": True, "on_fail": "warn"}]),
        )
        assert result.clause_results[0].status is ClauseStatus.WARN
        assert result.overall_status.value == "COMPLIANT"

    def test_redaction_masks_the_sample_values(self):
        df = pd.DataFrame({"c": ["SECRET-1", "ok"]})
        result = engine.validate_dataframe(df, _contract(quality=[
            {"column": "c", "pattern": "ok"}, {"column": "c", "max_length": 20},
        ]))
        redacted = redact_result(result)
        text = json.dumps(redacted.to_dict())
        assert "SECRET-1" not in text
        failed, passed = redacted.clause_results
        assert failed.observed == REDACTED
        assert passed.observed == {"count": 0, "total": 2, "unexpected": []}

    def test_masks_mark_every_violating_row(self):
        s = pd.Series(["a", "b", "a", None, "toolong"], index=[10, 11, 12, 13, 14])
        masks = quality_violation_masks(s, QualityRule(column="c", unique=True, max_length=3, pattern="[a-z]"))
        assert masks["quality.unique"].tolist() == [True, False, True, False, False]
        assert masks["quality.max_length"].tolist() == [False, False, False, False, True]
        assert masks["quality.pattern"].tolist() == [False, False, False, False, True]


# ─── text functions in rule expressions ──────────────────────────────────────

FUNCTION_CASES = [
    # expression,                                   satisfied on s = ["Abc", NULL, " héllo中 ", "xyz\n", ""]
    ("matches(s, '[A-Z].*')",                       [True, False, False, False, False]),
    ("matches(s, 'b')",                             [False, False, False, False, False]),
    ("matches(s, '.*b.*')",                         [True, False, False, False, False]),
    ("not matches(s, 'x.*')",                       [True, False, True, True, True]),
    ("length(s) == 3",                              [True, False, False, False, False]),
    ("length(s) == 8",                              [False, False, True, False, False]),
    ("length(trim(s)) == 6",                        [False, False, True, False, False]),
    ("length(trim(s)) == 3",                        [True, False, False, True, False]),
    ("lower(s) == 'abc'",                           [True, False, False, False, False]),
    ("upper(s) == ' HÉLLO中 '",                     [False, False, True, False, False]),
    ("starts_with(trim(s), 'hé')",                  [False, False, True, False, False]),
    ("ends_with(s, 'z\\n')",                        [False, False, False, True, False]),
    ("starts_with(s, '')",                          [True, False, True, True, True]),
    ("isnull(s) or matches(s, '[a-z]*')",           [False, True, False, False, True]),
    ("isnull(length(s))",                           [False, True, False, False, False]),
    ("coalesce(lower(s), 'none') != 'none'",        [True, False, True, True, True]),
    ("length('中文') == 2",                          [True, True, True, True, True]),
    ("matches(upper(s), r'[A-Z\\s]+')",             [True, False, False, True, False]),
]


def _strings(dtype: Any) -> pd.DataFrame:
    return pd.DataFrame({
        "id": range(5),
        "s": pd.Series(["Abc", None, " héllo中 ", "xyz\n", ""], dtype=dtype),
    })


class TestTextFunctions:
    @pytest.mark.parametrize("dtype", [d for d in TEXT_DTYPES if d != "category"])
    @pytest.mark.parametrize(("expression", "satisfied"), FUNCTION_CASES)
    def test_business_rules(self, dtype, expression, satisfied):
        got = BusinessExpressionEvaluator(_strings(TEXT_DTYPES[dtype])).satisfied(expression).tolist()
        assert got == satisfied

    @pytest.mark.parametrize("dtype", ["object", "Arrow string"])
    def test_business_rules_equal_row_rules(self, dtype):
        pytest.importorskip("duckdb")
        rules = {"key": ["id"]}
        contract = _contract(
            business_rules=[{"name": f"b{i}", "expression": e, **rules} for i, (e, _) in enumerate(FUNCTION_CASES)],
            row_rules=[{"name": f"r{i}", "expect": e, **rules} for i, (e, _) in enumerate(FUNCTION_CASES)],
        )
        result = engine.validate_dataframe(_strings(TEXT_DTYPES[dtype]), contract, max_keys=0)
        by = {c.clause_target: c for c in result.clause_results}
        for i, (expression, satisfied) in enumerate(FUNCTION_CASES):
            expected = [{"id": k} for k, ok in enumerate(satisfied) if not ok]
            for section in "br":
                clause = by[f"{section}{i}"]
                assert clause.status is not ClauseStatus.ERROR, (expression, clause.message)
                assert (clause.violating_keys or []) == expected, (expression, section)

    @pytest.mark.parametrize("expression", [
        "matches(s, '(?=a)')", "matches(s, s)", "matches(s)", "length(s, 1)", "starts_with(s, 1)",
        "ends_with(s, col('x'))", "lower(s, 'x')", "matches(s, 'a' + 'b')",
    ])
    def test_bad_calls_are_refused_when_the_contract_loads(self, expression):
        with pytest.raises(ValidationError):
            _contract(business_rules=[{"name": "b", "expression": expression}])
        with pytest.raises(ExpressionError):
            check_expression(expression)

    def test_a_function_on_numbers_is_an_error_in_both_sections(self):
        pytest.importorskip("duckdb")
        contract = _contract(
            business_rules=[{"name": "b", "expression": "length(n) > 0"}],
            row_rules=[{"name": "r", "expect": "length(n) > 0"}],
        )
        result = engine.validate_dataframe(pd.DataFrame({"n": [1.5, 2.5]}), contract)
        assert {c.clause_target: c.status for c in result.clause_results} == {
            "b": ClauseStatus.ERROR, "r": ClauseStatus.ERROR,
        }

    def test_text_functions_are_not_numeric_for_the_tolerance(self):
        from akad.rules.expr import Scope, Tolerance, to_sql

        scope = Scope(tables={"t": ("t", None)}, default="t")
        sql = to_sql("lower(s) == 'a' and length(s) == 2", scope, Tolerance(abs=0.5))
        assert "(lower(t.\"s\") = 'a')" in sql
        assert "ABS(length(t.\"s\") - 2) <= 0.5" in sql


# ─── the differ ──────────────────────────────────────────────────────────────

def _diff(old: dict[str, Any], new: dict[str, Any]) -> dict[str, tuple[DiffSeverity, str]]:
    entries = diff_contracts(
        _contract(quality=[{"column": "c", **old}]), _contract(quality=[{"column": "c", **new}]),
    )
    return {e.path: (e.severity, e.message) for e in entries}


B, N = DiffSeverity.BREAKING, DiffSeverity.NON_BREAKING


class TestDiffer:
    @pytest.mark.parametrize(("old", "new", "path", "severity"), [
        ({}, {"pattern": "a+"}, "quality.c.pattern", N),
        ({"pattern": "a+"}, {}, "quality.c.pattern", B),
        ({"pattern": "a+"}, {"pattern": "a"}, "quality.c.pattern", B),   # can't be judged: breaking
        ({}, {"min_length": 2}, "quality.c.min_length", N),
        ({"min_length": 2}, {"min_length": 3}, "quality.c.min_length", N),
        ({"min_length": 3}, {"min_length": 2}, "quality.c.min_length", B),
        ({"min_length": 3}, {}, "quality.c.min_length", B),
        ({"max_length": 5}, {"max_length": 4}, "quality.c.max_length", N),
        ({"max_length": 5}, {"max_length": 6}, "quality.c.max_length", B),
        ({}, {"unique": True}, "quality.c.unique", N),
        ({"unique": True}, {}, "quality.c.unique", B),
        ({"unique": True}, {"unique": False}, "quality.c.unique", B),
        ({}, {"scale": 2}, "quality.c.scale", N),
        ({"scale": 2}, {}, "quality.c.scale", B),
        ({"precision": 10, "scale": 2}, {"precision": 10, "scale": 1}, "quality.c.scale", B),
        ({"precision": 10, "scale": 2}, {"precision": 9, "scale": 2}, "quality.c.precision", N),
        ({"precision": 10, "scale": 2}, {"precision": 11, "scale": 2}, "quality.c.precision", B),
        ({"scale": 2}, {"precision": 10, "scale": 2}, "quality.c.precision", N),
    ])
    def test_tightening_is_non_breaking_and_loosening_breaking(self, old, new, path, severity):
        entries = _diff(old, new)
        assert path in entries, entries
        assert entries[path][0] is severity, entries[path]


# ─── failed rows and split() (#59) ───────────────────────────────────────────

class TestFailedRows:
    def test_split_moves_the_rows_of_each_row_level_check(self):
        from akad import DataContractValidator
        from akad.failed_rows import FAILED_CLAUSES_COLUMN

        contract = _contract(quality=[
            {"column": "code", "pattern": "[A-Z]{2}", "max_length": 2},
            {"column": "id", "unique": True},
            {"column": "amt", "scale": 1},
            {"column": "name", "min_length": 2, "max_violations": 5},   # passes within the limit
        ])
        df = pd.DataFrame({
            "code": ["AB", "abc", None, "CD"],
            "id": [1, 2, 2, 3],
            "amt": [1.5, 1.0, 2.0, 1.25],
            "name": ["ok", "x", "ok", "ok"],
        })
        valid, invalid, _ = DataContractValidator(contract=contract).split(df)
        assert list(valid.index) == [0]
        assert dict(zip(invalid.index, invalid[FAILED_CLAUSES_COLUMN], strict=True)) == {
            1: ["quality.pattern(code)", "quality.max_length(code)", "quality.unique(id)", "quality.min_length(name)"],
            2: ["quality.unique(id)"],
            3: ["quality.precision(amt)"],
        }


def test_classified_redaction_masks_the_samples_of_a_pii_column():
    # #62: under redact: classified, the samples of a classified column are masked, others kept.
    contract = _contract(
        schema={"columns": [{"name": "email", "type": "string", "classification": "pii"},
                            {"name": "code", "type": "string"}]},
        quality=[{"column": "email", "pattern": ".+@.+"}, {"column": "code", "max_length": 2}],
    )
    df = pd.DataFrame({"email": ["a@b", "SECRET-MAIL"], "code": ["ab", "abc"]})
    result = engine.validate_dataframe(df, contract)
    redacted = redact_result(result, mode="classified", contract=contract)
    by = {(c.clause_type, c.clause_target): c for c in redacted.clause_results}
    assert by[("quality.pattern", "email")].observed == REDACTED
    assert by[("quality.max_length", "code")].observed["unexpected"] == ["abc"]
    assert "SECRET-MAIL" not in json.dumps(redacted.to_dict())
