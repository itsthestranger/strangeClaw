"""Tests for request-broker policy validation primitives."""

from __future__ import annotations

from unittest.mock import patch

import pytest
import requests
import responses

from agent.broker_client import BrokerClient
from sandbox.broker import PolicyResult, RequestBroker
from sandbox.host_services import HostServiceServer
from tests.broker_helpers import (
    _broker,
    _broker_config,
    _credentials,
    _FakeResponse,
    _mapped_dns,
    _policy,
    _public_dns,
)


def test_validate_denies_method_mismatch() -> None:
    broker = _broker()
    policy = _policy()

    result = broker._validate(policy, "POST", "https://api.notion.com/v1/pages", {})

    assert result == PolicyResult(
        allowed=False,
        reason="method POST not in allowed_methods ['GET'] for integration 'notion'",
    )


def test_validate_denies_host_mismatch() -> None:
    broker = _broker()
    policy = _policy()

    result = broker._validate(policy, "GET", "https://evil.example.com/v1/pages", {})

    assert result == PolicyResult(
        allowed=False,
        reason="host evil.example.com not in allowed_hosts for integration 'notion'",
    )


def test_validate_denies_path_mismatch() -> None:
    broker = _broker()
    policy = _policy()

    result = broker._validate(policy, "GET", "https://api.notion.com/admin", {})

    assert result == PolicyResult(
        allowed=False,
        reason="path /admin not matched by allowed_paths ['/v1/*'] for integration 'notion'",
    )


def test_validate_allows_valid_request() -> None:
    broker = _broker()
    policy = _policy()

    result = broker._validate(policy, "GET", "https://api.notion.com/v1/pages", {"X-Trace": "1"})

    assert result == PolicyResult(allowed=True, reason=None)


def test_deny_shape_and_token_safety() -> None:
    broker = _broker()
    token = "should-never-appear"
    reason = (
        "path /v1/databases not matched by allowed_paths ['/v1/pages/*'] for integration 'notion'"
    )

    denied = broker._deny("notion", "post", "https://api.notion.com/v1/databases", reason)

    assert denied == {
        "success": False,
        "error": "policy_denied",
        "reason": reason,
        "integration": "notion",
        "requested_method": "POST",
        "requested_url": "https://api.notion.com/v1/databases",
    }
    for value in denied.values():
        assert token not in str(value)


@responses.activate
def test_execute_returns_status_headers_body_without_truncation() -> None:
    broker = _broker()
    responses.add(
        responses.GET,
        "https://example.com/data",
        body="hello world",
        status=200,
        headers={"Content-Type": "text/plain", "X-Trace": "abc123"},
    )

    result = broker._execute("GET", "https://example.com/data", {"X-Test": "1"}, None, 1024)

    assert result["success"] is True
    assert result["status_code"] == 200
    assert result["headers"]["Content-Type"] == "text/plain"
    assert result["body"] == "hello world"
    assert result["truncated"] is False


@responses.activate
def test_execute_truncates_when_body_exceeds_max_bytes() -> None:
    broker = _broker()
    responses.add(
        responses.GET,
        "https://example.com/long",
        body="abcdefghij",
        status=200,
        headers={"Content-Type": "text/plain"},
    )

    result = broker._execute("GET", "https://example.com/long", {}, None, 5)

    assert result["success"] is True
    assert result["status_code"] == 200
    assert result["body"] == "abcde"
    assert result["truncated"] is True


def test_execute_returns_structured_error_on_request_exception() -> None:
    broker = _broker()
    with patch.object(
        requests.Session,
        "request",
        side_effect=requests.ConnectionError("connection failed"),
    ):
        result = broker._execute("GET", "https://example.com/down", {}, None, 1024)

    assert result == {
        "success": False,
        "error": "ConnectionError",
        "detail": "connection failed",
    }


def test_execute_disables_env_proxy_inheritance() -> None:
    broker = _broker()

    def _fake_request(session: requests.Session, *args: object, **kwargs: object) -> _FakeResponse:
        _ = args, kwargs
        assert session.trust_env is False
        return _FakeResponse()

    with patch.object(requests.Session, "request", autospec=True, side_effect=_fake_request):
        result = broker._execute("GET", "https://example.com/data", {}, None, 1024)

    assert result["success"] is True


