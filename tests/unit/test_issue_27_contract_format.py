"""Tests for Issue #27: expanded types (long/array/struct), volume trends, SemVer, and differ coverage."""
from __future__ import annotations

import pandas as pd
import pyarrow as pa
import pytest
from pydantic import ValidationError

from akad.differ import DiffSeverity, diff_contracts
from akad.engine import validate_dataframe
from akad.models.contract import DataContract
from akad.models.result import ClauseStatus, OverallStatus
from akad.validators.schema_validator import SchemaValidator
from tests.conftest import make_contract


class TestExpandedTypes:
    def test_long_array_and_struct_types(self):
        df = pd.DataFrame({
            "big_id": pd.Series([10**12, 10**12 + 1], dtype="int64"),
            "tags": pd.Series([["a", "b"], ["c"]], dtype=object),
            "meta": pd.Series([{"k": 1}, {"k": 2}], dtype=object),
            "arrow_arr": pd.Series(pa.array([[1, 2], [3]], type=pa.list_(pa.int64())), dtype=pd.ArrowDtype(pa.list_(pa.int64()))),
        })
        c = make_contract(schema_columns=[
            {"name": "big_id", "type": "long"},
            {"name": "tags", "type": "array"},
            {"name": "meta", "type": "struct"},
            {"name": "arrow_arr", "type": "array"},
        ])
        res = SchemaValidator().validate(df, c, None)
        assert all(r.status == ClauseStatus.PASS for r in res)

    def test_array_and_struct_reject_wrong_object_types(self):
        df = pd.DataFrame({"tags": pd.Series(["not-a-list"], dtype=object), "meta": pd.Series([[1, 2]], dtype=object)})
        c = make_contract(schema_columns=[
            {"name": "tags", "type": "array"},
            {"name": "meta", "type": "struct"},
        ])
        res = SchemaValidator().validate(df, c, None)
        assert all(r.status == ClauseStatus.FAIL for r in res)


class TestVolumeTrendsAndGrains:
    def test_volume_drop_and_spike_checks(self):
        df = pd.DataFrame({
            "period": ["2024-01"] * 10 + ["2024-02"] * 4,  # 60% drop
            "v": range(14),
        })
        c = DataContract.model_validate({
            "apiVersion": "datacontract/v1", "kind": "DataContract",
            "metadata": {"name": "t", "version": "1.0.0", "owner": {"team": "T", "email": "t@e.com"}},
            "dataset": {"format": "parquet", "location": "x.parquet"},
            "periods": {"column": "period", "grain": "month"},
            "volume": {"max_drop_percentage": 25.0, "max_spike_percentage": 50.0},
        })
        res = validate_dataframe(df, c)
        assert res.overall_status == OverallStatus.BREACH
        drop = next(x for x in res.clause_results if x.clause_type == "volume.max_drop_percentage")
        assert drop.status == ClauseStatus.FAIL


class TestLocalSemverAndDifferCoverage:
    def test_invalid_semver_rejected_locally(self):
        with pytest.raises(ValidationError):
            make_contract(version="not-a-version")

    def test_differ_catches_on_breach_extra_cols_and_dataset_changes(self):
        old = make_contract(
            location="/data/v1.parquet",
            on_breach="fail",
            schema_columns=[{"name": "a", "type": "string"}],
        )
        assert old.schema_ is not None
        old.schema_.enforce_no_extra_columns = True

        new = make_contract(
            location="/data/v2.parquet",
            on_breach="warn",
            schema_columns=[{"name": "a", "type": "string"}],
        )
        assert new.schema_ is not None
        new.schema_.enforce_no_extra_columns = False

        entries = diff_contracts(old, new)
        by_path = {e.path: e for e in entries}
        assert by_path["on_breach"].severity == DiffSeverity.BREAKING
        assert by_path["schema.enforce_no_extra_columns"].severity == DiffSeverity.BREAKING
        assert by_path["dataset.location"].severity == DiffSeverity.BREAKING
