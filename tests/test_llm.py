"""Tests for LiteLLM client wrapper."""

from __future__ import annotations

import importlib
import json
import re
import sys
from typing import Any

import litellm
import pytest

from agent.llm import LLMClient, classify_provider_error
from agent.llm_types import LLMContextOverflowError, LLMRuntimeError

ACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "tool": {"type": "string"},
        "args": {"type": "object"},
        "reason": {"type": "string"},
    },
    "required": ["tool", "args"],
}

TOOLS_SCHEMA = [
    {
        "name": "shell",
        "description": "Run shell command.",
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
            "additionalProperties": False,
        },
    }
]

EXECUTION_SURFACE_SCHEMA = [
    {
        "name": "shell",
        "description": "Run shell command.",
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
            "additionalProperties": False,
        },
    },
    {
        "name": "agent_done",
        "description": "Finish execution.",
        "parameters": {
            "type": "object",
            "properties": {"reply": {"type": "string"}},
            "required": ["reply"],
            "additionalProperties": False,
        },
    },
    {
        "name": "agent_clarify",
        "description": "Ask user clarification.",
        "parameters": {
            "type": "object",
            "properties": {"question": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "agent_replan",
        "description": "Request a replan.",
        "parameters": {
            "type": "object",
            "properties": {"feedback": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "agent_read_skill_file",
        "description": "Read file from activated skill.",
        "parameters": {
            "type": "object",
            "properties": {
                "skill": {"type": "string"},
                "path": {"type": "string"},
            },
            "required": ["skill", "path"],
            "additionalProperties": False,
        },
    },
]


class _FakeClientError(RuntimeError):
    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


def test_llm_types_import_does_not_import_litellm() -> None:
    sys.modules.pop("agent.llm_types", None)
    sys.modules.pop("litellm", None)

    importlib.import_module("agent.llm_types")

    assert "litellm" not in sys.modules


def test_complete_normalizes_text_and_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "choices": [{"message": {"content": "hello from model"}}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)

    client = LLMClient(
        model="openai/gpt-4.1-mini",
        api_key="sk-test",
        max_tokens=123,
        temperature=0.4,
        timeout_seconds=12.5,
        max_retries=5,
        provider_settings={"api_base": "http://127.0.0.1:1234/v1"},
    )
    result = client.complete(messages=[{"role": "user", "content": "hello"}])

    assert result.text == "hello from model"
    assert result.action is None
    assert result.usage == {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
    assert captured["api_key"] == "sk-test"
    assert captured["model"] == "openai/gpt-4.1-mini"
    assert captured["timeout"] == 12.5
    assert captured["num_retries"] == 5
    assert captured["api_base"] == "http://127.0.0.1:1234/v1"


def test_complete_handles_list_content(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_completion(**_: Any) -> dict[str, Any]:
        return {
            "choices": [
                {
                    "message": {
                        "content": [
                            {"type": "text", "text": "alpha "},
                            {"type": "text", "text": "beta"},
                        ]
                    }
                }
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    client = LLMClient(model="anthropic/claude-sonnet-4", api_key="sk-test")

    result = client.complete(messages=[{"role": "user", "content": "hello"}])

    assert result.text == "alpha beta"
    assert result.usage is None


def test_native_structured_output_parses_tool_call(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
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
                                    "arguments": (
                                        '{"tool":"shell","args":{"command":"pwd"},'
                                        '"reason":"Need cwd"}'
                                    ),
                                },
                            }
                        ],
                    }
                }
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    client = LLMClient(
        model="openai/gpt-4.1-mini",
        api_key="sk-test",
        structured_output="native",
        native_tool_choice="forced_function",
        native_probe=False,
    )

    result = client.complete(
        messages=[{"role": "user", "content": "Use a tool"}],
        action_schema=ACTION_SCHEMA,
    )

    assert result.action is not None
    assert result.action.tool == "shell"
    assert result.action.args == {"command": "pwd"}
    assert result.action.reason == "Need cwd"
    assert "tools" in captured
    assert captured["tool_choice"]["function"]["name"] == "submit_tool_call"


def test_native_structured_output_parses_direct_tool_function_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "shell",
                                    "arguments": '{"command":"pwd"}',
                                },
                            }
                        ],
                    }
                }
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    client = LLMClient(
        model="openai/gpt-4.1-mini",
        api_key="sk-test",
        structured_output="native",
        native_tool_choice="required",
        native_probe=False,
    )

    result = client.complete(
        messages=[{"role": "user", "content": "Use a tool"}],
        action_schema=TOOLS_SCHEMA,
    )

    assert result.action is not None
    assert result.action.tool == "shell"
    assert result.action.args == {"command": "pwd"}
    assert captured["tool_choice"] == "required"
    assert captured["tools"][0]["function"]["name"] == "shell"