def test_handle_unknown_action() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())

    result = broker.handle({"action": "nope"})

    assert result == {"success": False, "error": "unknown action: nope"}


@responses.activate
def test_handle_http_request_missing_url_returns_invalid_request() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())

    result = broker.handle({"action": "http_request", "method": "GET"})

    assert result == {
        "success": False,
        "error": "invalid_request",
        "reason": "http_request.url must be a non-empty string",
    }
    assert len(responses.calls) == 0


def test_handle_http_request_malformed_headers_returns_invalid_request() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())

    result = broker.handle(
        {
            "action": "http_request",
            "method": "GET",
            "url": "https://public.example.com/data",
            "headers": {"Accept": 123},
        }
    )

    assert result == {
        "success": False,
        "error": "invalid_request",
        "reason": "http_request.headers must contain only string keys and values",
    }


def test_handle_http_request_non_string_body_returns_invalid_request() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())

    result = broker.handle(
        {
            "action": "http_request",
            "method": "POST",
            "url": "https://public.example.com/data",
            "body": {"x": 1},
        }
    )

    assert result == {
        "success": False,
        "error": "invalid_request",
        "reason": "http_request.body must be a string or null",
    }


def test_handle_web_fetch_missing_url_returns_invalid_request() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())

    result = broker.handle({"action": "web_fetch"})

    assert result == {
        "success": False,
        "error": "invalid_request",
        "reason": "web_fetch.url must be a non-empty string",
    }


def test_handle_web_search_missing_query_returns_invalid_request() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())

    result = broker.handle({"action": "web_search"})

    assert result == {
        "success": False,
        "error": "invalid_request",
        "reason": "web_search.query must be a non-empty string",
    }


def test_handle_web_search_invalid_max_results_returns_invalid_request() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())

    result = broker.handle({"action": "web_search", "query": "test", "max_results": "abc"})

    assert result == {
        "success": False,
        "error": "invalid_request",
        "reason": "web_search.max_results must be a positive integer",
    }


def test_handle_rejects_missing_success_envelope_for_handler_result() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    broker._handlers["bad_payload"] = lambda payload: {"echo": payload}  # noqa: SLF001

    result = broker.handle({"action": "bad_payload", "x": 1})

    assert result == {
        "success": False,
        "error": "internal_error",
        "detail": "invalid broker response: missing success envelope",
    }


def test_handle_list_integrations_skips_invalid_policy_records() -> None:
    credentials = _credentials()
    credentials["broken"] = {
        "name": "broken",
        "auth_type": "query",
        "token": "ignored",
        "allowed_hosts": ["api.invalid.local"],
        "allowed_methods": ["GET"],
        "allowed_paths": ["/*"],
        "allowed_schemes": ["https"],
        "protected_headers": ["Authorization"],
        "default_headers": {},
        "max_response_bytes": 4096,
        "rate_limit": None,
    }
    broker = RequestBroker(credentials=credentials, config=_broker_config())

    listed = broker.handle({"action": "list_integrations"})
    denied = broker.handle(
        {
            "action": "http_request",
            "integration": "broken",
            "method": "GET",
            "url": "https://api.invalid.local/v1/check",
        }
    )

    assert listed == {"success": True, "integrations": ["notion"]}
    assert denied["success"] is False
    assert denied["error"] == "policy_denied"
    assert "not found in secrets.yaml" in str(denied.get("reason", ""))


