"""Issue #64: distribution checks (mean, stddev, quantiles, distinct, sum, PSI).

- Statistics ignore NULLs and NaN; a column without non-null values fails
  every bound (fail-closed) with ``value: null``.
- ``stddev`` is the sample standard deviation (ddof=1); quantiles use linear
  interpolation; integer sums are exact.
- PSI against inline bins or a reference file next to the contract, which the
  security policy must allow; bins are checked when the contract loads.
- pandas, Arrow and Polars input give the same values; ``on_fail``, periods,
  redaction, the differ and the read plan all know the new section.
"""
from __future__ import annotations

import json
import math
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml
from pydantic import ValidationError

from akad import engine
from akad.contract_loader import load_contract
from akad.differ import DiffSeverity, diff_contracts
from akad.errors import ContractLoadError
from akad.models.contract import PSI_EPSILON, DataContract
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus, ValidationResult
from akad.policy import SecurityPolicy, use_policy
from akad.read_plan import read_plan, row_level_columns
from akad.sdk import DataContractValidator
from akad.secrets import REDACTED, redact_result
from akad.validators.distribution_validator import DistributionValidator, psi_value

B = DiffSeverity.BREAKING
NB = DiffSeverity.NON_BREAKING


def _raw(**sections: Any) -> dict[str, Any]:
    return {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "t64", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "parquet", "location": "unused"},
        **sections,
    }


def _contract(*checks: dict[str, Any], **sections: Any) -> DataContract:
    return DataContract.model_validate(_raw(distribution=list(checks), **sections))


def _run(df: Any, contract: DataContract, **kwargs: Any) -> ValidationResult:
    return engine.validate_dataframe(df, contract, **kwargs)


def _clauses(result: ValidationResult, clause_type: str | None = None) -> list[ClauseResult]:
    return [
        c for c in result.clause_results
        if c.clause_type.startswith("distribution") and (clause_type is None or c.clause_type == clause_type)
    ]


def _one(result: ValidationResult, clause_type: str) -> ClauseResult:
    found = _clauses(result, clause_type)
    assert len(found) == 1, found
    return found[0]


WIDE = {"min": -1e18, "max": 1e18}
ALL_STATS = {
    "mean": WIDE, "stddev": {"max": 1e18}, "quantiles": {"p0": WIDE, "p25": WIDE, "p50": WIDE, "p95": WIDE,
                                                         "p99.9": WIDE, "p100": WIDE},
    "distinct_count": {"min": 0}, "distinct_ratio": {"min": 0}, "sum": WIDE,
}


def _values(result: ValidationResult) -> dict[str, Any]:
    return {c.observed["metric"]: c.observed["value"] for c in _clauses(result) if c.clause_type != "distribution"}


# ── the statistics, cross-checked against numpy and pandas ───────────────────

