"""Tests for agent core loop."""

from __future__ import annotations

import base64
import json
import os
import re
import shlex
import threading
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import agent.agent as agent_module
from agent.agent import Agent
from agent.broker_client import BrokerClient
from agent.llm import LLMClient
from agent.llm_proxy import LLMProxyRuntime
from agent.llm_types import LLMResponse, LLMRuntimeError, ToolCall
from agent.protocol import decode_event, encode_event, validate_event
from agent.transport import DEFAULT_MAX_FRAME_BYTES, InProcessTransport
from sandbox.host_services import HostServiceServer
from sandbox.llm_service import LLMService
from tests.fakes import ScriptedLLM


def _skills_root() -> Path:
    return Path(__file__).resolve().parents[1] / "skills"


def _build_temp_skill(skills_root: Path, *, name: str = "demo") -> None:
    skill_dir = skills_root / name
    references_dir = skill_dir / "references"
    references_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        (
            "---\n"
            f"name: {name}\n"
            "description: Demo skill for tests\n"
            "---\n\n"
            "Use this skill in tests.\n"
        ),
        encoding="utf-8",
    )
    (references_dir / "notes.md").write_text("skill-reference-content\n", encoding="utf-8")


def _task_event(approval_mode: str = "auto") -> dict[str, Any]:
    return {
        "type": "task",
        "text": "check Python version and write hello world script",
        "session_id": "sess-1",
        "approval_mode": approval_mode,
    }


def _agent_config() -> dict[str, Any]:
    return {"llm": {"model": "fake/model", "api_key": "fake-key"}}


def _collect_until_done(
    host_transport: InProcessTransport,
    *,
    review_replies: list[dict[str, Any]] | None = None,
    clarification_reply: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    replies = review_replies[:] if review_replies else []

    while True:
        event = host_transport.receive(timeout_seconds=2.0)
        assert event is not None, "Timed out waiting for agent event."
        events.append(event)

        if event["type"] == "message" and event["role"] == "plan" and replies:
            host_transport.send(replies.pop(0))
            continue
        if event["type"] == "message" and event["role"] == "clarification" and clarification_reply:
            host_transport.send(clarification_reply)
            clarification_reply = None
            continue
        if event["type"] == "done":
            return events


def test_agent_constructs_llm_client_once_and_reuses_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_configs: list[dict[str, Any]] = []
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["first"]}', action=None, usage=None),
            LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": "one"})),
            LLMResponse(text='{"steps":["second"]}', action=None, usage=None),
            LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": "two"})),
        ]
    )

    def fake_from_config(config: dict[str, Any]) -> ScriptedLLM:
        created_configs.append(dict(config))
        return scripted_llm

    monkeypatch.setattr(agent_module, "_build_default_llm_runtime", fake_from_config)

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        agent_config=_agent_config(),
    )

    worker = threading.Thread(target=agent.run_forever)
    worker.start()
    host_transport.send({**_task_event(), "text": "first"})
    first = _collect_until_done(host_transport)
    host_transport.send({**_task_event(), "text": "second"})
    second = _collect_until_done(host_transport)
    host_transport.send({"type": "stop"})
    worker.join(timeout=2.0)

    assert created_configs == [_agent_config()["llm"]]
    assert first[-1]["reply"] == "one"
    assert second[-1]["reply"] == "two"


def test_agent_uses_supplied_llm_runtime_without_constructing_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        agent_module,
        "_build_default_llm_runtime",
        lambda config: (_ for _ in ()).throw(AssertionError(config)),
    )
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["single"]}', action=None, usage=None),
            LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": "done"})),
        ]
    )

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        agent_config=_agent_config(),
        llm_runtime=scripted_llm,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())
    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)

    assert events[-1]["type"] == "done"
    assert events[-1]["reply"] == "done"


def test_agent_loads_config_file_when_llm_runtime_is_supplied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        agent_module,
        "_build_default_llm_runtime",
        lambda config: (_ for _ in ()).throw(AssertionError(config)),
    )
    skills_root = tmp_path / "skills"
    _build_temp_skill(skills_root, name="runtime-config-skill")
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "llm": {"model": "file/model", "api_key": "file-key"},
                "tools": {
                    "shell": False,
                    "web_search": False,
                    "web_fetch": False,
                    "http_request": False,
                    "file_read": False,
                    "list_dir": False,
                    "file_write": False,
                    "file_edit": False,
                },
                "skills": {
                    "directory": str(skills_root),
                    "max_file_chars": 20000,
                },
                "loop": {"max_iterations": 3},
                "context": {
                    "token_budget": 4000,
                    "summary_threshold": 10,
                },
            }
        ),
        encoding="utf-8",
    )
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["single"]}', action=None),
            LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": "done"})),
        ]
    )

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(tmp_path / "unused-skills"),
        agent_config_path=str(config_path),
        llm_runtime=scripted_llm,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())
    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)

    assert events[-1]["reply"] == "done"
    planning_payload = scripted_llm.calls[0]["messages"][1]["content"]
    assert "runtime-config-skill" in planning_payload
    execution_payload = json.loads(scripted_llm.calls[1]["messages"][1]["content"])
    assert execution_payload["enabled_tools"] == []


def test_agent_completes_multi_step_task_end_to_end(tmp_path: Path) -> None:
    output_dir = tmp_path / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    hello_path = tmp_path / "hello.py"
    quoted_hello = shlex.quote(str(hello_path))
    quoted_output = shlex.quote(str(output_dir / "artifact.txt"))

    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(
                text=(
                    '{"goal":"check Python version and write script",'
                    '"steps":["check version","write file"]}'
                ),
                action=None,
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(tool="shell", args={"command": "python3 --version"}),
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="shell",
                    args={"command": f"printf 'print(\"hello\")\\n' > {quoted_hello}"},
                ),
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="shell",
                    args={"command": f"printf artifact > {quoted_output}"},
                ),
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="agent_done",
                    args={"reply": "Completed successfully."},
                ),
                usage=None,
            ),
        ]
    )

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        max_iterations=10,
        output_dir=str(output_dir),
        llm_runtime=scripted_llm,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    assert events[0]["type"] == "message"
    assert events[0]["role"] == "plan"
    action_events = [event for event in events if event["type"] == "action"]
    assert len(action_events) == 3
    assert action_events[0]["tool"] == "shell"
    assert hello_path.read_text(encoding="utf-8") == 'print("hello")\n'

    done_event = events[-1]
    assert done_event["type"] == "done"
    assert done_event["success"] is True
    assert done_event["reply"] == "Completed successfully."

    files = done_event["files"]
    assert isinstance(files, list)
    artifact_entry = next(item for item in files if item["path"] == "artifact.txt")
    decoded = base64.b64decode(artifact_entry["content_b64"]).decode("utf-8")
    assert decoded == "artifact"


def test_agent_run_forever_processes_sequential_tasks_with_clean_state(
    tmp_path: Path,
) -> None:
    shared_file = tmp_path / "persistent.txt"
    quoted_shared_file = shlex.quote(str(shared_file))
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["write file"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="shell",
                    args={"command": f"printf hello > {quoted_shared_file}"},
                ),
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "first done"}),
                usage=None,
            ),
            LLMResponse(text='{"steps":["read file"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="shell",
                    args={"command": f"cat {quoted_shared_file}"},
                ),
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "second done"}),
                usage=None,
            ),
        ]
    )

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        max_iterations=5,
        llm_runtime=scripted_llm,
    )

    worker = threading.Thread(target=agent.run_forever)
    worker.start()
    host_transport.send({**_task_event(), "text": "write shared file"})
    first_events = _collect_until_done(host_transport)
    assert worker.is_alive()
    assert first_events[-1]["reply"] == "first done"

    host_transport.send({**_task_event(), "text": "read shared file"})
    second_events = _collect_until_done(host_transport)
    host_transport.send({"type": "stop"})
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    second_shell = next(
        event
        for event in second_events
        if event.get("type") == "action" and event["tool"] == "shell"
    )
    assert second_shell["result"]["stdout"] == "hello"
    assert second_events[-1]["reply"] == "second done"

    second_task_first_execution = scripted_llm.calls[4]
    payload = json.loads(second_task_first_execution["messages"][1]["content"])
    assert payload["recent_history"] == []
    assert payload["history_summary"] == ""


