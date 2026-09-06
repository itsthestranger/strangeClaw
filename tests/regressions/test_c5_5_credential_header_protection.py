"""Regression tests for protected-header and credential-injection handling.

Guards against a model-supplied header overriding or leaking an integration's
credential, and against the credential value itself reaching logs or error
output (tasks C5.5 and C5.13). The broker rejects any model-supplied header
whose name (case-insensitively) matches a policy's protected set, auto-adds
the integration's own auth header name to that protected set, and injects the
credential only into outbound request headers, never into `caplog`-visible
log records.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
import requests

from sandbox.broker import Policy, PolicyResult, RequestBroker
from tests.broker_helpers import _broker, _broker_config, _credentials, _FakeResponse, _policy


def test_validate_denies_protected_header_case_insensitive() -> None:
    broker = _broker()
    policy = _policy()

    result = broker._validate(
        policy,
        "GET",
        "https://api.notion.com/v1/pages",
        {"authorization": "Bearer abc"},
    )

    assert result == PolicyResult(
        allowed=False,
        reason="header 'Authorization' is protected for integration 'notion'",
    )


def test_inject_bearer_captures_outbound_header_key_and_no_token_in_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    broker = _broker()
    token = "token-bearer-secret"
    policy = Policy(
        name="notion",
        auth_type="bearer",
        token=token,
        header_name="Authorization",
        allowed_methods=("GET",),
        allowed_hosts=("api.notion.com",),
        allowed_paths=("/*",),
        allowed_schemes=("https",),
        protected_headers=("Authorization",),
        default_headers={"X-Default": "yes"},
        max_response_bytes=4096,
        rate_limit_requests=None,
        rate_limit_period_seconds=None,
    )

    captured: dict[str, object] = {}

    def _fake_request(*args: object, **kwargs: object) -> _FakeResponse:
        _ = args
        captured.update(kwargs)
        return _FakeResponse()

    with caplog.at_level("DEBUG"):
        final_headers, final_url = broker._inject(policy, {"X-Client": "1"}, "https://example.com")

    with patch.object(requests.Session, "request", side_effect=_fake_request):
        broker._execute("GET", final_url, final_headers, None, 1024)

    outbound_headers = captured["headers"]
    assert isinstance(outbound_headers, dict)
    assert "Authorization" in outbound_headers
    assert "X-Default" in outbound_headers
    assert "X-Client" in outbound_headers
    assert token not in caplog.text


def test_inject_custom_header_captures_outbound_header_key_and_no_token_in_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    broker = _broker()
    token = "token-header-secret"
    policy = Policy(
        name="github",
        auth_type="header",
        token=token,
        header_name="X-API-Key",
        allowed_methods=("GET",),
        allowed_hosts=("api.github.com",),
        allowed_paths=("/*",),
        allowed_schemes=("https",),
        protected_headers=("Authorization", "X-API-Key"),
        default_headers={},
        max_response_bytes=4096,
        rate_limit_requests=None,
        rate_limit_period_seconds=None,
    )

    captured: dict[str, object] = {}

    def _fake_request(*args: object, **kwargs: object) -> _FakeResponse:
        _ = args
        captured.update(kwargs)
        return _FakeResponse()

    with caplog.at_level("DEBUG"):
        final_headers, final_url = broker._inject(policy, {}, "https://example.com")

    with patch.object(requests.Session, "request", side_effect=_fake_request):
        broker._execute("GET", final_url, final_headers, None, 1024)

    outbound_headers = captured["headers"]
    assert isinstance(outbound_headers, dict)
    assert "X-API-Key" in outbound_headers
    assert token not in caplog.text


def test_inject_unknown_auth_type_does_not_inject_token_or_modify_url(
    caplog: pytest.LogCaptureFixture,
) -> None:
    broker = _broker()
    token = "token-unknown-secret"
    policy = Policy(
        name="search",
        auth_type="unsupported",
        token=token,
        header_name="Authorization",
        allowed_methods=("GET",),
        allowed_hosts=("search.example.com",),
        allowed_paths=("/*",),
        allowed_schemes=("https",),
        protected_headers=("Authorization",),
        default_headers={},
        max_response_bytes=4096,
        rate_limit_requests=None,
        rate_limit_period_seconds=None,
    )

    captured: dict[str, object] = {}

    def _fake_request(*args: object, **kwargs: object) -> _FakeResponse:
        _ = args
        captured.update(kwargs)
        return _FakeResponse()

    with caplog.at_level("DEBUG"):
        final_headers, final_url = broker._inject(
            policy,
            {"X-Client": "1"},
            "https://example.com/search?q=test",
        )

    with patch.object(requests.Session, "request", side_effect=_fake_request):
        broker._execute("GET", final_url, final_headers, None, 1024)

    outbound_url = captured["url"]
    outbound_headers = captured["headers"]
    assert isinstance(outbound_url, str)
    assert outbound_url == "https://example.com/search?q=test"
    assert isinstance(outbound_headers, dict)
    assert "X-Client" in outbound_headers
    assert "Authorization" not in outbound_headers
    assert token not in caplog.text


def test_handle_http_request_invalid_request_does_not_leak_credentials() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())

    result = broker.handle(
        {
            "action": "http_request",
            "method": "GET",
            "url": "https://public.example.com/data",
            "headers": {"Authorization": 123},
        }
    )

    rendered = json.dumps(result, sort_keys=True)
    assert "notion-secret-token" not in rendered
    assert "search-secret-token" not in rendered
    assert "hidden-token" not in rendered


def test_handle_http_request_header_auth_auto_protects_header_name() -> None:
    creds = _credentials()
    creds["custom"] = {
        "auth_type": "header",
        "header_name": "X-API-Key",
        "token": "custom-token",
        "allowed_hosts": ["api.custom.local"],
        "allowed_methods": ["GET"],
        "allowed_paths": ["/v1/*"],
        "allowed_schemes": ["https"],
        "protected_headers": ["Authorization"],
        "default_headers": {},
        "max_response_bytes": 4096,
        "rate_limit": None,
    }
    broker = RequestBroker(credentials=creds, config=_broker_config())

    result = broker.handle(
        {
            "action": "http_request",
            "integration": "custom",
            "method": "GET",
            "url": "https://api.custom.local/v1/check",
            "headers": {"X-API-Key": "model-value"},
            "body": None,
        }
    )

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "X-API-Key" in str(result.get("reason", ""))


def test_broker_logs_invalid_policy_records_without_token_leak(
    caplog: pytest.LogCaptureFixture,
) -> None:
    creds = _credentials()
    secret = "should-not-leak-in-logs"
    creds["bad"] = {
        "auth_type": "header",
        "token": secret,
        "allowed_hosts": ["api.bad.local"],
        "allowed_methods": ["GET"],
        "allowed_paths": ["/*"],
        "allowed_schemes": ["gopher"],
        "protected_headers": ["Authorization"],
        "default_headers": {},
        "max_response_bytes": 4096,
        "rate_limit": None,
    }

    with caplog.at_level("WARNING"):
        broker = RequestBroker(credentials=creds, config=_broker_config())

    result = broker.handle({"action": "list_integrations"})
    assert result == {"success": True, "integrations": ["notion"]}
    assert "skipping integration 'bad'" in caplog.text
    assert secret not in caplog.text


def test_web_search_header_name_is_auto_protected_in_normalized_policy() -> None:
    creds = _credentials()
    creds["_web_search"] = {
        **creds["_web_search"],
        "header_name": "X-Subscription-Token",
        "protected_headers": ["Authorization"],
    }
    broker = RequestBroker(credentials=creds, config=_broker_config())

    policy = broker._policies["_web_search"]
    assert policy.header_name == "X-Subscription-Token"
    assert "X-Subscription-Token" in policy.protected_headers
