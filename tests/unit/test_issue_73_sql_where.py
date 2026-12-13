"""Issue #73: the optional ``where`` filter of a SQL dataset."""
from __future__ import annotations

import re
from pathlib import Path

import pandas as pd
import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from akad.differ import diff_contracts
from akad.models.contract import DataContract, DatasetSpec
from akad.policy import SecurityPolicy, SecurityPolicyError, use_policy
from akad.readers.base import DataReadError
from akad.readers.sql_filter import check_where, compile_where
from akad.readers.sql_reader import SQLReader
from akad.rules.expr import ExpressionError


@pytest.fixture
def db(tmp_path: Path) -> str:
    url = f"sqlite:///{(tmp_path / 'book.db').as_posix()}"
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        conn.execute(sa.text(
            "CREATE TABLE book (id INTEGER, period TEXT, amount REAL, status TEXT, active BOOLEAN, "
            "opened DATE, updated DATETIME, \"odd name\" INTEGER)"
        ))
        conn.execute(sa.text(
            "INSERT INTO book VALUES "
            "(1, '2024-01', 10.5, 'A', 1, '2024-01-03', '2024-01-03 10:00:00', 7), "
            "(2, '2024-02', NULL, 'B', 0, '2024-02-03', '2024-02-03 11:00:00', 8), "
            "(3, '2024-02', -1.0, NULL, NULL, NULL, NULL, NULL), "
            "(4, '2024-03', 3.0, 'A', 1, '2024-03-03', '2024-03-03 12:00:00', 9)"
        ))
    engine.dispose()
    return url


def _spec(url: str, where: str | None) -> DatasetSpec:
    return DatasetSpec(format="sql", connection_string=url, table_name="book", where=where)


def test_where_selects_rows(db: str) -> None:
    df = SQLReader().read(_spec(db, "period >= '2024-02' and (isnull(amount) or amount > 0)"))
    assert df["id"].tolist() == [2, 4]
    assert SQLReader().read(_spec(db, "status in ('A', 'B') and not active"))["id"].tolist() == [2]
    assert SQLReader().read(_spec(db, "coalesce(amount, 0) * 2 <= 6 and col('odd name') != 8"))["id"].tolist() == [4]
    assert SQLReader().read(_spec(db, "notnull(status) and id - 1 > -1"))["id"].tolist() == [1, 2, 4]


def test_filtered_read_keeps_the_dtypes_of_a_whole_table_read(db: str) -> None:
    whole = SQLReader().read(_spec(db, None))
    everything = SQLReader().read(_spec(db, "isnull(id) or notnull(id)"))
    pd.testing.assert_frame_equal(whole, everything)
    some = SQLReader().read(_spec(db, "id != 3"))
    pd.testing.assert_frame_equal(some, whole[whole["id"] != 3].reset_index(drop=True))


def test_literals_are_bound_parameters(db: str) -> None:
    table = sa.Table("book", sa.MetaData(), autoload_with=sa.create_engine(db))
    clause = compile_where("status == \"A' OR '1'='1\" or amount > 1", table)
    compiled = clause.compile()
    assert "A' OR" not in str(compiled)
    assert "A' OR '1'='1" in compiled.params.values()
    assert SQLReader().read(_spec(db, "status == \"A' OR '1'='1\""))["id"].tolist() == []


def test_unknown_column_is_a_read_error(db: str) -> None:
    with pytest.raises(DataReadError, match="unknown column 'nope' in table 'book'"):
        SQLReader().read(_spec(db, "nope > 1"))


@pytest.mark.parametrize("text, message", [
    ("period_of(opened) == '2024-01-01'", "only these functions"),
    ("amount.__class__ == 1", "Attribute is not allowed"),
    ("amount > None", "None is not allowed"),
    ("amount in (1, other)", "literals only"),
    ("amount >", "cannot parse"),
    ("x[0] == 1", "Subscript is not allowed"),
])
def test_grammar_is_checked_when_the_contract_loads(text: str, message: str) -> None:
    with pytest.raises(ExpressionError, match=message):
        check_where(text)
    with pytest.raises(ValidationError, match="where:"):
        _spec("sqlite://", text)


def test_where_is_refused_for_other_formats() -> None:
    with pytest.raises(ValidationError, match="where is supported for format: sql only"):
        DatasetSpec(format="parquet", location="x.parquet", where="a > 1")


def test_where_keeps_the_security_policy(db: str, tmp_path: Path) -> None:
    policy = SecurityPolicy(allowed_locations=[str(tmp_path / "elsewhere")])
    with use_policy(policy), pytest.raises(SecurityPolicyError):
        SQLReader().read(_spec(db, "id > 1"))


def test_where_is_omitted_when_unset_and_a_change_is_breaking() -> None:
    raw = {
        "apiVersion": "datacontract/v1", "kind": "DataContract",
        "metadata": {"name": "c", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "sql", "connection_string": "sqlite://", "table_name": "book"},
    }
    old = DataContract.model_validate(raw)
    assert "where" not in old.model_dump(mode="json", by_alias=True)["dataset"]
    new = DataContract.model_validate({**raw, "dataset": {**raw["dataset"], "where": "id > 1"}})
    changes = [c for c in diff_contracts(old, new) if c.path == "dataset.where"]
    assert changes and changes[0].severity.value == "BREAKING"


def test_validate_reads_only_the_filtered_rows(db: str) -> None:
    from akad.engine import validate

    contract = DataContract.model_validate({
        "apiVersion": "datacontract/v1", "kind": "DataContract",
        "metadata": {"name": "c", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "sql", "connection_string": db, "table_name": "book", "where": "period == '2024-02'"},
        "quality": [{"column": "amount", "min_value": 0}],
    })
    result = validate(contract)
    assert result.row_count == 2
    assert next(r for r in result.clause_results if r.clause_type == "quality.min_value").status.value == "FAIL"


@pytest.mark.parametrize("text, message", [
    ("-status == 1", None),          # unary minus on a column compiles (the database decides)
    ("-'a' == status", "'-' applies to numbers only"),
    ("amount in (-'a',)", "'-' applies to numbers only"),
    ("amount == 1e999", "not finite"),
    ("amount in ()", "needs a list of literals"),
    ("amount // 2 == 1", "operator FloorDiv is not allowed"),
    ("amount is None", "comparison Is is not allowed"),
    ("~amount == 1", "operator Invert is not allowed"),
    ("isnull(amount, 1)", "isnull() takes 1 argument"),
    ("coalesce(amount)", "coalesce() takes at least 2 arguments"),
    ("col('a', 'b') == 1", "col() takes one string literal"),
    ("coalesce(a=1, b=2)", "keyword arguments are not allowed"),
    ("amount == b'x'", "unsupported literal"),
])
def test_where_grammar_errors(text: str, message: str | None) -> None:
    if message is None:
        check_where(text)
        return
    with pytest.raises(ExpressionError, match=re.escape(message)):
        check_where(text)
