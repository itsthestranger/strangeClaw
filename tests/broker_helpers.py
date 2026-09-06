"""Shared fixtures and fakes for request-broker tests.

Imported by both ``tests/test_broker.py`` (broad behavioural coverage) and the
security regression tests under ``tests/regressions/`` so the two never
maintain divergent copies of the same policy, credentials, or DNS fakes.
"""

from __future__ import annotations

import socket

import pytest

from sandbox.broker import Policy, RequestBroker


def _broker() -> RequestBroker:
    return RequestBroker(credentials={}, config={})


def _policy() -> Policy:
    return Policy(
        name="notion",
        auth_type="bearer",
        token="notion-secret-token",
        header_name="Authorization",
        allowed_methods=("GET",),
        allowed_hosts=("api.notion.com",),
        allowed_paths=("/v1/*",),
        allowed_schemes=("https",),
        protected_headers=("Authorization",),
        default_headers={},
        max_response_bytes=4096,
        rate_limit_requests=None,
        rate_limit_period_seconds=None,
    )


def _broker_config() -> dict[str, object]:
    return {
        "broker": {
            "public_policy": {
                "enabled": True,
                "allowed_methods": ["GET"],
                "max_response_bytes": 4096,
            }
        },
        "web_fetch": {"max_response_bytes": 4096},
        "web_search": {
            "endpoint": "https://search.example.com/search",
            "format": "brave",
            "max_results": 10,
        },
    }


def _credentials() -> dict[str, dict[str, object]]:
    return {
        "notion": {
            "name": "notion",
            "auth_type": "bearer",
            "token": "notion-secret-token",
            "allowed_hosts": ["api.notion.com"],
            "allowed_methods": ["GET", "POST"],
            "allowed_paths": ["/v1/*"],
            "allowed_schemes": ["https"],
            "protected_headers": ["Authorization"],
            "default_headers": {"Notion-Version": "2022-06-28"},
            "max_response_bytes": 4096,
            "rate_limit": {"requests": 10, "per_seconds": 1},
        },
        "_web_search": {
            "name": "_web_search",
            "auth_type": "header",
            "header_name": "X-Subscription-Token",
            "token": "search-secret-token",
            "allowed_hosts": ["search.example.com"],
            "allowed_methods": ["GET"],
            "allowed_paths": ["/*"],
            "allowed_schemes": ["https"],
            "protected_headers": ["Authorization"],
            "default_headers": {},
            "max_response_bytes": 4096,
            "rate_limit": None,
        },
        "_internal": {
            "name": "_internal",
            "auth_type": "header",
            "token": "hidden-token",
            "allowed_hosts": ["internal.example.com"],
            "allowed_methods": ["GET"],
            "allowed_paths": ["/*"],
            "allowed_schemes": ["https"],
            "protected_headers": ["Authorization"],
            "default_headers": {},
            "max_response_bytes": 4096,
            "rate_limit": None,
        },
    }


def _fake_getaddrinfo(ip: str) -> list[tuple[object, object, object, object, tuple[str, int]]]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]


def _public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: _fake_getaddrinfo("93.184.216.34"),
    )


def _mapped_dns(
    monkeypatch: pytest.MonkeyPatch,
    mapping: dict[str, str],
) -> None:
    def _resolver(
        host: str,
        port: object,
    ) -> list[tuple[object, object, object, object, tuple[str, int]]]:
        _ = port
        ip = mapping.get(host, "93.184.216.34")
        return _fake_getaddrinfo(ip)

    monkeypatch.setattr(socket, "getaddrinfo", _resolver)


class _FakeResponse:
    status_code = 200
    headers = {"Content-Type": "text/plain"}
    encoding = "utf-8"

    def iter_content(self, chunk_size: int = 8192) -> list[bytes]:
        _ = chunk_size
        return [b"ok"]
