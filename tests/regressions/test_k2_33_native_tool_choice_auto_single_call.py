"""Guards native tool calling against forcing the call and against parallel batches.

Defect (backlog task K2.33): every configured `native_tool_choice` except
`required` and `forced_function` was turned into `required` for action calls,
so even `native_tool_choice: auto` forced a tool call on every turn, and the
default was `required` anyway. Anthropic's `claude-haiku-5-5` accepts a forced
tool choice but then skips thinking entirely: in a Fire gate run it re-issued
the same tool call after every observation until the iteration cap, where a
replay of the same prompts with `tool_choice: auto` and parallel tool use off
thought and finished correctly every time. Opus 5.5, Sonnet 5.5 and Fable reject
a forced choice outright with HTTP 400, which the probe read as "no native tool
calling" and fell back to schema-in-prompt. Nothing told the provider either
that only one call per turn is accepted, so a model could answer with a
parallel batch that was then rejected after the fact.

These tests pin the honest request: the configured mode reaches the action
call and the default is `auto`; `parallel_tool_calls: false` rides on every
native request whose provider LiteLLM reports as supporting it, and is left out
otherwise; a forced mode that the endpoint rejects with a client error is
retried as `auto`, with a WARNING, before schema-in-prompt is considered; the
probe asks for its tool call outright, so an `auto` endpoint is not misread as
having no tool calling; and a prose reply in `auto` mode is still rejected as
no decision.
"""

from __future__ import annotations

import logging
from typing import Any

import litellm
import pytest
from litellm.llms.anthropic.chat.transformation import AnthropicConfig

from agent.llm import LLMClient, _provider_supports_parallel_tool_calls
from agent.llm_types import LLMRuntimeError
from tests.fake_provider import (
    FakeProviderServer,
    ProviderResponse,
    ProviderState,
    RecordedRequest,
    Step,
    error_response,
    multi_tool_call_response,
    text_response,
    tool_call_response,
)

# The execution surface the agent sends: one tool per decision, control tools
# included. The probe uses its own single `submit_tool_call` tool, which is how
# the scripted endpoints below tell a probe from a real action request.
ACTION_SURFACE: list[dict[str, Any]] = [
    {
        "name": "shell",
        "description": "Run a shell command.",
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
            "additionalProperties": False,
        },
    },
    {
        "name": "agent_done",
        "description": "Finish the task.",
        "parameters": {
            "type": "object",
            "properties": {"reply": {"type": "string"}},
            "required": ["reply"],
            "additionalProperties": False,
        },
    },
]

PROBE_TOOL = "submit_tool_call"

# Wording of the 400 a model that refuses forced tool use sends back.
FORCED_REJECTION = "tool_choice forcing tool use is not supported with this model"


def _messages() -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": "You are a test agent."},
        {"role": "user", "content": "do the thing"},
    ]


def _tool_names(request: RecordedRequest) -> list[str]:
    return [entry["function"]["name"] for entry in request.body.get("tools", [])]


def _is_probe(request: RecordedRequest) -> bool:
    return _tool_names(request) == [PROBE_TOOL]


def _probe_reply() -> ProviderResponse:
    return tool_call_response(PROBE_TOOL, {"tool": "probe", "args": {}})


def _action_reply() -> ProviderResponse:
    return tool_call_response("agent_done", {"reply": "finished"})


def _rejects_forced_tool_choice(request: RecordedRequest, state: ProviderState) -> ProviderResponse:
    """Answer `auto` with a tool call and reject any forced choice, as Opus 5.5 does."""
    del state
    if request.body.get("tool_choice") != "auto":
        return error_response(400, FORCED_REJECTION, code="invalid_request_error")
    return _probe_reply() if _is_probe(request) else _action_reply()


def _calls_only_when_asked(request: RecordedRequest, state: ProviderState) -> ProviderResponse:
    """Behave like an `auto` model: call the probe tool only when told to."""
    del state
    if _is_probe(request):
        asked = PROBE_TOOL in request.last_message_content("user")
        return _probe_reply() if asked else text_response("Probe received.")
    return _action_reply()


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]


