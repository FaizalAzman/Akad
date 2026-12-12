"""Secret interpolation and result redaction helpers."""
from __future__ import annotations

import os
import re
from dataclasses import replace

from akad.models.result import ClauseStatus, ValidationResult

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


def redact_result(result: ValidationResult) -> ValidationResult:
    """Return a copy of *result* with violating keys and observed breach values redacted."""
    redacted_clauses = []
    for c in result.clause_results:
        redacted_keys = (
            [dict.fromkeys(row, "[REDACTED]") for row in c.violating_keys]
            if c.violating_keys is not None
            else None
        )
        observed = "[REDACTED]" if c.status == ClauseStatus.FAIL else c.observed
        redacted_clauses.append(replace(c, observed=observed, violating_keys=redacted_keys))
    return replace(result, clause_results=redacted_clauses)
