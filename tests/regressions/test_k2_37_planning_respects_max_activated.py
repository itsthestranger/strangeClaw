"""Regression tests for capping the planner's skills at ``skills.max_activated`` (K2.37).

``skills.max_activated`` was enforced only by the ``agent_activate_skill``
control tool. Skills the planner listed in ``plan.referenced_skills`` were all
activated by ``_activate_referenced_skills`` with no limit check, and the
planning prompt never stated the limit. In a real Fire run ``max_activated``
was 2 and the task asked for three skills: the planner listed all three, all
three were active before execution started, the model's one
``agent_activate_skill`` call got "already activated", and the done state's
plan listed all three. Activation is a permission surface
(``agent_read_skill_file`` is gated on the activated set), so the planning
route bypassed the bound.

The rules pinned here: the planning prompt states the configured limit, and
the activated set never exceeds it on any path that activates the plan's
skills (the initial plan, the unknown-skill replan, and ``agent_replan``).
Skills already activated mid-task keep their slots first, so a replan cannot
deactivate them; the plan's own skills then fill the remaining slots in plan
order. Each skill left out is refused with the same text ``agent_activate_skill``
uses at the limit, as one ``agent_activate_skill`` action per skill, which
reaches the journal and the next execution prompt. The plan the model sees and
the plan in ``done.state`` list only the skills actually activated. A plan
within the limit behaves as before: no refusal, nothing added to history.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

import agent.agent as agent_module
from agent.llm_types import LLMResponse, ToolCall
from agent.tools import ToolResult
from tests.conftest import AgentFactory
from tests.fakes import ScriptedLLM, skill_md

LIMIT = 2
SKILL_NAMES = ("alpha", "beta", "gamma")


def _limit_refusal(active: int, limit: int = LIMIT) -> str:
    """The refusal ``agent_activate_skill`` gives at the limit, spelled out."""
    return (
        f"Skill activation denied: {active} skills are already activated and the limit "
        f"is {limit} (skills.max_activated). Work with the activated skills, or replan "
        "with a smaller set."
    )


def _plan(referenced: list[str]) -> LLMResponse:
    return LLMResponse(
        text=json.dumps({"goal": "g", "steps": ["work"], "referenced_skills": referenced}),
        action=None,
    )


def _action(tool: str, args: dict[str, Any]) -> LLMResponse:
    return LLMResponse(text="", action=ToolCall(tool=tool, args=args))


def _config(skills_root: Path, *, max_activated: int | None = LIMIT) -> dict[str, Any]:
    skills: dict[str, Any] = {"directory": str(skills_root)}
    if max_activated is not None:
        skills["max_activated"] = max_activated
    return {"llm": {"model": "fake/model", "api_key": "fake-key"}, "skills": skills}


def _skills_root(tmp_skills_dir: Callable[[dict[str, str]], Path]) -> Path:
    return tmp_skills_dir({name: skill_md(name) for name in SKILL_NAMES})


def _run(
    make_agent: AgentFactory,
    *,
    skills_root: Path,
    responses: list[LLMResponse],
) -> tuple[list[dict[str, Any]], ScriptedLLM]:
    """Run one task to its done event; return every event the host saw."""
    scripted = ScriptedLLM(responses)
    agent, host_transport = make_agent(
        llm=scripted,
        skills_dir=skills_root,
        agent_config=_config(skills_root),
        max_iterations=8,
    )
    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(
        {"type": "task", "text": "use three skills", "session_id": "s", "approval_mode": "auto"}
    )
    events: list[dict[str, Any]] = []
    try:
        while True:
            event = host_transport.receive(timeout_seconds=5.0)
            assert event is not None, "Timed out waiting for an agent event."
            events.append(event)
            if event["type"] == "done":
                break
    finally:
        worker.join(timeout=5.0)
        assert not worker.is_alive()
    return events, scripted


def _execution_payloads(scripted: ScriptedLLM) -> list[dict[str, Any]]:
    return [
        json.loads(call["messages"][1]["content"])
        for call in scripted.calls
        if call["action_schema"] is not None
    ]


def _activations(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        e for e in entries if e.get("type") == "action" and e.get("tool") == "agent_activate_skill"
    ]


def test_a_plan_over_the_limit_activates_only_the_first_skills(
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
) -> None:
    """The real run's shape: three skills planned, a limit of two.

    The first two in plan order are activated; the third is refused with the
    limit text, journalled, and carried into the next execution prompt. Its
    files stay unreadable, because it never entered the activated set.
    """
    skills_root = _skills_root(tmp_skills_dir)
    events, scripted = _run(
        make_agent,
        skills_root=skills_root,
        responses=[
            _plan(["alpha", "beta", "gamma"]),
            _action("agent_read_skill_file", {"skill": "gamma", "path": "SKILL.md"}),
            _action("agent_done", {"reply": "ok"}),
        ],
    )

    payloads = _execution_payloads(scripted)
    first = payloads[0]
    assert list(first["activated_skills"]) == ["alpha", "beta"]
    assert first["plan"]["referenced_skills"] == ["alpha", "beta"]

    refusal = {
        "type": "action",
        "tool": "agent_activate_skill",
        "args": {"skill": "gamma"},
        "result": asdict(ToolResult(exit_code=1, stdout="", stderr=_limit_refusal(LIMIT))),
    }
    assert first["recent_history"] == [refusal]
    # Journalled: sent to the host like any refused activation.
    assert _activations(events) == [refusal]

    reads = [e for e in events if e.get("tool") == "agent_read_skill_file"]
    assert reads[0]["result"]["exit_code"] == 1
    assert "'gamma' is not activated" in reads[0]["result"]["stderr"]

    done = events[-1]
    assert done["state"]["plan"]["referenced_skills"] == ["alpha", "beta"]
    assert _activations(done["state"]["history"]) == [refusal]
    assert all(len(p["activated_skills"]) <= LIMIT for p in payloads)


def test_b_planning_prompt_states_the_configured_limit(
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
) -> None:
    skills_root = _skills_root(tmp_skills_dir)
    configured, _ = make_agent(
        llm=ScriptedLLM([]), skills_dir=skills_root, agent_config=_config(skills_root)
    )
    default, _ = make_agent(
        llm=ScriptedLLM([]),
        skills_dir=skills_root,
        agent_config=_config(skills_root, max_activated=None),
    )

    configured_prompt = configured.build_planning_prompt(goal="g")[1]["content"]
    default_prompt = default.build_planning_prompt(goal="g")[1]["content"]

    assert "List at most 2 skills in referenced_skills (skills.max_activated)." in (
        configured_prompt.splitlines()
    )
    default_line = (
        f"List at most {agent_module.DEFAULT_MAX_ACTIVATED_SKILLS} skills in "
        "referenced_skills (skills.max_activated)."
    )
    assert default_line in default_prompt.splitlines()


def test_c_mid_task_activation_keeps_its_slot_across_a_replan(
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
) -> None:
    """A replanned list that fills the limit by itself cannot evict a live skill.

    ``alpha`` is activated mid-task; the replan lists ``beta`` and ``gamma``,
    which alone would fill both slots. ``alpha`` keeps its slot, ``beta`` takes
    the other, and ``gamma`` is refused.
    """
    skills_root = _skills_root(tmp_skills_dir)
    events, scripted = _run(
        make_agent,
        skills_root=skills_root,
        responses=[
            _plan([]),
            _action("agent_activate_skill", {"skill": "alpha"}),
            _action("agent_replan", {"feedback": "use beta and gamma"}),
            _plan(["beta", "gamma"]),
            _action("agent_done", {"reply": "ok"}),
        ],
    )

    payloads = _execution_payloads(scripted)
    after_replan = payloads[-1]
    assert sorted(after_replan["activated_skills"]) == ["alpha", "beta"]
    assert sorted(after_replan["plan"]["referenced_skills"]) == ["alpha", "beta"]

    activations = _activations(events)
    assert [(a["args"]["skill"], a["result"]["exit_code"]) for a in activations] == [
        ("alpha", 0),
        ("gamma", 1),
    ]
    assert activations[1]["result"]["stderr"] == _limit_refusal(LIMIT)
    # The refusal follows the replan request in the history the model sees.
    assert [e.get("type") for e in after_replan["recent_history"][-2:]] == ["replan", "action"]
    assert after_replan["recent_history"][-1] == activations[1]

    assert sorted(events[-1]["state"]["plan"]["referenced_skills"]) == ["alpha", "beta"]
    assert all(len(p["activated_skills"]) <= LIMIT for p in payloads)


def test_d_a_plan_within_the_limit_is_unchanged(
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
) -> None:
    skills_root = _skills_root(tmp_skills_dir)
    events, scripted = _run(
        make_agent,
        skills_root=skills_root,
        responses=[_plan(["alpha", "beta"]), _action("agent_done", {"reply": "ok"})],
    )

    first = _execution_payloads(scripted)[0]
    assert list(first["activated_skills"]) == ["alpha", "beta"]
    assert first["plan"]["referenced_skills"] == ["alpha", "beta"]
    assert first["recent_history"] == []
    assert _activations(events) == []
    assert events[-1]["state"]["plan"]["referenced_skills"] == ["alpha", "beta"]
    assert events[-1]["state"]["history"] == []


def test_e_planning_refusal_text_equals_the_activate_skill_refusal(
    make_agent: AgentFactory,
    tmp_skills_dir: Callable[[dict[str, str]], Path],
) -> None:
    """The model reads one wording for one rule, whichever path refused it."""
    skills_root = _skills_root(tmp_skills_dir)
    events, _scripted = _run(
        make_agent,
        skills_root=skills_root,
        responses=[
            _plan(["alpha", "beta", "gamma"]),
            _action("agent_activate_skill", {"skill": "gamma"}),
            _action("agent_done", {"reply": "ok"}),
        ],
    )

    planning_refusal, tool_refusal = _activations(events)
    assert planning_refusal["args"] == tool_refusal["args"] == {"skill": "gamma"}
    assert planning_refusal["result"]["exit_code"] == tool_refusal["result"]["exit_code"] == 1
    assert planning_refusal["result"]["stderr"] == tool_refusal["result"]["stderr"]
