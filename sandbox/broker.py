"""Host-side request broker for policy-validated HTTP/search/fetch execution."""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from fnmatch import fnmatch, fnmatchcase
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import (
    ParseResult,
    SplitResult,
    parse_qsl,
    unquote,
    urlencode,
    urljoin,
    urlparse,
    urlsplit,
    urlunsplit,
)

import idna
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
# Path shapes a policy-validated request may not use (K3.10). A `.` or `..`
# segment, judged after percent-decoding the segment, is removed by
# `requests` before sending (or, as `%2e%2e`, by the server), so it can move a
# request outside the `allowed_paths` glob it matched. Servers disagree on
# whether `%2F`, `%5C` and `\` separate segments, so a glob cannot say which
# resource they name. No documented github or notion request needs either.
_DOT_SEGMENTS = frozenset({".", ".."})
_AMBIGUOUS_SEPARATOR_PATTERN = re.compile(r"%2f|%5c|\\", re.IGNORECASE)
# `allowed_hosts` entries (K3.11). The host part is an fnmatch glob over
# lower-case ASCII (non-ASCII labels are IDNA-encoded at load), so it may hold
# only hostname characters and the glob characters; a port is 1-65535 or `*`.
_HOST_GLOB_CHARS = frozenset("*?[]")
_HOST_PATTERN = re.compile(r"[a-z0-9._*?\[\]!-]+")
_PORT_PATTERN = re.compile(r"[1-9][0-9]{0,4}")
# `scheme://` and the authority after it, as `urlsplit` reads a netloc. Used
# only to redact userinfo out of URLs the broker echoes, after the same
# clean-up `urlsplit` applies first: leading C0 controls and spaces stripped,
# tab, CR and LF removed anywhere.
_AUTHORITY_PATTERN = re.compile(r"^(\s*(?:[A-Za-z][A-Za-z0-9+.-]*:)?//)([^/?#]*)")
_URLSPLIT_LEADING_STRIP = "".join(chr(code) for code in range(0x21))
_URLSPLIT_REMOVED = str.maketrans("", "", "\t\r\n")
_USERINFO_MARKER = "[REDACTED]@"
_USERINFO_REFUSED_REASON = (
    "URL has userinfo (user:password@ before the host); credentials in a URL are refused"
)
_URL_NOT_PREPARED_REASON = "URL would not be prepared for sending as an http or https URL"
# Refusals of a URL that could not be read the way it is sent. A denial for one
# of these echoes a fixed placeholder instead of the URL whenever an at-sign is
# left after redaction, since no reading may have found the userinfo.
_UNREADABLE_URL_REASONS: tuple[str, ...] = (
    _USERINFO_REFUSED_REASON,
    _URL_NOT_PREPARED_REASON,
    "URL cannot be ",
    "URL authority cannot be ",
)
_URL_WITHHELD = "[URL withheld: it may hold userinfo]"
_Handler = Callable[[dict[str, Any]], dict[str, Any]]

# `web_search` fan-out limits. The guest validates these too, but the broker is
# the trust boundary: a compromised guest image can send any payload it likes,
# so every bound is re-checked here before a query reaches the search endpoint.
_WEB_SEARCH_MAX_QUERIES = 4
_WEB_SEARCH_MAX_QUERY_CHARS = 400
_WEB_SEARCH_MAX_DOMAINS = 10
_WEB_SEARCH_MAX_RECENCY_DAYS = 3650
_WEB_SEARCH_DOMAIN_PATTERN = re.compile(r"^[a-z0-9.-]+$")
# `recency_days` ceiling -> (Brave `freshness`, SearXNG `time_range`). The first
# bucket whose ceiling the request fits wins; anything past the last bucket is
# sent with no recency filter at all, because neither provider has a coarser
# window than a year.
_WEB_SEARCH_RECENCY_BUCKETS: tuple[tuple[int, str, str], ...] = (
    (1, "pd", "day"),
    (7, "pw", "week"),
    (31, "pm", "month"),
    (366, "py", "year"),
)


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


def _path_shape_problem(path: str) -> str | None:
    """Why ``path`` cannot be checked against ``allowed_paths``, or ``None`` if it can.

    Refused: any segment that is ``.`` or ``..`` once that segment is
    percent-decoded (so ``%2e%2e``, ``.%2E`` and a lone ``%2e`` count, while a
    dot inside a segment, as in ``a.b``, ``c..d`` or ``.hidden``, does not),
    and an encoded slash, an encoded backslash or a literal backslash anywhere.
    """
    if any(unquote(segment) in _DOT_SEGMENTS for segment in path.split("/")):
        return "contains a dot segment ('.' or '..', literal or percent-encoded)"
    if _AMBIGUOUS_SEPARATOR_PATTERN.search(path):
        return "contains an encoded slash or a backslash (%2F, %5C or \\)"
    return None


