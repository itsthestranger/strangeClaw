"""Tests for the code-project skill: manifest, bundled scripts, and an
end-to-end Yolo task that activates the skill, reads a bundled script via
``agent_read_skill_file``, and runs it through the sandbox's ``shell`` tool.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent.llm_types import LLMResponse, ToolCall
from agent.skills import Skills
from sandbox.yolo import YoloSandbox
from tests.fakes import ScriptedLLM


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _skills_root() -> Path:
    return _repo_root() / "skills"


def _skill_dir() -> Path:
    return _skills_root() / "code-project"


def _scripts_dir() -> Path:
    return _skill_dir() / "scripts"


def _agent_config() -> dict[str, Any]:
    return {"llm": {"model": "fake/model", "api_key": "fake-key"}}


def _task(approval_mode: str = "auto") -> dict[str, Any]:
    return {
        "type": "task",
        "text": "detect the project toolchain",
        "session_id": "sess-code-project",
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


# --- manifest / structural tests --------------------------------------------


def test_code_project_skill_loads_and_manifests_every_bundled_file() -> None:
    skills = Skills(str(_skills_root()))
    names = [entry["name"] for entry in skills.index()]
    assert "code-project" in names

    doc = skills.get_doc("code-project")
    expected_files: set[str] = set()
    for subdir in ("scripts", "references", "assets"):
        subdir_path = _skill_dir() / subdir
        if not subdir_path.is_dir():
            continue
        for path in subdir_path.rglob("*"):
            if path.is_file():
                expected_files.add(f"{subdir}/{path.name}")

    assert expected_files, "fixture assumption: code-project ships bundled files"
    assert set(doc["files"]) == expected_files

    for relative_path in expected_files:
        content, total_chars, has_more = skills.read_file("code-project", relative_path)
        assert total_chars == len(content)
        assert has_more is False


def test_every_script_passes_posix_sh_syntax_check() -> None:
    scripts = sorted(_scripts_dir().glob("*.sh"))
    assert scripts, "fixture assumption: code-project ships at least one script"
    for script in scripts:
        result = subprocess.run(
            ["sh", "-n", str(script)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{script.name}: {result.stderr}"

        bash_result = subprocess.run(
            ["bash", "-n", str(script)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert bash_result.returncode == 0, f"{script.name}: {bash_result.stderr}"


def test_every_script_is_executable() -> None:
    scripts = sorted(_scripts_dir().glob("*.sh"))
    for script in scripts:
        assert script.stat().st_mode & 0o111, f"{script.name} is not executable"


# --- detect_toolchain.sh -----------------------------------------------------


def _run_detect(fixture_dir: Path) -> dict[str, Any]:
    script = _scripts_dir() / "detect_toolchain.sh"
    result = subprocess.run(
        ["sh", str(script), str(fixture_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    return payload


def test_detect_toolchain_identifies_python_project(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
        encoding="utf-8",
    )
    payload = _run_detect(tmp_path)
    assert payload["language"] == "python"
    assert payload["test_runner"] == "pytest"
    assert "pyproject.toml" in payload["markers"]


def test_detect_toolchain_identifies_node_project(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "demo", "devDependencies": {"jest": "^29.0.0"}}),
        encoding="utf-8",
    )
    payload = _run_detect(tmp_path)
    assert payload["language"] == "node"
    assert payload["test_runner"] == "jest"
    assert "package.json" in payload["markers"]


def test_detect_toolchain_empty_dir_is_unknown(tmp_path: Path) -> None:
    payload = _run_detect(tmp_path)
    assert payload == {
        "language": "unknown",
        "build": "unknown",
        "test_runner": "none",
        "layout": "unknown",
        "markers": [],
    }


def test_detect_toolchain_rejects_non_directory_argument(tmp_path: Path) -> None:
    script = _scripts_dir() / "detect_toolchain.sh"
    missing = tmp_path / "does-not-exist"
    result = subprocess.run(
        ["sh", str(script), str(missing)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "not a directory" in result.stderr


# --- init_python_project.sh --------------------------------------------------


def test_init_python_project_scaffolds_tree_with_substituted_package_name(
    tmp_path: Path,
) -> None:
    script = _scripts_dir() / "init_python_project.sh"
    target = tmp_path / "myproj"
    result = subprocess.run(
        ["sh", str(script), str(target), "widget_tool"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    pyproject_text = (target / "pyproject.toml").read_text(encoding="utf-8")
    assert "{{PACKAGE}}" not in pyproject_text
    assert 'name = "widget_tool"' in pyproject_text

    assert (target / ".gitignore").is_file()
    assert (target / "src" / "widget_tool" / "__init__.py").is_file()
    assert (target / "tests" / "test_smoke.py").is_file()
    smoke_text = (target / "tests" / "test_smoke.py").read_text(encoding="utf-8")
    assert "widget_tool" in smoke_text


def test_init_python_project_derives_package_name_from_dir_when_omitted(
    tmp_path: Path,
) -> None:
    script = _scripts_dir() / "init_python_project.sh"
    target = tmp_path / "My-Cool-Project"
    result = subprocess.run(
        ["sh", str(script), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (target / "src" / "my_cool_project" / "__init__.py").is_file()


# --- run_tests.sh -------------------------------------------------------------


def test_run_tests_exits_2_on_empty_dir(tmp_path: Path) -> None:
    script = _scripts_dir() / "run_tests.sh"
    result = subprocess.run(
        ["sh", str(script), str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "no test runner detected" in result.stderr


def test_run_tests_runs_pytest_on_scaffolded_project(tmp_path: Path) -> None:
    """Hermetic under ./test.sh: uses the repo's own .venv pytest, no network."""
    init_script = _scripts_dir() / "init_python_project.sh"
    target = tmp_path / "proj"
    subprocess.run(
        ["sh", str(init_script), str(target), "sample_pkg"],
        capture_output=True,
        text=True,
        check=True,
    )

    venv_bin = _repo_root() / ".venv" / "bin"
    if not (venv_bin / "pytest").is_file():
        pytest.skip("repo .venv has no pytest installed; cannot run hermetically")

    run_script = _scripts_dir() / "run_tests.sh"
    env = dict(os.environ)
    env["PATH"] = f"{venv_bin}{os.pathsep}{env.get('PATH', '')}"
    result = subprocess.run(
        ["sh", str(run_script), str(target)],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert "no FAILED/Error/panic lines" in result.stdout


# --- Yolo integration: activate -> agent_read_skill_file -> shell -----------


def test_yolo_integration_code_project_detect_toolchain_end_to_end(
    tmp_path: Path,
) -> None:
    fixture_dir = tmp_path / "fixture-project"
    fixture_dir.mkdir()
    (fixture_dir / "pyproject.toml").write_text(
        '[project]\nname = "fixture"\n[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
        encoding="utf-8",
    )

    script_path = _scripts_dir() / "detect_toolchain.sh"
    command = f'sh "{script_path}" "{fixture_dir}"'

    llm = ScriptedLLM(
        responses=[
            LLMResponse(
                text=(
                    '{"goal":"detect the project toolchain",'
                    '"steps":["read detect_toolchain.sh","run it"],'
                    '"referenced_skills":["code-project"]}'
                ),
                action=None,
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="agent_read_skill_file",
                    args={"skill": "code-project", "path": "scripts/detect_toolchain.sh"},
                ),
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(tool="shell", args={"command": command}),
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "toolchain detected"}),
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
    assert plan_events[0]["content"]["referenced_skills"] == ["code-project"]

    read_actions = [
        event
        for event in events
        if event["type"] == "action" and event.get("tool") == "agent_read_skill_file"
    ]
    assert read_actions
    assert read_actions[0]["result"]["exit_code"] == 0
    assert "#!/bin/sh" in read_actions[0]["result"]["stdout"]
    assert "detect_toolchain.sh" in read_actions[0]["result"]["stdout"]

    shell_actions = [
        event for event in events if event["type"] == "action" and event.get("tool") == "shell"
    ]
    assert shell_actions
    shell_result = shell_actions[0]["result"]
    assert shell_result["exit_code"] == 0
    payload = json.loads(shell_result["stdout"])
    assert payload["language"] == "python"
    assert payload["test_runner"] == "pytest"

    done_event = events[-1]
    assert done_event["type"] == "done"
    assert done_event["success"] is True
    assert done_event["reply"] == "toolchain detected"
