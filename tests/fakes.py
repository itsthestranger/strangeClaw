"""In-process fakes shared across the test suite.

These substitute whole collaborators rather than a transport, so they are the
right tool for loop-level tests that do not care how a provider is called. Tests
that exercise ``agent/llm.py`` itself should use ``tests.fake_provider`` instead,
which drives a real ``LLMClient`` over a loopback HTTP server.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from agent.broker_client import HostServiceError
from agent.llm_types import LLMResponse


class ScriptedLLM:
    """Deterministic ``LLMRuntime`` substitute that replays canned responses.

    Every ``complete`` call records ``{"messages", "action_schema"}`` in
    :attr:`calls` and pops the next scripted :class:`LLMResponse`. Running out
    of responses is a test bug, so it raises rather than blocking.

    ``sleep_first`` and ``slow_call_index``/``slow_seconds`` make one call slow,
    which timeout tests use to trip a deadline deterministically.
    """

    def __init__(
        self,
        responses: list[LLMResponse],
        *,
        count_tokens_func: Callable[[list[dict[str, Any]]], int] | None = None,
        sleep_first: float = 0.0,
        slow_call_index: int | None = None,
        slow_seconds: float = 0.0,
    ) -> None:
        self._responses = responses
        self.calls: list[dict[str, Any]] = []
        self._count_tokens_func = count_tokens_func
        if sleep_first:
            slow_call_index = 0
            slow_seconds = sleep_first
        self._slow_call_index = slow_call_index
        self._slow_seconds = slow_seconds

    def complete(
        self,
        messages: list[dict[str, Any]],
        action_schema: dict[str, Any] | list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        """Return the next scripted response, recording the request."""
        if self._slow_call_index is not None and len(self.calls) == self._slow_call_index:
            time.sleep(self._slow_seconds)
        self.calls.append({"messages": messages, "action_schema": action_schema})
        if not self._responses:
            raise AssertionError("ScriptedLLM exhausted responses.")
        return self._responses.pop(0)

    def count_tokens(self, messages: list[dict[str, Any]]) -> int:
        """Return a canned token count, or delegate to ``count_tokens_func``."""
        if self._count_tokens_func is not None:
            return int(self._count_tokens_func(messages))
        del messages
        return 1


class FakeBrokerClient:
    """Broker substitute mapping a service name to a canned reply or failure.

    A mapped ``dict`` is returned as a copy, so a test that mutates the result
    cannot corrupt the next call. A mapped ``Exception`` is raised. Any service
    with no mapping raises ``HostServiceError``, which is what the real client
    does for a service the host does not serve.
    """

    def __init__(self, responses: dict[str, dict[str, Any] | Exception]) -> None:
        self.responses = dict(responses)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, service: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Record the call and return (or raise) the mapped response."""
        self.calls.append((service, payload))
        try:
            response = self.responses[service]
        except KeyError:
            raise HostServiceError(f"no fake response for {service}") from None
        if isinstance(response, Exception):
            raise response
        return dict(response)


def skill_md(name: str, description: str | None = None, body: str | None = None) -> str:
    """Return a minimal valid ``SKILL.md`` document for ``name``."""
    description = description or f"Test skill {name}."
    body = body or f"Use the {name} skill in tests.\n"
    return f"---\nname: {name}\ndescription: {description}\n---\n\n{body}"
