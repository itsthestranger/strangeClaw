"""Tests for the human-in-the-loop skill: it loads, describes the right
control-tool contracts, and its frontmatter validates via the skill-creator's
quick_validate.py -- the same check an author runs by hand.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from agent.skills import Skills

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SKILL_DIR = _REPO_ROOT / "skills" / "human-in-the-loop"
_VALIDATE_SCRIPT = _REPO_ROOT / "skills" / "skill-creator" / "scripts" / "quick_validate.py"


def _skills_root() -> Path:
    return _REPO_ROOT / "skills"


def test_human_in_the_loop_skill_loads() -> None:
    skills = Skills(str(_skills_root()))
    names = [entry["name"] for entry in skills.index()]
    assert "human-in-the-loop" in names

    index_entry = next(entry for entry in skills.index() if entry["name"] == "human-in-the-loop")
    assert index_entry["description"]
    assert len(index_entry["description"]) <= 300

    doc = skills.get_doc("human-in-the-loop")
    assert doc["files"] == []


def test_human_in_the_loop_skill_is_at_most_one_hundred_lines() -> None:
    line_count = len(_SKILL_DIR.joinpath("SKILL.md").read_text(encoding="utf-8").splitlines())
    assert line_count <= 100, f"SKILL.md is {line_count} lines; card caps it at 100."


def test_human_in_the_loop_skill_names_the_control_tool_contracts() -> None:
    skill_md = Skills(str(_skills_root())).get_doc("human-in-the-loop")["skill_md"]

    # agent_clarify (K2.7): options with allow_free_text, batched rather than serial.
    assert "agent_clarify" in skill_md
    assert "options" in skill_md
    assert "allow_free_text" in skill_md

    # message role:"status" updates, plus agent_update_plan as the structured
    # progress mechanism adapters render alongside prose status.
    assert "status" in skill_md
    assert "agent_update_plan" in skill_md

    # Key content the card calls out explicitly.
    assert "checkpoint" in skill_md.lower()
    assert "assumption" in skill_md.lower()
    assert "blocked" in skill_md.lower() or "blocker" in skill_md.lower()
    assert "subagent" in skill_md.lower() or "child" in skill_md.lower()


def test_human_in_the_loop_skill_has_no_requirements_beyond_control_tools() -> None:
    skill_md = Skills(str(_skills_root())).get_doc("human-in-the-loop")["skill_md"]
    assert "## Requirements" in skill_md
    requirements_section = skill_md.split("## Requirements", 1)[1].split("##", 1)[0]
    assert "No capability tools" in requirements_section


def test_human_in_the_loop_skill_passes_quick_validate() -> None:
    result = subprocess.run(
        [sys.executable, str(_VALIDATE_SCRIPT), str(_SKILL_DIR)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "OK"
