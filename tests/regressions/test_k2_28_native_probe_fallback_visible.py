"""Guards the native tool-calling probe against silent, dishonest fallback.

Defect (backlog task K2.28): the capability probe asked for a handful of tokens
under a ten-second cap and read every 4xx -- including the 408 LiteLLM reports
for a timeout -- as proof that the endpoint has no native tool calling. A slow
reasoning model therefore pushed a session configured `structured_output:
native` into schema-in-prompt mode for the rest of its life, where the model's
reasoning leaked into the content and the strict prose parser rejected every
turn. Nothing was logged, so the operator could not see it happen.

These tests pin the honest behaviour: a timeout or other inconclusive probe
failure never selects prompt mode and is retried on the next request, a real
client rejection and a tool-call-free reply both fall back but say so at
WARNING, the resolved mode is announced at INFO, and the probe is given the
configured timeout and a token budget a reasoning model can finish inside.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import pytest

from agent.llm import _PROBE_MAX_TOKENS, _PROBE_USER_MESSAGE, LLMClient
from agent.llm_types import LLMRuntimeError
from tests.fake_provider import (
    FakeProviderServer,
    ProviderResponse,
    ProviderState,
    RecordedRequest,
    error_response,
    text_response,
    tool_call_response,
)

ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"tool": {"type": "string"}, "args": {"type": "object"}},
    "required": ["tool", "args"],
    "additionalProperties": False,
}

PROMPT_MODE_ACTION = json.dumps({"tool": "shell", "args": {"command": "printf x"}})

# Client deadline for the timeout test, and the delay the fake provider holds a
# probe for. Both are kept small so the test costs about a second.
TIMEOUT_SECONDS = 1.0
SLOW_PROBE_SECONDS = 1.6


def _messages(text: str = "do the thing") -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": "You are a test agent."},
        {"role": "user", "content": text},
    ]


def _slow_step(request: RecordedRequest, state: ProviderState) -> ProviderResponse:
    """Hold the request past the client's deadline, as a reasoning model would."""
    del request, state
    time.sleep(SLOW_PROBE_SECONDS)
    return tool_call_response("submit_tool_call", {"tool": "shell", "args": {}})


