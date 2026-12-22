"""Which rows broke which clause: splitting a frame and exporting failed rows.

Two features use this module:

- :meth:`akad.DataContractValidator.split` returns the valid rows, the
  invalid rows (with the names of the clauses each one failed) and the result;
- the failed-row export (``failed_rows_dir=`` on the validator,
  ``failed_rows=`` on :func:`akad.validate`, ``akad validate --failed-rows DIR``)
  writes one Parquet or CSV file per row-level check with violating rows
  and a ``manifest.json``.

Only row-level checks name rows (:data:`ROW_LEVEL_CLAUSE_TYPES`). Checks over
the whole dataset or a group of rows (freshness, volume, periods, distribution
statistics, aggregate measures, reconciliation, temporal and transition rules,
missing or extra columns, custom checks (``custom.*``), custom validators) can fail without naming any row; the manifest
lists them under ``not_listed`` and :meth:`~akad.DataContractValidator.split`
leaves them to the result.

A row that broke a check counts as failed whatever the check's status:
``FAIL``, ``WARN`` (``on_fail: warn``) and ``PASS`` within a violation limit
(``max_violations``, ``max_violation_percentage``) all name their violating
rows. Threshold checks (``max_null_percentage``, ``max_duplicate_percentage``)
name rows only when they fail or warn: under the threshold there is no violation.

The validators record the rows they already found (a boolean mask or the row
numbers a rule's query returns) into a :class:`RowCollector` that is active
only while a split or an export runs; otherwise recording costs one context
variable lookup. The data itself is never copied whole: a split selects the
rows with a mask, an export takes only the failed rows of each clause.
"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd
import pyarrow as pa

from akad import outputs
from akad.errors import AkadError
from akad.models.result import FAILED_STATUSES, ClauseResult, ClauseStatus, ValidationResult, json_safe
from akad.secrets import REDACTED, RedactMode, is_sensitive_column, masks_clause, redaction_mode

if TYPE_CHECKING:
    from akad.models.contract import DataContract

FAILING_STATUSES: frozenset[ClauseStatus] = FAILED_STATUSES
"""Statuses of a clause that found a violation: ``FAIL`` and ``WARN``
(``on_fail: warn``). A failing clause that names no row is listed in the
manifest under ``not_listed``."""

ROW_LEVEL_CLAUSE_TYPES: frozenset[str] = frozenset({
    "schema.column_nullable",
    "schema.allowed_values",
    "schema.column_type",
    "quality.null_percentage",
    "quality.duplicate_percentage",
    "quality.min_value",
    "quality.max_value",
    "quality.pattern",
    "quality.min_length",
    "quality.max_length",
    "quality.unique",
    "quality.precision",
    "business_rule",
    "row_rule",
    "aggregate_rule",
})
"""Clause types that can name the rows that broke them. ``schema.column_type``
names rows only for an object column holding values of the wrong Python type;
``aggregate_rule`` only for a ``unique`` rule; ``row_rule`` and
``aggregate_rule`` only for rules on the primary dataset. See the "Failed rows"
docs page. Custom checks (``custom.<type>``) are never row-level: they
report on the dataset as a whole, so they do not move rows in a split."""

ROW_COLUMN = "_akad_row"
"""Exported column: the 1-based number of the row in the data validated."""
CLAUSE_COLUMN = "_akad_clause"
"""Exported column: the clause the row failed, as ``clause_type(target)``."""
RULE_ID_COLUMN = "_akad_rule_id"
"""Exported column: the clause's ``rule_id`` (empty when it has none)."""
FAILED_CLAUSES_COLUMN = "_akad_failed_clauses"
"""Column of the invalid frame of a split: the clauses each row failed."""

MANIFEST_FILE = "manifest.json"
MANIFEST_VERSION = "1.0"


class FailedRowsFormat(StrEnum):
    parquet = "parquet"
    csv = "csv"


