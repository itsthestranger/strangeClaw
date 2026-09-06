"""Regression tests for per-hop redirect re-validation in the request broker.

Guards against a redirect response being used to smuggle a request past policy
or SSRF checks (tasks C5.12 and C7.6). The broker re-validates every redirect
hop against the integration's policy (host, path, scheme) and against SSRF
address-class rules before following it, and never forwards the integration's
credential to a hop outside its allowed hosts.
"""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import patch

import pytest
import responses

from sandbox.broker import RequestBroker
from tests.broker_helpers import _broker_config, _credentials, _mapped_dns


def test_execute_policy_request_helper_denies_disallowed_redirect_host() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    policy = broker._policies["notion"]

    def _fake_execute_with_redirects(
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        max_bytes: int,
        redirect_guard: Callable[[str, str], dict[str, object] | None] | None,
    ) -> dict[str, object]:
        _ = (method, url, headers, body, max_bytes)
        assert redirect_guard is not None
        denied = redirect_guard("https://evil.example.com/v1/pages", "GET")
        assert denied is not None
        return denied

    with patch.object(broker, "_execute_with_redirects", side_effect=_fake_execute_with_redirects):
        result = broker._execute_policy_request(
            policy=policy,
            integration_name="notion",
            method="GET",
            url="https://api.notion.com/v1/pages",
            model_headers={},
            body=None,
        )

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert result["integration"] == "notion"
    assert result["requested_method"] == "GET"
    assert result["requested_url"] == "https://evil.example.com/v1/pages"


@responses.activate
def test_handle_web_search_redirect_to_disallowed_host_is_denied() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    responses.add(
        responses.GET,
        "https://search.example.com/search",
        status=302,
        headers={"Location": "https://evil.example.com/search"},
    )

    result = broker.handle({"action": "web_search", "query": "test"})

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "allowed_hosts" in str(result.get("reason", ""))
    assert len(responses.calls) == 1
    request_headers = responses.calls[0].request.headers
    assert "X-Subscription-Token" in request_headers


@responses.activate
def test_redirect_denials_match_between_http_request_and_web_search() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    responses.add(
        responses.GET,
        "https://api.notion.com/v1/pages",
        status=302,
        headers={"Location": "https://evil.example.com/v1/pages"},
    )
    responses.add(
        responses.GET,
        "https://search.example.com/search",
        status=302,
        headers={"Location": "https://evil.example.com/search"},
    )

    http_result = broker.handle(
        {
            "action": "http_request",
            "integration": "notion",
            "method": "GET",
            "url": "https://api.notion.com/v1/pages",
            "headers": {},
            "body": None,
        }
    )
    search_result = broker.handle({"action": "web_search", "query": "test"})

    assert http_result["success"] is False
    assert search_result["success"] is False
    assert http_result["error"] == "policy_denied"
    assert search_result["error"] == "policy_denied"
    assert http_result["requested_method"] == "GET"
    assert search_result["requested_method"] == "GET"
    assert http_result["integration"] == "notion"
    assert search_result["integration"] == "_web_search"
    assert "allowed_hosts" in str(http_result.get("reason", ""))
    assert "allowed_hosts" in str(search_result.get("reason", ""))


@pytest.mark.parametrize("location_header_name", ["Location", "location"])
@responses.activate
def test_handle_http_request_public_redirect_to_loopback_is_denied(
    monkeypatch: pytest.MonkeyPatch,
    location_header_name: str,
) -> None:
    _mapped_dns(
        monkeypatch,
        {
            "public.example.com": "93.184.216.34",
            "127.0.0.1": "127.0.0.1",
        },
    )
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    responses.add(
        responses.GET,
        "https://public.example.com/start",
        status=302,
        headers={location_header_name: "http://127.0.0.1/private"},
    )

    result = broker.handle(
        {
            "action": "http_request",
            "method": "GET",
            "url": "https://public.example.com/start",
            "headers": {},
            "body": None,
        }
    )

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "SSRF" in str(result.get("reason", ""))
    assert len(responses.calls) == 1


@responses.activate
def test_handle_http_request_public_redirect_to_unsupported_scheme_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mapped_dns(monkeypatch, {"public.example.com": "93.184.216.34"})
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    responses.add(
        responses.GET,
        "https://public.example.com/start",
        status=302,
        headers={"Location": "ftp://public.example.com/private"},
    )

    result = broker.handle(
        {
            "action": "http_request",
            "method": "GET",
            "url": "https://public.example.com/start",
            "headers": {},
            "body": None,
        }
    )

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "allowed_schemes" in str(result.get("reason", ""))
    assert len(responses.calls) == 1