def _wire_path(method: str, url: str) -> str:
    """The path ``requests`` will send for ``url``, which is the one the server acts on.

    Prepares the request the way ``Session.request`` does in ``_execute``
    (the same URL parsing, dot-segment removal and re-quoting), but without
    a session: no connection is opened, no name is resolved, and no proxy or
    netrc setting is read. Raises whatever preparation raises.
    """
    prepared = requests.Request(method=method, url=url).prepare()
    return urlsplit(prepared.url or "").path or "/"


# --- Where a request goes: scheme, host and port as sent (K3.11) -----------------
#
# `urlparse` and urllib3 split a URL's authority differently. urllib3 ends the
# authority at a backslash and `urlparse` does not, so for
# `https://evil.example\@api.github.com/` `urlparse` reads the host as
# api.github.com and urllib3 connects to evil.example. Every check that decides
# where a request may go therefore reads the URL `requests` prepares (what
# urllib3 connects to) and requires the `urlparse` reading to agree with it.


class UrlAuthorityError(ValueError):
    """A URL whose destination cannot be judged as sent. The message never holds userinfo."""


@dataclass(frozen=True)
class UrlAuthority:
    """The scheme, host and effective port a URL is sent to.

    ``host`` is lower-case, IDNA-encoded (A-labels, as urllib3 sends it) and,
    for an IPv6 literal, unbracketed and compressed. ``port`` is the explicit
    port or the scheme's default (http 80, https 443).
    """

    scheme: str
    host: str
    port: int

    def entry(self) -> str:
        """The ``allowed_hosts`` entry that allows exactly this host and port."""
        host = _as_url_host(self.host)
        if self.port == _DEFAULT_PORT_BY_SCHEME.get(self.scheme):
            return host
        return f"{host}:{self.port}"

    def describe(self) -> str:
        return f"{self.scheme}://{_as_url_host(self.host)}:{self.port}"


def _url_authority(url: str, method: str = "GET") -> UrlAuthority:
    """Where ``url`` will be sent; raise :class:`UrlAuthorityError` if that is in doubt.

    The scheme, host and effective port are read from the URL ``requests``
    prepares (as ``_wire_path`` does, without a session: nothing is resolved or
    opened) and again from ``urlparse(url)`` with the host IDNA-encoded the way
    urllib3 encodes it. Refused, fail closed: a URL that cannot be prepared or
    read, userinfo (``user:password@``, ``user@``, ``:password@`` or a bare
    ``@``) in either reading, a URL ``requests`` passes through unprepared
    (it does that for anything it does not take for HTTP, such as a URL behind
    a leading control character, which ``urlsplit`` would strip), and any
    disagreement between the two readings in scheme, host or port.
    """
    try:
        prepared_url = requests.Request(method=method, url=url).prepare().url or ""
    except Exception as exc:  # noqa: BLE001 - fail closed: what would be sent is unknown
        raise UrlAuthorityError(
            f"URL cannot be prepared for sending ({type(exc).__name__})"
        ) from None
    try:
        sent_parts = urlsplit(prepared_url)
        written_parts = urlparse(url)
        if _has_userinfo(sent_parts) or _has_userinfo(written_parts):
            raise UrlAuthorityError(_USERINFO_REFUSED_REASON)
        sent = _authority_of(sent_parts)
        # Only a URL `requests` actually prepared reads the same to urllib3.
        if not prepared_url.startswith(f"{sent.scheme}://"):
            raise UrlAuthorityError(_URL_NOT_PREPARED_REASON)
        written = _authority_of(written_parts)
    except UrlAuthorityError:
        raise
    except Exception as exc:  # noqa: BLE001 - fail closed on anything unreadable
        raise UrlAuthorityError(f"URL authority cannot be read ({type(exc).__name__})") from None
    readings = (
        ("scheme", sent.scheme, written.scheme),
        ("host", sent.host, written.host),
        ("port", sent.port, written.port),
    )
    for part, as_sent, as_written in readings:
        if as_sent != as_written:
            raise UrlAuthorityError(
                f"{part} {as_sent} as sent differs from {part} {as_written} as written"
            )
    return sent


def _has_userinfo(parts: SplitResult | ParseResult) -> bool:
    """Whether a ``urlsplit``/``urlparse`` result carries userinfo, even an empty one."""
    return "@" in parts.netloc or parts.username is not None or parts.password is not None


