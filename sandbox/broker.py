"""Host-side request broker for policy-validated HTTP/search/fetch execution."""

from __future__ import annotations

import ipaddress
import json
import logging
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from fnmatch import fnmatch
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlsplit, urlunsplit

import requests
from requests import PreparedRequest
from requests.adapters import HTTPAdapter

from host_secrets import list_integration_names

if TYPE_CHECKING:  # pragma: no cover - typing only
    from urllib3.connectionpool import HTTPConnectionPool

LOGGER = logging.getLogger(__name__)
_DEFAULT_PUBLIC_MAX_RESPONSE_BYTES = 524288
_DEFAULT_WEB_FETCH_MAX_RESPONSE_BYTES = 524288
_MAX_REDIRECT_HOPS = 5
_REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}
_PUBLIC_ALLOWED_SCHEMES = {"http", "https"}
_DEFAULT_PORT_BY_SCHEME = {"http": 80, "https": 443}
# Hostnames denied before DNS resolution is even attempted (K1.13). These are
# the names that commonly front cloud/link-local metadata services and internal
# split-horizon zones, where a single malicious DNS answer is enough to reach
# host-local infrastructure. Case-insensitive fnmatch globs.
_DEFAULT_DENIED_HOSTS: tuple[str, ...] = (
    "metadata.google.internal",
    "*.internal",
    "*.local",
    "localhost",
    "169.254.169.254",
)
_Handler = Callable[[dict[str, Any]], dict[str, Any]]


@dataclass
class PolicyResult:
    """Result of validating a broker request against policy."""

    allowed: bool
    reason: str | None


@dataclass(frozen=True)
class SsrfDecision:
    """An SSRF verdict plus the single address the connection must be pinned to.

    ``pinned_ip`` is the first resolved address that passed the address-class
    check. It is ``None`` whenever the verdict denies, so an approved request
    always carries exactly one address and a denied one carries none.
    """

    result: PolicyResult
    pinned_ip: str | None


@dataclass(frozen=True)
class Policy:
    """Normalized broker policy record used by all security-sensitive paths."""

    name: str
    auth_type: str
    token: str
    header_name: str
    allowed_hosts: tuple[str, ...]
    allowed_methods: tuple[str, ...]
    allowed_paths: tuple[str, ...]
    allowed_schemes: tuple[str, ...]
    protected_headers: tuple[str, ...]
    default_headers: dict[str, str]
    max_response_bytes: int
    rate_limit_requests: int | None
    rate_limit_period_seconds: float | None

    @classmethod
    def from_record(cls, name: str, record: dict[str, Any]) -> Policy:
        auth_type_raw = record.get("auth_type")
        if not isinstance(auth_type_raw, str):
            raise ValueError("auth_type must be a string")
        auth_type = auth_type_raw.strip().lower()
        if auth_type not in {"bearer", "header"}:
            raise ValueError("auth_type must be one of: bearer, header")

        token_raw = record.get("token")
        if not isinstance(token_raw, str) or not token_raw:
            raise ValueError("token must be a non-empty string")

        allowed_hosts = _as_string_tuple(record.get("allowed_hosts"), "allowed_hosts")
        allowed_methods_values = _as_string_tuple(record.get("allowed_methods"), "allowed_methods")
        allowed_methods = tuple(item.upper() for item in allowed_methods_values)
        allowed_paths = _as_string_tuple(record.get("allowed_paths"), "allowed_paths")
        allowed_schemes_values = _as_string_tuple(
            record.get("allowed_schemes", ["https"]),
            "allowed_schemes",
        )
        allowed_schemes = tuple(_normalize_allowed_scheme(item) for item in allowed_schemes_values)
        protected_headers_values = _as_string_tuple(
            record.get("protected_headers"),
            "protected_headers",
        )

        default_headers_raw = record.get("default_headers")
        if not isinstance(default_headers_raw, dict):
            raise ValueError("default_headers must be a mapping")
        default_headers: dict[str, str] = {}
        for key, value in default_headers_raw.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError("default_headers must be a mapping of string keys and values")
            default_headers[key] = value

        max_response_bytes = _to_positive_int(record.get("max_response_bytes"))
        if max_response_bytes is None:
            raise ValueError("max_response_bytes must be a positive integer")

        rate_limit = record.get("rate_limit")
        rate_limit_requests: int | None = None
        rate_limit_period_seconds: float | None = None
        if isinstance(rate_limit, dict):
            rate_limit_requests = _to_positive_int(rate_limit.get("requests"))
            rate_limit_period_seconds = _to_positive_float(rate_limit.get("per_seconds"))

        header_name = "Authorization"
        if auth_type == "header":
            header_name_raw = record.get("header_name", "Authorization")
            if not isinstance(header_name_raw, str) or not header_name_raw.strip():
                raise ValueError("header_name must be a non-empty string for header auth")
            header_name = header_name_raw.strip()

        protected_headers = _ensure_protected_header(
            protected_headers_values,
            header_name if auth_type == "header" else None,
        )

        return Policy(
            name=name,
            auth_type=auth_type,
            token=token_raw,
            header_name=header_name,
            allowed_hosts=allowed_hosts,
            allowed_methods=allowed_methods,
            allowed_paths=allowed_paths,
            allowed_schemes=allowed_schemes,
            protected_headers=protected_headers,
            default_headers=default_headers,
            max_response_bytes=max_response_bytes,
            rate_limit_requests=rate_limit_requests,
            rate_limit_period_seconds=rate_limit_period_seconds,
        )