class FailedRowsError(AkadError):
    """The violating rows of a row-level check could not be listed, so the
    rows cannot be split into valid and invalid (Akad does not guess)."""


@dataclass(frozen=True)
class FailedRowsOutput:
    """Where and how to write the failed rows of a run.

    *directory* (a local path, or a URI such as ``s3://bucket/failed`` as a
    string) gets a sub-directory per run, named by its ``run_id``.
    *format* is ``parquet`` (the default) or ``csv``. *include_values*
    decides whether the files hold the rows' values: ``None`` (the default)
    follows the redaction mode (:func:`akad.secrets.redaction_mode`): every
    column under ``none``, every column except those the contract classifies
    ``pii`` or ``confidential`` under ``classified``, none under ``all``;
    ``True`` includes every column whatever the mode (an explicit opt-in);
    ``False`` never does. Without values each file holds only the row
    number, the clause and its rule id.
    """

    directory: str | Path
    format: FailedRowsFormat | str = FailedRowsFormat.parquet
    include_values: bool | None = None

    def __post_init__(self) -> None:
        outputs.check_target(self.directory)
        try:
            object.__setattr__(self, "format", FailedRowsFormat(self.format))
        except ValueError:
            raise ValueError(
                f"failed rows format must be 'parquet' or 'csv', got {self.format!r}"
            ) from None

    def values_included(self, contract: DataContract | None = None, mode: RedactMode | None = None) -> bool:
        """True if the files will hold any of the rows' values under *mode*
        (default: the mode in effect); see the class docstring. Under
        ``classified`` without *contract* they hold none (fail closed)."""
        if self.include_values is not None:
            return self.include_values
        mode = mode or redaction_mode()
        return mode == "none" or (mode == "classified" and contract is not None)

    def left_out(self, mode: RedactMode | None = None) -> bool:
        """True if columns *contract* classifies ``pii`` or ``confidential``
        are left out of files that hold values (``classified``, without
        ``include_values=True``)."""
        return self.include_values is not True and (mode or redaction_mode()) == "classified"


ClauseKey = tuple[str, str | None]


def _key(result: ClauseResult) -> ClauseKey:
    return (result.clause_type, result.clause_target)


@dataclass
class RowCollector:
    """The violating rows each row-level check named in one run.

    Row positions are 0-based and count the rows of the data the engine was
    given (``rows`` of them). The row-level validators check the batch of the
    run; *batch* maps a batch position to a data position (None when the batch
    is every row).
    """

    rows:    int = 0
    started: bool = False
    batch:   np.ndarray | None = None
    clauses: dict[ClauseKey, list[np.ndarray]] = field(default_factory=dict)
    errors:  dict[ClauseKey, str] = field(default_factory=dict)

    def start(self, rows: int, batch: np.ndarray | None) -> None:
        self.rows, self.batch, self.started = rows, batch, True
        self.clauses.clear()
        self.errors.clear()

    def add_batch_mask(self, key: ClauseKey, mask: Any) -> None:
        positions = np.flatnonzero(np.asarray(mask, dtype=bool))
        if self.batch is not None:
            positions = self.batch[positions]
        self.add_positions(key, positions)

    def add_positions(self, key: ClauseKey, positions: Any) -> None:
        positions = np.asarray(positions, dtype=np.int64)
        if len(positions):
            self.clauses.setdefault(key, []).append(positions)

    def positions(self, key: ClauseKey) -> np.ndarray:
        """The distinct data positions recorded for *key*, sorted."""
        parts = self.clauses.get(key)
        if not parts:
            return np.empty(0, dtype=np.int64)
        return np.unique(np.concatenate(parts))

    def batch_mask(self) -> np.ndarray:
        """True for the data rows the row-level checks looked at."""
        if self.batch is None:
            return np.ones(self.rows, dtype=bool)
        mask = np.zeros(self.rows, dtype=bool)
        mask[self.batch] = True
        return mask


_ACTIVE: ContextVar[RowCollector | None] = ContextVar("akad_row_collector", default=None)


