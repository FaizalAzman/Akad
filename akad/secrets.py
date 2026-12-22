"""Secret interpolation and result redaction helpers.

Redaction has three modes (:data:`RedactMode`): ``all`` masks every value read
from the data, ``classified`` only values of columns the contract classifies
``pii`` or ``confidential``, ``none`` nothing. :func:`redaction_mode` gives the
mode in effect; :func:`sensitive_columns`, :func:`is_sensitive_column` and
:func:`should_mask_column` tell code that writes data values out (an export,
a notification) which columns it must mask.
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from akad.models.result import ClauseResult, ClauseStatus, ValidationResult
from akad.policy import POLICY_REFUSAL, SecurityPolicy, current_policy
from akad.result_schema import BUILTIN_CLAUSE_TYPES

if TYPE_CHECKING:
    from akad.models.contract import DataContract, RuleMeta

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


# ─── Redaction mode ──────────────────────────────────────────────────────────

RedactMode = Literal["all", "classified", "none"]
"""What redaction masks.

- ``all``: every value read from the data (what ``redact_values=True`` has
  always done).
- ``classified``: only values of columns the contract classifies ``pii`` or
  ``confidential`` (see :func:`sensitive_columns`), and whatever Akad cannot
  tie to a column; other values stay for diagnosis.
- ``none``: nothing (the default).
"""

REDACT_MODES: tuple[RedactMode, ...] = ("all", "classified", "none")
ENV_REDACT = "AKAD_REDACT_VALUES"
_ON = frozenset({"1", "true", "yes", "on"})
_OFF = frozenset({"", "0", "false", "no", "off"})


def parse_redact_mode(value: bool | str | None) -> RedactMode | None:
    """*value* as a :data:`RedactMode`, or None for None.

    ``True`` and ``1`` / ``true`` / ``yes`` / ``on`` mean ``all``; ``False``
    and ``0`` / ``false`` / ``no`` / ``off`` / ``""`` mean ``none`` (the old
    on/off switch). Raises :exc:`ValueError` for anything else.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return "all" if value else "none"
    text = str(value).strip().lower()
    if text == "all" or text in _ON:
        return "all"
    if text == "none" or text in _OFF:
        return "none"
    if text == "classified":
        return "classified"
    raise ValueError(
        f"Unknown redaction mode {value!r}: use all, classified or none (true and false also work)"
    )


def _env_mode() -> RedactMode:
    """The mode ``AKAD_REDACT_VALUES`` sets. An unrecognised value means
    ``all``, so a typo cannot turn redaction off."""
    try:
        return parse_redact_mode(os.environ.get(ENV_REDACT, "")) or "none"
    except ValueError:
        return "all"


# Set by DataContractValidator for the length of a run, so that code which
# cannot see its ``redact_values`` argument (engine logging) still honours it.
_REDACT_OVERRIDE: ContextVar[RedactMode | None] = ContextVar("akad_redact_override", default=None)


def redaction_mode() -> RedactMode:
    """The :data:`RedactMode` in effect.

    Inside :func:`redaction_scope` the scope's mode wins; otherwise it comes
    from ``AKAD_REDACT_VALUES`` (``all``, ``classified``, ``none``, or the
    old ``1`` / ``true`` / ``yes`` for ``all``; unset means ``none``).
    """
    override = _REDACT_OVERRIDE.get()
    return override if override is not None else _env_mode()


def should_redact() -> bool:
    """True when any redaction is on (:func:`redaction_mode` is not ``none``).

    Under ``classified`` this is True too; use :func:`redaction_mode` (or
    :func:`should_mask_column`) to tell what is masked.
    """
    return redaction_mode() != "none"


@contextmanager
def redaction_scope(mode: bool | str | None) -> Iterator[None]:
    """Make :func:`redaction_mode` return *mode* inside the block.

    *mode* is a :data:`RedactMode` or the old switch (``True`` = ``all``,
    ``False`` = ``none``); ``None`` leaves the decision to
    ``AKAD_REDACT_VALUES``. Used by :class:`~akad.sdk.DataContractValidator`
    so that ``redact_values=`` also covers what the engine logs during the run.
    """
    token = _REDACT_OVERRIDE.set(parse_redact_mode(mode))
    try:
        yield
    finally:
        _REDACT_OVERRIDE.reset(token)


# ─── Column classification ───────────────────────────────────────────────────

SENSITIVE_CLASSIFICATIONS = frozenset({"pii", "confidential"})
"""The column classifications masked under ``redact: classified``."""