def _authority_of(parts: SplitResult | ParseResult) -> UrlAuthority:
    """The :class:`UrlAuthority` of one ``urlsplit``/``urlparse`` reading. Raises if unusable."""
    scheme = parts.scheme.lower()
    default_port = _DEFAULT_PORT_BY_SCHEME.get(scheme)
    if default_port is None:
        raise UrlAuthorityError(f"scheme {scheme or '<none>'} is not http or https")
    hostname = parts.hostname
    if not hostname:
        raise UrlAuthorityError("URL has no host")
    port = parts.port  # ValueError when it is not a number from 0 to 65535
    return UrlAuthority(
        scheme=scheme,
        host=_canonical_host(hostname),
        port=default_port if port is None else port,
    )


def _canonical_host(host: str) -> str:
    """``host`` as compared: lower-case, IDNA label by label, IPv6 compressed. Raises if invalid."""
    lowered = host.lower()
    if ":" in lowered:
        return ipaddress.IPv6Address(lowered).compressed
    return ".".join(_idna_label(label) for label in lowered.split("."))


def _idna_label(label: str) -> str:
    """One hostname label as urllib3 sends it (``urllib3.util.url._idna_encode``)."""
    if label.isascii():
        return label.lower()
    return idna.encode(label.lower(), strict=True, std3_rules=True).decode("ascii")


def _normalize_host_glob(pattern: str) -> str:
    """A host glob in the form ``_canonical_host`` produces; raise ``ValueError`` if impossible.

    An IPv6 literal is compressed and an IPv6 glob (``fe80::*``) kept as
    written. Otherwise each non-ASCII label is IDNA-encoded; one that also
    holds a glob character is refused, because IDNA cannot encode a glob.
    """
    lowered = pattern.strip().lower()
    if not lowered:
        raise ValueError("host is empty")
    if ":" in lowered:
        try:
            return ipaddress.IPv6Address(lowered).compressed
        except ValueError:
            return lowered
    labels: list[str] = []
    for label in lowered.split("."):
        if not label.isascii() and _HOST_GLOB_CHARS.intersection(label):
            raise ValueError("a non-ASCII label cannot also hold glob characters")
        try:
            labels.append(_idna_label(label))
        except (idna.IDNAError, UnicodeError):
            raise ValueError(f"label '{label}' is not a valid IDNA label") from None
    return ".".join(labels)


@dataclass(frozen=True)
class HostRule:
    """One ``allowed_hosts`` entry, normalised.

    Grammar: ``host``, ``host:port``, ``host:*``, ``[v6]``, ``[v6]:port`` and
    ``[v6]:*``. ``host`` is an fnmatch glob (``*.example.com:8443``); an
    unbracketed entry with more than one colon is an IPv6 literal with no
    port. ``port`` is ``None`` for a bare entry, which allows only the scheme's
    default port (http 80, https 443, so an explicit ``:443`` on https still
    matches), an integer from 1 to 65535, or ``"*"`` for any port. Hosts are
    lower-cased and IDNA-encoded label by label, the form ``UrlAuthority``
    holds.
    """

    host: str
    port: int | Literal["*"] | None = None

    @classmethod
    def parse(cls, entry: str) -> HostRule:
        """Parse one entry; raise ``ValueError`` naming it if it is malformed."""

        def malformed(why: str) -> ValueError:
            return ValueError(f'allowed_hosts entry "{entry}" is malformed: {why}')

        if not isinstance(entry, str):
            raise ValueError(f"allowed_hosts entry {entry!r} is malformed: it is not a string")
        text = entry.strip().lower()
        if not text:
            raise malformed("it is empty")
        if any(char.isspace() for char in text):
            raise malformed("it holds whitespace")
        port_text: str | None = None
        ipv6 = False
        if text.startswith("["):
            host, closed, rest = text[1:].partition("]")
            if not closed:
                raise malformed("'[' is not closed by ']'")
            if rest:
                if not rest.startswith(":"):
                    raise malformed("only ':port' or ':*' may follow ']'")
                port_text = rest[1:]
            ipv6 = True
        elif text.count(":") > 1:
            host = text
            ipv6 = True
        elif ":" in text:
            host, _, port_text = text.partition(":")
        else:
            host = text
        if ipv6:
            try:
                host = ipaddress.IPv6Address(host).compressed
            except ValueError:
                raise malformed("the host is not an IPv6 address") from None
        else:
            try:
                host = _normalize_host_glob(host)
            except ValueError as exc:
                raise malformed(str(exc)) from None
            if not _HOST_PATTERN.fullmatch(host):
                raise malformed(
                    "the host may hold only letters, digits, '.', '-', '_' and the glob "
                    "characters * ? [ ] !"
                )
        port: int | Literal["*"] | None = None
        if port_text is not None:
            if port_text == "*":
                port = "*"
            elif _PORT_PATTERN.fullmatch(port_text) and int(port_text) <= 65535:
                port = int(port_text)
            else:
                raise malformed("the port must be a number from 1 to 65535, or *")
        return cls(host=host, port=port)

    def matches_host(self, host: str) -> bool:
        return fnmatchcase(host, self.host)

    def allows_port(self, scheme: str, port: int) -> bool:
        if self.port == "*":
            return True
        if self.port is None:
            return port == _DEFAULT_PORT_BY_SCHEME.get(scheme)
        return port == self.port

    def allows(self, authority: UrlAuthority) -> bool:
        return self.matches_host(authority.host) and self.allows_port(
            authority.scheme, authority.port
        )

    def __str__(self) -> str:
        host = _as_url_host(self.host)
        return host if self.port is None else f"{host}:{self.port}"