class TestStatistics:
    @pytest.fixture
    def series(self) -> pd.Series:
        rng = np.random.default_rng(64)
        values = rng.normal(100, 15, 2000).round(3)
        values[rng.choice(2000, 150, replace=False)] = np.nan
        return pd.Series(values)

    def test_float_column_with_nulls_matches_numpy(self, series):
        result = _run(pd.DataFrame({"x": series}), _contract({"column": "x", **ALL_STATS}))
        got = _values(result)
        present = series.dropna().to_numpy()
        assert got["mean"] == pytest.approx(present.mean(), rel=1e-12)
        assert got["stddev"] == pytest.approx(present.std(ddof=1), rel=1e-12)
        assert got["stddev"] == pytest.approx(series.std(), rel=1e-12)       # pandas: ddof=1, skips NaN
        for key, q in (("p0", 0), ("p25", 0.25), ("p50", 0.5), ("p95", 0.95), ("p99.9", 0.999), ("p100", 1)):
            assert got[key] == pytest.approx(np.quantile(present, q, method="linear"), rel=1e-12), key
            assert got[key] == pytest.approx(series.quantile(q), rel=1e-12), key
        assert got["sum"] == pytest.approx(present.sum(), rel=1e-12)
        assert got["distinct_count"] == series.nunique()
        assert got["distinct_ratio"] == pytest.approx(series.nunique() / series.count())
        assert all(c.status == ClauseStatus.PASS for c in _clauses(result))
        mean = _one(result, "distribution.mean")
        assert mean.observed == {"metric": "mean", "value": got["mean"], "non_null": 1850, "total": 2000}

    def test_integer_column_with_nulls(self):
        s = pd.Series([1, 2, None, 4, 4, 10], dtype="Int64")
        got = _values(_run(pd.DataFrame({"n": s}), _contract({"column": "n", **ALL_STATS})))
        present = np.array([1, 2, 4, 4, 10], dtype=float)
        assert got["mean"] == pytest.approx(present.mean())
        assert got["stddev"] == pytest.approx(present.std(ddof=1))
        assert got["p50"] == 4.0 and got["p25"] == 2.0
        assert got["sum"] == 21 and isinstance(got["sum"], int)
        assert got["distinct_count"] == 4
        assert got["distinct_ratio"] == pytest.approx(0.8)

    def test_quantiles_interpolate_linearly(self):
        result = _run(pd.DataFrame({"x": [1, 2, 3, 4]}), _contract({"column": "x", "quantiles": {
            "p50": WIDE, "p10": WIDE, "p75": WIDE}}))
        clauses = _clauses(result, "distribution.quantile")
        assert [c.expected["quantile"] for c in clauses] == ["p10", "p50", "p75"]   # in quantile order
        assert [c.observed["value"] for c in clauses] == pytest.approx([1.3, 2.5, 3.25])
        assert [c.observed["metric"] for c in clauses] == ["p10", "p50", "p75"]

    def test_integer_sum_is_exact_beyond_int64(self):
        big = 2**62
        df = pd.DataFrame({"n": pd.Series([big, big, big, 1], dtype="Int64")})
        got = _values(_run(df, _contract({"column": "n", "sum": {"min": 0}, "mean": {"min": 0}})))
        assert got["sum"] == 3 * big + 1
        assert got["mean"] == (3 * big + 1) / 4

    def test_decimal_column(self):
        values = [Decimal("1.50"), None, Decimal("2.25"), Decimal("3.00")]
        table = pa.table({"d": pa.array(values, pa.decimal128(10, 2))})
        got = _values(_run(table, _contract({"column": "d", "mean": WIDE, "sum": WIDE, "stddev": {"max": 9},
                                             "quantiles": {"p50": WIDE}})))
        assert got["mean"] == pytest.approx(6.75 / 3)
        assert got["sum"] == pytest.approx(6.75)
        assert got["stddev"] == pytest.approx(np.std([1.5, 2.25, 3.0], ddof=1))
        assert got["p50"] == pytest.approx(2.25)

    def test_nan_counts_as_null_in_arrow_backed_columns(self):
        s = pd.Series([1.0, float("nan"), 3.0], dtype="Float64")   # masked dtype keeps NaN apart from NA
        got = _values(_run(pd.DataFrame({"x": s}), _contract({"column": "x", "mean": WIDE, "sum": WIDE})))
        assert got == {"mean": 2.0, "sum": 4.0}

    def test_nan_counts_as_null_in_pyarrow_dtype_columns(self):
        # An ArrowDtype float column can hold NaN that is not NULL.
        s = pd.Series(pd.arrays.ArrowExtensionArray(pa.array([1.0, float("nan"), 3.0, None])))
        got = _values(_run(pd.DataFrame({"x": s}), _contract({"column": "x", "mean": WIDE, "sum": WIDE})))
        assert got == {"mean": 2.0, "sum": 4.0}

    def test_distinct_on_text(self):
        df = pd.DataFrame({"t": ["a", "b", None, "a", "c"]})
        got = _values(_run(df, _contract({"column": "t", "distinct_count": {"min": 3, "max": 3},
                                          "distinct_ratio": {"min": 0.75, "max": 0.75}})))
        assert got == {"distinct_count": 3, "distinct_ratio": 0.75}

    def test_bounds_are_inclusive_and_fail_outside(self):
        df = pd.DataFrame({"x": [10, 20, 30]})
        ok = _run(df, _contract({"column": "x", "mean": {"min": 20, "max": 20}, "sum": {"max": 60}}))
        assert [c.status for c in _clauses(ok)] == [ClauseStatus.PASS, ClauseStatus.PASS]
        bad = _run(df, _contract({"column": "x", "mean": {"max": 19.5}}))
        mean = _one(bad, "distribution.mean")
        assert mean.status == ClauseStatus.FAIL
        assert mean.expected == {"max": 19.5}
        assert mean.message == 'Column "x" mean 20.0 is not <= 19.5'
        assert bad.overall_status == OverallStatus.BREACH

    def test_distinct_ratio_compares_exactly(self):
        df = pd.DataFrame({"x": [1, 2, 3, 3, 3, 3, 3, 3, 3, 3]})   # 3 distinct of 10: exactly 0.3
        result = _run(df, _contract({"column": "x", "distinct_ratio": {"min": 0.3, "max": 0.3}}))
        assert _one(result, "distribution.distinct_ratio").status == ClauseStatus.PASS


