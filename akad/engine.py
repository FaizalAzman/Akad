from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, TypeAlias, cast

import numpy as np
import pandas as pd
import pyarrow as pa

from akad import failed_rows as frows
from akad import polars_input
from akad.failed_rows import FailedRowsOutput
from akad.file_schemas import DatasetFiles, drift_clauses
from akad.models.contract import PRIMARY_ALIAS, DataContract
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus, ValidationResult
from akad.policy import POLICY_REFUSAL, SecurityPolicy, SecurityPolicyError, safe_location, use_policy
from akad.read_plan import (
    known_columns,
    needs_values,
    period_filter,
    read_plan,
    row_level_columns,
    volume_needs_all_rows,
)
from akad.readers.base import arrow_to_pandas
from akad.readers.parquet_reader import ParquetReader
from akad.readers.registry import get_reader
from akad.rules import grain as grains
from akad.rules.context import (
    Frame,
    RuleContext,
    RuleLimits,
    find_case_collisions,
    parse_periods,
    period_timestamps,
)
from akad.run import Run, log_fields
from akad.secrets import redact_error_message
from akad.validators.aggregate_validator import AggregateValidator
from akad.validators.base import ContextValidator
from akad.validators.business_rule_validator import BusinessRuleValidator
from akad.validators.custom_check_validator import CustomCheckValidator
from akad.validators.distribution_validator import DistributionValidator
from akad.validators.freshness_validator import FreshnessValidator
from akad.validators.quality_validator import QualityValidator
from akad.validators.reconciliation_validator import ReconciliationValidator
from akad.validators.row_validator import RowValidator
from akad.validators.schema_validator import SchemaValidator, duplicate_column_results, first_occurrences
from akad.validators.temporal_validator import TemporalValidator
from akad.validators.transition_validator import TransitionValidator
from akad.validators.volume_validator import VolumeValidator

log = logging.getLogger(__name__)

_DEFAULT_VALIDATORS = [
    SchemaValidator(),
    FreshnessValidator(),
    VolumeValidator(),
    QualityValidator(),
    DistributionValidator(),
    BusinessRuleValidator(),
]

# The contract's custom_checks (akad.checks): after the built-in row-level
# checks, before extra_validators. It never raises: each check that fails to
# run gives its own ERROR clause.
_CUSTOM_CHECKS = CustomCheckValidator()

# Rules compiled to SQL: row rules and the rules that span rows, datasets or
# months. They run after the validators above, always in this order, so the
# result list is deterministic.
_CONTEXT_VALIDATORS: list[ContextValidator] = [
    RowValidator(),
    AggregateValidator(),
    ReconciliationValidator(),
    TemporalValidator(),
    TransitionValidator(),
]

Periods = str | tuple[Any, Any] | None
TabularInput: TypeAlias = pd.DataFrame | pa.Table | pa.RecordBatch

# What validate_dataframe() accepts: TabularInput, or a Polars DataFrame or
# LazyFrame (the optional [polars] extra). Polars is never imported at run
# time; its frames are recognised by module name (akad.polars_input).
if TYPE_CHECKING:
    import polars as pl

    FrameInput: TypeAlias = TabularInput | pl.DataFrame | pl.LazyFrame
else:
    FrameInput: TypeAlias = TabularInput


def _to_dataframe(data: TabularInput, columns: list[str] | set[str] | None = None) -> pd.DataFrame:
    """*data* as a DataFrame. Arrow input is converted once; with *columns*
    (see :func:`akad.read_plan.row_level_columns`) only those columns are
    converted, so the rest of the table is never copied into pandas."""
    if isinstance(data, pd.DataFrame):
        return data
    if isinstance(data, pa.RecordBatch):
        data = pa.Table.from_batches([data])
    if isinstance(data, pa.Table):
        names = data.column_names
        if columns is not None and len(set(names)) == len(names):
            wanted = set(columns)
            # Keep the table's column order, and one column if none is wanted,
            # so the row count survives. A repeated name is reported by the
            # schema check, so such a table is converted whole.
            data = data.select([n for n in names if n in wanted] or names[:1])
        return arrow_to_pandas(data)
    raise TypeError(
        "Expected a pandas DataFrame, pyarrow Table or RecordBatch, or polars DataFrame or LazyFrame, "
        f"got {type(data).__name__}"
    )


# The run in progress, so that log records deep in the engine carry its id.
_CURRENT_RUN: ContextVar[Run | None] = ContextVar("akad_current_run", default=None)


@contextmanager
def _running(run: Run) -> Iterator[Run]:
    token = _CURRENT_RUN.set(run)
    try:
        yield run
    finally:
        _CURRENT_RUN.reset(token)


