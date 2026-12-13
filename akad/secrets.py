"""Secret interpolation and result redaction helpers."""
from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import NamedTuple

from akad.models.result import ClauseResult, ClauseStatus, ValidationResult
from akad.policy import POLICY_REFUSAL, SecurityPolicy, current_policy

_ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def resolve_env_vars(
    value: str,
    policy: SecurityPolicy | None = None,
    *,
    field_name: str = "dataset.connection_string",
) -> str:
    """Substitute ``${VAR_NAME}`` placeholders from ``os.environ``.

    Only names the operator's security policy allows are substituted
    (*policy*, by default :func:`akad.policy.current_policy`).

    Raises :exc:`akad.policy.SecurityPolicyError` naming any variable the
    policy does not allow, and :exc:`ValueError` if an allowed variable is unset.
    """
    return interpolate_env_vars(value, policy, field_name=field_name).value


class Interpolated(NamedTuple):
    """Result of :func:`interpolate_env_vars`."""

    value: str
    """The string with every placeholder replaced."""
    secrets: list[str]
    """The substituted values, for :func:`akad.policy.scrub`."""
    from_operator: list[bool]
    """Per character of *value*: True if it came from an environment variable
    (the operator), False if the contract wrote it."""


def interpolate_env_vars(
    value: str,
    policy: SecurityPolicy | None = None,
    *,
    field_name: str = "dataset.connection_string",
) -> Interpolated:
    """Like :func:`resolve_env_vars`, and also return the substituted values
    and which characters of the result came from them."""
    names = [m.group(1) for m in _ENV_VAR_PATTERN.finditer(value)]
    # Refused names are reported before unset ones, so a contract cannot
    # probe which variables exist on the worker.
    (policy or current_policy()).check_env_vars(names, field_name)

    missing: list[str] = []
    used: list[str] = []
    parts: list[str] = []
    from_operator: list[bool] = []
    pos = 0
    for match in _ENV_VAR_PATTERN.finditer(value):
        literal = value[pos:match.start()]
        parts.append(literal)
        from_operator += [False] * len(literal)
        val = os.environ.get(match.group(1))
        if val is None:
            missing.append(match.group(1))
            val = ""
        used.append(val)
        parts.append(val)
        from_operator += [True] * len(val)
        pos = match.end()
    parts.append(value[pos:])
    from_operator += [False] * (len(value) - pos)
    if missing:
        raise ValueError(f"Unset environment variable(s) referenced in contract: {', '.join(missing)}")
    return Interpolated("".join(parts), [u for u in used if u], from_operator)


# Set by DataContractValidator for the length of a run, so that code which
# cannot see its ``redact_values`` argument (engine logging) still honours it.
_REDACT_OVERRIDE: ContextVar[bool | None] = ContextVar("akad_redact_override", default=None)


def should_redact() -> bool:
    """True when redaction is on.

    Inside :func:`redaction_scope` the scope's setting wins; otherwise
    redaction is on when ``AKAD_REDACT_VALUES`` is ``1``, ``true`` or ``yes``.
    """
    override = _REDACT_OVERRIDE.get()
    if override is not None:
        return override
    return os.environ.get("AKAD_REDACT_VALUES", "").lower() in ("1", "true", "yes")


@contextmanager
def redaction_scope(enabled: bool | None) -> Iterator[None]:
    """Make :func:`should_redact` return *enabled* inside the block.

    ``None`` leaves the decision to ``AKAD_REDACT_VALUES``. Used by
    :class:`~akad.sdk.DataContractValidator` so that ``redact_values=`` also
    covers what the engine logs during the run.
    """
    token = _REDACT_OVERRIDE.set(enabled)
    try:
        yield
    finally:
        _REDACT_OVERRIDE.reset(token)


REDACTED = "[REDACTED]"


def _target(c: ClauseResult) -> str:
    return f' on "{c.clause_target}"' if c.clause_target else ""


def _redact_error_message(message: str) -> str:
    """Keep Akad's own prefix of a run-level error ("Failed to read dataset")
    and drop the exception text after it, which can quote data. A security
    policy refusal is kept whole: it quotes only the contract and the policy."""
    if message.startswith(f"{POLICY_REFUSAL}: "):
        return message
    prefix, sep, _ = message.partition(": ")
    return f"{prefix}: {REDACTED}" if sep else REDACTED


def redact_error_message(message: str) -> str:
    """*message* with its exception text masked when redaction is on
    (:func:`should_redact`), unchanged otherwise."""
    return _redact_error_message(message) if should_redact() else message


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