def test_probe_timeout_is_inconclusive_and_is_retried_on_the_next_request(
    fake_provider: FakeProviderServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_provider.script(
        [
            _slow_step,
            tool_call_response("submit_tool_call", {"tool": "probe", "args": {}}),
            tool_call_response("shell", {"command": "printf probed"}),
        ]
    )
    client = fake_provider.client(native_probe=True, timeout_seconds=TIMEOUT_SECONDS)

    with caplog.at_level(logging.WARNING, logger="agent.llm"):
        with pytest.raises(LLMRuntimeError):
            client.complete(_messages(), ACTION_SCHEMA)

        # A timed-out probe proves nothing about the endpoint, so no mode is
        # cached and the next request asks again.
        assert client._native_probe_ran is False
        response = client.complete(_messages(), ACTION_SCHEMA)

    assert response.action is not None
    assert response.action.tool == "shell"
    assert client._native_tool_choice_resolved == "auto"

    assert len(fake_provider.requests) == 3
    retried_probe, real_request = fake_provider.requests[1], fake_provider.requests[2]
    assert retried_probe.last_message_content("user") == _PROBE_USER_MESSAGE
    assert real_request.body["tool_choice"] == "auto"

    messages = [record.getMessage() for record in caplog.records]
    assert any("probe inconclusive" in message for message in messages)
    assert any("will retry on the next request" in message for message in messages)
    assert not any("falling back to schema-in-prompt" in message for message in messages)


def test_probe_rate_limit_is_inconclusive_and_does_not_select_prompt_mode(
    fake_provider: FakeProviderServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A 429 is a 4xx, but it says the quota is spent, not that tool calling is missing."""
    fake_provider.script(
        [
            error_response(429, "Rate limit exceeded: free-models-per-day"),
            tool_call_response("submit_tool_call", {"tool": "probe", "args": {}}),
            tool_call_response("shell", {"command": "printf probed"}),
        ]
    )
    client = fake_provider.client(native_probe=True, native_fallback_to_prompt=True)

    with caplog.at_level(logging.WARNING, logger="agent.llm"):
        with pytest.raises(LLMRuntimeError):
            client.complete(_messages(), ACTION_SCHEMA)
        assert client._native_probe_ran is False
        response = client.complete(_messages(), ACTION_SCHEMA)

    assert response.action is not None
    assert response.action.tool == "shell"
    assert client._native_tool_choice_resolved == "auto"
    assert "tools" in fake_provider.requests[2].body

    messages = [record.getMessage() for record in caplog.records]
    assert any("probe inconclusive" in message for message in messages)
    assert not any("falling back to schema-in-prompt" in message for message in messages)


def test_probe_client_error_falls_back_to_prompt_and_logs_the_reason(
    fake_provider: FakeProviderServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_provider.script(
        [
            error_response(404, "No endpoints found that support tool use"),
            text_response(PROMPT_MODE_ACTION),
        ]
    )
    client = fake_provider.client(native_probe=True, native_fallback_to_prompt=True)

    with caplog.at_level(logging.WARNING, logger="agent.llm"):
        response = client.complete(_messages(), ACTION_SCHEMA)

    assert response.action is not None
    assert response.action.tool == "shell"
    assert client._native_tool_choice_resolved is None
    assert "tools" not in fake_provider.requests[1].body

    warnings = [
        record.getMessage() for record in caplog.records if record.levelno == logging.WARNING
    ]
    assert warnings, "the fallback to prompt mode was not logged"
    assert any("falling back to schema-in-prompt" in message for message in warnings)
    assert any("No endpoints found that support tool use" in message for message in warnings)


def test_probe_reply_without_a_tool_call_falls_back_and_names_that_reason(
    fake_provider: FakeProviderServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_provider.script(
        [
            text_response("Sure, I can help with that."),
            text_response(PROMPT_MODE_ACTION),
        ]
    )
    client = fake_provider.client(native_probe=True)

    with caplog.at_level(logging.WARNING, logger="agent.llm"):
        response = client.complete(_messages(), ACTION_SCHEMA)

    assert response.action is not None
    assert client._native_tool_choice_resolved is None

    warnings = [
        record.getMessage() for record in caplog.records if record.levelno == logging.WARNING
    ]
    assert any("no tool call in probe reply" in message for message in warnings)


def test_probe_asks_for_a_reasoning_sized_token_budget_and_logs_the_mode(
    fake_provider: FakeProviderServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_provider.script(
        [
            tool_call_response("submit_tool_call", {"tool": "probe", "args": {}}),
            tool_call_response("shell", {"command": "printf probed"}),
        ]
    )
    client = fake_provider.client(native_probe=True, max_tokens=4096)

    with caplog.at_level(logging.INFO, logger="agent.llm"):
        client.complete(_messages(), ACTION_SCHEMA)

    assert _PROBE_MAX_TOKENS == 256
    assert fake_provider.requests[0].body["max_tokens"] == _PROBE_MAX_TOKENS

    info = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
    assert any("native tool-calling probe: mode=auto" in message for message in info)


def test_probe_token_budget_never_exceeds_the_configured_max_tokens(
    fake_provider: FakeProviderServer,
) -> None:
    fake_provider.script(
        [
            tool_call_response("submit_tool_call", {"tool": "probe", "args": {}}),
            tool_call_response("shell", {"command": "printf probed"}),
        ]
    )
    client = fake_provider.client(native_probe=True, max_tokens=64)

    client.complete(_messages(), ACTION_SCHEMA)

    assert fake_provider.requests[0].body["max_tokens"] == 64


def test_probe_uses_the_configured_timeout_without_a_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "submit_tool_call",
                                    "arguments": '{"tool":"shell","args":{"command":"pwd"}}',
                                },
                            }
                        ],
                    }
                }
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    client = LLMClient(
        model="openrouter/slow-reasoning-model",
        api_key="",
        timeout_seconds=90.0,
        structured_output="native",
        native_tool_choice="required",
        native_probe=True,
    )

    client.complete(messages=_messages(), action_schema=ACTION_SCHEMA)

    probe_kwargs = calls[0]
    assert probe_kwargs["timeout"] == 90.0
    assert probe_kwargs["num_retries"] == 0
    assert probe_kwargs["max_tokens"] == _PROBE_MAX_TOKENS
