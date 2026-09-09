"""Background shell session manager.

Long-running commands — a dev server, a full test suite, `npm install` — do not
fit the one-shot shell tool, whose `timeout_seconds` kills anything that
outlives it and blocks the agent loop until it does. This module runs those
commands as detached background sessions that the agent can poll for new
output, write to, list, and kill, so waiting is voluntary and bounded.

Stdlib only and thread-safe. One daemon reader thread per session drains the
child's output into a bounded ring buffer, a single watchdog thread enforces
the per-session wall-clock limit, and one manager-level condition variable
guards every mutation and wakes waiting pollers as soon as output arrives or a
child exits. Bytes are decoded to text at poll time rather than at read time,
so a multibyte character split across two reads (or across two polls) survives
instead of turning into replacement characters.

The child environment is not inherited: the manager is constructed with an
``env_builder`` callable and uses whatever mapping it returns, which is how
`agent/tools.py` builds the one-shot shell environment from an explicit
allowlist. The tools that expose sessions to the model are layered on top of
this module; nothing here knows about tool schemas or the agent loop.
"""

from __future__ import annotations

import codecs
import os
import secrets
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

# Hard ceiling on how long a single `poll` may block. A poll is the agent's way
# of *choosing* to wait, but it must never hold the loop long enough to look
# like a hang, so callers cannot ask for more than this.
MAX_YIELD_SECONDS = 30.0

# How much the reader thread asks for per `os.read`. Large enough that a
# chatty child does not spin the thread, small enough to stay responsive.
_READ_CHUNK_BYTES = 65536

# Grace period between SIGTERM and SIGKILL when killing a session.
_TERM_GRACE_SECONDS = 2.0

# Watchdog polling interval. The wall-clock limit is coarse by nature, so this
# only needs to be fine enough that an overrun is noticed promptly.
_WATCHDOG_INTERVAL_SECONDS = 0.2

# UTF-8 encodes a character in at most four bytes, so this converts a caller's
# character budget into a safe byte budget to pull off the ring.
_MAX_UTF8_BYTES_PER_CHAR = 4


class ShellSessionError(RuntimeError):
    """Base class for background-session failures a caller can report."""


class SessionNotFound(ShellSessionError):
    """Raised when a session id does not name a session this manager owns."""


class SessionLimitReached(ShellSessionError):
    """Raised when starting a session would exceed ``max_sessions``."""


class SessionStartFailed(ShellSessionError):
    """Raised when the child process could not be spawned at all."""


@dataclass
class _Session:
    """Mutable state for one background child process.

    Every field except ``io_lock``/``proc``/``read_fd``/``write_fd`` is guarded
    by the manager's condition variable. The two fds and ``io_closed`` are
    guarded by ``io_lock`` instead: the reader thread closes them only after
    its read loop has ended, so a concurrent `write` can never land on a
    recycled descriptor.
    """

    session_id: str
    command: str
    workdir: str | None
    tty: bool
    proc: subprocess.Popen[bytes]
    read_fd: int
    write_fd: int
    started_at: float
    decoder: codecs.IncrementalDecoder
    io_lock: threading.Lock = field(default_factory=threading.Lock)
    io_closed: bool = False
    buffer: bytearray = field(default_factory=bytearray)
    dropped_bytes: int = 0
    pending_text: str = ""
    at_eof: bool = False
    exit_code: int | None = None
    finished_at: float | None = None
    timed_out: bool = False

    def elapsed_seconds(self, now: float) -> float:
        return (self.finished_at if self.finished_at is not None else now) - self.started_at