# ── NULL, empty and type handling ────────────────────────────────────────────

class TestNoData:
    @pytest.mark.parametrize("values", [
        pd.Series([], dtype=float),
        pd.Series([None, None], dtype=float),
        pd.Series([None, None], dtype="Int64"),
    ], ids=["empty", "all-null-float", "all-null-int"])
    def test_every_check_fails_with_a_null_value(self, values):
        contract = _contract({"column": "x", **ALL_STATS,
                              "psi": {"max_psi": 1, "edges": [0, 1], "proportions": [1]}})
        result = _run(pd.DataFrame({"x": values}), contract)
        clauses = _clauses(result)
        assert len(clauses) == 12
        for clause in clauses:
            assert clause.status == ClauseStatus.FAIL, clause
            assert clause.observed["value"] is None
            assert clause.observed["non_null"] == 0
            assert "no non-null values" in clause.message
        assert result.overall_status == OverallStatus.BREACH

    def test_stddev_needs_two_values(self):
        result = _run(pd.DataFrame({"x": [5.0, None]}), _contract({"column": "x", "stddev": {"max": 1}}))
        clause = _one(result, "distribution.stddev")
        assert clause.status == ClauseStatus.FAIL and clause.observed["value"] is None
        assert "at least two non-null values" in clause.message

    def test_missing_column_fails(self):
        result = _run(pd.DataFrame({"y": [1]}), _contract({"column": "x", "mean": WIDE}))
        clause = _one(result, "distribution")
        assert clause.status == ClauseStatus.FAIL
        assert clause.observed == {"present": False}

    @pytest.mark.parametrize("values", [["a", "b"], [True, False], pd.to_datetime(["2024-01-01", "2024-01-02"])])
    def test_non_numeric_column_is_an_error(self, values):
        contract = _contract({"column": "x", "mean": WIDE, "quantiles": {"p50": WIDE},
                              "psi": {"max_psi": 1, "edges": [0, 1], "proportions": [1]}})
        result = _run(pd.DataFrame({"x": values}), contract)
        clauses = _clauses(result)
        assert {c.status for c in clauses} == {ClauseStatus.ERROR}
        assert all("not numeric" in c.message for c in clauses)
        assert result.overall_status == OverallStatus.ERROR

    def test_unhashable_values_are_an_error_for_distinct_and_categories(self):
        df = pd.DataFrame({"x": [[1], [2]]})
        result = _run(df, _contract({"column": "x", "distinct_count": {"min": 1}, "distinct_ratio": {"min": 0},
                                     "psi": {"max_psi": 1, "categories": ["a"], "proportions": [1]}}))
        clauses = _clauses(result)
        assert len(clauses) == 3
        assert {c.status for c in clauses} == {ClauseStatus.ERROR}
        assert all(c.message.startswith('Column "x": cannot compute') for c in clauses)

    def test_mixed_objects_are_an_error(self):
        df = pd.DataFrame({"x": pd.Series([1, "a"], dtype=object)})
        clause = _one(_run(df, _contract({"column": "x", "mean": WIDE})), "distribution.mean")
        assert clause.status == ClauseStatus.ERROR and "not numeric" in clause.message


# ── input formats give the same values ───────────────────────────────────────

class TestInputEquivalence:
    def _contract(self) -> DataContract:
        return _contract(
            {"column": "n", **ALL_STATS, "psi": {"max_psi": 5, "edges": [0, 3, 10], "proportions": [0.5, 0.5]}},
            {"column": "t", "distinct_count": {"min": 0}, "distinct_ratio": {"min": 0},
             "psi": {"max_psi": 5, "categories": ["a", "b"], "proportions": [0.6, 0.4]}},
        )

    def _table(self) -> pa.Table:
        return pa.table({
            "n": pa.array([1, 2, None, 4, 4, 10, 11], pa.int64()),
            "t": pa.array(["a", None, "b", "b", "c", "a", "a"]),
        })

    def _observed(self, result: ValidationResult) -> list[Any]:
        return [(c.clause_type, c.clause_target, c.status, c.observed) for c in _clauses(result)]

    def test_pandas_arrow_and_polars_agree(self):
        table = self._table()
        contract = self._contract()
        pandas_df = pd.DataFrame({
            "n": pd.Series([1, 2, None, 4, 4, 10, 11], dtype="Int64"),
            "t": ["a", None, "b", "b", "c", "a", "a"],
        })
        expected = self._observed(_run(pandas_df, contract))
        assert len(expected) == 15
        assert self._observed(_run(table, contract)) == expected
        assert self._observed(_run(table.to_batches()[0], contract)) == expected
        float_df = pandas_df.astype({"n": float})            # NumPy float: NULL is NaN
        assert [o[3]["value"] for o in self._observed(_run(float_df, contract))] == pytest.approx(
            [o[3]["value"] for o in expected])
        pl = pytest.importorskip("polars")
        frame = pl.from_arrow(table)
        assert self._observed(_run(frame, contract)) == expected
        assert self._observed(_run(frame.lazy(), contract)) == expected


