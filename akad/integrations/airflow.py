"""Apache Airflow: validate a contract as a task.

::

    from akad.integrations.airflow import AkadValidateOperator

    validate_orders = AkadValidateOperator(
        task_id="validate_orders",
        contract_path="contracts/orders.yaml",
        location="s3://lake/orders/dt={{ ds }}/",
        periods="{{ ds[:7] }}",
        on_breach="fail",
    )

The task reads the dataset the contract describes (or *location*), pushes
the result (:meth:`akad.ValidationResult.to_dict`) as its XCom return value,
and fails per the gates: :class:`airflow.exceptions.AirflowException` on a
breach under ``on_breach="fail"`` and on an evaluation error under
``on_error="fail"``. The result is pushed before the task fails, so a
downstream task with ``trigger_rule="all_done"`` can read it.

Akad does not install Airflow (there is no ``[airflow]`` extra): install
Airflow 2.9 or later with its constraints file, then Akad into the same
environment. Importing this module without Airflow raises
:class:`ImportError` saying so.
"""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from akad.contract_loader import load_contract
from akad.integrations._common import Gate, outbound, with_location
from akad.integrations._optional import missing_message
from akad.models.result import ValidationResult
from akad.sdk import DataContractError, DataContractValidator
from akad.secrets import RedactMode

_INSTALL = (
    "Akad has no Airflow extra: install Apache Airflow 2.9 or later with its constraints file "
    "(https://airflow.apache.org/docs/apache-airflow/stable/installation/), then Akad into the same environment."
)
_FEATURE = "akad.integrations.airflow (AkadValidateOperator)"

try:  # Airflow 3: operators are authored against the Task SDK
    from airflow.sdk import BaseOperator
except ImportError:
    try:  # Airflow 2
        from airflow.models import BaseOperator
    except ImportError as exc:
        raise ImportError(missing_message("airflow", feature=_FEATURE, install=_INSTALL)) from exc

try:
    from airflow.exceptions import AirflowException
except ImportError:  # an Airflow 3 worker with only the Task SDK
    from airflow.sdk.exceptions import AirflowException

XCOM_RETURN_KEY = "return_value"


class AkadValidateOperator(BaseOperator):
    """Validate the dataset of a contract and fail the task per the gates.

    *contract_path*, *location* and *periods* are templated (Jinja), so they
    can use ``{{ ds }}`` and other context values. *location* replaces the
    contract's ``dataset.location`` for this run; the security policy
    (``AKAD_*`` environment variables) still applies to it. *periods* names
    the months to check (``"2024-05"``, ``"2023-12..2024-12"``); an empty
    value checks every month.

    *on_breach* and *on_error* (``"warn"`` or ``"fail"``) override the
    contract's settings; ``None`` follows the contract. Under ``"fail"`` a
    breach or an evaluation error raises :class:`AirflowException`, whose
    message names the failed or errored clauses. Clauses with status
    ``WARN`` (checks set to ``on_fail: warn``) never fail the task.

    The result dict is the task's XCom return value (when ``do_xcom_push``
    is true, Airflow's default), also when the task fails. With redaction on
    (*redact_values* ``True``/``"all"`` or ``"classified"``, or
    ``AKAD_REDACT_VALUES`` when it is ``None``) it is the result redacted in
    that mode, because XCom values are stored in the Airflow database and
    shown in its UI.

    *fail_on_skipped*, *max_keys*, *strict* and the ``failed_rows_*``
    arguments mean what they mean for :class:`akad.DataContractValidator`.
    """

    template_fields: Sequence[str] = ("contract_path", "location", "periods")
    ui_color = "#d9f2e6"

    def __init__(
        self,
        *,
        contract_path: str | Path,
        location: str | None = None,
        periods: str | None = None,
        on_breach: Gate | None = None,
        on_error: Gate | None = None,
        fail_on_skipped: bool = False,
        max_keys: int = 20,
        strict: bool = True,
        redact_values: bool | RedactMode | None = None,
        failed_rows_dir: str | Path | None = None,
        failed_rows_format: Literal["parquet", "csv"] = "parquet",
        failed_rows_include_values: bool | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.contract_path = str(contract_path)
        self.location = location
        self.periods = periods
        self.on_breach = on_breach
        self.on_error = on_error
        self.fail_on_skipped = fail_on_skipped
        self.max_keys = max_keys
        self.strict = strict
        self.redact_values = redact_values
        self.failed_rows_dir = failed_rows_dir
        self.failed_rows_format = failed_rows_format
        self.failed_rows_include_values = failed_rows_include_values

    def _validator(self) -> DataContractValidator:
        contract = with_location(load_contract(self.contract_path, strict=self.strict), self.location)
        return DataContractValidator(
            contract=contract,
            periods=self.periods or None,
            max_keys=self.max_keys,
            on_breach=self.on_breach,
            on_error=self.on_error,
            fail_on_skipped=self.fail_on_skipped,
            redact_values=self.redact_values,
            failed_rows_dir=self.failed_rows_dir,
            failed_rows_format=self.failed_rows_format,
            failed_rows_include_values=self.failed_rows_include_values,
        )

    def execute(self, context: Any) -> dict[str, Any]:
        validator = self._validator()
        try:
            result = validator.validate()
        except DataContractError as exc:
            # exc.result is already redacted when redaction is on.
            self._push(context, exc.result)
            raise AirflowException(str(exc)) from exc
        return outbound(result, self.redact_values, validator.contract).to_dict()

    def _push(self, context: Any, result: ValidationResult) -> None:
        if getattr(self, "do_xcom_push", True):
            context["ti"].xcom_push(key=XCOM_RETURN_KEY, value=result.to_dict())
