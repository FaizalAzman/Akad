"""SQLReader against a real PostgreSQL server.

The other SQL tests use SQLite. These run where a PostgreSQL server is
available: set ``AKAD_TEST_POSTGRES_URL`` to a SQLAlchemy URL with a driver,
for example ``postgresql+psycopg://akad:akad@localhost:5432/akad``, and
install the driver (``uv sync --group integration``). The CI ``postgres`` job
does both; elsewhere the tests skip.

The tests create their own schema (dropped afterwards), so the database may
be shared.
"""
from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest

from akad.engine import validate
from akad.models.contract import DataContract, DatasetSpec
from akad.models.result import ClauseStatus, OverallStatus
from akad.policy import SecurityPolicy, SecurityPolicyError, use_policy
from akad.readers.sql_reader import SQLReader

URL = os.environ.get("AKAD_TEST_POSTGRES_URL")

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not URL, reason="set AKAD_TEST_POSTGRES_URL to run the PostgreSQL tests"),
]

BIG = 2**53 + 1           # no float64 holds it exactly
LARGEST = 2**63 - 1       # the largest BIGINT
URL_VAR = "AKAD_TEST_PG_DSN"   # the variable a contract interpolates


@pytest.fixture(scope="module")
def schema() -> Iterator[str]:
    from sqlalchemy import create_engine, text

    assert URL is not None
    name = f"akad_{uuid.uuid4().hex[:8]}"
    engine = create_engine(URL)
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{name}"'))
        conn.execute(text(f'''
            CREATE TABLE "{name}".loans (
                loan_id     BIGINT PRIMARY KEY,
                big_amount  BIGINT,
                small_count INTEGER,
                active      BOOLEAN,
                rate        DOUBLE PRECISION,
                status      TEXT,
                updated_at  TIMESTAMPTZ NOT NULL
            )'''))
        rows = '''
                (1, :big, 3, TRUE, 0.05, 'active', '2024-06-30 12:00:00+00'),
                (2, NULL, NULL, NULL, NULL, NULL, '2024-06-30 13:00:00+00'),
                (3, :largest, -7, FALSE, 1.5, 'closed', '2024-07-01 09:30:00+00')'''
        insert = f'INSERT INTO "{name}".loans VALUES {rows}'  # noqa: S608 - a schema name the test generated
        conn.execute(text(insert), {"big": BIG, "largest": LARGEST})
        # a table name that needs quoting (upper case and a space)
        conn.execute(text(f'CREATE TABLE "{name}"."Mixed Case" (id BIGINT, label TEXT)'))
        conn.execute(text(f'''INSERT INTO "{name}"."Mixed Case" VALUES (10, 'a'), (11, NULL)'''))  # noqa: S608 - a schema name the test generated
    try:
        yield name
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
        engine.dispose()


@pytest.fixture
def operator_env(monkeypatch: pytest.MonkeyPatch) -> SecurityPolicy:
    """The operator keeps the connection string in an environment variable
    and allows contracts to interpolate that one variable (#41)."""
    assert URL is not None
    monkeypatch.setenv(URL_VAR, URL)
    return SecurityPolicy(allowed_env_vars=(URL_VAR,))


def _spec(schema: str, table: str = "loans", **kwargs: str) -> DatasetSpec:
    return DatasetSpec(
        format="sql",
        connection_string=kwargs.pop("connection_string", f"${{{URL_VAR}}}"),
        table_name=f"{schema}.{table}",
        **kwargs,
    )


def test_nullable_bigints_above_2_53_stay_exact(schema: str, operator_env: SecurityPolicy) -> None:
    with use_policy(operator_env):
        df = SQLReader().read(_spec(schema)).sort_values("loan_id").reset_index(drop=True)
    assert str(df["big_amount"].dtype) == "Int64"
    assert df["big_amount"].tolist()[0] == BIG
    assert df["big_amount"].isna().tolist() == [False, True, False]
    assert df["big_amount"].tolist()[2] == LARGEST
    assert str(df["small_count"].dtype) in ("Int32", "Int64")
    assert str(df["active"].dtype) == "boolean"
    assert df["active"].isna().tolist() == [False, True, False]
    assert df["rate"].dtype == "float64"


def test_schema_qualified_and_quoted_table_names(schema: str, operator_env: SecurityPolicy) -> None:
    with use_policy(operator_env):
        df = SQLReader().read(_spec(schema, "Mixed Case"))
    assert sorted(df["id"].tolist()) == [10, 11]