# ── PSI ──────────────────────────────────────────────────────────────────────

class TestPsi:
    def test_known_answer_numeric(self):
        # 30 of 40 values in the first bin, 10 in the second, against 50/50.
        df = pd.DataFrame({"x": [1.0] * 30 + [15.0] * 10 + [None] * 5})
        psi = {"max_psi": 0.25, "edges": [0, 10, 20], "proportions": [0.5, 0.5]}
        clause = _one(_run(df, _contract({"column": "x", "psi": psi})), "distribution.psi")
        known = 0.25 * math.log(0.75 / 0.5) + (-0.25) * math.log(0.25 / 0.5)
        assert clause.observed["value"] == pytest.approx(known)
        assert known == pytest.approx(0.274653, abs=1e-6)
        assert clause.status == ClauseStatus.FAIL      # above 0.25
        assert clause.expected == {"max_psi": 0.25}
        assert clause.observed["proportions"] == [0.75, 0.25]
        assert clause.observed["outside"] == 0
        assert clause.observed["non_null"] == 40 and clause.observed["total"] == 45

    def test_identical_distribution_is_zero(self):
        df = pd.DataFrame({"x": [1, 2, 3, 4]})
        clause = _one(_run(df, _contract({"column": "x", "psi": {
            "max_psi": 0.1, "edges": [0, 2.5, 5], "proportions": [0.5, 0.5]}})), "distribution.psi")
        assert clause.observed["value"] == 0 and clause.status == ClauseStatus.PASS

    def test_bin_edges(self):
        # Left edge in, right edge out, except the last bin's right edge.
        df = pd.DataFrame({"x": [0.0, 10.0, 20.0, -1.0, 21.0]})
        clause = _one(_run(df, _contract({"column": "x", "psi": {
            "max_psi": 100, "edges": [0, 10, 20], "proportions": [0.5, 0.5]}})), "distribution.psi")
        assert clause.observed["proportions"] == [0.2, 0.4]
        assert clause.observed["outside"] == 2
        assert "2 value(s) lie outside the reference bins" not in clause.message   # passed: no message

    def test_infinite_edges(self):
        df = pd.DataFrame({"x": [-1e300, 0.5, 1e300]})
        clause = _one(_run(df, _contract({"column": "x", "psi": {
            "max_psi": 100, "edges": [float("-inf"), 0, float("inf")], "proportions": [0.5, 0.5]}})),
            "distribution.psi")
        assert clause.observed["outside"] == 0
        assert clause.observed["proportions"] == pytest.approx([1 / 3, 2 / 3])

    def test_zero_shares_use_epsilon(self):
        # Every value in a bin the reference gives 0, plus a category the reference lacks.
        df = pd.DataFrame({"g": ["A", "A", "Z", None]})
        clause = _one(_run(df, _contract({"column": "g", "psi": {
            "max_psi": 0.1, "categories": ["A", "B"], "proportions": [0.0, 1.0]}})), "distribution.psi")
        a_a, a_b, a_z = 2 / 3, PSI_EPSILON, 1 / 3
        e_a, e_b, e_z = PSI_EPSILON, 1.0, PSI_EPSILON
        known = sum((a - e) * math.log(a / e) for a, e in ((a_a, e_a), (a_b, e_b), (a_z, e_z)))
        assert clause.observed["value"] == pytest.approx(known)
        assert clause.observed["outside"] == 1
        assert clause.status == ClauseStatus.FAIL
        assert "1 value(s) lie outside the reference bins" in clause.message

    def test_psi_value_function(self):
        assert psi_value([5, 5], 0, [0.5, 0.5]) == 0
        assert psi_value([1, 0], 0, [0.5, 0.5]) > 0

    def test_categories_of_an_integer_column(self):
        df = pd.DataFrame({"g": pd.Series([1, 1, 2, None], dtype="Int64")})
        clause = _one(_run(df, _contract({"column": "g", "psi": {
            "max_psi": 0.1, "categories": [1, 2], "proportions": [2 / 3, 1 / 3]}})), "distribution.psi")
        assert clause.observed["value"] == pytest.approx(0)
        assert clause.observed["outside"] == 0


