"""Regression tests for SSRF protection in the request broker.

Guards against the broker being used to reach internal, loopback, or
link-local network addresses via `_ssrf_check` DNS resolution (tasks C5.4 and
C5.21). The broker resolves the target host before connecting and rejects any
resolved address that falls in a private, loopback, link-local, unspecified,
multicast, or IPv4-mapped-IPv6 range, as well as any unsupported URL scheme,
before a public (unauthenticated) or web-fetch request is allowed to proceed.
"""

from __future__ import annotations

import socket

import pytest

from sandbox.broker import PolicyResult, RequestBroker
from tests.broker_helpers import _broker, _broker_config, _credentials, _fake_getaddrinfo


def _fake_getaddrinfo_v6(
    ip: str,
) -> list[tuple[object, object, object, object, tuple[str, int, int, int]]]:
    return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, 0, 0, 0))]


def test_ssrf_check_denies_unsupported_scheme() -> None:
    broker = _broker()

    result = broker._ssrf_check("ftp://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason="unsupported URL scheme 'ftp' for public URL policy",
    )


def test_ssrf_check_denies_10_slash_8(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: _fake_getaddrinfo("10.1.2.3"))

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason="SSRF: example.com resolves to blocked address 10.1.2.3",
    )


def test_ssrf_check_denies_172_16_slash_12(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: _fake_getaddrinfo("172.16.12.34"),
    )

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason="SSRF: example.com resolves to blocked address 172.16.12.34",
    )


def test_ssrf_check_denies_192_168_slash_16(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: _fake_getaddrinfo("192.168.55.9"),
    )

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason="SSRF: example.com resolves to blocked address 192.168.55.9",
    )


def test_ssrf_check_denies_127_slash_8(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: _fake_getaddrinfo("127.0.0.1"),
    )

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason="SSRF: example.com resolves to blocked address 127.0.0.1",
    )


def test_ssrf_check_denies_169_254_slash_16(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: _fake_getaddrinfo("169.254.22.7"),
    )

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason="SSRF: example.com resolves to blocked address 169.254.22.7",
    )


def test_ssrf_check_denies_ipv4_unspecified(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: _fake_getaddrinfo("0.0.0.0"))

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason="SSRF: example.com resolves to blocked address 0.0.0.0",
    )


def test_ssrf_check_denies_ipv4_multicast(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: _fake_getaddrinfo("224.0.0.1"),
    )

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason="SSRF: example.com resolves to blocked address 224.0.0.1",
    )


def test_ssrf_check_denies_ipv6_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: _fake_getaddrinfo_v6("::1"))

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason="SSRF: example.com resolves to blocked address ::1",
    )


def test_ssrf_check_denies_ipv6_unique_local(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: _fake_getaddrinfo_v6("fc00::1234"),
    )

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason="SSRF: example.com resolves to blocked address fc00::1234",
    )


def test_ssrf_check_denies_ipv6_link_local(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: _fake_getaddrinfo_v6("fe80::1"),
    )

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason="SSRF: example.com resolves to blocked address fe80::1",
    )


def test_ssrf_check_denies_ipv6_multicast(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: _fake_getaddrinfo_v6("ff02::1"),
    )

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason="SSRF: example.com resolves to blocked address ff02::1",
    )


def test_ssrf_check_denies_ipv6_unspecified(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: _fake_getaddrinfo_v6("::"))

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason="SSRF: example.com resolves to blocked address ::",
    )


@pytest.mark.parametrize(
    ("mapped_ipv6", "expected_ipv4"),
    [
        ("::ffff:127.0.0.1", "127.0.0.1"),
        ("::ffff:10.0.0.1", "10.0.0.1"),
        ("::ffff:169.254.1.1", "169.254.1.1"),
    ],
)
def test_ssrf_check_denies_ipv4_mapped_ipv6(
    monkeypatch: pytest.MonkeyPatch,
    mapped_ipv6: str,
    expected_ipv4: str,
) -> None:
    broker = _broker()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: _fake_getaddrinfo_v6(mapped_ipv6),
    )

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason=f"SSRF: example.com resolves to blocked address {expected_ipv4}",
    )


def test_ssrf_check_allows_public_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: _fake_getaddrinfo("93.184.216.34"),
    )

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(allowed=True, reason=None)


def test_ssrf_check_allows_public_ipv6(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: _fake_getaddrinfo_v6("2606:2800:220:1:248:1893:25c8:1946"),
    )

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(allowed=True, reason=None)


def test_ssrf_check_dns_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()

    def _raise_gaierror(host: str, port: object) -> list[object]:
        raise socket.gaierror("no address")

    monkeypatch.setattr(socket, "getaddrinfo", _raise_gaierror)

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason="DNS resolution failed for example.com",
    )


def test_handle_http_request_public_policy_denies_unsupported_scheme() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())

    result = broker.handle(
        {
            "action": "http_request",
            "method": "GET",
            "url": "ftp://public.example.com/data",
            "headers": {},
            "body": None,
        }
    )

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "allowed_schemes" in str(result.get("reason", ""))


def test_handle_web_fetch_denies_unsupported_scheme() -> None:
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())

    result = broker.handle({"action": "web_fetch", "url": "file:///etc/passwd"})

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "unsupported URL scheme" in str(result.get("reason", ""))


def _fake_getaddrinfo_multi(*ips: str) -> list[tuple[object, object, object, object, object]]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in ips]


def test_ssrf_check_denies_when_any_resolved_address_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = _broker()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: _fake_getaddrinfo_multi("93.184.216.34", "10.1.2.3"),
    )

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason="SSRF: example.com resolves to blocked address 10.1.2.3",
    )


def test_ssrf_decision_pins_the_first_approved_address(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: _fake_getaddrinfo_multi("93.184.216.34", "23.192.228.80"),
    )

    decision = broker._ssrf_decision("https://example.com/path")

    assert decision.result == PolicyResult(allowed=True, reason=None)
    assert decision.pinned_ip == "93.184.216.34"


def test_ssrf_decision_pins_the_mapped_ipv4_form(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = _broker()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: _fake_getaddrinfo_v6("::ffff:93.184.216.34"),
    )

    decision = broker._ssrf_decision("https://example.com/path")

    assert decision.result.allowed is True
    assert decision.pinned_ip == "93.184.216.34"


def test_ssrf_check_denies_when_resolution_yields_no_usable_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Nothing to pin to means nothing may be connected to; denying here keeps
    # the broker from falling back to a name-based (re-resolving) connect.
    broker = _broker()
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: [])

    result = broker._ssrf_check("https://example.com/path")

    assert result == PolicyResult(
        allowed=False,
        reason="DNS resolution failed for example.com",
    )


def test_ssrf_check_denies_metadata_host_without_resolving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = _broker()
    calls: list[str] = []

    def _resolver(host: str, port: object) -> list[object]:
        calls.append(host)
        raise AssertionError("denied hosts must never reach the resolver")

    monkeypatch.setattr(socket, "getaddrinfo", _resolver)

    result = broker._ssrf_check("http://metadata.google.internal/computeMetadata/v1/")

    assert result == PolicyResult(
        allowed=False,
        reason=(
            "SSRF: host 'metadata.google.internal' matches denied pattern "
            "'metadata.google.internal'"
        ),
    )
    assert calls == []