def _log_extra(contract: DataContract, **fields: Any) -> dict[str, Any]:
    """``extra=`` of an engine log record: the current run's id and the contract."""
    return log_fields(_run_id(), contract.metadata.name, contract_version=contract.metadata.version, **fields)


def _run_id() -> str | None:
    run = _CURRENT_RUN.get()
    return run.run_id if run else None


def _finish(result: ValidationResult, run: Run) -> ValidationResult:
    """Stamp the run's id and duration on *result*."""
    result.run_id = run.run_id
    result.duration_ms = run.elapsed_ms()
    return result


def _error_result(contract: DataContract, location: str, now: datetime, message: str) -> ValidationResult:
    # The text after Akad's prefix is usually an exception message, which can
    # quote paths, SQL or cell values: with redaction on, only the prefix is
    # logged ("Failed to read dataset: [REDACTED]"). Under redact: classified
    # it cannot be tied to a column, so it is masked when any is classified.
    safe_message = redact_error_message(message, contract)
    log.error(
        "Validation error run_id=%s contract=%s version=%s message=%s",
        _run_id(),
        contract.metadata.name,
        contract.metadata.version,
        safe_message,
        extra=_log_extra(contract, status=OverallStatus.ERROR.value, error_message=safe_message),
    )
    return ValidationResult(
        contract_name=contract.metadata.name,
        contract_version=contract.metadata.version,
        dataset_location=location,
        validated_at=now,
        overall_status=OverallStatus.ERROR,
        error_message=message,
    )


def _read_error(exc: Exception) -> str:
    # A policy refusal keeps its own prefix, so redaction leaves its advice visible.
    prefix = POLICY_REFUSAL if isinstance(exc, SecurityPolicyError) else "Failed to read dataset"
    return f"{prefix}: {exc}"


def required_columns(contract: DataContract, extra_validators: list | None = None) -> list[str] | None:
    """The columns of the primary dataset needed to validate *contract*, or
    None if all columns are needed.

    These are the columns of the row-level checks (schema, freshness,
    periods, quality, business rules) and every column the SQL rules on the
    primary dataset can refer to (see :func:`akad.read_plan.read_plan`). The
    list may name columns the dataset does not have; readers skip them.
    """
    columns = read_plan(contract, extra_validators).primary
    return None if columns is None else sorted(columns)


@dataclass
class _PrimaryRead:
    data:   pa.Table | pd.DataFrame
    # every row's period, read before the period filter: what the volume
    # checks count when they look beyond the batch
    volume: pd.DataFrame | None = None
    # files whose schema differs from the one the data was read with
    drift: list[ClauseResult] = field(default_factory=list)


def _repeated_or_colliding(names: list[str]) -> bool:
    return len(set(names)) != len(names) or bool(find_case_collisions(names))


def _read_parquet_primary(
    reader: ParquetReader,
    contract: DataContract,
    columns: set[str] | None,
    periods: Periods,
    used: set[str],
) -> _PrimaryRead:
    """Read the primary Parquet dataset as Arrow: only *columns*, and with
    *periods* only the rows of the window (see :func:`akad.read_plan.period_filter`).
    The files read are checked for schema drift in the *used* columns."""
    spec = contract.dataset
    dataset = reader.open_dataset(spec)
    names = list(dataset.schema.names)
    if contract.context_rules and _repeated_or_colliding(names):
        # The rule context reports a repeated or case-colliding column name
        # as an error of the dataset: read every column, as it always has.
        drift = drift_clauses(_dataset_files(reader, spec, dataset), spec, used, contract.schema_)
        return _PrimaryRead(reader.read_arrow(spec, dataset=dataset), drift=drift)
    selected = None if columns is None else sorted(columns)
    expression = None
    volume: pd.DataFrame | None = None
    window = _read_window(contract, periods)
    if window is not None and contract.periods is not None and names.count(contract.periods.column) == 1:
        column, grain = contract.periods.column, contract.periods.grain
        type_ = dataset.schema.field(column).type
        values = None
        if needs_values(type_):
            values = reader.read_arrow(spec, columns=[column], dataset=dataset)
        expression = period_filter(column, type_, grain, window, None if values is None else values.column(0))
        if expression is not None and volume_needs_all_rows(contract):
            if values is None:
                values = reader.read_arrow(spec, columns=[column], dataset=dataset)
            volume = arrow_to_pandas(values)
        del values
    drift = drift_clauses(_dataset_files(reader, spec, dataset, expression), spec, used, contract.schema_)
    data = reader.read_arrow(spec, columns=selected, filters=expression, dataset=dataset)
    return _PrimaryRead(data, volume, drift)