# ── bins and bounds are checked when the contract loads ──────────────────────

class TestLoadValidation:
    @pytest.mark.parametrize(("psi", "problem"), [
        ({"edges": [0, 2, 1], "proportions": [0.5, 0.5]}, "strictly increasing"),
        ({"edges": [0, 1, 1], "proportions": [0.5, 0.5]}, "strictly increasing"),
        ({"edges": [0], "proportions": []}, "at least two values"),
        ({"edges": [0, float("nan"), 2], "proportions": [0.5, 0.5]}, "NaN"),
        ({"edges": [0, 1, 2], "proportions": [1.0]}, "2 bin(s) need 2 proportions"),
        ({"edges": [0, 1, 2], "proportions": [0.5, 0.4]}, "sum to 1"),
        ({"edges": [0, 1, 2], "proportions": [1.5, -0.5]}, "between 0 and 1"),
        ({"categories": ["a", "a"], "proportions": [0.5, 0.5]}, "repeats a value"),
        ({"categories": [], "proportions": []}, "at least one value"),
        ({"categories": ["a"], "edges": [0, 1], "proportions": [1]}, "not both"),
        ({"edges": [0, 1]}, "proportions is required"),
        ({"proportions": [1]}, "give edges or categories"),
        ({"reference": "refs.json"}, "akad.load_contract"),
    ])
    def test_bad_bins(self, psi, problem):
        with pytest.raises(ValidationError, match=problem.replace("(", r"\(").replace(")", r"\)")):
            _contract({"column": "x", "psi": {"max_psi": 0.1, **psi}})

    def test_rounded_proportions_load(self):
        _contract({"column": "x", "psi": {"max_psi": 0.1, "categories": ["a", "b", "c"],
                                          "proportions": [0.333, 0.333, 0.333]}})

    @pytest.mark.parametrize(("check", "problem"), [
        ({}, "give at least one of"),
        ({"mean": {}}, "give min, max or both"),
        ({"mean": {"min": 2, "max": 1}}, "greater than max"),
        ({"mean": {"max": float("inf")}}, "finite"),
        ({"quantiles": {"median": WIDE}}, "quantile keys are p0 to p100"),
        ({"quantiles": {"p101": WIDE}}, "quantile keys are p0 to p100"),
        ({"quantiles": {}}, "at least one entry"),
        ({"stddev": {"min": -1}}, "cannot be negative"),
        ({"distinct_ratio": {"max": 2}}, "between 0 and 1"),
        ({"psi": {"max_psi": 0, "edges": [0, 1], "proportions": [1]}}, "greater than 0"),
    ])
    def test_bad_checks(self, check, problem):
        with pytest.raises(ValidationError, match=problem):
            _contract({"column": "x", **check})

    def test_load_contract_names_the_key_path(self, tmp_path):
        path = tmp_path / "c.yaml"
        path.write_text(yaml.safe_dump(_raw(distribution=[
            {"column": "x", "psi": {"max_psi": 0.1, "edges": [0, 2, 1], "proportions": [0.5, 0.5]}},
        ])))
        with pytest.raises(ContractLoadError, match=r"distribution\[0\]\.psi: .*strictly increasing"):
            load_contract(path)

    def test_unknown_key_in_an_entry_is_an_error(self, tmp_path):
        path = tmp_path / "c.yaml"
        path.write_text(yaml.safe_dump(_raw(distribution=[{"column": "x", "maen": WIDE, "mean": WIDE}])))
        with pytest.raises(ContractLoadError, match="maen"):
            load_contract(path)

    def test_contract_without_the_section_dumps_as_before(self):
        contract = DataContract.model_validate(_raw())
        assert "distribution" not in contract.model_dump(by_alias=True)
        assert DistributionValidator().validate(pd.DataFrame({"x": [1]}), contract, None) == []

    def test_unset_statistics_are_left_out_of_the_dump(self):
        contract = _contract({"column": "x", "mean": {"min": 1}})
        assert contract.model_dump(by_alias=True)["distribution"] == [{"column": "x", "mean": {"min": 1.0, "max": None}}]