def _infos(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]


# -- (a) the configured mode reaches the action request ---------------------


@pytest.mark.parametrize("native_probe", [False, True])
def test_configured_auto_is_sent_as_auto_not_required(
    fake_provider: FakeProviderServer,
    native_probe: bool,
) -> None:
    steps: list[Step] = [_probe_reply(), _action_reply()] if native_probe else [_action_reply()]
    fake_provider.script(steps)
    client = fake_provider.client(native_tool_choice="auto", native_probe=native_probe)

    response = client.complete(_messages(), ACTION_SURFACE)

    assert response.action is not None
    assert response.action.tool == "agent_done"
    for request in fake_provider.requests:
        assert request.body["tool_choice"] == "auto"
    real_request = fake_provider.requests[-1]
    assert _tool_names(real_request) == ["shell", "agent_done"]


@pytest.mark.parametrize("mode", ["required", "forced_function"])
def test_configured_forced_modes_still_pass_through(
    fake_provider: FakeProviderServer,
    mode: str,
) -> None:
    fake_provider.script([_action_reply()])
    client = fake_provider.client(native_tool_choice=mode)

    client.complete(_messages(), ACTION_SURFACE)

    # A list surface has no single function to name, so forced_function asks
    # for "some tool" exactly as required does.
    assert fake_provider.requests[0].body["tool_choice"] == "required"


# -- (b) one call per turn is asked for, not only enforced afterwards -------


@pytest.mark.parametrize("mode", ["auto", "required", "forced_function"])
def test_parallel_tool_calls_is_false_on_the_probe_and_the_action_request(
    fake_provider: FakeProviderServer,
    caplog: pytest.LogCaptureFixture,
    mode: str,
) -> None:
    fake_provider.script([_probe_reply(), _action_reply(), _action_reply()])
    client = fake_provider.client(native_tool_choice=mode, native_probe=True)

    with caplog.at_level(logging.INFO, logger="agent.llm"):
        client.complete(_messages(), ACTION_SURFACE)
        client.complete(_messages(), ACTION_SURFACE)

    probe, first, second = fake_provider.requests
    assert _is_probe(probe)
    for request in (probe, first, second):
        assert request.body["parallel_tool_calls"] is False

    # The capability answer is looked up once per client and announced once.
    announcements = [message for message in _infos(caplog) if "parallel_tool_calls" in message]
    assert len(announcements) == 1
    assert "parallel_tool_calls=false" in announcements[0]


def _lookup_without_parallel(**_: Any) -> list[str]:
    return ["tools", "tool_choice", "max_tokens", "temperature"]


def _lookup_returning_none(**_: Any) -> None:
    return None


def _lookup_raising(**_: Any) -> list[str]:
    raise litellm.BadRequestError(
        message="unknown provider",
        model="fake-model",
        llm_provider="openai",
    )


@pytest.mark.parametrize(
    "lookup",
    [_lookup_without_parallel, _lookup_returning_none, _lookup_raising],
    ids=["not_listed", "none", "raises"],
)
def test_parallel_tool_calls_is_left_out_when_litellm_reports_it_unsupported(
    fake_provider: FakeProviderServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    lookup: Any,
) -> None:
    # Only the copy agent.llm consults is replaced; LiteLLM's own request
    # validation keeps using its real table.
    monkeypatch.setattr("agent.llm.litellm.get_supported_openai_params", lookup)
    fake_provider.script([_probe_reply(), _action_reply()])
    client = fake_provider.client(native_tool_choice="auto", native_probe=True)

    with caplog.at_level(logging.INFO, logger="agent.llm"):
        response = client.complete(_messages(), ACTION_SURFACE)

    assert response.action is not None
    for request in fake_provider.requests:
        assert "parallel_tool_calls" not in request.body
        assert request.body["tool_choice"] == "auto"
    announcements = [message for message in _infos(caplog) if "parallel_tool_calls" in message]
    assert len(announcements) == 1
    assert "not sending parallel_tool_calls" in announcements[0]


