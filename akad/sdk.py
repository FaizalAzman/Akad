from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from akad import engine as eng
from akad.contract_loader import load_contract
from akad.errors import AkadError
from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus, ValidationResult
from akad.policy import SecurityPolicy
from akad.run import log_fields
from akad.secrets import redact_result, redaction_scope, should_redact

log = logging.getLogger(__name__)


class DataContractValidator:
    """Main entry point for pipeline integration.

    Load a contract from a local YAML file or pass a :class:`DataContract` directly::

        DataContractValidator(contract_path="contracts/daily_sales.yaml").validate()

    *redact_values* turns redaction on (``True``) or off (``False``); ``None``
    follows ``AKAD_REDACT_VALUES``. With redaction on, everything that leaves
    the process carries no values read from the data: the result passed to
    *on_breach_callback*, :attr:`DataContractError.result` and its message,
    and Akad's log records. The result returned by :meth:`validate` and
    :meth:`validate_dataframe` stays unredacted, because the caller already
    holds the data; pass it through :func:`akad.secrets.redact_result` before
    printing or sending it anywhere.

    *strict* (default ``True``) makes unknown contract keys, usually typos,
    an error when loading from *contract_path*; ``False`` only warns about them.

    *policy* is the operator's :class:`~akad.policy.SecurityPolicy`: which
    environment variables, locations and connection options the contract may
    use. By default it is read from ``AKAD_*`` environment variables when
    :meth:`validate` runs.
    """

    def __init__(
        self,
        contract_path: str | Path | None = None,
        *,
        contract: DataContract | None = None,
        extra_validators: list | None = None,
        periods: str | tuple | None = None,   # months to check, e.g. "2023-12..2024-12"
        max_keys: int = 20,                   # violating keys reported per rule; 0 = all
        on_breach: Literal["warn", "fail"] | None = None,
        on_error: Literal["warn", "fail"] | None = None,
        fail_on_skipped: bool = False,
        strict: bool = True,
        redact_values: bool | None = None,
        on_breach_callback: Callable[[DataContract, ValidationResult], None] | None = None,
        policy: SecurityPolicy | None = None,
    ):
        if contract_path is not None and contract is not None:
            raise ValueError("Provide either contract_path or contract, not both.")
        if contract_path is not None:
            self.contract = load_contract(contract_path, strict=strict)
        elif contract is not None:
            self.contract = contract
        else:
            raise ValueError("One of contract_path or contract is required.")

        self.extra_validators   = extra_validators or []
        self.periods            = periods
        self.max_keys           = max_keys
        self._on_breach         = on_breach
        self._on_error          = on_error
        self.fail_on_skipped    = fail_on_skipped
        self._redact_values     = redact_values
        self._on_breach_callback = on_breach_callback
        self.policy             = policy

    @property
    def _redacting(self) -> bool:
        """True when this validator redacts: ``redact_values`` if given,
        otherwise ``AKAD_REDACT_VALUES``."""
        return self._redact_values if self._redact_values is not None else should_redact()

    def validate(self) -> ValidationResult:
        """Run validation against storage with breach/error gating.

        Clauses with status ``WARN`` (checks set to ``on_fail: warn``) never
        raise and never call *on_breach_callback*; they are logged as a
        warning. Returns the unredacted result even when redaction is on;
        see the class docstring.
        """
        with redaction_scope(self._redacting):
            if self.periods is None and self.max_keys == 20 and not self.fail_on_skipped:
                result = eng.validate(self.contract, self.extra_validators, policy=self.policy)
            else:
                result = eng.validate(
                    self.contract,
                    self.extra_validators,
                    periods=self.periods,
                    max_keys=self.max_keys,
                    fail_on_skipped=self.fail_on_skipped,
                    policy=self.policy,
                )
            return self._finalize(result)

    def validate_dataframe(
        self,
        df: eng.FrameInput,
        *,
        datasets: dict[str, eng.FrameInput] | None = None,
        reader_last_modified: float | None = None,
    ) -> ValidationResult:
        """Run the full gated validation lifecycle on an in-memory pandas DataFrame,
        PyArrow Table/RecordBatch, or Polars DataFrame/LazyFrame (see
        :func:`akad.engine.validate_dataframe`).

        Returns the unredacted result even when redaction is on; see the
        class docstring.
        """
        with redaction_scope(self._redacting):
            result = eng.validate_dataframe(
                df,
                self.contract,
                self.extra_validators,
                reader_last_modified=reader_last_modified,
                datasets=datasets,
                periods=self.periods,
                max_keys=self.max_keys,
                fail_on_skipped=self.fail_on_skipped,
            )
            return self._finalize(result)

    def _finalize(self, result: ValidationResult) -> ValidationResult:
        # run_id and duration_ms come from the engine, which started the run.
        extra = log_fields(result.run_id, result.contract_name, contract_version=result.contract_version)
        log.info(
            "Validation run_id=%s contract=%s status=%s duration_ms=%.2f",
            result.run_id,
            result.contract_name,
            result.overall_status.value,
            result.duration_ms or 0.0,
            extra={
                **extra,
                "akad_status": result.overall_status.value,
                "akad_duration_ms": result.duration_ms,
                "akad_clause_counts": result.clause_counts,
            },
        )

        warned = result.warned_clauses
        if warned:
            # Checks set to on_fail: warn never raise or make a breach; they
            # are logged so that they are seen. Clause names carry no data.
            log.warning(
                'Contract "%s": %d check(s) failed with on_fail: warn (not a breach): %s',
                result.contract_name,
                len(warned),
                _clause_names(warned),
                extra={**extra, "akad_warned_clauses": len(warned)},
            )

        redacting = self._redacting
        outbound = redact_result(result) if redacting else result

        if (result.is_breach or result.overall_status == OverallStatus.ERROR) and self._on_breach_callback:
            try:
                self._on_breach_callback(self.contract, outbound)
            except Exception as exc:
                if redacting:
                    # The exception text and traceback are the callback's own
                    # and can quote anything it touched: log the type only.
                    log.warning(
                        "on_breach_callback failed for contract %r: %s (details redacted)",
                        self.contract.metadata.name,
                        type(exc).__name__,
                        extra=extra,
                    )
                else:
                    log.warning(
                        "on_breach_callback failed for contract %r: %s",
                        self.contract.metadata.name,
                        exc,
                        exc_info=True,
                        extra=extra,
                    )

        effective_on_breach = self._on_breach or self.contract.on_breach
        effective_on_error = self._on_error or self.contract.on_error or effective_on_breach
        name = self.contract.metadata.name

        # on_breach is checked first: under on_breach: fail a breach raises
        # DataContractBreachError, whose message also names errored clauses.
        # on_error is checked on its own, so an errored clause raises under
        # on_error: fail even when another clause failed and made the overall
        # status BREACH.
        if result.is_breach and effective_on_breach == "fail":
            raise DataContractBreachError(_breach_message(name, result), result=outbound)
        errored = result.errored_clauses
        if (errored or result.overall_status == OverallStatus.ERROR) and effective_on_error == "fail":
            raise DataContractEvaluationError(_evaluation_message(name, result, outbound), result=outbound)

        return result