# ── reference files ──────────────────────────────────────────────────────────

class TestReferenceFile:
    def _write(self, tmp_path: Path, psi: dict[str, Any], name: str = "c.yaml") -> Path:
        path = tmp_path / name
        path.write_text(yaml.safe_dump(_raw(distribution=[{"column": "x", "psi": {"max_psi": 0.1, **psi}}])))
        return path

    def test_json_reference_relative_to_the_contract(self, tmp_path):
        (tmp_path / "refs").mkdir()
        (tmp_path / "refs" / "x.json").write_text(json.dumps({"edges": [0, 10, 20], "proportions": [0.5, 0.5]}))
        contract = load_contract(self._write(tmp_path, {"reference": "refs/x.json"}))
        psi = contract.distribution[0].psi
        assert psi is not None
        assert psi.edges == [0, 10, 20] and psi.proportions == [0.5, 0.5] and psi.reference == "refs/x.json"
        result = _run(pd.DataFrame({"x": [1.0, 15.0]}), contract)
        assert _one(result, "distribution.psi").observed["value"] == 0

    def test_yaml_reference_with_categories(self, tmp_path):
        (tmp_path / "x.yaml").write_text("categories: [A, B]\nproportions: [0.25, 0.75]\n")
        psi = load_contract(self._write(tmp_path, {"reference": "x.yaml"})).distribution[0].psi
        assert psi is not None and psi.categories == ["A", "B"]

    def test_dump_of_a_loaded_contract_validates_again(self, tmp_path):
        (tmp_path / "x.json").write_text(json.dumps({"edges": [0, 1], "proportions": [1]}))
        contract = load_contract(self._write(tmp_path, {"reference": "x.json"}))
        again = DataContract.model_validate(contract.model_dump(mode="json", by_alias=True))
        assert again == contract

    @pytest.mark.parametrize(("psi", "files", "problem"), [
        ({"reference": "missing.json"}, {}, "cannot read the reference file"),
        ({"reference": "x.json", "edges": [0, 1]}, {"x.json": "{}"}, "not both; remove edges or reference"),
        ({"reference": "s3://bucket/x.json"}, {}, "local file path"),
        ({"reference": 5}, {}, "expected the path"),
        ({"reference": "x.json"}, {"x.json": "[1, 2]"}, "must hold a mapping"),
        ({"reference": "x.json"}, {"x.json": '{"edges": [0, 1], "proportions": [1], "bins": 2}'}, "unknown key"),
        ({"reference": "x.json"}, {"x.json": '{"edges": [1, 0], "proportions": [1]}'}, "strictly increasing"),
    ])
    def test_bad_reference(self, tmp_path, psi, files, problem):
        for name, text in files.items():
            (tmp_path / name).write_text(text)
        with pytest.raises(ContractLoadError, match=problem):
            load_contract(self._write(tmp_path, psi))

    def test_the_security_policy_must_allow_the_location(self, tmp_path):
        (tmp_path / "refs").mkdir()
        (tmp_path / "refs" / "x.json").write_text(json.dumps({"edges": [0, 1], "proportions": [1]}))
        path = self._write(tmp_path, {"reference": "refs/x.json"})
        elsewhere = SecurityPolicy(allowed_locations=[str(tmp_path / "other")])
        with use_policy(elsewhere), pytest.raises(ContractLoadError, match=r"distribution\[0\]\.psi\.reference .*outside"):
            load_contract(path)
        with pytest.raises(ContractLoadError, match="outside"):
            DataContractValidator(contract_path=path, policy=elsewhere)
        allowed = SecurityPolicy(allowed_locations=[str(tmp_path / "refs")])
        assert DataContractValidator(contract_path=path, policy=allowed).contract.distribution[0].psi is not None

    def test_the_environment_policy_applies(self, tmp_path, monkeypatch):
        (tmp_path / "x.json").write_text(json.dumps({"edges": [0, 1], "proportions": [1]}))
        path = self._write(tmp_path, {"reference": "x.json"})
        monkeypatch.setenv("AKAD_ALLOWED_LOCATIONS", str(tmp_path / "other"))
        with pytest.raises(ContractLoadError, match="outside"):
            load_contract(path)


# ── integration with on_fail, periods, redaction, failed rows ────────────────