@responses.activate
def test_handle_http_request_public_policy_custom_allowed_methods(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _public_dns(monkeypatch)
    config = _broker_config()
    config["broker"] = {
        "public_policy": {
            "enabled": True,
            "allowed_methods": ["GET", "POST"],
            "max_response_bytes": 4096,
        }
    }
    broker = RequestBroker(credentials=_credentials(), config=config)
    responses.add(
        responses.POST,
        "https://public.example.com/submit",
        body='{"ok":true}',
        status=200,
        headers={"Content-Type": "application/json"},
    )

    result = broker.handle(
        {
            "action": "http_request",
            "method": "POST",
            "url": "https://public.example.com/submit",
            "headers": {"Content-Type": "application/json"},
            "body": '{"x":1}',
        }
    )

    assert result["success"] is True
    assert result["status_code"] == 200


@responses.activate
def test_handle_http_request_named_integration_success() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    responses.add(
        responses.POST,
        "https://api.notion.com/v1/pages",
        json={"id": "abc123"},
        status=200,
        headers={"Content-Type": "application/json"},
    )

    result = broker.handle(
        {
            "action": "http_request",
            "integration": "notion",
            "method": "POST",
            "url": "https://api.notion.com/v1/pages",
            "headers": {"X-Trace": "1"},
            "body": '{"title":"Test"}',
        }
    )

    assert result["success"] is True
    assert result["status_code"] == 200
    assert result["truncated"] is False


def test_handle_http_request_named_integration_denies_http_by_default() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())

    result = broker.handle(
        {
            "action": "http_request",
            "integration": "notion",
            "method": "GET",
            "url": "http://api.notion.com/v1/pages",
            "headers": {},
            "body": None,
        }
    )

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "allowed_schemes" in str(result.get("reason", ""))


@responses.activate
def test_handle_http_request_named_integration_allows_http_when_explicit() -> None:
    creds = _credentials()
    creds["notion"]["allowed_schemes"] = ["http"]
    broker = RequestBroker(credentials=creds, config=_broker_config())
    responses.add(
        responses.GET,
        "http://api.notion.com/v1/pages",
        json={"ok": True},
        status=200,
        headers={"Content-Type": "application/json"},
    )

    result = broker.handle(
        {
            "action": "http_request",
            "integration": "notion",
            "method": "GET",
            "url": "http://api.notion.com/v1/pages",
            "headers": {},
            "body": None,
        }
    )

    assert result["success"] is True
    assert result["status_code"] == 200


@responses.activate
def test_handle_http_request_public_policy_success(monkeypatch: pytest.MonkeyPatch) -> None:
    _public_dns(monkeypatch)
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    responses.add(
        responses.GET,
        "https://public.example.com/data",
        body="hello",
        status=200,
        headers={"Content-Type": "text/plain"},
    )

    result = broker.handle(
        {
            "action": "http_request",
            "method": "GET",
            "url": "https://public.example.com/data",
            "headers": {},
            "body": None,
        }
    )

    assert result["success"] is True
    assert result["status_code"] == 200
    assert result["body"] == "hello"


def test_handle_http_request_public_policy_disabled_denial() -> None:
    config = _broker_config()
    config["broker"] = {"public_policy": {"enabled": False}}
    broker = RequestBroker(credentials=_credentials(), config=config)

    result = broker.handle(
        {"action": "http_request", "method": "GET", "url": "https://public.example.com/"}
    )

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "public requests disabled" in str(result.get("reason", ""))


def test_handle_http_request_path_denied_and_no_token_leak() -> None:
    creds = _credentials()
    creds["notion"]["allowed_paths"] = ["/v1/pages/*"]
    broker = RequestBroker(credentials=creds, config=_broker_config())
    result = broker.handle(
        {
            "action": "http_request",
            "integration": "notion",
            "method": "POST",
            "url": "https://api.notion.com/v1/databases",
            "headers": {},
        }
    )

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    secret_tokens = {"notion-secret-token", "search-secret-token", "hidden-token"}
    for value in result.values():
        rendered = str(value)
        for token in secret_tokens:
            assert token not in rendered


