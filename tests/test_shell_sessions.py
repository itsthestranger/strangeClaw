"""Tests for the background shell session manager.

Covers the process lifecycle (start, poll, write, kill, watchdog), the bounded
ring buffer under a large spew, pty mode, the session-count limit, and that no
child is left as a zombie once a session ends.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator

import pytest

from agent.shell_sessions import (
    SessionLimitReached,
    SessionManager,
    SessionNotFound,
    ShellSessionError,
)


def _env() -> dict[str, str]:
    """A minimal child environment, mirroring the shell tool's allowlist."""
    env: dict[str, str] = {}
    for name in ("PATH", "HOME", "LANG", "TERM", "TZ"):
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    return env


@pytest.fixture
def manager() -> Iterator[SessionManager]:
    mgr = SessionManager(
        max_sessions=4,
        buffer_bytes=64 * 1024,
        max_seconds=30.0,
        env_builder=_env,
    )
    try:
        yield mgr
    finally:
        mgr.shutdown()


def _drain(
    mgr: SessionManager,
    session_id: str,
    deadline_seconds: float = 5.0,
    max_chars: int = 100_000,
) -> tuple[str, int | None]:
    """Poll until the session exits and its output is drained."""
    deadline = time.monotonic() + deadline_seconds
    collected: list[str] = []
    exit_code: int | None = None
    while time.monotonic() < deadline:
        result = mgr.poll(session_id, yield_seconds=0.5, max_chars=max_chars)
        collected.append(str(result["new_output"]))
        exit_code = result["exit_code"]
        if exit_code is not None and not result["new_output"]:
            break
    return "".join(collected), exit_code


def test_start_and_poll_collects_output_and_exit_code(manager: SessionManager) -> None:
    session_id = manager.start("echo hello-sessions; exit 3")

    output, exit_code = _drain(manager, session_id)

    assert "hello-sessions" in output
    assert exit_code == 3


def test_poll_returns_early_when_the_process_exits(manager: SessionManager) -> None:
    session_id = manager.start("exit 0")

    started = time.monotonic()
    result = manager.poll(session_id, yield_seconds=20.0, max_chars=1000)
    elapsed = time.monotonic() - started

    # A 20s yield must not be spent once the child is gone.
    assert result["exit_code"] == 0
    assert elapsed < 5.0


def test_poll_respects_max_chars_and_keeps_the_remainder(manager: SessionManager) -> None:
    session_id = manager.start("printf 'abcdefghij'")

    first = manager.poll(session_id, yield_seconds=5.0, max_chars=4)
    assert first["new_output"] == "abcd"

    rest = ""
    deadline = time.monotonic() + 5.0
    while len(rest) < 6 and time.monotonic() < deadline:
        rest += str(manager.poll(session_id, yield_seconds=0.5, max_chars=100)["new_output"])
    assert rest == "efghij"


def test_multibyte_output_survives_a_character_sized_budget(manager: SessionManager) -> None:
    session_id = manager.start("printf 'a\\xc3\\xa9b'")

    collected = ""
    deadline = time.monotonic() + 5.0
    while len(collected) < 3 and time.monotonic() < deadline:
        collected += str(manager.poll(session_id, yield_seconds=0.5, max_chars=1)["new_output"])

    assert collected == "aéb"


def test_stdin_round_trip(manager: SessionManager) -> None:
    script = (
        "import sys; line = sys.stdin.readline(); "
        "sys.stdout.write('got:' + line); sys.stdout.flush()"
    )
    session_id = manager.start(f"python3 -c {script!r}")

    written = manager.write(session_id, "ping\n")
    assert written == len("ping\n")

    output, exit_code = _drain(manager, session_id)
    assert "got:ping" in output
    assert exit_code == 0


def test_tty_mode_gives_the_child_a_terminal(manager: SessionManager) -> None:
    session_id = manager.start(
        "python3 -c 'import sys; print(\"isatty\", sys.stdout.isatty())'",
        tty=True,
    )

    output, exit_code = _drain(manager, session_id)

    assert "isatty True" in output
    assert exit_code == 0


def test_unknown_session_id_raises_session_not_found(manager: SessionManager) -> None:
    with pytest.raises(SessionNotFound):
        manager.poll("deadbe", yield_seconds=0.0)
    with pytest.raises(SessionNotFound):
        manager.write("deadbe", "x\n")
    with pytest.raises(SessionNotFound):
        manager.kill("deadbe")


def test_max_sessions_is_enforced(manager: SessionManager) -> None:
    for _ in range(4):
        manager.start("sleep 30")

    with pytest.raises(SessionLimitReached):
        manager.start("sleep 30")

    assert len([entry for entry in manager.list() if entry["running"]]) == 4