class TestIntegration:
    def test_on_fail_warn(self):
        result = _run(pd.DataFrame({"x": [1, 2]}), _contract({"column": "x", "mean": {"min": 5}, "on_fail": "warn"}))
        assert _one(result, "distribution.mean").status == ClauseStatus.WARN
        assert result.overall_status == OverallStatus.COMPLIANT

    def test_on_fail_warn_keeps_errors(self):
        result = _run(pd.DataFrame({"x": ["a"]}), _contract({"column": "x", "mean": {"min": 5}, "on_fail": "warn"}))
        assert _one(result, "distribution.mean").status == ClauseStatus.ERROR

    def test_only_the_batch_is_measured(self):
        df = pd.DataFrame({"period": ["2024-01", "2024-01", "2024-02"], "x": [100.0, 100.0, 1.0]})
        contract = _contract({"column": "x", "mean": {"max": 10}}, periods={"column": "period"})
        assert _one(_run(df, contract, periods="2024-02"), "distribution.mean").observed["value"] == 1.0
        assert _one(_run(df, contract), "distribution.mean").observed["value"] == pytest.approx(67)

    def test_redaction_masks_the_value_and_keeps_the_metric(self):
        result = _run(pd.DataFrame({"x": [424242.5]}), _contract({"column": "x", "mean": {"min": 0},
                                                                   "sum": {"max": 0}}))
        redacted = redact_result(result)
        passed = _one(redacted, "distribution.mean")
        assert passed.observed == {"metric": "mean", "value": REDACTED, "non_null": 1, "total": 1}
        assert _one(redacted, "distribution.sum").observed == REDACTED
        assert "424242" not in json.dumps(redacted.to_dict())

    def test_classified_redaction_masks_only_classified_columns(self):
        contract = _contract(
            {"column": "salary", "mean": {"min": 0}},
            {"column": "amount", "mean": {"min": 0}},
            schema={"columns": [{"name": "salary", "type": "float", "classification": "pii"},
                                {"name": "amount", "type": "float"}]},
        )
        result = _run(pd.DataFrame({"salary": [4242.5], "amount": [7.25]}), contract)
        redacted = redact_result(result, mode="classified", contract=contract)
        by_column = {c.clause_target: c for c in _clauses(redacted, "distribution.mean")}
        assert by_column["salary"].observed["value"] == REDACTED
        assert by_column["amount"].observed["value"] == 7.25

    def test_split_moves_no_rows(self):
        contract = _contract({"column": "x", "mean": {"max": 0}})
        validator = DataContractValidator(contract=contract)
        df = pd.DataFrame({"x": [1.0, 2.0]})
        valid, invalid, result = validator.split(df)
        assert len(valid) == 2 and len(invalid) == 0
        assert _one(result, "distribution.mean").status == ClauseStatus.FAIL

    def test_failed_rows_manifest_lists_it_as_not_row_level(self, tmp_path):
        contract = _contract({"column": "x", "mean": {"max": 0}})
        DataContractValidator(contract=contract, failed_rows_dir=tmp_path).validate_dataframe(
            pd.DataFrame({"x": [1.0]}))
        manifest = json.loads(next(tmp_path.glob("*/manifest.json")).read_text())
        assert manifest["not_listed"][0]["reason"] == "not a row-level check"
        assert manifest["not_listed"][0]["clause_type"] == "distribution.mean"


# ── read plan ────────────────────────────────────────────────────────────────

class TestReadPlan:
    def test_distribution_columns_are_read(self):
        contract = _contract({"column": "amount", "mean": WIDE}, quality=[{"column": "id", "max_null_percentage": 0}])
        assert row_level_columns(contract) == {"amount", "id"}
        assert read_plan(contract).primary == {"amount", "id"}

    def test_parquet_read_keeps_pushdown(self, tmp_path):
        path = tmp_path / "data.parquet"
        pq.write_table(pa.table({"amount": [1.0, 2.0, 3.0], "unused": ["a", "b", "c"]}), path)
        raw = _raw(distribution=[{"column": "amount", "mean": {"min": 2, "max": 2}}])
        raw["dataset"]["location"] = str(path)
        contract = DataContract.model_validate(raw)
        assert engine.required_columns(contract) == ["amount"]
        result = engine.validate(contract)
        assert result.overall_status == OverallStatus.COMPLIANT
        assert _one(result, "distribution.mean").observed["value"] == 2.0


# ── akad diff ────────────────────────────────────────────────────────────────

def _diff(old: dict[str, Any], new: dict[str, Any]) -> list[tuple[DiffSeverity, str]]:
    return [(e.severity, e.path) for e in diff_contracts(_contract(old), _contract(new))]


