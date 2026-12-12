from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import pandas as pd
import pyarrow as pa

from akad import metrics
from akad.models.contract import PRIMARY_ALIAS, DataContract
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus, ValidationResult
from akad.readers.parquet_reader import ParquetReader
from akad.readers.sql_reader import SQLReader
from akad.rules.context import RuleContext, parse_periods, to_month_start
from akad.validators.aggregate_validator import AggregateValidator
from akad.validators.base import ContextValidator
from akad.validators.business_rule_validator import BusinessRuleValidator
from akad.validators.freshness_validator import FreshnessValidator
from akad.validators.quality_validator import QualityValidator
from akad.validators.reconciliation_validator import ReconciliationValidator
from akad.validators.row_validator import RowValidator
from akad.validators.schema_validator import SchemaValidator
from akad.validators.temporal_validator import TemporalValidator
from akad.validators.transition_validator import TransitionValidator
from akad.validators.volume_validator import VolumeValidator

log = logging.getLogger(__name__)

_READERS = {
    "parquet": ParquetReader,
    "sql":     SQLReader,
}

_DEFAULT_VALIDATORS = [
    SchemaValidator(),
    FreshnessValidator(),
    VolumeValidator(),
    QualityValidator(),
    BusinessRuleValidator(),
]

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
type TabularInput = pd.DataFrame | pa.Table | pa.RecordBatch


def _to_dataframe(data: TabularInput) -> pd.DataFrame:
    if isinstance(data, pd.DataFrame):
        return data
    if isinstance(data, pa.Table):
        return data.to_pandas()
    if isinstance(data, pa.RecordBatch):
        return pa.Table.from_batches([data]).to_pandas()
    raise TypeError(f"Expected pandas DataFrame, pyarrow Table, or RecordBatch, got {type(data).__name__}")


def _error_result(contract: DataContract, location: str, now: datetime, message: str) -> ValidationResult:
    metrics.increment("validation.error")
    log.error(
        "Validation error contract=%s version=%s message=%s",
        contract.metadata.name,
        contract.metadata.version,
        message,
    )
    return ValidationResult(
        contract_name=contract.metadata.name,
        contract_version=contract.metadata.version,
        dataset_location=location,
        validated_at=now,
        overall_status=OverallStatus.ERROR,
        error_message=message,
    )


def validate(
    contract: DataContract,
    extra_validators: list | None = None,
    *,
    periods: Periods = None,
    max_keys: int = 20,
    fail_on_skipped: bool = False,
) -> ValidationResult:
    """Run all validators against the dataset described in *contract*.

    Reads data from storage. Use validate_dataframe() for unit-test-friendly validation
    that skips the read step.

    *periods* names the months to check (``"2023-12..2024-12"``) for a contract
    with a ``periods`` section; by default every month present is checked.
    *max_keys* caps the violating keys reported per rule (0 = no cap).
    """
    now = datetime.now(UTC)
    location = str(contract.dataset.location or contract.dataset.table_name or "")

    reader_cls = _READERS.get(contract.dataset.format)
    if not reader_cls:
        return _error_result(contract, location, now, f"Unsupported dataset format: {contract.dataset.format}")

    reader = reader_cls()

    try:
        df = reader.read(contract.dataset)
    except Exception as exc:
        return _error_result(contract, location, now, f"Failed to read dataset: {exc}")

    try:
        last_modified: float | None = reader.get_last_modified(contract.dataset)
    except Exception:
        last_modified = None

    # Further datasets are read only if a rule can use them. One that cannot
    # be read does not stop the run: the rules that need it report ERROR.
    datasets: dict[str, pd.DataFrame] = {}
    load_errors: dict[str, str] = {}
    if contract.context_rules:
        for alias, spec in contract.datasets.items():
            other_cls = _READERS.get(spec.format)
            try:
                if other_cls is None:
                    raise ValueError(f"Unsupported dataset format: {spec.format}")
                datasets[alias] = other_cls().read(spec)
            except Exception as exc:
                load_errors[alias] = str(exc)

    return validate_dataframe(
        df, contract, extra_validators, last_modified, _now=now,
        datasets=datasets, periods=periods, max_keys=max_keys,
        _load_errors=load_errors, fail_on_skipped=fail_on_skipped,
    )


