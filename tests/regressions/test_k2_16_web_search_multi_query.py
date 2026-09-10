"""Regression tests for the `web_search` multi-query fan-out (K2.16).

K2.16 let one `web_search` decision carry up to four queries plus `domains` and
`recency_days` filters. That widened the guest/broker payload for a tool that
sits on the trust boundary, and it changed a shape the model has been reading
since K1. These tests defend three things against that change:

* **No observation drift.** A single-query call must still produce the exact
  same bytes on stdout as it did before the fan-out landed, and a pre-K2.16
  guest image sending the old `query` payload must still get the old flat
  `{success, results}` envelope from the broker. Either regression would break
  a running agent halfway through an upgrade.
* **No request-line injection.** The query the model supplies is concatenated
  into an outbound URL. A CR or LF in a query, or a `domains` entry that is not
  a bare hostname, must be refused by the broker itself — never merely by the
  guest, which an attacker who owns the sandbox controls.
* **No policy or rate-limit bypass through fan-out.** Every query in a call is
  its own policy-validated request that consumes its own rate-limit token, so
  four queries can never cost one token or skip the `_web_search` policy.
"""

from __future__ import annotations

from typing import Any

import pytest
import responses

from agent.llm_types import ToolCall
from agent.tools import Tools
from sandbox.broker import RequestBroker
from tests.broker_helpers import _broker_config, _credentials
from tests.fakes import FakeBrokerClient

# The exact stdout a single-query `web_search` produced before K2.16. Pinned as
# a literal rather than rebuilt from the code under test: a helper that changed
# alongside the tool would hide precisely the drift this guards.
_PRE_K2_16_STDOUT = (
    "--- BEGIN DATA ---\n"
    '{"success":true,"results":[{"title":"A","url":"https://a.example","snippet":"S"}]}'
    "\n--- END DATA ---"
)


def _search_config(search_format: str = "brave") -> dict[str, object]:
    config = _broker_config()
    config["web_search"] = {
        "endpoint": "https://search.example.com/search",
        "format": search_format,
        "max_results": 10,
    }
    return config


def _brave_body() -> dict[str, Any]:
    return {"web": {"results": [{"title": "A", "url": "https://a.example", "description": "S"}]}}


def test_single_query_observation_is_byte_identical_to_pre_k2_16() -> None:
    broker = FakeBrokerClient(
        {
            "broker": {
                "success": True,
                "groups": [
                    {
                        "query": "llm",
                        "results": [{"title": "A", "url": "https://a.example", "snippet": "S"}],
                    }
                ],
                "partial": False,
                "results": [{"title": "A", "url": "https://a.example", "snippet": "S"}],
            }
        }
    )
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(ToolCall(tool="web_search", args={"query": "llm"}))

    assert result.exit_code == 0
    assert result.stderr == ""
    # No `groups` and no `partial` leak into a plain search's observation.
    assert result.stdout == _PRE_K2_16_STDOUT


@responses.activate
def test_legacy_query_payload_still_gets_the_pre_k2_16_broker_envelope() -> None:
    """A rootfs image older than this broker sends `query`, not `queries`."""
    broker = RequestBroker(credentials=_credentials(), config=_search_config())
    responses.add(
        responses.GET,
        "https://search.example.com/search",
        json=_brave_body(),
        status=200,
        headers={"Content-Type": "application/json"},
    )

    result = broker.handle({"action": "web_search", "query": "llm"})

    assert result == {
        "success": True,
        "results": [{"title": "A", "url": "https://a.example", "snippet": "S"}],
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"query": "a\r\nHost: evil.example"},
        {"queries": ["ok", "a\r\nHost: evil.example"]},
        {"queries": ["a\nX-Injected: 1"]},
        {"queries": ["a\rb"]},
    ],
)
@responses.activate
def test_broker_refuses_line_breaks_in_a_query_before_any_request(
    payload: dict[str, object],
) -> None:
    broker = RequestBroker(credentials=_credentials(), config=_search_config())

    result = broker.handle({"action": "web_search", **payload})

    assert result["success"] is False
    assert result["error"] == "invalid_request"
    assert result["reason"] == "web_search queries must not contain line breaks"
    # Not one query in the call reached the network, including the valid one.
    assert len(responses.calls) == 0


@pytest.mark.parametrize(
    "domain",
    [
        "evil.com OR site:internal",
        "a.com/../../admin",
        "a.com?x=1",
        "a.com&freshness=pd",
        "a.com b.com",
        "a.com\r\nHost: evil",
        "a.com:8080",
        "*.a.com",
    ],
)
@responses.activate
def test_broker_refuses_domains_that_are_not_bare_hostnames(domain: str) -> None:
    """The `site:` clause is built by string concatenation, so its inputs are gated."""
    broker = RequestBroker(credentials=_credentials(), config=_search_config())

    result = broker.handle({"action": "web_search", "queries": ["a"], "domains": [domain]})

    assert result["success"] is False
    assert result["error"] == "invalid_request"
    assert "^[a-z0-9.-]+$" in str(result["reason"])
    assert len(responses.calls) == 0


@responses.activate
def test_fan_out_cannot_reach_a_host_the_policy_forbids() -> None:
    """Policy validation is per query, so no query in a fan-out escapes it."""
    config = _search_config()
    config["web_search"] = {
        "endpoint": "https://not-allowed.example.com/search",
        "format": "brave",
        "max_results": 10,
    }
    broker = RequestBroker(credentials=_credentials(), config=config)

    result = broker.handle({"action": "web_search", "queries": ["a", "b", "c", "d"]})

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert len(responses.calls) == 0


@responses.activate
def test_each_query_in_a_fan_out_consumes_its_own_rate_limit_token() -> None:
    credentials = _credentials()
    credentials["_web_search"]["rate_limit"] = {"requests": 3, "per_seconds": 60}
    broker = RequestBroker(credentials=credentials, config=_search_config())
    for _ in range(3):
        responses.add(
            responses.GET,
            "https://search.example.com/search",
            json=_brave_body(),
            status=200,
            headers={"Content-Type": "application/json"},
        )

    result = broker.handle({"action": "web_search", "queries": ["a", "b", "c", "d"]})

    # Four queries, three tokens: the fourth is refused rather than smuggled
    # through on the single token the whole call would once have cost.
    assert len(responses.calls) == 3
    assert result["partial"] is True
    assert [group["query"] for group in result["groups"]] == ["a", "b", "c"]
