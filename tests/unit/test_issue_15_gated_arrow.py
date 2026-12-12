"""Tests for Issue #15: gated in-memory validation and PyArrow Table/RecordBatch support."""
from __future__ import annotations

import pandas as pd
import pyarrow as pa
import pytest

from akad import DataContractBreachError, DataContractValidator
from akad.engine import validate_dataframe
from akad.models.result import OverallStatus
from tests.conftest import make_contract


class TestArrowInMemorySupport:
    def test_engine_accepts_pyarrow_table_and_record_batch(self):
        c = make_contract(
            schema_columns=[{"name": "id", "type": "integer"}, {"name": "amount", "type": "float"}],
            volume={"min_rows": 2},
        )
        tbl = pa.table({"id": [1, 2, 3], "amount": [10.5, 20.0, 30.25]})
        batch = pa.RecordBatch.from_arrays([pa.array([1, 2]), pa.array([5.0, 6.0])], names=["id", "amount"])

        assert validate_dataframe(tbl, c).overall_status == OverallStatus.COMPLIANT
        assert validate_dataframe(batch, c).overall_status == OverallStatus.COMPLIANT


class TestGatedValidateDataFrame:
    def test_sdk_validate_dataframe_invokes_callback_and_raises_on_breach(self):
        c = make_contract(on_breach="fail", volume={"min_rows": 10})
        seen = []
        validator = DataContractValidator(
            contract=c,
            on_breach_callback=lambda contract, res: seen.append((contract, res)),
        )

        tbl = pa.table({"id": [1, 2]})
        with pytest.raises(DataContractBreachError) as exc_info:
            validator.validate_dataframe(tbl)

        assert exc_info.value.result.run_id is not None
        assert len(seen) == 1
        assert seen[0][1].overall_status == OverallStatus.BREACH

    def test_sdk_validate_dataframe_compliant_returns_without_callback(self):
        c = make_contract(on_breach="fail", volume={"min_rows": 2})
        seen = []
        validator = DataContractValidator(
            contract=c,
            on_breach_callback=lambda contract, res: seen.append((contract, res)),
        )

        res = validator.validate_dataframe(pd.DataFrame({"id": [1, 2, 3]}))
        assert res.overall_status == OverallStatus.COMPLIANT
        assert res.run_id is not None
        assert seen == []