def test_agent_run_forever_continues_after_max_iteration_done() -> None:
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["too short"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(tool="shell", args={"command": "printf first"}),
                usage=None,
            ),
            LLMResponse(text='{"steps":["recover"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "recovered"}),
                usage=None,
            ),
        ]
    )

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        max_iterations=1,
        llm_runtime=scripted_llm,
    )

    worker = threading.Thread(target=agent.run_forever)
    worker.start()
    host_transport.send({**_task_event(), "text": "hit max iteration"})
    first_events = _collect_until_done(host_transport)
    assert first_events[-1]["success"] is False
    assert "iteration limit" in first_events[-1]["reply"].lower()
    assert worker.is_alive()

    host_transport.send({**_task_event(), "text": "second task"})
    second_events = _collect_until_done(host_transport)
    host_transport.send({"type": "stop"})
    worker.join(timeout=2.0)

    assert not worker.is_alive()
    assert second_events[-1]["success"] is True
    assert second_events[-1]["reply"] == "recovered"


def test_agent_run_forever_stop_during_idle_exits() -> None:
    scripted_llm = ScriptedLLM(responses=[])
    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        llm_runtime=scripted_llm,
    )

    worker = threading.Thread(target=agent.run_forever)
    worker.start()
    host_transport.send({"type": "stop"})
    worker.join(timeout=2.0)

    assert not worker.is_alive()


def test_agent_plan_rejection_replans_in_review_mode() -> None:
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["old plan"]}', action=None, usage=None),
            LLMResponse(text='{"steps":["updated plan"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="agent_done",
                    args={"reply": "Done after replan."},
                ),
                usage=None,
            ),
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
    host_transport.send(_task_event(approval_mode="review"))

    events = _collect_until_done(
        host_transport,
        review_replies=[
            {"type": "user_reply", "text": "Please update the plan.", "approved": False},
            {"type": "user_reply", "text": "Approved.", "approved": True},
        ],
    )
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    plan_events = [
        event for event in events if event["type"] == "message" and event["role"] == "plan"
    ]
    assert len(plan_events) == 2
    done_event = events[-1]
    assert done_event["type"] == "done"
    assert done_event["reply"] == "Done after replan."


def test_agent_emits_clarification_when_max_iterations_reached() -> None:
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["single"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(tool="shell", args={"command": "printf one-step"}),
                usage=None,
            ),
        ]
    )

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        max_iterations=1,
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
    assert clarification_events
    done_event = events[-1]
    assert done_event["type"] == "done"
    assert done_event["success"] is False
    assert "iteration limit" in done_event["reply"].lower()


def test_build_execution_prompt_drops_oldest_history_when_over_budget() -> None:
    def count_tokens(messages: list[dict[str, Any]]) -> int:
        payload = json.loads(messages[1]["content"])
        recent_count = len(payload["recent_history"])
        summary_len = len(payload["history_summary"])
        return 100 + (recent_count * 100) + summary_len

    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": "ok"})),
        ],
        count_tokens_func=count_tokens,
    )
    host_transport, agent_transport = InProcessTransport.pair()
    del host_transport
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        token_budget=220,
        summary_threshold=50,
        llm_runtime=scripted_llm,
    )
    agent._llm = scripted_llm

    history = [
        {"type": "action", "idx": 1},
        {"type": "action", "idx": 2},
        {"type": "action", "idx": 3},
    ]
    messages = agent.build_execution_prompt(
        goal="g",
        plan={"steps": []},
        history=history,
        activated_skills={},
    )
    assert "Configured integrations: none" in messages[0]["content"]
    payload = json.loads(messages[1]["content"])
    assert payload["recent_history"] == [{"type": "action", "idx": 3}]
    assert payload["enabled_tools"] == [
        "file_edit",
        "file_read",
        "file_write",
        "http_request",
        "list_dir",
        "shell",
        "web_fetch",
        "web_search",
    ]
    # The payload names the tools; the definitions go to the provider with the call.
    assert "tool_schemas" not in payload
    agent._execution_decision(goal="g", plan={"steps": []}, history=history, activated_skills={})
    action_schema = scripted_llm.calls[-1]["action_schema"]
    assert isinstance(action_schema, list)
    tool_names = [entry.get("name") for entry in action_schema if isinstance(entry, dict)]
    safe_name_pattern = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
    assert "agent_done" in tool_names
    assert "agent_clarify" in tool_names
    assert "agent_replan" in tool_names
    assert "agent_read_skill_file" in tool_names
    assert all(isinstance(name, str) and safe_name_pattern.fullmatch(name) for name in tool_names)
    assert payload["activated_skills"] == {}
    assert payload["output_instruction"] == "Place any files for the user in /output/."


def test_agent_loads_integrations_via_broker_when_task_starts() -> None:
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["single"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "done"}),
                usage=None,
            ),
        ]
    )
    calls: list[dict[str, Any]] = []

    def _broker_handler(payload: dict[str, Any]) -> dict[str, Any]:
        calls.append(dict(payload))
        return {"integrations": ["github", "notion"]}

    server = HostServiceServer()
    server.register("broker", _broker_handler)
    broker = BrokerClient(server)
    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        llm_runtime=scripted_llm,
        broker=broker,
    )

    assert calls == []
    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())
    _collect_until_done(host_transport)
    worker.join(timeout=2.0)

    assert calls == [{"action": "list_integrations"}]
    assert agent._integrations == ["github", "notion"]


def test_execution_prompt_includes_configured_integrations() -> None:
    scripted_llm = ScriptedLLM(responses=[])
    server = HostServiceServer()
    server.register("broker", lambda payload: {"integrations": ["notion"]})
    broker = BrokerClient(server)
    host_transport, agent_transport = InProcessTransport.pair()
    del host_transport
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        llm_runtime=scripted_llm,
        broker=broker,
    )
    agent._llm = scripted_llm
    agent._integrations = agent._load_integrations()

    messages = agent.build_execution_prompt(
        goal="g",
        plan={"steps": []},
        history=[],
        activated_skills={},
    )

    assert "Configured integrations: notion" in messages[0]["content"]


def test_llm_runtime_error_becomes_decision_error_and_execution_recovers() -> None:
    api_key = "sk-agent-runtime-secret"

    class FailsOnceLLM:
        def __init__(self) -> None:
            self.calls = 0

        def complete(
            self,
            messages: list[dict[str, Any]],
            action_schema: dict[str, Any] | list[dict[str, Any]] | None = None,
        ) -> LLMResponse:
            del messages
            self.calls += 1
            if action_schema is None:
                return LLMResponse(text='{"steps":["single"]}', action=None)
            if self.calls == 2:
                raise LLMRuntimeError("transient llm service failure [REDACTED]")
            return LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "recovered"}),
            )

        def count_tokens(self, messages: list[dict[str, Any]]) -> int:
            del messages
            return 1

    llm = FailsOnceLLM()
    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        llm_runtime=llm,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())
    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)

    error_events = [
        event
        for event in events
        if event.get("type") == "action" and event.get("tool") == "agent_decision_error"
    ]
    assert error_events
    assert error_events[0]["args"] == {"category": "llm_runtime_error"}
    assert "transient llm service failure" in error_events[0]["result"]["stderr"]
    assert api_key not in error_events[0]["result"]["stderr"]
    assert events[-1]["type"] == "done"
    assert events[-1]["reply"] == "recovered"
    assert api_key not in json.dumps(events[-1]["state"])
    assert llm.calls == 3


def test_planning_llm_runtime_error_becomes_observation_and_recovers() -> None:
    class PlanningFailsOnceLLM:
        def __init__(self) -> None:
            self.calls = 0

        def complete(
            self,
            messages: list[dict[str, Any]],
            action_schema: dict[str, Any] | list[dict[str, Any]] | None = None,
        ) -> LLMResponse:
            del messages
            self.calls += 1
            if action_schema is None:
                if self.calls == 1:
                    raise LLMRuntimeError("planning proxy timeout sk-redacted")
                return LLMResponse(
                    text='{"goal":"g","steps":["single"],"referenced_skills":[]}',
                    action=None,
                )
            return LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "recovered"}),
            )

        def count_tokens(self, messages: list[dict[str, Any]]) -> int:
            del messages
            return 1

    llm = PlanningFailsOnceLLM()
    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        llm_runtime=llm,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())
    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)

    error_events = [
        event
        for event in events
        if event.get("type") == "action" and event.get("tool") == "agent_decision_error"
    ]
    assert error_events
    assert error_events[0]["args"] == {"category": "llm_runtime_error"}
    assert "planning proxy timeout" in error_events[0]["result"]["stderr"]
    assert events[-1]["type"] == "done"
    assert events[-1]["reply"] == "recovered"
    assert llm.calls == 3
    assert any(
        item.get("tool") == "agent_decision_error" for item in events[-1]["state"]["history"]
    )


def test_count_token_runtime_error_uses_conservative_budget_estimate() -> None:
    class CountFailingLLM(ScriptedLLM):
        def count_tokens(self, messages: list[dict[str, Any]]) -> int:
            del messages
            raise LLMRuntimeError("count failed")

    llm = CountFailingLLM(responses=[])
    host_transport, agent_transport = InProcessTransport.pair()
    del host_transport
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        llm_runtime=llm,
        token_budget=1_000_000,
    )

    messages = agent.build_execution_prompt(
        goal="g",
        plan={"steps": []},
        history=[],
        activated_skills={},
    )

    assert messages


