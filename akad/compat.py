"""Producer schema compatibility: check a contract's ``schema`` section
against the schema the producer declares, without reading any rows.

:func:`check_compatibility` (``akad compat`` on the command line) reads the
producer's own schema: the Parquet footers and hive partition keys, the
Iceberg table schema, or the SQL table's columns from the database catalog.
It then checks every declared column the way ``akad validate``'s schema
checks would, using types instead of values:

- ``schema.column_exists``: the column is in the producer schema;
- ``schema.column_type``: the producer's type is one that ``akad validate``
  accepts for the declared type (see :data:`ACCEPTED_KINDS`), including
  ``timezone_aware``;
- ``schema.declared_nullable``: a column declared ``nullable: false`` is
  non-nullable in the producer schema too (a Parquet field without nulls
  allowed, an Iceberg ``required`` field, a SQL ``NOT NULL`` column);
- ``schema.no_extra_columns``: with ``enforce_no_extra_columns``, the
  producer has no undeclared column;
- ``schema.duplicate_columns``: a column name appears once;
- ``schema.file_schema``: the files of a Parquet directory agree with each
  other (see :mod:`akad.file_schemas`).

Each producer type is first given the Akad *kind* that ``akad validate``
sees after the reader has converted it to pandas. A SQL ``NUMERIC`` column,
for example, is read as floating point, so it matches ``type: float`` and not
``type: decimal``, exactly as in ``akad validate``. Allowed values cannot be
judged without data and are not checked.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pyarrow as pa

from akad.contract_loader import load_contract
from akad.models.contract import ColumnSpec, ColumnType, DataContract
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus, ValidationResult
from akad.policy import POLICY_REFUSAL, SecurityPolicy, SecurityPolicyError, safe_location, use_policy
from akad.run import Run

if TYPE_CHECKING:
    from akad.file_schemas import DatasetFiles

# ─── Kinds: what akad validate sees for a producer type ──────────────────────

STRING, INTEGER, FLOAT, BOOLEAN, DATE, TIMESTAMP, DECIMAL, ARRAY, STRUCT, OTHER = (
    "string", "integer", "float", "boolean", "date", "timestamp", "decimal", "array", "struct", "other",
)

ACCEPTED_KINDS: dict[ColumnType, frozenset[str]] = {
    ColumnType.STRING:    frozenset({STRING}),
    ColumnType.INTEGER:   frozenset({INTEGER}),
    ColumnType.LONG:      frozenset({INTEGER}),
    ColumnType.FLOAT:     frozenset({FLOAT}),
    ColumnType.BOOLEAN:   frozenset({BOOLEAN}),
    ColumnType.DATE:      frozenset({DATE, TIMESTAMP}),
    ColumnType.TIMESTAMP: frozenset({TIMESTAMP}),
    ColumnType.DECIMAL:   frozenset({DECIMAL}),
    ColumnType.ARRAY:     frozenset({ARRAY}),
    ColumnType.STRUCT:    frozenset({STRUCT}),
}
"""The producer kinds each contract type accepts, as the ``schema.column_type``
check of ``akad validate`` does: ``integer`` and ``long`` accept any integer
width, ``date`` accepts dates and timestamps, ``timestamp`` only timestamps
(and ``timezone_aware`` then decides between zoned and naive ones). Kind
``other`` (binary, time of day, durations, UUIDs, intervals) matches no type."""


@dataclass(frozen=True)
class ProducerColumn:
    """One column of the producer schema, as Akad reads it."""

    name:     str
    type:     str            # the producer's own type name, for messages
    kind:     str | None     # see ACCEPTED_KINDS; None: the producer declares no type
    tz:       bool | None    # timestamps: zoned (True) or naive (False)
    nullable: bool | None    # None: the producer schema does not record it
    note:     str = ""       # why nullable is None


# ─── Producer schemas ────────────────────────────────────────────────────────

# Arrow type predicates (pyarrow.types names) and the kind they give, in
# order. A map arrives in pandas as a list of (key, value) tuples, which the
# schema check reads as an array. Predicates this pyarrow lacks are skipped.
_ARROW_KINDS: tuple[tuple[str, str], ...] = (
    ("is_string", STRING), ("is_large_string", STRING), ("is_string_view", STRING),
    ("is_integer", INTEGER),
    ("is_floating", FLOAT),
    ("is_boolean", BOOLEAN),
    ("is_date", DATE),
    ("is_timestamp", TIMESTAMP),
    ("is_decimal", DECIMAL),
    ("is_list", ARRAY), ("is_large_list", ARRAY), ("is_fixed_size_list", ARRAY), ("is_map", ARRAY),
    ("is_list_view", ARRAY), ("is_large_list_view", ARRAY),
    ("is_struct", STRUCT),
)


def arrow_kind(type_: pa.DataType) -> tuple[str | None, bool | None]:
    """The kind of an Arrow type (Parquet, and Arrow input) and, for a
    timestamp, whether it carries a time zone."""
    if isinstance(type_, pa.ExtensionType):
        type_ = type_.storage_type
    if pa.types.is_dictionary(type_):
        type_ = type_.value_type
    if pa.types.is_null(type_):
        return None, None
    for predicate, kind in _ARROW_KINDS:
        check = getattr(pa.types, predicate, None)
        if check is not None and check(type_):
            return kind, (type_.tz is not None) if kind == TIMESTAMP else None
    return OTHER, None


def _parquet_files(contract: DataContract) -> DatasetFiles:
    """The dataset's schema and, unless ``on_schema_drift: ignore``, every file's."""
    from akad.file_schemas import DatasetFiles
    from akad.readers.parquet_reader import ParquetReader

    reader, spec = ParquetReader(), contract.dataset
    if spec.on_schema_drift == "ignore":
        return DatasetFiles(*reader.read_schema(spec), [])
    dataset = reader.open_dataset(spec)
    files = reader.read_file_schemas(spec, dataset)
    in_files = set(files[0][1].names if files else dataset.schema.names)
    return DatasetFiles(dataset.schema, frozenset(set(dataset.schema.names) - in_files), files)


def _parquet_columns(contract: DataContract, data: DatasetFiles | None = None) -> list[ProducerColumn]:
    data = data or _parquet_files(contract)
    schema, partitions = data.schema, data.partitions
    # One file that allows NULLs is enough for the dataset to hold them.
    nullable = {f.name for _, file in data.files for f in file if f.nullable}
    out: list[ProducerColumn] = []
    for field in schema:
        kind, tz = arrow_kind(field.type)
        if field.name in partitions:
            out.append(ProducerColumn(
                field.name, str(field.type), kind, tz, None,
                "it is a hive partition key, whose nullability no file records",
            ))
        else:
            out.append(ProducerColumn(
                field.name, str(field.type), kind, tz, field.nullable or field.name in nullable,
            ))
    return out


# Iceberg types by class name, so pyiceberg is imported only when used.
_ICEBERG_KINDS: dict[str, tuple[str, bool | None]] = {
    "BooleanType":         (BOOLEAN, None),
    "IntegerType":         (INTEGER, None),
    "LongType":            (INTEGER, None),
    "FloatType":           (FLOAT, None),
    "DoubleType":          (FLOAT, None),
    "DecimalType":         (DECIMAL, None),
    "DateType":            (DATE, None),
    "TimestampType":       (TIMESTAMP, False),
    "TimestampNanoType":   (TIMESTAMP, False),
    "TimestamptzType":     (TIMESTAMP, True),
    "TimestamptzNanoType": (TIMESTAMP, True),
    "StringType":          (STRING, None),
    "ListType":            (ARRAY, None),
    "MapType":             (ARRAY, None),   # read as a list of (key, value) pairs, as in Parquet
    "StructType":          (STRUCT, None),
}


def _iceberg_columns(contract: DataContract) -> list[ProducerColumn]:
    from akad.readers.iceberg_reader import IcebergReader

    schema = IcebergReader().read_schema(contract.dataset)
    out: list[ProducerColumn] = []
    for field in schema.fields:
        kind, tz = _ICEBERG_KINDS.get(type(field.field_type).__name__, (OTHER, None))
        out.append(ProducerColumn(field.name, str(field.field_type), kind, tz, not field.required))
    return out


def sql_kind(type_: Any) -> tuple[str | None, bool | None]:
    """The kind of a SQLAlchemy column type, as the SQL reader delivers it to
    the schema check: ``NUMERIC``/``DECIMAL`` columns are read as floats and
    ``DATE`` columns as timestamps (pandas' ``read_sql`` converts them)."""
    from sqlalchemy import types as sa

    if isinstance(type_, sa.DateTime):
        return TIMESTAMP, bool(getattr(type_, "timezone", False))
    # In order: the first class *type_* is an instance of decides.
    kinds: tuple[tuple[type, str | None], ...] = (
        (sa.NullType, None),
        (sa.Boolean, BOOLEAN),
        (sa.Integer, INTEGER),
        (sa.Float, FLOAT),        # FLOAT, REAL, DOUBLE (not a Numeric subclass in SQLAlchemy 2.1)
        (sa.Numeric, FLOAT),      # NUMERIC, DECIMAL
        (sa.Date, TIMESTAMP),     # naive
        (sa.ARRAY, ARRAY),
        (sa.JSON, None),          # a JSON column can hold any value: no type to check
        (sa.Uuid, OTHER),         # read as uuid.UUID objects, which are not strings
        (sa.String, STRING),      # VARCHAR, TEXT, CHAR, Enum
    )
    for cls, kind in kinds:
        if isinstance(type_, cls):
            return kind, (False if kind == TIMESTAMP else None)
    return OTHER, None


def _sql_type_name(type_: Any) -> str:
    try:
        return str(type_)
    except Exception:   # some dialect types cannot render without a dialect
        return type(type_).__name__


def _sql_columns(contract: DataContract) -> list[ProducerColumn]:
    from akad.readers.sql_reader import SQLReader

    out: list[ProducerColumn] = []
    for column in SQLReader().read_columns(contract.dataset):
        kind, tz = sql_kind(column["type"])
        nullable = column.get("nullable")
        out.append(ProducerColumn(
            str(column["name"]), _sql_type_name(column["type"]), kind, tz,
            None if nullable is None else bool(nullable),
            "" if nullable is not None else "the database does not report it",
        ))
    return out


_SCHEMA_READERS = {"parquet": _parquet_columns, "iceberg": _iceberg_columns, "sql": _sql_columns}


def producer_schema(contract: DataContract) -> list[ProducerColumn]:
    """The columns of the contract's primary dataset, from the producer's
    schema only (no rows are read). Runs under the security policy in effect.

    Raises :class:`~akad.readers.base.DataReadError` (or its subclass
    :class:`~akad.policy.SecurityPolicyError`) when the schema cannot be read,
    and :class:`ValueError` for a format without a schema reader."""
    fmt = contract.dataset.format.strip().lower()
    reader = _SCHEMA_READERS.get(fmt)
    if reader is None:
        raise ValueError(
            f"akad compat reads the schema of parquet, iceberg and sql datasets; "
            f"dataset.format {contract.dataset.format!r} is not supported"
        )
    return reader(contract)


# ─── The checks ──────────────────────────────────────────────────────────────

def _expected_type(col: ColumnSpec) -> tuple[dict[str, Any], str]:
    expected: dict[str, Any] = {"type": col.type.value}
    label = col.type.value
    if col.type == ColumnType.TIMESTAMP and col.timezone_aware is not None:
        expected["timezone_aware"] = col.timezone_aware
        label += " (timezone-aware)" if col.timezone_aware else " (timezone-naive)"
    return expected, label


def _type_matches(col: ColumnSpec, producer: ProducerColumn) -> bool:
    if producer.kind not in ACCEPTED_KINDS[col.type]:
        return False
    if col.type == ColumnType.TIMESTAMP and col.timezone_aware is not None:
        return producer.tz is col.timezone_aware
    return True


def _producer_label(producer: ProducerColumn) -> str:
    if producer.kind is None or producer.kind == OTHER:
        return producer.type
    reads_as = producer.kind
    if producer.kind == TIMESTAMP:
        reads_as += " (timezone-aware)" if producer.tz else " (timezone-naive)"
    return f"{producer.type} (read as {reads_as})"


def _column_type_clause(col: ColumnSpec, producer: ProducerColumn) -> ClauseResult:
    expected, label = _expected_type(col)
    if producer.kind is None:
        return ClauseResult(
            clause_type="schema.column_type", clause_target=col.name, status=ClauseStatus.SKIPPED,
            expected=expected,
            observed={"reason": f"the producer schema declares no type for this column ({producer.type})"},
            message=f'Column "{col.name}": the producer schema declares no type ({producer.type}), '
                    "so the type is checked only by akad validate",
        )
    return ClauseResult.check(
        "schema.column_type", col.name, _type_matches(col, producer),
        expected=expected, observed={"dtype": producer.type, "reads_as": producer.kind},
        fail_message=(
            f'Column "{col.name}" type mismatch: expected {label}, '
            f"the producer declares {_producer_label(producer)}"
        ),
    )


def _nullable_clause(producer: ProducerColumn, skip: bool) -> ClauseResult:
    name = producer.name
    if skip or producer.nullable is None:
        reason = "nullability check turned off (--skip-nullability)" if skip else (
            f"the producer schema does not record whether this column allows NULLs: {producer.note}"
        )
        return ClauseResult(
            clause_type="schema.declared_nullable", clause_target=name, status=ClauseStatus.SKIPPED,
            expected={"nullable": False}, observed={"reason": reason},
            message=f'Column "{name}": {reason}; akad validate still counts its NULLs',
        )
    return ClauseResult.check(
        "schema.declared_nullable", name, not producer.nullable,
        expected={"nullable": False}, observed={"nullable": producer.nullable},
        fail_message=(
            f'Column "{name}" is declared nullable: false in the contract, but the producer schema allows '
            "NULLs in it. Make it non-nullable at the producer (a non-nullable Parquet field, an Iceberg "
            "required field, a SQL NOT NULL column), or pass --skip-nullability to leave this to akad validate"
        ),
    )


def _duplicates(columns: list[ProducerColumn]) -> tuple[dict[str, ProducerColumn], list[ClauseResult]]:
    """The first column of each name, and a FAIL per repeated name."""
    first: dict[str, ProducerColumn] = {}
    counts: dict[str, int] = {}
    for column in columns:
        first.setdefault(column.name, column)
        counts[column.name] = counts.get(column.name, 0) + 1
    clauses = [
        ClauseResult(
            clause_type="schema.duplicate_columns", clause_target=name, status=ClauseStatus.FAIL,
            expected={"count": 1}, observed={"count": count},
            message=f'Column name "{name}" appears {count} times in the producer schema; the checks used '
                    "the first of them. Rename or drop the others.",
        )
        for name, count in counts.items() if count > 1
    ]
    return first, clauses


def compare_schema(
    contract: DataContract, columns: list[ProducerColumn], *, skip_nullability: bool = False,
) -> list[ClauseResult]:
    """The compatibility clauses of the contract's ``schema`` section against
    the producer *columns* (see the module docstring)."""
    if contract.schema_ is None:
        return []
    by_name, results = _duplicates(columns)
    for col in contract.schema_.columns:
        producer = by_name.get(col.name)
        if producer is None:
            results.append(ClauseResult(
                clause_type="schema.column_exists", clause_target=col.name, status=ClauseStatus.FAIL,
                expected={"present": True}, observed={"present": False},
                message=f'Column "{col.name}" is declared in the contract but missing from the producer schema',
            ))
            continue
        results.append(_column_type_clause(col, producer))
        if not col.nullable:
            results.append(_nullable_clause(producer, skip_nullability))
    if contract.schema_.enforce_no_extra_columns:
        declared = {c.name for c in contract.schema_.columns}
        extra = sorted(set(by_name) - declared)
        results.append(ClauseResult.check(
            "schema.no_extra_columns", None, not extra,
            expected={"extra_columns": []}, observed={"extra_columns": extra},
            fail_message=f"Unexpected columns in the producer schema: {extra}",
        ))
    return results


def check_compatibility(
    contract: DataContract | str | Path,
    *,
    policy: SecurityPolicy | None = None,
    skip_nullability: bool = False,
    strict: bool = True,
) -> ValidationResult:
    """Check the contract's ``schema`` section against the producer's schema,
    without reading rows: a fast CI gate for producers.

    *contract* is a :class:`~akad.models.contract.DataContract` or the path of
    a contract file (loaded with *strict*, raising
    :class:`~akad.errors.ContractLoadError` if it cannot be loaded).
    *policy* is the operator's :class:`~akad.policy.SecurityPolicy`; by
    default it is read from ``AKAD_*`` environment variables, as for
    :func:`akad.validate`. *skip_nullability* reports the
    ``schema.declared_nullable`` clauses as SKIPPED instead of checking them,
    for producers whose writer marks every column nullable (pandas does).

    Returns a :class:`~akad.models.result.ValidationResult` (``row_count`` is
    None: no rows are read): ``COMPLIANT`` when the producer schema satisfies
    the contract, ``BREACH`` when a clause fails, ``ERROR`` when the schema
    cannot be read, the format has no schema reader, or the contract has no
    ``schema`` section. Never raises for those.
    """
    from akad.file_schemas import drift_clauses

    if not isinstance(contract, DataContract):
        contract = load_contract(contract, strict=strict)
    run = Run.start(contract.metadata.name)
    location = safe_location(str(contract.dataset.location or contract.dataset.table_name or ""))
    result = ValidationResult(
        contract_name=contract.metadata.name,
        contract_version=contract.metadata.version,
        dataset_location=location,
        validated_at=run.started_at,
        overall_status=OverallStatus.COMPLIANT,
        run_id=run.run_id,
    )
    if contract.schema_ is None:
        result.overall_status = OverallStatus.ERROR
        result.error_message = (
            "The contract has no schema section; akad compat checks only the schema. Add a schema "
            "section, or use akad validate for the other checks"
        )
    else:
        try:
            with use_policy(policy if policy is not None else SecurityPolicy.from_env()):
                if contract.dataset.format.strip().lower() == "parquet":
                    files = _parquet_files(contract)
                    columns = _parquet_columns(contract, files)
                    drift = drift_clauses(files, contract.dataset, (), contract.schema_)
                else:
                    columns, drift = producer_schema(contract), []
        except SecurityPolicyError as exc:
            result.overall_status = OverallStatus.ERROR
            result.error_message = f"{POLICY_REFUSAL}: {exc}"
        except Exception as exc:
            result.overall_status = OverallStatus.ERROR
            result.error_message = f"Failed to read the producer schema: {exc}"
        else:
            result.clause_results = [
                *drift, *compare_schema(contract, columns, skip_nullability=skip_nullability),
            ]
            if any(c.status == ClauseStatus.FAIL for c in result.clause_results):
                result.overall_status = OverallStatus.BREACH
    result.duration_ms = run.elapsed_ms()
    return result