class _PinnedHostAdapter(HTTPAdapter):
    """Transport adapter that connects to one pre-validated IP address.

    The broker resolves and validates a hostname before it connects (see
    ``RequestBroker._ssrf_decision``). Handing the original URL to ``requests``
    would resolve the name a second time at connect time, which is the window a
    DNS-rebinding server needs: answer public for the check, private for the
    connect. This adapter closes that window by routing the connection to the
    address that was actually validated, while everything else stays name-based:

    * the request URL that ``requests`` prepares and logs is untouched;
    * the ``Host`` header is set from the original URL's authority;
    * for HTTPS, SNI (``server_hostname``) and certificate hostname
      verification (``assert_hostname``) both use the original hostname, so
      certificate validation is unchanged and still fails on a mismatch.
    """

    def __init__(self, *, hostname: str, pinned_ip: str, port: int, scheme: str) -> None:
        self.hostname = hostname
        self.pinned_ip = pinned_ip
        self.port = port
        self.scheme = scheme
        self.connect_host = _as_url_host(pinned_ip)
        self.host_header = _host_header(hostname, port, scheme)
        super().__init__()

    def add_headers(self, request: PreparedRequest, **kwargs: Any) -> None:
        super().add_headers(request, **kwargs)
        request.headers["Host"] = self.host_header

    def get_connection_with_tls_context(
        self,
        request: PreparedRequest,
        verify: bool | str,
        proxies: dict[str, str] | None = None,
        cert: str | tuple[str, str] | None = None,
    ) -> HTTPConnectionPool:
        if proxies and requests.utils.select_proxy(request.url or "", proxies) is not None:
            raise RuntimeError("cannot pin a connection that is routed through a proxy")
        host_params, pool_kwargs = self.build_connection_pool_key_attributes(request, verify, cert)
        scheme = str(host_params.get("scheme") or self.scheme).lower()
        return self._connection_from_pin(scheme, _to_int(host_params.get("port")), pool_kwargs)

    def get_connection(
        self,
        url: str,
        proxies: dict[str, str] | None = None,
    ) -> HTTPConnectionPool:
        # Legacy hook, used by requests < 2.32. Overridden so the pin holds on
        # both adapter APIs rather than silently falling back to a name lookup.
        if proxies and requests.utils.select_proxy(url, proxies) is not None:
            raise RuntimeError("cannot pin a connection that is routed through a proxy")
        split = urlsplit(url)
        return self._connection_from_pin(split.scheme.lower(), split.port, {})

    def _connection_from_pin(
        self,
        scheme: str,
        port: int | None,
        pool_kwargs: dict[str, Any],
    ) -> HTTPConnectionPool:
        kwargs = dict(pool_kwargs)
        if scheme == "https":
            # urllib3 forwards both to the HTTPSConnection: server_hostname
            # drives SNI, assert_hostname drives the post-handshake certificate
            # hostname match. Neither is accepted by a plain HTTP pool.
            kwargs["server_hostname"] = self.hostname
            kwargs["assert_hostname"] = self.hostname
        return self.poolmanager.connection_from_host(
            host=self.connect_host,
            port=port or self.port,
            scheme=scheme,
            pool_kwargs=kwargs,
        )


def _as_url_host(host: str) -> str:
    """Return ``host`` in URL authority form, bracketing IPv6 literals."""
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def _host_header(hostname: str, port: int, scheme: str) -> str:
    """Build the ``Host`` header for the original URL's authority."""
    host = _as_url_host(hostname)
    if port == _DEFAULT_PORT_BY_SCHEME.get(scheme):
        return host
    return f"{host}:{port}"


def _mount_pinned_adapter(session: requests.Session, url: str, pinned_ip: str) -> None:
    """Mount a :class:`_PinnedHostAdapter` for ``url``'s scheme on ``session``.

    Raises on any malformed input; the caller turns that into a denial rather
    than letting an unpinned connection proceed.
    """
    split = urlsplit(url)
    scheme = split.scheme.lower()
    hostname = split.hostname
    if scheme not in _PUBLIC_ALLOWED_SCHEMES or not hostname:
        raise ValueError(f"cannot pin a connection for URL '{url}'")
    port = split.port or _DEFAULT_PORT_BY_SCHEME[scheme]
    adapter = _PinnedHostAdapter(
        hostname=hostname,
        pinned_ip=pinned_ip,
        port=port,
        scheme=scheme,
    )
    session.mount(f"{scheme}://", adapter)


