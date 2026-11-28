"""Regression test for the Fire guest booting without /proc mounted (K2.38).

The Fire guest boots `init=/sbin/init`, a shim that `exec`s
`/sbin/tini -- /sbin/entrypoint.sh`. The guest kernel mounts devtmpfs at `/dev`
on its own (`CONFIG_DEVTMPFS_MOUNT=y`), but nothing in that chain mounted
`/proc` or `/dev/pts`. In a real Fire run `pgrep` printed "Error: /proc must be
mounted", the agent logged `rss=n/a` on every iteration because it reads
`/proc/self/status`, and the gate's "no surviving child process" check could not
be made. Without devpts, `os.openpty()` -- which `shell_start` calls for a
`tty: true` session -- fails too, because the devtmpfs `/dev/ptmx` node needs a
devpts instance mounted at the sibling `/dev/pts`.

This test defends against either mount going missing or becoming unsafe to
repeat. It parses `firecracker/rootfs/entrypoint.sh` (statically, like K2.26's
test) and asserts that proc is mounted at `/proc` and devpts at `/dev/pts`
before the line that `exec`s the agent -- following a mount inside a shell
function to the place that function is first called at top level. It then runs
the function(s) holding the mounts under `sh`, twice, with `mount`, `stat`,
`mountpoint`, `mkdir` and `ln` replaced on `PATH` by a fake that records calls
and keeps a pretend mount table, and asserts each filesystem is mounted exactly
once, that nothing is mounted when both are already in place, and that a failed
mount stops the boot with a `FATAL` line.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = REPO_ROOT / "firecracker" / "rootfs" / "entrypoint.sh"

_FUNCTION_START = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\(\)\s*\{\s*$")
_CONTROL_OPERATORS = {"&&", "||", ";", ";;", "|", "&", "(", ")", "()"}
_RESERVED_PREFIXES = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}"}
_RESERVED_ALONE = {"fi", "done", "esac"}


@dataclass(frozen=True)
class _Function:
    name: str
    start: int
    end: int
    source: str


@dataclass(frozen=True)
class _Command:
    offset: int
    words: list[str]


@dataclass(frozen=True)
class _Mount:
    offset: int
    fstype: str
    options: list[str]
    target: str


@dataclass(frozen=True)
class _Script:
    functions: list[_Function]
    commands: list[_Command]

    def enclosing_function(self, offset: int) -> _Function | None:
        for function in self.functions:
            if function.start <= offset < function.end:
                return function
        return None

    def reached_at(self, offset: int, seen: frozenset[str] = frozenset()) -> int | None:
        """Where, at top level, the command at `offset` first gets to run.

        A top-level command runs where it stands. A command inside a function
        runs where that function is first called at top level (following calls
        made from other functions), or never, if nothing calls it.
        """
        function = self.enclosing_function(offset)
        if function is None:
            return offset
        if function.name in seen:
            return None
        reached = [
            position
            for command in self.commands
            if command.words[0] == function.name
            and (position := self.reached_at(command.offset, seen | {function.name})) is not None
        ]
        return min(reached) if reached else None


def _logical_lines(text: str) -> list[tuple[int, str]]:
    """The script's lines with backslash continuations joined, each with the
    offset of its first physical line."""
    lines: list[tuple[int, str]] = []
    parts: list[str] = []
    start = 0
    offset = 0
    for raw in text.splitlines(keepends=True):
        if not parts:
            start = offset
        offset += len(raw)
        body = raw.rstrip("\n")
        if body.endswith("\\"):
            parts.append(body[:-1])
            continue
        parts.append(body)
        lines.append((start, " ".join(parts)))
        parts = []
    if parts:
        lines.append((start, " ".join(parts)))
    return lines


def _simple_commands(line: str) -> list[list[str]]:
    """Split one logical line into simple commands, dropping reserved words.

    This is a lexer, not a shell parser: it is good enough to find which word
    stands in command position, which is all these checks need. A line it
    cannot tokenize (an unbalanced quote in the embedded Python, say) yields
    nothing.
    """
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return []
    commands: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if token in _CONTROL_OPERATORS:
            if current:
                commands.append(current)
            current = []
            continue
        if not current and (token in _RESERVED_PREFIXES or token in _RESERVED_ALONE):
            continue
        current.append(token)
    if current:
        commands.append(current)
    return commands


def _parse(text: str) -> _Script:
    lines = text.splitlines(keepends=True)
    functions: list[_Function] = []
    offset = 0
    open_function: tuple[str, int] | None = None
    for raw in lines:
        if open_function is None:
            match = _FUNCTION_START.match(raw.rstrip("\n"))
            if match is not None:
                open_function = (match.group(1), offset)
        elif raw.rstrip("\n").rstrip() == "}":
            name, start = open_function
            end = offset + len(raw)
            functions.append(_Function(name, start, end, text[start:end]))
            open_function = None
        offset += len(raw)

    commands: list[_Command] = []
    for line_offset, line in _logical_lines(text):
        if _FUNCTION_START.match(line):
            continue
        for words in _simple_commands(line):
            commands.append(_Command(line_offset, words))
    return _Script(functions, commands)


def _mounts(script: _Script) -> list[_Mount]:
    mounts: list[_Mount] = []
    for command in script.commands:
        if command.words[0] != "mount":
            continue
        fstype = ""
        options: list[str] = []
        positionals: list[str] = []
        words = iter(command.words[1:])
        for word in words:
            if word == "-t":
                fstype = next(words, "")
            elif word == "-o":
                options.extend(next(words, "").split(","))
            elif not word.startswith("-"):
                positionals.append(word)
        if positionals:
            mounts.append(_Mount(command.offset, fstype, options, positionals[-1]))
    return mounts


def _agent_exec_offset(script: _Script) -> int:
    for command in script.commands:
        if command.words[0] == "exec" and "agent.agent" in command.words:
            reached = script.reached_at(command.offset)
            assert reached is not None, "the line that execs the agent is never reached"
            return reached
    raise AssertionError("expected an `exec ... -m agent.agent` line in entrypoint.sh")


def _single_mount(script: _Script, fstype: str, target: str) -> _Mount:
    matches = [m for m in _mounts(script) if m.fstype == fstype and m.target == target]
    assert matches, (
        f"firecracker/rootfs/entrypoint.sh never runs `mount -t {fstype} ... {target}`; "
        "nothing else in the guest boot chain (/sbin/init -> tini -> entrypoint.sh) "
        "mounts it."
    )
    assert len(matches) == 1, f"expected one `mount -t {fstype}` for {target}, found {len(matches)}"
    return matches[0]


def _load() -> tuple[str, _Script]:
    text = ENTRYPOINT.read_text(encoding="utf-8")
    return text, _parse(text)


def test_entrypoint_mounts_proc_before_it_starts_the_agent() -> None:
    _, script = _load()
    mount = _single_mount(script, "proc", "/proc")
    reached = script.reached_at(mount.offset)
    assert reached is not None, (
        "the proc mount sits in a function nothing calls, so /proc is never mounted"
    )
    assert reached < _agent_exec_offset(script), (
        "/proc must be mounted before the entrypoint execs the agent: the agent reads "
        "/proc/self/status and the model's ps/pgrep need it from the first command."
    )


def test_entrypoint_mounts_devpts_before_it_starts_the_agent() -> None:
    _, script = _load()
    mount = _single_mount(script, "devpts", "/dev/pts")
    reached = script.reached_at(mount.offset)
    assert reached is not None, (
        "the devpts mount sits in a function nothing calls, so /dev/pts is never mounted"
    )
    assert reached < _agent_exec_offset(script), (
        "/dev/pts must be mounted before the entrypoint execs the agent, or a "
        "shell_start session with tty=true fails in os.openpty()."
    )
    # A private instance whose own ptmx is usable, so /dev/ptmx can point at it.
    assert "newinstance" in mount.options
    assert "ptmxmode=0666" in mount.options

    function = script.enclosing_function(mount.offset)
    scope = function.source if function is not None else ENTRYPOINT.read_text(encoding="utf-8")
    assert "/dev/ptmx" in scope, (
        "the devpts mount should come with a fallback for a missing /dev/ptmx, "
        "which os.openpty() opens"
    )


# --- Running the mount section under a fake mount table --------------------

_FAKE_FS = r"""
import json
import os
import sys
from pathlib import Path