def test_agent_done_reports_error_when_output_limit_exceeded(tmp_path: Path) -> None:
    output_dir = tmp_path / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "too-big.txt").write_bytes(b"0123456789abcdef")

    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["single"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "done"}),
                usage=None,
            ),
        ]
    )

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        output_dir=str(output_dir),
        max_output_total_bytes=8,
        llm_runtime=scripted_llm,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    done_event = events[-1]
    assert done_event["type"] == "done"
    assert done_event["success"] is False
    assert "Output export error" in done_event["reply"]
    assert "exceeds output limit" in done_event["reply"]
    assert done_event["files"] == []


def test_recent_history_triggers_summary_and_done_state_persists_it() -> None:
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["s1","s2"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(tool="shell", args={"command": "printf step1"}),
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(tool="shell", args={"command": "printf step2"}),
                usage=None,
            ),
            LLMResponse(text="summarized previous observations", action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="agent_done",
                    args={"reply": "done with summary"},
                ),
                usage=None,
            ),
        ]
    )

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        max_iterations=5,
        summary_threshold=1,
        llm_runtime=scripted_llm,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    done_event = events[-1]
    assert done_event["type"] == "done"
    assert done_event["state"]["summary"] == "summarized previous observations"


def test_agent_handles_invalid_decision_output_without_crashing() -> None:
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["attempt"]}', action=None, usage=None),
            LLMResponse(text="not json", action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "recovered"}),
                usage=None,
            ),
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

    error_actions = [
        event
        for event in events
        if event["type"] == "action" and event["tool"] == "agent_decision_error"
    ]
    assert error_actions
    assert error_actions[0]["result"]["exit_code"] == 1
    assert "Decision parse error" in error_actions[0]["result"]["stderr"]
    assert events[-1]["type"] == "done"
    assert events[-1]["success"] is True
    assert events[-1]["reply"] == "recovered"


@pytest.mark.parametrize(
    ("bad_tool", "bad_args", "error_fragment"),
    [
        ("agent_done", {}, "requires args.reply"),
        ("agent_clarify", {"question": 123}, "args.question must be a string"),
        ("agent_replan", {"feedback": 123}, "args.feedback must be a string"),
        ("agent_read_skill_file", {"skill": "shell"}, "requires args.skill and args.path"),
    ],
)
def test_agent_malformed_control_call_emits_action_error_and_recovers(
    bad_tool: str,
    bad_args: dict[str, Any],
    error_fragment: str,
) -> None:
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["attempt malformed control"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(tool=bad_tool, args=bad_args),
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "recovered"}),
                usage=None,
            ),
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

    error_actions = [
        event
        for event in events
        if event.get("type") == "action"
        and event.get("tool") == bad_tool
        and event.get("result", {}).get("exit_code") == 1
    ]
    assert error_actions
    assert error_fragment in str(error_actions[0]["result"]["stderr"])
    assert events[-1]["type"] == "done"
    assert events[-1]["success"] is True
    assert events[-1]["reply"] == "recovered"

    # The malformed-control action error must be observed for model self-correction.
    third_call_payload = json.loads(scripted_llm.calls[2]["messages"][1]["content"])
    recent_history = third_call_payload["recent_history"]
    assert any(
        isinstance(item, dict)
        and item.get("type") == "action"
        and item.get("tool") == bad_tool
        and item.get("result", {}).get("exit_code") == 1
        for item in recent_history
    )


def test_agent_uses_agent_config_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm_from_file = {"model": "file/model", "api_key": "file-key"}
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"llm": llm_from_file}), encoding="utf-8")

    captured: dict[str, Any] = {}
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["single"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "done"}),
                usage=None,
            ),
        ]
    )

    def fake_from_config(config: dict[str, Any]) -> ScriptedLLM:
        captured["config"] = config
        return scripted_llm

    host_transport, agent_transport = InProcessTransport.pair()
    monkeypatch.setattr(agent_module, "_build_default_llm_runtime", fake_from_config)
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        agent_config_path=str(config_path),
    )

    worker = threading.Thread(target=agent.run)
    worker.start()

    host_transport.send(_task_event())

    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    assert captured["config"] == llm_from_file
    assert events[-1]["type"] == "done"
    assert events[-1]["success"] is True
    event_dump = json.dumps(events, ensure_ascii=True)
    assert "file-key" not in event_dump
    assert "/run/strangeclaw/config.json" not in event_dump


def test_agent_stage3_read_skill_file_control_action() -> None:
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(
                text='{"goal":"g","steps":["read"],"referenced_skills":[]}',
                action=None,
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="agent_read_skill_file",
                    args={"skill": "shell", "path": "SKILL.md"},
                ),
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "done"}),
                usage=None,
            ),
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

    read_events = [
        event
        for event in events
        if event.get("type") == "action" and event.get("tool") == "agent_read_skill_file"
    ]
    assert read_events
    assert read_events[0]["result"]["exit_code"] == 1
    assert "not activated" in read_events[0]["result"]["stderr"].lower()


def test_agent_stage3_read_skill_file_allows_activated_skill(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")

    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(
                text='{"goal":"g","steps":["read"],"referenced_skills":["demo"]}',
                action=None,
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="agent_read_skill_file",
                    args={"skill": "demo", "path": "references/notes.md"},
                ),
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "done"}),
                usage=None,
            ),
        ]
    )

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(skills_root),
        max_iterations=5,
        llm_runtime=scripted_llm,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    read_events = [
        event
        for event in events
        if event.get("type") == "action" and event.get("tool") == "agent_read_skill_file"
    ]
    assert read_events
    assert read_events[0]["result"]["exit_code"] == 0
    assert "skill-reference-content" in read_events[0]["result"]["stdout"]
    assert read_events[0]["result"]["offset"] == 0
    assert read_events[0]["result"]["chars_returned"] == len(read_events[0]["result"]["stdout"])
    assert read_events[0]["result"]["total_chars"] == read_events[0]["result"]["chars_returned"]
    assert read_events[0]["result"]["has_more"] is False


def test_agent_replans_when_plan_references_unknown_skill() -> None:
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(
                text='{"goal":"g","steps":["bad"],"referenced_skills":["missing-skill"]}',
                action=None,
                usage=None,
            ),
            LLMResponse(
                text='{"goal":"g","steps":["good"],"referenced_skills":[]}',
                action=None,
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "ok"}),
                usage=None,
            ),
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

    plan_events = [
        event for event in events if event.get("type") == "message" and event.get("role") == "plan"
    ]
    assert len(plan_events) == 2
    status_events = [
        event
        for event in events
        if event.get("type") == "message" and event.get("role") == "status"
    ]
    assert any("Unknown referenced skill" in str(event.get("content")) for event in status_events)


def test_agent_native_read_skill_file_success_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")

    calls: list[dict[str, Any]] = []

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        if "tools" not in kwargs:
            return {
                "choices": [
                    {
                        "message": {
                            "content": '{"goal":"g","steps":["read"],"referenced_skills":["demo"]}'
                        }
                    }
                ]
            }
        tool_defs = kwargs.get("tools", [])
        tool_names = {
            item.get("function", {}).get("name") for item in tool_defs if isinstance(item, dict)
        }
        if "agent_done" not in tool_names or "agent_read_skill_file" not in tool_names:
            return {"choices": [{"message": {"content": "", "tool_calls": []}}]}
        if len([call for call in calls if "tools" in call]) == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "type": "function",
                                    "function": {
                                        "name": "agent_read_skill_file",
                                        "arguments": (
                                            '{"skill":"demo","path":"references/notes.md"}'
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
    monkeypatch.setattr("agent.llm.litellm.token_counter", lambda **_: 1)

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(skills_root),
        llm_runtime=LLMClient.from_config(
            {
                **_agent_config()["llm"],
                "structured_output": "native",
                "native_probe": False,
                "native_tool_choice": "required",
            }
        ),
        max_iterations=5,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    read_actions = [
        event
        for event in events
        if event.get("type") == "action" and event.get("tool") == "agent_read_skill_file"
    ]
    assert read_actions
    assert read_actions[0]["result"]["exit_code"] == 0
    assert "skill-reference-content" in read_actions[0]["result"]["stdout"]


@pytest.mark.parametrize(
    ("plan_payload", "control_arguments", "expected_error_fragment"),
    [
        (
            '{"goal":"g","steps":["read"],"referenced_skills":["demo"]}',
            '{"skill":"demo"}',
            "requires args.skill and args.path",
        ),
        (
            '{"goal":"g","steps":["read"],"referenced_skills":[]}',
            '{"skill":"demo","path":"references/notes.md"}',
            "not activated",
        ),
    ],
)
def test_agent_native_read_skill_file_failure_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    plan_payload: str,
    control_arguments: str,
    expected_error_fragment: str,
) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")

    calls: list[dict[str, Any]] = []

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        if "tools" not in kwargs:
            return {"choices": [{"message": {"content": plan_payload}}]}
        if len([call for call in calls if "tools" in call]) == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "type": "function",
                                    "function": {
                                        "name": "agent_read_skill_file",
                                        "arguments": control_arguments,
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
                                    "arguments": '{"reply":"done"}',
                                },
                            }
                        ],
                    }
                }
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    monkeypatch.setattr("agent.llm.litellm.token_counter", lambda **_: 1)

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(skills_root),
        llm_runtime=LLMClient.from_config(
            {
                **_agent_config()["llm"],
                "structured_output": "native",
                "native_probe": False,
                "native_tool_choice": "required",
            }
        ),
        max_iterations=5,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    read_actions = [
        event
        for event in events
        if event.get("type") == "action" and event.get("tool") == "agent_read_skill_file"
    ]
    assert read_actions
    assert read_actions[0]["result"]["exit_code"] == 1
    assert expected_error_fragment in str(read_actions[0]["result"]["stderr"])
    assert events[-1]["type"] == "done"
    assert events[-1]["success"] is True