def collecting() -> RowCollector | None:
    """The collector of the run in progress, or None if no split or export runs."""
    return _ACTIVE.get()


@contextmanager
def collect_rows(enabled: bool = True) -> Iterator[RowCollector | None]:
    """Collect failed rows inside the block. An active collector (an outer
    split) is reused; with *enabled* false and none active, yields None."""
    active = _ACTIVE.get()
    if active is not None or not enabled:
        yield active
        return
    collector = RowCollector()
    token = _ACTIVE.set(collector)
    try:
        yield collector
    finally:
        _ACTIVE.reset(token)


def violated(result: ClauseResult) -> bool:
    """True if the check behind *result* found violating rows: it is FAIL or
    WARN, or it passed within its violation limit (``max_violations``,
    ``max_violation_percentage``) with ``observed["violating_rows"]`` above 0."""
    if result.status in FAILING_STATUSES:
        return True
    observed = result.observed
    return (
        result.status == ClauseStatus.PASS
        and isinstance(observed, Mapping)
        and isinstance(observed.get("violating_rows"), int)
        and observed["violating_rows"] > 0
    )


def record_mask(result: ClauseResult, mask: Any) -> None:
    """Record the rows of the batch where *mask* is true as failing *result*."""
    collector = _ACTIVE.get()
    if collector is not None:
        collector.add_batch_mask(_key(result), mask)


def record_failing(result: ClauseResult, rows: Any) -> None:
    """If a collector is active and the check behind *result* found
    violating rows (:func:`violated`), record *rows*: a mask over the batch,
    or a callable that returns one (or None when no row is to blame), so the
    mask is computed only when it is needed."""
    if _ACTIVE.get() is None or not violated(result):
        return
    mask = rows() if callable(rows) else rows
    if mask is not None:
        record_mask(result, mask)


def record_rows(result: ClauseResult, positions: Any) -> None:
    """Record 0-based data positions (not batch positions) as failing *result*."""
    collector = _ACTIVE.get()
    if collector is not None:
        collector.add_positions(_key(result), positions)


def record_error(result: ClauseResult, message: str) -> None:
    """*result* fails, but its rows could not be listed."""
    collector = _ACTIVE.get()
    if collector is not None:
        collector.errors[_key(result)] = message


def clause_name(result: ClauseResult) -> str:
    """``business_rule(positive_amount)``: clause type and target, both from the contract."""
    return f"{result.clause_type}({result.clause_target})" if result.clause_target else result.clause_type


@dataclass
class _Outcome:
    listed:     list[tuple[ClauseResult, np.ndarray]]   # failing clauses with their rows
    not_listed: list[tuple[ClauseResult, str]]          # failing clauses without rows, and why


def _outcome(result: ValidationResult, collector: RowCollector) -> _Outcome:
    outcome = _Outcome([], [])
    seen: set[ClauseKey] = set()
    for clause in result.clause_results:
        key = _key(clause)
        if key in seen or clause.status in (ClauseStatus.ERROR, ClauseStatus.SKIPPED):
            continue
        recorded = key in collector.errors or key in collector.clauses
        if not recorded and clause.status not in FAILING_STATUSES:
            continue
        seen.add(key)
        if key in collector.errors:
            outcome.not_listed.append((clause, f"the failed rows could not be listed: {collector.errors[key]}"))
        elif key in collector.clauses:
            # FAIL, WARN, or PASS within a violation limit: these rows broke the check.
            outcome.listed.append((clause, collector.positions(key)))
        elif clause.clause_type in ROW_LEVEL_CLAUSE_TYPES:
            outcome.not_listed.append((clause, "the failure is about the column or the rule as a whole, not rows"))
        else:
            outcome.not_listed.append((clause, "not a row-level check"))
    return outcome


def _check_names(data: Any, names: list[str]) -> None:
    columns = data.columns if isinstance(data, pd.DataFrame) else data.column_names
    clash = [n for n in names if n in set(map(str, columns))]
    if clash:
        raise ValueError(
            f"the data has column(s) {clash}, which Akad adds to failed rows; rename them to split or export"
        )


