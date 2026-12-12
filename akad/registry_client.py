from __future__ import annotations

import logging
import os
import time
from typing import Any

import httpx

from akad.models.contract import DataContract
from akad.models.result import ValidationResult

log = logging.getLogger(__name__)


TOKEN_ENV = "AKAD_API_TOKEN"  # noqa: S105 — name of an env var, not a credential
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


def auth_headers(api_token: str | None) -> dict[str, str]:
    """Authorization header for the registry; the token falls back to $AKAD_API_TOKEN."""
    token = api_token or os.environ.get(TOKEN_ENV)
    return {"Authorization": f"Bearer {token}"} if token else {}


class RegistryClient:
    def __init__(
        self,
        base_url: str,
        _http_client: httpx.Client | None = None,
        *,
        api_token: str | None = None,
        max_retries: int = 2,
        backoff_base: float = 0.1,
        cache_ttl_seconds: float = 0.0,
        strict_results: bool = False,
    ):
        self.base_url = base_url.rstrip("/")
        # Injected client is used in tests (ASGI transport); None → real httpx calls
        self._http = _http_client
        # Sent on every request. Writes always need it; reads only when the
        # registry is configured to require auth for reads.
        self._headers = auth_headers(api_token)
        self._max_retries = max(0, max_retries)
        self._backoff_base = max(0.0, backoff_base)
        self._cache_ttl = max(0.0, cache_ttl_seconds)
        self._strict_results = strict_results
        self._contract_cache: dict[str, tuple[float, DataContract]] = {}

    # ── internal helpers ──────────────────────────────────────────────────────

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url = f"{self.base_url}{path}"
        kwargs.setdefault("headers", self._headers)
        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                if self._http:
                    resp = getattr(self._http, method)(url, **kwargs)
                else:
                    resp = getattr(httpx, method)(url, **kwargs)
                if resp.status_code in _RETRYABLE_STATUS and attempt < self._max_retries:
                    if self._backoff_base > 0:
                        time.sleep(self._backoff_base * (2 ** attempt))
                    continue
                return resp  # type: ignore[no-any-return]
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    if self._backoff_base > 0:
                        time.sleep(self._backoff_base * (2 ** attempt))
                    continue
                raise
        assert last_exc is not None  # noqa: S101
        raise last_exc

    def _get(self, path: str, **kwargs: Any) -> httpx.Response:
        return self._request("get", path, **kwargs)

    def _post(self, path: str, **kwargs: Any) -> httpx.Response:
        return self._request("post", path, **kwargs)

    # ── public API ────────────────────────────────────────────────────────────

    def get_contract(self, name: str) -> DataContract:
        """Fetch the current version of a contract from the registry by name.

        Uses an in-memory TTL cache when ``cache_ttl_seconds > 0``.
        Raises httpx.HTTPStatusError if the contract is not found (404).
        """
        if self._cache_ttl > 0 and name in self._contract_cache:
            cached_at, cached_contract = self._contract_cache[name]
            if (time.monotonic() - cached_at) < self._cache_ttl:
                return cached_contract
        resp = self._get(f"/contracts/{name}", timeout=10)
        resp.raise_for_status()
        contract = DataContract.model_validate(resp.json()["content"])
        if self._cache_ttl > 0:
            self._contract_cache[name] = (time.monotonic(), contract)
        return contract

    def get_contract_version(self, name: str, version: str) -> DataContract:
        """Fetch a specific historical version of a contract — used by `akad diff`.

        Raises httpx.HTTPStatusError if that version doesn't exist (404).
        """
        resp = self._get(f"/contracts/{name}/versions/{version}", timeout=10)
        resp.raise_for_status()
        return DataContract.model_validate(resp.json()["content"])

    def list_contracts(self) -> list[dict[str, Any]]:
        """Summaries (name, version, published_at, ...) of every contract's current version."""
        resp = self._get("/contracts/", timeout=10)
        resp.raise_for_status()
        contracts: list[dict[str, Any]] = resp.json()
        return contracts

    def list_validation_results(self, contract_name: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Most recent validation results first, optionally for one contract."""
        params: dict[str, Any] = {"limit": limit}
        if contract_name is not None:
            params["contract_name"] = contract_name
        resp = self._get("/validation-results/", params=params, timeout=10)
        resp.raise_for_status()
        results: list[dict[str, Any]] = resp.json()
        return results

    def publish_contract(self, contract: DataContract) -> bool:
        """Register a contract version. Returns True if it was created, False if
        this exact version and content was already published (a no-op).

        Raises httpx.HTTPError if the registry can't be reached or rejects the
        contract (e.g. 409: the version exists with different content) — unlike
        post_validation_result, a publish that silently didn't happen leaves
        consumers resolving a stale contract.
        """
        payload = {
            "name":    contract.metadata.name,
            "version": contract.metadata.version,
            "content": contract.model_dump(by_alias=True),
        }
        resp = self._post("/contracts/", json=payload, timeout=10)
        resp.raise_for_status()
        self._contract_cache.pop(contract.metadata.name, None)
        return resp.status_code == 201

    def post_validation_result(
        self,
        result: ValidationResult,
        *,
        raise_on_error: bool | None = None,
    ) -> bool:
        """Post a validation result to the registry.

        Returns True on success, False on failure (or re-raises when
        *raise_on_error* / ``strict_results`` is True).
        """
        strict = self._strict_results if raise_on_error is None else raise_on_error
        try:
            self._post("/validation-results/", json=result.to_dict(), timeout=5).raise_for_status()
            return True
        except Exception as exc:
            log.warning("Failed to post result to registry: %s", exc)
            if strict:
                raise
            return False