class _TokenBucket:
    """Simple token-bucket rate limiter."""

    def __init__(self, requests_count: int, per_seconds: float) -> None:
        self._capacity = float(requests_count)
        self._tokens = float(requests_count)
        self._refill_rate = float(requests_count) / float(per_seconds)
        self._last_refill = time.monotonic()

    def consume(self) -> bool:
        now = time.monotonic()
        elapsed = now - self._last_refill
        if elapsed > 0:
            self._tokens = min(self._capacity, self._tokens + elapsed * self._refill_rate)
            self._last_refill = now
        if self._tokens < 1.0:
            return False
        self._tokens -= 1.0
        return True


class _RedirectGuard:
    """Re-gates every redirect hop and records the address the next hop pins to.

    ``__call__`` returns a denial dict or ``None``, exactly as the previous
    closure-based guards did. When it allows a hop that ran the SSRF check,
    ``pinned_ip`` holds the address that hop validated, so the next
    ``_execute`` connects to the address this guard approved rather than
    re-resolving the redirect target's name.
    """

    def __init__(
        self,
        broker: RequestBroker,
        *,
        policy: Policy,
        integration_name: str,
        model_headers: dict[str, str],
        enforce_validation: bool,
        enforce_ssrf: bool,
    ) -> None:
        self._broker = broker
        self._policy = policy
        self._integration_name = integration_name
        self._model_headers = model_headers
        self._enforce_validation = enforce_validation
        self._enforce_ssrf = enforce_ssrf
        self.pinned_ip: str | None = None

    def __call__(self, redirect_url: str, redirect_method: str) -> dict[str, Any] | None:
        self.pinned_ip = None
        if self._enforce_validation:
            validation_denial = self._broker._validate_or_deny(
                policy=self._policy,
                integration_name=self._integration_name,
                method=redirect_method,
                url=redirect_url,
                model_headers=self._model_headers,
            )
            if validation_denial is not None:
                return validation_denial
        if self._enforce_ssrf:
            ssrf_denial, pinned_ip = self._broker._ssrf_or_deny(
                integration_name=self._integration_name,
                method=redirect_method,
                url=redirect_url,
            )
            if ssrf_denial is not None:
                return ssrf_denial
            self.pinned_ip = pinned_ip
        return None