def test_agent_prompt_read_skill_file_success_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")

    execution_turn = 0

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        nonlocal execution_turn
        messages = kwargs.get("messages")
        first_content = ""
        if isinstance(messages, list) and messages and isinstance(messages[0], dict):
            content = messages[0].get("content")
            if isinstance(content, str):
                first_content = content
        if first_content.startswith("Return exactly one structured action"):
            execution_turn += 1
            if execution_turn == 1:
                return {
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    '{"tool":"agent_read_skill_file","args":{"skill":"demo",'
                                    '"path":"references/notes.md"}}'
                                )
                            }
                        }
                    ]
                }
            return {
                "choices": [
                    {"message": {"content": '{"tool":"agent_done","args":{"reply":"done"}}'}}
                ]
            }

        return {
            "choices": [
                {
                    "message": {
                        "content": '{"goal":"g","steps":["read"],"referenced_skills":["demo"]}'
                    }
                }
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    monkeypatch.setattr("agent.llm.litellm.token_counter", lambda **_: 1)

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(skills_root),
        llm_runtime=LLMClient.from_config(
            {
                **_agent_config()["llm"],
                "structured_output": "prompt",
            }
        ),
        max_iterations=5,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    read_actions = [
        event
        for event in events
        if event.get("type") == "action" and event.get("tool") == "agent_read_skill_file"
    ]
    assert read_actions
    assert read_actions[0]["result"]["exit_code"] == 0
    assert "skill-reference-content" in read_actions[0]["result"]["stdout"]


@pytest.mark.parametrize(
    ("plan_payload", "control_payload", "expected_error_fragment"),
    [
        (
            '{"goal":"g","steps":["read"],"referenced_skills":["demo"]}',
            '{"tool":"agent_read_skill_file","args":{"skill":"demo"}}',
            "requires args.skill and args.path",
        ),
        (
            '{"goal":"g","steps":["read"],"referenced_skills":[]}',
            (
                '{"tool":"agent_read_skill_file","args":{"skill":"demo",'
                '"path":"references/notes.md"}}'
            ),
            "not activated",
        ),
    ],
)
def test_agent_prompt_read_skill_file_failure_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    plan_payload: str,
    control_payload: str,
    expected_error_fragment: str,
) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")

    execution_turn = 0

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        nonlocal execution_turn
        messages = kwargs.get("messages")
        first_content = ""
        if isinstance(messages, list) and messages and isinstance(messages[0], dict):
            content = messages[0].get("content")
            if isinstance(content, str):
                first_content = content
        if first_content.startswith("Return exactly one structured action"):
            execution_turn += 1
            if execution_turn == 1:
                return {"choices": [{"message": {"content": control_payload}}]}
            return {
                "choices": [
                    {"message": {"content": '{"tool":"agent_done","args":{"reply":"done"}}'}}
                ]
            }
        return {"choices": [{"message": {"content": plan_payload}}]}

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    monkeypatch.setattr("agent.llm.litellm.token_counter", lambda **_: 1)

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(skills_root),
        llm_runtime=LLMClient.from_config(
            {
                **_agent_config()["llm"],
                "structured_output": "prompt",
            }
        ),
        max_iterations=5,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    read_actions = [
        event
        for event in events
        if event.get("type") == "action" and event.get("tool") == "agent_read_skill_file"
    ]
    assert read_actions
    assert read_actions[0]["result"]["exit_code"] == 1
    assert expected_error_fragment in str(read_actions[0]["result"]["stderr"])
    assert events[-1]["type"] == "done"
    assert events[-1]["success"] is True


def test_agent_prompt_recovers_after_decision_error(monkeypatch: pytest.MonkeyPatch) -> None:
    execution_turn = 0
    execution_payloads: list[dict[str, Any]] = []

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        nonlocal execution_turn
        messages = kwargs.get("messages")
        first_content = ""
        if isinstance(messages, list) and messages and isinstance(messages[0], dict):
            content = messages[0].get("content")
            if isinstance(content, str):
                first_content = content
        if first_content.startswith("Return exactly one structured action"):
            execution_turn += 1
            if isinstance(messages, list) and messages and isinstance(messages[-1], dict):
                user_payload = messages[-1].get("content")
                if isinstance(user_payload, str):
                    execution_payloads.append(json.loads(user_payload))
            if execution_turn == 1:
                return {"choices": [{"message": {"content": "I will proceed now."}}]}
            return {
                "choices": [
                    {"message": {"content": '{"tool":"agent_done","args":{"reply":"recovered"}}'}}
                ]
            }
        return {
            "choices": [
                {"message": {"content": '{"goal":"g","steps":["attempt"],"referenced_skills":[]}'}}
            ]
        }

    monkeypatch.setattr("agent.llm.litellm.completion", fake_completion)
    monkeypatch.setattr("agent.llm.litellm.token_counter", lambda **_: 1)

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        llm_runtime=LLMClient.from_config(
            {
                **_agent_config()["llm"],
                "structured_output": "prompt",
            }
        ),
        max_iterations=5,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    error_actions = [
        event
        for event in events
        if event.get("type") == "action" and event.get("tool") == "agent_decision_error"
    ]
    assert error_actions
    assert error_actions[0]["result"]["exit_code"] == 1
    assert "Decision parse error" in str(error_actions[0]["result"]["stderr"])
    assert events[-1]["type"] == "done"
    assert events[-1]["success"] is True
    assert events[-1]["reply"] == "recovered"

    assert len(execution_payloads) == 2
    second_turn_history = execution_payloads[1]["recent_history"]
    assert any(
        isinstance(item, dict)
        and item.get("type") == "action"
        and item.get("tool") == "agent_decision_error"
        and item.get("result", {}).get("exit_code") == 1
        for item in second_turn_history
    )


def test_agent_main_requires_vsock_port() -> None:
    with pytest.raises(ValueError, match="--vsock-port"):
        agent_module.main([])


def test_agent_main_vsock_entrypoint_wires_transport_and_agent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, Any] = {}
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "host_services": {
                    "llm_timeout_seconds": 123,
                    "max_frame_bytes": 16 * 1024 * 1024,
                },
            }
        ),
        encoding="utf-8",
    )

    class FakeVsockTransport:
        def __init__(self, *, guest_port: int, max_frame_bytes: int) -> None:
            captured["guest_port"] = guest_port
            captured["max_frame_bytes"] = max_frame_bytes
            captured["closed"] = False

        def close(self) -> None:
            captured["closed"] = True

        def send(self, event: dict[str, Any]) -> None:
            del event

        def receive(self, timeout_seconds: float | None = None) -> dict[str, Any] | None:
            del timeout_seconds
            return None

    class FakeAgent:
        def __init__(self, **kwargs: Any) -> None:
            captured["agent_kwargs"] = kwargs

        def run_forever(self) -> None:
            captured["ran_forever"] = True

    monkeypatch.setattr(agent_module, "VsockTransport", FakeVsockTransport)
    monkeypatch.setattr(agent_module, "Agent", FakeAgent)

    agent_module.main(
        [
            "--vsock-port",
            "5000",
            "--skills-dir",
            str(tmp_path / "skills"),
            "--agent-config-path",
            str(config_path),
        ]
    )

    assert captured["guest_port"] == 5000
    # The guest transport enforces the configured cap, not the module default.
    assert captured["max_frame_bytes"] == 16 * 1024 * 1024
    assert captured["ran_forever"] is True
    assert captured["closed"] is True

    kwargs = captured["agent_kwargs"]
    assert kwargs["skills_dir"] == str(tmp_path / "skills")
    assert kwargs["agent_config_path"] == str(config_path)
    assert kwargs["agent_config"]["host_services"]["llm_timeout_seconds"] == 123
    assert kwargs["llm_runtime"].__class__.__name__ == "LLMProxyRuntime"


