"""Regression tests: broker path checks see the path as it is sent (K3.10).

`_validate` matched `urlparse(url).path` against `allowed_paths` with
`fnmatch`, whose `*` crosses `/`, but `requests` removes dot segments before it
sends. A path could therefore match its glob as written and reach the server
as a different path, with the integration's credential attached. Reproduced
offline (pre-existing, `v0.4.0` and earlier):

* `GET https://api.github.com/repos/../orgs/acme/members` matched
  `allowed_paths: ["/repos/*"]` and was sent as `/orgs/acme/members` with the
  GitHub token.
* `https://api.notion.com/v1/../admin` matched `/v1/*` and was sent as
  `/admin`; `/v1/%2e%2e/admin` was sent as a literal `/v1/../admin`, which the
  server then normalises.

`_RedirectGuard` re-validates hops through `_validate`, so a redirect
`Location` with dot segments had the same hole. These tests defend:

* **Dot segments are refused in every spelling.** A `.` or `..` segment,
  literal or percent-encoded (any case, mixed with literal dots), is a policy
  denial on the initial request, on every redirect hop and on `_public`
  requests, and nothing is injected or sent. A dot inside a segment (`a.b`,
  `c..d`, `.hidden`) is not a dot segment.
* **Encoded slashes and backslashes are refused.** Servers disagree on whether
  `%2F`, `%5C` and a literal backslash separate segments, so a glob cannot say
  which resource they name. A backslash in the authority also moves the host
  `requests` connects to; the refusal on the path as sent stops that too.
* **Both forms must match.** The raw path (what the model wrote and the
  policy author globbed) and the path `requests` will send must each match
  `allowed_paths`; a URL that cannot be prepared is refused.
* **Nothing else changed.** Legitimate paths, `..` in a query string,
  percent-encoded characters other than the refused ones, and `web_fetch`
  (no credential, no path policy, SSRF-checked by host) behave as before.
"""

from __future__ import annotations

import dataclasses
from collections import deque
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

import pytest
import requests

import sandbox.broker as broker_module
from sandbox.broker import Policy, RequestBroker, UrlAuthority
from tests.broker_helpers import _broker_config, _credentials, _mapped_dns

_GITHUB_TOKEN = "github-secret-token"
_NOTION_TOKEN = "notion-secret-token"

_DOT_SEGMENT_REASON = "contains a dot segment"
_SEPARATOR_REASON = "contains an encoded slash or a backslash"


# --- Fakes -----------------------------------------------------------------------


@dataclasses.dataclass
class _Reply:
    status_code: int = 200
    body: bytes = b'{"web":{"results":[]}}'
    headers: dict[str, str] = dataclasses.field(
        default_factory=lambda: {"Content-Type": "application/json"}
    )
    encoding: str = "utf-8"

    def iter_content(self, chunk_size: int = 8192) -> Iterator[bytes]:
        _ = chunk_size
        yield self.body


@dataclasses.dataclass(frozen=True)
class _Sent:
    method: str
    url: str
    headers: dict[str, str]
    body: str | None


class _FakeNetwork:
    """Stands in for ``requests.Session.request``: records every send, replays replies."""

    def __init__(self, events: list[str]) -> None:
        self.sent: list[_Sent] = []
        self.replies: deque[_Reply] = deque()
        self._events = events

    def request(self, **kwargs: Any) -> _Reply:
        self._events.append("network")
        self.sent.append(
            _Sent(
                method=str(kwargs["method"]),
                url=str(kwargs["url"]),
                headers=dict(kwargs["headers"]),
                body=kwargs["data"],
            )
        )
        return self.replies.popleft() if self.replies else _Reply()


def _record_inject(
    broker: RequestBroker,
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
) -> list[str]:
    """Wrap ``broker._inject`` so each call is logged in ``events``; return the call list."""
    original = broker._inject
    calls: list[str] = []

    def _recording(policy: Policy, headers: dict[str, str], url: str) -> tuple[dict[str, str], str]:
        events.append("inject")
        calls.append(url)
        return original(policy, headers, url)

    monkeypatch.setattr(broker, "_inject", _recording)
    return calls


# --- Policy fixtures -------------------------------------------------------------


def _github_record() -> dict[str, object]:
    return {
        "auth_type": "bearer",
        "token": _GITHUB_TOKEN,
        "allowed_hosts": ["api.github.com"],
        "allowed_methods": ["GET", "POST"],
        "allowed_paths": ["/repos/*", "/user"],
        "allowed_schemes": ["https"],
        "protected_headers": ["Authorization"],
        "default_headers": {},
        "max_response_bytes": 4096,
        "rate_limit": None,
    }


