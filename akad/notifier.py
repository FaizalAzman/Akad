from __future__ import annotations

import logging
import os
import time

from akad.models.contract import DataContract
from akad.models.result import ValidationResult
from akad.notifiers.base import Notifier
from akad.notifiers.email_notifier import EmailNotifier
from akad.notifiers.webhook_notifier import WebhookNotifier

log = logging.getLogger(__name__)

_DEFAULT_NOTIFIERS: list[Notifier] = [WebhookNotifier(), EmailNotifier()]
_RECENT_ALERTS: dict[tuple[object, ...], float] = {}


def _alert_fingerprint(contract: DataContract, result: ValidationResult) -> tuple[object, ...]:
    issues = tuple(
        (c.clause_type, c.clause_target, c.status.value)
        for c in (*result.failed_clauses, *result.errored_clauses)
    )
    return (
        contract.metadata.name,
        contract.metadata.version,
        result.overall_status.value,
        result.error_message,
        issues,
    )


def clear_alert_dedup_cache() -> None:
    """Clear the in-memory alert deduplication cache (useful in tests)."""
    _RECENT_ALERTS.clear()


def dispatch_notifications(
    contract: DataContract,
    result: ValidationResult,
    notifiers: list[Notifier] | None = None,
    *,
    dedup_window_seconds: float | None = None,
) -> None:
    """Send breach notifications via all configured notifiers.

    Each notifier is isolated so a failure in one never blocks subsequent
    notifiers, registry reporting, or breach exceptions. When
    *dedup_window_seconds* (or ``AKAD_ALERT_DEDUP_SECONDS``) is positive,
    identical alerts within that cooldown window are suppressed.
    """
    window = (
        dedup_window_seconds
        if dedup_window_seconds is not None
        else float(os.environ.get("AKAD_ALERT_DEDUP_SECONDS", "0") or 0)
    )
    if window > 0:
        fp = _alert_fingerprint(contract, result)
        now = time.monotonic()
        last_sent = _RECENT_ALERTS.get(fp)
        if last_sent is not None and (now - last_sent) < window:
            log.info("Suppressing duplicate alert for contract %r (within %.1fs window)", contract.metadata.name, window)
            return
        _RECENT_ALERTS[fp] = now

    active = notifiers if notifiers is not None else _DEFAULT_NOTIFIERS
    for n in active:
        try:
            n.notify(contract, result)
        except Exception as exc:
            log.warning(
                "Notifier %s failed for contract %r: %s",
                type(n).__name__,
                contract.metadata.name,
                exc,
                exc_info=True,
            )
