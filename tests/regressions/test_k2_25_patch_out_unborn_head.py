"""Regression test for `patch_out.sh` failing on an unborn HEAD (K2.25).

A repository freshly scaffolded by `code-project`'s
`init_python_project.sh` runs `git init` but never makes a commit, so its
`HEAD` is "unborn" -- `git rev-parse HEAD` has nothing to resolve.
`patch_out.sh` resolved its default `--base` with
`git rev-list --max-parents=0 HEAD | tail -n1` and read `git rev-parse HEAD`
for the branch it started on, both of which require at least one commit to
exist. Running the checkpoint-and-resume skill against exactly this
scaffold -> checkpoint sequence therefore failed at the very first step,
with `git` exiting 128 on "fatal: ambiguous argument 'HEAD': unknown
revision or path not in the working tree."

`patch_out.sh` now detects an unborn `HEAD`, commits any WIP onto the
checkpoint branch as the repository's first commit, exports it with
`git format-patch --root`, and restores the caller's original (still
unborn) branch by pointing `HEAD`'s symbolic ref back at it and clearing the
index/worktree, since `git checkout <unborn-branch>` itself fails.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

_GIT_MISSING = shutil.which("git") is None


def _script_path() -> Path:
    return REPO_ROOT / "skills" / "checkpoint-and-resume" / "scripts" / "patch_out.sh"


def _hermetic_env(home: Path) -> dict[str, str]:
    """A minimal environment with no ambient git identity or config."""
    return {"HOME": str(home), "PATH": "/usr/bin:/bin"}


def _init_unborn_repo(repo: Path, home: Path, *, default_branch: str | None) -> None:
    """`git init` a repo with no commits, its unborn branch named as given.

    `default_branch=None` leaves `init.defaultBranch` unset, so the unborn
    branch takes git's built-in default name ("master"); a value overrides it
    for that one `git init` invocation only (no config file is written),
    covering the "main" case without depending on the host's global config.
    """
    repo.mkdir(parents=True, exist_ok=True)
    env = _hermetic_env(home)
    cmd = ["git"]
    if default_branch is not None:
        cmd += ["-c", f"init.defaultBranch={default_branch}"]
    cmd += ["init", "-q", str(repo)]
    subprocess.run(cmd, capture_output=True, text=True, check=True, env=env)


def _current_branch(repo: Path, home: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "branch", "--show-current"],
        capture_output=True,
        text=True,
        check=True,
        env=_hermetic_env(home),
    )
    return result.stdout.strip()


def _status_porcelain(repo: Path, home: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
        env=_hermetic_env(home),
    )
    return result.stdout


def _checkpoint_branches(repo: Path, home: Path) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(repo), "branch", "--list", "checkpoint/*"],
        capture_output=True,
        text=True,
        check=True,
        env=_hermetic_env(home),
    )
    return [
        line.strip().lstrip("* ").strip() for line in result.stdout.splitlines() if line.strip()
    ]


def _commit_count(repo: Path, home: Path, ref: str) -> int:
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-list", "--count", ref],
        capture_output=True,
        text=True,
        check=True,
        env=_hermetic_env(home),
    )
    return int(result.stdout.strip())


def _run_patch_out(repo: Path, out_dir: Path, home: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(_script_path()), "--repo", str(repo), "--out", str(out_dir)],
        capture_output=True,
        text=True,
        check=False,
        env=_hermetic_env(home),
    )


@pytest.mark.skipif(_GIT_MISSING, reason="git is not on PATH")
@pytest.mark.parametrize(
    "default_branch",
    [None, "main"],
    ids=["defaultBranch-unset-master", "defaultBranch-set-main"],
)
def test_patch_out_checkpoints_unborn_head_with_untracked_work(
    tmp_path: Path, default_branch: str | None
) -> None:
    home = tmp_path / "fakehome"
    home.mkdir()
    repo = tmp_path / "repo"
    out_dir = tmp_path / "out"

    _init_unborn_repo(repo, home, default_branch=default_branch)
    original_branch = _current_branch(repo, home)
    assert original_branch == (default_branch or "master")

    (repo / "new_file.txt").write_text("scaffolded but never committed\n", encoding="utf-8")

    result = _run_patch_out(repo, out_dir, home)
    assert result.returncode == 0, result.stderr

    patch_files = list(out_dir.rglob("*.patch"))
    assert len(patch_files) == 1, f"expected exactly one patch file, found: {patch_files}"
    printed_path = result.stdout.strip()
    assert printed_path == str(patch_files[0])
    patch_text = patch_files[0].read_text(encoding="utf-8")
    assert "scaffolded but never committed" in patch_text

    # The caller's original (still-unborn) branch is checked out again, with
    # a clean tree and no commits -- the WIP now lives only on the
    # checkpoint branch and in the exported patch.
    assert _current_branch(repo, home) == original_branch
    assert _status_porcelain(repo, home) == ""
    head_resolves = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "-q", "HEAD"],
        capture_output=True,
        env=_hermetic_env(home),
        check=False,
    )
    assert head_resolves.returncode != 0

    checkpoint_branches = _checkpoint_branches(repo, home)
    assert len(checkpoint_branches) == 1
    assert _commit_count(repo, home, checkpoint_branches[0]) == 1


@pytest.mark.skipif(_GIT_MISSING, reason="git is not on PATH")
def test_patch_out_fails_on_unborn_head_with_nothing_to_checkpoint(tmp_path: Path) -> None:
    home = tmp_path / "fakehome"
    home.mkdir()
    repo = tmp_path / "repo"
    out_dir = tmp_path / "out"

    _init_unborn_repo(repo, home, default_branch=None)

    result = _run_patch_out(repo, out_dir, home)

    assert result.returncode != 0
    assert "nothing to checkpoint" in result.stderr
    assert not out_dir.exists()
    assert _checkpoint_branches(repo, home) == []
