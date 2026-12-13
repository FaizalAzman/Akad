"""Test helpers: check a frame against a contract in one line of a test.

::

    from akad.testing import assert_contract

    def test_orders_meet_their_contract():
        assert_contract(orders_df, "contracts/orders.yaml")

With Akad installed, pytest also offers the function as the fixture
``akad_assert_contract`` (no import needed). Neither needs pytest: the helper
only raises :class:`AssertionError`, so it works under any test runner.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from akad.contract_loader import load_contract
from akad.engine import FrameInput, validate_dataframe
from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus, ValidationResult
from akad.secrets import RedactMode, describe_expected, redact_result, redaction_mode, redaction_scope

#: Clauses listed in a failure message; the rest are counted.
MAX_LISTED = 50

# Order of the clauses in the message: what failed the assertion first.
_ORDER = (ClauseStatus.FAIL, ClauseStatus.ERROR, ClauseStatus.SKIPPED, ClauseStatus.WARN)


def assert_contract(
    data: FrameInput,
    contract: str | Path | DataContract,
    *,
    fail_on_warn: bool = False,
    redact_values: bool | RedactMode | None = None,
    strict: bool = True,
    **validate_kwargs: Any,
) -> ValidationResult:
    """Validate *data* against *contract* and raise :class:`AssertionError`
    unless it complies.

    *data* is anything :func:`akad.validate_dataframe` takes (a pandas
    DataFrame, a PyArrow Table or RecordBatch, a Polars DataFrame or
    LazyFrame). *contract* is a contract file path or a loaded
    :class:`~akad.DataContract`; a path is loaded with *strict* (unknown keys
    are an error by default). *validate_kwargs* go to
    :func:`akad.validate_dataframe` unchanged: ``datasets``, ``periods``,
    ``max_keys``, ``fail_on_skipped``, ``rule_limits``, ``extra_validators``,
    ``reader_last_modified`` ...

    The assertion fails when the run is a ``BREACH`` or an ``ERROR``, or
    when any clause errored. Clauses that failed a check set to
    ``on_fail: warn`` (``WARN``) do not fail it unless *fail_on_warn* is
    true; they are listed in the message either way. The contract's
    ``on_breach`` and ``on_error`` do not matter here: a test asserts that
    the data complies.

    The message names the contract, the run id and the clause counts, then
    one line per clause that did not pass, with its message. With redaction
    on (*redact_values* ``True``/``"all"`` or ``"classified"``, or
    ``AKAD_REDACT_VALUES`` when it is ``None``) the message is built from the
    result redacted in that mode (see :func:`akad.redact_result`).

    Returns the full (unredacted) result when the assertion holds.
    """
    __tracebackhide__ = True  # pytest shows the caller's line, not this one
    loaded = contract if isinstance(contract, DataContract) else load_contract(contract, strict=strict)
    with redaction_scope(redact_values):
        result = validate_dataframe(data, loaded, **validate_kwargs)
        mode = redaction_mode()
    if not _holds(result, fail_on_warn=fail_on_warn):
        raise AssertionError(failure_message(redact_result(result, mode=mode, contract=loaded)))
    return result


def _holds(result: ValidationResult, *, fail_on_warn: bool) -> bool:
    if result.overall_status != OverallStatus.COMPLIANT or result.errored_clauses:
        return False
    return not (fail_on_warn and result.warned_clauses)


def failure_message(result: ValidationResult) -> str:
    """The text :func:`assert_contract` raises for *result*, as it is (pass
    a redacted result to keep data values out)::

        Contract "orders" 1.0.0: BREACH (run_id 3f2c...)
        2 failed, 0 errored, 1 warned, 0 skipped, 9 passed
          FAIL    quality.min_value(amount): min value -5.0 is below 0
          FAIL    business_rule(positive_total): 3 row(s) violate total > 0
          WARN    quality.null_percentage(note): 12.5% nulls, above 10%
    """
    counts = result.clause_counts
    lines = [
        f'Contract "{result.contract_name}" {result.contract_version}: '
        f"{OverallStatus(result.overall_status).value} (run_id {result.run_id})",
        f"{counts['FAIL']} failed, {counts['ERROR']} errored, {counts['WARN']} warned, "
        f"{counts['SKIPPED']} skipped, {counts['PASS']} passed",
    ]
    if result.error_message:
        lines.append(f"  run error: {result.error_message}")
    listed = [c for status in _ORDER for c in result.clause_results if c.status == status]
    lines += [_clause_line(c) for c in listed[:MAX_LISTED]]
    if len(listed) > MAX_LISTED:
        lines.append(f"  ... and {len(listed) - MAX_LISTED} more clause(s) that did not pass")
    return "\n".join(lines)


def _clause_line(clause: ClauseResult) -> str:
    name = f"{clause.clause_type}({clause.clause_target})" if clause.clause_target else clause.clause_type
    detail = clause.message or f"expected {describe_expected(clause.expected)}"
    detail = detail.replace("\n", "\n" + " " * 10)
    return f"  {ClauseStatus(clause.status).value:<7} {name}: {detail}"