def test_list_reports_running_and_finished_sessions(manager: SessionManager) -> None:
    finished = manager.start("exit 5")
    running = manager.start("sleep 30")
    _drain(manager, finished)

    entries = {str(entry["session_id"]): entry for entry in manager.list()}

    assert entries[finished]["running"] is False
    assert entries[finished]["exit_code"] == 5
    assert entries[running]["running"] is True
    assert entries[running]["exit_code"] is None
    assert entries[running]["elapsed_seconds"] >= 0.0


def test_info_describes_one_session_in_the_list_shape(manager: SessionManager) -> None:
    session_id = manager.start("sleep 30")

    info = manager.info(session_id)

    assert info == next(e for e in manager.list() if e["session_id"] == session_id)
    assert info["pending_chars"] == 0
    with pytest.raises(SessionNotFound):
        manager.info("deadbe")


def test_pending_chars_reports_what_a_budgeted_poll_left_behind(manager: SessionManager) -> None:
    session_id = manager.start("printf 'abcdefghij'")

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if manager.poll(session_id, yield_seconds=0.5, max_chars=4)["new_output"]:
            break

    info = manager.info(session_id)
    # Whatever decoded past the 4-character budget is held for the next poll, so
    # a caller can tell there is more to read without polling again.
    assert info["pending_chars"] + info["buffered_bytes"] > 0


def test_reset_kills_and_forgets_every_session(manager: SessionManager) -> None:
    """The task-boundary operation: nothing survives, not even the id."""
    session_id = manager.start("sleep 60")
    pid = int(manager.info(session_id)["pid"])

    running = manager.reset()

    assert running == 1
    assert manager.list() == []
    with pytest.raises(SessionNotFound):
        manager.poll(session_id, yield_seconds=0.0)
    with pytest.raises(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)


def test_reset_leaves_the_manager_usable(manager: SessionManager) -> None:
    manager.start("sleep 60")
    manager.reset()

    session_id = manager.start("echo after-reset")

    output, exit_code = _drain(manager, session_id)
    assert "after-reset" in output
    assert exit_code == 0


def test_write_to_a_finished_session_raises(manager: SessionManager) -> None:
    session_id = manager.start("exit 0")
    _drain(manager, session_id)

    with pytest.raises(ShellSessionError):
        manager.write(session_id, "too late\n")


@pytest.mark.slow
def test_buffer_bound_holds_under_a_large_spew(manager: SessionManager) -> None:
    session_id = manager.start("python3 -c 'import sys; sys.stdout.write(\"x\" * 10_000_000)'")

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        entry = next(e for e in manager.list() if e["session_id"] == session_id)
        if not entry["running"] and int(entry["dropped_bytes"]) > 0:
            break
        time.sleep(0.05)

    entry = next(e for e in manager.list() if e["session_id"] == session_id)
    assert int(entry["dropped_bytes"]) > 0
    assert int(entry["buffered_bytes"]) <= 64 * 1024

    result = manager.poll(session_id, yield_seconds=1.0, max_chars=1000)
    assert len(str(result["new_output"])) == 1000
    assert int(result["dropped_bytes"]) > 0


@pytest.mark.slow
def test_watchdog_kills_a_session_past_max_seconds() -> None:
    mgr = SessionManager(
        max_sessions=2,
        buffer_bytes=4096,
        max_seconds=0.5,
        env_builder=_env,
    )
    try:
        session_id = mgr.start("sleep 60")
        deadline = time.monotonic() + 8.0
        exit_code: int | None = None
        while time.monotonic() < deadline and exit_code is None:
            exit_code = mgr.poll(session_id, yield_seconds=0.5, max_chars=100)["exit_code"]
        assert exit_code is not None
        entry = next(e for e in mgr.list() if e["session_id"] == session_id)
        assert entry["timed_out"] is True
        assert entry["running"] is False
    finally:
        mgr.shutdown()


def test_kill_all_reaps_every_child(manager: SessionManager) -> None:
    ids = [manager.start("sleep 60") for _ in range(3)]
    pids = [int(entry["pid"]) for entry in manager.list()]

    killed = manager.kill_all()

    assert killed == 3
    for session_id in ids:
        entry = next(e for e in manager.list() if e["session_id"] == session_id)
        assert entry["running"] is False
        assert entry["exit_code"] is not None
    for pid in pids:
        # The child was waited on, so it is no longer ours to reap: waitpid
        # must report that there is no such child rather than a zombie.
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
