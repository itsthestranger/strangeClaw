"""Regression test for `shell.workdir` bypassing the path policy (K2.24).

`agent/files.py` claimed that every model-authored path — `file_read`,
`list_dir`, `file_write`, `file_edit` and "`shell`'s `workdir`" — funnelled
through `PathPolicy`. `workdir` did not. `_resolve_workdir` asked only that the
string name an existing directory and it called `expanduser()`, the exact
spelling the file tools refuse: a `Tools` whose only root was a temp outputs
directory accepted `workdir="/etc"` and `workdir="~"` while `file_read` refused
the same paths. `shell_start` shared the helper and the gap. The K1.7 entry had
recorded that `workdir` "must also pass the path policy once K2.1 lands".

Not a privilege escalation — a `shell` command can `cd` anywhere its uid
reaches — but a documentation claim the code did not honour, and two arguments
of one tool disagreeing about `~`. `workdir` now resolves through the same
policy the file tools use, fails closed when the roots could not be built, and
quotes only what the caller supplied in a refusal.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from agent.llm_types import ToolCall
from agent.tools import SHELL_SESSIONS_TOGGLE, ToolResult, Tools


def _config(root: Path, *, sessions: bool = False) -> dict[str, Any]:
    config: dict[str, Any] = {"files": {"allowed_roots": [str(root)]}}
    if sessions:
        config["tools"] = {SHELL_SESSIONS_TOGGLE: True}
    return config


def _shell(tools: Tools, workdir: str) -> ToolResult:
    return tools.execute(ToolCall(tool="shell", args={"command": "pwd", "workdir": workdir}))


def _poll(session_id: str) -> ToolCall:
    return ToolCall(tool="shell_poll", args={"session_id": session_id, "wait_seconds": 1})


def _data(result: ToolResult) -> dict[str, Any]:
    """The JSON object inside an observation's DATA markers."""
    body = result.stdout.split("--- BEGIN DATA ---\n", 1)[1].rsplit("\n--- END DATA ---", 1)[0]
    loaded = json.loads(body)
    assert isinstance(loaded, dict)
    return loaded


@pytest.fixture
def rooted(tmp_path: Path) -> Path:
    """An allowed root with a directory inside it and a directory beside it."""
    (tmp_path / "root").mkdir()
    (tmp_path / "root" / "inner").mkdir()
    (tmp_path / "outside").mkdir()
    return tmp_path / "root"


def test_absolute_path_outside_the_roots_is_refused(rooted: Path) -> None:
    tools = Tools(config=_config(rooted), output_dir=str(rooted))

    result = _shell(tools, "/etc")

    assert result.exit_code == 1
    assert result.stderr == "shell.workdir: Path is outside the allowed roots: '/etc'"


def test_home_expansion_is_refused_rather_than_performed(rooted: Path) -> None:
    tools = Tools(config=_config(rooted), output_dir=str(rooted))

    result = _shell(tools, "~")

    assert result.exit_code == 1
    assert "home expansion is not performed" in result.stderr
    # The refusal must not hand back the directory `~` would have expanded to.
    assert str(Path.home()) not in result.stderr


def test_traversal_segment_is_refused(rooted: Path) -> None:
    tools = Tools(config=_config(rooted), output_dir=str(rooted))

    result = _shell(tools, f"{rooted}/inner/../../outside")

    assert result.exit_code == 1
    assert "must not contain '..' segments" in result.stderr


def test_missing_directory_inside_a_root_is_refused(rooted: Path) -> None:
    tools = Tools(config=_config(rooted), output_dir=str(rooted))

    result = _shell(tools, str(rooted / "absent"))

    assert result.exit_code == 1
    assert "shell.workdir does not exist" in result.stderr


def test_a_file_is_refused_as_a_workdir(rooted: Path) -> None:
    (rooted / "file.txt").write_text("x", encoding="utf-8")
    tools = Tools(config=_config(rooted), output_dir=str(rooted))

    result = _shell(tools, str(rooted / "file.txt"))

    assert result.exit_code == 1
    assert "shell.workdir is not a directory" in result.stderr


def test_symlink_inside_a_root_pointing_out_of_it_is_refused(rooted: Path) -> None:
    outside = rooted.parent / "outside"
    (rooted / "escape").symlink_to(outside)
    tools = Tools(config=_config(rooted), output_dir=str(rooted))

    result = _shell(tools, str(rooted / "escape"))

    assert result.exit_code == 1
    assert "Path is outside the allowed roots" in result.stderr
    # The refusal echoes the link the model named, never where it pointed.
    assert str(outside) not in result.stderr
    assert str(rooted / "escape") in result.stderr


def test_directory_inside_a_root_still_runs_the_command_there(rooted: Path) -> None:
    tools = Tools(config=_config(rooted), output_dir=str(rooted))

    result = _shell(tools, str(rooted / "inner"))

    assert result.exit_code == 0
    assert result.stdout.strip() == str((rooted / "inner").resolve())


def test_shell_start_applies_the_same_policy(rooted: Path) -> None:
    tools = Tools(config=_config(rooted, sessions=True), output_dir=str(rooted))
    try:
        refused = tools.execute(
            ToolCall(tool="shell_start", args={"command": "pwd", "workdir": "/etc"})
        )
        started = tools.execute(
            ToolCall(
                tool="shell_start",
                args={"command": "pwd", "workdir": str(rooted / "inner")},
            )
        )
        assert started.exit_code == 0, started.stderr
        session_id = _data(started)["session_id"]
        printed = ""
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and str(rooted / "inner") not in printed:
            printed += str(_data(tools.execute(_poll(session_id)))["output"])
    finally:
        tools.shutdown()

    assert refused.exit_code == 1
    assert refused.stderr == "shell_start.workdir: Path is outside the allowed roots: '/etc'"
    assert str((rooted / "inner").resolve()) in printed


def test_workdir_is_refused_when_the_root_allowlist_could_not_be_built(rooted: Path) -> None:
    # A files config the runtime cannot turn into roots drops the file tools off
    # the surface; `workdir` fails closed with them rather than running unchecked.
    tools = Tools(config={"files": {"allowed_roots": []}}, output_dir=str(rooted))

    result = _shell(tools, str(rooted / "inner"))

    assert result.exit_code == 1
    assert result.stderr.startswith("shell.workdir is unavailable:")


def test_omitting_workdir_still_uses_the_default_cwd(rooted: Path) -> None:
    tools = Tools(config=_config(rooted), output_dir=str(rooted))

    result = tools.execute(ToolCall(tool="shell", args={"command": "pwd"}))

    assert result.exit_code == 0
    assert result.stdout.strip() == str(Path.cwd())
