"""Coverage of ``agent/llm.py`` driven through a real provider round trip.

Every test here runs the whole client stack -- ``LLMClient.complete`` ->
``litellm.completion`` -> the ``openai`` SDK -> ``httpx`` -> a loopback socket
-- against ``tests.fake_provider``. That is the point: an in-process
``LLMRuntime`` substitute would replace the retry, extraction and error-mapping
code these tests exist to cover.
"""

from __future__ import annotations

import json
from typing import Any

import litellm
import pytest

from agent.llm import _PROBE_USER_MESSAGE, ONE_DECISION_RULE, _exception_status_code
from agent.llm_types import LLMContextOverflowError, LLMRuntimeError
from tests.fake_provider import (
    FakeProviderServer,
    ProviderResponse,
    ProviderState,
    RecordedRequest,
    error_response,
    multi_tool_call_response,
    overflow_error,
    server_error,
    text_response,
    tool_call_response,
)

ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"tool": {"type": "string"}, "args": {"type": "object"}},
    "required": ["tool", "args"],
    "additionalProperties": False,
}


def _messages(text: str = "do the thing") -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": "You are a test agent."},
        {"role": "user", "content": text},
    ]


def test_text_response_normalizes_text_and_usage(fake_provider: FakeProviderServer) -> None:
    fake_provider.script(
        [
            text_response(
                "the answer",
                usage={"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
            )
        ]
    )

    response = fake_provider.client().complete(_messages())

    assert response.text == "the answer"
    assert response.action is None
    assert response.action_error is None
    assert response.usage == {
        "prompt_tokens": 12,
        "completion_tokens": 5,
        "total_tokens": 17,
    }
    assert len(fake_provider.requests) == 1
    assert fake_provider.requests[0].path.endswith("/chat/completions")
    assert fake_provider.requests[0].header("authorization") == "Bearer fake-key"


def test_native_tool_call_is_extracted_and_request_carries_tool_choice(
    fake_provider: FakeProviderServer,
) -> None:
    fake_provider.script([tool_call_response("shell", {"command": "printf hello"})])

    response = fake_provider.client().complete(_messages(), ACTION_SCHEMA)

    assert response.action is not None
    assert response.action.tool == "shell"
    assert response.action.args == {"command": "printf hello"}
    assert response.action_error is None

    body = fake_provider.requests[0].body
    assert body["tool_choice"] == "auto"
    tool_names = [entry["function"]["name"] for entry in body["tools"]]
    assert tool_names == ["submit_tool_call"]


def test_prompt_mode_parses_tool_call_from_text_without_sending_tools(
    fake_provider: FakeProviderServer,
) -> None:
    fake_provider.script(
        [text_response(json.dumps({"tool": "web_search", "args": {"query": "llm"}}))]
    )

    client = fake_provider.client(structured_output="prompt")
    response = client.complete(_messages(), ACTION_SCHEMA)

    assert response.action is not None
    assert response.action.tool == "web_search"
    assert response.action.args == {"query": "llm"}

    body = fake_provider.requests[0].body
    assert "tools" not in body
    assert "tool_choice" not in body
    injected = body["messages"][0]["content"]
    assert injected.startswith("Return exactly one structured action")


def test_malformed_tool_arguments_surface_as_action_error(
    fake_provider: FakeProviderServer,
) -> None:
    fake_provider.script([tool_call_response("submit_tool_call", '{"tool": "shell",')])

    response = fake_provider.client().complete(_messages(), ACTION_SCHEMA)

    assert response.action is None
    assert response.action_error is not None
    assert "submit_tool_call" in response.action_error
    assert "could not be read as a JSON object" in response.action_error
    assert ONE_DECISION_RULE in response.action_error


def test_multiple_tool_calls_are_rejected_with_a_counted_reason(
    fake_provider: FakeProviderServer,
) -> None:
    fake_provider.script(
        [
            multi_tool_call_response(
                [
                    ("shell", {"command": "printf one"}),
                    ("shell", {"command": "printf two"}),
                ]
            )
        ]
    )

    response = fake_provider.client().complete(_messages(), ACTION_SCHEMA)

    assert response.action is None
    assert response.action_error is not None
    assert "2 tool calls" in response.action_error
    assert ONE_DECISION_RULE in response.action_error


def test_context_overflow_surfaces_as_context_window_exceeded(
    fake_provider: FakeProviderServer,
) -> None:
    fake_provider.script([overflow_error()])

    with pytest.raises(LLMContextOverflowError) as excinfo:
        fake_provider.client().complete(_messages(), ACTION_SCHEMA)

    # The provider exception is wrapped, not swallowed: it stays reachable as the
    # cause, so the 400 and the provider's own wording remain diagnosable.
    cause = excinfo.value.__cause__
    assert isinstance(cause, litellm.ContextWindowExceededError)
    assert _exception_status_code(cause) == 400
    assert "maximum context length" in str(excinfo.value)


def test_retry_recovers_from_a_transient_server_error(
    fake_provider: FakeProviderServer,
) -> None:
    fake_provider.script([server_error(), text_response("ok")])

    response = fake_provider.client(max_retries=1).complete(_messages())

    assert response.text == "ok"
    assert len(fake_provider.requests) == 2


def test_callable_step_can_assert_on_the_request_and_branch_on_call_count(
    fake_provider: FakeProviderServer,
) -> None:
    def step(request: RecordedRequest, state: ProviderState) -> ProviderResponse:
        assert request.body["model"] == "fake-model"
        state.scratch.setdefault("seen", []).append(request.last_message_content("user"))
        if state.call_count == 1:
            assert request.last_message_content("user") == "first turn"
            return text_response("acknowledged")
        assert request.last_message_content("user") == "second turn"
        return tool_call_response("agent_done", {"reply": "finished"})

    fake_provider.script([step, step])
    client = fake_provider.client()

    first = client.complete(_messages("first turn"))
    second = client.complete(_messages("second turn"), ACTION_SCHEMA)

    assert first.text == "acknowledged"
    assert second.action is not None
    assert second.action.tool == "agent_done"
    assert second.action.args == {"reply": "finished"}
    assert len(fake_provider.requests) == 2


def test_native_probe_resolves_tool_choice_before_the_real_call(
    fake_provider: FakeProviderServer,
) -> None:
    fake_provider.script(
        [
            tool_call_response("submit_tool_call", {"tool": "probe", "args": {}}),
            tool_call_response("shell", {"command": "printf probed"}),
        ]
    )

    client = fake_provider.client(native_probe=True, native_tool_choice="required")
    response = client.complete(_messages(), ACTION_SCHEMA)

    assert client._native_tool_choice_resolved == "required"
    assert response.action is not None
    assert response.action.tool == "shell"

    probe_request, real_request = fake_provider.requests
    assert probe_request.last_message_content("user") == _PROBE_USER_MESSAGE
    assert probe_request.body["tool_choice"] == "required"
    assert real_request.body["tool_choice"] == "required"
    assert real_request.last_message_content("user") == "do the thing"


def test_probe_falls_back_to_prompt_mode_when_the_provider_rejects_tools(
    fake_provider: FakeProviderServer,
) -> None:
    fake_provider.script(
        [
            error_response(400, "tools are not supported by this model"),
            text_response(json.dumps({"tool": "shell", "args": {"command": "printf x"}})),
        ]
    )

    client = fake_provider.client(native_probe=True)
    response = client.complete(_messages(), ACTION_SCHEMA)

    assert client._native_tool_choice_resolved is None
    assert response.action is not None
    assert response.action.tool == "shell"
    assert "tools" not in fake_provider.requests[1].body


def test_exhausted_script_fails_the_call_and_is_recorded_as_a_server_error(
    fake_provider: FakeProviderServer,
) -> None:
    fake_provider.script([])

    with pytest.raises(LLMRuntimeError) as excinfo:
        fake_provider.client().complete(_messages())

    assert not isinstance(excinfo.value, LLMContextOverflowError)
    assert isinstance(excinfo.value.__cause__, litellm.InternalServerError)

    assert fake_provider.errors
    assert "script exhausted" in fake_provider.errors[0]
    # The fixture fails a test that leaves errors behind; here they are the
    # expected outcome, so clear them before teardown looks.
    fake_provider.errors.clear()


def test_server_can_be_used_standalone_as_a_context_manager() -> None:
    with FakeProviderServer([text_response("standalone")]) as server:
        assert server.port > 0
        assert server.api_base.endswith("/v1")
        assert server.client().complete(_messages()).text == "standalone"
        assert server.errors == []