def sensitive_columns(contract: DataContract | None) -> frozenset[str]:
    """The names of the schema columns of *contract* classified ``pii`` or
    ``confidential``, as the contract writes them. Empty without a contract
    or schema.

    Classification is by column name: :func:`is_sensitive_column` also
    matches the name in another case and in the other datasets of the
    contract, since SQL rules refer to columns that way.
    """
    if contract is None or contract.schema_ is None:
        return frozenset()
    return frozenset(
        c.name for c in contract.schema_.columns if c.classification in SENSITIVE_CLASSIFICATIONS
    )


def _folded(names: Iterable[str]) -> frozenset[str]:
    return frozenset(n.casefold() for n in names)


def is_sensitive_column(contract: DataContract | None, name: str) -> bool:
    """True if *name* is a column *contract* classifies ``pii`` or
    ``confidential``. The comparison ignores case (DuckDB does), and a
    dataset prefix (``customers.email``) is ignored too."""
    folded = _folded(sensitive_columns(contract))
    return name.casefold() in folded or name.rpartition(".")[2].casefold() in folded


def should_mask_column(contract: DataContract | None, name: str, mode: RedactMode | None = None) -> bool:
    """True if raw values of column *name* must be masked before they leave
    the process under *mode* (default: :func:`redaction_mode`): always under
    ``all``, never under ``none``, and under ``classified`` when
    :func:`is_sensitive_column` says so. For code that writes data values
    out (exports, notifications) and must honour the redaction mode."""
    mode = mode or redaction_mode()
    if mode == "all":
        return True
    if mode == "none":
        return False
    return is_sensitive_column(contract, name)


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


def redact_error_message(message: str, contract: DataContract | None = None) -> str:
    """*message* with its exception text masked when the redaction mode in
    effect (:func:`redaction_mode`) masks it, unchanged otherwise. Under
    ``classified`` it is masked when *contract* classifies any column, since
    the exception text cannot be tied to one."""
    return _redact_error_message(message) if masks_untraceable_text(contract) else message


def masks_untraceable_text(contract: DataContract | None = None, mode: RedactMode | None = None) -> bool:
    """True if text that may quote any value of the data and cannot be tied
    to a column (a run-level error, a callback's exception) must be masked
    under *mode* (default: :func:`redaction_mode`): under ``all`` always,
    under ``classified`` when *contract* classifies any column (or is None)."""
    mode = mode or redaction_mode()
    if mode == "all":
        return True
    if mode == "none":
        return False
    return contract is None or bool(sensitive_columns(contract))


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


# ─── Which columns a clause can show values of ───────────────────────────────

_RULE_CLAUSE_TYPES = frozenset({
    "business_rule", "row_rule", "aggregate_rule", "reconciliation_rule", "temporal_rule", "transition_rule",
})
# Their observed holds column names or a count, never a cell value.
_NAME_ONLY_CLAUSE_TYPES = frozenset({"schema.no_extra_columns", "schema.duplicate_columns"})


def _rule_columns(rule: RuleMeta, contract: DataContract) -> set[str] | None:
    """Every column a rule's clause can show values of (its expression,
    keys and override column, and the period column and ``periods.keys``,
    which give the default key of a SQL rule), or None if unknown."""
    from akad.models.contract import BusinessRule
    from akad.read_plan import rule_names
    from akad.rules.business_expr import referenced_columns

    names: set[str] | None
    if isinstance(rule, BusinessRule):
        names = referenced_columns(rule.expression)
        if names is not None:
            names |= set(rule.key or [])
    else:
        names = rule_names(rule)
    if names is None:
        return None
    if rule.override_column:
        names.add(rule.override_column)
    if contract.periods is not None:
        names.add(contract.periods.column)
        names.update(c for cols in contract.periods.keys.values() for c in cols)
    return names