_MAX_NAMED = 10


def _clause_names(clauses: list[ClauseResult]) -> str:
    """``quality.min_value(amount), business_rule(positive_amount)``: the clause
    type and target, which come from the contract, never from the data."""
    names = [f"{c.clause_type}({c.clause_target})" if c.clause_target else c.clause_type for c in clauses]
    shown = ", ".join(names[:_MAX_NAMED])
    if len(names) > _MAX_NAMED:
        shown += f", and {len(names) - _MAX_NAMED} more"
    return shown


def _breach_message(name: str, result: ValidationResult) -> str:
    failed = result.failed_clauses
    message = f'Contract "{name}" breached. {len(failed)} clause(s) failed'
    if failed:
        message += f": {_clause_names(failed)}"
    skipped = [c for c in result.clause_results if c.status == ClauseStatus.SKIPPED]
    if skipped and not failed:
        # A breach without failures comes from fail_on_skipped.
        message += f"; {len(skipped)} clause(s) skipped with fail_on_skipped: {_clause_names(skipped)}"
    errored = result.errored_clauses
    if errored:
        message += f"; {len(errored)} clause(s) errored: {_clause_names(errored)}"
    return message + "."


def _evaluation_message(name: str, result: ValidationResult, outbound: ValidationResult) -> str:
    """Message of :class:`DataContractEvaluationError`.

    The run-level error can quote data, so it comes from *outbound* (the
    redacted copy when redaction is on). Clause names never carry data.
    """
    errored = result.errored_clauses
    reason = outbound.error_message or f"{len(errored)} clause(s) errored: {_clause_names(errored)}"
    message = f'Contract "{name}" could not be evaluated: {reason}'
    failed = result.failed_clauses
    if failed:
        # Reached only under on_breach: warn; say the result is also a breach.
        message += f"; {len(failed)} clause(s) also failed: {_clause_names(failed)}"
    return message


class DataContractError(AkadError):
    """Base for errors raised by :meth:`DataContractValidator.validate` and
    :meth:`DataContractValidator.validate_dataframe` under ``on_breach='fail'``
    or ``on_error='fail'``.

    :attr:`result` holds the :class:`ValidationResult`. With redaction on
    (``redact_values=True`` or ``AKAD_REDACT_VALUES=1``) it is the redacted
    copy, because exceptions travel into orchestrator logs and error
    trackers; otherwise it is the full result.
    """

    def __init__(self, message: str, result: ValidationResult):
        super().__init__(message)
        self.result = result


class DataContractBreachError(DataContractError):
    """The dataset was evaluated and violated the contract (``on_breach='fail'``).

    Takes precedence over :class:`DataContractEvaluationError`: when the result
    is a breach and also has errored clauses, this is raised and its message
    names the errored clauses too.
    """


class DataContractEvaluationError(DataContractError):
    """The contract, or part of it, could not be evaluated (``on_error='fail'``):
    the dataset was unreadable or at least one clause errored.

    Raised whenever a clause errored, also when another clause failed and the
    overall status is ``BREACH`` (under ``on_breach='warn'``); the message then
    names the failed clauses as well.
    """