def _authority_problem(policy: Policy, authority: UrlAuthority) -> str | None:
    """Why ``policy`` refuses to send to ``authority``, or ``None`` if it allows it."""
    integration = policy.name
    if authority.scheme not in policy.allowed_schemes:
        return (
            f"scheme {authority.scheme} not in allowed_schemes "
            f"{list(policy.allowed_schemes)} for integration '{integration}'"
        )
    host_rules = [rule for rule in policy.host_rules if rule.matches_host(authority.host)]
    if not host_rules:
        return f"host {authority.host} not in allowed_hosts for integration '{integration}'"
    if not any(rule.allows_port(authority.scheme, authority.port) for rule in host_rules):
        return (
            f"port {authority.port} not allowed for host {authority.host} in integration "
            f"'{integration}'; add \"{authority.entry()}\" to allowed_hosts"
        )
    return None


def _redact_userinfo(url: str) -> str:
    """``url`` with any userinfo replaced by ``[REDACTED]``, so a password is never echoed.

    The URL is first cleaned up the way ``urlsplit`` cleans it (leading C0
    controls and spaces stripped, tab, CR and LF removed), so a spelling such
    as ``ht\\ttps://user:pw@host`` is redacted as the URL it reads as. Then
    everything in the authority up to its last ``@`` goes, and a character
    that NFKC-normalises to ``@`` (``＠``, ``﹫``) counts as one: ``urlparse``
    refuses those, so the URL is denied, and the denial still echoes it. A URL
    with no userinfo is returned exactly as given.
    """
    return _redacted(url)[0]


def _redacted(url: str) -> tuple[str, str]:
    """``(redacted, residue)``: ``url`` redacted, and the same with the marker taken out.

    The residue is what is left of the URL once the userinfo is gone; an
    at-sign still in it is one no reading placed in the userinfo.
    """
    cleaned = url.lstrip(_URLSPLIT_LEADING_STRIP).translate(_URLSPLIT_REMOVED)
    match = _AUTHORITY_PATTERN.match(cleaned)
    if match is None:
        return url, url
    authority = match.group(2)
    last_at = max(
        (index for index, char in enumerate(authority) if _is_at_sign(char)),
        default=-1,
    )
    if last_at < 0:
        return url, url
    head = match.group(1)
    tail = f"{authority[last_at + 1 :]}{cleaned[match.end() :]}"
    return f"{head}{_USERINFO_MARKER}{tail}", f"{head}{tail}"


def _echoable_url(url: str, reason: str) -> str:
    """The form of ``url`` a denial or log line may show, given why it was refused.

    Always redacted. When the refusal is that the URL could not be read as
    sent (userinfo, unpreparable, unreadable) and an at-sign survives the
    redaction, no reading was sure where the userinfo ended, so a fixed
    placeholder is shown instead.
    """
    redacted, residue = _redacted(url)
    if reason.startswith(_UNREADABLE_URL_REASONS) and any(_is_at_sign(c) for c in residue):
        return _URL_WITHHELD
    return redacted