def test_native_structured_output_list_schemas_emit_provider_safe_function_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "agent_done",
                                    "arguments": '{"reply":"done"}',
                                },
                            }
                        ],
                    }
                }
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    client = LLMClient(
        model="openai/gpt-4.1-mini",
        api_key="sk-test",
        structured_output="native",
        native_tool_choice="required",
        native_probe=False,
    )

    result = client.complete(
        messages=[{"role": "user", "content": "Finish"}],
        action_schema=EXECUTION_SURFACE_SCHEMA,
    )

    assert result.action is not None
    assert result.action.tool == "agent_done"
    tool_defs = captured.get("tools", [])
    function_names = [
        item.get("function", {}).get("name")
        for item in tool_defs
        if isinstance(item, dict)
    ]
    safe_name_pattern = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
    assert all(
        isinstance(name, str) and safe_name_pattern.fullmatch(name) and "." not in name
        for name in function_names
    )


@pytest.mark.parametrize(
    ("control_tool", "control_args"),
    [
        ("agent_done", {"reply": "done"}),
        ("agent_clarify", {"question": "Which environment?"}),
        ("agent_replan", {"feedback": "Need revised steps"}),
        ("agent_read_skill_file", {"skill": "demo", "path": "references/notes.md"}),
    ],
)
def test_native_control_decisions_require_control_tools_in_schema(
    monkeypatch: pytest.MonkeyPatch,
    control_tool: str,
    control_args: dict[str, Any],
) -> None:
    captured_calls: list[dict[str, Any]] = []

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        captured_calls.append(kwargs)
        tool_defs = kwargs.get("tools", [])
        available_names = [
            item.get("function", {}).get("name")
            for item in tool_defs
            if isinstance(item, dict)
        ]
        if control_tool in available_names:
            return {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "type": "function",
                                    "function": {
                                        "name": control_tool,
                                        "arguments": json.dumps(control_args),
                                    },
                                }
                            ],
                        }
                    }
                ]
            }
        return {"choices": [{"message": {"content": "", "tool_calls": []}}]}

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    client = LLMClient(
        model="openai/gpt-4.1-mini",
        api_key="sk-test",
        structured_output="native",
        native_tool_choice="required",
        native_probe=False,
    )

    result_with_control = client.complete(
        messages=[{"role": "user", "content": "execute one control step"}],
        action_schema=EXECUTION_SURFACE_SCHEMA,
    )
    assert result_with_control.action is not None
    assert result_with_control.action.tool == control_tool
    assert result_with_control.action.args == control_args

    # This guards against regressions where control decisions disappear from the schema.
    result_without_control = client.complete(
        messages=[{"role": "user", "content": "execute one control step"}],
        action_schema=TOOLS_SCHEMA,
    )
    assert result_without_control.action is None


