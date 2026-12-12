from __future__ import annotations

import logging

from akad.models.contract import DataContract
from akad.models.result import ValidationResult
from akad.notifiers.base import Notifier
from akad.notifiers.email_notifier import EmailNotifier
from akad.notifiers.webhook_notifier import WebhookNotifier

log = logging.getLogger(__name__)

_DEFAULT_NOTIFIERS: list[Notifier] = [WebhookNotifier(), EmailNotifier()]


def dispatch_notifications(
    contract: DataContract,
    result: ValidationResult,
    notifiers: list[Notifier] | None = None,
) -> None:
    """Send breach notifications via all configured notifiers.

    Each notifier is isolated so a failure in one never blocks subsequent
    notifiers, registry reporting, or breach exceptions.

    Pass *notifiers* to override the default list — useful in tests to inject mocks.
    """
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