def _dataset_files(reader: ParquetReader, spec: Any, dataset: Any, filters: Any = None) -> DatasetFiles:
    """The files of *dataset* a read with *filters* opens, with their schemas.
    No footer is read when there is nothing to compare."""
    if spec.on_schema_drift == "ignore" or len(dataset.files) < 2:
        return DatasetFiles(dataset.schema, frozenset(), [])
    files = reader.read_file_schemas(spec, dataset, filters)
    first = reader.first_file_schema(spec, dataset)
    return DatasetFiles(dataset.schema, frozenset(set(dataset.schema.names) - set(first.names)), files)


def _read_window(contract: DataContract, periods: Periods) -> tuple[date, date] | None:
    """The periods of the primary dataset a run with *periods* uses: the
    batch, and the period before it when the contract has SQL rules (the
    rule context keeps it for the look-back of temporal and transition rules
    and for rules that read the primary dataset as a whole). None without
    periods, or if they cannot be read (validation then reports the error)."""
    if periods is None or contract.periods is None:
        return None
    try:
        batch = parse_periods(periods, contract.periods.grain)
    except ValueError:
        return None
    if batch is None:
        return None
    if not contract.context_rules:
        return batch
    return grains.shift_date(batch[0], contract.periods.grain, -1), batch[1]


def _read_dataset(alias: str, spec: Any, columns: set[str] | None) -> tuple[TabularInput, list[ClauseResult]]:
    """One further dataset: as Arrow, with only *columns*, from Parquet;
    from any other reader as it reads it. With the schema drift of its files."""
    reader_cls = get_reader(spec.format)
    if reader_cls is None:
        raise ValueError(f"Unsupported dataset format: {spec.format}")
    reader = reader_cls()
    if isinstance(reader, ParquetReader):
        dataset = reader.open_dataset(spec)
        used = set(dataset.schema.names) if columns is None else columns
        drift = drift_clauses(_dataset_files(reader, spec, dataset), spec, used, alias=alias)
        if columns is not None and _repeated_or_colliding(list(dataset.schema.names)):
            columns = None  # the rule context reports the clash, on every column
        selected = None if columns is None else sorted(columns)
        return reader.read_arrow(spec, columns=selected, dataset=dataset), drift
    return reader.read(spec), []


def validate(
    contract: DataContract,
    extra_validators: list | None = None,
    *,
    periods: Periods = None,
    max_keys: int = 20,
    fail_on_skipped: bool = False,
    rule_limits: RuleLimits | None = None,
    policy: SecurityPolicy | None = None,
    failed_rows: FailedRowsOutput | None = None,
) -> ValidationResult:
    """Run all validators against the dataset described in *contract*.

    Reads data from storage. Use validate_dataframe() for unit-test-friendly validation
    that skips the read step.

    *periods* names the months to check (``"2023-12..2024-12"``) for a contract
    with a ``periods`` section; by default every month present is checked.
    *max_keys* caps the violating keys reported per rule (0 = no cap).
    *rule_limits* caps the memory, threads and time of the SQL rules; fields
    left ``None`` are read from ``AKAD_DUCKDB_MEMORY_LIMIT``,
    ``AKAD_DUCKDB_THREADS`` and ``AKAD_RULE_TIMEOUT_SECONDS``.
    *policy* is the operator's :class:`~akad.policy.SecurityPolicy` for the
    readers; by default it is read from ``AKAD_*`` environment variables.
    *failed_rows* writes the rows that broke row-level checks to files (see
    :func:`akad.failed_rows.write_failed_rows`); when they include the rows'
    values, every column of the dataset is read, not only the checked ones.

    The result carries a new ``run_id``, ``validated_at`` (the start of the
    run) and ``duration_ms``; Akad's log records of the run carry the same
    ``run_id`` in ``extra`` (``record.akad_run_id``).

    Applies neither ``on_breach`` nor ``on_error`` and never raises for a
    breach or an error: use :class:`akad.DataContractValidator` for gating.
    Raises ``OSError`` if the failed rows cannot be written.
    """
    run = Run.start(contract.metadata.name)
    with use_policy(policy if policy is not None else SecurityPolicy.from_env()), _running(run):
        result = _validate(contract, extra_validators, periods, max_keys, fail_on_skipped, rule_limits, failed_rows)
    return _finish(result, run)