def validate_dataframe(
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
) -> ValidationResult:
    """Run all validators against a pre-loaded DataFrame or PyArrow Table/RecordBatch.

    Designed for unit and integration tests and in-memory pipelines — callers supply
    the table directly, no storage access needed. *datasets* supplies the frames of
    the contract's further ``datasets`` by alias; *df* is the primary one ("snapshot").
    """
    now = _now or datetime.now(UTC)
    location = str(contract.dataset.location or contract.dataset.table_name or "")
    df = _to_dataframe(df)
    normalized_datasets = {k: _to_dataframe(v) for k, v in (datasets or {}).items()}

    full_df = df
    try:
        df = _restrict_to_batch(df, contract, periods)
    except Exception as exc:
        return _error_result(contract, location, now, f"Cannot apply periods {periods!r}: {exc}")

    all_validators = _DEFAULT_VALIDATORS + (extra_validators or [])
    all_clause_results: list[ClauseResult] = []

    for v in all_validators:
        try:
            target_df = (
                full_df
                if isinstance(v, VolumeValidator)
                and contract.volume is not None
                and contract.volume.scope == "full"
                else df
            )
            results = v.validate(target_df, contract, reader_last_modified)
            all_clause_results.extend(results)
        except Exception as exc:
            all_clause_results.append(ClauseResult(
                clause_type=type(v).__name__,
                clause_target=None,
                status=ClauseStatus.ERROR,
                expected="validator to complete",
                observed="validator raised exception",
                message=str(exc),
            ))

    if contract.context_rules:
        all_clause_results.extend(
            _run_context_validators(df, contract, normalized_datasets, periods, max_keys, _load_errors or {})
        )

    has_fail    = any(r.status == ClauseStatus.FAIL    for r in all_clause_results)
    has_error   = any(r.status == ClauseStatus.ERROR   for r in all_clause_results)
    has_skipped = any(r.status == ClauseStatus.SKIPPED for r in all_clause_results)

    if has_fail or (fail_on_skipped and has_skipped):
        overall = OverallStatus.BREACH
    elif has_error:
        overall = OverallStatus.ERROR
    else:
        overall = OverallStatus.COMPLIANT

    metrics.increment(f"validation.{overall.value.lower()}")
    log.info(
        "Validated contract=%s version=%s status=%s rows=%d failed=%d errored=%d",
        contract.metadata.name,
        contract.metadata.version,
        overall.value,
        len(df),
        sum(1 for r in all_clause_results if r.status == ClauseStatus.FAIL),
        sum(1 for r in all_clause_results if r.status == ClauseStatus.ERROR),
    )

    return ValidationResult(
        contract_name=contract.metadata.name,
        contract_version=contract.metadata.version,
        dataset_location=location,
        validated_at=now,
        overall_status=overall,
        clause_results=all_clause_results,
        row_count=len(df),
    )


def _restrict_to_batch(df: pd.DataFrame, contract: DataContract, periods: Periods) -> pd.DataFrame:
    """Keep the rows of the months being checked, when months were given."""
    batch = parse_periods(periods)
    if batch is None:
        return df
    column = contract.periods.column if contract.periods else None
    if column is None:
        raise ValueError("periods was given, but the contract declares no 'periods' section")
    if column not in df.columns:
        raise ValueError(f"period column {column!r} not found in dataset")
    months = to_month_start(df[column])
    return df[(months >= pd.Timestamp(batch[0])) & (months <= pd.Timestamp(batch[1]))]


def _run_context_validators(
    df: pd.DataFrame,
    contract: DataContract,
    datasets: dict[str, pd.DataFrame],
    periods: Periods,
    max_keys: int,
    load_errors: dict[str, str],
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
            periods=periods, max_keys=max_keys, load_errors=load_errors,
        )
    except Exception as exc:
        return [ClauseResult(
            clause_type="RuleContext",
            clause_target=None,
            status=ClauseStatus.ERROR,
            expected="datasets to load into the rule context",
            observed="context could not be built",
            message=str(exc),
        )]
    try:
        for cv in _CONTEXT_VALIDATORS:
            try:
                results.extend(cv.validate(ctx, contract))
            except Exception as exc:
                results.append(ClauseResult(
                    clause_type=type(cv).__name__,
                    clause_target=None,
                    status=ClauseStatus.ERROR,
                    expected="validator to complete",
                    observed="validator raised exception",
                    message=str(exc),
                ))
    finally:
        ctx.close()
    return results
