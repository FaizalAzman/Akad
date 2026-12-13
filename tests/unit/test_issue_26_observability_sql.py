"""Regression tests for Issue #26: observability (logs, run_id) & SQLReader fixes.

The in-process metrics counters this file also checked were removed in #52
(akad.metrics had been orphaned since the registry removal in 3.0.0).
"""
from __future__ import annotations

import logging
from unittest.mock import patch

from sqlalchemy import create_engine, text

from akad import DataContractValidator
from akad.models.contract import DatasetSpec
from akad.readers.sql_reader import SQLReader
from tests.conftest import make_contract


class TestSQLReaderEngineDisposalAndSchemas:
    def test_disposes_engine_and_reads_schema_qualified_table(self, tmp_path):
        db_path = tmp_path / "schema_test.db"
        conn_str = f"sqlite:///{db_path}"
        eng = create_engine(conn_str)
        with eng.begin() as conn:
            conn.execute(text("CREATE TABLE sales (id INTEGER, updated_at TEXT)"))
            conn.execute(text("INSERT INTO sales VALUES (1, '2026-06-01T00:00:00Z')"))
        eng.dispose()

        disposed = {"count": 0}
        real_create = create_engine

        def tracking_create(*args, **kwargs):
            e = real_create(*args, **kwargs)
            orig_dispose = e.dispose

            def tracked_dispose():
                disposed["count"] += 1
                orig_dispose()

            e.dispose = tracked_dispose
            return e

        spec = DatasetSpec(
            format="sql",
            table_name="main.sales",
            connection_string=conn_str,
            partition_column="updated_at",
        )
        with patch("akad.readers.sql_reader.create_engine", side_effect=tracking_create):
            df = SQLReader().read(spec)
            ts = SQLReader().get_last_modified(spec)

        assert list(df["id"]) == [1]
        assert ts > 0
        assert disposed["count"] == 2


class TestObservabilityLoggingRunId:
    def test_sdk_attaches_run_id_duration_and_logs(self, tmp_parquet, caplog):
        c = make_contract(location=str(tmp_parquet), volume={"min_rows": 1})
        v = DataContractValidator(contract=c)
        with caplog.at_level(logging.INFO):
            res = v.validate()

        assert res.run_id is not None and len(res.run_id) == 32
        assert res.duration_ms is not None and res.duration_ms >= 0.0
        assert "run_id=" in caplog.text