def _validate(
    contract: DataContract,
    extra_validators: list | None,
    periods: Periods,
    max_keys: int,
    fail_on_skipped: bool,
    rule_limits: RuleLimits | None,
    failed_rows: FailedRowsOutput | None = None,
) -> ValidationResult:
    run = _CURRENT_RUN.get() or Run.start(contract.metadata.name)
    now = run.started_at
    location = safe_location(str(contract.dataset.location or contract.dataset.table_name or ""))

    reader_cls = get_reader(contract.dataset.format)
    if not reader_cls:
        return _error_result(contract, location, now, f"Unsupported dataset format: {contract.dataset.format}")

    reader = reader_cls()
    plan = read_plan(contract, extra_validators)
    # Failed rows with their values are written whole: read every column.
    primary_columns = None if failed_rows is not None and failed_rows.values_included(contract) else plan.primary

    try:
        if isinstance(reader, ParquetReader):
            used = known_columns(contract) if plan.primary is None else plan.primary
            primary = _read_parquet_primary(reader, contract, primary_columns, periods, used)
        else:
            primary = _PrimaryRead(reader.read(contract.dataset))
    except Exception as exc:
        return _error_result(contract, location, now, _read_error(exc))

    try:
        last_modified: float | None = reader.get_last_modified(contract.dataset)
    except Exception:
        last_modified = None

    # A further dataset is read only if a rule uses it, and only the columns
    # the rules can refer to. One that cannot be read does not stop the run:
    # the rules that need it report ERROR.
    datasets: dict[str, TabularInput] = {}
    load_errors: dict[str, str] = {}
    file_clauses: list[ClauseResult] = []
    for alias, columns in plan.datasets.items():
        try:
            datasets[alias], drift = _read_dataset(alias, contract.datasets[alias], columns)
            file_clauses += drift
        except Exception as exc:
            load_errors[alias] = str(exc)

    data, volume = primary.data, primary.volume
    file_clauses = primary.drift + file_clauses
    del primary
    return validate_dataframe(
        data, contract, extra_validators, last_modified, _now=now,
        datasets=datasets, periods=periods, max_keys=max_keys,
        _load_errors=load_errors, fail_on_skipped=fail_on_skipped, rule_limits=rule_limits, _run=run,
        _volume_frame=volume, failed_rows=failed_rows, _file_clauses=file_clauses,
    )


def validate_dataframe(
    df: FrameInput,
    contract: DataContract,
    extra_validators: list | None = None,
    reader_last_modified: float | None = None,
    _now: datetime | None = None,
    *,
    datasets: dict[str, FrameInput] | None = None,
    periods: Periods = None,
    max_keys: int = 20,
    _load_errors: dict[str, str] | None = None,
    fail_on_skipped: bool = False,
    rule_limits: RuleLimits | None = None,
    _run: Run | None = None,
    _volume_frame: pd.DataFrame | None = None,
    failed_rows: FailedRowsOutput | None = None,
    _file_clauses: list[ClauseResult] | None = None,
) -> ValidationResult:
    """Run all validators against a pre-loaded pandas DataFrame, PyArrow
    Table/RecordBatch, or Polars DataFrame/LazyFrame.

    Designed for unit and integration tests and in-memory pipelines — callers supply
    the table directly, no storage access needed. *datasets* supplies the frames of
    the contract's further ``datasets`` by alias; *df* is the primary one ("snapshot").
    *rule_limits* caps the SQL rules' DuckDB session, as in :func:`validate`.
    *failed_rows* writes the rows of *df* that broke row-level checks to
    files (see :func:`akad.failed_rows.write_failed_rows`). With the rows'
    values, a Polars frame is converted with every column and every row.

    PyArrow input is not converted whole: the row-level checks get a pandas
    copy of the columns they read, and the SQL rules run on the Arrow data
    itself (DuckDB scans it in place). The results are the same as for the
    same data in pandas.

    Polars input (``pip install "akad-framework[polars]"``) becomes Arrow
    with ``to_arrow()`` and then takes the PyArrow path, so the results are
    the same too. A ``DataFrame`` is first cut to the columns the contract
    reads. A ``LazyFrame`` is collected once, with that column projection
    and, with *periods*, the period filter in its query, so only those
    columns and rows are materialised; a query that fails to collect gives
    an ``ERROR`` result ("Failed to read dataset"), as a reader error does.
    See :mod:`akad.polars_input`.

    The result carries a new ``run_id``, ``validated_at`` (the start of the
    run) and ``duration_ms``; Akad's log records of the run carry the same
    ``run_id`` in ``extra`` (``record.akad_run_id``).

    Applies neither ``on_breach`` nor ``on_error`` and never raises for a
    breach or an error: use :class:`akad.DataContractValidator` for gating.
    Raises ``OSError`` if the failed rows cannot be written.
    """
    run = _run or Run.start(contract.metadata.name, _now)
    if failed_rows is not None and failed_rows.values_included(contract) and polars_input.is_polars(df):
        # The failed rows are written whole: take every column and row. A
        # frame that cannot be collected is left to _from_polars (ERROR).
        with suppress(Exception):
            df = polars_input.frame_to_arrow(df, None)
    with _running(run), frows.collect_rows(enabled=failed_rows is not None) as rows:
        converted = _from_polars(df, datasets, contract, extra_validators, periods)
        if converted.error is not None:
            location = safe_location(str(contract.dataset.location or contract.dataset.table_name or ""))
            result = _error_result(contract, location, _now or run.started_at, converted.error)
        else:
            result = _validate_frame(
                converted.primary, contract, extra_validators, reader_last_modified, _now or run.started_at,
                datasets=converted.datasets, periods=periods, max_keys=max_keys,
                _load_errors={**(_load_errors or {}), **converted.load_errors},
                fail_on_skipped=fail_on_skipped, rule_limits=rule_limits,
                volume_frame=_volume_frame if converted.volume is None else converted.volume,
                file_clauses=_file_clauses,
            )
    result = _finish(result, run)
    if failed_rows is not None and rows is not None:
        # Row positions count the rows of the frame the checks were given.
        frows.write_failed_rows(converted.primary, result, rows, failed_rows, contract)
    return result


