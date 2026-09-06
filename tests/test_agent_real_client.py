"""Agent-loop passes driven by a real ``LLMClient`` over the fake provider.

Every other agent-loop test substitutes the ``LLMRuntime``, which means the
wiring from ``agent_config["llm"]`` through ``_build_default_llm_runtime`` into
``LLMClient`` and out over HTTP is never exercised together with the loop. These
tests close that gap: the agent builds its own client, and the plan and the
decision both arrive as real provider responses.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent.agent import Agent
from agent.transport import InProcessTransport
from tests.conftest import AgentFactory
from tests.fake_provider import (
    FakeProviderServer,
    ProviderResponse,
    ProviderState,
    RecordedRequest,
    Step,
    text_response,
    tool_call_response,
)
from tests.fakes import FakeBrokerClient, skill_md

REPLY = "hello from the real client"


def _task_event() -> dict[str, Any]:
    return {
        "type": "task",
        "text": "say hello and finish",
        "session_id": "sess-real-client",
        "approval_mode": "auto",
    }


def _plan_then_done(reply: str) -> list[Step]:
    """Script a planning text response followed by an ``agent_done`` tool call."""
    plan = json.dumps({"goal": "greet", "steps": ["reply"], "referenced_skills": []})

    def step(request: RecordedRequest, state: ProviderState) -> ProviderResponse:
        if state.call_count == 1:
            # Planning: no action schema, so the client sends no tool defs.
            assert "tools" not in request.body
            return text_response(plan)
        # Execution: the action surface is a tool list, so the decision comes
        # back as a call to the control tool itself, not to submit_tool_call.
        tool_names = {entry["function"]["name"] for entry in request.body["tools"]}
        assert "agent_done" in tool_names
        assert request.body["tool_choice"] == "required"
        return tool_call_response("agent_done", {"reply": reply})

    return [step, step]


def _run_task(agent: Agent, host_transport: InProcessTransport) -> list[dict[str, Any]]:
    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(_task_event())

    events: list[dict[str, Any]] = []
    try:
        while True:
            event = host_transport.receive(timeout_seconds=10.0)
            assert event is not None, "Timed out waiting for an agent event."
            events.append(event)
            if event["type"] == "done":
                return events
    finally:
        worker.join(timeout=5.0)
        assert not worker.is_alive()


def test_agent_runs_a_task_through_a_real_llm_client(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    fake_provider.script(_plan_then_done(REPLY))
    skills_root = tmp_skills_dir({"demo": skill_md("demo")})

    agent, host_transport = make_agent(
        agent_config={"llm": fake_provider.llm_config()},
        skills_dir=skills_root,
        broker=fake_broker,
        max_iterations=3,
    )
    assert type(agent._llm).__name__ == "LLMClient"

    events = _run_task(agent, host_transport)

    done_event = events[-1]
    assert done_event["success"] is True
    assert done_event["reply"] == REPLY
    assert len(fake_provider.requests) == 2
    # The broker fake has no scripted services, so integration discovery fails
    # closed instead of raising into the loop.
    assert fake_broker.calls == [("broker", {"action": "list_integrations"})]
    assert agent._integrations == []


def test_agent_runs_against_the_shipped_example_config(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    sample_config: dict[str, Any],
) -> None:
    fake_provider.script(_plan_then_done("example config reply"))
    skills_root = tmp_skills_dir({"demo": skill_md("demo")})

    sample_config["llm"] = fake_provider.llm_config()
    sample_config["skills"] = {"directory": str(skills_root), "max_file_chars": 20000}

    agent, host_transport = make_agent(agent_config=sample_config)

    # Settings come from config.example.yaml, not from Agent's own defaults.
    assert agent._max_iterations == sample_config["loop"]["max_iterations"]
    assert agent._token_budget == sample_config["context"]["token_budget"]

    events = _run_task(agent, host_transport)

    assert events[-1]["success"] is True
    assert events[-1]["reply"] == "example config reply"
    assert len(fake_provider.requests) == 2
