"""Secret interpolation, webhook SSRF validation, and result redaction helpers."""
from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import replace
from urllib.parse import urlparse

from akad.models.result import ClauseStatus, ValidationResult

_ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def resolve_env_vars(value: str) -> str:
    """Substitute ``${VAR_NAME}`` placeholders from ``os.environ``.

    Raises :exc:`ValueError` if any referenced environment variable is unset.
    """
    missing: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        var = match.group(1)
        val = os.environ.get(var)
        if val is None:
            missing.append(var)
            return match.group(0)
        return val

    resolved = _ENV_VAR_PATTERN.sub(_replace, value)
    if missing:
        raise ValueError(f"Unset environment variable(s) referenced in contract: {', '.join(missing)}")
    return resolved


def validate_webhook_url(url: str) -> None:
    """Validate a webhook URL against SSRF and optional allowlist rules.

    - Requires ``http`` or ``https`` scheme with a non-empty hostname.
    - Blocks loopback, private, link-local, multicast, and reserved IP targets
      (plus ``localhost``) unless ``AKAD_ALLOW_PRIVATE_WEBHOOKS=1``.
    - If ``AKAD_WEBHOOK_ALLOWLIST`` is set (comma-separated hostnames), the
      target hostname must be in that allowlist.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Invalid webhook URL: {url!r}")

    host = parsed.hostname.lower()
    allowlist_raw = os.environ.get("AKAD_WEBHOOK_ALLOWLIST", "").strip()
    if allowlist_raw:
        allowed = {h.strip().lower() for h in allowlist_raw.split(",") if h.strip()}
        if host not in allowed:
            raise ValueError(f"Webhook host {host!r} is not in AKAD_WEBHOOK_ALLOWLIST")

    allow_private = os.environ.get("AKAD_ALLOW_PRIVATE_WEBHOOKS", "").lower() in ("1", "true", "yes")
    if not allow_private:
        if host in ("localhost", "localhost.localdomain") or host.endswith(".internal"):
            raise ValueError(f"Webhook target {host!r} is blocked (private/local address)")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if ip is not None and (
            ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast
        ):
            raise ValueError(f"Webhook target IP {host!r} is blocked (private/local address)")


def should_redact() -> bool:
    """True when ``AKAD_REDACT_VALUES`` is truthy."""
    return os.environ.get("AKAD_REDACT_VALUES", "").lower() in ("1", "true", "yes")


def redact_result(result: ValidationResult) -> ValidationResult:
    """Return a copy of *result* with violating keys and observed breach values redacted."""
    redacted_clauses = []
    for c in result.clause_results:
        redacted_keys = (
            [dict.fromkeys(row, "[REDACTED]") for row in c.violating_keys]
            if c.violating_keys is not None
            else None
        )
        observed = "[REDACTED]" if c.status == ClauseStatus.FAIL else c.observed
        redacted_clauses.append(replace(c, observed=observed, violating_keys=redacted_keys))
    return replace(result, clause_results=redacted_clauses)