@dataclass
class _Converted:
    """The input of :func:`validate_dataframe` with Polars frames as Arrow tables."""

    primary:     TabularInput
    datasets:    dict[str, TabularInput] | None
    load_errors: dict[str, str]
    volume:      pd.DataFrame | None = None    # every row's period, if a LazyFrame was filtered by period
    error:       str | None = None             # the primary LazyFrame could not be collected


def _from_polars(
    df: FrameInput,
    datasets: dict[str, FrameInput] | None,
    contract: DataContract,
    extra_validators: list | None,
    periods: Periods,
) -> _Converted:
    """Polars frames in *df* and *datasets* as Arrow tables, read as the
    Parquet reader reads a dataset: only the columns of the read plan and,
    for the primary LazyFrame, only the rows of the window. Other input is
    returned as it is."""
    if not polars_input.is_polars(df) and not any(polars_input.is_polars(v) for v in (datasets or {}).values()):
        return _Converted(cast("TabularInput", df), cast("dict[str, TabularInput] | None", datasets), {})
    plan = read_plan(contract, extra_validators)
    converted, load_errors = _polars_datasets(datasets, contract, plan.datasets)
    out = _Converted(cast("TabularInput", df), converted, load_errors)
    if not polars_input.is_polars(df):
        return out
    kind = polars_input.check_supported(df)
    columns = _polars_columns(df, plan.primary, contract)
    try:
        if kind == "LazyFrame":
            spec = contract.periods
            lazy = polars_input.collect_primary(
                df, columns, spec.column if spec else None, spec.grain if spec else "month",
                _read_window(contract, periods), volume_needs_all_rows(contract),
            )
            out.primary, out.volume = lazy.table, lazy.volume
        else:
            out.primary = polars_input.frame_to_arrow(df, columns)
    except Exception as exc:
        out.error = f"Failed to read dataset: {exc}"
    return out


def _polars_columns(frame: Any, columns: set[str] | None, contract: DataContract) -> set[str] | None:
    """The columns to take from a Polars frame: *columns*, or all of them
    (None) when a contract with SQL rules meets case-colliding names, which
    the rule context reports as an error of the dataset (as for Parquet)."""
    if columns is not None and contract.context_rules and _repeated_or_colliding(
        polars_input.column_names(frame)
    ):
        return None
    return columns


def _polars_datasets(
    datasets: dict[str, FrameInput] | None,
    contract: DataContract,
    planned: dict[str, set[str] | None],
) -> tuple[dict[str, TabularInput] | None, dict[str, str]]:
    """*datasets* with Polars frames as Arrow tables of the *planned* columns
    (every column of a dataset no rule uses), and the load error of each
    frame that cannot be collected: its rules report ERROR, as in :func:`validate`."""
    if datasets is None:
        return None, {}
    load_errors: dict[str, str] = {}
    converted: dict[str, TabularInput] = {}
    for alias, frame in datasets.items():
        if not polars_input.is_polars(frame):
            converted[alias] = cast("TabularInput", frame)
            continue
        polars_input.check_supported(frame)
        try:
            converted[alias] = polars_input.frame_to_arrow(
                frame, _polars_columns(frame, planned.get(alias), contract)
            )
        except Exception as exc:
            load_errors[alias] = str(exc)
    return converted, load_errors