@pytest.mark.parametrize(
    ("control_tool", "control_args"),
    [
        ("agent_done", {"reply": "done"}),
        ("agent_clarify", {"question": "Which environment?"}),
        ("agent_replan", {"feedback": "Need revised steps"}),
        ("agent_read_skill_file", {"skill": "demo", "path": "references/notes.md"}),
    ],
)
def test_prompt_control_decisions_require_control_tools_in_schema(
    monkeypatch: pytest.MonkeyPatch,
    control_tool: str,
    control_args: dict[str, Any],
) -> None:
    captured_calls: list[dict[str, Any]] = []

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        captured_calls.append(kwargs)
        messages = kwargs.get("messages")
        instruction = ""
        if isinstance(messages, list) and messages:
            first_message = messages[0]
            if isinstance(first_message, dict):
                first_content = first_message.get("content")
                if isinstance(first_content, str):
                    instruction = first_content
        if control_tool in instruction:
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"tool": control_tool, "args": control_args},
                                separators=(",", ":"),
                            )
                        }
                    }
                ]
            }
        return {"choices": [{"message": {"content": "no structured action"}}]}

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    client = LLMClient(
        model="ollama/llama3.1",
        api_key="",
        structured_output="prompt",
    )

    result_with_control = client.complete(
        messages=[{"role": "user", "content": "execute one control step"}],
        action_schema=EXECUTION_SURFACE_SCHEMA,
    )
    assert result_with_control.action is not None
    assert result_with_control.action.tool == control_tool
    assert result_with_control.action.args == control_args
    first_instruction = captured_calls[0]["messages"][0]["content"]
    assert control_tool in first_instruction

    # This guards against regressions where control decisions disappear from the schema.
    result_without_control = client.complete(
        messages=[{"role": "user", "content": "execute one control step"}],
        action_schema=TOOLS_SCHEMA,
    )
    assert result_without_control.action is None


def test_native_structured_output_can_use_string_tool_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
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
                                    "arguments": (
                                        '{"tool":"shell",'
                                        '"args":{"command":"pwd"}}'
                                    ),
                                },
                            }
                        ],
                    }
                }
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    client = LLMClient(
        model="openai/gpt-4.1-mini",
        api_key="sk-test",
        structured_output="native",
        native_tool_choice="required",
        native_probe=False,
    )

    result = client.complete(
        messages=[{"role": "user", "content": "Use a tool"}],
        action_schema=ACTION_SCHEMA,
    )

    assert result.action is not None
    assert captured["tool_choice"] == "required"


def test_native_probe_falls_back_from_forced_function_to_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        if len(calls) == 1:
            raise _FakeClientError("bad request", status_code=400)
        if len(calls) == 2:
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
                                        "arguments": (
                                            '{"tool":"shell",'
                                            '"args":{"command":"echo probe"}}'
                                        ),
                                    },
                                }
                            ],
                        }
                    }
                ]
            }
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
                                    "arguments": (
                                        '{"tool":"shell",'
                                        '"args":{"command":"pwd"}}'
                                    ),
                                },
                            }
                        ],
                    }
                }
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    client = LLMClient(
        model="lm_studio/local-model",
        api_key="",
        structured_output="native",
        native_tool_choice="forced_function",
        native_fallback_to_prompt=False,
        native_probe=True,
    )

    result = client.complete(
        messages=[{"role": "user", "content": "Use a tool"}],
        action_schema=ACTION_SCHEMA,
    )

    assert result.action is not None
    assert calls[0]["tool_choice"]["function"]["name"] == "submit_tool_call"
    assert calls[1]["tool_choice"] == "required"
    assert calls[2]["tool_choice"] == "required"


def test_native_probe_can_fallback_to_prompt_when_native_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        if len(calls) <= 2:
            raise _FakeClientError("bad request", status_code=400)
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"tool":"http_request","args":{"method":"GET"},'
                            '"reason":"Need data"}'
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    client = LLMClient(
        model="lm_studio/local-model",
        api_key="",
        structured_output="native",
        native_tool_choice="forced_function",
        native_fallback_to_prompt=True,
        native_probe=True,
    )

    result = client.complete(
        messages=[{"role": "user", "content": "Use a tool"}],
        action_schema=ACTION_SCHEMA,
    )

    assert result.action is not None
    assert result.action.tool == "http_request"
    assert "tool_choice" in calls[0]
    assert "tool_choice" in calls[1]
    assert "tool_choice" not in calls[2]
    assert calls[2]["messages"][0]["role"] == "system"
    instruction = calls[2]["messages"][0]["content"]
    assert "Return exactly one structured action" in instruction
    assert "Do not answer in free-form prose" in instruction
    assert "respond normally" not in instruction


