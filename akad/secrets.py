"""Secret interpolation and result redaction helpers."""
from __future__ import annotations

import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import Any, NamedTuple

from akad.models.result import ClauseResult, ClauseStatus, ValidationResult
from akad.policy import POLICY_REFUSAL, SecurityPolicy, current_policy
from akad.result_schema import BUILTIN_CLAUSE_TYPES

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


SAFE_OBSERVED_KEYS = frozenset({
    "present", "dtype", "nulls", "count", "total", "percentage", "rows",
    "previous_rows", "current_rows", "earlier_rows", "violating_keys", "violating_rows", "total_rows", "reason",
    "metric", "non_null", "outside",
})
"""Keys of a built-in clause's ``observed`` object whose values are counts,
shares, dtypes or Akad's own words, never values read from the data. Under
redaction they stay in PASS and SKIPPED clauses of the built-in clause types
(:data:`akad.result_schema.BUILTIN_CLAUSE_TYPES`); every other non-empty value
there is masked (see the "Result format" docs page)."""


def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, list | tuple | dict | set | str) and not value)


def _mask_observed(clause_type: str, observed: Any) -> Any:
    """*observed* of a PASS or SKIPPED clause with every value that may come
    from the data replaced by :data:`REDACTED`: in the object of a built-in
    clause type, the values of keys outside :data:`SAFE_OBSERVED_KEYS`; any
    other non-empty value whole (a custom validator's keys mean what it likes)."""
    if clause_type in BUILTIN_CLAUSE_TYPES and isinstance(observed, Mapping):
        return {
            k: v if k in SAFE_OBSERVED_KEYS or _is_empty(v) else REDACTED for k, v in observed.items()
        }
    return observed if _is_empty(observed) else REDACTED


def describe_expected(expected: Any) -> str:
    """*expected* as text for a message: ``min=0.0``, ``violating_keys=0, assertion=amount > 0``."""
    if isinstance(expected, Mapping) and expected:
        return ", ".join(f"{k}={v}" for k, v in expected.items())
    return str(expected)


def _redact_clause(c: ClauseResult) -> ClauseResult:
    keys = (
        [dict.fromkeys(row, REDACTED) for row in c.violating_keys]
        if c.violating_keys is not None
        else None
    )
    if c.status in (ClauseStatus.FAIL, ClauseStatus.WARN):
        # Failure messages repeat the observed value ("min value -250.0 is
        # below 0.01"), so they are rebuilt from the parts the contract gives.
        # A WARN clause is a failure too (of a check set to on_fail: warn).
        verb = "failed" if c.status == ClauseStatus.FAIL else "failed (on_fail: warn)"
        message = (
            f"{c.clause_type}{_target(c)} {verb}: expected {describe_expected(c.expected)} "
            "(observed values redacted)"
        )
        return replace(c, observed=REDACTED, message=message, violating_keys=keys)
    if c.status == ClauseStatus.ERROR:
        # Error text is often an exception message, which can quote cell values.
        message = f"{c.clause_type}{_target(c)} could not be evaluated (details redacted)"
        return replace(c, observed=REDACTED, message=message, violating_keys=keys)
    observed = _mask_observed(c.clause_type, c.observed)
    message = c.message
    if observed != c.observed and c.message:
        # The message names what was masked (a period, a value): rebuild it.
        reason = c.observed.get("reason") if isinstance(c.observed, Mapping) else None
        detail = f": {reason}" if isinstance(reason, str) and reason else ""
        verb = "skipped" if c.status == ClauseStatus.SKIPPED else "passed"
        message = f"{c.clause_type}{_target(c)} {verb}{detail} (details redacted)"
    return replace(c, observed=observed, message=message, violating_keys=keys)


def redact_result(result: ValidationResult) -> ValidationResult:
    """Return a copy of *result* that carries no values read from the data.

    Masked: violating keys; the whole ``observed`` value and the message of
    failed, warned (WARN) and errored clauses (a failed clause's message is rebuilt from the
    contract, an errored clause's exception text is dropped); in passed and
    skipped clauses, every ``observed`` value that may come from the data (a
    column minimum, a timestamp, a period; see :data:`SAFE_OBSERVED_KEYS`),
    and a message that would repeat it; the exception text of a run-level
    error. What the contract itself says stays: clause type and target,
    ``expected``, rule id and source clauses. *result* is not changed, so the full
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