def _all_credentials(**notion: object) -> dict[str, dict[str, object]]:
    credentials = _credentials()
    credentials["github"] = _github_record()
    credentials["notion"] = {**credentials["notion"], "rate_limit": None, **notion}
    return credentials


def _broker(credentials: dict[str, dict[str, object]] | None = None) -> RequestBroker:
    return RequestBroker(
        credentials=_all_credentials() if credentials is None else credentials,
        config=_broker_config(),
    )


def _get(url: str, integration: str | None = "notion") -> dict[str, Any]:
    payload: dict[str, Any] = {"action": "http_request", "method": "GET", "url": url}
    if integration is not None:
        payload["integration"] = integration
    return payload


@pytest.fixture
def events() -> list[str]:
    return []


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch, events: list[str]) -> _FakeNetwork:
    fake = _FakeNetwork(events)
    monkeypatch.setattr(requests.Session, "request", lambda self, **kw: fake.request(**kw))
    _mapped_dns(monkeypatch, {})
    return fake


def _urlparse_reading(url: str, method: str = "GET") -> UrlAuthority:
    """Where the broker thought a URL went before K3.11: `urlparse` alone."""
    _ = method
    parsed = urlsplit(url)
    return UrlAuthority(scheme=parsed.scheme, host=parsed.hostname or "", port=443)


def _assert_refused(
    result: dict[str, Any],
    reason: str,
    network: _FakeNetwork,
    injected: list[str],
) -> None:
    assert result["success"] is False, result
    assert result["error"] == "policy_denied", result
    assert reason in result["reason"], result
    assert network.sent == []
    assert injected == []


# --- The reproductions ---------------------------------------------------------