def test_native_probe_falls_back_to_prompt_when_probe_returns_no_native_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        if "tool_choice" in kwargs:
            return {"choices": [{"message": {"content": "", "tool_calls": []}}]}
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"tool":"http_request","args":{"method":"GET"},'
                            '"reason":"Need data"}'
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    client = LLMClient(
        model="local/model",
        api_key="",
        structured_output="native",
        native_tool_choice="required",
        native_fallback_to_prompt=True,
        native_probe=True,
    )

    result = client.complete(
        messages=[{"role": "user", "content": "Use a tool"}],
        action_schema=ACTION_SCHEMA,
    )

    assert result.action is not None
    assert "tool_choice" in calls[0]
    assert "tool_choice" not in calls[1]


def test_prompt_structured_output_parses_tool_call(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"tool":"http_request","args":{"method":"GET"},'
                            '"reason":"Need data"}'
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    client = LLMClient(
        model="ollama/llama3.1",
        api_key="",
        structured_output="prompt",
        provider_settings={"api_base": "http://127.0.0.1:11434"},
    )

    result = client.complete(
        messages=[{"role": "user", "content": "Fetch data"}],
        action_schema=ACTION_SCHEMA,
    )

    assert result.action is not None
    assert result.action.tool == "http_request"
    assert result.action.args == {"method": "GET"}
    assert result.action.reason == "Need data"
    assert captured["messages"][0]["role"] == "system"
    instruction = captured["messages"][0]["content"]
    assert "Return exactly one structured action" in instruction
    assert "Do not answer in free-form prose" in instruction
    assert "respond normally" not in instruction
    assert "tools" not in captured


def test_native_structured_output_enforces_required_tool_choice_when_configured_auto(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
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
        model="openai/gpt-4.1-mini",
        api_key="sk-test",
        structured_output="native",
        native_tool_choice="auto",
        native_probe=False,
    )

    result = client.complete(
        messages=[{"role": "user", "content": "Use a tool"}],
        action_schema=ACTION_SCHEMA,
    )

    assert result.action is not None
    assert captured["tool_choice"] == "required"


def test_prompt_structured_output_rejects_freeform_prose_with_embedded_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_completion(**_: Any) -> dict[str, Any]:
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            'I will do it now.\n{"tool":"shell","args":{"command":"pwd"}}'
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    client = LLMClient(
        model="ollama/llama3.1",
        api_key="",
        structured_output="prompt",
    )

    result = client.complete(
        messages=[{"role": "user", "content": "Fetch data"}],
        action_schema=ACTION_SCHEMA,
    )

    assert result.action is None


def test_native_structured_output_rejects_multiple_tool_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_completion(**_: Any) -> dict[str, Any]:
        return {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "shell",
                                    "arguments": '{"command":"pwd"}',
                                },
                            },
                            {
                                "type": "function",
                                "function": {
                                    "name": "shell",
                                    "arguments": '{"command":"ls"}',
                                },
                            },
                        ],
                    }
                }
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    client = LLMClient(
        model="openai/gpt-4.1-mini",
        api_key="sk-test",
        structured_output="native",
        native_tool_choice="required",
        native_probe=False,
    )

    result = client.complete(
        messages=[{"role": "user", "content": "Use one tool"}],
        action_schema=TOOLS_SCHEMA,
    )

    assert result.action is None
    assert result.action_error == (
        "You emitted 2 tool calls. Emit exactly one structured decision per turn."
    )


def _native_client() -> LLMClient:
    return LLMClient(
        model="openai/gpt-4.1-mini",
        api_key="sk-test",
        structured_output="native",
        native_tool_choice="required",
        native_probe=False,
    )