def test_a_parallel_batch_is_still_rejected_when_the_flag_cannot_be_sent(
    fake_provider: FakeProviderServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent.llm.litellm.get_supported_openai_params", _lookup_returning_none)
    fake_provider.script(
        [
            multi_tool_call_response(
                [("shell", {"command": "printf one"}), ("shell", {"command": "printf two"})]
            )
        ]
    )

    response = fake_provider.client(native_tool_choice="auto").complete(_messages(), ACTION_SURFACE)

    assert response.action is None
    assert response.action_error == (
        "You emitted 2 tool calls. Emit exactly one structured decision per turn."
    )


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("anthropic/claude-haiku-5-5", True),
        ("openai/gpt-4.1-mini", True),
        ("lm_studio/qwen2.5-coder-7b-instruct", True),
        ("ollama/qwen2.5:7b", False),
        ("not-a-known-model-without-a-provider", False),
    ],
)
def test_capability_lookup_follows_litellm(model: str, expected: bool) -> None:
    assert _provider_supports_parallel_tool_calls(model, {}) is expected


def test_capability_lookup_respects_the_configured_provider_and_api_base() -> None:
    # An unprefixed model is unresolvable on its own, but provider_settings can
    # name the provider the request will go to.
    assert _provider_supports_parallel_tool_calls("qwen2.5:7b", {}) is False
    assert (
        _provider_supports_parallel_tool_calls("qwen2.5:7b", {"custom_llm_provider": "ollama"})
        is False
    )
    assert (
        _provider_supports_parallel_tool_calls(
            "qwen2.5:7b",
            {"custom_llm_provider": "openai", "api_base": "http://127.0.0.1:11434/v1"},
        )
        is True
    )


