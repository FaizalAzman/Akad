"""Schema drift between the files of one Parquet dataset.

pyarrow gives a directory the schema of its first file. In every other file a
column of that schema which is missing reads as NULL, a column the schema
lacks is dropped, and a column of another type is cast. The checks on the
data cannot see any of that, so :func:`drift_clauses` compares the footers.

A type differs when Akad reads it as another *kind* (see
:func:`akad.compat.arrow_kind`): ``int32`` and ``int64`` are the same, and so
is an all-null column of no type. Fields inside a struct or list are not compared.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

import pyarrow as pa

from akad.compat import ACCEPTED_KINDS, arrow_kind
from akad.models.contract import ColumnSpec, ColumnType, DatasetSpec, SchemaSpec
from akad.models.result import ClauseResult, ClauseStatus, apply_on_fail

CLAUSE_TYPE = "schema.file_schema"
MAX_FILES = 5
"""The most file names one clause lists."""


@dataclass(frozen=True)
class DatasetFiles:
    """The schema a dataset is read with, and the footer schema of its files."""

    schema:     pa.Schema
    partitions: frozenset[str]                # hive keys: in the paths, not in the files
    files:      list[tuple[str, pa.Schema]]   # (path below the dataset's location, schema)


def _type_of(schema: pa.Schema, column: str) -> pa.DataType:
    return schema.field(schema.names.index(column)).type   # the first, if the name repeats


def _same_type(expected: pa.DataType, found: pa.DataType, declared: ColumnSpec | None) -> bool:
    kinds = arrow_kind(expected), arrow_kind(found)
    if kinds[0] == kinds[1] or None in (kinds[0][0], kinds[1][0]):
        return True
    # `type: date` accepts dates and timestamps, whichever a file holds.
    return declared is not None and declared.type == ColumnType.DATE and all(
        kind in ACCEPTED_KINDS[ColumnType.DATE] for kind, _ in kinds
    )


def _clause(target: str | None, problem: str, message: str, differing: list[str], checked: int) -> ClauseResult:
    more = f" and {len(differing) - MAX_FILES} more" if len(differing) > MAX_FILES else ""
    return ClauseResult(
        clause_type=CLAUSE_TYPE, clause_target=target, status=ClauseStatus.FAIL,
        expected={"files_differing": 0},
        observed={
            "files_differing": len(differing), "files_checked": checked, "problem": problem,
            "files": differing[:MAX_FILES],
        },
        message=f"{message} in {len(differing)} of {checked} files: {', '.join(differing[:MAX_FILES])}{more}",
    )


def _column_clauses(data: DatasetFiles, column: str, declared: ColumnSpec | None, target: str) -> list[ClauseResult]:
    expected = _type_of(data.schema, column)
    missing = [name for name, schema in data.files if column not in schema.names]
    others = {
        name: found for name, schema in data.files
        if column in schema.names and not _same_type(expected, found := _type_of(schema, column), declared)
    }
    out = []
    if missing:
        out.append(_clause(
            target, "missing", f'Column "{target}" is missing (its rows read as NULL)', missing, len(data.files),
        ))
    if others:
        types = ", ".join(sorted({str(t) for t in others.values()}))
        out.append(_clause(
            target, "type", f'Column "{target}" is read as {expected}, the type in the first file, but is {types}',
            list(others), len(data.files),
        ))
    return out


def drift_clauses(
    data: DatasetFiles,
    spec: DatasetSpec,
    used: Iterable[str],
    schema: SchemaSpec | None = None,
    alias: str | None = None,
) -> list[ClauseResult]:
    """One failed clause per column and problem, none for consistent files.

    Checked are the columns *schema* declares and the *used* ones (names the
    run reads; ones the dataset lacks are ignored) and, with
    ``enforce_no_extra_columns``, undeclared columns that only some files
    have. *alias* names a further dataset. ``dataset.on_schema_drift`` and
    the ``on_fail`` of the column or schema can make a failure a warning.
    """
    if spec.on_schema_drift == "ignore" or not data.files:
        return []
    declared = {c.name: c for c in schema.columns} if schema else {}
    folded = {name.casefold() for name in used}   # SQL rules ignore case
    columns = [
        n for n in dict.fromkeys(data.schema.names)
        if n not in data.partitions and (n in declared or n.casefold() in folded)
    ]
    out: list[ClauseResult] = []
    for name in columns:
        column = declared.get(name)
        clauses = _column_clauses(data, name, column, f"{alias}.{name}" if alias else name)
        out += apply_on_fail(clauses, schema.column_on_fail(column) if schema and column else None)
    if schema is not None and schema.enforce_no_extra_columns:
        known = {*declared, *data.schema.names}   # schema.no_extra_columns reports the first file's
        extra = {name: found for name, s in data.files if (found := sorted(set(s.names) - known))}
        if extra:
            names = sorted({n for found in extra.values() for n in found})
            out += apply_on_fail(
                [_clause(None, "extra", f"Undeclared column(s) {names}", list(extra), len(data.files))], schema.on_fail,
            )
    return apply_on_fail(out, spec.on_schema_drift)
