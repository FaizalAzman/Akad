from __future__ import annotations

import logging
import time

import httpx

from akad.models.contract import DataContract
from akad.models.result import ValidationResult
from akad.notifiers.base import Notifier
from akad.secrets import redact_result, resolve_env_vars, should_redact, validate_webhook_url

log = logging.getLogger(__name__)


def _build_payload(contract: DataContract, result: ValidationResult) -> dict:
    return {
        # DATA_CONTRACT_BREACH when the data violated the contract,
        # DATA_CONTRACT_ERROR when the contract couldn't be evaluated at all.
        "event":            f"DATA_CONTRACT_{result.overall_status.value}",
        "overall_status":   result.overall_status.value,
        "contract_name":    result.contract_name,
        "contract_version": result.contract_version,
        "dataset_location": result.dataset_location,
        "validated_at":     result.validated_at.isoformat(),
        "row_count":        result.row_count,
        "error_message":    result.error_message,
        "failed_clauses":   [c.to_dict() for c in result.failed_clauses],
        "errored_clauses":  [c.to_dict() for c in result.errored_clauses],
        "on_breach": contract.on_breach,
    }


class WebhookNotifier(Notifier):
    def __init__(self, *, timeout: float = 10.0, max_retries: int = 2, backoff_base: float = 0.05):
        self._timeout = timeout
        self._max_retries = max(0, max_retries)
        self._backoff_base = max(0.0, backoff_base)

    def notify(self, contract: DataContract, result: ValidationResult) -> None:
        if not (contract.notifications and contract.notifications.webhook):
            return
        cfg = contract.notifications.webhook
        out_result = redact_result(result) if should_redact() else result
        payload = _build_payload(contract, out_result)
        try:
            url = resolve_env_vars(cfg.url)
            validate_webhook_url(url)
            headers = {k: resolve_env_vars(v) for k, v in cfg.headers.items()}
        except Exception as exc:
            log.warning("Webhook notification failed: %s", exc)
            return

        for attempt in range(self._max_retries + 1):
            try:
                resp = httpx.post(url, json=payload, headers=headers, timeout=self._timeout)
                resp.raise_for_status()
                return
            except Exception as exc:
                if attempt < self._max_retries:
                    if self._backoff_base > 0:
                        time.sleep(self._backoff_base * (2 ** attempt))
                    continue
                log.warning("Webhook notification failed: %s", exc)