tool, args = sys.argv[1], sys.argv[2:]
with Path(os.environ["FAKE_FS_CALLS"]).open("a", encoding="utf-8") as handle:
    handle.write(json.dumps([tool, *args]) + "\n")

state_path = Path(os.environ["FAKE_FS_STATE"])
mounted = json.loads(state_path.read_text(encoding="utf-8"))
failing = set(filter(None, os.environ.get("FAKE_FS_FAIL", "").split(",")))
magic = {"proc": "9fa0", "devpts": "1cd1", "ext2/ext3": "ef53"}

if tool == "mount":
    fstype, positionals, words = "", [], iter(args)
    for word in words:
        if word == "-t":
            fstype = next(words, "")
        elif word == "-o":
            next(words, None)
        elif not word.startswith("-"):
            positionals.append(word)
    if fstype in failing:
        print(f"mount: {positionals[-1]}: permission denied.", file=sys.stderr)
        sys.exit(32)
    mounted[positionals[-1]] = fstype
    state_path.write_text(json.dumps(mounted), encoding="utf-8")
elif tool == "stat":
    fmt = None
    for index, word in enumerate(args):
        if word in ("-c", "--format", "--printf") and index + 1 < len(args):
            fmt = args[index + 1]
        elif word.startswith(("--format=", "--printf=")):
            fmt = word.split("=", 1)[1]
    if ("-f" not in args and "--file-system" not in args) or fmt not in ("%T", "%t"):
        print(f"fake stat: unsupported arguments {args}", file=sys.stderr)
        sys.exit(2)
    fstype = mounted.get(args[-1], "ext2/ext3")
    print(fstype if fmt == "%T" else magic[fstype])
