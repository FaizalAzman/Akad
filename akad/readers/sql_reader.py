from __future__ import annotations

import pandas as pd
from sqlalchemy import create_engine, text

from akad.models.contract import DatasetSpec
from akad.policy import SecurityPolicyError, current_policy, scrub
from akad.readers.base import DataReader, DataReadError
from akad.secrets import interpolate_env_vars


def _split_table_name(table_name: str) -> tuple[str | None, str]:
    if "." in table_name:
        schema, table = table_name.rsplit(".", 1)
        return schema, table
    return None, table_name


def _quote_qualified_table(preparer: object, table_name: str) -> str:
    quote = preparer.quote  # type: ignore[attr-defined]
    return ".".join(quote(part) for part in table_name.split("."))


def _resolve_connection(connection_string: str) -> tuple[str, list[str]]:
    """Interpolate ``${VAR}`` placeholders and apply the security policy.

    Returns the connection string and the strings to keep out of error
    messages: the raw and resolved connection strings and every substituted value.
    """
    policy = current_policy()
    try:
        resolved = interpolate_env_vars(connection_string, policy)
    except SecurityPolicyError:
        raise
    except ValueError as exc:
        raise DataReadError(str(exc)) from exc
    # Only what the contract wrote is checked: values of allowed variables are the operator's.
    policy.check_connection_url(resolved.value, resolved.from_operator)
    return resolved.value, [resolved.value, connection_string, *resolved.secrets]


class SQLReader(DataReader):
    def read(self, spec: DatasetSpec) -> pd.DataFrame:
        if spec.connection_string is None:
            raise DataReadError("SQL dataset spec is missing 'connection_string'")
        if spec.table_name is None:
            raise DataReadError("SQL dataset spec is missing 'table_name'")
        conn_str, secrets = _resolve_connection(spec.connection_string)
        engine = None
        try:
            engine = create_engine(conn_str)
            schema, table = _split_table_name(spec.table_name)
            with engine.connect() as conn:
                return pd.read_sql_table(table, conn, schema=schema)
        except Exception as exc:
            raise DataReadError(
                f"Cannot read SQL table '{spec.table_name}': {scrub(str(exc), secrets)}"
            ) from None
        finally:
            if engine is not None:
                engine.dispose()

    def get_last_modified(self, spec: DatasetSpec) -> float:
        if not spec.partition_column:
            raise NotImplementedError("SQL freshness requires partition_column in dataset spec")
        if spec.connection_string is None:
            raise DataReadError("SQL dataset spec is missing 'connection_string'")
        if spec.table_name is None:
            raise DataReadError("SQL dataset spec is missing 'table_name'")
        partition_column, table_name = spec.partition_column, spec.table_name

        conn_str, _ = _resolve_connection(spec.connection_string)
        engine = create_engine(conn_str)
        try:
            with engine.connect() as conn:
                # Column/table names can't be bound parameters in standard SQL, so we
                # quote them through the dialect's own identifier preparer instead —
                # this escapes special characters and reserved words the same way
                # SQLAlchemy's query builder would, rather than interpolating raw text.
                quoted_column = conn.dialect.identifier_preparer.quote(partition_column)
                quoted_table = _quote_qualified_table(conn.dialect.identifier_preparer, table_name)
                result = conn.execute(
                    text(f"SELECT MAX({quoted_column}) FROM {quoted_table}")  # noqa: S608
                )
                val = result.scalar()
                if val is None:
                    raise NotImplementedError("partition_column returned NULL — cannot determine freshness")
                # SQLite has no native datetime type — raw SQL returns a string there,
                # while Postgres/MySQL return a real datetime. pd.Timestamp handles both.
                return float(pd.Timestamp(val).timestamp())
        finally:
            engine.dispose()
