"""Regression tests for the `from_cache` flag on `web_fetch` read observations (K1.15).

The K1 release-gate run could not show from the host that paging one document
cost a single broker call: the observation said nothing about where the page
came from, and the broker logs nothing per request. `from_cache` closes that
gap. It must be false on the fetch that reached the broker, true on any read
served from the guest page cache, and false again once the cache has been
cleared (a new task) or the entry evicted, so a journal entry showing
`from_cache: true` is proof that no request left the sandbox for that read.
"""

from __future__ import annotations

import json
from typing import Any

from agent.llm_types import ToolCall
from agent.tools import Tools


class _CountingBroker:
    def __init__(self) -> None:
        self.calls = 0

    def call(self, service: str, payload: dict[str, Any]) -> dict[str, Any]:
        del service
        self.calls += 1
        return {
            "success": True,
            "status_code": 200,
            "headers": {"Content-Type": "text/html"},
            "body": f"<p>{'word ' * 200}{payload.get('url')}</p>",
            "truncated": False,
        }


def _read(tools: Tools, **args: Any) -> dict[str, Any]:
    result = tools.execute(ToolCall(tool="web_fetch", args=args, reason=None))
    assert result.exit_code == 0, result.stderr
    body = result.stdout.split("--- BEGIN DATA ---\n", 1)[1].rsplit("\n--- END DATA ---", 1)[0]
    payload = json.loads(body)
    assert isinstance(payload, dict)
    return payload


def test_paging_reports_from_cache_only_after_the_broker_fetch() -> None:
    broker = _CountingBroker()
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]
    url = "https://example.com/doc"

    first = _read(tools, url=url, max_chars=100)
    assert first["from_cache"] is False
    assert broker.calls == 1

    second = _read(tools, url=url, offset=100, max_chars=100)
    assert second["from_cache"] is True
    assert second["offset"] == 100
    assert broker.calls == 1

    found = _read(tools, url=url, find="word")
    assert found["from_cache"] is True
    assert broker.calls == 1


def test_from_cache_is_false_for_a_different_url_and_after_task_reset() -> None:
    broker = _CountingBroker()
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    _read(tools, url="https://example.com/a", max_chars=50)
    other = _read(tools, url="https://example.com/b", max_chars=50)
    assert other["from_cache"] is False
    assert broker.calls == 2

    tools.reset_task_state()
    again = _read(tools, url="https://example.com/a", max_chars=50)
    assert again["from_cache"] is False
    assert broker.calls == 3
