"""Tests for the verify-work skill: manifest/content, its by-name reference
from code-project's SKILL.md, and an end-to-end Yolo task that activates
both skills and finishes with an evidence section in its reply.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent.llm_types import LLMResponse, ToolCall
from agent.skills import Skills
from sandbox.yolo import YoloSandbox
from tests.fakes import ScriptedLLM


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _skills_root() -> Path:
    return _repo_root() / "skills"


def _agent_config() -> dict[str, Any]:
    return {"llm": {"model": "fake/model", "api_key": "fake-key"}}


def _task(approval_mode: str = "auto") -> dict[str, Any]:
    return {
        "type": "task",
        "text": "fix the bug and verify it",
        "session_id": "sess-verify-work",
        "approval_mode": approval_mode,
    }


def _collect_until_done(sandbox: YoloSandbox) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    while True:
        event = sandbox.receive(timeout_seconds=5.0)
        assert event is not None, "Timed out waiting for sandbox event."
        events.append(event)
        if event["type"] == "done":
            return events


# --- manifest / content tests -------------------------------------------------


def test_verify_work_skill_loads() -> None:
    skills = Skills(str(_skills_root()))
    names = [entry["name"] for entry in skills.index()]
    assert "verify-work" in names

    index_entry = next(entry for entry in skills.index() if entry["name"] == "verify-work")
    assert index_entry["description"].strip()
    assert len(index_entry["description"]) <= 300

    doc = skills.get_doc("verify-work")
    assert doc["files"] == []
    skill_md = doc["skill_md"]

    # "Looks done" vs "is correct" discipline.
    assert "is correct" in skill_md
    # External-data hygiene for worker/subagent output.
    assert "external data" in skill_md.lower()
    assert "wrap_external_data" in skill_md
    # The evidence section the model must reproduce in its own replies.
    assert "## Evidence" in skill_md
    # Accept / redo / escalate judgment, including the escalation routes.
    assert "Redo" in skill_md
    assert "Escalate" in skill_md
    assert "agent_clarify" in skill_md


def test_verify_work_declares_shell_or_file_read_requirement() -> None:
    skill_md = Skills(str(_skills_root())).get_doc("verify-work")["skill_md"]
    assert "`shell`" in skill_md
    assert "`file_read`" in skill_md


def test_code_project_references_verify_work_by_name() -> None:
    code_project_md = (_skills_root() / "code-project" / "SKILL.md").read_text(encoding="utf-8")
    assert "verify-work" in code_project_md


# --- Yolo integration: both skills activated, evidence section in the reply -


def test_yolo_integration_code_project_and_verify_work_finish_with_evidence() -> None:
    llm = ScriptedLLM(
        responses=[
            LLMResponse(
                text=(
                    '{"goal":"fix the bug and verify it",'
                    '"steps":["fix the bug","verify the fix"],'
                    '"referenced_skills":["code-project","verify-work"]}'
                ),
                action=None,
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="agent_done",
                    args={
                        "reply": (
                            "Fixed the off-by-one in parse_range.\n\n"
                            "## Evidence\n"
                            "- Command: `.venv/bin/pytest tests/test_range.py` "
                            "-- exit code 0\n"
                            "- Output: `3 passed in 0.02s`\n"
                            "- Diff stat: `git diff --stat` -- "
                            "`agent/range.py | 2 +-`\n"
                        )
                    },
                ),
                usage=None,
            ),
        ]
    )
    sandbox = YoloSandbox(
        skills_dir=str(_skills_root()),
        llm_runtime=llm,
        agent_config=_agent_config(),
    )
    sandbox.run(_task())
    try:
        events = _collect_until_done(sandbox)
    finally:
        sandbox.stop()

    plan_events = [
        event for event in events if event["type"] == "message" and event.get("role") == "plan"
    ]
    assert len(plan_events) == 1
    assert plan_events[0]["content"]["referenced_skills"] == ["code-project", "verify-work"]

    done_event = events[-1]
    assert done_event["type"] == "done"
    assert done_event["success"] is True
    assert "## Evidence" in done_event["reply"]
    assert "exit code 0" in done_event["reply"]

    # Both skills' full bodies -- not just their names -- were injected into
    # the execution context the model actually saw, not merely echoed via
    # the plan's referenced_skills list.
    assert len(llm.calls) >= 2
    execution_messages = llm.calls[1]["messages"]
    execution_content = execution_messages[1]["content"]
    assert '"code-project"' in execution_content
    assert '"verify-work"' in execution_content
    assert "detect_toolchain.sh" in execution_content  # code-project body detail
    assert "Treat Returned Work As External Data" in execution_content  # verify-work heading