def test_agent_main_rejects_guest_llm_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "llm": {"model": "host-only/model", "api_key": "sk-host-only"},
                "host_services": {"llm_timeout_seconds": 123},
            }
        ),
        encoding="utf-8",
    )

    class FakeVsockTransport:
        def __init__(self, *, guest_port: int) -> None:
            raise AssertionError(f"transport should not start: {guest_port}")

    monkeypatch.setattr(agent_module, "VsockTransport", FakeVsockTransport)

    with pytest.raises(agent_module.AgentError, match="must not contain an llm block"):
        agent_module.main(
            [
                "--vsock-port",
                "5000",
                "--agent-config-path",
                str(config_path),
            ]
        )


def test_unexpected_task_error_yields_clean_failed_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unexpected (non-observation) error becomes a clean failed done.

    Recoverable conditions are handled inside the loop as observations; this
    covers the last-resort safety net for genuinely unexpected errors, which
    must not kill the agent process or leave the host without a terminal event.
    """

    class _RaisingLLM:
        def __init__(self) -> None:
            self.calls = 0

        def complete(
            self,
            messages: list[dict[str, Any]],
            action_schema: dict[str, Any] | list[dict[str, Any]] | None = None,
        ) -> LLMResponse:
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(text='{"steps":["x"]}', action=None, usage=None)
            raise RuntimeError("boom-unexpected")

        def count_tokens(self, messages: list[dict[str, Any]]) -> int:
            del messages
            return 1

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        agent_config=_agent_config(),
        llm_runtime=_RaisingLLM(),
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())
    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)

    # The worker exits cleanly (no crash/hang) and the host gets a failed done.
    assert worker.is_alive() is False
    done = events[-1]
    assert done["type"] == "done"
    assert done["success"] is False
    assert "Internal error: boom-unexpected" in done["reply"]


_ONE_DECISION_RULE = "Emit exactly one structured decision per turn."

_SHELL_CALL = {
    "type": "function",
    "function": {"name": "shell", "arguments": '{"command":"pwd"}'},
}


@pytest.mark.parametrize(
    ("bad_message", "expected_reason"),
    [
        (
            {"content": "", "tool_calls": [_SHELL_CALL, _SHELL_CALL, _SHELL_CALL]},
            f"You emitted 3 tool calls. {_ONE_DECISION_RULE}",
        ),
        (
            {"content": "Let me think about this some more."},
            f"You emitted no tool calls. {_ONE_DECISION_RULE}",
        ),
        (
            {
                "content": "",
                "tool_calls": [
                    {
                        "type": "function",
                        "function": {"name": "shell", "arguments": '{"command": "pwd"'},
                    }
                ],
            },
            (
                "Your tool call 'shell' had arguments that could not be read as a "
                'JSON object with a string tool and an object args: {"command": "pwd". '
                f"{_ONE_DECISION_RULE}"
            ),
        ),
    ],
    ids=["multiple_tool_calls", "zero_tool_calls", "unparseable_arguments"],
)
def test_decision_error_observation_names_the_concrete_violation(
    monkeypatch: pytest.MonkeyPatch,
    bad_message: dict[str, Any],
    expected_reason: str,
) -> None:
    execution_turn = 0
    execution_payloads: list[dict[str, Any]] = []

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        nonlocal execution_turn
        messages = kwargs.get("messages")
        if "tools" not in kwargs:
            return {
                "choices": [
                    {
                        "message": {
                            "content": '{"goal":"g","steps":["attempt"],"referenced_skills":[]}'
                        }
                    }
                ]
            }
        execution_turn += 1
        if isinstance(messages, list) and messages and isinstance(messages[-1], dict):
            user_payload = messages[-1].get("content")
            if isinstance(user_payload, str):
                execution_payloads.append(json.loads(user_payload))
        if execution_turn == 1:
            return {"choices": [{"message": bad_message}]}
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

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        llm_runtime=LLMClient.from_config({**_agent_config()["llm"], "native_probe": False}),
        max_iterations=5,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    error_actions = [
        event
        for event in events
        if event.get("type") == "action" and event.get("tool") == "agent_decision_error"
    ]
    assert len(error_actions) == 1
    stderr = str(error_actions[0]["result"]["stderr"])
    assert error_actions[0]["result"]["exit_code"] == 1
    assert stderr.startswith(f"Decision parse error: {expected_reason} ")

    # The rejection is still a rejection: no shell action ran from the bad turn.
    assert not [
        event for event in events if event.get("type") == "action" and event.get("tool") == "shell"
    ]

    # The concrete reason reaches the next turn's prompt, which is the point.
    assert len(execution_payloads) == 2
    assert any(
        isinstance(item, dict) and expected_reason in str(item.get("result", {}).get("stderr", ""))
        for item in execution_payloads[1]["recent_history"]
    )

    assert events[-1]["type"] == "done"
    assert events[-1]["success"] is True
    assert events[-1]["reply"] == "recovered"


def test_fire_mode_decision_error_observation_names_the_concrete_violation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rejection reason survives the Fire host-service round trip.

    Wires the guest exactly as Fire does -- ``LLMProxyRuntime`` over a fire-mode
    ``BrokerClient`` -- and pushes every frame through ``encode_event`` /
    ``validate_event`` / ``decode_event`` so the protocol layer is exercised too.
    The guest must see the host's concrete reason, not the generic fallback.
    """
    expected_reason = f"You emitted 2 tool calls. {_ONE_DECISION_RULE}"
    execution_turn = 0
    execution_payloads: list[dict[str, Any]] = []

    def fake_completion(**kwargs: Any) -> dict[str, Any]:
        nonlocal execution_turn
        messages = kwargs.get("messages")
        if "tools" not in kwargs:
            return {
                "choices": [
                    {
                        "message": {
                            "content": '{"goal":"g","steps":["attempt"],"referenced_skills":[]}'
                        }
                    }
                ]
            }
        execution_turn += 1
        if isinstance(messages, list) and messages and isinstance(messages[-1], dict):
            user_payload = messages[-1].get("content")
            if isinstance(user_payload, str):
                execution_payloads.append(json.loads(user_payload))
        if execution_turn == 1:
            return {"choices": [{"message": {"content": "", "tool_calls": [_SHELL_CALL] * 2}}]}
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

    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    error_actions = [
        event
        for event in events
        if event.get("type") == "action" and event.get("tool") == "agent_decision_error"
    ]
    assert len(error_actions) == 1
    stderr = str(error_actions[0]["result"]["stderr"])
    assert stderr.startswith(f"Decision parse error: {expected_reason} ")
    assert agent_module.DECISION_REJECTION_FALLBACK not in stderr

    # The concrete reason reaches the next turn's prompt, which is the point.
    assert len(execution_payloads) == 2
    assert any(
        isinstance(item, dict) and expected_reason in str(item.get("result", {}).get("stderr", ""))
        for item in execution_payloads[1]["recent_history"]
    )

    assert events[-1]["type"] == "done"
    assert events[-1]["success"] is True
    assert events[-1]["reply"] == "recovered"


def test_decision_error_falls_back_to_generic_message_without_a_reason() -> None:
    host_transport, agent_transport = InProcessTransport.pair()
    llm = ScriptedLLM(
        [
            LLMResponse(text='{"goal":"g","steps":["s"],"referenced_skills":[]}', action=None),
            LLMResponse(text="", action=None),
            LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "recovered"}),
            ),
        ]
    )
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        llm_runtime=llm,
        max_iterations=5,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    error_actions = [
        event
        for event in events
        if event.get("type") == "action" and event.get("tool") == "agent_decision_error"
    ]
    assert len(error_actions) == 1
    assert agent_module.DECISION_REJECTION_FALLBACK in str(error_actions[0]["result"]["stderr"])
    assert events[-1]["success"] is True