def _split_input(
    data: TabularInput, contract: DataContract, extra_validators: list | None,
) -> tuple[pa.Table | None, pd.DataFrame]:
    """(Arrow table for the SQL rules or None, pandas frame for the row-level
    checks). Arrow input to a contract with SQL rules stays Arrow for them,
    and only the columns of the row-level checks are converted to pandas;
    otherwise the SQL rules read the pandas frame, as before."""
    table = _arrow_table(data) if contract.context_rules else None
    row_columns = row_level_columns(contract, extra_validators)
    if table is not None and row_columns is not None:
        return table, _to_dataframe(table, row_columns)
    return None, _to_dataframe(data, required_columns(contract, extra_validators))


def _arrow_table(data: TabularInput) -> pa.Table | None:
    """*data* as an Arrow table, or None if it is a DataFrame or repeats a
    column name (such a table is converted to pandas whole, as before)."""
    if isinstance(data, pa.RecordBatch):
        data = pa.Table.from_batches([data])
    if not isinstance(data, pa.Table):
        return None
    names = data.column_names
    return data if len(set(names)) == len(names) else None


def _context_dataset(data: TabularInput) -> Frame:
    """A further dataset for the rule context: Arrow input stays Arrow."""
    table = _arrow_table(data)
    return table if table is not None else _to_dataframe(data)


def _validate_frame(
    df: TabularInput,
    contract: DataContract,
    extra_validators: list | None = None,
    reader_last_modified: float | None = None,
    _now: datetime | None = None,
    *,
    datasets: dict[str, TabularInput] | None = None,
    periods: Periods = None,
    max_keys: int = 20,
    _load_errors: dict[str, str] | None = None,
    fail_on_skipped: bool = False,
    rule_limits: RuleLimits | None = None,
    volume_frame: pd.DataFrame | None = None,
    file_clauses: list[ClauseResult] | None = None,
) -> ValidationResult:
    """The body of :func:`validate_dataframe`, run inside its :class:`Run`.

    *volume_frame* holds every row's period when the reader filtered the
    primary dataset by period; the volume checks count it instead of *df*.
    *file_clauses* are what the reader found about the dataset's files."""
    now = _now or datetime.now(UTC)
    location = safe_location(str(contract.dataset.location or contract.dataset.table_name or ""))
    # Custom checks may read the Arrow input itself (akad.checks.CheckData.table).
    arrow_input = _arrow_table(df) if contract.custom_checks else None
    table, df = _split_input(df, contract, extra_validators)
    # A repeated column name is a FAIL of its own; every check then reads the
    # first column of that name instead of failing on an ambiguous lookup.
    duplicate_results = duplicate_column_results(df, contract.schema_.on_fail if contract.schema_ else None)
    df = first_occurrences(df)
    normalized_datasets = {k: _context_dataset(v) for k, v in (datasets or {}).items()}

    full_df = df
    try:
        selected = _select_batch(df, contract, periods)
    except Exception as exc:
        return _error_result(contract, location, now, f"Cannot apply periods {periods!r}: {exc}")
    df = selected.rows
    volume_df = full_df if volume_frame is None else volume_frame
    collector = frows.collecting()
    if collector is not None:   # a split or a failed-row export: the validators record failed rows
        collector.start(len(full_df), selected.kept)

    all_validators = [*_DEFAULT_VALIDATORS, _CUSTOM_CHECKS, *(extra_validators or [])]
    all_clause_results: list[ClauseResult] = [*(file_clauses or []), *duplicate_results]
    if selected.period_error is not None and contract.periods is not None:
        all_clause_results.append(
            unreadable_periods_clause(PRIMARY_ALIAS, contract.periods.column, selected.period_error)
        )
    all_clause_results.extend(_missing_periods(contract, selected))

    all_clause_results.extend(_run_row_validators(
        all_validators, df, volume_df, contract, reader_last_modified, max_keys, selected.batch, arrow_input,
    ))
    del arrow_input

    row_count = len(df)
    if contract.context_rules:
        context: Frame = selected.context_frame if table is None else _arrow_context(table, contract, selected)
        period_error = selected.period_error
        # The row-level checks are done: drop their pandas frames before the
        # SQL rules run, so the data is not held twice.
        del df, full_df, volume_df, selected, table
        all_clause_results.extend(
            _run_context_validators(
                context, contract, normalized_datasets, periods, max_keys, _load_errors or {},
                rule_limits, period_error,
            )
        )

    overall = overall_status(all_clause_results, fail_on_skipped=fail_on_skipped)
    counts = {s.value: sum(1 for r in all_clause_results if r.status == s) for s in ClauseStatus}
    log.info(
        "Validated run_id=%s contract=%s version=%s status=%s rows=%d failed=%d errored=%d warned=%d",
        _run_id(),
        contract.metadata.name,
        contract.metadata.version,
        overall.value,
        row_count,
        counts[ClauseStatus.FAIL.value],
        counts[ClauseStatus.ERROR.value],
        counts[ClauseStatus.WARN.value],
        extra=_log_extra(contract, status=overall.value, row_count=row_count, clause_counts=counts),
    )

    return ValidationResult(
        contract_name=contract.metadata.name,
        contract_version=contract.metadata.version,
        dataset_location=location,
        validated_at=now,
        overall_status=overall,
        clause_results=all_clause_results,
        row_count=row_count,
    )


