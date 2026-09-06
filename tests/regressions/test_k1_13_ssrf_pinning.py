"""Regression tests for SSRF resolved-IP pinning and the denied-host list (K1.13).

The attack: ``_ssrf_check`` resolved the target hostname and rejected private,
loopback, link-local and other blocked address classes, and then handed the
original *URL* to ``requests``, which resolved the name a second time when it
opened the connection. A DNS-rebinding server only has to answer with a public
address for the check and a private one for the connect to walk the broker
straight into host-local infrastructure.

The fix has two halves:

* a denied-host glob list evaluated *before* the resolver is ever called, so
  names that front metadata services and internal zones never get a DNS answer
  that could be lied about; and
* resolved-IP pinning: the address that passed the check is the address the
  socket connects to. ``_PinnedHostAdapter`` routes the connection to that IP
  while keeping the original hostname for the ``Host`` header, for SNI, and for
  certificate hostname verification, so the second DNS answer is never used.

Every redirect hop is re-checked and re-pinned from its own resolution, and a
failure to build or mount the pinned adapter denies the request rather than
falling back to an unpinned, re-resolving connect.
"""

from __future__ import annotations

import http.server
import shutil
import socket
import ssl
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import requests
from requests import PreparedRequest
from requests.adapters import HTTPAdapter

from sandbox.broker import RequestBroker, _PinnedHostAdapter
from tests.broker_helpers import _broker_config, _credentials, _fake_getaddrinfo

_PUBLIC_IP = "93.184.216.34"
_OTHER_PUBLIC_IP = "104.16.132.229"
_PUBLIC_IPV6 = "2606:2800:220:1:248:1893:25c8:1946"


@dataclass
class _SendRecord:
    """One outbound send, captured at the transport-adapter boundary."""

    adapter: HTTPAdapter
    url: str
    headers: dict[str, str]


def _fake_response(
    request: PreparedRequest,
    status: int,
    headers: dict[str, str],
) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.url = str(request.url)
    response.request = request
    response.encoding = "utf-8"
    response.headers.update({"Content-Type": "text/plain", **headers})
    response._content = b"ok"
    response._content_consumed = True
    return response


def _capture_sends(
    monkeypatch: pytest.MonkeyPatch,
    scripted: dict[str, tuple[int, dict[str, str]]] | None = None,
) -> list[_SendRecord]:
    """Record every adapter send and answer it without touching the network.

    Patching ``HTTPAdapter.send`` is the same seam the ``responses`` library
    uses. ``add_headers`` is invoked first because the real ``send`` calls it,
    and that is where the pinned adapter restores the original ``Host`` header.
    """
    records: list[_SendRecord] = []
    script = scripted or {}

    def _send(self: HTTPAdapter, request: PreparedRequest, **kwargs: Any) -> requests.Response:
        self.add_headers(request, **kwargs)
        url = str(request.url)
        sent_headers = {str(key): str(value) for key, value in request.headers.items()}
        records.append(_SendRecord(self, url, sent_headers))
        status, headers = script.get(url, (200, {}))
        return _fake_response(request, status, headers)

    monkeypatch.setattr(HTTPAdapter, "send", _send)
    return records


class _CountingResolver:
    """``getaddrinfo`` stand-in that records how often it was consulted."""

    def __init__(self, answers: dict[str, list[str]] | None = None) -> None:
        self.answers = answers or {}
        self.calls: list[str] = []

    def __call__(self, host: str, port: object = None) -> Sequence[tuple[object, ...]]:
        _ = port
        self.calls.append(host)
        queue = self.answers.get(host)
        if queue is None:
            return _fake_getaddrinfo(_PUBLIC_IP)
        ip = queue[0] if len(queue) == 1 else queue.pop(0)
        if ":" in ip:
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, 0, 0, 0))]
        return _fake_getaddrinfo(ip)


def _public_broker() -> RequestBroker:
    return RequestBroker(credentials=_credentials(), config=_broker_config())


def test_dns_rebinding_connects_to_the_first_validated_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Public answer for the pre-flight check, private answer for every later
    # resolution. The connection must use the first, validated address.
    resolver = _CountingResolver({"example.com": [_PUBLIC_IP, "127.0.0.1"]})
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    sends = _capture_sends(monkeypatch)

    result = _public_broker().handle({"action": "web_fetch", "url": "https://example.com/page"})

    assert result["success"] is True
    assert len(sends) == 1
    adapter = sends[0].adapter
    assert isinstance(adapter, _PinnedHostAdapter)
    assert adapter.pinned_ip == _PUBLIC_IP
    assert adapter.connect_host == _PUBLIC_IP
    assert sends[0].headers["Host"] == "example.com"
    # The session-level URL is untouched, so nothing downstream sees an IP URL.
    assert sends[0].url == "https://example.com/page"


