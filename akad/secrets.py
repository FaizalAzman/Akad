"""Secret interpolation and result redaction helpers."""
from __future__ import annotations

import os
import re
from dataclasses import replace

from akad.models.result import ClauseResult, ClauseStatus, ValidationResult

_ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def resolve_env_vars(value: str) -> str:
    """Substitute ``${VAR_NAME}`` placeholders from ``os.environ``.

    Raises :exc:`ValueError` if any referenced environment variable is unset.
    """
    missing: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        var = match.group(1)
        val = os.environ.get(var)
        if val is None:
            missing.append(var)
            return match.group(0)
        return val

    resolved = _ENV_VAR_PATTERN.sub(_replace, value)
    if missing:
        raise ValueError(f"Unset environment variable(s) referenced in contract: {', '.join(missing)}")
    return resolved


def should_redact() -> bool:
    """True when ``AKAD_REDACT_VALUES`` is truthy."""
    return os.environ.get("AKAD_REDACT_VALUES", "").lower() in ("1", "true", "yes")


REDACTED = "[REDACTED]"


def _target(c: ClauseResult) -> str:
    return f' on "{c.clause_target}"' if c.clause_target else ""


def _redact_error_message(message: str) -> str:
    """Keep Akad's own prefix of a run-level error ("Failed to read dataset")
    and drop the exception text after it, which can quote data."""
    prefix, sep, _ = message.partition(": ")
    return f"{prefix}: {REDACTED}" if sep else REDACTED


def _redact_clause(c: ClauseResult) -> ClauseResult:
    keys = (
        [dict.fromkeys(row, REDACTED) for row in c.violating_keys]
        if c.violating_keys is not None
        else None
    )
    if c.status == ClauseStatus.FAIL:
        # Failure messages repeat the observed value ("min value -250.0 is
        # below 0.01"), so they are rebuilt from the parts the contract gives.
        message = f"{c.clause_type}{_target(c)} failed: expected {c.expected} (observed values redacted)"
        return replace(c, observed=REDACTED, message=message, violating_keys=keys)
    if c.status == ClauseStatus.ERROR:
        # Error text is often an exception message, which can quote cell values.
        message = f"{c.clause_type}{_target(c)} could not be evaluated (details redacted)"
        return replace(c, observed=REDACTED, message=message, violating_keys=keys)
    return replace(c, violating_keys=keys)


def redact_result(result: ValidationResult) -> ValidationResult:
    """Return a copy of *result* that carries no values read from the data.

    Violating keys, the observed values and messages of failed clauses, and
    the exception text of errored clauses and of a run-level error are masked.
    What the contract itself says stays: clause type and target, the expected
    value, rule id and source clauses. *result* is not changed, so the full
    detail stays available inside the process.
    """
    error_message = (
        _redact_error_message(result.error_message) if result.error_message is not None else None
    )
    return replace(
        result,
        clause_results=[_redact_clause(c) for c in result.clause_results],
        error_message=error_message,
    )