def _as_table(data: Any) -> Any:
    return pa.Table.from_batches([data]) if isinstance(data, pa.RecordBatch) else data


def split_frame(data: Any, result: ValidationResult, collector: RowCollector | None) -> tuple[Any, Any]:
    """(valid rows, invalid rows) of *data*, the frame the run checked.

    A row is invalid if it broke at least one row-level check (FAIL, WARN,
    or PASS within a violation limit, see :func:`violated`); the invalid
    rows carry :data:`FAILED_CLAUSES_COLUMN`, a list of clause names. Rows
    outside the run's periods were not checked and are in neither frame.
    pandas input gives pandas frames (index kept); Arrow input gives Arrow
    tables. Raises :class:`FailedRowsError` if a row-level check with violations
    could not list its rows.
    """
    data = _as_table(data)
    _check_names(data, [FAILED_CLAUSES_COLUMN])
    if collector is None or not collector.started:   # the run could not start
        empty = np.empty(0, dtype=np.int64)
        return _take(data, empty), _with_clauses(_take(data, empty), [])
    outcome = _outcome(result, collector)
    unlisted = [
        f"{clause_name(c)}: {reason}" for c, reason in outcome.not_listed if _key(c) in collector.errors
    ]
    if unlisted:
        raise FailedRowsError("cannot split the rows; " + "; ".join(unlisted))

    invalid = np.zeros(collector.rows, dtype=bool)
    for _, positions in outcome.listed:
        invalid[positions] = True
    valid = collector.batch_mask() & ~invalid
    valid_rows = data if valid.all() else _take(data, np.flatnonzero(valid))

    if not outcome.listed:
        return valid_rows, _with_clauses(_take(data, np.empty(0, dtype=np.int64)), [])
    names = [clause_name(c) for c, _ in outcome.listed]
    positions = np.concatenate([p for _, p in outcome.listed])
    which = np.concatenate([np.full(len(p), i) for i, (_, p) in enumerate(outcome.listed)])
    order = np.lexsort((which, positions))
    positions, which = positions[order], which[order]
    rows, starts = np.unique(positions, return_index=True)
    per_row = [[names[i] for i in group] for group in np.split(which, starts[1:])]
    return valid_rows, _with_clauses(_take(data, rows), per_row)


def _take(data: Any, positions: np.ndarray) -> Any:
    if isinstance(data, pd.DataFrame):
        return data.iloc[positions]
    return data.take(pa.array(positions, type=pa.int64()))


def _with_clauses(rows: Any, per_row: list[list[str]]) -> Any:
    if isinstance(rows, pd.DataFrame):
        return rows.assign(**{FAILED_CLAUSES_COLUMN: pd.Series(per_row, index=rows.index, dtype=object)})
    return rows.append_column(FAILED_CLAUSES_COLUMN, pa.array(per_row, type=pa.list_(pa.string())))


# ── export ──────────────────────────────────────────────────────────────────

_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]+")


def safe_file_part(text: str, limit: int = 80) -> str:
    """*text* reduced to letters, digits, ``_``, ``.`` and ``-``, at most
    *limit* characters, with no leading or trailing dot, dash or underscore.
    Never a path: no separator survives, and the caller adds a prefix."""
    return _UNSAFE.sub("_", text).strip("._-")[:limit].strip("._-") or "clause"


def run_directory(directory: str | Path, run_id: str | None) -> str | Path:
    """The directory a run's failed rows go to: ``<directory>/<run_id>``."""
    return outputs.join(directory, safe_file_part(run_id or "run", limit=64))


def manifest_path(directory: str | Path, run_id: str | None) -> str | Path:
    """Where :func:`write_failed_rows` puts the manifest of the run *run_id*."""
    return outputs.join(run_directory(directory, run_id), MANIFEST_FILE)


