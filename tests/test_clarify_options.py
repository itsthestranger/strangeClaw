"""Tests for structured ``agent_clarify`` options (card K2.7).

Covers the ``options``/``allow_free_text`` extension to the ``agent_clarify``
control tool: the plain-string content shape stays unchanged when no options
are given, the structured dict shape is emitted and passes
``protocol.validate_event``, a ``user_reply`` carrying a label resumes the
loop unchanged, malformed options route through the same
error-observation path as every other control-tool argument error, and the
Fire ``LLMProxyRuntime``/broker path is unaffected.
"""

from __future__ import annotations

import json
import threading
from collections import deque
from pathlib import Path
from typing import Any

import pytest

from agent.agent import Agent
from agent.broker_client import BrokerClient
from agent.llm import LLMClient
from agent.llm_proxy import LLMProxyRuntime
from agent.llm_types import LLMResponse, ToolCall
from agent.protocol import decode_event, encode_event, validate_event
from agent.transport import InProcessTransport
from sandbox.host_services import HostServiceServer
from sandbox.llm_service import LLMService
from tests.fakes import ScriptedLLM


def _skills_root() -> Path:
    return Path(__file__).resolve().parents[1] / "skills"


def _task_event(approval_mode: str = "auto") -> dict[str, Any]:
    return {
        "type": "task",
        "text": "pick an approach",
        "session_id": "sess-1",
        "approval_mode": approval_mode,
    }


def _agent_config() -> dict[str, Any]:
    return {"llm": {"model": "fake/model", "api_key": "fake-key"}}


def _collect_until_done(
    host_transport: InProcessTransport,
    *,
    clarification_reply: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []

    while True:
        event = host_transport.receive(timeout_seconds=2.0)
        assert event is not None, "Timed out waiting for agent event."
        events.append(event)

        if event["type"] == "message" and event["role"] == "clarification" and clarification_reply:
            host_transport.send(clarification_reply)
            clarification_reply = None
            continue
        if event["type"] == "done":
            return events


_TWO_OPTIONS = [
    {"label": "Fast", "description": "Ship quickly"},
    {"label": "Safe", "description": "Take more time"},
]


def test_clarify_without_options_content_is_plain_string() -> None:
    """No ``options`` -> ``content`` stays the plain question string, as today."""
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["ask"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(tool="agent_clarify", args={"question": "Which color?"}),
                usage=None,
            ),
            LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": "done"})),
        ]
    )

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        max_iterations=5,
        llm_runtime=scripted_llm,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events = _collect_until_done(
        host_transport,
        clarification_reply={"type": "user_reply", "text": "blue", "approved": True},
    )
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    clarification_events = [
        event for event in events if event["type"] == "message" and event["role"] == "clarification"
    ]
    assert len(clarification_events) == 1
    event = clarification_events[0]
    validate_event(event)
    assert event["content"] == "Which color?"
    assert events[-1]["type"] == "done"
    assert events[-1]["success"] is True


def test_clarify_with_options_emits_structured_content_validated_by_protocol() -> None:
    """``options`` present -> structured dict content, validated end to end."""
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["ask"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="agent_clarify",
                    args={"question": "Which approach?", "options": _TWO_OPTIONS},
                ),
                usage=None,
            ),
            LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": "done"})),
        ]
    )

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        max_iterations=5,
        llm_runtime=scripted_llm,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events = _collect_until_done(
        host_transport,
        clarification_reply={"type": "user_reply", "text": "Fast", "approved": True},
    )
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    clarification_events = [
        event for event in events if event["type"] == "message" and event["role"] == "clarification"
    ]
    assert len(clarification_events) == 1
    event = clarification_events[0]
    # ``InProcessTransport.send`` already routes through ``encode_event`` ->
    # ``validate_event`` -> ``decode_event``; re-validate explicitly here too so
    # the contract is asserted directly, not just relied upon implicitly.
    validate_event(event)
    assert event["content"] == {
        "question": "Which approach?",
        "options": _TWO_OPTIONS,
        "allow_free_text": True,
    }
    assert events[-1]["type"] == "done"
    assert events[-1]["success"] is True


def test_user_reply_with_label_text_resumes_loop_unchanged() -> None:
    """A ``user_reply`` carrying a label's text resumes the loop with that text."""
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["ask"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="agent_clarify",
                    args={
                        "question": "Which approach?",
                        "options": _TWO_OPTIONS,
                        "allow_free_text": False,
                    },
                ),
                usage=None,
            ),
            LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": "done"})),
        ]
    )

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        max_iterations=5,
        llm_runtime=scripted_llm,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events = _collect_until_done(
        host_transport,
        clarification_reply={"type": "user_reply", "text": "Safe", "approved": True},
    )
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    clarification_events = [
        event for event in events if event["type"] == "message" and event["role"] == "clarification"
    ]
    assert clarification_events[0]["content"]["allow_free_text"] is False

    # The next execution-phase LLM call must see the reply text unchanged in
    # its recent history, as ``user_reply.text`` untouched.
    execution_calls = scripted_llm.calls[1:]
    found = False
    for call in execution_calls:
        payload = json.loads(call["messages"][1]["content"])
        for item in payload.get("recent_history", []):
            if isinstance(item, dict) and item.get("type") == "clarification":
                assert item.get("user_reply") == "Safe"
                found = True
    assert found, "clarification observation with the reply text was not found in history"

    assert events[-1]["type"] == "done"
    assert events[-1]["success"] is True


