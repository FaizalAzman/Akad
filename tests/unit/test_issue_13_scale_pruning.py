"""Tests for Issue #13: Parquet column pruning, filter pushdown, metadata row count, and shallow copies."""
from __future__ import annotations

from unittest.mock import patch

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from akad.engine import required_columns, validate
from akad.models.contract import DatasetSpec
from akad.models.result import ClauseStatus, OverallStatus
from akad.readers.parquet_reader import ParquetReader
from tests.conftest import make_contract


class TestColumnPruningAndPushdown:
    def test_required_columns_extracts_minimal_set(self):
        c = make_contract(
            schema_columns=[{"name": "id", "type": "integer"}],
            quality=[{"column": "amount", "min_value": 0}],
            business_rules=[{"name": "r", "expression": "amount > fee"}],
        )
        assert required_columns(c) == ["amount", "fee", "id"]

    def test_required_columns_disabled_when_enforce_no_extra_columns(self):
        c = make_contract(schema_columns=[{"name": "id", "type": "integer"}])
        assert c.schema_ is not None
        c.schema_.enforce_no_extra_columns = True
        assert required_columns(c) is None

    def test_engine_validate_prunes_wide_parquet_columns(self, tmp_path):
        # Write a wide 50-column Parquet file
        data = {f"unused_{i}": [i, i + 1, i + 2] for i in range(48)}
        data["id"] = [1, 2, 3]
        data["amount"] = [10.0, 20.0, 30.0]
        pq_path = tmp_path / "wide.parquet"
        pq.write_table(pa.table(data), pq_path)

        c = make_contract(
            location=str(pq_path),
            schema_columns=[{"name": "id", "type": "integer"}, {"name": "amount", "type": "float"}],
            volume={"min_rows": 3},
        )
        seen_cols: list[list[str] | None] = []
        orig_read = ParquetReader.read_arrow

        # The engine reads Parquet as Arrow (issue #73).
        def spy_read(self, spec, *, columns=None, filters=None, dataset=None):
            seen_cols.append(columns)
            return orig_read(self, spec, columns=columns, filters=filters, dataset=dataset)

        with patch.object(ParquetReader, "read_arrow", spy_read):
            res = validate(c)

        assert res.overall_status == OverallStatus.COMPLIANT
        assert seen_cols == [["amount", "id"]]

    def test_pruning_still_reports_missing_declared_column(self, tmp_path):
        pq_path = tmp_path / "narrow.parquet"
        pq.write_table(pa.table({"id": [1, 2]}), pq_path)
        c = make_contract(
            location=str(pq_path),
            schema_columns=[{"name": "id", "type": "integer"}, {"name": "missing_col", "type": "string"}],
        )
        res = validate(c)
        assert res.overall_status == OverallStatus.BREACH
        missing = next(x for x in res.clause_results if x.clause_type == "schema.column_exists")
        assert missing.clause_target == "missing_col"
        assert missing.status == ClauseStatus.FAIL

    def test_parquet_metadata_row_count_and_filter_pushdown(self, tmp_path):
        pq_path = tmp_path / "filtered.parquet"
        pq.write_table(pa.table({"period": ["2024-01", "2024-01", "2024-02"], "v": [1, 2, 3]}), pq_path)
        spec = DatasetSpec(format="parquet", location=str(pq_path))
        reader = ParquetReader()

        assert reader.read_metadata_row_count(spec) == 3
        tbl = reader.read_arrow(spec, columns=["v"], filters=[("period", "=", "2024-02")])
        assert tbl.column_names == ["v"]
        assert tbl.to_pydict() == {"v": [3]}
        df = reader.read(spec, columns=["v"], filters=[("period", "=", "2024-01")])
        assert isinstance(df, pd.DataFrame) and len(df) == 2
