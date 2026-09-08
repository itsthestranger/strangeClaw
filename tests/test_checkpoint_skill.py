"""Tests for the checkpoint-and-resume skill: manifest, script, and an
end-to-end Yolo task that checkpoints a git repo through the sandbox.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent.llm_types import LLMResponse, ToolCall
from agent.skills import Skills
from sandbox.yolo import YoloSandbox
from tests.fakes import ScriptedLLM

_GIT_MISSING = shutil.which("git") is None

_FALLBACK_IDENTITY = ("-c", "user.name=test", "-c", "user.email=test@example.com")


def _skills_root() -> Path:
    return Path(__file__).resolve().parents[1] / "skills"


def _script_path() -> Path:
    return _skills_root() / "checkpoint-and-resume" / "scripts" / "patch_out.sh"


def _agent_config() -> dict[str, Any]:
    return {"llm": {"model": "fake/model", "api_key": "fake-key"}}


def _task(approval_mode: str = "auto") -> dict[str, Any]:
    return {
        "type": "task",
        "text": "checkpoint the repo",
        "session_id": "sess-checkpoint",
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


def _init_repo_with_wip(repo: Path) -> None:
    """A repo with one commit plus one uncommitted change to an existing file."""
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    tracked = repo / "file.txt"
    tracked.write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "file.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), *_FALLBACK_IDENTITY, "commit", "-q", "-m", "initial commit"],
        check=True,
    )
    tracked.write_text("hello\nwip change\n", encoding="utf-8")


def test_checkpoint_skill_loads_and_manifests_script() -> None:
    skills = Skills(str(_skills_root()))
    names = [entry["name"] for entry in skills.index()]
    assert "checkpoint-and-resume" in names

    doc = skills.get_doc("checkpoint-and-resume")
    assert "scripts/patch_out.sh" in doc["files"]
    skill_md = doc["skill_md"]
    assert "patch_out.sh" in skill_md
    assert "Budget Guard" in skill_md
    assert "Next Steps" in skill_md
    assert "Blocked" in skill_md
    assert "vcs" in skill_md


def test_patch_out_script_passes_bash_syntax_check() -> None:
    result = subprocess.run(
        ["bash", "-n", str(_script_path())],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(_GIT_MISSING, reason="git is not on PATH")
def test_patch_out_creates_patch_and_leaves_original_branch_clean(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    out_dir = tmp_path / "out"
    _init_repo_with_wip(repo)

    result = subprocess.run(
        ["bash", str(_script_path()), "--repo", str(repo), "--out", str(out_dir)],
        capture_output=True,
        text=True,
        check=False,
        env={"HOME": str(tmp_path / "fakehome"), "PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 0, result.stderr

    patch_files = list(out_dir.rglob("*.patch"))
    assert len(patch_files) == 1, f"expected exactly one patch file, found: {patch_files}"
    printed_path = result.stdout.strip()
    assert printed_path == str(patch_files[0])

    # Original branch is left checked out, and the working tree is clean --
    # the WIP now lives on the checkpoint branch and in the patch, not as a
    # loose change. This is the documented behaviour in SKILL.md.
    branch = subprocess.run(
        ["git", "-C", str(repo), "branch", "--show-current"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert branch == "main"

    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert status == ""

    branches = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list", "checkpoint/*"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "checkpoint/" in branches

    patch_text = patch_files[0].read_text(encoding="utf-8")
    assert "wip change" in patch_text


@pytest.mark.skipif(_GIT_MISSING, reason="git is not on PATH")
def test_patch_out_fails_when_not_a_git_repo(tmp_path: Path) -> None:
    not_a_repo = tmp_path / "plain-dir"
    not_a_repo.mkdir()
    out_dir = tmp_path / "out"

    result = subprocess.run(
        ["bash", str(_script_path()), "--repo", str(not_a_repo), "--out", str(out_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "not a git repository" in result.stderr
    assert not out_dir.exists()


@pytest.mark.skipif(_GIT_MISSING, reason="git is not on PATH")
def test_patch_out_fails_when_nothing_to_checkpoint(tmp_path: Path) -> None:
    repo = tmp_path / "clean-repo"
    out_dir = tmp_path / "out"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "file.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "file.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), *_FALLBACK_IDENTITY, "commit", "-q", "-m", "initial commit"],
        check=True,
    )

    result = subprocess.run(
        ["bash", str(_script_path()), "--repo", str(repo), "--out", str(out_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "nothing to checkpoint" in result.stderr

    branches = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list", "checkpoint/*"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert branches.strip() == ""


@pytest.mark.skipif(_GIT_MISSING, reason="git is not on PATH")
def test_yolo_integration_checkpoint_skill_produces_patch_in_outputs(tmp_path: Path) -> None:
    repo = tmp_path / "task-repo"
    output_dir = tmp_path / "session-output"
    _init_repo_with_wip(repo)

    checkpoints_dir = output_dir / "checkpoints"
    command = f'bash "{_script_path()}" --repo "{repo}" --out "{checkpoints_dir}"'

    llm = ScriptedLLM(
        responses=[
            LLMResponse(
                text=(
                    '{"goal":"checkpoint the repo","steps":["run patch_out.sh"],'
                    '"referenced_skills":["checkpoint-and-resume"]}'
                ),
                action=None,
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(tool="shell", args={"command": command}),
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "Checkpointed the WIP."}),
                usage=None,
            ),
        ]
    )
    sandbox = YoloSandbox(
        skills_dir=str(_skills_root()),
        llm_runtime=llm,
        agent_config=_agent_config(),
        output_dir=str(output_dir),
    )
    sandbox.run(_task())
    try:
        events = _collect_until_done(sandbox)
    finally:
        sandbox.stop()

    done_event = events[-1]
    assert done_event["type"] == "done"
    assert done_event["success"] is True

    files = done_event["files"]
    patch_entries = [entry for entry in files if entry["path"].endswith(".patch")]
    assert patch_entries, f"expected a .patch file among outputs, got: {[f['path'] for f in files]}"
    assert patch_entries[0]["path"].startswith("checkpoints/")

    # The patch also landed on disk directly under the sandbox's output dir.
    on_disk = list(checkpoints_dir.rglob("*.patch"))
    assert len(on_disk) == 1