def _native_action_error(
    monkeypatch: pytest.MonkeyPatch,
    message: dict[str, Any],
) -> str | None:
    monkeypatch.setattr(
        "agent.llm.litellm.completion",
        lambda **_: {"choices": [{"message": message}]},
    )
    result = _native_client().complete(
        messages=[{"role": "user", "content": "Use one tool"}],
        action_schema=TOOLS_SCHEMA,
    )
    assert result.action is None
    return result.action_error


def test_native_three_tool_calls_reason_names_the_count_and_the_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = [
        {
            "type": "function",
            "function": {"name": "shell", "arguments": '{"command":"pwd"}'},
        }
        for _ in range(3)
    ]

    reason = _native_action_error(monkeypatch, {"content": "", "tool_calls": calls})

    assert reason == (
        "You emitted 3 tool calls. Emit exactly one structured decision per turn."
    )


def test_native_zero_tool_calls_reason_is_distinct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reason = _native_action_error(monkeypatch, {"content": "I will think about it."})

    assert reason == (
        "You emitted no tool calls. Emit exactly one structured decision per turn."
    )


def test_native_unparseable_arguments_reason_is_distinct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reason = _native_action_error(
        monkeypatch,
        {
            "content": "",
            "tool_calls": [
                {
                    "type": "function",
                    "function": {"name": "shell", "arguments": '{"command": "pwd"'},
                }
            ],
        },
    )

    assert reason is not None
    assert reason.startswith(
        "Your tool call 'shell' had arguments that could not be read as a JSON "
        "object with a string tool and an object args:"
    )
    assert '{"command": "pwd"' in reason
    assert reason.endswith("Emit exactly one structured decision per turn.")


def test_native_rejection_reasons_are_pairwise_distinct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    one_call = {
        "type": "function",
        "function": {"name": "shell", "arguments": '{"command":"pwd"}'},
    }
    reasons = {
        _native_action_error(
            monkeypatch,
            {"content": "", "tool_calls": [one_call, one_call]},
        ),
        _native_action_error(monkeypatch, {"content": "thinking"}),
        _native_action_error(
            monkeypatch,
            {
                "content": "",
                "tool_calls": [
                    {"type": "function", "function": {"name": "shell", "arguments": "oops"}}
                ],
            },
        ),
    }

    assert len(reasons) == 3


def test_native_rejection_reason_preview_is_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reason = _native_action_error(
        monkeypatch,
        {
            "content": "",
            "tool_calls": [
                {
                    "type": "function",
                    "function": {"name": "shell", "arguments": "x" * 4000},
                }
            ],
        },
    )

    assert reason is not None
    assert len(reason) < 400
    assert "..." in reason


def test_native_successful_decision_carries_no_action_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agent.llm.litellm.completion",
        lambda **_: {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "shell",
                                    "arguments": '{"command":"pwd"}',
                                },
                            }
                        ],
                    }
                }
            ]
        },
    )

    result = _native_client().complete(
        messages=[{"role": "user", "content": "Use one tool"}],
        action_schema=TOOLS_SCHEMA,
    )

    assert result.action is not None
    assert result.action_error is None


def test_prompt_structured_output_reports_distinct_rejection_reasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _prompt_action_error(content: str) -> str | None:
        monkeypatch.setattr(
            "agent.llm.litellm.completion",
            lambda **_: {"choices": [{"message": {"content": content}}]},
        )
        result = LLMClient(
            model="ollama/llama3.1",
            api_key="",
            structured_output="prompt",
        ).complete(
            messages=[{"role": "user", "content": "Fetch data"}],
            action_schema=ACTION_SCHEMA,
        )
        assert result.action is None
        return result.action_error

    empty_reason = _prompt_action_error("   ")
    invalid_json_reason = _prompt_action_error("I will proceed now.")
    wrong_shape_reason = _prompt_action_error('{"skill":"http-request","args":{}}')

    assert empty_reason == (
        "You returned an empty response with no tool call. "
        "Emit exactly one structured decision per turn."
    )
    assert invalid_json_reason is not None
    assert invalid_json_reason.startswith("Your response was not valid JSON:")
    assert wrong_shape_reason is not None
    assert wrong_shape_reason.startswith(
        "Your JSON response was missing a string tool or an object args:"
    )
    assert len({empty_reason, invalid_json_reason, wrong_shape_reason}) == 3