def _is_at_sign(char: str) -> bool:
    return char == "@" or (not char.isascii() and unicodedata.normalize("NFKC", char) == "@")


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
    # `allowed_hosts` parsed (K3.11). Built here, so no Policy exists with an
    # entry that did not parse: a malformed one raises ValueError naming it.
    host_rules: tuple[HostRule, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        rules = tuple(HostRule.parse(entry) for entry in self.allowed_hosts)
        object.__setattr__(self, "host_rules", rules)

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


class PinnedHostMismatch(requests.RequestException):
    """A pinned connection was asked for a scheme, host or port other than the one it validated."""


class _PinnedHostAdapter(HTTPAdapter):
    """Transport adapter that connects to one pre-validated IP address.

    The broker resolves and validates a hostname before it connects (see
    ``RequestBroker._ssrf_decision``). Handing the original URL to ``requests``
    would resolve the name a second time at connect time, which is the window a
    DNS-rebinding server needs: answer public for the check, private for the
    connect. This adapter closes that window by routing the connection to the
    address that was actually validated, while everything else stays name-based:

    * the request URL that ``requests`` prepares and logs is untouched;
    * the ``Host`` header is set from the URL's authority as sent;
    * for HTTPS, SNI (``server_hostname``) and certificate hostname
      verification (``assert_hostname``) both use the hostname as sent
      (lower-case, IDNA-encoded), so certificate validation is unchanged and
      still fails on a mismatch.

    The pin holds for one scheme, host and port only (K3.11): asked to connect
    for a request whose URL, as sent, names anything else (or carries
    userinfo), it raises :class:`PinnedHostMismatch` and opens nothing.
    """

    def __init__(self, *, hostname: str, pinned_ip: str, port: int, scheme: str) -> None:
        self.hostname = hostname
        self.pinned_ip = pinned_ip
        self.port = port
        self.scheme = scheme
        self.connect_host = _as_url_host(pinned_ip)
        self.host_header = _host_header(hostname, port, scheme)
        self._pinned = UrlAuthority(
            scheme=scheme.lower(), host=_canonical_host(hostname), port=port
        )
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
        self._check_target(request.url or "")
        _, pool_kwargs = self.build_connection_pool_key_attributes(request, verify, cert)
        return self._connection_from_pin(self._pinned.scheme, self.port, pool_kwargs)

    def get_connection(
        self,
        url: str,
        proxies: dict[str, str] | None = None,
    ) -> HTTPConnectionPool:
        # Legacy hook, used by requests < 2.32. Overridden so the pin holds on
        # both adapter APIs rather than silently falling back to a name lookup.
        if proxies and requests.utils.select_proxy(url, proxies) is not None:
            raise RuntimeError("cannot pin a connection that is routed through a proxy")
        self._check_target(url)
        return self._connection_from_pin(self._pinned.scheme, self.port, {})

    def _check_target(self, url: str) -> None:
        """Refuse unless ``url`` (already prepared) is for the pinned scheme, host and port."""
        try:
            parts = urlsplit(url)
            userinfo = _has_userinfo(parts)
            target = _authority_of(parts)
        except Exception as exc:  # noqa: BLE001 - fail closed: never connect for an unread URL
            raise PinnedHostMismatch(
                f"refusing a pinned connection: the request URL cannot be read "
                f"({type(exc).__name__})"
            ) from None
        if userinfo:
            raise PinnedHostMismatch("refusing a pinned connection: the request URL has userinfo")
        if target != self._pinned:
            raise PinnedHostMismatch(
                f"refusing a pinned connection: the request is for {target.describe()} "
                f"but the connection was validated for {self._pinned.describe()}"
            )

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
    than letting an unpinned connection proceed. The scheme, host and port come
    from ``_url_authority``, the same as-sent reading the SSRF check used, so a
    URL the two parsers read differently is refused here too (K3.11).
    """
    authority = _url_authority(url)
    adapter = _PinnedHostAdapter(
        hostname=authority.host,
        pinned_ip=pinned_ip,
        port=authority.port,
        scheme=authority.scheme,
    )
    session.mount(f"{authority.scheme}://", adapter)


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
        self._warn_if_web_search_endpoint_refused()

    def _warn_if_web_search_endpoint_refused(self) -> None:
        """Warn at startup when ``web_search.endpoint`` lies outside the ``_web_search`` policy.

        Judges only what an ``allowed_hosts`` or ``allowed_schemes`` edit fixes
        (scheme, host and port, as sent) and names the entry to add, so an
        endpoint on a non-default port (a local SearXNG on 8080, say) is
        caught before the first search is refused. The path is left to the
        request-time check.
        """
        endpoint = self._web_search_endpoint()
        policy = self._policies.get("_web_search")
        if not endpoint or policy is None:
            return
        shown = _redact_userinfo(endpoint)
        try:
            authority = _url_authority(endpoint)
        except UrlAuthorityError as exc:
            LOGGER.warning(
                "web_search.endpoint %s cannot be used (%s); every web_search will be refused",
                _echoable_url(endpoint, str(exc)),
                exc,
            )
            return
        fixes: list[str] = []
        if authority.scheme not in policy.allowed_schemes:
            fixes.append(f'add "{authority.scheme}" to allowed_schemes')
        if not any(rule.allows(authority) for rule in policy.host_rules):
            fixes.append(f'add "{authority.entry()}" to allowed_hosts')
        if fixes:
            LOGGER.warning(
                "web_search.endpoint %s is refused by the _web_search policy in secrets.yaml; "
                "%s under credentials._web_search",
                shown,
                " and ".join(fixes),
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
        try:
            parsed = urlparse(url)
        except ValueError as exc:
            # Refused with the type only: the parser's message can quote the netloc.
            return PolicyResult(
                allowed=False,
                reason=f"URL cannot be read ({type(exc).__name__}) for integration '{integration}'",
            )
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

        # Where the request goes is judged as sent (K3.11): the scheme, host and
        # port `requests` will connect to, which the `urlparse` reading must
        # agree with, and no userinfo (which would also make `requests` replace
        # the injected credential with a Basic header of the model's choosing).
        # Checked before the path, so a reason never quotes a path that one
        # parser reads as userinfo.
        try:
            authority = _url_authority(url, method_upper)
        except UrlAuthorityError as exc:
            return PolicyResult(allowed=False, reason=f"{exc} for integration '{integration}'")
        problem = _authority_problem(policy, authority)
        if problem is not None:
            return PolicyResult(allowed=False, reason=problem)

        # The path is checked in two forms and both must pass (K3.10). The raw
        # path is what the model wrote and what the policy author wrote
        # `allowed_paths` against. The wire path is what `requests` actually
        # sends (dot segments removed, characters re-quoted), which is what the
        # server acts on. Checking only the raw form let `/repos/../orgs/x`
        # match `/repos/*` and go out as `/orgs/x`; checking only the wire form
        # would accept spellings the policy never named. Dot segments and
        # ambiguous separators are refused in either form before any glob is
        # tried.
        path = parsed.path or "/"
        problem = _path_shape_problem(path)
        if problem is not None:
            return PolicyResult(
                allowed=False,
                reason=f"path {path} {problem} for integration '{integration}'",
            )
        if not any(fnmatch(path, pattern) for pattern in policy.allowed_paths):
            return PolicyResult(
                allowed=False,
                reason=(
                    f"path {path} not matched by allowed_paths {list(policy.allowed_paths)} "
                    f"for integration '{integration}'"
                ),
            )
        try:
            wire_path = _wire_path(method_upper, url)
        except Exception as exc:  # noqa: BLE001 - fail closed: what would be sent is unknown
            return PolicyResult(
                allowed=False,
                reason=(
                    f"URL cannot be prepared for sending ({type(exc).__name__}) "
                    f"for integration '{integration}'"
                ),
            )
        problem = _path_shape_problem(wire_path)
        if problem is not None:
            return PolicyResult(
                allowed=False,
                reason=f"path {wire_path} as sent {problem} for integration '{integration}'",
            )
        if not any(fnmatch(wire_path, pattern) for pattern in policy.allowed_paths):
            return PolicyResult(
                allowed=False,
                reason=(
                    f"path {wire_path} as sent not matched by allowed_paths "
                    f"{list(policy.allowed_paths)} for integration '{integration}'"
                ),
            )

        protected_by_lower = {name.lower(): name for name in policy.protected_headers}
        for header_name in headers:
            canonical = protected_by_lower.get(header_name.lower())
            if canonical is not None:
                return PolicyResult(
                    allowed=False,
                    reason=(f"header '{canonical}' is protected for integration '{integration}'"),
                )

        return PolicyResult(allowed=True, reason=None)

    def _deny(self, integration: str, method: str, url: str, reason: str) -> dict[str, Any]:
        # The URL's userinfo is redacted (or the URL withheld): the envelope
        # reaches the journal.
        return {
            "success": False,
            "error": "policy_denied",
            "reason": reason,
            "integration": integration,
            "requested_method": method.upper(),
            "requested_url": _echoable_url(url, reason),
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

        The host checked and resolved is the one ``requests`` will send to
        (``_url_authority``: IDNA-encoded, the ``urlparse`` reading agreeing,
        no userinfo), so a URL the two parsers read differently is refused
        rather than checked under one reading and connected under the other.
        """
        try:
            scheme = urlparse(url).scheme.lower()
        except ValueError as exc:
            return _ssrf_denied(f"URL cannot be read ({type(exc).__name__})")
        if scheme not in _PUBLIC_ALLOWED_SCHEMES:
            label = scheme or "<none>"
            return _ssrf_denied(f"unsupported URL scheme '{label}' for public URL policy")

        try:
            hostname = _url_authority(url).host
        except UrlAuthorityError as exc:
            return _ssrf_denied(str(exc))

        for pattern in self._denied_hosts:
            if fnmatch(hostname, pattern):
                return _ssrf_denied(f"SSRF: host '{hostname}' matches denied pattern '{pattern}'")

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
        injected_denial = self._injected_url_denial(
            policy=policy,
            integration_name=integration_name,
            method=method,
            url=url,
            final_url=final_url,
            model_headers=model_headers,
            enforce_validation=True,
        )
        if injected_denial is not None:
            return injected_denial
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
        injected_denial = self._injected_url_denial(
            policy=policy,
            integration_name=integration_name,
            method=method,
            url=url,
            final_url=final_url,
            model_headers=model_headers,
            enforce_validation=enforce_validation,
        )
        if injected_denial is not None:
            return injected_denial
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

    def _injected_url_denial(
        self,
        *,
        policy: Policy,
        integration_name: str,
        method: str,
        url: str,
        final_url: str,
        model_headers: dict[str, str],
        enforce_validation: bool,
    ) -> dict[str, Any] | None:
        """Refuse if ``_inject`` changed the URL into one that would not pass (K3.11).

        ``_inject`` returns the URL unchanged today. Should it ever rewrite it,
        the URL actually sent must pass the same policy check, and must keep
        the scheme, host and port that were validated (and, on the public
        paths, SSRF-checked and pinned).
        """
        if final_url == url:
            return None
        if enforce_validation:
            denial = self._validate_or_deny(
                policy=policy,
                integration_name=integration_name,
                method=method,
                url=final_url,
                model_headers=model_headers,
            )
            if denial is not None:
                return denial
        try:
            unchanged = _url_authority(final_url, method) == _url_authority(url, method)
        except UrlAuthorityError:
            unchanged = False
        if unchanged:
            return None
        reason = "credential injection changed the scheme, host or port of the URL; not sent"
        return self._deny(integration_name, method, final_url, reason)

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
        request = parsed

        search_format = self._web_search_format()
        groups: list[dict[str, Any]] = []
        partial = False
        for query in request.queries:
            outcome = self._run_web_search_query(
                policy=policy,
                endpoint=endpoint,
                search_format=search_format,
                query=query,
                request=request,
            )
            if isinstance(outcome, dict):
                # A rate limit part-way through a fan-out is reported as a
                # partial answer, so the groups already paid for are not thrown
                # away. The *first* query being limited, and every other kind of
                # failure, is still the whole call's result — which is what the
                # single-query contract has always returned.
                if outcome.get("error") == "rate_limited" and groups:
                    partial = True
                    break
                return outcome
            groups.append({"query": query, "results": outcome})

        if request.legacy_query:
            # A pre-K2.16 guest sent `query` and knows only `{success, results}`.
            # It gets exactly the envelope it has always got, byte for byte.
            return {"success": True, "results": groups[0]["results"]}
        envelope: dict[str, Any] = {"success": True, "groups": groups, "partial": partial}
        if len(groups) == 1:
            # Flat `results` alongside the group spares a one-query caller the
            # unwrapping, and is the key an older reader would look for.
            envelope["results"] = groups[0]["results"]
        return envelope

    def _run_web_search_query(
        self,
        *,
        policy: Policy,
        endpoint: str,
        search_format: str,
        query: str,
        request: _WebSearchRequest,
    ) -> list[dict[str, str]] | dict[str, Any]:
        """Run one query, returning its normalized results or a failure envelope.

        Each query is its own `_execute_policy_request`, so policy validation,
        SSRF handling and the rate-limit bucket apply per query rather than per
        fan-out: four queries cost four tokens.
        """
        query_text = query + _web_search_site_filter(request.domains)
        # Both validators refuse CR/LF in a query and the site: filter is built
        # only from hostnames that matched `^[a-z0-9.-]+$`, so no request-line
        # splitting byte can reach the outbound URL. Asserted, not re-checked:
        # if this ever trips it is a validator bug, not guest input.
        assert "\r" not in query_text and "\n" not in query_text

        query_params = {"q": query_text}
        if search_format != "brave":
            query_params["format"] = "json"
        query_params.update(_web_search_recency_params(request.recency_days, search_format))
        search_url = _append_query_params(endpoint, query_params)
        execute_result = self._execute_policy_request(
            policy=policy,
            integration_name="_web_search",
            method="GET",
            url=search_url,
            model_headers={},
            body=None,
            rate_limit_key="_web_search",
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
            return _normalize_brave_results(payload_json, request.max_results)
        return _normalize_searxng_results(payload_json, request.max_results)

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
            # Any host on any port: these paths carry no credential and are
            # SSRF-checked by address instead. The as-sent agreement and
            # userinfo checks in `_validate` still apply.
            allowed_hosts=("*:*",),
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

    Patterns are put in the form the checked host has (K3.11): lower-case,
    non-ASCII labels IDNA-encoded, IPv6 literals compressed. A pattern that
    cannot be (a non-ASCII label with a glob in it, say) is dropped with a
    warning naming it, and the rest of the operator's list is kept; only if
    nothing usable is left does the default list apply.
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
        try:
            patterns.append(_normalize_host_glob(item))
        except ValueError as exc:
            # Dropping one entry keeps the operator's others; falling back to
            # the default list here would drop them all.
            LOGGER.warning(
                "broker.public_policy.denied_hosts entry %r cannot be used (%s); "
                "ignoring that entry",
                item,
                exc,
            )
    if not patterns:
        LOGGER.warning(
            "broker.public_policy.denied_hosts has no usable entry; "
            "using the default denied-host list",
        )
        return _DEFAULT_DENIED_HOSTS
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


@dataclass(frozen=True)
class _WebSearchRequest:
    """A validated `web_search` payload, whatever shape the guest sent."""

    queries: tuple[str, ...]
    max_results: int
    domains: tuple[str, ...]
    recency_days: int | None
    # True when the guest sent the pre-K2.16 `query` string rather than a
    # `queries` list, which is answered with the pre-K2.16 flat envelope.
    legacy_query: bool


def _parse_web_search_payload(
    payload: dict[str, Any],
    default_max_results: int,
) -> _WebSearchRequest | dict[str, Any]:
    queries_raw = payload.get("queries")
    query_raw = payload.get("query")
    if queries_raw is not None and query_raw is not None:
        return _invalid_request("web_search accepts query or queries, not both")
    legacy_query = queries_raw is None
    if legacy_query:
        # The pre-K2.16 single-query payload. Guests newer than this broker send
        # `queries`; older guest images (and older rootfs builds) send `query`,
        # and both must keep working across an upgrade in either direction.
        if not isinstance(query_raw, str) or not query_raw.strip():
            return _invalid_request("web_search.query must be a non-empty string")
        queries = [query_raw.strip()]
    else:
        parsed_queries = _parse_web_search_queries(queries_raw)
        if isinstance(parsed_queries, dict):
            return parsed_queries
        queries = parsed_queries

    for query in queries:
        if len(query) > _WEB_SEARCH_MAX_QUERY_CHARS:
            return _invalid_request(
                f"web_search queries must be {_WEB_SEARCH_MAX_QUERY_CHARS} characters or fewer"
            )
        if "\r" in query or "\n" in query:
            return _invalid_request("web_search queries must not contain line breaks")

    domains = _parse_web_search_domains(payload.get("domains"))
    if isinstance(domains, dict):
        return domains
    recency_days = _parse_web_search_recency_days(payload.get("recency_days"))
    if isinstance(recency_days, dict):
        return recency_days

    max_results = default_max_results
    max_results_raw = payload.get("max_results")
    if max_results_raw is not None:
        parsed_max_results = _to_positive_int(max_results_raw)
        if parsed_max_results is None:
            return _invalid_request("web_search.max_results must be a positive integer")
        # The guest clamps to the operator's cap too, but the guest is not the
        # boundary: a payload from anywhere else must not widen the slice.
        max_results = min(parsed_max_results, default_max_results)

    return _WebSearchRequest(
        queries=tuple(queries),
        max_results=max_results,
        domains=domains,
        recency_days=recency_days,
        legacy_query=legacy_query,
    )


def _parse_web_search_queries(raw: Any) -> list[str] | dict[str, Any]:
    shape = f"web_search.queries must be a list of 1 to {_WEB_SEARCH_MAX_QUERIES} non-empty strings"
    if not isinstance(raw, list) or not 1 <= len(raw) <= _WEB_SEARCH_MAX_QUERIES:
        return _invalid_request(shape)
    queries: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            return _invalid_request(shape)
        query = item.strip()
        if query not in queries:
            queries.append(query)
    return queries


def _parse_web_search_domains(raw: Any) -> tuple[str, ...] | dict[str, Any]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > _WEB_SEARCH_MAX_DOMAINS:
        return _invalid_request(
            f"web_search.domains must be a list of at most {_WEB_SEARCH_MAX_DOMAINS} hostnames"
        )
    domains: list[str] = []
    for item in raw:
        domain = item.strip().lower() if isinstance(item, str) else ""
        if not _WEB_SEARCH_DOMAIN_PATTERN.fullmatch(domain):
            return _invalid_request(
                "web_search.domains entries must be hostnames matching ^[a-z0-9.-]+$"
            )
        if domain not in domains:
            domains.append(domain)
    return tuple(domains)


def _parse_web_search_recency_days(raw: Any) -> int | dict[str, Any] | None:
    if raw is None:
        return None
    if (
        isinstance(raw, bool)
        or not isinstance(raw, int)
        or not 1 <= raw <= _WEB_SEARCH_MAX_RECENCY_DAYS
    ):
        return _invalid_request(
            "web_search.recency_days must be an integer between 1 and "
            f"{_WEB_SEARCH_MAX_RECENCY_DAYS}"
        )
    return raw


def _web_search_site_filter(domains: tuple[str, ...]) -> str:
    """Render a domain allowlist as the `site:` clause both providers understand."""
    if not domains:
        return ""
    return " (" + " OR ".join(f"site:{domain}" for domain in domains) + ")"


def _web_search_recency_params(recency_days: int | None, search_format: str) -> dict[str, str]:
    if recency_days is None:
        return {}
    for ceiling, brave_freshness, searxng_time_range in _WEB_SEARCH_RECENCY_BUCKETS:
        if recency_days <= ceiling:
            if search_format == "brave":
                return {"freshness": brave_freshness}
            return {"time_range": searxng_time_range}
    return {}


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