@pytest.mark.parametrize(
    ("host_services", "expected"),
    [
        ({"llm_timeout_seconds": 120, "max_frame_bytes": 16 * 1024 * 1024}, 16 * 1024 * 1024),
        ({"llm_timeout_seconds": 120, "max_frame_bytes": 1024}, 1024),
        # Version skew: a host that predates the key leaves the guest on the default.
        ({"llm_timeout_seconds": 120}, DEFAULT_MAX_FRAME_BYTES),
        # Malformed values never widen or zero out the guest's bound.
        ({"max_frame_bytes": 0}, DEFAULT_MAX_FRAME_BYTES),
        ({"max_frame_bytes": -1}, DEFAULT_MAX_FRAME_BYTES),
        ({"max_frame_bytes": True}, DEFAULT_MAX_FRAME_BYTES),
        ({"max_frame_bytes": "4194304"}, DEFAULT_MAX_FRAME_BYTES),
        ({"max_frame_bytes": 4194304.5}, DEFAULT_MAX_FRAME_BYTES),
    ],
)
def test_read_host_service_max_frame_bytes(
    host_services: dict[str, Any],
    expected: int,
) -> None:
    assert (
        agent_module._read_host_service_max_frame_bytes({"host_services": host_services})
        == expected
    )


def test_read_host_service_max_frame_bytes_without_host_services() -> None:
    assert agent_module._read_host_service_max_frame_bytes({}) == DEFAULT_MAX_FRAME_BYTES
    assert (
        agent_module._read_host_service_max_frame_bytes({"host_services": "nope"})
        == DEFAULT_MAX_FRAME_BYTES
    )


def _prompt_agent(
    agent_config: dict[str, Any] | None = None,
    *,
    token_budget: int = 100000,
) -> Agent:
    """An Agent wired only far enough to build prompts."""
    scripted_llm = ScriptedLLM(responses=[], count_tokens_func=lambda messages: 1)
    _host_transport, agent_transport = InProcessTransport.pair()
    return Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        agent_config=agent_config,
        token_budget=token_budget,
        llm_runtime=scripted_llm,
    )


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Freeze the single module-level time source behind the prompt `now` block."""

    def fake_now(zone: Any) -> datetime:
        # A Wednesday, chosen so the weekday name is not the same in every zone
        # offset direction.
        return datetime(2026, 9, 9, 23, 30, 0, tzinfo=UTC).astimezone(zone)

    monkeypatch.setattr(agent_module, "_now_in_zone", fake_now)


def test_execution_prompt_carries_now_block(frozen_clock: None) -> None:
    agent = _prompt_agent({"runtime": {"timezone": "Europe/Vienna"}})

    messages = agent.build_execution_prompt(
        goal="g", plan={"steps": []}, history=[], activated_skills={}
    )
    payload = json.loads(messages[1]["content"])

    assert payload["now"] == {
        "iso": "2026-09-10T01:30:00+02:00",
        "timezone": "Europe/Vienna",
        "weekday": "Thursday",
    }


def test_planning_prompt_carries_now_block(frozen_clock: None) -> None:
    agent = _prompt_agent({"runtime": {"timezone": "Europe/Vienna"}})

    messages = agent.build_planning_prompt(goal="g")
    now_lines = [line for line in messages[1]["content"].splitlines() if line.startswith("Now: ")]

    assert len(now_lines) == 1
    assert json.loads(now_lines[0].removeprefix("Now: ")) == {
        "iso": "2026-09-10T01:30:00+02:00",
        "timezone": "Europe/Vienna",
        "weekday": "Thursday",
    }


def test_prompts_default_to_utc_without_runtime_config(frozen_clock: None) -> None:
    """No `runtime` key at all is the version-skew case: UTC, never a crash."""
    agent = _prompt_agent({"llm": {"model": "m", "api_key": "k"}})

    payload = json.loads(
        agent.build_execution_prompt(goal="g", plan={"steps": []}, history=[], activated_skills={})[
            1
        ]["content"]
    )

    assert payload["now"] == {
        "iso": "2026-09-09T23:30:00+00:00",
        "timezone": "UTC",
        "weekday": "Wednesday",
    }


def test_execution_prompt_now_is_stable_across_budget_trimming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The budget loop rebuilds the payload; `now` must be read once, not per attempt."""
    ticks = iter(range(1, 100))

    def ticking_now(zone: Any) -> datetime:
        return datetime(2026, 9, 9, 0, 0, next(ticks), tzinfo=UTC).astimezone(zone)

    monkeypatch.setattr(agent_module, "_now_in_zone", ticking_now)

    def count_tokens(messages: list[dict[str, Any]]) -> int:
        payload = json.loads(messages[1]["content"])
        return 100 + (len(payload["recent_history"]) * 100)

    scripted_llm = ScriptedLLM(responses=[], count_tokens_func=count_tokens)
    _host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        token_budget=120,
        summary_threshold=50,
        llm_runtime=scripted_llm,
    )

    messages = agent.build_execution_prompt(
        goal="g",
        plan={"steps": []},
        history=[{"type": "action", "idx": 1}, {"type": "action", "idx": 2}],
        activated_skills={},
    )
    payload = json.loads(messages[1]["content"])

    # Still over budget with only the newest entry left, which is never dropped.
    assert payload["recent_history"] == [{"type": "action", "idx": 2}]
    assert payload["now"]["iso"] == "2026-09-09T00:00:01+00:00"


@pytest.mark.parametrize(
    "agent_config",
    [
        None,
        {},
        {"runtime": None},
        {"runtime": "Europe/Vienna"},
        {"runtime": {}},
        {"runtime": {"timezone": None}},
        {"runtime": {"timezone": ""}},
        {"runtime": {"timezone": "   "}},
        {"runtime": {"timezone": 42}},
        {"runtime": {"timezone": ["Europe/Vienna"]}},
    ],
)
def test_read_runtime_timezone_falls_back_to_utc(agent_config: Any) -> None:
    assert agent_module._read_runtime_timezone(agent_config) == "UTC"


def test_read_runtime_timezone_strips_a_valid_name() -> None:
    assert (
        agent_module._read_runtime_timezone({"runtime": {"timezone": " Asia/Tokyo "}})
        == "Asia/Tokyo"
    )


@pytest.mark.parametrize(
    "name",
    ["Not/AZone", "", "../../etc/passwd", "/etc/localtime", "UTC+2"],
)
def test_now_block_falls_back_to_utc_for_an_unloadable_zone(name: str) -> None:
    block = agent_module.build_now_block(name)

    assert block["timezone"] == "UTC"
    assert block["iso"].endswith("+00:00")
    assert block["weekday"] in _WEEKDAY_NAMES_FOR_TEST


_WEEKDAY_NAMES_FOR_TEST = {
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
}


# --------------------------------------------------------------- mid-task skills


def _run_agent(
    *,
    scripted_llm: ScriptedLLM,
    skills_root: Path,
    agent_config: dict[str, Any] | None = None,
    max_iterations: int = 6,
) -> list[dict[str, Any]]:
    """Run one task to completion and return every event the host saw."""
    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(skills_root),
        agent_config=agent_config,
        max_iterations=max_iterations,
        llm_runtime=scripted_llm,
    )
    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())
    events = _collect_until_done(host_transport)
    worker.join(timeout=2.0)
    assert not worker.is_alive()
    return events


def _plan_response(referenced: list[str] | None = None) -> LLMResponse:
    return LLMResponse(
        text=json.dumps(
            {"goal": "g", "steps": ["work"], "referenced_skills": referenced or []},
        ),
        action=None,
        usage=None,
    )


def _action_response(tool: str, args: dict[str, Any]) -> LLMResponse:
    return LLMResponse(text="", action=ToolCall(tool=tool, args=args), usage=None)


def _execution_payloads(scripted_llm: ScriptedLLM) -> list[dict[str, Any]]:
    """Return the parsed user payload of every execution-phase LLM call."""
    payloads: list[dict[str, Any]] = []
    for call in scripted_llm.calls:
        content = call["messages"][1]["content"]
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "activated_skills" in parsed:
            payloads.append(parsed)
    return payloads


def _actions(events: list[dict[str, Any]], tool: str) -> list[dict[str, Any]]:
    return [e for e in events if e.get("type") == "action" and e.get("tool") == tool]