def overall_status(clauses: list[ClauseResult], *, fail_on_skipped: bool = False) -> OverallStatus:
    """The run's status from its clauses: ``BREACH`` if any clause is FAIL
    (or SKIPPED, with *fail_on_skipped*), else ``ERROR`` if any is ERROR, else
    ``COMPLIANT``. WARN clauses (checks with ``on_fail: warn``) never make a
    breach: a run whose only failures are warnings is COMPLIANT."""
    statuses = {ClauseStatus(c.status) for c in clauses}
    if ClauseStatus.FAIL in statuses or (fail_on_skipped and ClauseStatus.SKIPPED in statuses):
        return OverallStatus.BREACH
    if ClauseStatus.ERROR in statuses:
        return OverallStatus.ERROR
    return OverallStatus.COMPLIANT


def _run_row_validators(
    validators: list,
    df: pd.DataFrame,
    volume_df: pd.DataFrame,
    contract: DataContract,
    reader_last_modified: float | None,
    max_keys: int,
    batch: tuple[date, date] | None,
    arrow_input: pa.Table | None = None,
) -> list[ClauseResult]:
    """Run the row-level validators on the batch *df*; the volume checks
    count *volume_df* where they look beyond the batch. The custom checks
    also get *arrow_input*, the primary data as Arrow if it came as Arrow."""
    results: list[ClauseResult] = []
    for v in validators:
        try:
            target_df = (
                volume_df
                if isinstance(v, VolumeValidator)
                and contract.volume is not None
                and contract.volume.scope == "full"
                else df
            )
            if isinstance(v, BusinessRuleValidator):
                results.extend(v.validate(target_df, contract, reader_last_modified, max_keys=max_keys))
            elif isinstance(v, CustomCheckValidator):
                results.extend(v.validate(target_df, contract, reader_last_modified, table=arrow_input))
            elif isinstance(v, VolumeValidator):
                # The trend compares the batch's last period with the one
                # before it, which may lie outside the batch.
                results.extend(v.validate(target_df, contract, reader_last_modified, full_df=volume_df, batch=batch))
            else:
                results.extend(v.validate(target_df, contract, reader_last_modified))
        except Exception as exc:
            results.append(ClauseResult(
                clause_type=type(v).__name__,
                clause_target=None,
                status=ClauseStatus.ERROR,
                expected={},
                observed={"error": "validator raised exception"},
                message=str(exc),
            ))
    return results


@dataclass
class _Selection:
    rows:          pd.DataFrame        # the rows the row-level validators check
    context_frame: pd.DataFrame        # the primary frame for the SQL rules
    period_error:  str | None = None   # why some period values cannot be read
    batch:         tuple[date, date] | None = None   # the first and last period checked
    periods:       pd.Series | None = None   # every row's period start, if the period column was read
    kept:          np.ndarray | None = None  # positions of `rows` in the frame, if not every row


def _arrow_context(table: pa.Table, contract: DataContract, selected: _Selection) -> pa.Table:
    """The primary Arrow table for the SQL rules, with the period column
    already read by :func:`_select_batch` (so it is parsed once)."""
    if selected.periods is None or contract.periods is None:
        return table
    column = contract.periods.column
    return table.set_column(table.column_names.index(column), column, period_timestamps(selected.periods))


def unreadable_periods_clause(alias: str, column: str, detail: str) -> ClauseResult:
    """ERROR: some values of a dataset's period column cannot be read. The
    temporal and transition rules on that dataset report ERROR too."""
    return ClauseResult(
        clause_type="periods",
        clause_target=column if alias == PRIMARY_ALIAS else f"{alias}.{column}",
        status=ClauseStatus.ERROR,
        expected={},
        observed={"error": "unreadable period value(s)"},
        message=(
            f"Dataset {alias!r}: {detail}. Row-level checks and aggregate and reconciliation rules still "
            "check these rows; temporal and transition rules on the dataset cannot run"
        ),
    )


_MAX_PERIODS_LISTED = 20