class SessionManager:
    """Starts, polls, feeds, and kills background shell sessions.

    Args:
        max_sessions: Maximum number of *running* sessions at once. Finished
            sessions stay listable but do not hold a slot.
        buffer_bytes: Per-session cap on undelivered output. The ring drops the
            oldest bytes past the cap and counts them in ``dropped_bytes``, so a
            runaway process costs a bounded amount of memory and the caller is
            told what it missed rather than being quietly lied to.
        max_seconds: Wall-clock limit per session; the watchdog kills sessions
            that outlive it.
        env_builder: Called once per `start` to build the child environment.
    """

    def __init__(
        self,
        max_sessions: int,
        buffer_bytes: int,
        max_seconds: float,
        env_builder: Callable[[], dict[str, str]],
    ) -> None:
        if max_sessions < 1:
            raise ValueError("max_sessions must be at least 1")
        if buffer_bytes < 1024:
            raise ValueError("buffer_bytes must be at least 1024")
        if max_seconds <= 0:
            raise ValueError("max_seconds must be positive")
        self._max_sessions = max_sessions
        self._buffer_bytes = buffer_bytes
        self._max_seconds = float(max_seconds)
        self._env_builder = env_builder
        self._cond = threading.Condition()
        self._sessions: dict[str, _Session] = {}
        self._stopping = threading.Event()
        self._watchdog: threading.Thread | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self, command: str, workdir: str | None = None, tty: bool = False) -> str:
        """Spawn ``command`` in its own process group and return its session id.

        The child runs under `bash -lc`, matching the one-shot shell tool, in a
        new session (`start_new_session=True`) so that killing it can target the
        whole process group rather than just the shell.
        """
        if not command.strip():
            raise ShellSessionError("command must not be empty")

        env = self._env_builder()
        with self._cond:
            running = sum(1 for s in self._sessions.values() if s.exit_code is None)
            if running >= self._max_sessions:
                raise SessionLimitReached(
                    f"Too many background sessions: {running} of {self._max_sessions} are "
                    "running. Kill one before starting another."
                )
            session = self._spawn_locked(command, workdir, tty, env)
            self._sessions[session.session_id] = session

        reader = threading.Thread(
            target=self._read_loop,
            args=(session,),
            name=f"shell-session-{session.session_id}",
            daemon=True,
        )
        reader.start()
        self._ensure_watchdog()
        return session.session_id

    def _spawn_locked(
        self,
        command: str,
        workdir: str | None,
        tty: bool,
        env: dict[str, str],
    ) -> _Session:
        """Create the child process. Caller holds the condition lock."""
        master_fd: int | None = None
        slave_fd: int | None = None
        try:
            if tty:
                master_fd, slave_fd = os.openpty()
                proc = subprocess.Popen(
                    ["bash", "-lc", command],
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    env=env,
                    cwd=workdir,
                    start_new_session=True,
                    close_fds=True,
                )
                os.close(slave_fd)
                slave_fd = None
                read_fd = master_fd
                write_fd = master_fd
            else:
                proc = subprocess.Popen(
                    ["bash", "-lc", command],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    env=env,
                    cwd=workdir,
                    start_new_session=True,
                    close_fds=True,
                )
                assert proc.stdout is not None and proc.stdin is not None
                read_fd = proc.stdout.fileno()
                write_fd = proc.stdin.fileno()
        except (OSError, ValueError) as exc:
            for fd in (master_fd, slave_fd):
                if fd is not None:
                    _close_quietly(fd)
            raise SessionStartFailed(f"Failed to start background session: {exc}") from exc

        return _Session(
            session_id=_new_session_id(self._sessions),
            command=command,
            workdir=workdir,
            tty=tty,
            proc=proc,
            read_fd=read_fd,
            write_fd=write_fd,
            started_at=time.monotonic(),
            decoder=codecs.getincrementaldecoder("utf-8")("replace"),
        )

    # ------------------------------------------------------------------
    # Reader thread
    # ------------------------------------------------------------------

    def _read_loop(self, session: _Session) -> None:
        """Drain the child's output into the ring until EOF, then reap it."""
        while True:
            try:
                chunk = os.read(session.read_fd, _READ_CHUNK_BYTES)
            except InterruptedError:
                continue
            except OSError:
                # A pty master reports EIO (and a closed fd EBADF) once the
                # last slave is gone; that is this transport's EOF, not a
                # failure. Any other error leaves the descriptor unusable,
                # which ends the loop just the same.
                break
            if not chunk:
                break
            with self._cond:
                self._append_locked(session, chunk)
                self._cond.notify_all()

        with self._cond:
            session.at_eof = True
            self._cond.notify_all()

        # `wait` reaps the child, so no zombie survives the session.
        try:
            code = session.proc.wait()
        except OSError:
            code = -1
        self._close_io(session)
        with self._cond:
            self._finish_locked(session, code)
            self._cond.notify_all()

    def _append_locked(self, session: _Session, chunk: bytes) -> None:
        """Append to the ring, dropping the oldest bytes past the cap."""
        session.buffer.extend(chunk)
        overflow = len(session.buffer) - self._buffer_bytes
        if overflow > 0:
            del session.buffer[:overflow]
            session.dropped_bytes += overflow

    def _finish_locked(self, session: _Session, code: int) -> None:
        if session.exit_code is None:
            session.exit_code = code
            session.finished_at = time.monotonic()

    def _close_io(self, session: _Session) -> None:
        """Close the session's descriptors once the reader is done with them."""
        with session.io_lock:
            if session.io_closed:
                return
            session.io_closed = True
            if session.tty:
                _close_quietly(session.read_fd)
            else:
                for stream in (session.proc.stdout, session.proc.stdin):
                    if stream is not None and not stream.closed:
                        try:
                            stream.close()
                        except OSError:
                            pass

    # ------------------------------------------------------------------
    # Polling and input
    # ------------------------------------------------------------------

    def poll(
        self,
        session_id: str,
        yield_seconds: float = 0.0,
        max_chars: int = 8000,
    ) -> dict[str, Any]:
        """Return new output for a session, optionally waiting for some.

        Blocks up to ``yield_seconds`` (clamped to `MAX_YIELD_SECONDS`) for
        output that has not been returned before, waking early the moment the
        child writes something or exits. At most ``max_chars`` characters come
        back; the remainder stays unread for the next poll.

        Returns a dict with ``new_output``, ``exit_code`` (None while running),
        ``dropped_bytes`` (cumulative for the session), and ``elapsed_seconds``.
        """
        wait_for = max(0.0, min(float(yield_seconds), MAX_YIELD_SECONDS))
        budget = max(1, int(max_chars))
        deadline = time.monotonic() + wait_for
        with self._cond:
            session = self._require_locked(session_id)
            while not (session.pending_text or session.buffer or session.exit_code is not None):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            new_output = self._take_output_locked(session, budget)
            return {
                "new_output": new_output,
                "exit_code": session.exit_code,
                "dropped_bytes": session.dropped_bytes,
                "elapsed_seconds": round(session.elapsed_seconds(time.monotonic()), 3),
            }

    def _take_output_locked(self, session: _Session, max_chars: int) -> str:
        """Decode up to ``max_chars`` characters off the ring and return them.

        Decoding happens here rather than in the reader thread so that a
        character split across two reads is joined by the incremental decoder
        instead of being mangled. Whatever decodes past the budget is held in
        ``pending_text`` and handed over by the next poll.
        """
        needed = max_chars - len(session.pending_text)
        if needed > 0 and session.buffer:
            take = min(len(session.buffer), needed * _MAX_UTF8_BYTES_PER_CHAR)
            chunk = bytes(session.buffer[:take])
            del session.buffer[:take]
            final = session.at_eof and not session.buffer
            session.pending_text += session.decoder.decode(chunk, final)
        text = session.pending_text[:max_chars]
        session.pending_text = session.pending_text[max_chars:]
        return text

    def write(self, session_id: str, chars: str) -> int:
        """Send ``chars`` to the session's stdin and return the bytes written.

        Callers supply their own newline: a line-buffered child reads nothing
        until one arrives.
        """
        with self._cond:
            session = self._require_locked(session_id)
            if session.exit_code is not None:
                raise ShellSessionError(f"Session {session_id} has already exited.")
        data = chars.encode("utf-8")
        with session.io_lock:
            if session.io_closed:
                raise ShellSessionError(f"Session {session_id} no longer accepts input.")
            written = 0
            try:
                while written < len(data):
                    written += os.write(session.write_fd, data[written:])
            except OSError as exc:
                raise ShellSessionError(f"Failed to write to session {session_id}: {exc}") from exc
        return written

    # ------------------------------------------------------------------
    # Killing and inspection
    # ------------------------------------------------------------------

    def kill(self, session_id: str) -> int | None:
        """Terminate a session's process group and return its exit code.

        SIGTERM first, then SIGKILL after a short grace period. The child is
        waited on either way, so it is reaped rather than left a zombie.
        """
        with self._cond:
            session = self._require_locked(session_id)
        return self._kill_session(session)

    def kill_all(self) -> int:
        """Kill every running session. Returns how many were still running."""
        with self._cond:
            running = [s for s in self._sessions.values() if s.exit_code is None]
        for session in running:
            self._kill_session(session)
        return len(running)

    def _kill_session(self, session: _Session, timed_out: bool = False) -> int | None:
        if session.exit_code is not None:
            return session.exit_code
        if timed_out:
            with self._cond:
                session.timed_out = True
        self._signal_group(session, signal.SIGTERM)
        code = self._wait_for_exit(session, _TERM_GRACE_SECONDS)
        if code is None:
            self._signal_group(session, signal.SIGKILL)
            code = self._wait_for_exit(session, _TERM_GRACE_SECONDS)
        if code is None:
            # The reader thread may be sitting in its own blocking `wait`, in
            # which case it reaped the child and our timed wait timed out on
            # the internal lock rather than on the process.
            code = session.proc.returncode
        if code is not None:
            with self._cond:
                self._finish_locked(session, code)
                self._cond.notify_all()
        return code

    @staticmethod
    def _signal_group(session: _Session, sig: int) -> None:
        try:
            os.killpg(os.getpgid(session.proc.pid), sig)
        except (ProcessLookupError, PermissionError):
            # Already gone, or not ours to signal; the wait below settles it.
            pass
        except OSError:
            try:
                session.proc.send_signal(sig)
            except (ProcessLookupError, OSError):
                pass

    @staticmethod
    def _wait_for_exit(session: _Session, timeout: float) -> int | None:
        try:
            return session.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def list(self) -> Sequence[dict[str, Any]]:
        """Describe every session this manager owns, running or finished."""
        now = time.monotonic()
        with self._cond:
            return [_describe(session, now) for session in self._sessions.values()]

    def info(self, session_id: str) -> dict[str, Any]:
        """Describe one session, in the same shape `list` uses.

        Raises `SessionNotFound` for an id this manager does not own, so a caller
        that wants one session's state does not have to scan `list`.
        """
        now = time.monotonic()
        with self._cond:
            return _describe(self._require_locked(session_id), now)

    def reset(self) -> int:
        """Kill every running session and forget them all.

        This is the task-boundary operation: a session is scratch for one task, so
        the next task must inherit neither a live child nor an id nor buffered
        output from the previous one. `kill_all` on its own leaves the finished
        sessions listable, which is right *within* a task and wrong across two.
        Returns how many sessions were still running.
        """
        running = self.kill_all()
        with self._cond:
            self._sessions.clear()
            self._cond.notify_all()
        return running

    def shutdown(self) -> None:
        """Kill every session and stop the watchdog. Safe to call twice."""
        self._stopping.set()
        self.kill_all()
        watchdog = self._watchdog
        if watchdog is not None:
            watchdog.join(timeout=_WATCHDOG_INTERVAL_SECONDS * 5)

    # ------------------------------------------------------------------
    # Watchdog
    # ------------------------------------------------------------------

    def _ensure_watchdog(self) -> None:
        with self._cond:
            if self._watchdog is not None and self._watchdog.is_alive():
                return
            if self._stopping.is_set():
                return
            self._watchdog = threading.Thread(
                target=self._watchdog_loop,
                name="shell-session-watchdog",
                daemon=True,
            )
            self._watchdog.start()

    def _watchdog_loop(self) -> None:
        while not self._stopping.wait(_WATCHDOG_INTERVAL_SECONDS):
            now = time.monotonic()
            with self._cond:
                expired = [
                    s
                    for s in self._sessions.values()
                    if s.exit_code is None and now - s.started_at > self._max_seconds
                ]
            for session in expired:
                self._kill_session(session, timed_out=True)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _require_locked(self, session_id: str) -> _Session:
        session = self._sessions.get(session_id)
        if session is None:
            raise SessionNotFound(f"No background session with id {session_id!r}.")
        return session


def _describe(session: _Session, now: float) -> dict[str, Any]:
    """One session's public state. Caller holds the condition lock.

    ``buffered_bytes`` and ``pending_chars`` together say whether a poll would
    return anything more: the first is what the reader thread has collected and
    nothing has decoded yet, the second what a previous poll decoded past its
    own budget.
    """
    return {
        "session_id": session.session_id,
        "pid": session.proc.pid,
        "command": session.command,
        "workdir": session.workdir,
        "tty": session.tty,
        "running": session.exit_code is None,
        "exit_code": session.exit_code,
        "elapsed_seconds": round(session.elapsed_seconds(now), 3),
        "dropped_bytes": session.dropped_bytes,
        "buffered_bytes": len(session.buffer),
        "pending_chars": len(session.pending_text),
        "timed_out": session.timed_out,
    }


def _new_session_id(existing: dict[str, _Session]) -> str:
    """A short random hex id, short enough for the model to type back."""
    while True:
        candidate = secrets.token_hex(3)
        if candidate not in existing:
            return candidate


def _close_quietly(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass
