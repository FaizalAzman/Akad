"""OpenTelemetry: one span per validation run, one span event per clause.

::

    from akad.integrations.otel import traced_validate

    result = traced_validate("contracts/orders.yaml", on_breach="fail")   # reads storage
    result = traced_validate(validator, orders_df)                        # in-memory frame

The span ``akad.validate`` is a child of the current span (an Airflow or
Dagster task span, a web request) and carries the run's attributes; every
clause adds an ``akad.clause`` event. Needs only the OpenTelemetry API
(``pip install "akad-framework[otel]"``); without an SDK and exporter
configured, the spans go nowhere and cost almost nothing.

Attributes of the run span: ``akad.run_id``, ``akad.contract``,
``akad.contract_version``, ``akad.status``, ``akad.duration_ms``,
``akad.row_count`` and ``akad.clauses.<status>`` (``pass``, ``fail``,
``warn``, ``error``, ``skipped``). Attributes of each clause event:
``akad.clause.type``, ``akad.clause.target``, ``akad.clause.status`` and
``akad.clause.rule_id`` (the last two only when set). Spans and events carry
names from the contract and counts, never data values or messages, so they
need no redaction. A ``BREACH`` or ``ERROR`` run sets the span status to
``ERROR``; a gate that raises records the exception on the span too.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from akad import __version__
from akad.engine import FrameInput
from akad.integrations._optional import import_optional
from akad.models.contract import DataContract
from akad.models.result import OverallStatus, ValidationResult
from akad.sdk import DataContractError, DataContractValidator

trace = import_optional(
    "opentelemetry.trace",
    feature="akad.integrations.otel",
    install='Install the OpenTelemetry API: pip install "akad-framework[otel]".',
)

SPAN_NAME = "akad.validate"
EVENT_NAME = "akad.clause"


def get_tracer() -> Any:
    """Akad's tracer from the global tracer provider."""
    return trace.get_tracer("akad", __version__)


def record_result(span: Any, result: ValidationResult, *, clause_events: bool = True) -> None:
    """Set *result*'s attributes on *span* and, with *clause_events*, add
    one ``akad.clause`` event per clause. For a run you traced yourself."""
    attributes: dict[str, Any] = {
        "akad.run_id": result.run_id,
        "akad.contract": result.contract_name,
        "akad.contract_version": result.contract_version,
        "akad.status": OverallStatus(result.overall_status).value,
        "akad.duration_ms": result.duration_ms,
        "akad.row_count": result.row_count,
    }
    for status, count in result.clause_counts.items():
        attributes[f"akad.clauses.{status.lower()}"] = count
    span.set_attributes({k: v for k, v in attributes.items() if v is not None})
    if clause_events:
        for clause in result.clause_results:
            event = {
                "akad.clause.type": clause.clause_type,
                "akad.clause.target": clause.clause_target,
                "akad.clause.status": str(clause.status),
                "akad.clause.rule_id": clause.rule_id,
            }
            span.add_event(EVENT_NAME, {k: v for k, v in event.items() if v is not None})
    if result.overall_status != OverallStatus.COMPLIANT:
        span.set_status(trace.Status(trace.StatusCode.ERROR, f"Akad run {result.overall_status}"))


def traced_validate(
    validator: DataContractValidator | DataContract | str | Path,
    data: FrameInput | None = None,
    *,
    datasets: dict[str, FrameInput] | None = None,
    tracer: Any = None,
    clause_events: bool = True,
    **validator_kwargs: Any,
) -> ValidationResult:
    """Run a validation inside an ``akad.validate`` span and return the result.

    *validator* is a :class:`akad.DataContractValidator`, or a contract
    (path or :class:`~akad.DataContract`) to build one from with
    *validator_kwargs* (``on_breach``, ``periods``, ``redact_values`` ...).
    Without *data* the dataset is read from storage
    (:meth:`~akad.DataContractValidator.validate`); with it, *data* and
    *datasets* are validated in memory
    (:meth:`~akad.DataContractValidator.validate_dataframe`).

    The gates apply as usual: when the validator raises
    :class:`akad.DataContractError`, the span still gets the run's
    attributes, records the exception, and the exception propagates.
    *tracer* defaults to Akad's tracer from the global provider.
    """
    if not isinstance(validator, DataContractValidator):
        if isinstance(validator, DataContract):
            validator = DataContractValidator(contract=validator, **validator_kwargs)
        else:
            validator = DataContractValidator(contract_path=validator, **validator_kwargs)
    elif validator_kwargs:
        raise TypeError("validator_kwargs are for building a validator; pass them to DataContractValidator instead.")
    with (tracer or get_tracer()).start_as_current_span(SPAN_NAME) as span:
        try:
            if data is None:
                result = validator.validate()
            else:
                result = validator.validate_dataframe(data, datasets=datasets)
        except DataContractError as exc:
            record_result(span, exc.result, clause_events=clause_events)
            raise
        record_result(span, result, clause_events=clause_events)
    return result
