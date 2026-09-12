"""Regression tests for aborting on consecutive provider failures (K2.27).

The execution loop treated every non-overflow ``LLMRuntimeError`` as transient:
it emitted an ``agent_decision_error`` action with
``category: llm_runtime_error``, appended it to history, and asked again on the
next iteration -- with no limit, no backoff, and no exit. That is right for a
blip and wrong for a standing failure. In a real run a provider's daily-quota
429 arrived mid-task and the loop recorded twenty-two identical errors in two
seconds until it ran out of iterations, then told the user it had "reached the
maximum iteration limit", hiding the quota error that actually stopped the work.

The rule these tests pin: consecutive provider failures are counted, any turn
the provider answers (a decision, or even a decision the loop cannot parse)
resets the count, and the third consecutive failure ends the task with a failed
``done`` naming the provider's own message. The third failure is still journalled
as an ``agent_decision_error``, and no further request is made for that task.
Single-task and persistent runs behave identically, and a child agent's failure
surfaces to its parent as a failed subagent outcome rather than a timeout.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent.agent import MAX_ITERATIONS_REPLY, Agent
from agent.subagents import SubagentRunner
from agent.transport import InProcessTransport
from tests.conftest import AgentFactory
from tests.fake_provider import (
    FakeProviderServer,
    ProviderResponse,
    Step,
    error_response,
    text_response,
    tool_call_response,
)
from tests.fakes import FakeBrokerClient, skill_md

# The provider-side text the failed task's reply has to carry, so an operator
# reads the cause instead of a loop statistic.
QUOTA_MESSAGE = "Daily quota exceeded for this API key"
FINAL_REPLY = "finished despite the blip"

# High enough that ordinary threshold summarization never fires.
SUMMARY_THRESHOLD = 50
# High enough that build_execution_prompt never trims the tail.
TOKEN_BUDGET = 200_000
# Far above the three failures under test: the point is that the loop stops on
# its own, long before the iteration budget would stop it.
MAX_ITERATIONS = 20


def quota_error() -> ProviderResponse:
    """Build the 429 a provider returns when an account's quota is exhausted."""
    return error_response(
        429,
        QUOTA_MESSAGE,
        code="insufficient_quota",
        error_type="rate_limit_error",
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


def _plan() -> dict[str, Any]:
    return {"goal": "exercise provider failures", "steps": ["act"], "referenced_skills": []}


def _shell_event(command: str) -> dict[str, Any]:
    return {
        "type": "action",
        "tool": "shell",
        "args": {"command": command},
        "result": {"exit_code": 0, "stdout": command.split()[-1], "stderr": ""},
    }


def _task_event(text: str = "keep working while the provider is down") -> dict[str, Any]:
    """A task that resumes a plan and history, so request counts are exact."""
    return {
        "type": "task",
        "text": text,
        "session_id": "sess-k2-27",
        "approval_mode": "auto",
        "state": {
            "plan": _plan(),
            "history": [_shell_event("printf one")],
            "summary": "",
        },
    }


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


def _runtime_error_actions(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        event
        for event in events
        if event.get("type") == "action"
        and event.get("tool") == "agent_decision_error"
        and event.get("args", {}).get("category") == "llm_runtime_error"
    ]


def test_three_consecutive_provider_failures_end_the_task(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """Three failures, then a failed done -- not seventeen more failures."""
    fake_provider.script([quota_error(), quota_error(), quota_error()])

    agent, host_transport = make_agent(
        agent_config=_agent_config(fake_provider),
        skills_dir=_skills_root(tmp_skills_dir),
        broker=fake_broker,
        max_iterations=MAX_ITERATIONS,
        summary_threshold=SUMMARY_THRESHOLD,
        token_budget=TOKEN_BUDGET,
    )

    events = _run(agent, host_transport, _task_event())

    done = events[-1]
    assert done["success"] is False
    # The reply names the provider's own error, not the iteration limit the old
    # behaviour eventually reported.
    assert QUOTA_MESSAGE in done["reply"]
    assert done["reply"] != MAX_ITERATIONS_REPLY

    # All three failures are journalled, the third one included, so the run's
    # history shows what happened rather than only its conclusion.
    assert len(_runtime_error_actions(events)) == 3

    # Nothing is asked of a provider that has already failed three times running.
    assert len(fake_provider.requests) == 3


def test_the_third_failure_is_emitted_before_the_task_ends(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """The terminating failure is an action event first and a done second."""
    fake_provider.script([quota_error(), quota_error(), quota_error()])

    agent, host_transport = make_agent(
        agent_config=_agent_config(fake_provider),
        skills_dir=_skills_root(tmp_skills_dir),
        broker=fake_broker,
        max_iterations=MAX_ITERATIONS,
        summary_threshold=SUMMARY_THRESHOLD,
        token_budget=TOKEN_BUDGET,
    )

    events = _run(agent, host_transport, _task_event())

    kinds = [(event["type"], event.get("tool")) for event in events]
    assert kinds == [
        ("action", "agent_decision_error"),
        ("action", "agent_decision_error"),
        ("action", "agent_decision_error"),
        ("done", None),
    ]
    assert QUOTA_MESSAGE in _runtime_error_actions(events)[2]["result"]["stderr"]


def test_a_turn_the_provider_answers_resets_the_count(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """Only *consecutive* failures are terminal; an answered turn clears them.

    Five turns carrying three failures in total still finish the task, because
    the count restarts at the decision in the middle. Were failures counted for
    the whole task, this run would stop on the last one instead.
    """
    fake_provider.script(
        [
            quota_error(),
            tool_call_response("shell", {"command": "printf two"}),
            quota_error(),
            quota_error(),
            tool_call_response("agent_done", {"reply": FINAL_REPLY}),
        ]
    )

    agent, host_transport = make_agent(
        agent_config=_agent_config(fake_provider),
        skills_dir=_skills_root(tmp_skills_dir),
        broker=fake_broker,
        max_iterations=MAX_ITERATIONS,
        summary_threshold=SUMMARY_THRESHOLD,
        token_budget=TOKEN_BUDGET,
    )

    events = _run(agent, host_transport, _task_event())

    assert events[-1]["success"] is True
    assert events[-1]["reply"] == FINAL_REPLY
    assert len(_runtime_error_actions(events)) == 3
    assert len(fake_provider.requests) == 5


def test_a_decision_the_loop_cannot_parse_also_resets_the_count(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """A malformed decision is the provider answering, so it is not a failure.

    Two provider failures around an unparseable answer leave the count at one,
    and the task goes on to finish.
    """
    fake_provider.script(
        [
            quota_error(),
            quota_error(),
            # A 200 the loop rejects as a decision: the provider is reachable.
            text_response("here is some prose instead of a tool call"),
            quota_error(),
            quota_error(),
            tool_call_response("agent_done", {"reply": FINAL_REPLY}),
        ]
    )

    agent, host_transport = make_agent(
        agent_config=_agent_config(fake_provider),
        skills_dir=_skills_root(tmp_skills_dir),
        broker=fake_broker,
        max_iterations=MAX_ITERATIONS,
        summary_threshold=SUMMARY_THRESHOLD,
        token_budget=TOKEN_BUDGET,
    )

    events = _run(agent, host_transport, _task_event())

    assert events[-1]["success"] is True
    assert events[-1]["reply"] == FINAL_REPLY
    assert len(_runtime_error_actions(events)) == 4
    assert len(fake_provider.requests) == 6


def test_the_persistent_loop_stops_the_task_and_takes_the_next_one(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """Fire parity: the guest loop ends the task, stays up, and waits.

    The failed task must leave the loop the same way an unrecoverable overflow
    does -- with a done event and control back in ``run_forever`` -- and the next
    task must start from a clean count rather than the spent one.
    """
    fake_provider.script(
        [
            quota_error(),
            quota_error(),
            quota_error(),
            tool_call_response("agent_done", {"reply": FINAL_REPLY}),
        ]
    )

    agent, host_transport = make_agent(
        agent_config=_agent_config(fake_provider),
        skills_dir=_skills_root(tmp_skills_dir),
        broker=fake_broker,
        max_iterations=MAX_ITERATIONS,
        summary_threshold=SUMMARY_THRESHOLD,
        token_budget=TOKEN_BUDGET,
    )

    worker = threading.Thread(target=agent.run_forever)
    worker.start()
    try:
        host_transport.send(_task_event("first task, provider is down"))
        first_events = _collect_until_done(host_transport)
        assert first_events[-1]["success"] is False
        assert QUOTA_MESSAGE in first_events[-1]["reply"]
        assert worker.is_alive()

        host_transport.send(_task_event("second task, provider is back"))
        second_events = _collect_until_done(host_transport)
        assert second_events[-1]["success"] is True
        assert second_events[-1]["reply"] == FINAL_REPLY
        assert _runtime_error_actions(second_events) == []

        host_transport.send({"type": "stop"})
    finally:
        worker.join(timeout=5.0)
        assert not worker.is_alive()

    assert len(fake_provider.requests) == 4


def test_a_child_agent_reports_the_provider_failure_to_its_parent(
    fake_provider: FakeProviderServer,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    tmp_path: Path,
) -> None:
    """A subagent reuses the loop, so its outcome must read as a child failure.

    Ending the child's task with a failed done (rather than letting it run out of
    iterations, or returning no done at all) is what makes the parent see
    ``child_failed`` with the provider's message, instead of ``max_iterations``
    or a spurious ``timeout``.
    """
    steps: list[Step] = [
        text_response(json.dumps(_plan())),
        quota_error(),
        quota_error(),
        quota_error(),
    ]
    fake_provider.script(steps)

    runner = SubagentRunner(
        llm_runtime=fake_provider.client(),
        broker=None,
        skills_dir=str(_skills_root(tmp_skills_dir)),
        base_config={},
        parent_enabled_tools=["shell"],
        parent_session_id="sess-k2-27",
        output_root=str(tmp_path / "output" / "subagents"),
        limits={"max_iterations": MAX_ITERATIONS, "timeout_seconds": 600},
    )

    envelope = runner.run(
        {
            "task": "investigate while the provider is down",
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
    assert QUOTA_MESSAGE in envelope["reply"]
    assert len(fake_provider.requests) == len(steps)