@pytest.mark.parametrize(
    ("integration", "url", "sent_as"),
    [
        ("github", "https://api.github.com/repos/../orgs/acme/members", "/orgs/acme/members"),
        ("notion", "https://api.notion.com/v1/../admin", "/admin"),
        ("notion", "https://api.notion.com/v1/%2e%2e/admin", "/v1/../admin"),
    ],
    ids=["github-orgs", "notion-admin", "notion-encoded"],
)
def test_the_reproductions_are_refused_and_nothing_is_sent(
    integration: str,
    url: str,
    sent_as: str,
    network: _FakeNetwork,
    events: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = _broker()
    injected = _record_inject(broker, monkeypatch, events)
    # The hole: the path matches its glob as written, but `requests` sends
    # another one (or, for `%2e%2e`, one the server will resolve elsewhere).
    assert urlsplit(requests.Request("GET", url).prepare().url).path == sent_as

    result = broker.handle(_get(url, integration))

    # Refused on the path as written, which is the one the denial names.
    _assert_refused(result, f"path {urlsplit(url).path} {_DOT_SEGMENT_REASON}", network, injected)
    assert result["integration"] == integration
    assert result["requested_url"] == url
    assert _GITHUB_TOKEN not in str(result) and _NOTION_TOKEN not in str(result)


# --- Every spelling of a dot segment ---------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/v1/./pages",
        "/./v1/pages",
        "/v1/pages/.",
        "/../v1/pages",
        "/v1/../v1/pages",
        "/v1/pages/x/..",
        "/v1/pages/x/../",
        "/v1/%2e%2e/admin",
        "/v1/%2E%2E/admin",
        "/v1/.%2e/admin",
        "/v1/%2e./admin",
        "/v1/.%2E/admin",
        "/v1/%2e/pages",
        "/v1/%2E/pages",
        "/v1/pages/%2e%2e",
    ],
)
def test_a_dot_segment_in_any_spelling_is_refused(
    path: str,
    network: _FakeNetwork,
    events: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = _broker()
    injected = _record_inject(broker, monkeypatch, events)

    result = broker.handle(_get(f"https://api.notion.com{path}"))

    # Judged on the path as written, before `requests` decodes `%2e`.
    _assert_refused(result, f"path {path} {_DOT_SEGMENT_REASON}", network, injected)


@pytest.mark.parametrize(
    "path",
    ["/v1/a%2fb", "/v1/a%2Fb", "/v1/a%5cb", "/v1/a%5Cb", "/v1/a\\b"],
)
def test_an_encoded_slash_or_a_backslash_is_refused(
    path: str,
    network: _FakeNetwork,
    events: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = _broker()
    injected = _record_inject(broker, monkeypatch, events)

    result = broker.handle(_get(f"https://api.notion.com{path}"))

    _assert_refused(result, f"path {path} {_SEPARATOR_REASON}", network, injected)


def test_a_backslash_in_the_authority_cannot_move_the_credential_to_another_host(
    network: _FakeNetwork,
    events: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `urlparse` reads the host as api.github.com; `requests` connects to
    # evil.example and sends `/%5C@api.github.com/repos/o/r`. Only the path
    # as sent shows the backslash, so only that check catches it. Since K3.11
    # the as-sent host check refuses this URL first, so it is replaced here by
    # the `urlparse` reading it superseded: the path check must hold alone.
    url = "https://evil.example\\@api.github.com/repos/o/r"
    assert urlsplit(url).hostname == "api.github.com"
    prepared = urlsplit(requests.Request("GET", url).prepare().url)
    assert (prepared.hostname, prepared.path) == ("evil.example", "/%5C@api.github.com/repos/o/r")
    monkeypatch.setattr(broker_module, "_url_authority", _urlparse_reading)
    broker = _broker()
    injected = _record_inject(broker, monkeypatch, events)

    result = broker.handle(_get(url, "github"))

    _assert_refused(result, _SEPARATOR_REASON, network, injected)
    assert "as sent" in result["reason"]


# --- The raw path and the wire path both decide ----------------------------------


def test_a_path_whose_wire_form_leaves_allowed_paths_is_refused(
    network: _FakeNetwork,
    events: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `requests` decodes unreserved characters: `%61dmin` is sent as `admin`.
    # As written the path matches `[!a]*` (it starts with `%`); as sent it
    # does not.
    broker = _broker(_all_credentials(allowed_paths=["/v1/[!a]*"]))
    injected = _record_inject(broker, monkeypatch, events)
    url = "https://api.notion.com/v1/%61dmin"
    assert urlsplit(requests.Request("GET", url).prepare().url).path == "/v1/admin"

    result = broker.handle(_get(url))

    _assert_refused(result, "/v1/admin as sent not matched by allowed_paths", network, injected)


def test_a_spelling_the_policy_does_not_name_is_refused_even_if_its_wire_form_matches(
    network: _FakeNetwork,
    events: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Sent as `/v1/pages/x`, which matches; written as `/v1/pag%65s/x`, which
    # does not. The raw form still decides, as it did before K3.10.
    broker = _broker(_all_credentials(allowed_paths=["/v1/pages/*"]))
    injected = _record_inject(broker, monkeypatch, events)

    result = broker.handle(_get("https://api.notion.com/v1/pag%65s/x"))

    _assert_refused(result, "path /v1/pag%65s/x not matched by allowed_paths", network, injected)
    assert "as sent" not in result["reason"]


@pytest.mark.parametrize(
    ("wire_path", "reason"),
    [
        ("/admin", "/admin as sent not matched by allowed_paths"),
        ("/v1/../admin", f"/v1/../admin as sent {_DOT_SEGMENT_REASON}"),
        ("/v1/a%2Fb", f"/v1/a%2Fb as sent {_SEPARATOR_REASON}"),
    ],
)
def test_validate_judges_the_path_the_wire_computation_returns(
    wire_path: str,
    reason: str,
    network: _FakeNetwork,
    events: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = _broker()
    injected = _record_inject(broker, monkeypatch, events)
    calls: list[tuple[str, str]] = []

    def _fake_wire_path(method: str, url: str) -> str:
        calls.append((method, url))
        return wire_path

    monkeypatch.setattr(broker_module, "_wire_path", _fake_wire_path)
    url = "https://api.notion.com/v1/pages/abc"

    result = broker.handle(_get(url))

    _assert_refused(result, reason, network, injected)
    assert calls == [("GET", url)]


def test_a_url_that_cannot_be_prepared_is_refused(
    network: _FakeNetwork,
    events: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = _broker()
    injected = _record_inject(broker, monkeypatch, events)

    # `urlparse` never reads the port; `requests` rejects it.
    result = broker.handle(_get("https://api.notion.com:99999/v1/pages"))

    _assert_refused(result, "URL cannot be prepared for sending (InvalidURL)", network, injected)


@pytest.mark.parametrize(
    "url",
    [
        "https://api.github.com/repos/o/r/contents/a.b/c..d",
        "https://api.github.com/repos/o/r/git/refs/heads/feature/x?q=../..",
        "https://api.notion.com/v1/pages/.hidden/%20x%C3%A9;p=1",
    ],
)
def test_the_wire_path_is_the_path_a_session_prepares(url: str) -> None:
    session = requests.Session()
    session.trust_env = False
    prepared = session.prepare_request(requests.Request(method="GET", url=url))

    assert broker_module._wire_path("GET", url) == urlsplit(prepared.url).path


# --- Redirect hops ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("location", "reason"),
    [
        ("https://api.notion.com/v1/../admin", _DOT_SEGMENT_REASON),
        ("https://api.notion.com/v1/%2e%2e/admin", _DOT_SEGMENT_REASON),
        ("https://api.notion.com/v1/x/../pages", _DOT_SEGMENT_REASON),
        ("/v1/%2e%2e/admin", _DOT_SEGMENT_REASON),
        ("%2E%2E/%2e%2E/admin", _DOT_SEGMENT_REASON),
        ("https://api.notion.com/v1/a%2fb", _SEPARATOR_REASON),
        # `urljoin` resolves literal dots in a relative Location itself, so the
        # hop is judged as `/admin`, which allowed_paths refuses.
        ("../../admin", "not matched by allowed_paths"),
    ],
    ids=[
        "absolute",
        "absolute-encoded",
        "absolute-landing-inside",
        "relative-rooted-encoded",
        "relative-encoded",
        "absolute-encoded-slash",
        "relative-literal",
    ],
)
def test_a_redirect_hop_with_dot_segments_is_refused_and_not_followed(
    location: str,
    reason: str,
    network: _FakeNetwork,
) -> None:
    broker = _broker()
    network.replies.append(_Reply(status_code=302, body=b"", headers={"Location": location}))
    url = "https://api.notion.com/v1/pages/abc"

    result = broker.handle(_get(url))

    assert result["success"] is False and result["error"] == "policy_denied", result
    assert reason in result["reason"]
    assert result["requested_url"] != url
    assert [sent.url for sent in network.sent] == [url]


def test_a_public_redirect_hop_with_dot_segments_is_refused(network: _FakeNetwork) -> None:
    broker = _broker()
    location = "https://public.example.com/a/%2e%2e/b"
    network.replies.append(_Reply(status_code=301, body=b"", headers={"Location": location}))
    url = "https://public.example.com/a/b"

    result = broker.handle(_get(url, integration=None))

    assert result["error"] == "policy_denied" and _DOT_SEGMENT_REASON in result["reason"]
    assert result["integration"] == "_public"
    assert [sent.url for sent in network.sent] == [url]


# --- What must not change --------------------------------------------------------


@pytest.mark.parametrize(
    ("integration", "url"),
    [
        ("github", "https://api.github.com/repos/o/r/contents/a.b/c..d"),
        ("github", "https://api.github.com/repos/o/r/contents/.github/workflows/ci.yml"),
        ("github", "https://api.github.com/repos/o/r/git/refs/heads/feature/x"),
        ("github", "https://api.github.com/repos/o/r/contents/docs/my%20file.md"),
        ("github", "https://api.github.com/repos/o/r/issues?q=../..&state=open"),
        ("github", "https://api.github.com/repos/o/r/releases/tags/v1.2"),
        ("github", "https://api.github.com/user"),
        ("notion", "https://api.notion.com/v1/pages/.hidden"),
        ("notion", "https://api.notion.com/v1/pages/abc..def/"),
        ("notion", "https://api.notion.com/v1/search%3Fx"),
    ],
)
def test_legitimate_paths_are_sent_unchanged(
    integration: str,
    url: str,
    network: _FakeNetwork,
    events: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = _broker()
    injected = _record_inject(broker, monkeypatch, events)

    result = broker.handle(_get(url, integration))

    assert result["success"] is True, result
    assert injected == [url]
    [sent] = network.sent
    assert sent.url == url


def test_a_public_request_with_a_dot_segment_is_refused(
    network: _FakeNetwork,
    events: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = _broker()
    injected = _record_inject(broker, monkeypatch, events)

    result = broker.handle(_get("https://public.example.com/a/../b", integration=None))

    _assert_refused(result, _DOT_SEGMENT_REASON, network, injected)
    assert result["integration"] == "_public"


@pytest.mark.parametrize(
    "url",
    ["https://example.com/a/../b", "https://example.com/a/%2e%2e/b", "https://example.com/a%2fb"],
)
def test_web_fetch_is_not_path_validated(url: str, network: _FakeNetwork) -> None:
    broker = _broker()

    result = broker.handle({"action": "web_fetch", "url": url})

    assert result["success"] is True, result
    [sent] = network.sent
    assert sent.url == url
    assert "Authorization" not in sent.headers