def test_first_dns_answer_private_is_denied_before_any_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = _CountingResolver({"example.com": ["127.0.0.1", _PUBLIC_IP]})
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    sends = _capture_sends(monkeypatch)

    result = _public_broker().handle({"action": "web_fetch", "url": "https://example.com/page"})

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "resolves to blocked address 127.0.0.1" in str(result["reason"])
    assert sends == []


def test_pinned_adapter_passes_original_hostname_for_sni_and_cert_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _PinnedHostAdapter(
        hostname="example.com",
        pinned_ip=_PUBLIC_IP,
        port=443,
        scheme="https",
    )
    captured: dict[str, Any] = {}

    def _connection_from_host(**kwargs: Any) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(adapter.poolmanager, "connection_from_host", _connection_from_host)
    request = requests.Request("GET", "https://example.com/page").prepare()

    adapter.get_connection_with_tls_context(request, verify=True)

    assert captured["host"] == _PUBLIC_IP
    assert captured["port"] == 443
    assert captured["scheme"] == "https"
    pool_kwargs = captured["pool_kwargs"]
    assert pool_kwargs["server_hostname"] == "example.com"
    assert pool_kwargs["assert_hostname"] == "example.com"
    # Certificate verification stays on: requests' own CERT_REQUIRED survives.
    assert pool_kwargs["cert_reqs"] == "CERT_REQUIRED"


