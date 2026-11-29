"""Regression test for pytest not being findable by the model's commands in the Fire guest (K2.40).

In a real Fire run, `bash /opt/strangeclaw/skills/code-project/scripts/run_tests.sh
/workspace/demo` exited 2 with "no test runner detected" although the project had a
`pyproject.toml`. The script tries `command -v pytest`, then `python3 -m pytest`, and
both failed in the guest. The image installed apt's `python3-pytest`, which on
ubuntu:22.04 ships only `/usr/bin/pytest-3` (no `pytest`) for the *system* Python 3.10.
And `firecracker/rootfs/entrypoint.sh` puts `/opt/strangeclaw/.venv/bin` first on
`PATH` before it execs the agent, whose shell tool passes `PATH` through to the
model's commands (`SHELL_ENV_ALLOWLIST`). So the model's `python3` is the agent venv's
Python 3.11, which had no pytest.

The fix installs pytest into that agent venv, so `command -v pytest` resolves to
`/opt/strangeclaw/.venv/bin/pytest`. This test defends the pieces of that statically
(no Docker): the Dockerfile's venv `RUN` block pip-installs pytest into the venv, the
entrypoint puts the venv's `bin` first on `PATH` before the agent exec and the shell
tool still passes `PATH` through, `run_tests.sh` still detects pytest the two ways the
image supports, and the apt list no longer carries `python3-pytest` while still keeping
a system `python3` for the entrypoint's MMDS parser (which runs before the `PATH`
export).
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from agent.tools import SHELL_ENV_ALLOWLIST

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO_ROOT / "firecracker" / "rootfs" / "Dockerfile"
ENTRYPOINT = REPO_ROOT / "firecracker" / "rootfs" / "entrypoint.sh"
RUN_TESTS = REPO_ROOT / "skills" / "code-project" / "scripts" / "run_tests.sh"

VENV = "/opt/strangeclaw/.venv"
VENV_BIN = f"{VENV}/bin"


def _run_blocks(text: str) -> list[str]:
    """Each `RUN` instruction with backslash continuations joined and comments dropped."""
    blocks: list[str] = []
    current: list[str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if current is None:
            if not line.startswith("RUN "):
                continue
            line = line[len("RUN ") :]
            current = []
        elif line.startswith("#"):
            continue
        continues = line.endswith("\\")
        current.append(line.removesuffix("\\").strip())
        if not continues:
            blocks.append(" ".join(current))
            current = None
    return blocks


def _apt_packages(block: str) -> set[str]:
    """Package names from the `apt-get install` commands of one RUN block."""
    packages: set[str] = set()
    for command in block.split("&&"):
        words = shlex.split(command)
        if words[:2] != ["apt-get", "install"]:
            continue
        packages.update(word for word in words[2:] if not word.startswith("-"))
    return packages


def _all_apt_packages() -> set[str]:
    packages: set[str] = set()
    for block in _run_blocks(DOCKERFILE.read_text(encoding="utf-8")):
        packages |= _apt_packages(block)
    return packages


def _venv_block() -> str:
    blocks = [b for b in _run_blocks(DOCKERFILE.read_text(encoding="utf-8")) if "-m venv" in b]
    assert len(blocks) == 1, f"expected one RUN block that creates the venv, found {len(blocks)}"
    assert VENV in blocks[0]
    return blocks[0]


def test_dockerfile_pip_installs_pytest_into_the_agent_venv() -> None:
    installed: list[str] = []
    for command in _venv_block().split("&&"):
        words = shlex.split(command)
        if words[:2] == [f"{VENV_BIN}/pip", "install"]:
            installed.extend(word for word in words[2:] if not word.startswith("-"))
    names = {
        re.split(r"[<>=!~\[ ]", requirement, maxsplit=1)[0].lower() for requirement in installed
    }
    assert "pytest" in names, (
        f"firecracker/rootfs/Dockerfile must `{VENV_BIN}/pip install` pytest: the model's "
        f"PATH starts with {VENV_BIN}, so the venv is where `pytest` has to live. "
        f"The venv block installs {sorted(names)}."
    )


def test_entrypoint_puts_the_agent_venv_first_on_path_before_exec() -> None:
    lines = ENTRYPOINT.read_text(encoding="utf-8").splitlines()
    exports = [
        index
        for index, line in enumerate(lines)
        if line.strip().startswith("export PATH=")
        and line.split("=", 1)[1].strip('"').startswith(f"{VENV_BIN}:")
    ]
    assert exports, f'entrypoint.sh must `export PATH="{VENV_BIN}:..."` so the venv comes first'
    execs = [
        index
        for index, line in enumerate(lines)
        if line.strip().startswith("exec ") and "agent.agent" in line
    ]
    assert execs, "expected an `exec ... -m agent.agent` line in entrypoint.sh"
    assert exports[0] < execs[0], "the PATH export must come before the agent exec"


def test_shell_tool_passes_path_through_to_model_commands() -> None:
    assert "PATH" in SHELL_ENV_ALLOWLIST, (
        "without PATH in SHELL_ENV_ALLOWLIST the model's commands would not see the "
        "agent venv's pytest"
    )


def test_run_tests_detects_pytest_either_way_the_image_provides_it() -> None:
    script = RUN_TESTS.read_text(encoding="utf-8")
    assert "command -v pytest" in script
    assert "python3 -m pytest" in script


def test_apt_list_no_longer_relies_on_python3_pytest() -> None:
    assert "python3-pytest" not in _all_apt_packages(), (
        "apt's python3-pytest ships only pytest-3 for the system Python 3.10, which is "
        "not the python3 or pytest on the model's PATH"
    )


def test_a_system_python3_stays_for_the_entrypoint_mmds_parser() -> None:
    # The entrypoint parses MMDS with `python3 - ... <<'PY'` before the PATH export, so
    # it runs the system /usr/bin/python3. python3-pip depends on python3, and so does
    # software-properties-common; either keeps it, as would `python3` itself.
    packages = _all_apt_packages()
    assert packages & {"python3", "python3-pip", "software-properties-common"}, (
        "nothing in the apt lists pulls in a system python3 for the MMDS parser"
    )
    assert "python3 - " in ENTRYPOINT.read_text(encoding="utf-8")