@responses.activate
def test_handle_web_fetch_redirect_to_reserved_address_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mapped_dns(
        monkeypatch,
        {
            "example.com": "93.184.216.34",
            "192.168.1.10": "192.168.1.10",
        },
    )
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    responses.add(
        responses.GET,
        "https://example.com/start",
        status=302,
        headers={"Location": "http://192.168.1.10/internal"},
    )

    result = broker.handle({"action": "web_fetch", "url": "https://example.com/start"})

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "SSRF" in str(result.get("reason", ""))
    assert len(responses.calls) == 1


@responses.activate
def test_handle_http_request_named_integration_redirect_to_disallowed_host_is_denied() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    responses.add(
        responses.GET,
        "https://api.notion.com/v1/pages",
        status=302,
        headers={"Location": "https://evil.example.com/v1/pages"},
    )

    result = broker.handle(
        {
            "action": "http_request",
            "integration": "notion",
            "method": "GET",
            "url": "https://api.notion.com/v1/pages",
            "headers": {},
            "body": None,
        }
    )

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "allowed_hosts" in str(result.get("reason", ""))
    assert len(responses.calls) == 1


@responses.activate
def test_handle_http_request_named_integration_redirect_to_disallowed_path_is_denied() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    responses.add(
        responses.GET,
        "https://api.notion.com/v1/pages",
        status=302,
        headers={"Location": "https://api.notion.com/admin"},
    )

    result = broker.handle(
        {
            "action": "http_request",
            "integration": "notion",
            "method": "GET",
            "url": "https://api.notion.com/v1/pages",
            "headers": {},
            "body": None,
        }
    )

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "allowed_paths" in str(result.get("reason", ""))
    assert len(responses.calls) == 1


@responses.activate
def test_handle_http_request_named_integration_no_credential_forward_to_disallowed_redirect_host(
) -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    responses.add(
        responses.GET,
        "https://api.notion.com/v1/pages",
        status=302,
        headers={"Location": "https://evil.example.com/v1/pages"},
    )

    result = broker.handle(
        {
            "action": "http_request",
            "integration": "notion",
            "method": "GET",
            "url": "https://api.notion.com/v1/pages",
            "headers": {},
            "body": None,
        }
    )

    assert result["success"] is False
    assert len(responses.calls) == 1
    first_request_headers = responses.calls[0].request.headers
    assert "Authorization" in first_request_headers


@pytest.mark.parametrize("location_header_name", ["Location", "location"])
@responses.activate
def test_handle_http_request_named_integration_redirect_within_policy_succeeds(
    location_header_name: str,
) -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    responses.add(
        responses.GET,
        "https://api.notion.com/v1/pages",
        status=302,
        headers={location_header_name: "https://api.notion.com/v1/pages/next"},
    )
    responses.add(
        responses.GET,
        "https://api.notion.com/v1/pages/next",
        json={"ok": True},
        status=200,
        headers={"Content-Type": "application/json"},
    )

    result = broker.handle(
        {
            "action": "http_request",
            "integration": "notion",
            "method": "GET",
            "url": "https://api.notion.com/v1/pages",
            "headers": {},
            "body": None,
        }
    )

    assert result["status_code"] == 200
    assert len(responses.calls) == 2


@responses.activate
def test_handle_http_request_redirect_loop_returns_structured_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mapped_dns(monkeypatch, {"public.example.com": "93.184.216.34"})
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())
    responses.add(
        responses.GET,
        "https://public.example.com/r1",
        status=302,
        headers={"Location": "https://public.example.com/r2"},
    )
    responses.add(
        responses.GET,
        "https://public.example.com/r2",
        status=302,
        headers={"Location": "https://public.example.com/r3"},
    )
    responses.add(
        responses.GET,
        "https://public.example.com/r3",
        status=302,
        headers={"Location": "https://public.example.com/r4"},
    )
    responses.add(
        responses.GET,
        "https://public.example.com/r4",
        status=302,
        headers={"Location": "https://public.example.com/r5"},
    )
    responses.add(
        responses.GET,
        "https://public.example.com/r5",
        status=302,
        headers={"Location": "https://public.example.com/r6"},
    )
    responses.add(
        responses.GET,
        "https://public.example.com/r6",
        status=302,
        headers={"Location": "https://public.example.com/r7"},
    )

    result = broker.handle(
        {
            "action": "http_request",
            "method": "GET",
            "url": "https://public.example.com/r1",
            "headers": {},
            "body": None,
        }
    )

    assert result == {
        "success": False,
        "error": "too_many_redirects",
        "detail": "redirect limit exceeded (5) for https://public.example.com/r1",
    }
    assert len(responses.calls) == 6