def test_agent_activate_skill_injects_the_body_and_unlocks_its_files(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")

    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(),  # plan references no skills at all
            _action_response("agent_activate_skill", {"skill": "demo"}),
            _action_response(
                "agent_read_skill_file",
                {"skill": "demo", "path": "references/notes.md"},
            ),
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(scripted_llm=scripted_llm, skills_root=skills_root)

    activations = _actions(events, "agent_activate_skill")
    assert len(activations) == 1
    assert activations[0]["result"]["exit_code"] == 0
    assert activations[0]["result"]["files"] == ["references/notes.md"]
    assert activations[0]["result"]["activated_skills"] == ["demo"]

    payloads = _execution_payloads(scripted_llm)
    # Turn 1 chose the activation, so the body appears from turn 2 on.
    assert "demo" not in payloads[0]["activated_skills"]
    assert "Use this skill in tests." in payloads[1]["activated_skills"]["demo"]["skill_md"]
    assert payloads[1]["plan"]["referenced_skills"] == ["demo"]

    # A skill activated mid-task passes the agent_read_skill_file gate.
    reads = _actions(events, "agent_read_skill_file")
    assert reads[0]["result"]["exit_code"] == 0
    assert "skill-reference-content" in reads[0]["result"]["stdout"]


def test_agent_activate_skill_rejects_an_unknown_name(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")

    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(),
            _action_response("agent_activate_skill", {"skill": "nope"}),
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(scripted_llm=scripted_llm, skills_root=skills_root)

    activations = _actions(events, "agent_activate_skill")
    assert activations[0]["result"]["exit_code"] == 1
    assert "Unknown skill: nope" in activations[0]["result"]["stderr"]
    # The failed name is not smuggled into the plan or the activated set.
    payloads = _execution_payloads(scripted_llm)
    assert payloads[-1]["activated_skills"] == {}
    assert payloads[-1]["plan"]["referenced_skills"] == []


@pytest.mark.parametrize("bad_args", [{}, {"skill": "   "}, {"skill": 7}])
def test_agent_activate_skill_requires_a_non_empty_string(
    tmp_path: Path,
    bad_args: dict[str, Any],
) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")

    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(),
            _action_response("agent_activate_skill", bad_args),
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(scripted_llm=scripted_llm, skills_root=skills_root)

    activations = _actions(events, "agent_activate_skill")
    assert activations[0]["result"]["exit_code"] == 1
    assert "requires args.skill" in activations[0]["result"]["stderr"]


def test_agent_activate_skill_twice_is_a_harmless_noop(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")

    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(["demo"]),  # already active from the plan
            _action_response("agent_activate_skill", {"skill": "demo"}),
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(scripted_llm=scripted_llm, skills_root=skills_root)

    activations = _actions(events, "agent_activate_skill")
    assert activations[0]["result"]["exit_code"] == 0
    assert "already activated" in activations[0]["result"]["stdout"]
    assert activations[0]["result"]["files"] == ["references/notes.md"]


def test_agent_activate_skill_enforces_the_max_activated_cap(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")
    _build_temp_skill(skills_root, name="extra")

    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(["demo"]),  # one activated, cap is one
            _action_response("agent_activate_skill", {"skill": "extra"}),
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(
        scripted_llm=scripted_llm,
        skills_root=skills_root,
        agent_config={
            "llm": {"model": "fake/model", "api_key": "fake-key"},
            "skills": {"directory": str(skills_root), "max_activated": 1},
        },
    )

    activations = _actions(events, "agent_activate_skill")
    assert activations[0]["result"]["exit_code"] == 1
    assert "the limit is 1" in activations[0]["result"]["stderr"]
    payloads = _execution_payloads(scripted_llm)
    assert sorted(payloads[-1]["activated_skills"]) == ["demo"]


def _capped_config(skills_root: Path, max_activated: int) -> dict[str, Any]:
    return {
        "llm": {"model": "fake/model", "api_key": "fake-key"},
        "skills": {"directory": str(skills_root), "max_activated": max_activated},
    }


def test_planning_cap_refuses_an_unknown_name_past_the_limit_without_replanning(
    tmp_path: Path,
) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")
    _build_temp_skill(skills_root, name="extra")

    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(["demo", "extra", "missing"]),
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(
        scripted_llm=scripted_llm,
        skills_root=skills_root,
        agent_config=_capped_config(skills_root, 2),
    )

    # The limit is checked before the lookup, as in agent_activate_skill: a name
    # with no slot left is refused, not looked up, so it costs no re-plan.
    assert len([e for e in events if e.get("role") == "plan"]) == 1
    assert not any("Unknown referenced skill" in str(e.get("content")) for e in events)
    refusals = _actions(events, "agent_activate_skill")
    assert [r["args"] for r in refusals] == [{"skill": "missing"}]
    assert "the limit is 2" in refusals[0]["result"]["stderr"]
    payloads = _execution_payloads(scripted_llm)
    assert list(payloads[0]["activated_skills"]) == ["demo", "extra"]
    assert payloads[0]["plan"]["referenced_skills"] == ["demo", "extra"]


def test_planning_cap_applies_to_the_unknown_skill_replan(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    for name in ("demo", "extra", "third"):
        _build_temp_skill(skills_root, name=name)

    scripted_llm = ScriptedLLM(
        responses=[
            # The unknown name would get the second slot, so it re-plans as before
            # and never takes a slot itself.
            _plan_response(["demo", "missing", "extra"]),
            _plan_response(["extra", "demo", "third"]),
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(
        scripted_llm=scripted_llm,
        skills_root=skills_root,
        agent_config=_capped_config(skills_root, 2),
    )

    assert len([e for e in events if e.get("role") == "plan"]) == 2
    assert any("Unknown referenced skill 'missing'" in str(e.get("content")) for e in events)
    # Only the accepted plan's left-out name is refused, once.
    refusals = _actions(events, "agent_activate_skill")
    assert [r["args"] for r in refusals] == [{"skill": "third"}]
    payloads = _execution_payloads(scripted_llm)
    assert list(payloads[0]["activated_skills"]) == ["extra", "demo"]
    assert payloads[0]["plan"]["referenced_skills"] == ["extra", "demo"]
    assert events[-1]["state"]["plan"]["referenced_skills"] == ["extra", "demo"]


def test_agent_mid_task_activation_survives_a_replan(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")

    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(),  # first plan: no skills
            _action_response("agent_activate_skill", {"skill": "demo"}),
            _action_response("agent_replan", {"feedback": "changed my mind"}),
            _plan_response(),  # replanned: the model forgets to reference demo
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(scripted_llm=scripted_llm, skills_root=skills_root)

    assert len([e for e in events if e.get("role") == "plan"]) == 2
    payloads = _execution_payloads(scripted_llm)
    # The post-replan turn still carries the activated skill, and the fresh plan
    # names it so nothing downstream (state, another replan) can lose it.
    assert "Use this skill in tests." in payloads[-1]["activated_skills"]["demo"]["skill_md"]
    assert payloads[-1]["plan"]["referenced_skills"] == ["demo"]
    done = events[-1]
    assert done["state"]["plan"]["referenced_skills"] == ["demo"]


# --------------------------------------------------------------- agent_update_plan


def test_agent_update_plan_updates_plan_and_shows_statuses_in_prompt(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(),
            _action_response(
                "agent_update_plan",
                {
                    "steps": [
                        {"step": "first", "status": "completed"},
                        {"step": "second", "status": "in_progress"},
                        {"step": "third", "status": "pending"},
                    ],
                    "explanation": "moved on to step two",
                },
            ),
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(scripted_llm=scripted_llm, skills_root=skills_root)

    updates = _actions(events, "agent_update_plan")
    assert len(updates) == 1
    assert updates[0]["result"]["exit_code"] == 0
    assert updates[0]["result"]["stdout"] == "Plan updated: 1/3 completed, step 2 in progress."

    plan_events = [e for e in events if e.get("type") == "message" and e.get("role") == "plan"]
    assert len(plan_events) == 2
    assert plan_events[0]["content"].get("update") is None
    updated_content = plan_events[1]["content"]
    assert updated_content["steps"] == ["first", "second", "third"]
    assert updated_content["step_status"] == ["completed", "in_progress", "pending"]
    assert updated_content["update"] is True

    # The prompt shows the statuses next to the steps on the next turn.
    payloads = _execution_payloads(scripted_llm)
    assert payloads[-1]["plan"]["steps"] == ["first", "second", "third"]
    assert payloads[-1]["plan"]["step_status"] == ["completed", "in_progress", "pending"]

    done = events[-1]
    assert done["state"]["plan"]["step_status"] == ["completed", "in_progress", "pending"]


def test_agent_update_plan_all_completed_omits_in_progress_clause(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(),
            _action_response(
                "agent_update_plan",
                {"steps": [{"step": "only step", "status": "completed"}]},
            ),
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(scripted_llm=scripted_llm, skills_root=skills_root)

    updates = _actions(events, "agent_update_plan")
    assert updates[0]["result"]["exit_code"] == 0
    assert updates[0]["result"]["stdout"] == "Plan updated: 1/1 completed."

    plan_events = [e for e in events if e.get("type") == "message" and e.get("role") == "plan"]
    assert len(plan_events) == 2
    assert plan_events[1]["content"]["step_status"] == ["completed"]


def test_agent_update_plan_rejects_an_invalid_status(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(),
            _action_response(
                "agent_update_plan",
                {"steps": [{"step": "first", "status": "bogus"}]},
            ),
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(scripted_llm=scripted_llm, skills_root=skills_root)

    updates = _actions(events, "agent_update_plan")
    assert updates[0]["result"]["exit_code"] == 1
    assert "status must be one of" in updates[0]["result"]["stderr"]

    # The plan is unchanged: no second plan message, and the next prompt still
    # carries the original steps with no step_status.
    plan_events = [e for e in events if e.get("type") == "message" and e.get("role") == "plan"]
    assert len(plan_events) == 1
    payloads = _execution_payloads(scripted_llm)
    assert "step_status" not in payloads[-1]["plan"]
    assert payloads[-1]["plan"]["steps"] == ["work"]


def test_agent_update_plan_rejects_two_in_progress_steps(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(),
            _action_response(
                "agent_update_plan",
                {
                    "steps": [
                        {"step": "first", "status": "in_progress"},
                        {"step": "second", "status": "in_progress"},
                    ]
                },
            ),
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(scripted_llm=scripted_llm, skills_root=skills_root)

    updates = _actions(events, "agent_update_plan")
    assert updates[0]["result"]["exit_code"] == 1
    assert "at most one status=in_progress" in updates[0]["result"]["stderr"]
    plan_events = [e for e in events if e.get("type") == "message" and e.get("role") == "plan"]
    assert len(plan_events) == 1


def test_agent_update_plan_rejects_more_than_thirty_steps(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    too_many_steps = [{"step": f"step {i}", "status": "pending"} for i in range(31)]
    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(),
            _action_response("agent_update_plan", {"steps": too_many_steps}),
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(scripted_llm=scripted_llm, skills_root=skills_root)

    updates = _actions(events, "agent_update_plan")
    assert updates[0]["result"]["exit_code"] == 1
    assert "at most 30 items" in updates[0]["result"]["stderr"]
    plan_events = [e for e in events if e.get("type") == "message" and e.get("role") == "plan"]
    assert len(plan_events) == 1


def test_agent_update_plan_then_replan_drops_step_status_but_keeps_referenced_skills(
    tmp_path: Path,
) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")

    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(),  # first plan: no skills
            _action_response("agent_activate_skill", {"skill": "demo"}),
            _action_response(
                "agent_update_plan",
                {"steps": [{"step": "work", "status": "in_progress"}]},
            ),
            _action_response("agent_replan", {"feedback": "changed approach"}),
            _plan_response(),  # replanned: the model forgets to reference demo
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(scripted_llm=scripted_llm, skills_root=skills_root)

    plan_events = [e for e in events if e.get("type") == "message" and e.get("role") == "plan"]
    assert len(plan_events) == 3  # initial, update, replanned
    assert plan_events[1]["content"]["update"] is True

    payloads = _execution_payloads(scripted_llm)
    # The replanned plan is brand-new, so it carries no step_status, but the
    # mid-task skill activation still survives the replan.
    assert "step_status" not in payloads[-1]["plan"]
    assert payloads[-1]["plan"]["referenced_skills"] == ["demo"]

    done = events[-1]
    assert done["state"]["plan"]["referenced_skills"] == ["demo"]
    assert "step_status" not in done["state"]["plan"]


def test_agent_update_plan_in_review_mode_does_not_reprompt_for_approval(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)

    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(),
            _action_response(
                "agent_update_plan",
                {"steps": [{"step": "work", "status": "completed"}]},
            ),
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )
    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(skills_root),
        llm_runtime=scripted_llm,
    )
    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event(approval_mode="review"))
    # Only one reply is queued: the initial plan's approval. If an update
    # mistakenly asked for approval too, the agent would block waiting for a
    # second `user_reply` that never arrives, and this would time out.
    events = _collect_until_done(
        host_transport,
        review_replies=[{"type": "user_reply", "approved": True, "text": ""}],
    )
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    plan_events = [e for e in events if e.get("type") == "message" and e.get("role") == "plan"]
    assert len(plan_events) == 2
    assert plan_events[1]["content"]["update"] is True
    assert events[-1]["reply"] == "ok"


def test_normalize_plan_preserves_matching_step_status_and_drops_mismatched(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(skills_root),
        llm_runtime=ScriptedLLM(responses=[]),
    )
    del host_transport

    matching = agent._normalize_plan(
        {"goal": "g", "steps": ["a", "b"], "step_status": ["pending", "completed"]},
        goal="g",
    )
    assert matching["step_status"] == ["pending", "completed"]

    mismatched_length = agent._normalize_plan(
        {"goal": "g", "steps": ["a", "b"], "step_status": ["pending"]},
        goal="g",
    )
    assert "step_status" not in mismatched_length

    invalid_value = agent._normalize_plan(
        {"goal": "g", "steps": ["a", "b"], "step_status": ["pending", "bogus"]},
        goal="g",
    )
    assert "step_status" not in invalid_value

    absent = agent._normalize_plan({"goal": "g", "steps": ["a", "b"]}, goal="g")
    assert "step_status" not in absent


# --------------------------------------------------------------- skills status message


def test_agent_surfaces_skill_load_diagnostics_as_a_status_message_once_per_task(
    tmp_path: Path,
) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")
    broken = skills_root / "broken"
    broken.mkdir()
    (broken / "SKILL.md").write_text("---\nname: broken\n---\nBody\n", encoding="utf-8")

    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(),
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(scripted_llm=scripted_llm, skills_root=skills_root)

    status_events = [e for e in events if e.get("type") == "message" and e.get("role") == "status"]
    assert len(status_events) == 1
    assert status_events[0]["content"] == "1 skill loaded, 1 skipped: broken (missing_description)."


def test_agent_sends_no_status_message_when_skills_load_cleanly(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")

    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(),
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(scripted_llm=scripted_llm, skills_root=skills_root)

    status_events = [e for e in events if e.get("type") == "message" and e.get("role") == "status"]
    assert status_events == []


def test_agent_list_skills_returns_the_index_and_load_diagnostics(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")
    broken = skills_root / "broken"
    broken.mkdir()
    (broken / "SKILL.md").write_text("---\nname: broken\n---\nBody\n", encoding="utf-8")

    scripted_llm = ScriptedLLM(
        responses=[
            _plan_response(),
            _action_response("agent_list_skills", {}),
            _action_response("agent_done", {"reply": "ok"}),
        ]
    )

    events = _run_agent(scripted_llm=scripted_llm, skills_root=skills_root)

    listings = _actions(events, "agent_list_skills")
    assert listings[0]["result"]["exit_code"] == 0
    payload = json.loads(listings[0]["result"]["stdout"])
    assert payload["skills"] == [{"name": "demo", "description": "Demo skill for tests"}]
    assert payload["activated"] == []
    assert payload["max_activated"] == agent_module.DEFAULT_MAX_ACTIVATED_SKILLS
    assert payload["summary"] == "1 skill loaded, 1 skipped: broken (missing_description)."
    assert payload["diagnostics"][0]["code"] == "missing_description"


def test_planning_prompt_carries_the_skill_load_summary(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    _build_temp_skill(skills_root, name="demo")
    broken = skills_root / "broken"
    broken.mkdir()
    (broken / "SKILL.md").write_text("no frontmatter at all\n", encoding="utf-8")

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(skills_root),
        llm_runtime=ScriptedLLM(responses=[]),
    )
    del host_transport

    prompt = agent.build_planning_prompt(goal="g")[1]["content"]

    assert "Skills status: 1 skill loaded, 1 skipped: broken (invalid_frontmatter)." in prompt


def test_execution_action_surface_offers_the_skill_control_tools() -> None:
    scripted_llm = ScriptedLLM(
        responses=[LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": "ok"}))]
    )
    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        llm_runtime=scripted_llm,
    )
    del host_transport

    agent._execution_decision(goal="g", plan={"steps": []}, history=[], activated_skills={})
    names = {entry["name"] for entry in scripted_llm.calls[-1]["action_schema"]}

    assert {"agent_list_skills", "agent_activate_skill"} <= names


def test_single_task_run_kills_background_sessions_when_the_task_ends(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`Agent.run()` cleans up after its one task: no orphaned background process.

    Yolo builds one Agent per task, so nothing later resets the tools; the run
    itself has to kill what the task started.
    """
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["start"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(tool="shell_start", args={"command": "sleep 60"}),
            ),
            LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": "ok"})),
        ]
    )
    monkeypatch.setattr(agent_module, "_build_default_llm_runtime", lambda config: scripted_llm)
    config = _agent_config()
    config["tools"] = {"shell_sessions": True}

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        agent_config=config,
        output_dir=str(tmp_path),
    )
    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())
    events = _collect_until_done(host_transport)
    worker.join(timeout=5.0)
    assert not worker.is_alive()

    started = [e for e in events if e.get("type") == "action" and e.get("tool") == "shell_start"]
    assert len(started) == 1
    stdout = started[0]["result"]["stdout"]
    pid = json.loads(stdout[stdout.index("{") : stdout.rindex("}") + 1])["pid"]
    assert isinstance(pid, int)

    # The process group was killed at task end; a live pid would answer signal 0.
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