def test_prompt_structured_output_rejects_legacy_skill_action_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Intentional compatibility guard: reject historical skill/action payload shape.
    def fake_completion(**_: Any) -> dict[str, Any]:
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"skill":"http-request","action":"request",'
                            '"args":{"method":"GET"},"reason":"Need data"}'
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    client = LLMClient(
        model="ollama/llama3.1",
        api_key="",
        structured_output="prompt",
    )

    result = client.complete(
        messages=[{"role": "user", "content": "Fetch data"}],
        action_schema=ACTION_SCHEMA,
    )

    assert result.action is None


def test_count_tokens_uses_litellm_token_counter(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_counter(*, model: str, messages: list[dict[str, Any]]) -> int:
        captured["model"] = model
        captured["messages"] = messages
        return 42

    monkeypatch.setattr("agent.llm.litellm.token_counter", fake_counter)
    client = LLMClient(model="openai/gpt-4.1-mini", api_key="sk-test")

    count = client.count_tokens(messages=[{"role": "user", "content": "x"}])

    assert count == 42
    assert captured["model"] == "openai/gpt-4.1-mini"


def test_count_tokens_falls_back_to_heuristic(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_counter(*_: Any, **__: Any) -> int:
        raise RuntimeError("unsupported provider")

    monkeypatch.setattr("agent.llm.litellm.token_counter", fake_counter)
    client = LLMClient(model="local/model", api_key="")

    count = client.count_tokens(messages=[{"role": "user", "content": "abcdefgh"}])

    assert count == 2


def test_from_config_accepts_provider_settings() -> None:
    client = LLMClient.from_config(
        {
            "model": "openrouter/deepseek/deepseek-r1",
            "api_key": "sk-test",
            "max_tokens": 2048,
            "temperature": 0.1,
            "timeout_seconds": 30,
            "max_retries": 4,
            "structured_output": "prompt",
            "native_tool_choice": "auto",
            "native_fallback_to_prompt": False,
            "native_probe": False,
            "provider_settings": {"api_base": "https://openrouter.ai/api/v1"},
        }
    )

    assert client.model == "openrouter/deepseek/deepseek-r1"
    assert client.provider_settings["api_base"] == "https://openrouter.ai/api/v1"
    assert client.structured_output == "prompt"
    assert client.native_tool_choice == "auto"
    assert client.native_fallback_to_prompt is False
    assert client.native_probe is False


def test_from_config_maps_api_base_into_provider_settings() -> None:
    client = LLMClient.from_config(
        {
            "model": "lm_studio/local-model",
            "api_key": "",
            "max_tokens": 1024,
            "temperature": 0.1,
            "api_base": "http://127.0.0.1:11434/v1",
        }
    )

    assert client.provider_settings["api_base"] == "http://127.0.0.1:11434/v1"


def test_from_config_rejects_invalid_api_base() -> None:
    with pytest.raises(ValueError, match=r"llm\.api_base"):
        LLMClient.from_config(
            {
                "model": "lm_studio/local-model",
                "api_key": "",
                "max_tokens": 1024,
                "temperature": 0.1,
                "api_base": "",
            }
        )


def test_provider_settings_reject_reserved_keys() -> None:
    with pytest.raises(ValueError, match="reserved keys"):
        LLMClient(model="x", api_key="y", provider_settings={"model": "override"})


def test_structured_output_mode_must_be_valid() -> None:
    with pytest.raises(ValueError, match="structured_output"):
        LLMClient(model="x", api_key="y", structured_output="invalid")


def test_native_tool_choice_must_be_valid() -> None:
    with pytest.raises(ValueError, match="native_tool_choice"):
        LLMClient(model="x", api_key="y", native_tool_choice="bad-value")


# -- provider error classification (K1.5) ---------------------------------
#
# A context-window rejection is the one provider failure the agent loop can act
# on -- it must compact before retrying -- so `complete` has to name it as its
# own type instead of letting a raw provider exception escape. `classify_provider_error`
# is the pure half of that, testable without issuing a request.


def _overflow_exception(message: str) -> litellm.ContextWindowExceededError:
    return litellm.ContextWindowExceededError(
        message=message,
        model="fake-model",
        llm_provider="openai",
    )


def _bad_request(message: str) -> litellm.BadRequestError:
    return litellm.BadRequestError(
        message=message,
        model="fake-model",
        llm_provider="openai",
    )


def test_classify_provider_error_recognizes_the_litellm_overflow_class() -> None:
    exc = _overflow_exception("anything at all")

    assert classify_provider_error(exc) is LLMContextOverflowError


@pytest.mark.parametrize(
    "message",
    [
        "Error code: 400 - context_length_exceeded",
        "This model's maximum context length is 8192 tokens",
        "Requested tokens exceed the context window for this model",
        "prompt is too long: 210000 tokens > 200000 maximum",
        "Too many tokens in the request",
        "input length and max_tokens exceed context limit",
        "Input exceeds the model's max input tokens",
    ],
)
def test_classify_provider_error_recognizes_overflow_message_patterns(message: str) -> None:
    # Providers disagree on wording and only some set a machine-readable code,
    # so a plain BadRequestError must still be read as an overflow by its text.
    assert classify_provider_error(_bad_request(message)) is LLMContextOverflowError


@pytest.mark.parametrize(
    "message",
    ["MAXIMUM CONTEXT LENGTH is 8192 tokens", "Context_Length_Exceeded"],
)
def test_classify_provider_error_matches_overflow_patterns_case_insensitively(
    message: str,
) -> None:
    assert classify_provider_error(_bad_request(message)) is LLMContextOverflowError


@pytest.mark.parametrize(
    "exc",
    [
        _bad_request("invalid tool_choice value for this model"),
        litellm.InternalServerError(
            message="upstream exploded",
            model="fake-model",
            llm_provider="openai",
        ),
        RuntimeError("This model's maximum context length is 8192 tokens"),
    ],
    ids=["unrelated-bad-request", "server-error", "non-provider-exception"],
)
def test_classify_provider_error_treats_anything_unrecognized_as_non_overflow(
    exc: Exception,
) -> None:
    # Deliberate: a false "overflow" would discard run history to fix a problem
    # compaction cannot fix. Even an overflow-shaped message on an exception that
    # did not come from the provider's error hierarchy stays generic.
    assert classify_provider_error(exc) is LLMRuntimeError


def test_complete_wraps_a_context_window_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_completion(**_: Any) -> dict[str, Any]:
        raise _overflow_exception("This model's maximum context length is 8192 tokens")

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)

    with pytest.raises(LLMContextOverflowError) as excinfo:
        LLMClient(model="openai/fake-model", api_key="k").complete(
            messages=[{"role": "user", "content": "hi"}],
        )

    assert "maximum context length" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, litellm.ContextWindowExceededError)


@pytest.mark.parametrize(
    "raised",
    [
        litellm.APIError(
            status_code=500,
            message="upstream exploded",
            model="fake-model",
            llm_provider="openai",
        ),
        RuntimeError("socket closed"),
    ],
    ids=["provider-api-error", "arbitrary-exception"],
)
def test_complete_wraps_every_other_provider_failure_as_a_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
    raised: Exception,
) -> None:
    def fake_completion(**_: Any) -> dict[str, Any]:
        raise raised

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)

    with pytest.raises(LLMRuntimeError) as excinfo:
        LLMClient(model="openai/fake-model", api_key="k").complete(
            messages=[{"role": "user", "content": "hi"}],
        )

    assert not isinstance(excinfo.value, LLMContextOverflowError)
    assert excinfo.value.__cause__ is raised