@responses.activate
def test_handle_http_request_rate_limited_on_n_plus_one(monkeypatch: pytest.MonkeyPatch) -> None:
    _public_dns(monkeypatch)
    creds = _credentials()
    creds["notion"]["rate_limit"] = {"requests": 1, "per_seconds": 60}
    broker = RequestBroker(credentials=creds, config=_broker_config())
    responses.add(
        responses.POST,
        "https://api.notion.com/v1/pages",
        json={"ok": True},
        status=200,
        headers={"Content-Type": "application/json"},
    )

    first = broker.handle(
        {
            "action": "http_request",
            "integration": "notion",
            "method": "POST",
            "url": "https://api.notion.com/v1/pages",
            "headers": {},
        }
    )
    second = broker.handle(
        {
            "action": "http_request",
            "integration": "notion",
            "method": "POST",
            "url": "https://api.notion.com/v1/pages",
            "headers": {},
        }
    )

    assert first["status_code"] == 200
    assert second == {
        "success": False,
        "error": "rate_limited",
        "reason": "rate limit exceeded for integration 'notion'",
    }


@responses.activate
def test_handle_web_fetch_returns_raw_html_body(monkeypatch: pytest.MonkeyPatch) -> None:
    _public_dns(monkeypatch)
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    html_body = "<html><body><article>Main text</article></body></html>"
    responses.add(
        responses.GET,
        "https://example.com/page",
        body=html_body,
        status=200,
        headers={"Content-Type": "text/html; charset=utf-8"},
    )

    result = broker.handle({"action": "web_fetch", "url": "https://example.com/page"})

    assert result["success"] is True
    assert result["status_code"] == 200
    assert isinstance(result["headers"], dict)
    assert result["body"] == html_body
    assert result["truncated"] is False
    assert "text" not in result
    assert "content_type" not in result
    assert "title" not in result


@responses.activate
def test_handle_web_fetch_truncates_to_max_response_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    _public_dns(monkeypatch)
    config = _broker_config()
    config["web_fetch"] = {"max_response_bytes": 8}
    broker = RequestBroker(credentials=_credentials(), config=config)
    responses.add(
        responses.GET,
        "https://example.com/page",
        body="0123456789abcdef",
        status=200,
        headers={"Content-Type": "text/plain"},
    )

    result = broker.handle({"action": "web_fetch", "url": "https://example.com/page"})

    assert result["success"] is True
    assert result["body"] == "01234567"
    assert result["truncated"] is True


@responses.activate
def test_handle_web_fetch_decodes_utf8_text_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    _mapped_dns(monkeypatch, {"example.com": "93.184.216.34"})
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    responses.add(
        responses.GET,
        "https://example.com/utf8",
        body="snowman ☃".encode(),
        status=200,
        headers={"Content-Type": "text/plain; charset=utf-8"},
    )

    result = broker.handle({"action": "web_fetch", "url": "https://example.com/utf8"})

    assert result["success"] is True
    assert result["body"] == "snowman ☃"
    assert result["truncated"] is False


@responses.activate
def test_handle_web_fetch_decodes_non_utf8_with_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mapped_dns(monkeypatch, {"example.com": "93.184.216.34"})
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    responses.add(
        responses.GET,
        "https://example.com/latin1",
        body=b"caf\xe9",
        status=200,
        headers={"Content-Type": "text/plain; charset=iso-8859-1"},
    )

    result = broker.handle({"action": "web_fetch", "url": "https://example.com/latin1"})

    assert result["success"] is True
    assert result["body"] == "caf\ufffd"
    assert result["truncated"] is False


@responses.activate
def test_handle_web_search_normalizes_brave() -> None:
    config = _broker_config()
    config["web_search"] = {
        "endpoint": "https://search.example.com/search",
        "format": "brave",
        "max_results": 10,
    }
    broker = RequestBroker(credentials=_credentials(), config=config)
    responses.add(
        responses.GET,
        "https://search.example.com/search",
        json={
            "web": {
                "results": [
                    {"title": "A", "url": "https://a.example", "description": "Snippet A"},
                    {"title": "B", "url": "https://b.example", "description": "Snippet B"},
                ]
            }
        },
        status=200,
        headers={"Content-Type": "application/json"},
    )

    result = broker.handle({"action": "web_search", "query": "test"})

    assert result == {
        "success": True,
        "results": [
            {"title": "A", "url": "https://a.example", "snippet": "Snippet A"},
            {"title": "B", "url": "https://b.example", "snippet": "Snippet B"},
        ],
    }