class RequestBroker:
    """Host-side broker that validates, executes, and redacts outbound HTTP actions."""

    def __init__(self, credentials: dict[str, Any], config: dict[str, Any]) -> None:
        self._credentials = credentials
        self._policies: dict[str, Policy] = {}
        self._config = config
        self._denied_hosts = _denied_host_patterns(self._public_policy_config())
        self._redaction_tokens = _collect_credential_tokens(credentials)
        self._handlers: dict[str, _Handler] = {
            "http_request": self._handle_http_request,
            "web_fetch": self._handle_web_fetch,
            "web_search": self._handle_web_search,
            "list_integrations": self._handle_list_integrations,
        }
        self._rate_limiters: dict[str, _TokenBucket] = {}
        for integration, policy in credentials.items():
            if not isinstance(integration, str):
                LOGGER.warning(
                    "skipping integration %r: integration name must be a string",
                    integration,
                )
                continue
            if not isinstance(policy, dict):
                LOGGER.warning("skipping integration '%s': record must be a mapping", integration)
                continue
            try:
                normalized = Policy.from_record(integration, policy)
            except ValueError as exc:
                LOGGER.warning("skipping integration '%s': %s", integration, exc)
                continue
            self._policies[integration] = normalized
            if (
                normalized.rate_limit_requests is None
                or normalized.rate_limit_period_seconds is None
            ):
                continue
            self._rate_limiters[integration] = _TokenBucket(
                normalized.rate_limit_requests,
                normalized.rate_limit_period_seconds,
            )

    def handle(self, payload: dict[str, Any]) -> dict[str, Any]:
        action_raw = payload.get("action")
        action = str(action_raw) if isinstance(action_raw, str) else ""
        handler = self._handlers.get(action)
        if handler is None:
            result = {"success": False, "error": f"unknown action: {action_raw}"}
        else:
            try:
                result = handler(payload)
            except Exception as exc:  # noqa: BLE001
                result = {
                    "success": False,
                    "error": "internal_error",
                    "detail": str(exc),
                }

        redacted = self._redact_value(result)
        if not isinstance(redacted, dict):
            return {
                "success": False,
                "error": "internal_error",
                "detail": "invalid broker response",
            }
        success_raw = redacted.get("success")
        if isinstance(success_raw, bool):
            return redacted
        return {
            "success": False,
            "error": "internal_error",
            "detail": "invalid broker response: missing success envelope",
        }

    def _validate(
        self,
        policy: Policy,
        method: str,
        url: str,
        headers: dict[str, str],
    ) -> PolicyResult:
        integration = policy.name
        method_upper = method.upper()
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        if scheme not in policy.allowed_schemes:
            return PolicyResult(
                allowed=False,
                reason=(
                    f"scheme {scheme or '<none>'} not in allowed_schemes "
                    f"{list(policy.allowed_schemes)} for integration '{integration}'"
                ),
            )

        if method_upper not in policy.allowed_methods:
            return PolicyResult(
                allowed=False,
                reason=(
                    f"method {method_upper} not in allowed_methods {list(policy.allowed_methods)} "
                    f"for integration '{integration}'"
                ),
            )

        host = parsed.hostname or ""
        if not any(fnmatch(host, pattern) for pattern in policy.allowed_hosts):
            return PolicyResult(
                allowed=False,
                reason=f"host {host} not in allowed_hosts for integration '{integration}'",
            )

        path = parsed.path or "/"
        if not any(fnmatch(path, pattern) for pattern in policy.allowed_paths):
            return PolicyResult(
                allowed=False,
                reason=(
                    f"path {path} not matched by allowed_paths {list(policy.allowed_paths)} "
                    f"for integration '{integration}'"
                ),
            )

        protected_by_lower = {name.lower(): name for name in policy.protected_headers}
        for header_name in headers:
            canonical = protected_by_lower.get(header_name.lower())
            if canonical is not None:
                return PolicyResult(
                    allowed=False,
                    reason=(
                        f"header '{canonical}' is protected for integration '{integration}'"
                    ),
                )

        return PolicyResult(allowed=True, reason=None)

    def _deny(self, integration: str, method: str, url: str, reason: str) -> dict[str, Any]:
        return {
            "success": False,
            "error": "policy_denied",
            "reason": reason,
            "integration": integration,
            "requested_method": method.upper(),
            "requested_url": url,
        }

    def _inject(
        self,
        policy: Policy,
        headers: dict[str, str],
        url: str,
    ) -> tuple[dict[str, str], str]:
        final_headers: dict[str, str] = {}
        for key, value in policy.default_headers.items():
            final_headers[key] = value
        for key, value in headers.items():
            final_headers[key] = value

        auth_type = policy.auth_type
        integration = policy.name
        token = policy.token
        LOGGER.debug("injecting %s credential for integration %s", auth_type, integration)

        if auth_type == "bearer":
            final_headers["Authorization"] = f"Bearer {token}"
            return final_headers, url

        if auth_type == "header":
            final_headers[policy.header_name] = token
            return final_headers, url

        return final_headers, url

    def _ssrf_check(self, url: str) -> PolicyResult:
        return self._ssrf_decision(url).result

    def _ssrf_decision(self, url: str) -> SsrfDecision:
        """Gate ``url`` and return the address a connection may be pinned to.

        The denied-host list is applied first, before any DNS query, so a name
        that is denied by policy never reaches the resolver. Every resolved
        address must then pass the address-class check; the first one that does
        is the pin. An allowed verdict always carries a pin, so the caller can
        connect to a validated address instead of re-resolving the name.
        """
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        if scheme not in _PUBLIC_ALLOWED_SCHEMES:
            label = scheme or "<none>"
            return _ssrf_denied(f"unsupported URL scheme '{label}' for public URL policy")

        hostname = parsed.hostname
        if not hostname:
            return _ssrf_denied("DNS resolution failed for <unknown>")

        host_lower = hostname.lower()
        for pattern in self._denied_hosts:
            if fnmatch(host_lower, pattern):
                return _ssrf_denied(f"SSRF: host '{host_lower}' matches denied pattern '{pattern}'")

        try:
            infos = socket.getaddrinfo(hostname, None)
        except socket.gaierror:
            return _ssrf_denied(f"DNS resolution failed for {hostname}")

        pinned_ip: str | None = None
        for info in infos:
            sockaddr = info[4]
            if not isinstance(sockaddr, tuple) or not sockaddr:
                continue
            ip_text = str(sockaddr[0])
            try:
                ip_obj = ipaddress.ip_address(ip_text)
            except ValueError:
                continue
            normalized_ip = self._normalize_public_ip(ip_obj)
            if self._is_blocked_public_ip(normalized_ip):
                return _ssrf_denied(f"SSRF: {hostname} resolves to blocked address {normalized_ip}")
            if pinned_ip is None:
                pinned_ip = str(normalized_ip)

        if pinned_ip is None:
            # No usable address came back, so there is nothing to pin to. Deny
            # rather than fall through to a name-based (re-resolving) connect.
            return _ssrf_denied(f"DNS resolution failed for {hostname}")

        return SsrfDecision(PolicyResult(allowed=True, reason=None), pinned_ip)

    def _execute(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        max_bytes: int,
        *,
        decode_utf8: bool = False,
        pinned_ip: str | None = None,
    ) -> dict[str, Any]:
        session = requests.Session()
        session.trust_env = False
        try:
            if pinned_ip is not None:
                try:
                    _mount_pinned_adapter(session, url, pinned_ip)
                except Exception as exc:  # noqa: BLE001
                    # Fail closed: never fall back to an unpinned connect.
                    return {"success": False, "error": "pinning_failed", "detail": str(exc)}
            response = session.request(
                method=method,
                url=url,
                headers=headers,
                data=body,
                timeout=(10, 30),
                allow_redirects=False,
                stream=True,
            )

            chunks: list[bytes] = []
            total = 0
            truncated = False
            for chunk in response.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                if total + len(chunk) > max_bytes:
                    keep = max_bytes - total
                    if keep > 0:
                        chunks.append(chunk[:keep])
                        total += keep
                    truncated = True
                    break
                chunks.append(chunk)
                total += len(chunk)

            raw = b"".join(chunks)
            if decode_utf8:
                body_text = raw.decode("utf-8", errors="replace")
            else:
                body_text = raw.decode(response.encoding or "utf-8", errors="replace")
            return {
                "success": True,
                "status_code": response.status_code,
                "headers": dict(response.headers),
                "body": body_text,
                "truncated": truncated,
            }
        except requests.RequestException as exc:
            return {"success": False, "error": exc.__class__.__name__, "detail": str(exc)}
        finally:
            session.close()

    def _execute_with_redirects(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        max_bytes: int,
        redirect_guard: _RedirectGuard | None = None,
        decode_utf8: bool = False,
        pinned_ip: str | None = None,
    ) -> dict[str, Any]:
        current_method = method.upper()
        current_url = url
        current_pinned_ip = pinned_ip
        redirects_followed = 0

        while True:
            result = self._execute(
                current_method,
                current_url,
                headers,
                body,
                max_bytes,
                decode_utf8=decode_utf8,
                pinned_ip=current_pinned_ip,
            )
            if result.get("success") is False:
                return result

            status_code = _to_int(result.get("status_code"))
            next_url = _redirect_target_from_result(current_url, status_code, result)
            if next_url is None:
                return result

            if current_method != "GET":
                return {
                    "success": False,
                    "error": "unsupported_redirect",
                    "detail": (
                        "redirect handling for non-GET methods is disabled "
                        f"(method={current_method}, status={status_code})"
                    ),
                }

            redirects_followed += 1
            if redirects_followed > _MAX_REDIRECT_HOPS:
                return {
                    "success": False,
                    "error": "too_many_redirects",
                    "detail": f"redirect limit exceeded ({_MAX_REDIRECT_HOPS}) for {url}",
                }

            # Each hop is re-gated and re-pinned from its own check; a hop
            # without an SSRF check (named integrations) carries no pin.
            current_pinned_ip = None
            if redirect_guard is not None:
                denial = redirect_guard(next_url, current_method)
                if denial is not None:
                    return denial
                current_pinned_ip = redirect_guard.pinned_ip

            current_url = next_url

    @staticmethod
    def _normalize_public_ip(
        ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    ) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
            return ip_obj.ipv4_mapped
        return ip_obj

    @staticmethod
    def _is_blocked_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        return bool(
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        )

    def _handle_http_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        parsed = _parse_http_request_payload(payload)
        if isinstance(parsed, dict):
            return parsed
        integration, method, url, model_headers, body = parsed

        if integration:
            policy = self._policies.get(integration)
            if policy is None:
                reason = f"integration '{integration}' not found in secrets.yaml"
                return self._deny(integration, method, url, reason)
            return self._execute_policy_request(
                policy=policy,
                integration_name=integration,
                method=method,
                url=url,
                model_headers=model_headers,
                body=body,
                rate_limit_key=integration,
            )
        else:
            public_cfg = self._public_policy_config()
            if not bool(public_cfg.get("enabled", True)):
                reason = "public requests disabled; specify an integration name"
                return self._deny("_public", method, url, reason)
            policy = self._build_public_policy(public_cfg)
            return self._execute_public_request(
                policy=policy,
                integration_name="_public",
                method=method,
                url=url,
                model_headers=model_headers,
                body=body,
                max_bytes=policy.max_response_bytes,
                enforce_validation=True,
                enforce_initial_ssrf=True,
                enforce_redirect_ssrf=True,
            )

    def _execute_policy_request(
        self,
        *,
        policy: Policy,
        integration_name: str,
        method: str,
        url: str,
        model_headers: dict[str, str],
        body: str | None,
        rate_limit_key: str | None = None,
    ) -> dict[str, Any]:
        validation_denial = self._validate_or_deny(
            policy=policy,
            integration_name=integration_name,
            method=method,
            url=url,
            model_headers=model_headers,
        )
        if validation_denial is not None:
            return validation_denial

        if rate_limit_key is not None and not self._consume_rate_limit(rate_limit_key):
            return {
                "success": False,
                "error": "rate_limited",
                "reason": f"rate limit exceeded for integration '{integration_name}'",
            }

        final_headers, final_url = self._inject(policy, model_headers, url)
        # Named integrations reach only policy-allowlisted hosts and run no
        # SSRF check, so their hops stay unpinned (see docs/security-notes/K1.md).
        redirect_guard = _RedirectGuard(
            self,
            policy=policy,
            integration_name=integration_name,
            model_headers=model_headers,
            enforce_validation=True,
            enforce_ssrf=False,
        )

        return self._execute_with_redirects(
            method=method,
            url=final_url,
            headers=final_headers,
            body=body,
            max_bytes=policy.max_response_bytes,
            redirect_guard=redirect_guard,
        )

    def _execute_public_request(
        self,
        *,
        policy: Policy,
        integration_name: str,
        method: str,
        url: str,
        model_headers: dict[str, str],
        body: str | None,
        max_bytes: int,
        enforce_validation: bool,
        enforce_initial_ssrf: bool,
        enforce_redirect_ssrf: bool,
        decode_utf8: bool = False,
    ) -> dict[str, Any]:
        if enforce_validation:
            validation_denial = self._validate_or_deny(
                policy=policy,
                integration_name=integration_name,
                method=method,
                url=url,
                model_headers=model_headers,
            )
            if validation_denial is not None:
                return validation_denial

        pinned_ip: str | None = None
        if enforce_initial_ssrf:
            ssrf_denial, pinned_ip = self._ssrf_or_deny(
                integration_name=integration_name,
                method=method,
                url=url,
            )
            if ssrf_denial is not None:
                return ssrf_denial

        final_headers, final_url = self._inject(policy, model_headers, url)
        redirect_guard = _RedirectGuard(
            self,
            policy=policy,
            integration_name=integration_name,
            model_headers=model_headers,
            enforce_validation=enforce_validation,
            enforce_ssrf=enforce_redirect_ssrf,
        )

        return self._execute_with_redirects(
            method=method,
            url=final_url,
            headers=final_headers,
            body=body,
            max_bytes=max_bytes,
            redirect_guard=redirect_guard,
            decode_utf8=decode_utf8,
            pinned_ip=pinned_ip,
        )

    def _validate_or_deny(
        self,
        *,
        policy: Policy,
        integration_name: str,
        method: str,
        url: str,
        model_headers: dict[str, str],
    ) -> dict[str, Any] | None:
        validation = self._validate(policy, method, url, model_headers)
        if validation.allowed:
            return None
        return self._deny(integration_name, method, url, validation.reason or "policy denied")

    def _ssrf_or_deny(
        self,
        *,
        integration_name: str,
        method: str,
        url: str,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Return ``(denial, pinned_ip)``; exactly one of the two is set."""
        decision = self._ssrf_decision(url)
        if decision.result.allowed:
            return None, decision.pinned_ip
        reason = decision.result.reason or "SSRF denied"
        return self._deny(integration_name, method, url, reason), None

    def _handle_web_fetch(self, payload: dict[str, Any]) -> dict[str, Any]:
        parsed = _parse_web_fetch_payload(payload)
        if isinstance(parsed, dict):
            return parsed
        url = parsed
        return self._execute_public_request(
            policy=self._build_public_policy({}),
            integration_name="_web_fetch",
            method="GET",
            url=url,
            model_headers={},
            body=None,
            max_bytes=self._web_fetch_max_response_bytes(),
            enforce_validation=False,
            enforce_initial_ssrf=True,
            enforce_redirect_ssrf=True,
            decode_utf8=True,
        )

    def _handle_web_search(self, payload: dict[str, Any]) -> dict[str, Any]:
        policy = self._policies.get("_web_search")
        endpoint = self._web_search_endpoint()
        if policy is None:
            reason = "web_search integration not configured in secrets.yaml"
            return self._deny("_web_search", "GET", endpoint, reason)

        parsed = _parse_web_search_payload(payload, self._web_search_max_results())
        if isinstance(parsed, dict):
            return parsed
        query, max_results = parsed

        search_format = self._web_search_format()
        if search_format == "brave":
            query_params = {"q": query}
        else:
            query_params = {"q": query, "format": "json"}
        search_url = _append_query_params(endpoint, query_params)
        execute_result = self._execute_policy_request(
            policy=policy,
            integration_name="_web_search",
            method="GET",
            url=search_url,
            model_headers={},
            body=None,
        )
        if execute_result.get("success") is False:
            return execute_result

        body_raw = execute_result.get("body", "")
        try:
            payload_json = json.loads(str(body_raw))
        except json.JSONDecodeError as exc:
            return {"success": False, "error": "invalid_json", "detail": str(exc)}
        if not isinstance(payload_json, dict):
            return {"success": False, "error": "invalid_json", "detail": "expected object payload"}

        if search_format == "brave":
            results = _normalize_brave_results(payload_json, max_results)
        else:
            results = _normalize_searxng_results(payload_json, max_results)
        return {"success": True, "results": results}

    def _handle_list_integrations(self, payload: dict[str, Any]) -> dict[str, Any]:
        _ = payload
        return {"success": True, "integrations": list_integration_names(self._policies)}

    def _redact_value(self, value: Any) -> Any:
        if not self._redaction_tokens:
            return value
        if isinstance(value, str):
            return _redact_string(value, self._redaction_tokens)
        if isinstance(value, dict):
            redacted: dict[Any, Any] = {}
            for key, item in value.items():
                redacted_key = (
                    _redact_string(key, self._redaction_tokens) if isinstance(key, str) else key
                )
                redacted[redacted_key] = self._redact_value(item)
            return redacted
        if isinstance(value, list):
            return [self._redact_value(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self._redact_value(item) for item in value)
        return value

    def _consume_rate_limit(self, integration: str) -> bool:
        limiter = self._rate_limiters.get(integration)
        if limiter is None:
            return True
        return limiter.consume()

    def _public_policy_config(self) -> dict[str, Any]:
        broker_section = self._config.get("broker")
        if not isinstance(broker_section, dict):
            return {}
        public_policy = broker_section.get("public_policy")
        if not isinstance(public_policy, dict):
            return {}
        return public_policy

    def _build_public_policy(self, public_cfg: dict[str, Any]) -> Policy:
        allowed_methods_raw = public_cfg.get("allowed_methods", ["GET"])
        allowed_methods: tuple[str, ...] = ("GET",)
        if isinstance(allowed_methods_raw, list):
            normalized = [
                str(item).upper()
                for item in allowed_methods_raw
                if isinstance(item, str) and item.strip()
            ]
            if normalized:
                allowed_methods = tuple(normalized)
        max_response_bytes = _to_positive_int(public_cfg.get("max_response_bytes"))
        if max_response_bytes is None:
            max_response_bytes = _DEFAULT_PUBLIC_MAX_RESPONSE_BYTES
        return Policy(
            name="_public",
            auth_type="none",
            token="",
            header_name="Authorization",
            allowed_hosts=("*",),
            allowed_methods=allowed_methods,
            allowed_paths=("/*",),
            allowed_schemes=("http", "https"),
            protected_headers=("Authorization",),
            default_headers={},
            max_response_bytes=max_response_bytes,
            rate_limit_requests=None,
            rate_limit_period_seconds=None,
        )

    def _web_fetch_max_response_bytes(self) -> int:
        section = self._config.get("web_fetch")
        if not isinstance(section, dict):
            return _DEFAULT_WEB_FETCH_MAX_RESPONSE_BYTES
        value = _to_positive_int(section.get("max_response_bytes"))
        if value is None:
            return _DEFAULT_WEB_FETCH_MAX_RESPONSE_BYTES
        return value

    def _web_search_endpoint(self) -> str:
        section = self._config.get("web_search")
        if not isinstance(section, dict):
            return ""
        endpoint = section.get("endpoint")
        return endpoint.strip() if isinstance(endpoint, str) else ""

    def _web_search_format(self) -> str:
        section = self._config.get("web_search")
        if not isinstance(section, dict):
            return "brave"
        raw = section.get("format", "brave")
        fmt = str(raw).strip().lower()
        return "brave" if fmt != "searxng" else "searxng"

    def _web_search_max_results(self) -> int:
        section = self._config.get("web_search")
        if not isinstance(section, dict):
            return 10
        value = _to_positive_int(section.get("max_results"))
        return value if value is not None else 10


def _ssrf_denied(reason: str) -> SsrfDecision:
    return SsrfDecision(PolicyResult(allowed=False, reason=reason), None)


def _denied_host_patterns(public_cfg: dict[str, Any]) -> tuple[str, ...]:
    """Read ``broker.public_policy.denied_hosts``, falling back to the default.

    A configured list *replaces* the default. Anything that is not a non-empty
    list of non-empty strings — an empty list included — is treated as
    misconfiguration and falls back to the default list with a warning, so a
    malformed config can never widen egress.
    """
    raw = public_cfg.get("denied_hosts")
    if raw is None:
        return _DEFAULT_DENIED_HOSTS
    if not isinstance(raw, list) or not raw:
        LOGGER.warning(
            "broker.public_policy.denied_hosts must be a non-empty list of "
            "non-empty strings; using the default denied-host list",
        )
        return _DEFAULT_DENIED_HOSTS
    patterns: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            LOGGER.warning(
                "broker.public_policy.denied_hosts must be a non-empty list of "
                "non-empty strings; using the default denied-host list",
            )
            return _DEFAULT_DENIED_HOSTS
        patterns.append(item.strip().lower())
    return tuple(patterns)


def _collect_credential_tokens(credentials: dict[str, Any]) -> tuple[str, ...]:
    tokens: set[str] = set()

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "token" and isinstance(item, str) and item:
                    tokens.add(item)
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    collect(credentials)
    return tuple(sorted(tokens, key=len, reverse=True))


def _as_string_tuple(value: Any, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field_name} must be a non-empty list of strings")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field_name} must be a non-empty list of strings")
        items.append(item.strip())
    return tuple(items)


def _normalize_allowed_scheme(raw: str) -> str:
    lowered = raw.lower()
    if lowered not in {"http", "https"}:
        raise ValueError("allowed_schemes must contain only: http, https")
    return lowered


def _ensure_protected_header(
    protected_headers: tuple[str, ...],
    required_header: str | None,
) -> tuple[str, ...]:
    normalized = list(protected_headers)
    if required_header is None:
        return tuple(normalized)
    protected_lower = {name.lower() for name in normalized}
    if required_header.lower() not in protected_lower:
        normalized.append(required_header)
    return tuple(normalized)


def _redact_string(value: str, tokens: tuple[str, ...]) -> str:
    redacted = value
    for token in tokens:
        redacted = redacted.replace(token, "[REDACTED]")
    return redacted


def _to_positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if parsed <= 0:
        return None
    return parsed


def _to_positive_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed <= 0.0:
        return None
    return parsed


def _to_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_http_request_payload(
    payload: dict[str, Any],
) -> tuple[str | None, str, str, dict[str, str], str | None] | dict[str, Any]:
    method_raw = payload.get("method")
    if not isinstance(method_raw, str) or not method_raw.strip():
        return _invalid_request("http_request.method must be a non-empty string")
    method = method_raw.strip().upper()

    url_raw = payload.get("url")
    if not isinstance(url_raw, str) or not url_raw.strip():
        return _invalid_request("http_request.url must be a non-empty string")
    url = url_raw.strip()

    integration_raw = payload.get("integration")
    integration: str | None
    if integration_raw is None:
        integration = None
    elif isinstance(integration_raw, str):
        integration = integration_raw.strip() or None
    else:
        return _invalid_request("http_request.integration must be a string or null")

    headers_raw = payload.get("headers", {})
    if headers_raw is None:
        headers_raw = {}
    model_headers, headers_error = _normalize_headers(headers_raw)
    if headers_error is not None:
        return _invalid_request(headers_error)

    body_raw = payload.get("body")
    if body_raw is not None and not isinstance(body_raw, str):
        return _invalid_request("http_request.body must be a string or null")

    return integration, method, url, model_headers, body_raw


def _parse_web_fetch_payload(payload: dict[str, Any]) -> str | dict[str, Any]:
    url_raw = payload.get("url")
    if not isinstance(url_raw, str) or not url_raw.strip():
        return _invalid_request("web_fetch.url must be a non-empty string")
    return url_raw.strip()


def _parse_web_search_payload(
    payload: dict[str, Any],
    default_max_results: int,
) -> tuple[str, int] | dict[str, Any]:
    query_raw = payload.get("query")
    if not isinstance(query_raw, str) or not query_raw.strip():
        return _invalid_request("web_search.query must be a non-empty string")
    query = query_raw.strip()

    max_results_raw = payload.get("max_results")
    if max_results_raw is None:
        return query, default_max_results
    max_results = _to_positive_int(max_results_raw)
    if max_results is None:
        return _invalid_request("web_search.max_results must be a positive integer")
    return query, max_results


def _normalize_headers(value: Any) -> tuple[dict[str, str], str | None]:
    if not isinstance(value, dict):
        return {}, "http_request.headers must be an object when provided"
    normalized: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            return {}, "http_request.headers must contain only string keys and values"
        normalized[key] = item
    return normalized, None


def _invalid_request(reason: str) -> dict[str, Any]:
    return {"success": False, "error": "invalid_request", "reason": reason}


def _normalize_brave_results(payload: dict[str, Any], max_results: int) -> list[dict[str, str]]:
    web_obj = payload.get("web")
    if not isinstance(web_obj, dict):
        return []
    raw_results = web_obj.get("results")
    if not isinstance(raw_results, list):
        return []
    normalized: list[dict[str, str]] = []
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        url = item.get("url")
        snippet = item.get("description", "")
        if not isinstance(title, str) or not isinstance(url, str):
            continue
        normalized.append({"title": title, "url": url, "snippet": str(snippet)})
        if len(normalized) >= max_results:
            break
    return normalized


def _normalize_searxng_results(payload: dict[str, Any], max_results: int) -> list[dict[str, str]]:
    raw_results = payload.get("results")
    if not isinstance(raw_results, list):
        return []
    normalized: list[dict[str, str]] = []
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        url = item.get("url")
        snippet = item.get("content", "")
        if not isinstance(title, str) or not isinstance(url, str):
            continue
        normalized.append({"title": title, "url": url, "snippet": str(snippet)})
        if len(normalized) >= max_results:
            break
    return normalized


def _append_query_params(url: str, params: dict[str, str]) -> str:
    split = urlsplit(url)
    existing = parse_qsl(split.query, keep_blank_values=True)
    for key, value in params.items():
        existing.append((key, value))
    query = urlencode(existing)
    return urlunsplit((split.scheme, split.netloc, split.path, query, split.fragment))


def _redirect_target_from_result(
    base_url: str,
    status_code: int | None,
    result: dict[str, Any],
) -> str | None:
    if status_code not in _REDIRECT_STATUS_CODES:
        return None
    headers = result.get("headers")
    if not isinstance(headers, dict):
        return None
    location_raw: str | None = None
    for key, value in headers.items():
        if not isinstance(key, str):
            continue
        if key.lower() != "location":
            continue
        if isinstance(value, str):
            location_raw = value
        break
    if not isinstance(location_raw, str):
        return None
    location = location_raw.strip()
    if not location:
        return None
    return urljoin(base_url, location)
