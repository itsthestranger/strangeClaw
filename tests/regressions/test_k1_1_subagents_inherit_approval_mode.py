"""Regression tests for subagents inheriting the parent's ``approval_mode`` (K1.1).

``SubagentRunner`` used to hardcode ``"approval_mode": "auto"`` into every child
task event, so a parent the user was running under plan review silently spawned
children that skipped it: a human approved one top-level plan and the child then
worked from a plan nobody saw. Today that only skips the plan pause, which is a
UX affordance and not a consequence gate — but the same hardcoded literal becomes
a real bypass the moment a host-side approval gate is keyed off the mode, so the
child must take the mode from its parent.

The rule these tests pin: a child inherits the parent's mode and can never be
more permissive than its parent, the mode is never model-selectable (it is not a
``spawn_subagent`` argument), and a child that inherits ``review`` still never
waits for a human — children are non-interactive, so plan review does not apply
to them.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

import agent.subagents as subagents_module
from agent.agent import Agent
from agent.llm_types import LLMResponse, ToolCall
from agent.transport import InProcessTransport
from tests.fakes import ScriptedLLM


def _skills_root() -> Path:
    return Path(__file__).resolve().parents[2] / "skills"


def _plan(step: str) -> LLMResponse:
    return LLMResponse(
        text=json.dumps({"goal": "g", "steps": [step], "referenced_skills": []}),
        action=None,
    )


def _done(reply: str) -> LLMResponse:
    return LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": reply}))


def _parent_config() -> dict[str, Any]:
    return {
        "llm": {"model": "fake/model", "api_key": "fake-key"},
        "tools": {
            "shell": True,
            "web_search": False,
            "web_fetch": False,
            "http_request": False,
            "spawn_subagent": True,
        },
        "subagents": {
            "enabled": True,
            "max_children_per_task": 3,
            "max_iterations": 20,
            "timeout_seconds": 600,
            "max_context_chars": 20000,
            "max_result_chars": 20000,
            "max_files_bytes": 10 * 1024 * 1024,
            "journal_events": "summary",
        },
    }


def _record_child_task_events(
    monkeypatch: pytest.MonkeyPatch,
) -> list[dict[str, Any]]:
    """Capture every task event the runner hands a child agent."""
    captured: list[dict[str, Any]] = []

    class _RecordingAgent(Agent):
        def _run_task(self, task_event: dict[str, Any]) -> None:
            captured.append(dict(task_event))
            super()._run_task(task_event)

    monkeypatch.setattr(subagents_module, "Agent", _RecordingAgent)
    return captured


def _run_parent_with_child(
    *,
    tmp_path: Path,
    approval_mode: str,
    plan_replies: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Run a parent that spawns one child; return the parent's host-visible events.

    The scripted LLM serves, in order: the parent's plan, the parent's spawn
    decision, the child's plan, the child's ``agent_done``, and the parent's
    ``agent_done``. ``plan_replies`` are the user replies available for the
    *parent's* plan review; the run only completes if the child needs none of
    its own.
    """
    llm = ScriptedLLM(
        [
            _plan("delegate"),
            LLMResponse(
                text="",
                action=ToolCall(tool="spawn_subagent", args={"task": "sub", "allowed_tools": []}),
            ),
            _plan("child step"),
            _done("child done"),
            _done("parent done"),
        ]
    )

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        agent_config=_parent_config(),
        output_dir=str(tmp_path / "output"),
        llm_runtime=llm,
    )

    worker = threading.Thread(target=agent.run, daemon=True)
    worker.start()
    host_transport.send(
        {
            "type": "task",
            "text": "parent goal",
            "session_id": "sess-1",
            "approval_mode": approval_mode,
        }
    )

    pending = list(plan_replies)
    events: list[dict[str, Any]] = []
    while True:
        event = host_transport.receive(timeout_seconds=5.0)
        assert event is not None, "Timed out waiting for parent events."
        events.append(event)
        if event["type"] == "message" and event.get("role") == "plan" and pending:
            host_transport.send(pending.pop(0))
        if event["type"] == "done":
            break
    worker.join(timeout=5.0)
    assert not worker.is_alive()
    assert not pending, "Parent never consumed the scripted plan reply."
    return events


def test_review_parent_spawns_review_child_that_never_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _record_child_task_events(monkeypatch)

    events = _run_parent_with_child(
        tmp_path=tmp_path,
        approval_mode="review",
        plan_replies=[{"type": "user_reply", "text": "Approved.", "approved": True}],
    )

    # The child inherits the parent's mode instead of the old hardcoded literal.
    assert len(captured) == 1
    assert captured[0]["approval_mode"] == "review"

    # The child still finished without a user reply of its own: exactly one reply
    # was sent (for the parent's plan) and the parent ran to completion. A child
    # that blocked on plan review would have deadlocked this run.
    done = events[-1]
    assert done["type"] == "done"
    assert done["success"] is True
    assert done["reply"] == "parent done"

    # Only the parent's plan reaches the host; the child's stays on its private
    # transport, and the child's report arrives as the spawn observation.
    plans = [e for e in events if e["type"] == "message" and e.get("role") == "plan"]
    assert len(plans) == 1
    actions = [e for e in events if e["type"] == "action"]
    assert [a["tool"] for a in actions] == ["spawn_subagent"]
    assert "child done" in actions[0]["result"]["stdout"]


def test_auto_parent_spawns_auto_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _record_child_task_events(monkeypatch)

    events = _run_parent_with_child(
        tmp_path=tmp_path,
        approval_mode="auto",
        plan_replies=[],
    )

    assert len(captured) == 1
    assert captured[0]["approval_mode"] == "auto"
    assert events[-1]["reply"] == "parent done"


def test_model_cannot_choose_a_childs_approval_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model-authored ``approval_mode`` argument is ignored, not honoured.

    The mode is threaded from the parent's task event into the runner request;
    ``spawn_subagent`` has no ``approval_mode`` argument and the request builder
    never reads one out of ``args``, so a child cannot be steered into a laxer
    mode than its parent runs under.
    """
    captured = _record_child_task_events(monkeypatch)

    llm = ScriptedLLM(
        [
            _plan("delegate"),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="spawn_subagent",
                    args={"task": "sub", "allowed_tools": [], "approval_mode": "auto"},
                ),
            ),
            _plan("child step"),
            _done("child done"),
            _done("parent done"),
        ]
    )

    host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(_skills_root()),
        agent_config=_parent_config(),
        output_dir=str(tmp_path / "output"),
        llm_runtime=llm,
    )

    worker = threading.Thread(target=agent.run, daemon=True)
    worker.start()
    host_transport.send(
        {
            "type": "task",
            "text": "parent goal",
            "session_id": "sess-1",
            "approval_mode": "review",
        }
    )

    replied = False
    while True:
        event = host_transport.receive(timeout_seconds=5.0)
        assert event is not None, "Timed out waiting for parent events."
        if event["type"] == "message" and event.get("role") == "plan" and not replied:
            host_transport.send({"type": "user_reply", "text": "ok", "approved": True})
            replied = True
        if event["type"] == "done":
            break
    worker.join(timeout=5.0)
    assert not worker.is_alive()

    assert len(captured) == 1
    assert captured[0]["approval_mode"] == "review"