def _missing_periods(contract: DataContract, selected: _Selection) -> list[ClauseResult]:
    """A clause naming the periods the run was asked to check that have no
    rows: FAIL if none has rows, else WARN, unless ``periods.on_missing`` says."""
    spec = contract.periods
    if spec is None or spec.on_missing == "ignore" or selected.batch is None or selected.periods is None:
        return []
    present = {stamp.date() for stamp in selected.periods.dropna().unique()}
    period, last = selected.batch
    requested, missing = 0, []
    while period <= last:
        requested += 1
        if period not in present:
            missing.append(grains.format_period(period, spec.grain))
        period = grains.shift_date(period, spec.grain, 1)
    if not missing:
        return []
    reaction = spec.on_missing or ("fail" if len(missing) == requested else "warn")
    listed = missing[:_MAX_PERIODS_LISTED]
    more = f" and {len(missing) - len(listed)} more" if len(missing) > len(listed) else ""
    return [ClauseResult(
        clause_type="periods.missing",
        clause_target=spec.column,
        status=ClauseStatus.FAIL if reaction == "fail" else ClauseStatus.WARN,
        expected={"missing_periods": 0},
        observed={"missing_periods": len(missing), "requested_periods": requested, "periods": listed},
        message=f"{len(missing)} of {requested} requested period(s) have no rows: {', '.join(listed)}{more}",
    )]


def _select_batch(df: pd.DataFrame, contract: DataContract, periods: Periods) -> _Selection:
    """The rows of the periods being checked, when periods were given.

    Rows whose period is missing or unreadable are kept: the row-level checks
    still report their defects (and ``nullable`` on the period column reports
    the missing period itself). An unreadable period value is an ERROR clause.
    The period column is read once here and handed to the SQL rules already
    normalised.
    """
    column = contract.periods.column if contract.periods else None
    grain = contract.periods.grain if contract.periods else "month"
    if periods is not None and column is None:
        raise ValueError("periods was given, but the contract declares no 'periods' section")
    batch = parse_periods(periods, grain)
    if batch is not None and column not in df.columns:
        raise ValueError(f"period column {column!r} not found in dataset")
    uses_periods = batch is not None or bool(contract.context_rules) or any(
        r.effective_from or r.effective_to for r in contract.business_rules
    )
    if column is None or column not in df.columns or not uses_periods:
        return _Selection(df, df)

    normalised, unreadable = grains.normalise(df[column], grain)
    detail = grains.unreadable_message(df[column], unreadable, grain, column) if unreadable.any() else None
    context_frame = df.copy(deep=False)
    context_frame[column] = normalised
    if batch is None:
        return _Selection(df, context_frame, detail, periods=normalised)
    keep = (normalised >= pd.Timestamp(batch[0])) & (normalised <= pd.Timestamp(batch[1])) | normalised.isna()
    # No copy when the batch holds every row.
    if keep.all():
        return _Selection(df, context_frame, detail, batch, normalised)
    kept = np.flatnonzero(np.asarray(keep, dtype=bool))
    return _Selection(df[keep], context_frame, detail, batch, normalised, kept)


def _run_context_validators(
    df: Frame,
    contract: DataContract,
    datasets: dict[str, Frame],
    periods: Periods,
    max_keys: int,
    load_errors: dict[str, str],
    rule_limits: RuleLimits | None = None,
    primary_period_error: str | None = None,
) -> list[ClauseResult]:
    results: list[ClauseResult] = []
    try:
        if PRIMARY_ALIAS in datasets:
            raise ValueError(
                f"datasets: {PRIMARY_ALIAS!r} is the name of the primary dataset; "
                "pass the primary frame as the first argument and give other frames another alias"
            )
        ctx = RuleContext.build(
            contract, {PRIMARY_ALIAS: df, **datasets},
            periods=periods, max_keys=max_keys, load_errors=load_errors, limits=rule_limits,
            period_errors={PRIMARY_ALIAS: primary_period_error} if primary_period_error else None,
        )
    except Exception as exc:
        return [ClauseResult(
            clause_type="RuleContext",
            clause_target=None,
            status=ClauseStatus.ERROR,
            expected={},
            observed={"error": "context could not be built"},
            message=str(exc),
        )]
    column = ctx.period_column
    for alias, detail in ctx.period_errors.items():
        if alias != PRIMARY_ALIAS:  # validate_dataframe reports the primary dataset
            results.append(unreadable_periods_clause(alias, str(column), detail))
    try:
        for cv in _CONTEXT_VALIDATORS:
            try:
                results.extend(cv.validate(ctx, contract))
            except Exception as exc:
                results.append(ClauseResult(
                    clause_type=type(cv).__name__,
                    clause_target=None,
                    status=ClauseStatus.ERROR,
                    expected={},
                    observed={"error": "validator raised exception"},
                    message=str(exc),
                ))
    finally:
        ctx.close()
    return results
