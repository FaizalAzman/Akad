"""Bearer-token authentication and RBAC for the registry API.

Supports two configuration modes:
1. ``AKAD_API_TOKENS_JSON``: JSON list of scoped identities::
     [{"id": "airflow-worker", "token": "...", "role": "reporter", "revoked": false}]
   Roles (cumulative): ``reader`` < ``reporter`` < ``publisher`` < ``admin``.
2. ``AKAD_API_TOKENS`` (legacy): comma-separated tokens treated as ``admin``.

Writes always require a valid token with sufficient role. Reads are open unless
``AKAD_REGISTRY_READS_REQUIRE_AUTH=true``.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
from dataclasses import dataclass

from fastapi import Header, HTTPException

from akad import metrics

log = logging.getLogger(__name__)

TOKENS_ENV = "AKAD_API_TOKENS"
TOKENS_JSON_ENV = "AKAD_API_TOKENS_JSON"
READS_REQUIRE_AUTH_ENV = "AKAD_REGISTRY_READS_REQUIRE_AUTH"

_ROLE_RANK = {"reader": 1, "reporter": 2, "publisher": 3, "admin": 4}


@dataclass(frozen=True)
class AuthIdentity:
    token_id: str
    role: str


@dataclass(frozen=True)
class _TokenEntry:
    token_id: str
    token: str
    role: str
    revoked: bool = False


def _configured_entries() -> list[_TokenEntry]:
    entries: list[_TokenEntry] = []
    raw_json = os.environ.get(TOKENS_JSON_ENV, "").strip()
    if raw_json:
        for idx, item in enumerate(json.loads(raw_json)):
            role = str(item.get("role", "reader")).lower()
            if role not in _ROLE_RANK:
                continue
            entries.append(_TokenEntry(
                token_id=str(item.get("id", f"json-{idx}")),
                token=str(item["token"]),
                role=role,
                revoked=bool(item.get("revoked", False)),
            ))
    for idx, t in enumerate(os.environ.get(TOKENS_ENV, "").split(",")):
        tok = t.strip()
        if tok:
            entries.append(_TokenEntry(token_id=f"env-{idx}", token=tok, role="admin", revoked=False))
    return entries


def _reject(detail: str, status_code: int = 401) -> HTTPException:
    metrics.increment("registry.auth_failures")
    kind = "authentication" if status_code == 401 else "authorization"
    log.warning("Registry %s failed (%d): %s", kind, status_code, detail)
    headers = {"WWW-Authenticate": "Bearer"} if status_code == 401 else None
    return HTTPException(status_code=status_code, detail=detail, headers=headers)


def _check(authorization: str | None, *, min_role: str = "reader") -> AuthIdentity:
    entries = _configured_entries()
    if not entries:
        raise _reject(
            f"The registry has no API tokens configured ({TOKENS_ENV}/{TOKENS_JSON_ENV}), so this request is refused."
        )
    scheme, _, presented = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not presented:
        raise _reject("Missing bearer token: send 'Authorization: Bearer <token>'.")

    matched: _TokenEntry | None = None
    presented_bytes = presented.encode()
    for entry in entries:
        if hmac.compare_digest(presented_bytes, entry.token.encode()):
            matched = entry
    if matched is None:
        raise _reject("Invalid API token.")
    if matched.revoked:
        raise _reject(f"API token {matched.token_id!r} has been revoked.")
    if _ROLE_RANK[matched.role] < _ROLE_RANK[min_role]:
        raise _reject(
            f"Token {matched.token_id!r} with role {matched.role!r} lacks required role {min_role!r}.",
            status_code=403,
        )
    return AuthIdentity(token_id=matched.token_id, role=matched.role)


def require_write_token(authorization: str | None = Header(None)) -> AuthIdentity:
    return _check(authorization, min_role="publisher")


def require_report_token(authorization: str | None = Header(None)) -> AuthIdentity:
    return _check(authorization, min_role="reporter")


def require_publish_token(authorization: str | None = Header(None)) -> AuthIdentity:
    return _check(authorization, min_role="publisher")


def require_admin_token(authorization: str | None = Header(None)) -> AuthIdentity:
    return _check(authorization, min_role="admin")


def require_read_access(authorization: str | None = Header(None)) -> AuthIdentity | None:
    if os.environ.get(READS_REQUIRE_AUTH_ENV, "").lower() in ("1", "true", "yes"):
        return _check(authorization, min_role="reader")
    return None