def test_pinned_adapter_omits_tls_kwargs_for_plain_http(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _PinnedHostAdapter(
        hostname="example.com",
        pinned_ip=_PUBLIC_IP,
        port=8080,
        scheme="http",
    )
    captured: dict[str, Any] = {}

    def _connection_from_host(**kwargs: Any) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(adapter.poolmanager, "connection_from_host", _connection_from_host)
    request = requests.Request("GET", "http://example.com:8080/page").prepare()

    adapter.get_connection_with_tls_context(request, verify=True)

    assert captured["host"] == _PUBLIC_IP
    assert captured["port"] == 8080
    assert "server_hostname" not in captured["pool_kwargs"]
    assert "assert_hostname" not in captured["pool_kwargs"]


def test_pinned_adapter_host_header_keeps_non_default_port() -> None:
    adapter = _PinnedHostAdapter(
        hostname="example.com",
        pinned_ip=_PUBLIC_IP,
        port=8443,
        scheme="https",
    )
    request = requests.Request("GET", "https://example.com:8443/page").prepare()

    adapter.add_headers(request)

    assert request.headers["Host"] == "example.com:8443"
    assert adapter.host_header == "example.com:8443"


def test_pinning_failure_denies_instead_of_connecting_unpinned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = _CountingResolver({"example.com": [_PUBLIC_IP]})
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    sends = _capture_sends(monkeypatch)

    def _explode(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("adapter unavailable")

    monkeypatch.setattr(_PinnedHostAdapter, "__init__", _explode)

    result = _public_broker().handle({"action": "web_fetch", "url": "https://example.com/page"})

    assert result["success"] is False
    assert result["error"] == "pinning_failed"
    assert "adapter unavailable" in str(result["detail"])
    assert sends == []


def test_redirect_hop_is_repinned_to_its_own_resolved_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = _CountingResolver(
        {
            "first.example.com": [_PUBLIC_IP],
            "second.example.com": [_OTHER_PUBLIC_IP],
        }
    )
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    sends = _capture_sends(
        monkeypatch,
        {
            "https://first.example.com/start": (
                302,
                {"Location": "https://second.example.com/next"},
            )
        },
    )
    sessions: list[requests.Session] = []
    original_init = requests.Session.__init__

    def _init(self: requests.Session) -> None:
        original_init(self)
        sessions.append(self)

    monkeypatch.setattr(requests.Session, "__init__", _init)

    result = _public_broker().handle(
        {"action": "web_fetch", "url": "https://first.example.com/start"}
    )

    assert result["success"] is True
    assert [record.url for record in sends] == [
        "https://first.example.com/start",
        "https://second.example.com/next",
    ]
    first, second = (record.adapter for record in sends)
    assert isinstance(first, _PinnedHostAdapter)
    assert isinstance(second, _PinnedHostAdapter)
    assert first.pinned_ip == _PUBLIC_IP
    assert second.pinned_ip == _OTHER_PUBLIC_IP
    assert sends[1].headers["Host"] == "second.example.com"
    # One fresh Session (and therefore one fresh connection pool) per hop, so a
    # pinned connection is never reused for a different hop's host.
    assert len(sessions) == 2
    assert first is not second


def test_ipv6_pin_uses_a_bracketed_literal(monkeypatch: pytest.MonkeyPatch) -> None:
    resolver = _CountingResolver({"v6.example.com": [_PUBLIC_IPV6]})
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    sends = _capture_sends(monkeypatch)

    result = _public_broker().handle({"action": "web_fetch", "url": "https://v6.example.com/page"})

    assert result["success"] is True
    adapter = sends[0].adapter
    assert isinstance(adapter, _PinnedHostAdapter)
    assert adapter.pinned_ip == _PUBLIC_IPV6
    assert adapter.connect_host == f"[{_PUBLIC_IPV6}]"
    assert sends[0].headers["Host"] == "v6.example.com"


@pytest.mark.parametrize(
    ("host", "pattern"),
    [
        ("localhost", "localhost"),
        ("LOCALHOST", "localhost"),
        ("foo.internal", "*.internal"),
        ("metadata.google.internal", "metadata.google.internal"),
        ("169.254.169.254", "169.254.169.254"),
        ("a.local", "*.local"),
    ],
)
def test_denied_hosts_are_rejected_before_dns(
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    pattern: str,
) -> None:
    resolver = _CountingResolver()
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    sends = _capture_sends(monkeypatch)

    result = _public_broker().handle({"action": "web_fetch", "url": f"http://{host}/x"})

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert result["reason"] == f"SSRF: host '{host.lower()}' matches denied pattern '{pattern}'"
    assert resolver.calls == []
    assert sends == []


def test_host_outside_the_denied_list_proceeds(monkeypatch: pytest.MonkeyPatch) -> None:
    resolver = _CountingResolver({"example.com": [_PUBLIC_IP]})
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    sends = _capture_sends(monkeypatch)

    result = _public_broker().handle({"action": "web_fetch", "url": "https://example.com/page"})

    assert result["success"] is True
    assert resolver.calls == ["example.com"]
    assert len(sends) == 1


def test_configured_denied_hosts_replace_the_default_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver = _CountingResolver({"localhost": [_PUBLIC_IP]})
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    _capture_sends(monkeypatch)
    config = _broker_config()
    config["broker"]["public_policy"]["denied_hosts"] = ["*.Corp.Example"]  # type: ignore[index]
    broker = RequestBroker(credentials=_credentials(), config=config)

    denied = broker.handle({"action": "web_fetch", "url": "https://db.corp.example/x"})
    allowed = broker.handle({"action": "web_fetch", "url": "http://localhost/x"})

    assert denied["success"] is False
    assert denied["reason"] == (
        "SSRF: host 'db.corp.example' matches denied pattern '*.corp.example'"
    )
    # "localhost" is only in the default list, which the explicit list replaced.
    assert allowed["success"] is True


@pytest.mark.parametrize("configured", ["localhost", [], ["ok.example", ""], [1]])
def test_malformed_denied_hosts_falls_back_to_the_default(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    configured: object,
) -> None:
    resolver = _CountingResolver()
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    _capture_sends(monkeypatch)
    config = _broker_config()
    config["broker"]["public_policy"]["denied_hosts"] = configured  # type: ignore[index]

    with caplog.at_level("WARNING"):
        broker = RequestBroker(credentials=_credentials(), config=config)

    assert "denied_hosts" in caplog.text
    result = broker.handle({"action": "web_fetch", "url": "http://localhost/x"})
    assert result["success"] is False
    assert "matches denied pattern 'localhost'" in str(result["reason"])
    assert resolver.calls == []


class _OkHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format: str, *args: Any) -> None:
        _ = (format, args)


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl is not on PATH")
def test_pinned_https_still_verifies_the_certificate_hostname(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pinned connection to a real TLS server keeps hostname verification.

    The socket goes to 127.0.0.1, but the certificate is matched against the
    hostname in the URL: ``localhost`` succeeds, a different name fails.
    """
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", "1",
            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
        ],
        check=True,
        capture_output=True,
    )  # fmt: skip
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=str(cert), keyfile=str(key))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OkHandler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    original_init = requests.Session.__init__

    def _init(self: requests.Session) -> None:
        original_init(self)
        self.verify = str(cert)

    monkeypatch.setattr(requests.Session, "__init__", _init)
    broker = RequestBroker(credentials={}, config={})
    try:
        matched = broker._execute(
            "GET", f"https://localhost:{port}/", {}, None, 1024, pinned_ip="127.0.0.1"
        )
        mismatched = broker._execute(
            "GET", f"https://other.example:{port}/", {}, None, 1024, pinned_ip="127.0.0.1"
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert matched["success"] is True
    assert matched["status_code"] == 200
    assert mismatched["success"] is False
    assert mismatched["error"] == "SSLError"