@responses.activate
def test_handle_web_search_normalizes_searxng() -> None:
    config = _broker_config()
    config["web_search"] = {
        "endpoint": "https://search.example.com/search",
        "format": "searxng",
        "max_results": 10,
    }
    broker = RequestBroker(credentials=_credentials(), config=config)
    responses.add(
        responses.GET,
        "https://search.example.com/search",
        json={
            "results": [
                {"title": "X", "url": "https://x.example", "content": "Snippet X"},
                {"title": "Y", "url": "https://y.example", "content": "Snippet Y"},
            ]
        },
        status=200,
        headers={"Content-Type": "application/json"},
    )

    result = broker.handle({"action": "web_search", "query": "test"})

    assert result == {
        "success": True,
        "results": [
            {"title": "X", "url": "https://x.example", "snippet": "Snippet X"},
            {"title": "Y", "url": "https://y.example", "snippet": "Snippet Y"},
        ],
    }


def test_handle_web_search_denies_when_web_search_integration_absent() -> None:
    credentials = _credentials()
    credentials.pop("_web_search")
    broker = RequestBroker(credentials=credentials, config=_broker_config())

    result = broker.handle({"action": "web_search", "query": "test"})

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "web_search integration not configured" in str(result.get("reason", ""))
    assert result["integration"] == "_web_search"


@responses.activate
def test_handle_web_search_denies_allowed_hosts_mismatch() -> None:
    config = _broker_config()
    config["web_search"] = {
        "endpoint": "https://wrong.example.com/search",
        "format": "brave",
        "max_results": 10,
    }
    broker = RequestBroker(credentials=_credentials(), config=config)

    result = broker.handle({"action": "web_search", "query": "test"})

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "allowed_hosts" in str(result.get("reason", ""))
    assert len(responses.calls) == 0


@responses.activate
def test_handle_web_search_denies_allowed_paths_mismatch() -> None:
    config = _broker_config()
    config["web_search"] = {
        "endpoint": "https://search.example.com/private",
        "format": "brave",
        "max_results": 10,
    }
    credentials = _credentials()
    credentials["_web_search"] = {
        **credentials["_web_search"],
        "allowed_paths": ["/search"],
    }
    broker = RequestBroker(credentials=credentials, config=config)

    result = broker.handle({"action": "web_search", "query": "test"})

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "allowed_paths" in str(result.get("reason", ""))
    assert len(responses.calls) == 0


def test_handle_web_search_denies_http_by_default() -> None:
    config = _broker_config()
    config["web_search"] = {
        "endpoint": "http://search.example.com/search",
        "format": "brave",
        "max_results": 10,
    }
    broker = RequestBroker(credentials=_credentials(), config=config)

    result = broker.handle({"action": "web_search", "query": "test"})

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "allowed_schemes" in str(result.get("reason", ""))


@responses.activate
def test_handle_web_search_allows_http_when_explicit() -> None:
    config = _broker_config()
    config["web_search"] = {
        "endpoint": "http://search.example.com/search",
        "format": "brave",
        "max_results": 10,
    }
    creds = _credentials()
    creds["_web_search"]["allowed_schemes"] = ["http"]
    broker = RequestBroker(credentials=creds, config=config)
    responses.add(
        responses.GET,
        "http://search.example.com/search",
        json={
            "web": {
                "results": [
                    {"title": "A", "url": "https://a.example", "description": "Snippet A"},
                ]
            }
        },
        status=200,
        headers={"Content-Type": "application/json"},
    )

    result = broker.handle({"action": "web_search", "query": "test"})

    assert result == {
        "success": True,
        "results": [
            {"title": "A", "url": "https://a.example", "snippet": "Snippet A"},
        ],
    }


def test_handle_list_integrations_via_host_service_registration() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    server = HostServiceServer()
    server.register("broker", broker.handle)
    client = BrokerClient(server)

    result = client.call("broker", {"action": "list_integrations"})

    assert result == {"success": True, "integrations": ["notion"]}
