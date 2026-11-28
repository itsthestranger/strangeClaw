"""Regression tests for the boundary between a follow-up task and earlier ones (K2.36).

A CLI or Telegram session sends every new task the previous task's state, with
the plan dropped so the new task re-plans (``state_for_follow_up``).
``_resume_context`` loaded that state's raw history as if it were the new
task's own, so ``recent_history`` mixed earlier tasks' entries with the current
task's, with nothing marking where one ended. In a real Fire session, by the
fourth task the visible history was a wall of identical calls from earlier
tasks, and the summary's ``## Goal`` section listed the earlier tasks' goals as
if they were still the goal.

The rules pinned here: a follow-up task (carried state, no plan) folds every
carried raw entry the summary does not already cover into the summary, with the
existing summarizer, before its first planning or execution call. The
summarizer is told the current goal, and the earlier task's goal as earlier
work. The task's first execution prompt then carries none of the earlier raw
entries, its own entries appear as they happen, and its done state hands on only
its own entries, so the next follow-up does not fold the same ones twice. A
first task, and a resumed state that still carries its plan, make no extra
summarizer call. If the fold's provider call fails, the consecutive-failure
rule applies: the third failure in a row ends the task before planning, a
context overflow ends it at once, and the done state hands the carried history
and summary back unchanged, so the next task retries the fold instead of losing
or replaying those entries.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from adapters.session_persistence import state_for_follow_up
from agent.agent import (
    CONTEXT_OVERFLOW_REPLY,
    EXECUTION_SYSTEM_PROMPT,
    PLANNING_SYSTEM_PROMPT,
    SUMMARY_SYSTEM_PROMPT,
    SUMMARY_UPDATE_SYSTEM_PROMPT,
    Agent,
)
from agent.llm_types import LLMResponse, ToolCall
from agent.transport import InProcessTransport
from tests.conftest import AgentFactory
from tests.fake_provider import (
    FakeProviderServer,
    ProviderResponse,
    RecordedRequest,
    error_response,
    overflow_error,
    text_response,
    tool_call_response,
)
from tests.fakes import ScriptedLLM, skill_md

EARLIER_GOAL = "list the files in the workspace"
CURRENT_GOAL = "now delete the log files you found"
FOLD_SUMMARY = "## Goal\n- FOLD-SUMMARY-SENTINEL"
CARRIED_SUMMARY = "## Goal\n- CARRIED-SUMMARY-SENTINEL"
# Distinctive text in every carried entry, so a leak into a prompt is visible.
EARLIER_MARKER = "earlier-task-step"

SUMMARY_PROMPTS = (SUMMARY_SYSTEM_PROMPT, SUMMARY_UPDATE_SYSTEM_PROMPT)


def _shell(word: str) -> LLMResponse:
    return LLMResponse(text="", action=ToolCall(tool="shell", args={"command": f"printf {word}"}))


def _done(reply: str) -> LLMResponse:
    return LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": reply}))


def _plan_response() -> LLMResponse:
    return LLMResponse(text=json.dumps({"steps": ["act"], "referenced_skills": []}), action=None)


def _carried_entry(idx: int) -> dict[str, Any]:
    command = f"printf {EARLIER_MARKER}-{idx}"
    return {
        "type": "action",
        "tool": "shell",
        "args": {"command": command},
        "result": {"exit_code": 0, "stdout": f"{EARLIER_MARKER}-{idx}", "stderr": ""},
    }


def _task(text: str, state: dict[str, Any] | None = None) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "task",
        "text": text,
        "session_id": "sess-k2-36",
        "approval_mode": "auto",
    }
    if state is not None:
        event["state"] = state
    return event


def _collect_until_done(host_transport: InProcessTransport) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    while True:
        event = host_transport.receive(timeout_seconds=10.0)
        assert event is not None, "Timed out waiting for an agent event."
        events.append(event)
        if event["type"] == "done":
            return events


def _run_one(
    agent: Agent, host_transport: InProcessTransport, task: dict[str, Any]
) -> list[dict[str, Any]]:
    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(task)
    try:
        return _collect_until_done(host_transport)
    finally:
        worker.join(timeout=5.0)
        assert not worker.is_alive()


def _kind(call: dict[str, Any]) -> str:
    system = call["messages"][0]["content"]
    if system in SUMMARY_PROMPTS:
        return "summary"
    if system == PLANNING_SYSTEM_PROMPT:
        return "plan"
    assert call["action_schema"] is not None
    return "execution"


def _execution_payloads(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        json.loads(call["messages"][1]["content"]) for call in calls if _kind(call) == "execution"
    ]


def test_follow_up_starts_with_only_its_own_raw_history(make_agent: AgentFactory) -> None:
    """Two tasks through one persistent agent, the way a Fire session runs them.

    The second task gets the first task's done state through the same
    ``state_for_follow_up`` the CLI and the coordinator use. Its first
    execution prompt must hold none of the first task's entries raw, the
    summarizer must have been given those entries with the current goal, and
    the second task's own step must then appear.
    """
    scripted = ScriptedLLM(
        [
            # First task: plan, two steps, done.
            _plan_response(),
            _shell(f"{EARLIER_MARKER}-1"),
            _shell(f"{EARLIER_MARKER}-2"),
            _done("first done"),
            # Second task: the fold, then plan, one step, done.
            LLMResponse(text=FOLD_SUMMARY, action=None),
            _plan_response(),
            _shell("current-step"),
            _done("second done"),
        ]
    )
    agent, host_transport = make_agent(llm=scripted, summary_threshold=10, max_iterations=10)
    worker = threading.Thread(target=agent.run_forever)
    worker.start()
    try:
        host_transport.send(_task(EARLIER_GOAL))
        first_done = _collect_until_done(host_transport)[-1]
        calls_before_follow_up = len(scripted.calls)
        host_transport.send(_task(CURRENT_GOAL, state_for_follow_up(first_done["state"])))
        second_done = _collect_until_done(host_transport)[-1]
        host_transport.send({"type": "stop"})
    finally:
        worker.join(timeout=5.0)
        assert not worker.is_alive()

    assert first_done["reply"] == "first done"
    assert second_done["reply"] == "second done"
    carried = first_done["state"]["history"]
    assert len(carried) == 2

    follow_up_calls = scripted.calls[calls_before_follow_up:]
    assert [_kind(call) for call in follow_up_calls] == [
        "summary",
        "plan",
        "execution",
        "execution",
    ]

    fold_input = json.loads(follow_up_calls[0]["messages"][1]["content"])
    assert follow_up_calls[0]["messages"][0]["content"] == SUMMARY_SYSTEM_PROMPT
    assert fold_input["new_events"] == carried
    assert fold_input["current_goal"] == CURRENT_GOAL
    assert fold_input["earlier_goal"] == EARLIER_GOAL

    first_prompt, second_prompt = _execution_payloads(follow_up_calls)
    assert first_prompt["goal"] == CURRENT_GOAL
    assert first_prompt["recent_history"] == []
    assert first_prompt["history_summary"] == FOLD_SUMMARY
    assert EARLIER_MARKER not in json.dumps(first_prompt)

    own = second_prompt["recent_history"]
    assert [entry["args"]["command"] for entry in own] == ["printf current-step"]
    assert EARLIER_MARKER not in json.dumps(own)

    # The done state hands on this task's entries only: the carried ones are in
    # the summary, and the next follow-up must not fold them a second time.
    assert second_done["state"]["summary"] == FOLD_SUMMARY
    assert [entry["args"]["command"] for entry in second_done["state"]["history"]] == [
        "printf current-step"
    ]


def test_fold_covers_only_what_the_carried_summary_does_not(make_agent: AgentFactory) -> None:
    """With a carried summary, only the raw tail beyond it is folded, as an update.

    ``summary_threshold`` entries stayed raw at the end of the earlier task;
    everything before them is already in the summary and must not be folded
    twice.
    """
    carried = [_carried_entry(idx) for idx in range(14)]
    scripted = ScriptedLLM(
        [LLMResponse(text=FOLD_SUMMARY, action=None), _plan_response(), _done("finished")]
    )
    agent, host_transport = make_agent(llm=scripted, summary_threshold=10, max_iterations=5)
    state = {"goal": EARLIER_GOAL, "history": carried, "summary": CARRIED_SUMMARY}

    events = _run_one(agent, host_transport, _task(CURRENT_GOAL, state))

    assert events[-1]["reply"] == "finished"
    fold_call = scripted.calls[0]
    assert fold_call["messages"][0]["content"] == SUMMARY_UPDATE_SYSTEM_PROMPT
    fold_input = json.loads(fold_call["messages"][1]["content"])
    assert fold_input["previous_summary"] == CARRIED_SUMMARY
    assert fold_input["new_events"] == carried[4:]
    assert fold_input["current_goal"] == CURRENT_GOAL

    (prompt,) = _execution_payloads(scripted.calls)
    assert prompt["recent_history"] == []
    assert prompt["history_summary"] == FOLD_SUMMARY


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(None, id="first-task"),
        pytest.param({"goal": EARLIER_GOAL, "history": [], "summary": ""}, id="nothing-carried"),
        pytest.param(
            {"goal": EARLIER_GOAL, "history": [], "summary": CARRIED_SUMMARY},
            id="summary-only",
        ),
    ],
)
def test_a_task_with_nothing_to_fold_makes_no_summarizer_call(
    make_agent: AgentFactory, state: dict[str, Any] | None
) -> None:
    scripted = ScriptedLLM([_plan_response(), _done("finished")])
    agent, host_transport = make_agent(llm=scripted, summary_threshold=10, max_iterations=5)

    events = _run_one(agent, host_transport, _task(CURRENT_GOAL, state))

    assert events[-1]["reply"] == "finished"
    assert [_kind(call) for call in scripted.calls] == ["plan", "execution"]
    (prompt,) = _execution_payloads(scripted.calls)
    assert prompt["recent_history"] == []


def test_a_resumed_state_with_its_plan_is_not_a_follow_up(make_agent: AgentFactory) -> None:
    """A state that still carries its plan continues that task: no fold, history raw."""
    carried = [_carried_entry(idx) for idx in range(3)]
    scripted = ScriptedLLM([_done("finished")])
    agent, host_transport = make_agent(llm=scripted, summary_threshold=10, max_iterations=5)
    state = {
        "goal": CURRENT_GOAL,
        "plan": {"steps": ["act"], "referenced_skills": []},
        "history": carried,
        "summary": "",
    }

    events = _run_one(agent, host_transport, _task(CURRENT_GOAL, state))

    assert events[-1]["reply"] == "finished"
    assert [_kind(call) for call in scripted.calls] == ["execution"]
    (prompt,) = _execution_payloads(scripted.calls)
    assert prompt["recent_history"] == carried


def test_in_task_summaries_are_told_the_current_goal(make_agent: AgentFactory) -> None:
    scripted = ScriptedLLM(
        [
            _plan_response(),
            _shell("one"),
            _shell("two"),
            LLMResponse(text=FOLD_SUMMARY, action=None),
            _done("finished"),
        ]
    )
    agent, host_transport = make_agent(llm=scripted, summary_threshold=1, max_iterations=5)

    events = _run_one(agent, host_transport, _task(CURRENT_GOAL))

    assert events[-1]["reply"] == "finished"
    (summary_call,) = [call for call in scripted.calls if _kind(call) == "summary"]
    summary_input = json.loads(summary_call["messages"][1]["content"])
    assert summary_input["current_goal"] == CURRENT_GOAL
    # Not a fold: these are the task's own steps, so no earlier goal is named.
    assert "earlier_goal" not in summary_input


def test_summary_prompts_and_execution_prompt_state_the_boundary() -> None:
    for prompt in SUMMARY_PROMPTS:
        assert "current_goal" in prompt
        assert "earlier_goal" in prompt
    assert "only task to work on now" in EXECUTION_SYSTEM_PROMPT
    assert "recent_history holds this task's steps only" in EXECUTION_SYSTEM_PROMPT


# -- the fold's provider call failing ------------------------------------------

MODEL_MISSING_MESSAGE = "The model `fake-model` does not exist or you do not have access to it."


def _model_not_found() -> ProviderResponse:
    return error_response(
        404, MODEL_MISSING_MESSAGE, code="model_not_found", error_type="invalid_request_error"
    )


def _provider_agent(
    make_agent: AgentFactory,
    fake_provider: FakeProviderServer,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
) -> tuple[Agent, InProcessTransport]:
    return make_agent(
        agent_config={
            "llm": fake_provider.llm_config(),
            "tools": {
                "shell": True,
                "web_search": False,
                "web_fetch": False,
                "http_request": False,
                "spawn_subagent": False,
            },
        },
        skills_dir=tmp_skills_dir({"demo": skill_md("demo")}),
        max_iterations=50,
        summary_threshold=10,
    )


def _carried_state() -> dict[str, Any]:
    return {
        "goal": EARLIER_GOAL,
        "history": [_carried_entry(idx) for idx in range(3)],
        "summary": CARRIED_SUMMARY,
    }


def _is_summary_request(request: RecordedRequest) -> bool:
    return bool(request.messages) and request.messages[0].get("content") in SUMMARY_PROMPTS


def _runtime_error_actions(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        event
        for event in events
        if event.get("type") == "action"
        and event.get("args", {}).get("category") == "llm_runtime_error"
    ]


def test_three_fold_failures_stop_the_task_before_planning_and_keep_the_state(
    make_agent: AgentFactory,
    fake_provider: FakeProviderServer,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
) -> None:
    fake_provider.script([_model_not_found(), _model_not_found(), _model_not_found()])
    agent, host_transport = _provider_agent(make_agent, fake_provider, tmp_skills_dir)
    state = _carried_state()

    events = _run_one(agent, host_transport, _task(CURRENT_GOAL, state))

    done = events[-1]
    assert done["success"] is False
    assert done["reply"].startswith("The model provider failed 3 times in a row")
    assert MODEL_MISSING_MESSAGE in done["reply"]
    # Every attempt was the fold; planning never ran.
    assert len(fake_provider.requests) == 3
    assert all(_is_summary_request(request) for request in fake_provider.requests)
    # Each failure is journalled, but none joins the history the next task gets.
    assert len(_runtime_error_actions(events)) == 3
    assert done["state"]["history"] == state["history"]
    assert done["state"]["summary"] == CARRIED_SUMMARY
    assert done["state"]["goal"] == CURRENT_GOAL


def test_a_fold_that_succeeds_on_retry_carries_on_with_no_earlier_raw_entries(
    make_agent: AgentFactory,
    fake_provider: FakeProviderServer,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
) -> None:
    fake_provider.script(
        [
            _model_not_found(),
            text_response(FOLD_SUMMARY),
            text_response(json.dumps({"steps": ["act"], "referenced_skills": []})),
            tool_call_response("agent_done", {"reply": "finished"}),
        ]
    )
    agent, host_transport = _provider_agent(make_agent, fake_provider, tmp_skills_dir)

    events = _run_one(agent, host_transport, _task(CURRENT_GOAL, _carried_state()))

    assert events[-1]["success"] is True
    assert len(_runtime_error_actions(events)) == 1
    execution = fake_provider.requests[3]
    payload = json.loads(execution.last_message_content("user"))
    assert payload["recent_history"] == []
    assert payload["history_summary"] == FOLD_SUMMARY


def test_a_fold_overflow_ends_the_task_at_once_and_keeps_the_state(
    make_agent: AgentFactory,
    fake_provider: FakeProviderServer,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
) -> None:
    fake_provider.script([overflow_error()])
    agent, host_transport = _provider_agent(make_agent, fake_provider, tmp_skills_dir)
    state = _carried_state()

    events = _run_one(agent, host_transport, _task(CURRENT_GOAL, state))

    done = events[-1]
    assert done["success"] is False
    assert done["reply"] == CONTEXT_OVERFLOW_REPLY
    assert len(fake_provider.requests) == 1
    assert _runtime_error_actions(events) == []
    assert done["state"]["history"] == state["history"]
    assert done["state"]["summary"] == CARRIED_SUMMARY
