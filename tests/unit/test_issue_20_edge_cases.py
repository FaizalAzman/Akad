"""Regression tests for Issue #20: quality, volume, schema, and row-rule edge cases."""
from __future__ import annotations

from decimal import Decimal

import pandas as pd

from akad.engine import validate_dataframe
from akad.models.contract import DataContract
from akad.models.result import ClauseStatus, OverallStatus
from akad.validators.quality_validator import QualityValidator
from akad.validators.schema_validator import SchemaValidator
from tests.conftest import make_contract


def _contract_dict(**overrides) -> dict:
    return {
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "edge_test", "version": "1.0.0", "owner": {"team": "T", "email": "t@e.com"}},
        "dataset": {"format": "parquet", "location": "x.parquet"},
        **overrides,
    }


class TestTypedAllowedValues:
    def test_integer_allowed_values_pass_and_fail(self):
        c = make_contract(schema_columns=[
            {"name": "stage", "type": "integer", "allowed_values": [1, 2, 3]},
        ])
        r_ok = SchemaValidator().validate(pd.DataFrame({"stage": [1, 2, 3]}), c, None)
        assert all(x.status == ClauseStatus.PASS for x in r_ok)

        r_bad = SchemaValidator().validate(pd.DataFrame({"stage": [1, 4]}), c, None)
        av = next(x for x in r_bad if x.clause_type == "schema.allowed_values")
        assert av.status == ClauseStatus.FAIL
        assert av.observed == {"unexpected": [4], "count": 1}


class TestQualityEdgeCases:
    def test_min_max_on_all_null_column_is_skipped_not_fail(self):
        c = make_contract(quality=[{"column": "x", "min_value": 0, "max_value": 100}])
        res = QualityValidator().validate(pd.DataFrame({"x": [None, None]}), c, None)
        assert [r.status for r in res] == [ClauseStatus.SKIPPED, ClauseStatus.SKIPPED]

    def test_min_max_on_decimal_and_string_columns(self):
        c = make_contract(quality=[{"column": "x", "min_value": 0, "max_value": 100}])
        r_dec = QualityValidator().validate(
            pd.DataFrame({"x": pd.Series([Decimal("10.50"), None, Decimal("2.00")], dtype=object)}),
            c,
            None,
        )
        assert [r.status for r in r_dec] == [ClauseStatus.PASS, ClauseStatus.PASS]

        r_str = QualityValidator().validate(pd.DataFrame({"x": ["a", "b"]}), c, None)
        assert [r.status for r in r_str] == [ClauseStatus.ERROR, ClauseStatus.ERROR]

    def test_duplicate_check_ignores_nulls(self):
        c = make_contract(quality=[{"column": "k", "max_duplicate_percentage": 0.0}])
        res = QualityValidator().validate(pd.DataFrame({"k": ["a", None, None, None]}), c, None)
        assert res[0].status == ClauseStatus.PASS
        assert res[0].observed == {"percentage": 0.0, "count": 0, "total": 4}


class TestVolumeScopeWithPeriods:
    def test_full_scope_default_checks_whole_table_before_period_filter(self):
        df = pd.DataFrame({"period": ["2024-01", "2024-01", "2024-02", "2024-02"], "v": [1, 2, 3, 4]})
        c = DataContract.model_validate(_contract_dict(
            periods={"column": "period"},
            volume={"min_rows": 4},
        ))
        res = validate_dataframe(df, c, periods="2024-01..2024-01")
        assert res.overall_status == OverallStatus.COMPLIANT

    def test_filtered_scope_checks_period_filtered_rows(self):
        df = pd.DataFrame({"period": ["2024-01", "2024-01", "2024-02", "2024-02"], "v": [1, 2, 3, 4]})
        c = DataContract.model_validate(_contract_dict(
            periods={"column": "period"},
            volume={"min_rows": 4, "scope": "filtered"},
        ))
        res = validate_dataframe(df, c, periods="2024-01..2024-01")
        assert res.overall_status == OverallStatus.BREACH


class TestSpecialColumnNamesAndRowNumbers:
    def test_col_helper_supports_spaces_and_hyphens_in_row_and_business_rules(self):
        df = pd.DataFrame({"loan amount": [10, -5], "loan-id": ["A", "B"]})
        c = DataContract.model_validate(_contract_dict(
            business_rules=[{"name": "br_pos", "expression": "col('loan amount') > 0"}],
            row_rules=[{"name": "rr_pos", "expect": "col('loan amount') > 0"}],
        ))
        res = validate_dataframe(df, c)
        assert res.overall_status == OverallStatus.BREACH
        by_target = {r.clause_target: r for r in res.clause_results}
        assert by_target["br_pos"].status == ClauseStatus.FAIL
        assert by_target["rr_pos"].status == ClauseStatus.FAIL
        assert by_target["rr_pos"].violating_keys == [{"row": 2}]

    def test_case_only_column_collision_errors_cleanly(self):
        df = pd.DataFrame({"Amount": [10, 20], "amount": [-1, -2]})
        c = DataContract.model_validate(_contract_dict(
            row_rules=[{"name": "pos", "expect": "Amount > 0"}],
        ))
        res = validate_dataframe(df, c)
        assert res.overall_status == OverallStatus.ERROR
        assert "collision" in res.clause_results[0].message.lower()