_LABEL_61_CHARS = "x" * 61


@pytest.mark.parametrize(
    ("bad_options", "error_fragment"),
    [
        ([{"label": "Only one"}], "must have between 2 and 6 items"),
        (
            [{"label": f"Option {i}"} for i in range(7)],
            "must have between 2 and 6 items",
        ),
        (
            [{"label": _LABEL_61_CHARS}, {"label": "Safe"}],
            "must be at most 60 characters",
        ),
    ],
    ids=["too-few", "too-many", "label-too-long"],
)
def test_invalid_clarify_options_emit_error_observation_and_loop_continues(
    bad_options: list[dict[str, str]],
    error_fragment: str,
) -> None:
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["ask"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="agent_clarify",
                    args={"question": "Which approach?", "options": bad_options},
                ),
                usage=None,
            ),
            LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": "recovered"})),
        ]
    )

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        max_iterations=5,
        llm_runtime=scripted_llm,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    clarification_events = [
        event for event in events if event["type"] == "message" and event["role"] == "clarification"
    ]
    assert clarification_events == [], "invalid options must never reach the user"

    error_actions = [
        event
        for event in events
        if event.get("type") == "action"
        and event.get("tool") == "agent_clarify"
        and event.get("result", {}).get("exit_code") == 1
    ]
    assert error_actions
    assert error_fragment in str(error_actions[0]["result"]["stderr"])

    assert events[-1]["type"] == "done"
    assert events[-1]["success"] is True
    assert events[-1]["reply"] == "recovered"


def test_clarify_options_survive_fire_broker_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    """The structured clarify shape is unaffected by the Fire LLM-proxy path.

    Wires the guest exactly as Fire does -- ``LLMProxyRuntime`` over a fire-mode
    ``BrokerClient`` -- for the model side, while the ordinary transport still
    carries the clarification message/user_reply. Every tool-call decision the
    model issues round-trips through the real ``litellm``-shaped completion
    payload and the host LLM service.
    """
    execution_turn = 0

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        nonlocal execution_turn
        if "tools" not in kwargs:
            return {
                "choices": [
                    {"message": {"content": '{"goal":"g","steps":["ask"],"referenced_skills":[]}'}}
                ]
            }
        execution_turn += 1
        if execution_turn == 1:
            arguments = json.dumps({"question": "Which approach?", "options": _TWO_OPTIONS})
            return {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "type": "function",
                                    "function": {
                                        "name": "agent_clarify",
                                        "arguments": arguments,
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
                                    "name": "agent_done",
                                    "arguments": '{"reply":"recovered"}',
                                },
                            }
                        ],
                    }
                }
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    monkeypatch.setattr("agent.llm.litellm.token_counter", lambda **_: 1)

    server = HostServiceServer()
    server.register(
        "llm",
        LLMService(
            {"llm": {**_agent_config()["llm"], "native_probe": False}},
            llm_client=LLMClient.from_config({**_agent_config()["llm"], "native_probe": False}),
        ).handle,
    )
    inbound: deque[dict[str, Any]] = deque()

    def send_fn(event: dict[str, Any]) -> None:
        validate_event(event)
        request = decode_event(encode_event(event))
        response = server.handle_incoming(request)
        validate_event(response)
        inbound.append(decode_event(encode_event(response)))

    def receive_fn(timeout_seconds: float | None) -> dict[str, Any] | None:
        del timeout_seconds
        return inbound.popleft() if inbound else None

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        llm_runtime=LLMProxyRuntime(
            BrokerClient(mode="fire", send_fn=send_fn, receive_fn=receive_fn)
        ),
        max_iterations=5,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events = _collect_until_done(
        host_transport,
        clarification_reply={"type": "user_reply", "text": "Fast", "approved": True},
    )
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    clarification_events = [
        event for event in events if event["type"] == "message" and event["role"] == "clarification"
    ]
    assert len(clarification_events) == 1
    validate_event(clarification_events[0])
    assert clarification_events[0]["content"] == {
        "question": "Which approach?",
        "options": _TWO_OPTIONS,
        "allow_free_text": True,
    }

    assert events[-1]["type"] == "done"
    assert events[-1]["success"] is True
    assert events[-1]["reply"] == "recovered"
