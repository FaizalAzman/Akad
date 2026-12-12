"""Regression tests for Issue #24: RegistryClient retries/cache, non-silent posts, alert retry & dedup."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest

from akad.models.result import OverallStatus
from akad.notifier import clear_alert_dedup_cache, dispatch_notifications
from akad.notifiers.webhook_notifier import WebhookNotifier
from akad.registry_client import RegistryClient
from tests.conftest import RecordingNotifier, make_contract, make_validation_result


def _contract_json(contract):
    return {"content": contract.model_dump(by_alias=True)}


class TestRegistryClientResilience:
    def test_retries_transient_503_then_succeeds(self):
        c = make_contract()
        calls = {"n": 0}

        def handler(_request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] < 3:
                return httpx.Response(503, json={"detail": "busy"})
            return httpx.Response(200, json=_contract_json(c))

        http = httpx.Client(transport=httpx.MockTransport(handler))
        client = RegistryClient("http://reg.test", _http_client=http, max_retries=2, backoff_base=0.0)
        got = client.get_contract("test_contract")
        assert got.metadata.name == "test_contract"
        assert calls["n"] == 3

    def test_does_not_retry_404(self):
        calls = {"n": 0}

        def handler(_request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(404, json={"detail": "not found"})

        http = httpx.Client(transport=httpx.MockTransport(handler))
        client = RegistryClient("http://reg.test", _http_client=http, max_retries=3, backoff_base=0.0)
        with pytest.raises(httpx.HTTPStatusError):
            client.get_contract("missing")
        assert calls["n"] == 1

    def test_ttl_cache_avoids_repeat_fetches(self):
        c = make_contract()
        calls = {"n": 0}

        def handler(_request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(200, json=_contract_json(c))

        http = httpx.Client(transport=httpx.MockTransport(handler))
        client = RegistryClient("http://reg.test", _http_client=http, cache_ttl_seconds=60.0)
        client.get_contract("test_contract")
        client.get_contract("test_contract")
        assert calls["n"] == 1

    def test_post_validation_result_returns_false_and_strict_raises(self):
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="boom")

        http = httpx.Client(transport=httpx.MockTransport(handler))
        res = make_validation_result(status=OverallStatus.COMPLIANT)

        client = RegistryClient("http://reg.test", _http_client=http, max_retries=1, backoff_base=0.0)
        assert client.post_validation_result(res) is False

        with pytest.raises(httpx.HTTPStatusError):
            client.post_validation_result(res, raise_on_error=True)


class TestAlertRetryAndDedup:
    def test_webhook_retries_transient_error_then_succeeds(self):
        contract = make_contract(notifications={"webhook": {"url": "https://hooks.example.com/a"}})
        result = make_validation_result(status=OverallStatus.BREACH)
        ok_resp = MagicMock()
        ok_resp.raise_for_status.return_value = None

        with patch("akad.notifiers.webhook_notifier.httpx.post", side_effect=[ConnectionError("blip"), ok_resp]) as post:
            WebhookNotifier(max_retries=2, backoff_base=0.0).notify(contract, result)
        assert post.call_count == 2

    def test_dispatch_deduplicates_identical_alerts_within_window(self):
        clear_alert_dedup_cache()
        contract = make_contract()
        result = make_validation_result(status=OverallStatus.BREACH)
        rec = RecordingNotifier()

        dispatch_notifications(contract, result, notifiers=[rec], dedup_window_seconds=60.0)
        dispatch_notifications(contract, result, notifiers=[rec], dedup_window_seconds=60.0)
        assert len(rec.calls) == 1
        clear_alert_dedup_cache()
