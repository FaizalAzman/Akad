"""Pieces the orchestrator adapters share."""
from __future__ import annotations

from typing import Literal

from akad.models.contract import DataContract
from akad.models.result import ClauseResult, OverallStatus, ValidationResult
from akad.secrets import RedactMode, parse_redact_mode, redact_result, redaction_mode

Gate = Literal["warn", "fail"]


def with_location(contract: DataContract, location: str | None) -> DataContract:
    """*contract* reading *location* instead of its ``dataset.location``
    (unchanged when *location* is empty). The security policy still checks
    the location when the dataset is read."""
    if not location:
        return contract
    return contract.model_copy(update={"dataset": contract.dataset.model_copy(update={"location": location})})


def gates(contract: DataContract, on_breach: Gate | None, on_error: Gate | None) -> tuple[Gate, Gate]:
    """The effective ``(on_breach, on_error)``, resolved as
    :class:`akad.DataContractValidator` does: the argument, else the
    contract's setting; ``on_error`` falls back to ``on_breach``."""
    breach: Gate = on_breach or contract.on_breach
    error: Gate = on_error or contract.on_error or breach
    return breach, error


def outbound(
    result: ValidationResult, redact_values: bool | RedactMode | None, contract: DataContract,
) -> ValidationResult:
    """*result* as it may leave the process: redacted in the redaction mode
    (*redact_values*, or ``AKAD_REDACT_VALUES`` when it is ``None``), as
    :class:`akad.DataContractValidator` redacts what it sends out."""
    mode = parse_redact_mode(redact_values)
    return redact_result(result, mode=mode if mode is not None else redaction_mode(), contract=contract)


def is_errored(result: ValidationResult) -> bool:
    return result.overall_status == OverallStatus.ERROR or bool(result.errored_clauses)


def clause_name(clause: ClauseResult) -> str:
    """``quality.min_value(amount)``: type and target, never data."""
    return f"{clause.clause_type}({clause.clause_target})" if clause.clause_target else clause.clause_type
