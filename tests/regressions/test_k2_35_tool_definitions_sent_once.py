"""Regression tests for sending the tool definitions to the provider once (K2.35).

The execution prompt's user payload carried ``tool_schemas``: every tool's full
definition (name, description, JSON Schema parameters). Every provider call
already carries those definitions a second time, as native ``tools`` in native
mode or as the system message ``_inject_prompt_action_schema`` prepends in
prompt mode. In a real Fire run with 16 tools the duplicate was ~13,000
characters of a ~3,500-token prompt that had no history in it yet. It counted
against ``context.token_budget`` and so crowded history out of the prompt, and
the provider billed ~10,300 input tokens per call against our own count of
~3,700.

The rules pinned here: the execution user payload names the enabled tools
(``enabled_tools``) and carries no definitions. The provider request still
carries every definition of the action surface, exactly once: in native mode
as ``tools`` with no copy in any message, and in prompt mode as the one
injected system message, with no copy in the user payload.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent.agent import EXECUTION_SYSTEM_PROMPT, Agent
from agent.transport import InProcessTransport
from tests.conftest import AgentFactory
from tests.fake_provider import (
    FakeProviderServer,
    ProviderResponse,
    RecordedRequest,
    text_response,
    tool_call_response,
)
from tests.fakes import ScriptedLLM, skill_md

FINAL_REPLY = "done with one call"

# The tool set of the Fire run that showed the duplicate: shell, the four file
# tools and the four background-session tools; web, http and subagents off.
RUN_TOOLS = {
    "shell": True,
    "file_read": True,
    "list_dir": True,
    "file_write": True,
    "file_edit": True,
    "shell_sessions": True,
    "web_search": False,
    "web_fetch": False,
    "http_request": False,
    "spawn_subagent": False,
}


def _definition_markers(entry: dict[str, Any]) -> list[str]:
    """Text that appears wherever a definition is serialized, in either JSON style."""
    params = entry["parameters"]
    return [
        json.dumps(params, ensure_ascii=True),
        json.dumps(params, separators=(",", ":"), ensure_ascii=True),
    ]


def _carries_definition(text: str, entry: dict[str, Any]) -> bool:
    return any(marker in text for marker in _definition_markers(entry))


def _surface(agent: Agent) -> list[dict[str, Any]]:
    surface = agent._execution_action_surface
    # Guard against a vacuous pass: the run's capability tools and the control
    # tools are all on the surface these tests check.
    names = {entry["name"] for entry in surface}
    assert {"shell", "shell_start", "agent_done", "agent_update_plan"} <= names
    return surface


def test_execution_payload_names_the_tools_but_carries_no_definitions(
    make_agent: AgentFactory,
) -> None:
    agent, _host = make_agent(
        llm=ScriptedLLM([]),
        agent_config={"llm": {"model": "fake/model", "api_key": "k"}, "tools": RUN_TOOLS},
    )
    surface = _surface(agent)

    messages = agent.build_execution_prompt(
        goal="g", plan={"steps": []}, history=[], activated_skills={}
    )
    user_content = messages[1]["content"]
    payload = json.loads(user_content)

    assert "tool_schemas" not in payload
    assert payload["enabled_tools"] == agent._tools.list_enabled()
    assert all(isinstance(name, str) for name in payload["enabled_tools"])
    carried = [entry["name"] for entry in surface if _carries_definition(user_content, entry)]
    assert carried == []


def _skills_root(tmp_skills_dir: Callable[[dict[str, str]], Path]) -> Path:
    return tmp_skills_dir({"demo": skill_md("demo")})


def _run_one_task(
    make_agent: AgentFactory,
    fake_provider: FakeProviderServer,
    skills_root: Path,
    *,
    structured_output: str,
    done_step: ProviderResponse,
) -> tuple[Agent, list[dict[str, Any]]]:
    fake_provider.script(
        [
            text_response(json.dumps({"steps": ["finish"], "referenced_skills": []})),
            done_step,
        ]
    )
    agent, host_transport = make_agent(
        skills_dir=skills_root,
        agent_config={
            "llm": fake_provider.llm_config(structured_output=structured_output),
            "tools": RUN_TOOLS,
        },
        max_iterations=3,
    )
    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(
        {
            "type": "task",
            "text": "finish in one call",
            "session_id": "sess-k2-35",
            "approval_mode": "auto",
        }
    )
    events = _collect_until_done(host_transport)
    worker.join(timeout=5.0)
    assert not worker.is_alive()
    return agent, events


def _collect_until_done(host_transport: InProcessTransport) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    while True:
        event = host_transport.receive(timeout_seconds=10.0)
        assert event is not None, "Timed out waiting for an agent event."
        events.append(event)
        if event["type"] == "done":
            return events


def _execution_request(fake_provider: FakeProviderServer) -> RecordedRequest:
    """Return the one execution request; the planning request precedes it."""
    requests = [request for request in fake_provider.requests if _is_execution(request)]
    assert len(requests) == 1
    return requests[0]


def _is_execution(request: RecordedRequest) -> bool:
    # In prompt mode the injected definitions message comes first, so look at
    # every system message, not only the first.
    return any(
        message.get("role") == "system"
        and str(message.get("content", "")).startswith(EXECUTION_SYSTEM_PROMPT)
        for message in request.messages
    )


def _user_payload(request: RecordedRequest) -> dict[str, Any]:
    payload = json.loads(request.last_message_content("user"))
    assert isinstance(payload, dict)
    return payload


def test_native_request_carries_every_definition_once(
    make_agent: AgentFactory,
    fake_provider: FakeProviderServer,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
) -> None:
    agent, events = _run_one_task(
        make_agent,
        fake_provider,
        _skills_root(tmp_skills_dir),
        structured_output="native",
        done_step=tool_call_response("agent_done", {"reply": FINAL_REPLY}),
    )
    assert events[-1]["reply"] == FINAL_REPLY
    surface = _surface(agent)
    request = _execution_request(fake_provider)

    tools = request.body["tools"]
    assert [tool["function"]["name"] for tool in tools] == [entry["name"] for entry in surface]
    for tool, entry in zip(tools, surface, strict=True):
        assert tool["function"]["parameters"] == entry["parameters"]
        assert tool["function"]["description"] == entry["description"]

    assert "tool_schemas" not in _user_payload(request)
    for message in request.messages:
        content = str(message.get("content", ""))
        carried = [entry["name"] for entry in surface if _carries_definition(content, entry)]
        assert carried == [], f"{message.get('role')} message repeats definitions"


def test_prompt_mode_request_carries_every_definition_once(
    make_agent: AgentFactory,
    fake_provider: FakeProviderServer,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
) -> None:
    agent, events = _run_one_task(
        make_agent,
        fake_provider,
        _skills_root(tmp_skills_dir),
        structured_output="prompt",
        done_step=text_response(json.dumps({"tool": "agent_done", "args": {"reply": FINAL_REPLY}})),
    )
    assert events[-1]["reply"] == FINAL_REPLY
    surface = _surface(agent)
    request = _execution_request(fake_provider)

    assert "tools" not in request.body
    assert "tool_schemas" not in _user_payload(request)
    for entry in surface:
        holders = [
            message.get("role")
            for message in request.messages
            if _carries_definition(str(message.get("content", "")), entry)
        ]
        assert holders == ["system"], f"{entry['name']} definition sent in {holders}"
