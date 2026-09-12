"""Regression tests for naming the cause when the loop hits its cap (K2.29).

A run that exhausted ``max_iterations`` said only "I reached the maximum
iteration limit before finishing. Please clarify the goal or constraints." --
the same sentence whether the model had been repeating one identical call for
twenty turns or had not returned a usable decision at all. In a real run the
last twenty-two iterations before the cap were the same ``shell`` call with
identical arguments, and the operator was told nothing about it: the reply named
the guard that stopped the run instead of the behaviour that burned it.

The rule these tests pin: the cap message is diagnosed from the tail of the
execution history and appended to the existing text, never substituted for it.
Three trailing actions that are the same tool with the same args are reported as
a stuck loop; three trailing turns that produced no valid decision are reported
as such with the last error quoted and bounded; anything else keeps the plain
message. The interactive clarification and the non-interactive ``done`` reply
carry the same cause, and because the cause is appended, the subagent runner
still recognizes the reply as its ``max_iterations`` outcome.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from agent.agent import (
    MAX_ITERATIONS_CLARIFICATION,
    MAX_ITERATIONS_REPLY,
    Agent,
    _iteration_cap_reason,
)
from agent.llm_types import LLMResponse, ToolCall
from agent.subagents import SubagentRunner
from agent.transport import InProcessTransport
from tests.fakes import ScriptedLLM

# The cap is reached in three turns, which is also the tail the diagnosis reads.
MAX_ITERATIONS = 3


def _skills_root() -> Path:
    return Path(__file__).resolve().parents[2] / "skills"


def _plan_response() -> LLMResponse:
    return LLMResponse(
        text=json.dumps({"goal": "g", "steps": ["do the thing"], "referenced_skills": []}),
        action=None,
    )


def _action_response(tool: str, args: dict[str, Any]) -> LLMResponse:
    return LLMResponse(text="", action=ToolCall(tool=tool, args=args))


def _no_decision_response() -> LLMResponse:
    """A 200 carrying prose, which the loop rejects as a decision."""
    return LLMResponse(text="I will now think about it some more.", action=None)


def _task_event() -> dict[str, Any]:
    return {
        "type": "task",
        "text": "keep going until the cap",
        "session_id": "sess-k2-29",
        "approval_mode": "auto",
    }


def _run(llm: ScriptedLLM) -> list[dict[str, Any]]:
    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        max_iterations=MAX_ITERATIONS,
        llm_runtime=llm,
    )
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


def _clarification(events: list[dict[str, Any]]) -> str:
    texts = [
        str(event.get("content"))
        for event in events
        if event.get("type") == "message" and event.get("role") == "clarification"
    ]
    assert texts, "The cap emits a clarification message."
    return texts[-1]


def _action_event(tool: str, args: dict[str, Any], stderr: str = "") -> dict[str, Any]:
    return {
        "type": "action",
        "tool": tool,
        "args": args,
        "result": {"exit_code": 1 if stderr else 0, "stdout": "", "stderr": stderr},
    }


# -- the helper, in isolation ---------------------------------------------


def test_reason_is_none_with_too_few_actions_to_show_a_pattern() -> None:
    history = [_action_event("shell", {"command": "printf one"})] * 2
    assert _iteration_cap_reason(history) is None


def test_reason_names_the_repeated_tool_and_its_identical_calls() -> None:
    history = [_action_event("shell", {"command": "printf stuck"})] * 3

    reason = _iteration_cap_reason(history)

    assert reason == (
        "The last 3 actions were identical calls to `shell`; the loop was not making progress."
    )


def test_reason_ignores_non_action_entries_between_the_repeats() -> None:
    """Only actions count, so a status message between repeats hides nothing."""
    history: list[dict[str, Any]] = [
        _action_event("shell", {"command": "printf stuck"}),
        {"type": "message", "role": "status", "content": "still working"},
        _action_event("shell", {"command": "printf stuck"}),
        {"type": "message", "role": "status", "content": "still working"},
        _action_event("shell", {"command": "printf stuck"}),
    ]

    assert _iteration_cap_reason(history) is not None


def test_reason_is_none_when_the_same_tool_ran_with_different_args() -> None:
    """Same tool, different work: that is a run that simply ran long."""
    history = [
        _action_event("shell", {"command": "printf one"}),
        _action_event("shell", {"command": "printf two"}),
        _action_event("shell", {"command": "printf three"}),
    ]
    assert _iteration_cap_reason(history) is None


def test_reason_is_none_for_a_mixed_tail() -> None:
    history = [
        _action_event("agent_decision_error", {}, stderr="bad decision"),
        _action_event("shell", {"command": "printf one"}),
        _action_event("shell", {"command": "printf one"}),
    ]
    assert _iteration_cap_reason(history) is None


def test_reason_reports_trailing_decision_errors_with_the_last_one_quoted() -> None:
    """Identical decision errors read as "no decision", not as a repeated call."""
    history = [
        _action_event("agent_decision_error", {}, stderr="Decision parse error: first"),
        _action_event("agent_decision_error", {}, stderr="Decision parse error: second"),
        _action_event(
            "agent_decision_error",
            {"category": "llm_runtime_error"},
            stderr="upstream 429: daily quota exceeded",
        ),
    ]

    reason = _iteration_cap_reason(history)

    assert reason == (
        "The last 3 turns produced no valid decision. "
        "Last error: upstream 429: daily quota exceeded"
    )


def test_the_quoted_error_is_bounded_and_single_line() -> None:
    """A failed command's whole output cannot ride into the user's reply."""
    stderr = "line one\n" + ("x" * 500)
    history = [_action_event("agent_decision_error", {}, stderr=stderr)] * 3

    reason = _iteration_cap_reason(history)

    assert reason is not None
    quoted = reason.split("Last error: ", 1)[1]
    assert quoted.endswith("...")
    assert len(quoted) <= 204
    assert "\n" not in quoted


# -- the loop -------------------------------------------------------------


def test_the_cap_message_names_a_repeated_identical_call() -> None:
    """Both messages carry the cause, and both keep their original opening."""
    repeat = _action_response("shell", {"command": "printf stuck"})
    llm = ScriptedLLM([_plan_response()] + [repeat] * MAX_ITERATIONS)

    events = _run(llm)

    expected = (
        "The last 3 actions were identical calls to `shell`; the loop was not making progress."
    )
    done = events[-1]
    assert done["success"] is False
    assert done["reply"] == f"{MAX_ITERATIONS_REPLY} {expected}"
    assert _clarification(events) == f"{MAX_ITERATIONS_CLARIFICATION} {expected}"


def test_the_cap_message_names_turns_that_produced_no_decision() -> None:
    llm = ScriptedLLM([_plan_response()] + [_no_decision_response()] * MAX_ITERATIONS)

    events = _run(llm)

    done = events[-1]
    assert done["reply"].startswith(f"{MAX_ITERATIONS_REPLY} The last 3 turns produced no valid")
    assert "Decision parse error:" in done["reply"]
    assert _clarification(events).startswith(MAX_ITERATIONS_CLARIFICATION)
    assert "produced no valid decision" in _clarification(events)


def test_a_run_with_varied_actions_keeps_the_plain_cap_message() -> None:
    """No recognizable pattern means no invented diagnosis."""
    llm = ScriptedLLM(
        [
            _plan_response(),
            _action_response("shell", {"command": "printf one"}),
            _action_response("shell", {"command": "printf two"}),
            _action_response("agent_list_skills", {}),
        ]
    )

    events = _run(llm)

    assert events[-1]["reply"] == MAX_ITERATIONS_REPLY
    assert _clarification(events) == MAX_ITERATIONS_CLARIFICATION


def test_the_subagent_runner_still_maps_the_cap_to_its_status(tmp_path: Path) -> None:
    """The cause is appended, so the runner's prefix match still recognizes it.

    Were the cause substituted for the reply (or matched by equality), the child
    would be reported to its parent as a generic ``child_failed``, losing the one
    status that tells the parent to give the child more turns.
    """
    repeat = _action_response("shell", {"command": "printf stuck"})
    llm = ScriptedLLM([_plan_response()] + [repeat] * MAX_ITERATIONS)
    runner = SubagentRunner(
        llm_runtime=llm,
        broker=None,
        skills_dir=str(_skills_root()),
        base_config={},
        parent_enabled_tools=["shell"],
        parent_session_id="sess-k2-29",
        output_root=str(tmp_path / "output" / "subagents"),
        limits={"max_iterations": 20, "timeout_seconds": 600},
    )

    envelope = runner.run(
        {
            "task": "loop on one command",
            "context": "",
            "expected_output": "",
            "allowed_tools": ["shell"],
            "referenced_skills": [],
            "max_iterations": MAX_ITERATIONS,
            "timeout_seconds": 60,
        }
    )

    assert envelope["success"] is False
    assert envelope["status"] == "max_iterations"
    assert envelope["reply"].startswith(MAX_ITERATIONS_REPLY)
    assert "identical calls to `shell`" in envelope["reply"]
