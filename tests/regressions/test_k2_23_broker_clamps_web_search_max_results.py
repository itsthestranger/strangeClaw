"""Regression test for broker-side `web_search.max_results` clamping (K2.23).

The broker used the operator's `web_search.max_results` only as a default, so a
payload carrying `max_results: 1000000` was honoured as sent. The guest clamps
to the cap, but the guest is not the trust boundary: a modified guest image
could widen the slice of the provider response returned to the model. The
broker now clamps every payload, old `query` and new `queries` alike, to the
configured cap.
"""

from __future__ import annotations

from sandbox.broker import _parse_web_search_payload, _WebSearchRequest


def _request(payload: dict[str, object]) -> _WebSearchRequest:
    parsed = _parse_web_search_payload(payload, 10)
    assert isinstance(parsed, _WebSearchRequest), parsed
    return parsed


def test_max_results_above_cap_is_clamped_for_queries_payload() -> None:
    assert _request({"queries": ["a"], "max_results": 1_000_000}).max_results == 10


def test_max_results_above_cap_is_clamped_for_legacy_query_payload() -> None:
    assert _request({"query": "a", "max_results": 1_000_000}).max_results == 10


def test_max_results_within_cap_is_honoured() -> None:
    assert _request({"queries": ["a"], "max_results": 3}).max_results == 3


def test_max_results_omitted_defaults_to_cap() -> None:
    assert _request({"queries": ["a"]}).max_results == 10


def test_max_results_below_one_is_still_rejected() -> None:
    parsed = _parse_web_search_payload({"queries": ["a"], "max_results": 0}, 10)
    assert isinstance(parsed, dict)
    assert parsed["error"] == "invalid_request"
