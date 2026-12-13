"""Issue #110: ``in`` / ``not in`` in business rules treat -0.0 as 0.0.

pyarrow's ``is_in`` (used by pandas for Arrow-backed columns) tells -0.0
from 0.0, while Python, numpy and DuckDB compare by IEEE equality. A
membership test whose left side is negative zero must give the same answer
for every kind of input and in both rule engines.
"""
from __future__ import annotations

from typing import Any

import pandas as pd
import pyarrow as pa
import pytest

from akad.engine import validate_dataframe
from tests.unit.test_issue_73_read_pushdown import _contract

pytest.importorskip("duckdb")

VALUES = [0.0, -0.0, None, 4.0]
IDS = [1, 2, 3, 4]


def _frames() -> dict[str, Any]:
    return {
        "numpy": pd.DataFrame({"id": IDS, "x": pd.array(VALUES, dtype="float64")}),
        "nullable": pd.DataFrame({"id": IDS, "x": pd.array(VALUES, dtype="Float64")}),
        "arrow-backed": pd.DataFrame({"id": IDS, "x": pd.array(VALUES, dtype=pd.ArrowDtype(pa.float64()))}),
        "arrow": pa.table({"id": IDS, "x": pa.array(VALUES, pa.float64())}),
    }


def _violations(data: Any, expression: str) -> tuple[int, int]:
    contract = _contract({
        "schema": {"columns": [{"name": "id", "type": "integer"}, {"name": "x", "type": "float"}]},
        "business_rules": [{"name": "B", "expression": expression}],
        "row_rules": [{"name": "R", "expect": expression, "key": ["id"]}],
    })
    result = validate_dataframe(data, contract)
    by_type = {r.clause_type: r for r in result.clause_results}
    business = by_type["business_rule"].observed["violating_rows"]
    row = by_type["row_rule"].observed["violating_keys"]
    return business, row


@pytest.mark.parametrize("kind", list(_frames()))
@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        # rows: 0.0 * -0.25 = -0.0, -0.0 * -0.25 = 0.0, NULL, 4.0 * -0.25 = -1.0
        ("x * -0.25 in (0,)", 2),          # NULL and -1.0 fail
        ("x * -0.25 not in (0,)", 3),      # both zeros and NULL fail
        ("x in (-0.0,)", 2),               # a literal -0.0 matches both zeros
        ("x not in (-0.0, 1.5)", 3),
    ],
)
def test_negative_zero_is_zero_in_membership(kind: str, expression: str, expected: int) -> None:
    business, _ = _violations(_frames()[kind], expression)
    assert business == expected


@pytest.mark.parametrize("kind", list(_frames()))
def test_business_rule_matches_duckdb_row_rule(kind: str) -> None:
    for expression in ("x * -0.25 in (0,)", "x * -0.25 not in (0,)", "x in (-0.0,)"):
        business, row = _violations(_frames()[kind], expression)
        assert business == row, expression
