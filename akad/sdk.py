from __future__ import annotations

import logging
import time
import uuid
from pathlib import Path
from typing import Literal

from akad import engine as eng
from akad.contract_loader import load_contract
from akad.models.result import OverallStatus, ValidationResult
from akad.notifier import dispatch_notifications
from akad.registry_client import RegistryClient
from akad.secrets import redact_result, should_redact

log = logging.getLogger(__name__)


class DataContractValidator:
    """Main entry point for pipeline integration.

    Two ways to load the contract:

    1. From a local file (dev / CI)::

        DataContractValidator(contract_path="contracts/daily_sales.yaml").validate()

    2. From the registry by name — no local file needed (Airflow workers)::

        DataContractValidator(
            contract_name="daily_sales",
            registry_url="http://akad-registry:8000",
        ).validate()
    """

    def __init__(
        self,
        contract_path: str | Path | None = None,
        contract_name: str | None = None,
        registry_url: str | None = None,
        registry_token: str | None = None,
        extra_validators: list | None = None,
        notifiers: list | None = None,
        _registry_client: RegistryClient | None = None,  # injectable — used in tests
        periods: str | tuple | None = None,   # months to check, e.g. "2023-12..2024-12"
        max_keys: int = 20,                   # violating keys reported per rule; 0 = all
        on_breach: Literal["warn", "fail"] | None = None,
        on_error: Literal["warn", "fail"] | None = None,
        fail_on_skipped: bool = False,
        strict: bool = False,
        redact_values: bool | None = None,
    ):
        if contract_path is not None and contract_name is not None:
            raise ValueError("Provide either contract_path or contract_name, not both.")

        # registry_token falls back to $AKAD_API_TOKEN inside RegistryClient
        self.registry: RegistryClient | None = _registry_client or (
            RegistryClient(registry_url, api_token=registry_token) if registry_url else None
        )

        if contract_path is not None:
            self.contract = load_contract(contract_path, strict=strict)
        elif contract_name is None:
            raise ValueError("One of contract_path or contract_name is required.")
        elif self.registry is None:
            raise ValueError("registry_url is required when using contract_name.")
        else:
            self.contract = self.registry.get_contract(contract_name)

        self.extra_validators = extra_validators or []
        self._notifiers       = notifiers  # None → use defaults; [] → disable
        self.periods          = periods
        self.max_keys         = max_keys
        self._on_breach       = on_breach
        self._on_error        = on_error
        self.fail_on_skipped  = fail_on_skipped
        self._redact_values   = redact_values

    def validate(self) -> ValidationResult:
        """Run validation against storage with full notifications, registry posting, and breach gating."""
        t0 = time.perf_counter()
        if self.periods is None and self.max_keys == 20 and not self.fail_on_skipped:
            result = eng.validate(self.contract, self.extra_validators)
        else:
            result = eng.validate(
                self.contract,
                self.extra_validators,
                periods=self.periods,
                max_keys=self.max_keys,
                fail_on_skipped=self.fail_on_skipped,
            )
        return self._finalize(result, t0)

    def validate_dataframe(
        self,
        df: eng.TabularInput,
        *,
        datasets: dict[str, eng.TabularInput] | None = None,
        reader_last_modified: float | None = None,
    ) -> ValidationResult:
        """Run the full gated validation lifecycle on an in-memory DataFrame or PyArrow Table/RecordBatch.

        Unlike ``akad.engine.validate_dataframe()``, this dispatches notifications,
        posts results to the registry (if configured), and enforces ``on_breach`` / ``on_error``.
        """
        t0 = time.perf_counter()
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
        return self._finalize(result, t0)

    def _finalize(self, result: ValidationResult, t0: float) -> ValidationResult:
        result.run_id = uuid.uuid4().hex
        result.duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        log.info(
            "Validation run_id=%s contract=%s status=%s duration_ms=%.2f",
            result.run_id,
            result.contract_name,
            result.overall_status.value,
            result.duration_ms,
        )

        outbound = (
            redact_result(result)
            if (self._redact_values if self._redact_values is not None else should_redact())
            else result
        )

        if result.is_breach or result.overall_status == OverallStatus.ERROR:
            dispatch_notifications(self.contract, outbound, self._notifiers)

        if self.registry:
            self.registry.post_validation_result(outbound)

        effective_on_breach = self._on_breach or self.contract.on_breach
        effective_on_error = self._on_error or self.contract.on_error or effective_on_breach
        name = self.contract.metadata.name

        if result.is_breach and effective_on_breach == "fail":
            raise DataContractBreachError(
                f'Contract "{name}" breached. {len(result.failed_clauses)} clause(s) failed.',
                result=result,
            )
        if result.overall_status == OverallStatus.ERROR and effective_on_error == "fail":
            reason = result.error_message or f"{len(result.errored_clauses)} clause(s) errored"
            raise DataContractEvaluationError(
                f'Contract "{name}" could not be evaluated: {reason}',
                result=result,
            )

        return result


class DataContractError(Exception):
    """Base for errors raised by :meth:`DataContractValidator.validate` under
    ``on_breach='fail'``. Carries the full :class:`ValidationResult`."""

    def __init__(self, message: str, result: ValidationResult):
        super().__init__(message)
        self.result = result


class DataContractBreachError(DataContractError):
    """The dataset was evaluated and violated the contract."""


class DataContractEvaluationError(DataContractError):
    """The contract could not be evaluated — e.g. the dataset was unreadable."""
