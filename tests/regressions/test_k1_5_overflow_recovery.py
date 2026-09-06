"""Regression tests for context-overflow recovery (K1.5).

Before this change the agent had no overflow recovery at all, and both execution
modes got it wrong in opposite directions.

In Yolo, ``LLMClient.complete`` let provider exceptions propagate raw. The loop's
decision path catches ``LLMRuntimeError``, so a ``ContextWindowExceededError``
sailed past it into ``_run_task_guarded`` and the task died as "Internal error" --
a hard kill on a run that was one compaction away from continuing, reported as a
bug in the runtime rather than as a context that got too big.

In Fire, the host service flattened every failure into a generic
``LLMRuntimeError``, which the loop dutifully appended to history as an
``llm_runtime_error`` observation and then retried -- with a context that was now
*larger* by exactly that observation. That is a livelock: every remaining
iteration is spent re-sending a prompt that cannot fit, until ``max_iterations``
runs out. Both behaviours are wrong, and neither is a compaction.

The rule these tests pin: an overflow is classified distinctly from every other
provider failure, it triggers exactly one forced compaction and exactly one retry
*within the same iteration*, the failed attempt leaves nothing behind in history,
and a second consecutive overflow stops the task with its own clear reply instead
of burning the iteration budget. The classification survives the Fire host-service
round trip, and a non-overflow failure still follows the old observe-and-continue
path.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent.agent import (
    CONTEXT_OVERFLOW_REPLY,
    OVERFLOW_COMPACTION_STATUS,
    SUMMARY_SYSTEM_PROMPT,
    Agent,
)
from agent.broker_client import BrokerClient
from agent.llm import LLMClient
from agent.llm_proxy import LLMProxyRuntime
from agent.transport import InProcessTransport
from sandbox.host_services import HostServiceServer
from sandbox.llm_service import LLMService
from tests.conftest import AgentFactory
from tests.fake_provider import (
    FakeProviderServer,
    RecordedRequest,
    Step,
    overflow_error,
    server_error,
    text_response,
    tool_call_response,
)
from tests.fakes import FakeBrokerClient, skill_md

# Distinctive enough to be located inside a serialized prompt payload.
SUMMARY_TEXT = "COMPACTED-SUMMARY-SENTINEL: the earlier turns were folded here."
FINAL_REPLY = "finished after compaction"

# High enough that ordinary threshold summarization never fires, so any
# summarization request these tests observe is the forced one.
SUMMARY_THRESHOLD = 50
# High enough that build_execution_prompt never trims the tail it is asserting on.
TOKEN_BUDGET = 200_000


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
    return {"goal": "exercise overflow recovery", "steps": ["act"], "referenced_skills": []}


def _shell_event(command: str) -> dict[str, Any]:
    """One prior `shell` action event, shaped exactly as the loop records it."""
    return {
        "type": "action",
        "tool": "shell",
        "args": {"command": command},
        "result": {"exit_code": 0, "stdout": command.split()[-1], "stderr": ""},
    }


def _prior_history() -> list[dict[str, Any]]:
    """Three prior turns: enough that a forced compaction has something to fold.

    A forced compaction keeps the last two events raw, so a history of one or two
    events has nothing left to give and is the terminal case by construction.
    """
    return [_shell_event(f"printf {word}") for word in ("one", "two", "three")]


def _task_event(state: dict[str, Any] | None = None) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "task",
        "text": "keep working until the context is too large",
        "session_id": "sess-k1-5",
        "approval_mode": "auto",
    }
    if state is not None:
        event["state"] = state
    return event


def _resumed_state() -> dict[str, Any]:
    """Task state that skips planning, so request counts are exact."""
    return {"plan": _plan(), "history": _prior_history(), "summary": ""}


def _run(
    agent: Agent,
    host_transport: InProcessTransport,
    task_event: dict[str, Any],
) -> list[dict[str, Any]]:
    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(task_event)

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


def _is_summary_request(request: RecordedRequest) -> bool:
    messages = request.messages
    return bool(messages) and messages[0].get("content") == SUMMARY_SYSTEM_PROMPT


def _is_execution_request(request: RecordedRequest) -> bool:
    return "tools" in request.body


def _status_messages(events: list[dict[str, Any]]) -> list[str]:
    return [
        str(event.get("content"))
        for event in events
        if event.get("type") == "message" and event.get("role") == "status"
    ]


def _runtime_error_actions(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        event
        for event in events
        if event.get("type") == "action"
        and event.get("args", {}).get("category") == "llm_runtime_error"
    ]


def test_overflow_on_an_execution_turn_compacts_and_retries_once(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """The whole recovery, driven through a real ``LLMClient`` over HTTP.

    History is built by really running three ``shell`` turns rather than resumed
    from task state, so the events the compaction folds are ones this loop
    produced.
    """
    steps: list[Step] = [
        text_response(json.dumps(_plan())),
        tool_call_response("shell", {"command": "printf one"}),
        tool_call_response("shell", {"command": "printf two"}),
        tool_call_response("shell", {"command": "printf three"}),
        overflow_error(),
        text_response(SUMMARY_TEXT),
        tool_call_response("agent_done", {"reply": FINAL_REPLY}),
    ]
    fake_provider.script(steps)

    agent, host_transport = make_agent(
        agent_config=_agent_config(fake_provider),
        skills_dir=_skills_root(tmp_skills_dir),
        broker=fake_broker,
        max_iterations=6,
        summary_threshold=SUMMARY_THRESHOLD,
        token_budget=TOKEN_BUDGET,
    )

    events = _run(agent, host_transport, _task_event())

    done = events[-1]
    assert done["success"] is True
    assert done["reply"] == FINAL_REPLY

    # Overflow, then exactly one summarization, then the retried decision.
    requests = fake_provider.requests
    assert len(requests) == len(steps)
    assert _is_execution_request(requests[4])
    assert _is_summary_request(requests[5])
    assert _is_execution_request(requests[6])
    assert [index for index, req in enumerate(requests) if _is_summary_request(req)] == [5]

    # The user is told why the run suddenly lost detail.
    assert OVERFLOW_COMPACTION_STATUS in _status_messages(events)

    # The failed attempt left nothing behind: recording it would grow the very
    # context that just overflowed.
    assert _runtime_error_actions(events) == []

    retried_payload = requests[6].last_message_content("user")
    assert SUMMARY_TEXT in retried_payload
    # The folded turn is represented by the summary, not also carried raw...
    assert "printf one" not in retried_payload
    # ...while the raw tail the next decision reasons from survives.
    assert "printf two" in retried_payload
    assert "printf three" in retried_payload


def test_a_second_consecutive_overflow_stops_the_task_with_its_own_reply(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """One compaction, one retry, then stop -- not a compaction loop."""
    fake_provider.script([overflow_error(), text_response(SUMMARY_TEXT), overflow_error()])

    agent, host_transport = make_agent(
        agent_config=_agent_config(fake_provider),
        skills_dir=_skills_root(tmp_skills_dir),
        broker=fake_broker,
        max_iterations=5,
        summary_threshold=SUMMARY_THRESHOLD,
        token_budget=TOKEN_BUDGET,
    )

    events = _run(agent, host_transport, _task_event(_resumed_state()))

    done = events[-1]
    assert done["success"] is False
    assert done["reply"] == CONTEXT_OVERFLOW_REPLY

    # Overflow, summary, overflow -- and nothing after it. The four remaining
    # iterations are not spent re-sending a prompt that cannot fit.
    requests = fake_provider.requests
    assert len(requests) == 3
    assert [index for index, req in enumerate(requests) if _is_summary_request(req)] == [1]
    assert _runtime_error_actions(events) == []


def test_the_retry_does_not_consume_an_iteration(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """With a budget of exactly one turn, the recovered turn still finishes.

    The retry runs inside the same ``_choose_next_decision`` call, so an overflow
    cannot cost the run a turn it never got a decision from. Were the retry a
    fresh iteration, this task would end on ``MAX_ITERATIONS_REPLY`` instead.
    """
    fake_provider.script(
        [
            overflow_error(),
            text_response(SUMMARY_TEXT),
            tool_call_response("agent_done", {"reply": FINAL_REPLY}),
        ]
    )

    agent, host_transport = make_agent(
        agent_config=_agent_config(fake_provider),
        skills_dir=_skills_root(tmp_skills_dir),
        broker=fake_broker,
        max_iterations=1,
        summary_threshold=SUMMARY_THRESHOLD,
        token_budget=TOKEN_BUDGET,
    )

    events = _run(agent, host_transport, _task_event(_resumed_state()))

    assert events[-1]["success"] is True
    assert events[-1]["reply"] == FINAL_REPLY
    assert len(fake_provider.requests) == 3


def test_overflow_during_planning_with_no_history_is_terminal_immediately(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """Nothing to compact means nothing to retry, so the task stops at once.

    ``_planning_phase`` loops on a generic ``LLMRuntimeError``; an overflow must
    not join that loop, because every pass would re-send the same oversized
    prompt.
    """
    fake_provider.script([overflow_error()])

    agent, host_transport = make_agent(
        agent_config=_agent_config(fake_provider),
        skills_dir=_skills_root(tmp_skills_dir),
        broker=fake_broker,
        max_iterations=5,
        summary_threshold=SUMMARY_THRESHOLD,
        token_budget=TOKEN_BUDGET,
    )

    events = _run(agent, host_transport, _task_event())

    done = events[-1]
    assert done["success"] is False
    assert done["reply"] == CONTEXT_OVERFLOW_REPLY
    assert len(fake_provider.requests) == 1
    # No compaction was claimed, because none was possible.
    assert _status_messages(events) == []
    assert _runtime_error_actions(events) == []


def test_a_non_overflow_provider_failure_still_observes_and_continues(
    fake_provider: FakeProviderServer,
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
    fake_broker: FakeBrokerClient,
) -> None:
    """The old recovery path is unchanged for everything that is not an overflow.

    A transient failure is worth retrying as-is, so it stays an observation and
    costs one iteration; no compaction is triggered on the way.
    """
    fake_provider.script([server_error(), tool_call_response("agent_done", {"reply": FINAL_REPLY})])

    agent, host_transport = make_agent(
        agent_config=_agent_config(fake_provider),
        skills_dir=_skills_root(tmp_skills_dir),
        broker=fake_broker,
        max_iterations=5,
        summary_threshold=SUMMARY_THRESHOLD,
        token_budget=TOKEN_BUDGET,
    )

    events = _run(agent, host_transport, _task_event(_resumed_state()))

    assert events[-1]["success"] is True
    assert events[-1]["reply"] == FINAL_REPLY
    assert len(_runtime_error_actions(events)) == 1
    assert _status_messages(events) == []
    assert len(fake_provider.requests) == 2
    assert not any(_is_summary_request(request) for request in fake_provider.requests)


def test_overflow_recovery_survives_the_fire_host_service_round_trip(
    fake_provider: FakeProviderServer,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
) -> None:
    """Fire parity: the guest recovers through the proxy, not just in-process.

    The exception is raised host-side by ``LLMClient``, flattened to a string by
    ``LLMService``, and rebuilt guest-side by ``LLMProxyRuntime`` from the
    envelope's ``error_kind``. If that one bit did not cross, the guest would fall
    back to appending an observation and retrying -- the original livelock.
    """
    fake_provider.script(
        [
            overflow_error(),
            text_response(SUMMARY_TEXT),
            tool_call_response("agent_done", {"reply": FINAL_REPLY}),
        ]
    )

    host_config = {"llm": fake_provider.llm_config()}
    server = HostServiceServer()
    server.register(
        "llm",
        LLMService(
            host_config,
            llm_client=LLMClient.from_config(fake_provider.llm_config()),
        ).handle,
    )

    host_transport, agent_transport = InProcessTransport.pair()
    broker = BrokerClient(server)
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root(tmp_skills_dir)),
        agent_config={"host_services": {"llm_timeout_seconds": 120}},
        llm_runtime=LLMProxyRuntime(broker),
        max_iterations=5,
        summary_threshold=SUMMARY_THRESHOLD,
        token_budget=TOKEN_BUDGET,
    )

    events = _run(agent, host_transport, _task_event(_resumed_state()))

    assert events[-1]["success"] is True
    assert events[-1]["reply"] == FINAL_REPLY
    assert OVERFLOW_COMPACTION_STATUS in _status_messages(events)
    assert _runtime_error_actions(events) == []

    requests = fake_provider.requests
    assert len(requests) == 3
    assert [index for index, req in enumerate(requests) if _is_summary_request(req)] == [1]
    assert SUMMARY_TEXT in requests[2].last_message_content("user")
