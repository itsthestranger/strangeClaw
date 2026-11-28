"""Regression tests for aborting planning on consecutive provider failures (K2.31).

The consecutive-failure stop for provider errors covered only the execution
loop. ``_planning_phase`` caught every non-overflow ``LLMRuntimeError``, emitted
an ``agent_decision_error`` observation, and asked again until the failures
reached ``loop.max_iterations``, then raised a plain ``AgentError`` that was
reported as a malformed decision ("Unable to continue: ..."). In a real Fire run
the configured model did not exist, every planning call came back as a 404, and
the guest printed the same ``agent_decision_error`` over and over (fifty times
was the configured limit) until the operator pressed Ctrl-C. A replan requested
mid-task fared worse: its plain ``AgentError`` escaped the execution loop and
ended the task as an "Internal error".

The rule these tests pin: planning follows the same rule as execution. The
third consecutive provider failure ends the task with a failed ``done`` naming
the provider's own message, after all three failures have been journalled, and
no further request is made. A plan the provider does return resets the count.
A context overflow keeps its own compact-once path and does not count as a
provider failure. Every place a plan is requested (the initial plan, the replan
after an unknown referenced skill, ``agent_replan``) ends the task the same way,
the persistent loop then takes the next task, and a child agent's failure
reaches its parent as a failed subagent outcome.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent.agent import (
    CONTEXT_OVERFLOW_REPLY,
    MAX_ITERATIONS_REPLY,
    OVERFLOW_COMPACTION_STATUS,
    SUMMARY_SYSTEM_PROMPT,
    Agent,
)
from agent.subagents import SubagentRunner
from agent.transport import InProcessTransport
from tests.conftest import AgentFactory
from tests.fake_provider import (
    FakeProviderServer,
    ProviderResponse,
    RecordedRequest,
    Step,
    error_response,
    overflow_error,
    text_response,
    tool_call_response,
)
from tests.fakes import FakeBrokerClient, skill_md

# The provider-side text the failed task's reply has to carry, so an operator
# reads the cause instead of a loop statistic.
MODEL_MISSING_MESSAGE = "The model `fake-model` does not exist or you do not have access to it."
FINAL_REPLY = "finished after the provider came back"
SUMMARY_TEXT = "COMPACTED-SUMMARY-SENTINEL: the earlier turns were folded here."

# The opening of the reply a task stopped by consecutive provider failures
# carries, whichever phase the failures happened in.
EXHAUSTED_REPLY_PREFIX = "The model provider failed 3 times in a row"

# High enough that ordinary threshold summarization never fires.
SUMMARY_THRESHOLD = 50
# High enough that build_execution_prompt never trims the tail.
TOKEN_BUDGET = 200_000
# The limit of the run that was observed failing. Far above the three failures
# under test: the stop must come from the consecutive rule, not from this cap.
MAX_ITERATIONS = 50


def model_not_found() -> ProviderResponse:
    """Build the 404 a provider returns when the configured model does not exist."""
    return error_response(
        404,
        MODEL_MISSING_MESSAGE,
        code="model_not_found",
        error_type="invalid_request_error",
    )


def _skills_root(tmp_skills_dir: Callable[[dict[str, str]], Path]) -> Path:
    return tmp_skills_dir({"demo": skill_md("demo")})


def _agent_config(fake_provider: FakeProviderServer) -> dict[str, Any]:
    return {
        "llm": fake_provider.llm_config(),
        "tools": {
            "shell": True,
            "web_search": False,
            "web_fetch": False,
            "http_request": False,
            "spawn_subagent": False,
        },
    }


def _plan(referenced_skills: list[str] | None = None) -> dict[str, Any]:
    return {
        "goal": "exercise provider failures while planning",
        "steps": ["act"],
        "referenced_skills": referenced_skills or [],
    }


def _plan_response(referenced_skills: list[str] | None = None) -> ProviderResponse:
    return text_response(json.dumps(_plan(referenced_skills)))


def _shell_event(command: str) -> dict[str, Any]:
    return {
        "type": "action",
        "tool": "shell",
        "args": {"command": command},
        "result": {"exit_code": 0, "stdout": command.split()[-1], "stderr": ""},
    }


def _task_event(
    text: str = "plan a task while the model is missing",
    *,
    state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A task with no plan by default, so it starts in the planning phase."""
    event: dict[str, Any] = {
        "type": "task",
        "text": text,
        "session_id": "sess-k2-31",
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


def _run(
    agent: Agent,
    host_transport: InProcessTransport,
    task_event: dict[str, Any],
) -> list[dict[str, Any]]:
    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(task_event)
    try:
        return _collect_until_done(host_transport)
    finally:
        worker.join(timeout=5.0)
        assert not worker.is_alive()


def _make(
    make_agent: AgentFactory,
    fake_provider: FakeProviderServer,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> tuple[Agent, InProcessTransport]:
    return make_agent(
        agent_config=_agent_config(fake_provider),
        skills_dir=_skills_root(tmp_skills_dir),
        broker=fake_broker,
        max_iterations=MAX_ITERATIONS,
        summary_threshold=SUMMARY_THRESHOLD,
        token_budget=TOKEN_BUDGET,
    )


def _runtime_error_actions(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        event
        for event in events
        if event.get("type") == "action"
        and event.get("tool") == "agent_decision_error"
        and event.get("args", {}).get("category") == "llm_runtime_error"
    ]


def _done_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [event for event in events if event.get("type") == "done"]


def _is_execution_request(request: RecordedRequest) -> bool:
    return "tools" in request.body


def _is_summary_request(request: RecordedRequest) -> bool:
    messages = request.messages
    return bool(messages) and messages[0].get("content") == SUMMARY_SYSTEM_PROMPT


def _status_messages(events: list[dict[str, Any]]) -> list[str]:
    return [
        str(event.get("content"))
        for event in events
        if event.get("type") == "message" and event.get("role") == "status"
    ]


def _assert_stopped_by_provider_failures(done: dict[str, Any]) -> None:
    """The reply the execution loop gives, not the iteration cap or an error net."""
    assert done["success"] is False
    reply = done["reply"]
    assert reply.startswith(EXHAUSTED_REPLY_PREFIX), reply
    assert MODEL_MISSING_MESSAGE in reply
    assert not reply.startswith(MAX_ITERATIONS_REPLY)


def test_three_planning_failures_end_the_task(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """Three failed plans, then one failed done -- not forty-seven more requests."""
    fake_provider.script([model_not_found(), model_not_found(), model_not_found()])
    agent, host_transport = _make(make_agent, fake_provider, tmp_skills_dir, fake_broker)

    events = _run(agent, host_transport, _task_event())

    dones = _done_events(events)
    assert len(dones) == 1
    _assert_stopped_by_provider_failures(dones[0])

    # Every failure is journalled, the third included, and the task ends right
    # after it: no decision-parse error is invented on the way out.
    kinds = [(event["type"], event.get("tool")) for event in events]
    assert kinds == [
        ("action", "agent_decision_error"),
        ("action", "agent_decision_error"),
        ("action", "agent_decision_error"),
        ("done", None),
    ]
    assert len(_runtime_error_actions(events)) == 3
    assert MODEL_MISSING_MESSAGE in _runtime_error_actions(events)[2]["result"]["stderr"]

    # Three planning requests and nothing after them.
    assert len(fake_provider.requests) == 3
    assert not any(_is_execution_request(request) for request in fake_provider.requests)


def test_a_plan_after_two_failures_resets_the_count_and_the_task_finishes(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """Only *consecutive* failures are terminal; a returned plan clears them.

    Two planning failures and then two execution failures are four in total,
    but the plan between them restarts the count, so the task still finishes.
    """
    fake_provider.script(
        [
            model_not_found(),
            model_not_found(),
            _plan_response(),
            model_not_found(),
            model_not_found(),
            tool_call_response("agent_done", {"reply": FINAL_REPLY}),
        ]
    )
    agent, host_transport = _make(make_agent, fake_provider, tmp_skills_dir, fake_broker)

    events = _run(agent, host_transport, _task_event())

    assert events[-1]["success"] is True
    assert events[-1]["reply"] == FINAL_REPLY
    assert len(_runtime_error_actions(events)) == 4
    assert len(fake_provider.requests) == 6


def test_a_recovered_planning_overflow_is_not_counted_as_a_provider_failure(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """Two failures, an overflow, a compaction, then a plan: the task goes on.

    Were the overflow counted with the provider failures, it would be the third
    in a row and end the task before the compaction ran.
    """
    fake_provider.script(
        [
            tool_call_response("agent_replan", {"feedback": "try another approach"}),
            model_not_found(),
            model_not_found(),
            overflow_error(),
            text_response(SUMMARY_TEXT),
            _plan_response(),
            tool_call_response("agent_done", {"reply": FINAL_REPLY}),
        ]
    )
    agent, host_transport = _make(make_agent, fake_provider, tmp_skills_dir, fake_broker)

    # A resumed plan with prior history, then a replan: the task's own history
    # gives a forced compaction something to fold. (A follow-up's carried
    # history is folded before its first planning call, so it cannot.)
    state = {
        "plan": _plan(),
        "history": [_shell_event(f"printf {word}") for word in ("one", "two", "three")],
        "summary": "",
    }
    events = _run(agent, host_transport, _task_event(state=state))

    assert events[-1]["success"] is True
    assert events[-1]["reply"] == FINAL_REPLY
    assert len(_runtime_error_actions(events)) == 2
    assert _status_messages(events) == [OVERFLOW_COMPACTION_STATUS]
    assert _is_summary_request(fake_provider.requests[4])
    assert len(fake_provider.requests) == 7


def test_an_unrecoverable_planning_overflow_keeps_its_own_reply(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """An overflow as the third failure in a row ends the task as an overflow.

    With nothing to compact, the overflow is terminal on its own path; it is not
    the third provider failure, so the reply is the overflow reply.
    """
    fake_provider.script([model_not_found(), model_not_found(), overflow_error()])
    agent, host_transport = _make(make_agent, fake_provider, tmp_skills_dir, fake_broker)

    events = _run(agent, host_transport, _task_event())

    dones = _done_events(events)
    assert len(dones) == 1
    assert dones[0]["success"] is False
    assert dones[0]["reply"] == CONTEXT_OVERFLOW_REPLY
    assert len(_runtime_error_actions(events)) == 2
    assert len(fake_provider.requests) == 3


def test_failures_while_replanning_for_an_unknown_skill_end_the_task(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """The replan after an unknown referenced skill stops on the same rule.

    It runs before the execution loop, so it is not reported as the malformed
    decision ("Unable to continue: ...") that a plain planning error was.
    """
    fake_provider.script(
        [
            _plan_response(["no-such-skill"]),
            model_not_found(),
            model_not_found(),
            model_not_found(),
        ]
    )
    agent, host_transport = _make(make_agent, fake_provider, tmp_skills_dir, fake_broker)

    events = _run(agent, host_transport, _task_event())

    dones = _done_events(events)
    assert len(dones) == 1
    _assert_stopped_by_provider_failures(dones[0])
    assert len(_runtime_error_actions(events)) == 3
    assert len(fake_provider.requests) == 4


def test_failures_while_replanning_mid_task_end_the_task(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """An ``agent_replan`` whose planning keeps failing stops on the same rule.

    That replan runs inside the execution loop, so the stop must be the
    provider-failure reply, not the "Internal error" net it used to fall into.
    """
    fake_provider.script(
        [
            tool_call_response("agent_replan", {"feedback": "try another approach"}),
            model_not_found(),
            model_not_found(),
            model_not_found(),
        ]
    )
    agent, host_transport = _make(make_agent, fake_provider, tmp_skills_dir, fake_broker)

    # A resumed plan skips the initial planning, so the replan is the only one.
    state = {"plan": _plan(), "history": [_shell_event("printf one")], "summary": ""}
    events = _run(agent, host_transport, _task_event(state=state))

    dones = _done_events(events)
    assert len(dones) == 1
    _assert_stopped_by_provider_failures(dones[0])
    assert len(_runtime_error_actions(events)) == 3
    assert len(fake_provider.requests) == 4


def test_the_persistent_loop_stops_the_task_and_takes_the_next_one(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """Fire parity: the guest loop ends the task, stays up, and waits.

    This is the shape of the run that was observed: the persistent guest loop
    planning against a missing model. It must end that task on its own and be
    ready for the next one, starting from a clean count.
    """
    fake_provider.script(
        [
            model_not_found(),
            model_not_found(),
            model_not_found(),
            _plan_response(),
            tool_call_response("agent_done", {"reply": FINAL_REPLY}),
        ]
    )
    agent, host_transport = _make(make_agent, fake_provider, tmp_skills_dir, fake_broker)

    worker = threading.Thread(target=agent.run_forever)
    worker.start()
    try:
        host_transport.send(_task_event("first task, model is missing"))
        first_events = _collect_until_done(host_transport)
        _assert_stopped_by_provider_failures(first_events[-1])
        assert worker.is_alive()

        host_transport.send(_task_event("second task, model is back"))
        second_events = _collect_until_done(host_transport)
        assert second_events[-1]["success"] is True
        assert second_events[-1]["reply"] == FINAL_REPLY
        assert _runtime_error_actions(second_events) == []
    finally:
        # Sent here rather than after the asserts, so a failing assert does not
        # leave the loop waiting for a task and the test process unable to exit.
        host_transport.send({"type": "stop"})
        worker.join(timeout=5.0)
        assert not worker.is_alive()

    assert len(fake_provider.requests) == 5


def test_a_child_agent_reports_a_planning_failure_to_its_parent(
    fake_provider: FakeProviderServer,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    tmp_path: Path,
) -> None:
    """A subagent plans through the same phase, so it stops on the same rule.

    Its failed done reaches the parent as ``child_failed`` carrying the
    provider's message, rather than as ``max_iterations`` or a ``timeout``.
    """
    steps: list[Step] = [model_not_found(), model_not_found(), model_not_found()]
    fake_provider.script(steps)

    runner = SubagentRunner(
        llm_runtime=fake_provider.client(),
        broker=None,
        skills_dir=str(_skills_root(tmp_skills_dir)),
        base_config={},
        parent_enabled_tools=["shell"],
        parent_session_id="sess-k2-31",
        output_root=str(tmp_path / "output" / "subagents"),
        limits={"max_iterations": MAX_ITERATIONS, "timeout_seconds": 600},
    )

    envelope = runner.run(
        {
            "task": "investigate while the model is missing",
            "context": "",
            "expected_output": "",
            "allowed_tools": ["shell"],
            "referenced_skills": [],
            "max_iterations": MAX_ITERATIONS,
            "timeout_seconds": 60,
        }
    )

    assert envelope["success"] is False
    assert envelope["status"] == "child_failed"
    assert envelope["reply"].startswith(EXHAUSTED_REPLY_PREFIX)
    assert MODEL_MISSING_MESSAGE in envelope["reply"]
    assert len(fake_provider.requests) == len(steps)
