from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import TIMESTAMP, Date, DateTime, MetaData, Table, create_engine, inspect, select, text
from sqlalchemy.exc import NoSuchTableError

from akad.models.contract import DatasetSpec
from akad.policy import SecurityPolicyError, current_policy, scrub
from akad.readers.base import DataReader, DataReadError
from akad.readers.sql_filter import compile_where
from akad.rules.expr import ExpressionError
from akad.secrets import interpolate_env_vars


def _split_table_name(table_name: str) -> tuple[str | None, str]:
    if "." in table_name:
        schema, table = table_name.rsplit(".", 1)
        return schema, table
    return None, table_name


def _quote_qualified_table(preparer: object, table_name: str) -> str:
    quote = preparer.quote  # type: ignore[attr-defined]
    return ".".join(quote(part) for part in table_name.split("."))


def _keep_nullable_integers(df: pd.DataFrame) -> pd.DataFrame:
    """Undo ``dtype_backend="numpy_nullable"`` for every column except
    integers and booleans.

    The nullable read keeps an integer column with a NULL as ``Int64`` (the
    default read turns it into float64, rounding values above 2**53) and a
    boolean column with a NULL as ``boolean``. Floats and strings go back to
    the dtypes the default read gives them (float64 with NaN; ``str`` on
    pandas 3, object on pandas 2), as in the Parquet reader.
    """
    columns: dict[int, pd.Series] = {}
    for position in range(df.shape[1]):
        s = df.iloc[:, position]
        dtype = s.dtype
        if isinstance(dtype, (pd.Float32Dtype, pd.Float64Dtype)):
            columns[position] = pd.Series(s.to_numpy(dtype="float64", na_value=np.nan), index=s.index, name=s.name)
        elif isinstance(dtype, pd.StringDtype) and dtype.na_value is pd.NA:
            # A list lets pandas pick its default string dtype for this version.
            values = s.to_numpy(dtype=object, na_value=None).tolist()
            columns[position] = pd.Series(values, index=s.index, name=s.name, dtype=None)
    if not columns:
        return df
    out = df.copy()
    for position, series in columns.items():
        out.isetitem(position, series)
    return out


def _parse_dates(df: pd.DataFrame, table: Table) -> pd.DataFrame:
    """Read the date and timestamp columns of *table* as ``pd.read_sql_table``
    does (it converts them by their SQL type; a query result is not), so a
    filtered read gives the same dtypes as a whole-table read."""
    out = df
    for column in table.columns:
        name = str(column.name)
        if name not in out.columns or not isinstance(column.type, DateTime | Date):
            continue
        utc = isinstance(column.type, TIMESTAMP) and bool(column.type.timezone)
        values = out[name]
        if out is df:
            out = df.copy()
        if pd.api.types.is_float_dtype(values.dtype) or pd.api.types.is_integer_dtype(values.dtype):
            out[name] = pd.to_datetime(values, errors="coerce", unit="s", utc=utc)
        elif isinstance(values.dtype, pd.DatetimeTZDtype):
            out[name] = pd.to_datetime(values, utc=True)
        else:
            out[name] = pd.to_datetime(values, errors="coerce", utc=utc)
    return out


def _read_filtered(conn: Any, table_name: str, schema: str | None, where: str) -> pd.DataFrame:
    """The rows of the table where *where* holds (see :mod:`akad.readers.sql_filter`)."""
    table = Table(table_name, MetaData(), schema=schema, autoload_with=conn)
    try:
        condition = compile_where(where, table)
    except ExpressionError as exc:
        raise DataReadError(f"where: {exc}") from None
    df = pd.read_sql_query(select(table).where(condition), conn, dtype_backend="numpy_nullable")
    return _parse_dates(df, table)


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
        """Read the table into pandas. Integer and boolean columns become
        nullable dtypes (``Int64``, ``boolean``) as in the Parquet reader, so a
        NULL never turns an integer column into floats.

        With ``where`` on the spec, only the rows it selects are read: the
        filter is compiled to a parameterised ``WHERE`` clause over the
        reflected table (see :mod:`akad.readers.sql_filter`)."""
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
                if spec.where is None:
                    df = pd.read_sql_table(table, conn, schema=schema, dtype_backend="numpy_nullable")
                else:
                    df = _read_filtered(conn, table, schema, spec.where)
            return _keep_nullable_integers(df)
        except Exception as exc:
            raise DataReadError(
                f"Cannot read SQL table '{spec.table_name}': {scrub(str(exc), secrets)}"
            ) from None
        finally:
            if engine is not None:
                engine.dispose()

    def read_columns(self, spec: DatasetSpec) -> list[dict[str, Any]]:
        """The table's columns as SQLAlchemy's inspector reports them (dicts
        with ``name``, ``type`` and ``nullable``), in table order. Only the
        database catalog is queried, no rows. ``schema.table`` names are
        looked up in that schema. The security policy applies as for :meth:`read`."""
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
                columns: list[dict[str, Any]] = [dict(c) for c in inspect(conn).get_columns(table, schema=schema)]
            return columns
        except NoSuchTableError:
            raise DataReadError(f"SQL table '{spec.table_name}' does not exist") from None
        except Exception as exc:
            raise DataReadError(
                f"Cannot read the columns of SQL table '{spec.table_name}': {scrub(str(exc), secrets)}"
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