def write_failed_rows(
    data: Any,
    result: ValidationResult,
    collector: RowCollector,
    output: FailedRowsOutput,
    contract: DataContract | None = None,
) -> str | Path:
    """Write one file per row-level check with violating rows (FAIL, WARN or
    within a violation limit, see :func:`violated`) and ``manifest.json`` into
    ``<output.directory>/<run_id>/``, creating it. Returns the manifest's path (a string for a URI, see
    :mod:`akad.outputs`).

    Each file holds the clause's failed rows, in data order: the columns
    :data:`ROW_COLUMN`, :data:`CLAUSE_COLUMN` and :data:`RULE_ID_COLUMN`,
    then, when values are included (:meth:`FailedRowsOutput.values_included`),
    every column of the row, except, under ``redact: classified``, the
    columns *contract* classifies ``pii`` or ``confidential`` (named in the
    manifest's ``columns_left_out``). File names are ``<n>-<clause>.<ext>``
    with the clause name reduced to safe characters. A column whose values
    cannot be stored as one Parquet type is written as text. The exception
    text of a ``not_listed`` reason is masked when the redaction mode masks
    that clause (:func:`akad.secrets.masks_clause`).
    """
    data = _as_table(data)
    mode = redaction_mode()
    with_values = output.values_included(contract, mode)
    if with_values and collector.started:
        _check_names(data, [ROW_COLUMN, CLAUSE_COLUMN, RULE_ID_COLUMN])
    left_out: list[str] = []
    if with_values and output.left_out(mode):
        left_out = [n for n in dict.fromkeys(map(str, _column_names(data))) if is_sensitive_column(contract, n)]
    with outputs.writing_directory(run_directory(output.directory, result.run_id)) as folder:
        _write_folder(folder, data, result, collector, output, contract, mode, with_values, left_out)
    return manifest_path(output.directory, result.run_id)


def _write_folder(
    folder: Path,
    data: Any,
    result: ValidationResult,
    collector: RowCollector,
    output: FailedRowsOutput,
    contract: DataContract | None,
    mode: RedactMode,
    with_values: bool,
    left_out: list[str],
) -> None:
    """The files of :func:`write_failed_rows`, into the local *folder*."""
    fmt = FailedRowsFormat(output.format)
    outcome = _outcome(result, collector) if collector.started else _Outcome([], [])

    files: list[dict[str, Any]] = []
    invalid = np.zeros(collector.rows, dtype=bool)
    for n, (clause, positions) in enumerate(outcome.listed, start=1):
        invalid[positions] = True
        path = folder / f"{n:03d}-{safe_file_part(clause_name(clause))}.{fmt.value}"
        if path.resolve().parent != folder.resolve():   # cannot happen: safe_file_part keeps no separator
            raise ValueError(f"unsafe failed rows file name {path.name!r}")
        meta = {
            ROW_COLUMN: positions + 1,
            CLAUSE_COLUMN: clause_name(clause),
            RULE_ID_COLUMN: clause.rule_id,
        }
        rows = _without(_take(data, positions), left_out) if with_values else None
        if fmt == FailedRowsFormat.parquet:
            _write_parquet(path, meta, rows)
        else:
            _write_csv(path, meta, rows)
        files.append({**_describe(clause), "file": path.name, "rows": len(positions)})

    not_listed = [
        {**_describe(c), "reason": _safe_reason(reason, masks_clause(c, contract, mode))}
        for c, reason in outcome.not_listed
    ]
    manifest = {
        "manifest_version": MANIFEST_VERSION,
        "run_id": result.run_id,
        "contract_name": result.contract_name,
        "contract_version": result.contract_version,
        "dataset_location": result.dataset_location,
        "overall_status": result.overall_status.value,
        "format": fmt.value,
        "values_included": with_values,
        "redaction": mode != "none",
        "redaction_mode": mode,
        "columns_left_out": left_out,
        "rows_checked": result.row_count,
        "invalid_rows": int(invalid.sum()),
        "files": files,
        "not_listed": not_listed,
    }
    path = folder / MANIFEST_FILE
    path.write_text(json.dumps(json_safe(manifest), indent=2) + "\n", encoding="utf-8")


