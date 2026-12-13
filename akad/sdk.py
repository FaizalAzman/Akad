from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from akad import engine as eng
from akad import failed_rows as frows
from akad import polars_input
from akad.contract_loader import load_contract
from akad.errors import AkadError
from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus, ValidationResult
from akad.policy import SecurityPolicy, use_policy
from akad.run import log_fields
from akad.secrets import (
    RedactMode,
    masks_untraceable_text,
    parse_redact_mode,
    redact_result,
    redaction_mode,
    redaction_scope,
)

log = logging.getLogger(__name__)


class DataContractValidator:
    """Main entry point for pipeline integration.

    Load a contract from a local YAML file or pass a :class:`DataContract` directly::

        DataContractValidator(contract_path="contracts/daily_sales.yaml").validate()

    *redact_values* is the redaction mode (:data:`akad.secrets.RedactMode`):
    ``"all"`` (or ``True``) masks every value read from the data,
    ``"classified"`` only values of columns the contract classifies ``pii``
    or ``confidential``, ``"none"`` (or ``False``) nothing; ``None`` follows
    ``AKAD_REDACT_VALUES``. With redaction on, everything that leaves the
    process is redacted in that mode: the result passed to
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
    :meth:`validate` runs. It also decides which PSI reference files
    (``distribution[].psi.reference``) the contract may read when it loads.

    *failed_rows_dir* writes the rows that failed row-level clauses, one file
    per clause plus ``manifest.json``, into ``<failed_rows_dir>/<run_id>/`` on
    every :meth:`validate`, :meth:`validate_dataframe` and :meth:`split`.
    *failed_rows_format* is ``"parquet"`` (default) or ``"csv"``.
    *failed_rows_include_values*: ``None`` (default) follows the redaction
    mode: every column under ``"none"``, every column except ``pii`` and
    ``confidential`` ones under ``"classified"``, only row numbers, clause
    names and rule ids under ``"all"``; ``True`` writes every column whatever
    the mode; ``False`` never writes values. See :mod:`akad.failed_rows`.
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
        redact_values: bool | RedactMode | None = None,
        on_breach_callback: Callable[[DataContract, ValidationResult], None] | None = None,
        policy: SecurityPolicy | None = None,
        failed_rows_dir: str | Path | None = None,
        failed_rows_format: Literal["parquet", "csv"] = "parquet",
        failed_rows_include_values: bool | None = None,
    ):
        if contract_path is not None and contract is not None:
            raise ValueError("Provide either contract_path or contract, not both.")
        if contract_path is not None:
            # A PSI reference file next to the contract is read under the policy.
            with use_policy(policy if policy is not None else SecurityPolicy.from_env()):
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
        self._redact_values     = parse_redact_mode(redact_values)
        self._on_breach_callback = on_breach_callback
        self.policy             = policy
        self.failed_rows: frows.FailedRowsOutput | None = (
            frows.FailedRowsOutput(failed_rows_dir, failed_rows_format, failed_rows_include_values)
            if failed_rows_dir is not None else None
        )

    def _failed_rows_kwargs(self) -> dict[str, Any]:
        """``failed_rows=`` for the engine, only when an export was asked for."""
        return {} if self.failed_rows is None else {"failed_rows": self.failed_rows}

    @property
    def redact_mode(self) -> RedactMode:
        """The redaction mode of this validator: ``redact_values`` if given,
        otherwise ``AKAD_REDACT_VALUES`` (see :func:`akad.secrets.redaction_mode`)."""
        return self._redact_values if self._redact_values is not None else redaction_mode()

    def validate(self) -> ValidationResult:
        """Run validation against storage with breach/error gating.

        Clauses with status ``WARN`` (checks set to ``on_fail: warn``) never
        raise and never call *on_breach_callback*; they are logged as a
        warning. Returns the unredacted result even when redaction is on;
        see the class docstring.
        """
        with redaction_scope(self.redact_mode):
            if self.periods is None and self.max_keys == 20 and not self.fail_on_skipped:
                result = eng.validate(
                    self.contract, self.extra_validators, policy=self.policy, **self._failed_rows_kwargs(),
                )
            else:
                result = eng.validate(
                    self.contract,
                    self.extra_validators,
                    periods=self.periods,
                    max_keys=self.max_keys,
                    fail_on_skipped=self.fail_on_skipped,
                    policy=self.policy,
                    **self._failed_rows_kwargs(),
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
        with redaction_scope(self.redact_mode):
            result = eng.validate_dataframe(
                df,
                self.contract,
                self.extra_validators,
                reader_last_modified=reader_last_modified,
                datasets=datasets,
                periods=self.periods,
                max_keys=self.max_keys,
                fail_on_skipped=self.fail_on_skipped,
                **self._failed_rows_kwargs(),
            )
            return self._finalize(result)

    def split(
        self,
        df: eng.FrameInput,
        *,
        datasets: dict[str, eng.FrameInput] | None = None,
        reader_last_modified: float | None = None,
    ) -> tuple[Any, Any, ValidationResult]:
        """Validate *df* and split its rows: ``(valid, invalid, result)``.

        A row is invalid if it broke at least one row-level check: a
        non-nullable column holding NULL, a value outside ``allowed_values``,
        a value of the wrong Python type in an object column, a value outside
        a quality ``min_value``/``max_value``, a NULL or repeated value of a
        failing quality ``max_null_percentage``/``max_duplicate_percentage``,
        a business rule or a row rule that does not hold (NULL counts as not
        holding), or a repeated key of a ``unique`` aggregate rule. The
        check's status does not matter: rows that broke a check with
        ``on_fail: warn`` (WARN) or a check that passed within its
        ``max_violations``/``max_violation_percentage`` are invalid too.
        *invalid* has an extra column, ``_akad_failed_clauses``: the names
        of the checks the row broke (``business_rule(positive_amount)``).

        Checks of the dataset as a whole (freshness, volume, periods,
        missing or extra columns, distribution statistics, aggregate measures, reconciliation,
        temporal and transition rules, custom checks, custom validators) do not move rows;
        they are in *result* as usual. ``len(valid) + len(invalid)`` is
        ``result.row_count``: with ``periods``, rows outside them are not
        checked and are in neither frame.

        pandas input gives pandas frames that keep the index; PyArrow and
        Polars input give Arrow tables (``polars.from_arrow()`` turns them
        back into Polars frames without a copy). A Polars frame is converted
        to Arrow whole, every column and every row (a LazyFrame is collected
        once). Rows are selected with a mask from what the checks computed,
        so *df* is not copied whole (a fully valid pandas frame comes back as
        *df* itself).

        Gating: a breach does not raise (the invalid rows are the answer),
        but ``on_error="fail"`` raises as in :meth:`validate_dataframe`, and
        *on_breach_callback* is called as usual. Raises
        :class:`akad.failed_rows.FailedRowsError` if the rows of a row-level
        check could not be listed (for example a rule query that timed out).
        The returned frames and result are unredacted in every redaction
        mode, like :meth:`validate_dataframe`'s result: they go back to the
        caller, who already holds the data.
        """
        data: eng.FrameInput = df
        if polars_input.is_polars(data):
            data = polars_input.frame_to_arrow(data, None)
        with redaction_scope(self.redact_mode), frows.collect_rows() as rows:
            result = eng.validate_dataframe(
                data,
                self.contract,
                self.extra_validators,
                reader_last_modified=reader_last_modified,
                datasets=datasets,
                periods=self.periods,
                max_keys=self.max_keys,
                fail_on_skipped=self.fail_on_skipped,
                **self._failed_rows_kwargs(),
            )
            result = self._finalize(result, gate_breach=False)
            valid, invalid = frows.split_frame(data, result, rows)
        return valid, invalid, result

    def _finalize(self, result: ValidationResult, *, gate_breach: bool = True) -> ValidationResult:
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

        mode = self.redact_mode
        outbound = redact_result(result, mode=mode, contract=self.contract)

        if (result.is_breach or result.overall_status == OverallStatus.ERROR) and self._on_breach_callback:
            try:
                self._on_breach_callback(self.contract, outbound)
            except Exception as exc:
                if masks_untraceable_text(self.contract, mode):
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
        if gate_breach and result.is_breach and effective_on_breach == "fail":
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
    (``redact_values="all"`` or ``"classified"``, or ``AKAD_REDACT_VALUES``)
    it is the copy redacted in that mode, because exceptions travel into
    orchestrator logs and error trackers; otherwise it is the full result.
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
