"""Tests for the skill-creator skill's `init_skill.py` and `quick_validate.py`.

Both scripts are exercised as real subprocesses (via `sys.executable`), the
same way a model running them through the `shell` tool would invoke them,
rather than imported as modules — that's the actual contract they need to
honor.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from agent.skills import Skills

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SKILL_CREATOR_DIR = _REPO_ROOT / "skills" / "skill-creator"
_INIT_SCRIPT = _SKILL_CREATOR_DIR / "scripts" / "init_skill.py"
_VALIDATE_SCRIPT = _SKILL_CREATOR_DIR / "scripts" / "quick_validate.py"
_SKILLS_ROOT = _REPO_ROOT / "skills"


def _run(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_scripts_exist_and_are_executable() -> None:
    for script in (_INIT_SCRIPT, _VALIDATE_SCRIPT):
        assert script.is_file(), script
        assert script.stat().st_mode & 0o111, f"{script} is not executable"


def test_init_skill_creates_a_skill_that_quick_validate_passes(tmp_path: Path) -> None:
    init_result = _run(
        _INIT_SCRIPT,
        "widget-tuner",
        "--path",
        str(tmp_path),
        "--resources",
        "scripts,references,assets",
    )
    assert init_result.returncode == 0, init_result.stderr
    skill_dir = tmp_path / "widget-tuner"
    assert (skill_dir / "SKILL.md").is_file()
    assert (skill_dir / "scripts" / "README.md").is_file()
    assert (skill_dir / "references" / "README.md").is_file()
    assert (skill_dir / "assets" / "README.md").is_file()

    validate_result = _run(_VALIDATE_SCRIPT, str(skill_dir))
    assert validate_result.returncode == 0, validate_result.stdout + validate_result.stderr
    assert validate_result.stdout.strip() == "OK"


def test_init_skill_with_no_resources(tmp_path: Path) -> None:
    init_result = _run(_INIT_SCRIPT, "bare-skill", "--path", str(tmp_path))
    assert init_result.returncode == 0, init_result.stderr
    skill_dir = tmp_path / "bare-skill"
    assert (skill_dir / "SKILL.md").is_file()
    assert not (skill_dir / "scripts").exists()

    validate_result = _run(_VALIDATE_SCRIPT, str(skill_dir))
    assert validate_result.returncode == 0, validate_result.stdout + validate_result.stderr


def test_init_skill_refuses_bad_name(tmp_path: Path) -> None:
    result = _run(_INIT_SCRIPT, "Bad Name!", "--path", str(tmp_path))
    assert result.returncode == 1
    assert not (tmp_path / "Bad Name!").exists()


def test_init_skill_refuses_to_overwrite(tmp_path: Path) -> None:
    first = _run(_INIT_SCRIPT, "dupe-skill", "--path", str(tmp_path))
    assert first.returncode == 0, first.stderr

    second = _run(_INIT_SCRIPT, "dupe-skill", "--path", str(tmp_path))
    assert second.returncode == 1
    assert "overwrite" in second.stderr.lower()


def test_init_skill_refuses_unsupported_resource(tmp_path: Path) -> None:
    result = _run(
        _INIT_SCRIPT,
        "odd-resources",
        "--path",
        str(tmp_path),
        "--resources",
        "scripts,made-up-folder",
    )
    assert result.returncode == 1
    assert not (tmp_path / "odd-resources").exists()


@pytest.mark.parametrize(
    "skill_dir",
    sorted(p.parent for p in _SKILLS_ROOT.glob("*/SKILL.md")),
    ids=lambda p: p.name,
)
def test_quick_validate_passes_on_every_bundled_skill(skill_dir: Path) -> None:
    result = _run(_VALIDATE_SCRIPT, str(skill_dir))
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "OK"


def test_quick_validate_fails_on_bad_name(tmp_path: Path) -> None:
    skill_dir = tmp_path / "Not_A_Valid_Name"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: Not_A_Valid_Name\ndescription: A skill with an invalid name.\n---\n\nBody.\n",
        encoding="utf-8",
    )

    result = _run(_VALIDATE_SCRIPT, str(skill_dir))
    assert result.returncode == 1
    assert "name" in result.stdout.lower()


def test_quick_validate_fails_on_missing_referenced_script(tmp_path: Path) -> None:
    skill_dir = tmp_path / "missing-script-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: missing-script-skill\n"
        "description: A skill whose body references a script that was never added.\n"
        "---\n\n"
        "## Workflow\n"
        "1. Run `scripts/does_not_exist.py` to do the thing.\n",
        encoding="utf-8",
    )

    result = _run(_VALIDATE_SCRIPT, str(skill_dir))
    assert result.returncode == 1
    assert "scripts/does_not_exist.py" in result.stdout


def test_quick_validate_fails_on_todo_marker(tmp_path: Path) -> None:
    skill_dir = tmp_path / "todo-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: todo-skill\ndescription: A skill that still has a TODO left in it.\n---\n\n"
        "## Workflow\n1. TODO: write this.\n",
        encoding="utf-8",
    )

    result = _run(_VALIDATE_SCRIPT, str(skill_dir))
    assert result.returncode == 1
    assert "TODO" in result.stdout


def test_quick_validate_fails_on_missing_directory(tmp_path: Path) -> None:
    result = _run(_VALIDATE_SCRIPT, str(tmp_path / "does-not-exist"))
    assert result.returncode == 1


def test_skill_creator_loads_through_skills_and_manifest_lists_both_scripts() -> None:
    skills = Skills(str(_SKILLS_ROOT))

    index_names = {entry["name"] for entry in skills.index()}
    assert "skill-creator" in index_names

    doc = skills.get_doc("skill-creator")
    assert "scripts/init_skill.py" in doc["files"]
    assert "scripts/quick_validate.py" in doc["files"]
    assert "references/strangeclaw-skill-format.md" in doc["files"]

    for relative_path in doc["files"]:
        content = skills.read_file("skill-creator", relative_path)
        assert content
