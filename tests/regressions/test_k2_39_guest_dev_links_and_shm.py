"""Regression test for the Fire guest's bare /dev (K2.39).

The guest kernel mounts a bare devtmpfs at `/dev` (`CONFIG_DEVTMPFS_MOUNT=y`) and
nothing in the boot chain (`/sbin/init` -> `tini` -> `entrypoint.sh`) filled it
in. There was no `/dev/fd`, `/dev/stdin`, `/dev/stdout` or `/dev/stderr`, so bash
process substitution (`cat <(echo ok)`) failed with `/dev/fd/63: No such file or
directory`, and no tmpfs at `/dev/shm`, so Python's `multiprocessing.Lock()`
raised FileNotFoundError from `sem_open`. Both are things a model's shell
commands reach for routinely.

This test defends against either going missing or becoming unsafe to repeat. It
parses `firecracker/rootfs/entrypoint.sh` (statically, reusing K2.38's parser)
and asserts the four links point where they should and that tmpfs is mounted at
`/dev/shm` with `nosuid,nodev,mode=1777` and a `size=` cap, after the proc mount
and before the line that `exec`s the agent. It then runs the function that holds
them under `sh`, with the `/dev/` paths rewritten into a scratch directory so
`[ -e ]` and `[ -L ]` act on real files, `mount`, `stat` and `mountpoint` replaced
by K2.38's fake mount table, and `ln` and `mkdir` recording each call before
running for real inside the scratch directory. It asserts that two runs mount
tmpfs once and create each link once, that nothing is done when everything is in
place (including a dangling symlink, a directory or a file standing where a link
would go), and that a failed `ln` or tmpfs mount stops the boot with a `FATAL`
line. Nothing touches the real `/dev`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.regressions.test_k2_38_guest_mounts_proc import (
    _FAKE_FS,
    _agent_exec_offset,
    _load,
    _mount_targets,
    _Script,
    _single_mount,
)

_LINKS = {
    "/dev/fd": "/proc/self/fd",
    "/dev/stdin": "/proc/self/fd/0",
    "/dev/stdout": "/proc/self/fd/1",
    "/dev/stderr": "/proc/self/fd/2",
}


def _link_commands(script: _Script) -> dict[str, tuple[int, str]]:
    """Each of the four /dev links the entrypoint creates: path -> (offset, target).

    A link is made either by `ln -s TARGET PATH` or by a helper function whose
    body runs `ln -s "$1" "$2"`, called as `helper TARGET PATH`.
    """
    helpers = {
        function.name
        for function in script.functions
        if re.search(r"\bln\s+-s\w*\s+\"\$1\"\s+\"\$2\"", function.source)
    }
    links: dict[str, tuple[int, str]] = {}
    for command in script.commands:
        words = command.words
        if words[0] == "ln" and len(words) >= 3 and words[-1] in _LINKS:
            links[words[-1]] = (command.offset, words[-2])
        elif words[0] in helpers and len(words) == 3 and words[2] in _LINKS:
            links[words[2]] = (command.offset, words[1])
    return links


def test_entrypoint_links_dev_fd_and_the_std_streams() -> None:
    _, script = _load()
    links = _link_commands(script)
    assert {path: target for path, (_, target) in links.items()} == _LINKS, (
        "firecracker/rootfs/entrypoint.sh must link /dev/fd and /dev/std{in,out,err} into "
        "/proc/self/fd; a bare devtmpfs has none, so bash process substitution fails."
    )


def test_entrypoint_links_dev_after_proc_and_before_it_starts_the_agent() -> None:
    _, script = _load()
    proc = script.reached_at(_single_mount(script, "proc", "/proc").offset)
    assert proc is not None
    agent = _agent_exec_offset(script)
    for path, (offset, _) in _link_commands(script).items():
        reached = script.reached_at(offset)
        assert reached is not None, f"the {path} link sits in a function nothing calls"
        assert proc < reached < agent, (
            f"{path} must be linked after /proc is mounted (it points into /proc/self) "
            "and before the entrypoint execs the agent"
        )


def test_entrypoint_mounts_a_capped_tmpfs_at_dev_shm_before_it_starts_the_agent() -> None:
    _, script = _load()
    mount = _single_mount(script, "tmpfs", "/dev/shm")
    reached = script.reached_at(mount.offset)
    assert reached is not None, (
        "the /dev/shm mount sits in a function nothing calls, so it is never mounted"
    )
    proc = script.reached_at(_single_mount(script, "proc", "/proc").offset)
    assert proc is not None
    assert proc < reached < _agent_exec_offset(script), (
        "/dev/shm must be mounted before the entrypoint execs the agent, or "
        "multiprocessing locks (sem_open) fail from the first command."
    )
    assert "nosuid" in mount.options
    assert "nodev" in mount.options
    assert "mode=1777" in mount.options
    assert any(re.fullmatch(r"size=\d+(%|[kKmMgG])?", option) for option in mount.options), (
        "the /dev/shm tmpfs needs a size= cap so a runaway writer cannot take all guest RAM"
    )


# --- Running the function under a scratch /dev and a fake mount table -------

_RECORD = r"""
import json
import os
import sys