def test_litellm_sends_anthropic_auto_with_parallel_tool_use_disabled() -> None:
    """The request this fix depends on, as LiteLLM hands it to Anthropic."""
    tools = [
        {
            "type": "function",
            "function": {
                "name": "agent_done",
                "description": "Finish.",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]
    mapped = AnthropicConfig().map_openai_params(
        non_default_params={"tools": tools, "tool_choice": "auto", "parallel_tool_calls": False},
        optional_params={},
        model="claude-haiku-5-5",
        drop_params=False,
    )

    assert mapped["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}


# -- (c) a rejected forced mode steps down to auto before prompt mode -------


@pytest.mark.parametrize(
    ("mode", "rejected_modes"),
    [("required", ["required"]), ("forced_function", ["forced_function", "required"])],
)
def test_forced_mode_rejected_by_the_endpoint_resolves_to_auto(
    fake_provider: FakeProviderServer,
    caplog: pytest.LogCaptureFixture,
    mode: str,
    rejected_modes: list[str],
) -> None:
    probes = len(rejected_modes) + 1
    fake_provider.script([_rejects_forced_tool_choice] * (probes + 1))
    client = fake_provider.client(
        native_tool_choice=mode,
        native_probe=True,
        native_fallback_to_prompt=True,
    )

    with caplog.at_level(logging.INFO, logger="agent.llm"):
        response = client.complete(_messages(), ACTION_SURFACE)

    assert response.action is not None
    assert response.action.tool == "agent_done"
    assert client._native_tool_choice_resolved == "auto"

    assert len(fake_provider.requests) == probes + 1
    assert all(_is_probe(request) for request in fake_provider.requests[:probes])
    assert fake_provider.requests[probes - 1].body["tool_choice"] == "auto"
    real_request = fake_provider.requests[-1]
    assert _tool_names(real_request) == ["shell", "agent_done"]
    assert real_request.body["tool_choice"] == "auto"

    warnings = _warnings(caplog)
    for rejected in rejected_modes:
        assert any(
            f"mode={rejected} ruled out" in message and FORCED_REJECTION in message
            for message in warnings
        ), warnings
    assert any("trying mode=auto" in message for message in warnings)
    assert not any("falling back to schema-in-prompt" in message for message in warnings)
    assert any("native tool-calling probe: mode=auto" in message for message in _infos(caplog))


def test_forced_mode_answered_without_a_call_does_not_step_down_to_auto(
    fake_provider: FakeProviderServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Only a rejection of forcing says auto might work; a call-free reply does not."""
    fake_provider.script(
        [
            text_response("I cannot call tools."),
            text_response('{"tool": "agent_done", "args": {"reply": "finished"}}'),
        ]
    )
    client = fake_provider.client(native_tool_choice="required", native_probe=True)

    with caplog.at_level(logging.WARNING, logger="agent.llm"):
        response = client.complete(_messages(), ACTION_SURFACE)

    assert response.action is not None
    assert client._native_tool_choice_resolved is None
    assert len(fake_provider.requests) == 2
    assert "tools" not in fake_provider.requests[1].body
    assert any("falling back to schema-in-prompt" in message for message in _warnings(caplog))


def test_inconclusive_failure_in_a_forced_mode_does_not_step_down_to_auto(
    fake_provider: FakeProviderServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A 429 says nothing about forcing, so it is retried as is rather than read as a rejection."""
    fake_provider.script(
        [
            error_response(429, "Rate limit exceeded"),
            _probe_reply(),
            _action_reply(),
        ]
    )
    client = fake_provider.client(native_tool_choice="required", native_probe=True)

    with caplog.at_level(logging.WARNING, logger="agent.llm"):
        with pytest.raises(LLMRuntimeError):
            client.complete(_messages(), ACTION_SURFACE)
        assert client._native_probe_ran is False
        assert len(fake_provider.requests) == 1

        response = client.complete(_messages(), ACTION_SURFACE)

    assert response.action is not None
    assert client._native_tool_choice_resolved == "required"
    assert [request.body["tool_choice"] for request in fake_provider.requests] == [
        "required",
        "required",
        "required",
    ]
    assert not any("trying mode=auto" in message for message in _warnings(caplog))


# -- (d) the default is auto --------------------------------------------------


def test_default_native_tool_choice_is_auto(fake_provider: FakeProviderServer) -> None:
    assert LLMClient(model="openai/gpt-4.1-mini", api_key="").native_tool_choice == "auto"
    assert LLMClient.from_config({"model": "openai/gpt-4.1-mini"}).native_tool_choice == "auto"

    fake_provider.script([_action_reply()])
    config = fake_provider.llm_config()
    assert "native_tool_choice" not in config
    client = LLMClient.from_config(config)

    client.complete(_messages(), ACTION_SURFACE)

    assert fake_provider.requests[0].body["tool_choice"] == "auto"


# -- (e) the probe asks for its tool call -----------------------------------


def test_probe_messages_ask_for_a_call_to_the_probe_tool(
    fake_provider: FakeProviderServer,
) -> None:
    fake_provider.script([_calls_only_when_asked, _calls_only_when_asked])
    client = fake_provider.client(native_tool_choice="auto", native_probe=True)

    response = client.complete(_messages(), ACTION_SURFACE)

    probe = fake_provider.requests[0]
    assert _is_probe(probe)
    assert probe.body["tool_choice"] == "auto"
    assert PROBE_TOOL in probe.last_message_content("user")
    assert "call" in probe.last_message_content("user").lower()

    # An auto model that only calls when asked is recognised as tool-capable.
    assert client._native_tool_choice_resolved == "auto"
    assert response.action is not None
    assert "tools" in fake_provider.requests[1].body


# -- prose is still not a decision ------------------------------------------


def test_a_prose_reply_in_auto_mode_is_rejected_as_no_decision(
    fake_provider: FakeProviderServer,
) -> None:
    fake_provider.script([text_response("I have finished reading the file.")])

    response = fake_provider.client(native_tool_choice="auto").complete(_messages(), ACTION_SURFACE)

    assert response.action is None
    assert response.text == "I have finished reading the file."
    assert response.action_error == (
        "You emitted no tool calls. Emit exactly one structured decision per turn."
    )