PSI = {"max_psi": 0.1, "edges": [0, 1, 2], "proportions": [0.5, 0.5]}


class TestDiffer:
    @pytest.mark.parametrize(("old", "new", "expected"), [
        ({"mean": {"max": 10}}, {"mean": {"max": 20}}, [(B, "distribution.x.mean.max")]),
        ({"mean": {"max": 10}}, {"mean": {"max": 5}}, [(NB, "distribution.x.mean.max")]),
        ({"mean": {"min": 10}}, {"mean": {"min": 5}}, [(B, "distribution.x.mean.min")]),
        ({"mean": {"min": 10}}, {"mean": {"min": 15}}, [(NB, "distribution.x.mean.min")]),
        ({"mean": {"min": 1, "max": 10}}, {"mean": {"min": 1}}, [(B, "distribution.x.mean.max")]),
        ({"mean": {"min": 1}}, {"mean": {"min": 1}, "sum": {"max": 5}}, [(NB, "distribution.x.sum.max")]),
        ({"mean": {"min": 1}, "sum": {"max": 5}}, {"mean": {"min": 1}}, [(B, "distribution.x.sum.max")]),
        ({"quantiles": {"p50": {"max": 5}}}, {"quantiles": {"p50": {"max": 6}}},
         [(B, "distribution.x.quantiles.p50.max")]),
        ({"quantiles": {"p50": {"max": 5}}}, {"quantiles": {"p50": {"max": 5}, "p95": {"max": 9}}},
         [(NB, "distribution.x.quantiles.p95")]),
        ({"quantiles": {"p50": {"max": 5}, "p95": {"max": 9}}}, {"quantiles": {"p50": {"max": 5}}},
         [(B, "distribution.x.quantiles.p95")]),
        ({"quantiles": {"p95": {"max": 9}}}, {"quantiles": {"p90": {"max": 9}}},
         [(B, "distribution.x.quantiles.p95"), (NB, "distribution.x.quantiles.p90")]),
        ({"distinct_ratio": {"min": 0.5}}, {"distinct_ratio": {"min": 0.4}}, [(B, "distribution.x.distinct_ratio.min")]),
        ({"mean": {"min": 1}}, {"mean": {"min": 1}, "on_fail": "warn"}, [(B, "distribution.x.on_fail")]),
        ({"mean": {"min": 1}}, {"mean": {"min": 1}, "psi": PSI}, [(NB, "distribution.x.psi")]),
        ({"mean": {"min": 1}, "psi": PSI}, {"mean": {"min": 1}}, [(B, "distribution.x.psi")]),
        ({"psi": PSI}, {"psi": {**PSI, "max_psi": 0.2}}, [(B, "distribution.x.psi.max_psi")]),
        ({"psi": PSI}, {"psi": {**PSI, "max_psi": 0.05}}, [(NB, "distribution.x.psi.max_psi")]),
        ({"psi": PSI}, {"psi": {**PSI, "edges": [0, 1.5, 2]}}, [(B, "distribution.x.psi.edges")]),
        ({"psi": PSI}, {"psi": {**PSI, "proportions": [0.4, 0.6]}}, [(B, "distribution.x.psi.proportions")]),
    ])
    def test_classification(self, old, new, expected):
        assert _diff({"column": "x", **old}, {"column": "x", **new}) == expected

    def test_check_added_and_removed(self):
        old = DataContract.model_validate(_raw())
        new = _contract({"column": "x", "mean": {"min": 1}})
        assert [(e.severity, e.path) for e in diff_contracts(old, new)] == [(NB, "distribution.x")]
        assert [(e.severity, e.path) for e in diff_contracts(new, old)] == [(B, "distribution.x")]

    def test_a_changed_reference_file_is_breaking(self, tmp_path):
        def contract_with(name: str, proportions: list[float]) -> DataContract:
            folder = tmp_path / name
            folder.mkdir()
            (folder / "x.json").write_text(json.dumps({"edges": [0, 1, 2], "proportions": proportions}))
            path = folder / "c.yaml"
            path.write_text(yaml.safe_dump(_raw(distribution=[
                {"column": "x", "psi": {"max_psi": 0.1, "reference": "x.json"}}])))
            return load_contract(path)

        old, new = contract_with("old", [0.5, 0.5]), contract_with("new", [0.6, 0.4])
        assert [(e.severity, e.path) for e in diff_contracts(old, new)] == [(B, "distribution.x.psi.proportions")]
        assert diff_contracts(old, contract_with("same", [0.5, 0.5])) == []