def clause_columns(c: ClauseResult, contract: DataContract) -> set[str] | None:
    """The columns of *contract*'s datasets whose values clause *c* can show
    (in ``observed``, ``message`` or ``violating_keys``), or None when Akad
    cannot tell: a custom validator's clause, a validator or rule context
    that raised, a rule whose expression does not parse."""
    kind = c.clause_type
    base = kind.removesuffix(".error")
    if c.rule_id is not None or base in _RULE_CLAUSE_TYPES:
        name = c.rule_id or c.clause_target
        rule = next((r for _, r in contract.all_rules if r.name == name), None)
        return None if rule is None else _rule_columns(rule, contract)
    if kind in _NAME_ONLY_CLAUSE_TYPES:
        return set()
    if kind == "schema.file_schema":
        # Names its column and files, whose paths hold hive partition values.
        files = c.observed.get("files", []) if isinstance(c.observed, Mapping) else []
        keys = {part.partition("=")[0] for f in files for part in str(f).split("/") if "=" in part}
        return keys if c.clause_target is None else {*keys, c.clause_target, c.clause_target.rpartition(".")[2]}
    if kind.startswith(("schema.", "quality.", "distribution.")) or kind in ("quality", "distribution"):
        return {c.clause_target} if c.clause_target else None
    if kind == "freshness":
        return {c.clause_target} if c.clause_target else set()   # no column: the file's age
    if kind.startswith("volume."):
        return {contract.periods.column} if contract.periods is not None else set()
    if kind in ("periods", "periods.missing") and c.clause_target:
        return {c.clause_target.rpartition(".")[2]}
    return None


def _is_sensitive_clause(c: ClauseResult, contract: DataContract, sensitive: frozenset[str]) -> bool:
    columns = clause_columns(c, contract)
    return columns is None or not _folded(columns).isdisjoint(sensitive)


def masks_clause(c: ClauseResult, contract: DataContract | None, mode: RedactMode | None = None) -> bool:
    """True if *mode* (default: :func:`redaction_mode`) masks what clause *c*
    says about the data, as :func:`redact_result` does: always under ``all``,
    never under ``none``; under ``classified`` when *c* may show a value of a
    column *contract* classifies ``pii`` or ``confidential``, or cannot be tied
    to columns (and always without *contract*)."""
    mode = mode or redaction_mode()
    if mode != "classified":
        return mode == "all"
    if contract is None:
        return True
    sensitive = _folded(sensitive_columns(contract))
    return bool(sensitive) and _is_sensitive_clause(c, contract, sensitive)


def _mask_sensitive_keys(c: ClauseResult, sensitive: frozenset[str]) -> ClauseResult:
    """*c* with the values of sensitive key columns in ``violating_keys`` masked."""
    if not c.violating_keys:
        return c

    def masked(column: str) -> bool:
        return column.casefold() in sensitive or column.rpartition(".")[2].casefold() in sensitive

    keys = [{k: REDACTED if masked(str(k)) else v for k, v in row.items()} for row in c.violating_keys]
    return c if keys == c.violating_keys else replace(c, violating_keys=keys)


def redact_result(
    result: ValidationResult,
    *,
    mode: RedactMode | bool = "all",
    contract: DataContract | None = None,
) -> ValidationResult:
    """Return a copy of *result* without the values read from the data that
    *mode* masks.

    ``mode="all"`` (the default) masks every value read from the data:
    violating keys; the whole ``observed`` value and the message of failed,
    warned (WARN) and errored clauses (a failed clause's message is rebuilt
    from the contract, an errored clause's exception text is dropped); in
    passed and skipped clauses, every ``observed`` value that may come from
    the data (a column minimum, a timestamp, a period; see
    :data:`SAFE_OBSERVED_KEYS`), and a message that would repeat it; the
    exception text of a run-level error. What the contract itself says stays:
    clause type and target, ``expected``, rule id and source clauses.

    ``mode="classified"`` masks in the same way only what may come from the
    columns *contract* classifies ``pii`` or ``confidential``: every clause
    on such a column, or of a rule that refers to one (in an expression, a
    key, a measure); the values of such columns in any clause's
    ``violating_keys``; and, failing closed, every clause Akad cannot tie to
    columns (see :func:`clause_columns`) and the run-level error, as soon as
    one column is classified. Without *contract* it masks like ``all``.

    ``mode="none"`` (or ``False``) returns *result* as it is. *result* is
    never changed, so the full detail stays available inside the process.
    """
    resolved = parse_redact_mode(mode) or "all"
    if resolved == "none":
        return result
    if resolved == "classified" and contract is not None:
        sensitive = _folded(sensitive_columns(contract))
        if not sensitive:
            return result
        clauses = [
            _redact_clause(c) if _is_sensitive_clause(c, contract, sensitive) else _mask_sensitive_keys(c, sensitive)
            for c in result.clause_results
        ]
    else:
        clauses = [_redact_clause(c) for c in result.clause_results]
    error_message = (
        _redact_error_message(result.error_message) if result.error_message is not None else None
    )
    return replace(result, clause_results=clauses, error_message=error_message)