def test_freshness_reads_the_partition_column(schema: str, operator_env: SecurityPolicy) -> None:
    with use_policy(operator_env):
        ts = SQLReader().get_last_modified(_spec(schema, partition_column="updated_at"))
    assert ts == datetime(2024, 7, 1, 9, 30, tzinfo=UTC).timestamp()


def test_default_policy_refuses_the_environment_variable(schema: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert URL is not None
    monkeypatch.setenv(URL_VAR, URL)
    with use_policy(SecurityPolicy()), pytest.raises(SecurityPolicyError, match=URL_VAR):
        SQLReader().read(_spec(schema))


def test_only_allowed_variables_are_interpolated(schema: str, operator_env: SecurityPolicy,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AKAD_TEST_OTHER", "x")
    spec = _spec(schema, connection_string=f"${{{URL_VAR}}}${{AKAD_TEST_OTHER}}")
    with use_policy(operator_env), pytest.raises(SecurityPolicyError, match="AKAD_TEST_OTHER"):
        SQLReader().read(spec)


def test_query_parameters_written_by_the_contract_are_refused(schema: str, operator_env: SecurityPolicy) -> None:
    separator = "&" if "?" in (URL or "") else "?"
    spec = _spec(schema, connection_string=f"${{{URL_VAR}}}{separator}application_name=contract")
    with use_policy(operator_env), pytest.raises(SecurityPolicyError, match="application_name"):
        SQLReader().read(spec)
    allowed = SecurityPolicy(allowed_env_vars=(URL_VAR,), allowed_connection_query_params=("application_name",))
    with use_policy(allowed):
        assert len(SQLReader().read(spec)) == 3


def test_query_parameters_from_the_operator_variable_pass(schema: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert URL is not None
    separator = "&" if "?" in URL else "?"
    monkeypatch.setenv(URL_VAR, f"{URL}{separator}application_name=operator")
    with use_policy(SecurityPolicy(allowed_env_vars=(URL_VAR,))):
        assert len(SQLReader().read(_spec(schema))) == 3


def test_error_messages_do_not_leak_the_connection_string(operator_env: SecurityPolicy) -> None:
    from akad.readers.base import DataReadError

    spec = DatasetSpec(format="sql", connection_string=f"${{{URL_VAR}}}", table_name="no_such_schema.no_table")
    with use_policy(operator_env), pytest.raises(DataReadError) as caught:
        SQLReader().read(spec)
    assert URL not in str(caught.value)


def test_validate_end_to_end(schema: str, operator_env: SecurityPolicy) -> None:
    contract = DataContract.model_validate({
        "apiVersion": "datacontract/v1",
        "kind": "DataContract",
        "metadata": {"name": "loans", "version": "1.0.0", "owner": {"team": "t", "email": "t@example.com"}},
        "dataset": {"format": "sql", "connection_string": f"${{{URL_VAR}}}", "table_name": f"{schema}.loans"},
        "schema": {"columns": [
            {"name": "loan_id", "type": "integer", "nullable": False},
            {"name": "big_amount", "type": "integer", "nullable": True},
            {"name": "status", "type": "string", "nullable": True, "allowed_values": ["active", "closed"]},
        ]},
        "quality": [{"column": "loan_id", "max_duplicate_percentage": 0.0}],
        "business_rules": [{"name": "big", "expression": f"isnull(big_amount) or big_amount >= {BIG}"}],
        "row_rules": [{"name": "exact", "expect": f"isnull(big_amount) or big_amount != {BIG - 1}"}],
    })
    result = validate(contract, policy=operator_env)
    assert result.overall_status is OverallStatus.COMPLIANT, [
        (c.clause_type, c.clause_target, c.message) for c in result.clause_results if c.status is not ClauseStatus.PASS
    ]
    assert result.row_count == 3


def test_pandas_reads_the_same_values(schema: str) -> None:
    """A sanity check of the fixture: the server stores the exact values."""
    from sqlalchemy import create_engine, text

    assert URL is not None
    engine = create_engine(URL)
    try:
        with engine.connect() as conn:
            value = conn.execute(text(f'SELECT big_amount FROM "{schema}".loans WHERE loan_id = 1')).scalar()  # noqa: S608 - a schema name the test generated
    finally:
        engine.dispose()
    assert value == BIG