def _describe(clause: ClauseResult) -> dict[str, Any]:
    return {
        "clause": clause_name(clause),
        "clause_type": clause.clause_type,
        "clause_target": clause.clause_target,
        "rule_id": clause.rule_id,
        "status": ClauseStatus(clause.status).value,
    }


def _column_names(data: Any) -> list[Any]:
    return list(data.columns) if isinstance(data, pd.DataFrame) else list(data.column_names)


def _without(rows: Any, names: list[str]) -> Any:
    """*rows* without the columns named in *names*."""
    if not names:
        return rows
    drop = set(names)
    keep = [i for i, name in enumerate(_column_names(rows)) if str(name) not in drop]
    return rows.iloc[:, keep] if isinstance(rows, pd.DataFrame) else rows.select(keep)


def _safe_reason(reason: str, redacting: bool) -> str:
    """*reason* with its exception text masked under redaction."""
    head, sep, _ = reason.partition("listed: ")
    return f"{head}{sep}{REDACTED}" if redacting and sep else reason


def _first_columns(rows: Any) -> Any:
    """*rows* with only the first column of each repeated name."""
    if isinstance(rows, pd.DataFrame):
        return rows.loc[:, ~rows.columns.duplicated()] if rows.columns.has_duplicates else rows
    names = rows.column_names
    if len(set(names)) == len(names):
        return rows
    keep = [i for i, name in enumerate(names) if name not in names[:i]]
    return rows.select(keep)


def _text(value: Any) -> str | None:
    if value is None or (isinstance(value, float) and math.isnan(value)) or value is pd.NaT or value is pd.NA:
        return None
    return str(value)


def _arrow_column(series: pd.Series) -> pa.Array:
    try:
        return pa.array(series, from_pandas=True)
    except (pa.ArrowInvalid, pa.ArrowTypeError, pa.ArrowNotImplementedError):
        # Mixed Python types (often the very values a type check failed on).
        return pa.array([_text(v) for v in series.to_numpy(dtype=object)], type=pa.string())


def _write_parquet(path: Path, meta: dict[str, Any], rows: Any) -> None:
    import pyarrow.parquet as pq

    count = len(meta[ROW_COLUMN])
    arrays = [
        pa.array(meta[ROW_COLUMN], type=pa.int64()),
        pa.array([meta[CLAUSE_COLUMN]] * count, type=pa.string()),
        pa.array([meta[RULE_ID_COLUMN]] * count, type=pa.string()),
    ]
    names = [ROW_COLUMN, CLAUSE_COLUMN, RULE_ID_COLUMN]
    if rows is not None:
        rows = _first_columns(rows)
        if isinstance(rows, pd.DataFrame):
            for name in rows.columns:
                arrays.append(_arrow_column(rows[name]))
                names.append(str(name))
        else:
            arrays += [rows.column(i).combine_chunks() for i in range(rows.num_columns)]
            names += [str(n) for n in rows.column_names]
    pq.write_table(pa.Table.from_arrays(arrays, names=names), path)


def _write_csv(path: Path, meta: dict[str, Any], rows: Any) -> None:
    frame = pd.DataFrame({
        ROW_COLUMN: meta[ROW_COLUMN],
        CLAUSE_COLUMN: meta[CLAUSE_COLUMN],
        RULE_ID_COLUMN: meta[RULE_ID_COLUMN],
    })
    if rows is not None:
        rows = _first_columns(rows)
        if not isinstance(rows, pd.DataFrame):
            from akad.readers.base import arrow_to_pandas

            rows = arrow_to_pandas(rows)
        values = rows.reset_index(drop=True)
        values.columns = [str(c) for c in values.columns]
        frame = pd.concat([frame, values], axis=1)
    frame.to_csv(path, index=False)
