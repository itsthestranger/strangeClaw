"""Guards the native tool-calling probe against asking with a different temperature.

Defect (backlog task K2.30): the capability probe hardcoded `temperature: 0.0`
while every real request used the configured `llm.temperature`. Some providers
accept exactly one temperature -- Anthropic's `claude-haiku-5-5` returns HTTP 400
for anything but 1 -- so with `temperature: 1` configured every real request was
valid, yet the probe was rejected, that 400 was read as "no native tool
calling", and the session silently fell back to schema-in-prompt mode for a
model that supports native tool calling.

These tests pin that the probe sends the configured temperature, and that an
endpoint which only accepts that temperature keeps the session in native mode
without a fallback warning. The probe must look like the session's real
requests, or its answer is about a different request.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from agent.llm import _PROBE_USER_MESSAGE
from tests.fake_provider import (
    FakeProviderServer,
    ProviderResponse,
    ProviderState,
    RecordedRequest,
    error_response,
    tool_call_response,
)

ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"tool": {"type": "string"}, "args": {"type": "object"}},
    "required": ["tool", "args"],
    "additionalProperties": False,
}


def _messages() -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": "You are a test agent."},
        {"role": "user", "content": "do the thing"},
    ]


def _only_temperature_one(request: RecordedRequest, state: ProviderState) -> ProviderResponse:
    """Reject any temperature but 1 the way Anthropic's newest models do."""
    del state
    if request.body.get("temperature") != 1:
        return error_response(
            400,
            "`temperature` may only be set to 1 for this model",
            code="invalid_request_error",
        )
    if "tools" in request.body and request.last_message_content("user") == _PROBE_USER_MESSAGE:
        return tool_call_response("submit_tool_call", {"tool": "probe", "args": {}})
    return tool_call_response("shell", {"command": "printf probed"})


@pytest.mark.parametrize("temperature", [1.0, 0.2])
def test_probe_request_carries_the_configured_temperature(
    fake_provider: FakeProviderServer,
    temperature: float,
) -> None:
    fake_provider.script(
        [
            tool_call_response("submit_tool_call", {"tool": "probe", "args": {}}),
            tool_call_response("shell", {"command": "printf probed"}),
        ]
    )
    client = fake_provider.client(native_probe=True, temperature=temperature)

    client.complete(_messages(), ACTION_SCHEMA)

    probe, real_request = fake_provider.requests[0], fake_provider.requests[1]
    assert probe.last_message_content("user") == _PROBE_USER_MESSAGE
    assert probe.body["temperature"] == temperature
    assert probe.body["temperature"] == real_request.body["temperature"]


def test_endpoint_accepting_only_temperature_one_stays_in_native_mode(
    fake_provider: FakeProviderServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_provider.script([_only_temperature_one, _only_temperature_one])
    client = fake_provider.client(
        native_probe=True,
        native_fallback_to_prompt=True,
        structured_output="native",
        temperature=1.0,
    )

    with caplog.at_level(logging.WARNING, logger="agent.llm"):
        response = client.complete(_messages(), ACTION_SCHEMA)

    assert response.action is not None
    assert response.action.tool == "shell"
    assert client._native_tool_choice_resolved == "auto"

    assert len(fake_provider.requests) == 2
    real_request = fake_provider.requests[1]
    assert "tools" in real_request.body
    assert real_request.body["tool_choice"] == "auto"

    messages = [record.getMessage() for record in caplog.records]
    assert not any("falling back to schema-in-prompt" in message for message in messages)