elif tool == "mountpoint":
    target = [word for word in args if not word.startswith("-")][-1]
    if target not in mounted:
        sys.exit(32)
elif tool in ("mkdir", "ln"):
    pass  # recorded above; never touch the host filesystem
"""

_FAKED_TOOLS = ("mount", "stat", "mountpoint", "mkdir", "ln")


def _mount_functions(script: _Script) -> list[str]:
    names: list[str] = []
    for fstype, target in (("proc", "/proc"), ("devpts", "/dev/pts")):
        mount = _single_mount(script, fstype, target)
        function = script.enclosing_function(mount.offset)
        assert function is not None, (
            f"the {fstype} mount is not inside a shell function, so this test cannot "
            "run it on its own; keep the boot-time mounts in a function"
        )
        if function.name not in names:
            names.append(function.name)
    return names


def _run_mounts(
    tmp_path: Path,
    *,
    already_mounted: dict[str, str],
    failing: tuple[str, ...] = (),
    runs: int = 2,
) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    shell = shutil.which("dash") or shutil.which("sh")
    if shell is None:
        pytest.skip("no POSIX sh on PATH")
    _, script = _load()
    names = _mount_functions(script)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = tmp_path / "fake_fs.py"
    fake.write_text(_FAKE_FS, encoding="utf-8")
    for tool in _FAKED_TOOLS:
        wrapper = bin_dir / tool
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "${{0##*/}}" "$@"\n', encoding="utf-8"
        )
        wrapper.chmod(0o755)
    state = tmp_path / "mounted.json"
    state.write_text(json.dumps(already_mounted), encoding="utf-8")
    calls = tmp_path / "calls.jsonl"
    calls.touch()

    definitions = "\n".join(function.source for function in script.functions)
    body = "\n".join(names * runs)
    harness = f"set -eu\n{definitions}\n{body}\n"
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "FAKE_FS_STATE": str(state),
        "FAKE_FS_CALLS": str(calls),
        "FAKE_FS_FAIL": ",".join(failing),
    }
    result = subprocess.run(
        [shell, "-c", harness], env=env, capture_output=True, text=True, timeout=60, check=False
    )
    recorded = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
    return result, recorded


def _mount_targets(recorded: list[list[str]]) -> list[tuple[str, str]]:
    targets: list[tuple[str, str]] = []
    for call in recorded:
        if call[0] != "mount":
            continue
        fstype, positionals, words = "", [], iter(call[1:])
        for word in words:
            if word == "-t":
                fstype = next(words, "")
            elif word == "-o":
                next(words, None)
            elif not word.startswith("-"):
                positionals.append(word)
        targets.append((fstype, positionals[-1]))
    return targets


def test_running_the_mounts_twice_mounts_each_filesystem_once(tmp_path: Path) -> None:
    result, recorded = _run_mounts(tmp_path, already_mounted={})
    assert result.returncode == 0, result.stderr
    assert sorted(_mount_targets(recorded)) == [("devpts", "/dev/pts"), ("proc", "/proc")], (
        "a second pass over the boot-time mounts must find them in place and skip "
        f"them; mount calls were {recorded}"
    )


def test_filesystems_already_in_place_are_not_mounted_again(tmp_path: Path) -> None:
    result, recorded = _run_mounts(
        tmp_path, already_mounted={"/proc": "proc", "/dev/pts": "devpts"}, runs=1
    )
    assert result.returncode == 0, result.stderr
    assert _mount_targets(recorded) == []


@pytest.mark.parametrize(("fstype", "target"), [("proc", "/proc"), ("devpts", "/dev/pts")])
def test_a_failed_mount_stops_the_boot_with_a_fatal_line(
    tmp_path: Path, fstype: str, target: str
) -> None:
    result, _ = _run_mounts(tmp_path, already_mounted={}, failing=(fstype,), runs=1)
    assert result.returncode != 0
    assert "FATAL" in result.stderr
    assert target in result.stderr
