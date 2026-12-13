"""Dagster: an asset check that validates a contract.

::

    from akad.integrations.dagster import akad_asset_check

    orders_contract = akad_asset_check(orders, "contracts/orders.yaml", blocking=True)

    defs = dg.Definitions(assets=[orders], asset_checks=[orders_contract])

The check reads the dataset the contract describes (or *location*) and
reports an :class:`dagster.AssetCheckResult`: ``passed`` when every clause
passed, the severity from the contract's gates, and the run's counts as
metadata. Akad does not install Dagster (there is no ``[dagster]`` extra):
add Akad to the environment that already runs Dagster (1.7 or later).
Importing this module without Dagster raises :class:`ImportError` saying so.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from akad.contract_loader import load_contract
from akad.engine import validate
from akad.integrations._common import Gate, clause_name, gates, is_errored, outbound, with_location
from akad.integrations._optional import import_optional
from akad.models.contract import DataContract
from akad.models.result import ClauseStatus, OverallStatus, ValidationResult
from akad.secrets import RedactMode, redaction_scope

dg = import_optional(
    "dagster",
    feature="akad.integrations.dagster (akad_asset_check)",
    install="Akad has no Dagster extra: install Dagster 1.7 or later (pip install dagster), "
    "then Akad into the same environment.",
)

_NAMED = 20  # clauses named in the "clauses_not_passed" metadata entry


def akad_asset_check(
    asset: Any,
    contract_path: str | Path | None = None,
    *,
    contract: DataContract | None = None,
    name: str = "akad_contract",
    description: str | None = None,
    location: str | None = None,
    periods: str | None = None,
    blocking: bool = False,
    on_breach: Gate | None = None,
    on_error: Gate | None = None,
    fail_on_skipped: bool = False,
    max_keys: int = 20,
    strict: bool = True,
    redact_values: bool | RedactMode | None = None,
) -> Any:
    """An asset check on *asset* (an asset definition, key or key string)
    that validates *contract_path* (or a loaded *contract*).

    The contract is loaded now, so a broken contract fails when the code
    location loads, not when the check runs. Each run reads the contract's
    dataset, or *location* when given, for the *periods* months (all by
    default), and returns an :class:`dagster.AssetCheckResult`:

    - ``passed`` is true when no clause failed, warned or errored (and the
      run is ``COMPLIANT``);
    - ``severity`` is ``ERROR`` when the gate that the run tripped is
      ``"fail"`` (``on_breach`` for a breach, ``on_error`` for an evaluation
      error) and ``WARN`` otherwise; a run whose only failures are ``WARN``
      clauses (checks set to ``on_fail: warn``) is ``WARN``. *on_breach*
      and *on_error* override the contract's settings; ``None`` follows it.
      With *blocking*, an ``ERROR`` result stops downstream assets;
    - ``metadata`` holds the run id, contract name and version, overall
      status, duration, row count, the clause counts per status and the
      names of the clauses that did not pass (never data values).

    The check never raises for a breach or an evaluation error: Dagster
    shows the result instead. *name* is the check's name (unique per asset).
    Redaction (*redact_values*: ``True``/``"all"``, ``"classified"``,
    ``False``/``"none"``; ``AKAD_REDACT_VALUES`` when ``None``) covers Akad's
    log records during the run and the ``error_message`` metadata entry.
    """
    if contract_path is not None and contract is None:
        contract = load_contract(contract_path, strict=strict)
    elif contract is None or contract_path is not None:
        raise ValueError("akad_asset_check needs either contract_path or contract, not both.")
    loaded = with_location(contract, location)
    breach_gate, error_gate = gates(loaded, on_breach, on_error)
    text = description or f'Akad data contract "{loaded.metadata.name}" {loaded.metadata.version}'

    @dg.asset_check(asset=asset, name=name, description=text, blocking=blocking)
    def _akad_check(context):  # type: ignore[no-untyped-def]  # noqa: ARG001 - Dagster passes the context
        with redaction_scope(redact_values):
            result = validate(
                loaded, periods=periods or None, max_keys=max_keys, fail_on_skipped=fail_on_skipped,
            )
        return check_result(outbound(result, redact_values, loaded), on_breach=breach_gate, on_error=error_gate)

    return _akad_check


def check_outcome(result: ValidationResult, *, on_breach: Gate, on_error: Gate) -> tuple[bool, str]:
    """``(passed, severity)`` of *result*, severity ``"ERROR"`` or ``"WARN"``
    (see :func:`akad_asset_check`)."""
    breached = result.overall_status == OverallStatus.BREACH
    errored = is_errored(result)
    if breached or errored:
        blocking = (breached and on_breach == "fail") or (errored and on_error == "fail")
        return False, "ERROR" if blocking else "WARN"
    if result.warned_clauses:
        return False, "WARN"
    return True, "ERROR"


def check_metadata(result: ValidationResult) -> dict[str, Any]:
    """The metadata of the check result: plain strings and numbers."""
    data: dict[str, Any] = {
        "run_id": result.run_id,
        "contract": result.contract_name,
        "contract_version": result.contract_version,
        "status": OverallStatus(result.overall_status).value,
        "duration_ms": result.duration_ms,
        "row_count": result.row_count,
    }
    for status, count in result.clause_counts.items():
        data[f"clauses_{status.lower()}"] = count
    not_passed = [c for c in result.clause_results if c.status != ClauseStatus.PASS]
    if not_passed:
        names = [f"{ClauseStatus(c.status).value} {clause_name(c)}" for c in not_passed[:_NAMED]]
        if len(not_passed) > _NAMED:
            names.append(f"and {len(not_passed) - _NAMED} more")
        data["clauses_not_passed"] = "\n".join(names)
    if result.error_message:
        data["error_message"] = result.error_message
    return {key: value for key, value in data.items() if value is not None}


def check_result(result: ValidationResult, *, on_breach: Gate, on_error: Gate) -> Any:
    """*result* as an :class:`dagster.AssetCheckResult` (pass a redacted
    result to keep data values out of ``error_message``)."""
    passed, severity = check_outcome(result, on_breach=on_breach, on_error=on_error)
    return dg.AssetCheckResult(
        passed=passed,
        severity=getattr(dg.AssetCheckSeverity, severity),
        metadata=check_metadata(result),
    )