tool, real, args = sys.argv[1], sys.argv[2], sys.argv[3:]
with open(os.environ["FAKE_FS_CALLS"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps([tool, *args]) + "\n")
if tool == "ln" and os.environ.get("FAKE_LN_FAIL"):
    print("ln: Permission denied", file=sys.stderr)
    sys.exit(1)
os.execv(real, [real, *args])
"""


def _dev_functions(script: _Script) -> list[str]:
    mount = _single_mount(script, "tmpfs", "/dev/shm")
    function = script.enclosing_function(mount.offset)
    assert function is not None, (
        "the /dev/shm mount is not inside a shell function, so this test cannot run it "
        "on its own; keep it in a function"
    )
    return [function.name]


def _run_dev(
    tmp_path: Path,
    *,
    populate: Callable[[Path], None] | None = None,
    shm_mounted: bool = False,
    failing: tuple[str, ...] = (),
    fail_ln: bool = False,
    runs: int = 2,
) -> tuple[subprocess.CompletedProcess[str], list[list[str]], Path]:
    """Run the /dev function `runs` times with /dev rewritten to `<tmp>/root/dev`.

    `populate` is called with the scratch /dev directory before the run, to put
    existing files or links in place. Returns the result, every recorded
    `mount`/`ln`/`mkdir` call (paths already under the scratch root) and the
    scratch /dev directory.
    """
    shell = shutil.which("dash") or shutil.which("sh")
    ln = shutil.which("ln")
    mkdir = shutil.which("mkdir")
    if shell is None or ln is None or mkdir is None:
        pytest.skip("no POSIX sh, ln or mkdir on PATH")
    _, script = _load()
    names = _dev_functions(script)

    root = tmp_path / "root"
    dev = root / "dev"
    dev.mkdir(parents=True)
    if populate is not None:
        populate(dev)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = tmp_path / "fake_fs.py"
    fake.write_text(_FAKE_FS, encoding="utf-8")
    record = tmp_path / "record.py"
    record.write_text(_RECORD, encoding="utf-8")
    for tool in ("mount", "stat", "mountpoint"):
        wrapper = bin_dir / tool
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "${{0##*/}}" "$@"\n', encoding="utf-8"
        )
        wrapper.chmod(0o755)
    for tool, real in (("ln", ln), ("mkdir", mkdir)):
        wrapper = bin_dir / tool
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{record}" "${{0##*/}}" "{real}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
    state = tmp_path / "mounted.json"
    state.write_text(json.dumps({f"{dev}/shm": "tmpfs"} if shm_mounted else {}), encoding="utf-8")
    calls = tmp_path / "calls.jsonl"
    calls.touch()

    # Point every /dev/... path at the scratch directory; /proc/self/... link
    # targets are left alone (they dangle there, which is fine).
    definitions = "\n".join(function.source for function in script.functions)
    definitions = definitions.replace("/dev/", f"{dev}/")
    body = "\n".join(names * runs)
    harness = f"set -eu\n{definitions}\n{body}\n"
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "FAKE_FS_STATE": str(state),
        "FAKE_FS_CALLS": str(calls),
        "FAKE_FS_FAIL": ",".join(failing),
        "FAKE_LN_FAIL": "1" if fail_ln else "",
    }
    result = subprocess.run(
        [shell, "-c", harness], env=env, capture_output=True, text=True, timeout=60, check=False
    )
    recorded = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
    return result, recorded, dev


def _ln_calls(recorded: list[list[str]], dev: Path) -> list[tuple[str, str]]:
    """(target, path) for each recorded `ln`, with the scratch prefix stripped."""
    calls: list[tuple[str, str]] = []
    for call in recorded:
        if call[0] == "ln":
            calls.append((call[-2], call[-1].replace(f"{dev}/", "/dev/")))
    return calls


def test_running_it_twice_mounts_tmpfs_once_and_creates_each_link_once(tmp_path: Path) -> None:
    result, recorded, dev = _run_dev(tmp_path)
    assert result.returncode == 0, result.stderr
    assert _mount_targets(recorded) == [("tmpfs", f"{dev}/shm")], (
        f"a second pass must find /dev/shm already a mount point and skip it; calls were {recorded}"
    )
    assert sorted(_ln_calls(recorded, dev)) == sorted((t, p) for p, t in _LINKS.items()), (
        f"each link must be made exactly once; calls were {recorded}"
    )
    for path, target in _LINKS.items():
        link = dev / path.removeprefix("/dev/")
        assert link.is_symlink()
        assert os.readlink(link) == target
    assert (dev / "shm").is_dir()


def test_options_passed_to_the_tmpfs_mount_match_the_script(tmp_path: Path) -> None:
    result, recorded, _ = _run_dev(tmp_path, runs=1)
    assert result.returncode == 0, result.stderr
    (mount_call,) = [call for call in recorded if call[0] == "mount"]
    options = mount_call[mount_call.index("-o") + 1].split(",")
    assert {"nosuid", "nodev", "mode=1777"} <= set(options)


def test_links_and_shm_already_in_place_are_left_alone(tmp_path: Path) -> None:
    def populate(dev: Path) -> None:
        for path, target in _LINKS.items():
            (dev / path.removeprefix("/dev/")).symlink_to(target)
        (dev / "shm").mkdir()

    result, recorded, _ = _run_dev(tmp_path, populate=populate, shm_mounted=True, runs=1)
    assert result.returncode == 0, result.stderr
    assert _mount_targets(recorded) == []
    assert [call for call in recorded if call[0] == "ln"] == []


@pytest.mark.parametrize("kind", ["dangling symlink", "directory", "file"])
def test_something_already_at_a_link_path_is_left_alone(tmp_path: Path, kind: str) -> None:
    def populate(dev: Path) -> None:
        stdin = dev / "stdin"
        if kind == "dangling symlink":
            stdin.symlink_to("/nonexistent/elsewhere")
        elif kind == "directory":
            stdin.mkdir()
        else:
            stdin.write_text("keep", encoding="utf-8")

    result, recorded, dev = _run_dev(tmp_path, populate=populate)
    assert result.returncode == 0, result.stderr
    made = {path for _, path in _ln_calls(recorded, dev)}
    assert made == set(_LINKS) - {"/dev/stdin"}, f"calls were {recorded}"
    stdin = dev / "stdin"
    if kind == "dangling symlink":
        assert os.readlink(stdin) == "/nonexistent/elsewhere"
    elif kind == "directory":
        assert stdin.is_dir() and list(stdin.iterdir()) == []
    else:
        assert stdin.read_text(encoding="utf-8") == "keep"


def test_a_failed_tmpfs_mount_stops_the_boot_with_a_fatal_line(tmp_path: Path) -> None:
    result, _, _ = _run_dev(tmp_path, failing=("tmpfs",), runs=1)
    assert result.returncode != 0
    assert "FATAL" in result.stderr
    assert "/dev/shm" in result.stderr


def test_a_failed_link_stops_the_boot_with_a_fatal_line(tmp_path: Path) -> None:
    result, _, _ = _run_dev(tmp_path, fail_ln=True, runs=1)
    assert result.returncode != 0
    assert "FATAL" in result.stderr
    assert "/dev/fd" in result.stderr


def test_the_tmpfs_check_does_not_trust_stat_alone() -> None:
    """`stat -f` calls devtmpfs "tmpfs" too, so a bare /dev/shm directory inside
    devtmpfs would look already mounted. The entrypoint must not decide on that."""
    _, script = _load()
    mount = _single_mount(script, "tmpfs", "/dev/shm")
    function = script.enclosing_function(mount.offset)
    assert function is not None
    assert "fs_type_is /dev/shm tmpfs" not in function.source
    assert "mountpoint" in function.source
