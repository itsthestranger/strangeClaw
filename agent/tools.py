"""Built-in tool primitives for strangeclaw."""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import stat as stat_module
import subprocess
import tempfile
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from agent import textextract
from agent.broker_client import BrokerClient, HostServiceError
from agent.files import (
    BINARY_SNIFF_BYTES,
    MAX_READ_CHARS_CEILING,
    FilesConfig,
    FilesConfigError,
    PathPolicyError,
    is_probably_binary,
    read_chunk,
    shown_path,
)
from agent.llm_types import ToolCall
from agent.shell_sessions import (
    MAX_YIELD_SECONDS,
    SessionManager,
    SessionNotFound,
    ShellSessionError,
)
from agent.truncate import truncate_head_tail

LOGGER = logging.getLogger(__name__)

# Local alias: every path a tool echoes back goes through the same renderer, and
# the call sites read better short.
_shown = shown_path

_DEFAULT_SHELL_TIMEOUT_SECONDS = 60.0
_HTTP_REQUEST_ALLOWED_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH"}

# `web_fetch` reading budget. The broker hands the guest a whole page; the guest
# decides how much of it enters the observation. `shell.max_output_chars` is the
# per-call default so both tools answer to one operator-facing number, and
# `web_fetch.max_output_chars` is the ceiling above it — a page is easily an
# order of magnitude larger than a command's output, so it gets its own cap.
DEFAULT_WEB_FETCH_MAX_OUTPUT_CHARS = 20000
DEFAULT_WEB_FETCH_MAX_RESPONSE_BYTES = 524288

# Guest-side page cache. Paging through one document with `offset`, or searching
# it with `find`, must not re-fetch it: the second read would cost a broker round
# trip and could observe different bytes than the first. Three entries is enough
# to hold the page being read plus the two it was compared against; the cache is
# guest memory only and is dropped at task boundaries.
_WEB_FETCH_CACHE_ENTRIES = 3

_WEB_FETCH_EXTRACT_MODES = ("raw", "text", "markdown")
_WEB_FETCH_FIND_MAX_CHARS = 200
_WEB_FETCH_FIND_MAX_MATCHES = 10
_WEB_FETCH_FIND_WINDOW_CHARS = 300

# Response headers kept in the observation. The rest (cookies, CDN and tracing
# ids, security policies) are noise the model has no use for and pure token
# cost, so the guest drops them rather than the host: the broker stays a pipe.
_WEB_FETCH_KEPT_HEADERS = ("content-type", "content-length", "last-modified")

# `web_search` fan-out limits. One decision, one observation, up to four broker
# calls: a research turn that would otherwise burn four decisions on four
# obviously-parallel queries spends one. These bounds are mirrored broker-side —
# the guest checks them so the model gets a usable error message, the broker
# checks them because it, not the guest, is the trust boundary.
_WEB_SEARCH_MAX_QUERIES = 4
_WEB_SEARCH_MAX_QUERY_CHARS = 400
_WEB_SEARCH_MAX_DOMAINS = 10
_WEB_SEARCH_MAX_RECENCY_DAYS = 3650
_WEB_SEARCH_DOMAIN_PATTERN = re.compile(r"^[a-z0-9.-]+$")

# Shell output budget, in characters, split evenly between head and tail. The
# default is the operator-facing `shell.max_output_chars`; a single call may ask
# for more with the `max_output_chars` argument, up to the hard ceiling. The
# ceiling exists because the whole observation has to fit the model's context
# budget: an unbounded per-call override would be a context DoS the model could
# aim at itself.
DEFAULT_SHELL_MAX_OUTPUT_CHARS = 8000
_MAX_SHELL_MAX_OUTPUT_CHARS = 100000

# Full, untruncated streams are spilled here (relative to the agent's output
# directory) so the model can `grep`/`sed` what the observation had to cut. The
# directory is excluded from the `done.files` export by prefix, so spills never
# leave the sandbox.
SPILL_DIR_NAME = ".logs"

_ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TASK_LABEL_UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")
_SHELL_ENV_MAX_ENTRIES = 32
_SHELL_ENV_MAX_VALUE_BYTES = 4096

# Glob patterns (matched case-insensitively against the upper-cased name) for
# environment variables the *model* may not set on a shell child. This composes
# with SHELL_ENV_ALLOWLIST rather than duplicating it: the allowlist decides what
# the child *inherits* from the agent process, the denylist decides what the
# model may *add* on top. Neither is a secret detector — this one is a naming
# heuristic that stops the obvious "smuggle a credential-shaped variable into a
# child process" move, and nothing more.
DEFAULT_SHELL_ENV_DENYLIST: tuple[str, ...] = (
    "*KEY*",
    "*TOKEN*",
    "*SECRET*",
    "*PASSWORD*",
    "AWS_*",
    "GOOGLE_*",
)

# Environment variables the shell tool hands to the command it runs. The child
# environment is built from this allowlist instead of being inherited, so a
# value exported only into the parent process (a one-shot token from a wrapper
# script, say) is not readable by a model-authored command. Operators widen the
# list with `shell.env_passthrough`. An allowlisted name that is missing from
# the parent is omitted rather than passed as an empty string: an empty `HOME`
# or `PATH` is a different, worse thing than an unset one.
SHELL_ENV_ALLOWLIST: tuple[str, ...] = ("PATH", "HOME", "LANG", "TERM", "TZ")

# Canonical registry of built-in capability tools. This is the single source of
# truth for which tools `Tools` implements; every other module that needs the
# capability tool set (subagent tool narrowing, config validation, Fire MMDS
# sanitization) imports from here so adding a tool means editing one place.
# `spawn_subagent` is an agent-dispatched orchestration capability, not a `Tools`
# method, so it is intentionally excluded here and layered on by callers that
# expose the config toggle (see `default_tool_toggles`).
CAPABILITY_TOOL_NAMES: tuple[str, ...] = (
    "shell",
    "web_search",
    "web_fetch",
    "http_request",
    "file_read",
    "list_dir",
    "file_write",
    "file_edit",
    "shell_start",
    "shell_poll",
    "shell_write",
    "shell_kill",
)

_SPAWN_SUBAGENT_TOGGLE = "spawn_subagent"

# The background-session tools, as one group. They are four verbs on one
# capability -- running a command the agent does not wait for -- so they share a
# single operator toggle, `tools.shell_sessions`, rather than four. There are no
# per-tool config keys: `default_tool_toggles` does not offer them, so an
# operator writing `tools.shell_start` is warned about an unknown tool name and
# ignored. Per-tool booleans *are* honoured inside `Tools` because the configs
# the runtime builds for itself use them -- subagent narrowing hands a child a
# subset, and the Fire MMDS payload carries per-tool enablement -- but they are
# not configuration surface.
SHELL_SESSION_TOOL_NAMES: tuple[str, ...] = (
    "shell_start",
    "shell_poll",
    "shell_write",
    "shell_kill",
)

SHELL_SESSIONS_TOGGLE = "shell_sessions"

# Background-session limits. `max_sessions` counts only *running* sessions, so a
# finished one never holds a slot. `session_buffer_bytes` is the per-session cap
# on undelivered output: past it the oldest bytes are dropped and counted, which
# bounds what one runaway process costs. `session_max_seconds` is the wall-clock
# limit the watchdog enforces, so a forgotten dev server cannot outlive the day.
DEFAULT_SHELL_MAX_SESSIONS = 3
DEFAULT_SHELL_SESSION_BUFFER_BYTES = 256 * 1024
DEFAULT_SHELL_SESSION_MAX_SECONDS = 900
# `SessionManager` refuses a smaller ring than this, so config validation and the
# tool's own defaulting have to agree with it.
MIN_SHELL_SESSION_BUFFER_BYTES = 1024

# Cap on one `shell_write` payload. Stdin is for answering a prompt or sending a
# line, not for delivering a file: a file goes through `file_write` or a
# here-document in `shell`, both of which leave something on disk to inspect.
_SHELL_WRITE_MAX_CHARS = 4096

# The file tools, as one group: they share a `FilesConfig` and are enabled or
# refused together, because a root allowlist the runtime could not build is not a
# condition one of them can meaningfully survive.
FILE_TOOL_NAMES: tuple[str, ...] = ("file_read", "list_dir", "file_write", "file_edit")

# `list_dir` recursion. One level is the default because a listing is a lookup,
# not a survey; three is the ceiling because a deeper walk is a `shell` `find`
# with a filter, not an observation that should fit in a context window.
DEFAULT_LIST_DIR_DEPTH = 1
MAX_LIST_DIR_DEPTH = 3

_FILE_WRITE_MODES = ("create", "overwrite", "append")

# Temporary-file prefix for the write-and-replace dance. Named so a leftover from
# a crashed process is recognisable as ours rather than mistaken for a real file.
_ATOMIC_WRITE_PREFIX = ".strangeclaw-write-"


def default_tool_toggles() -> dict[str, bool]:
    """Default enable/disable state for every config-toggleable tool.

    Capability tools default on; the `spawn_subagent` orchestration capability
    defaults off (both it and `subagents.enabled` must be set to run children).
    The four background-session tools default off behind one shared toggle,
    `tools.shell_sessions`, and have no individual keys here -- which is what
    makes an individual key an unknown tool name in config validation.
    """
    toggles: dict[str, bool] = {
        name: True for name in CAPABILITY_TOOL_NAMES if name not in SHELL_SESSION_TOOL_NAMES
    }
    toggles[SHELL_SESSIONS_TOGGLE] = False
    toggles[_SPAWN_SUBAGENT_TOGGLE] = False
    return toggles


@dataclass(slots=True)
class ToolResult:
    """Result returned by a tool invocation.

    ``full_stdout_path``/``full_stderr_path`` name the in-sandbox spill files
    holding the untruncated streams, and are ``None`` whenever nothing was cut
    (and for every non-shell tool). They default to ``None`` so ``asdict`` keeps
    producing a superset of the old three-key result dict.
    """

    exit_code: int
    stdout: str
    stderr: str
    full_stdout_path: str | None = None
    full_stderr_path: str | None = None


class Tools:
    """Built-in capability registry and dispatcher."""

    def __init__(
        self,
        config: dict[str, Any],
        broker: BrokerClient | None = None,
        *,
        output_dir: str = "/output",
    ) -> None:
        self._config = dict(config)
        self._broker = broker
        self._output_dir = Path(output_dir)
        self._task_counter = 0
        self._task_label = "task0"
        self._shell_call_counter = 0
        self._web_fetch_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        # Built on first use, so a `Tools` that never starts a session owns no
        # manager, no threads and no child processes.
        self._sessions: SessionManager | None = None
        raw_tools = config.get("tools")
        if isinstance(raw_tools, dict):
            enabled: set[str] = {
                name
                for name in CAPABILITY_TOOL_NAMES
                if name not in SHELL_SESSION_TOOL_NAMES and bool(raw_tools.get(name, True))
            }
            # One toggle, four tools: `tools.shell_sessions` decides all of them.
            # A per-tool key wins over it when present, which is how a subagent
            # child gets a narrowed subset and how the Fire MMDS payload carries
            # the host's decision -- neither of those configs has the group key.
            sessions_default = bool(raw_tools.get(SHELL_SESSIONS_TOGGLE, False))
            enabled |= {
                name
                for name in SHELL_SESSION_TOOL_NAMES
                if bool(raw_tools.get(name, sessions_default))
            }
        else:
            # No `tools` mapping at all: capability tools on, background sessions
            # off. A default-off capability must not be enabled by an absent key.
            enabled = set(CAPABILITY_TOOL_NAMES) - set(SHELL_SESSION_TOOL_NAMES)

        self._mode = _runtime_mode(config)
        self._files: FilesConfig | None
        self._files_error: str | None
        try:
            self._files = FilesConfig.from_config(
                config,
                self._mode,
                session_outputs_dir=self._output_dir,
            )
            self._files_error = None
        except FilesConfigError as exc:
            # A root allowlist the runtime cannot build must not fall back to a
            # wider one, and it must not fall back to a *narrower* one either:
            # either would be a silent reinterpretation of the operator's
            # intent. So the file tools drop out of the action surface entirely
            # and the reason is logged for the operator, while every other tool
            # keeps working. `execute` still carries the message in case a
            # caller reaches a file tool by some other route.
            self._files = None
            self._files_error = str(exc)
            enabled -= set(FILE_TOOL_NAMES)
            LOGGER.error(
                "File tools disabled: the files config is invalid (%s). "
                "Fix files.allowed_roots to re-enable file_read, list_dir, "
                "file_write and file_edit.",
                exc,
            )

        self._enabled = enabled

    def list_enabled(self) -> list[str]:
        """Return enabled tool names."""
        return sorted(self._enabled)

    @property
    def files_config(self) -> FilesConfig | None:
        """The resolved file-tool settings, or ``None`` when they are unusable."""
        return self._files

    def reset_task_state(self, task_id: str | None = None) -> None:
        """Drop per-task tool state: spilled output, numbering, fetched pages.

        Called by the agent at task start and on stop. Spill files are scratch
        for one task only; leaving them would let a later task read (and export)
        output it never produced, and would let the ``<task>-<n>`` names collide.
        The `web_fetch` cache is dropped for the same reason plus a freshness
        one: a new task asking for a URL wants the page as it is now, not the
        copy the previous task happened to read.

        Background sessions go the same way, and for a stronger reason: a child
        process is not just stale state, it is a live process holding a slot, a
        port and a CPU. Killing and forgetting them here means the agent's
        existing calls at task start and on stop are all the cleanup a session
        gets -- no task ever inherits another task's children or session ids.
        """
        self._clear_spill_dir()
        self._web_fetch_cache.clear()
        if self._sessions is not None:
            self._sessions.reset()
        self._task_counter += 1
        label = _TASK_LABEL_UNSAFE.sub("-", task_id or "").strip("-")[:48]
        self._task_label = label or f"task{self._task_counter}"
        self._shell_call_counter = 0

    def shutdown(self) -> None:
        """Release process-level tool state: kill sessions, stop the watchdog.

        `reset_task_state` already kills sessions at every task boundary, so this
        is the belt to that braces: a caller tearing a `Tools` down for good (a
        test, or a future host-side owner) can stop the watchdog thread too. The
        agent loop does not need to call it, and after it no new session starts
        under a watchdog, so it is teardown only.
        """
        if self._sessions is not None:
            self._sessions.shutdown()

    def schema(self) -> list[dict[str, Any]]:
        """Return tool JSON Schemas for all enabled tools."""
        schemas: list[dict[str, Any]] = []
        if "shell" in self._enabled:
            schemas.append(self._shell_schema())
        if "web_search" in self._enabled:
            schemas.append(self._web_search_schema())
        if "web_fetch" in self._enabled:
            schemas.append(self._web_fetch_schema())
        if "http_request" in self._enabled:
            schemas.append(self._http_request_schema())
        if "file_read" in self._enabled:
            schemas.append(self._file_read_schema())
        if "list_dir" in self._enabled:
            schemas.append(self._list_dir_schema())
        if "file_write" in self._enabled:
            schemas.append(self._file_write_schema())
        if "file_edit" in self._enabled:
            schemas.append(self._file_edit_schema())
        if "shell_start" in self._enabled:
            schemas.append(self._shell_start_schema())
        if "shell_poll" in self._enabled:
            schemas.append(self._shell_poll_schema())
        if "shell_write" in self._enabled:
            schemas.append(self._shell_write_schema())
        if "shell_kill" in self._enabled:
            schemas.append(self._shell_kill_schema())
        return schemas

    def execute(self, tool_call: ToolCall) -> ToolResult:
        """Execute one tool call and return structured output."""
        tool_name = getattr(tool_call, "tool", None)
        args = getattr(tool_call, "args", None)
        if not isinstance(tool_name, str) or not tool_name:
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="tool_call.tool must be a non-empty string.",
            )
        if not isinstance(args, dict):
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="tool_call.args must be an object.",
            )
        if tool_name not in self._enabled:
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=f"tool {tool_name} is not enabled.",
            )
        if tool_name == "shell":
            return self._execute_shell(args)
        if tool_name == "web_search":
            return self._execute_web_search(args)
        if tool_name == "web_fetch":
            return self._execute_web_fetch(args)
        if tool_name == "http_request":
            return self._execute_http_request(args)
        if tool_name == "file_read":
            return self._execute_file_read(args)
        if tool_name == "list_dir":
            return self._execute_list_dir(args)
        if tool_name == "file_write":
            return self._execute_file_write(args)
        if tool_name == "file_edit":
            return self._execute_file_edit(args)
        if tool_name == "shell_start":
            return self._execute_shell_start(args)
        if tool_name == "shell_poll":
            return self._execute_shell_poll(args)
        if tool_name == "shell_write":
            return self._execute_shell_write(args)
        if tool_name == "shell_kill":
            return self._execute_shell_kill(args)
        return ToolResult(
            exit_code=1,
            stdout="",
            stderr=f"tool {tool_name} is not implemented yet.",
        )

    def _execute_shell(self, args: dict[str, Any]) -> ToolResult:
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="shell.command must be a non-empty string.",
            )
        timeout_raw = args.get("timeout_seconds", _DEFAULT_SHELL_TIMEOUT_SECONDS)
        if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float)):
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="shell.timeout_seconds must be a positive number.",
            )
        timeout_seconds = float(timeout_raw)
        if timeout_seconds <= 0:
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="shell.timeout_seconds must be a positive number.",
            )

        limit, clamp_notice, limit_error = self._resolve_output_limit(args)
        if limit_error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=limit_error)

        cwd, workdir_error = self._resolve_workdir(args.get("workdir"))
        if workdir_error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=workdir_error)

        extra_env, env_error = self._resolve_extra_env(args.get("env"))
        if env_error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=env_error)

        # The allowlist decides what the child inherits; `env` (already filtered
        # against the denylist) is layered on top of it.
        env = {**self._shell_env(), **extra_env}
        call_index = self._next_shell_call_index()

        try:
            completed = subprocess.run(
                ["bash", "-lc", command],
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
                env=env,
                cwd=cwd,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout if isinstance(exc.stdout, str) else ""
            stderr = exc.stderr if isinstance(exc.stderr, str) else ""
            timeout_message = f"Command timed out after {timeout_seconds:.1f}s."
            stderr = f"{stderr}\n{timeout_message}" if stderr else timeout_message
            return self._build_shell_result(
                exit_code=124,
                stdout=stdout,
                stderr=stderr,
                limit=limit,
                call_index=call_index,
                clamp_notice=clamp_notice,
            )
        except OSError as exc:
            return ToolResult(exit_code=1, stdout="", stderr=f"Failed to execute shell: {exc}")

        return self._build_shell_result(
            exit_code=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
            limit=limit,
            call_index=call_index,
            clamp_notice=clamp_notice,
        )

    def _build_shell_result(
        self,
        *,
        exit_code: int,
        stdout: str,
        stderr: str,
        limit: int,
        call_index: int,
        clamp_notice: str | None,
    ) -> ToolResult:
        """Truncate both streams, spilling whichever ones were cut."""
        shown_stdout, stdout_path = self._prepare_stream(
            stdout, limit=limit, call_index=call_index, suffix="out"
        )
        shown_stderr, stderr_path = self._prepare_stream(
            stderr, limit=limit, call_index=call_index, suffix="err"
        )
        if clamp_notice is not None:
            # Appended after truncation so the notice about the limit cannot
            # itself be cut by that limit.
            shown_stderr = f"{shown_stderr}\n{clamp_notice}" if shown_stderr else clamp_notice
        return ToolResult(
            exit_code=exit_code,
            stdout=shown_stdout,
            stderr=shown_stderr,
            full_stdout_path=stdout_path,
            full_stderr_path=stderr_path,
        )

    def _prepare_stream(
        self,
        text: str,
        *,
        limit: int,
        call_index: int,
        suffix: str,
    ) -> tuple[str, str | None]:
        """Return ``(model-facing text, spill path)`` for one captured stream.

        The spill path is deterministic, so the notice can name it before the
        file exists; the file is only written when something was actually cut.
        If the write fails the notice is rebuilt without a path rather than
        pointing the model at a file it cannot read.
        """
        candidate = self._spill_dir() / f"{self._task_label}-{call_index}.{suffix}"
        result = truncate_head_tail(text, max_chars=limit, source_path=str(candidate))
        if not result.truncated:
            return result.text, None
        if self._write_spill(candidate, text):
            return result.text, str(candidate)
        return truncate_head_tail(text, max_chars=limit).text, None

    def _spill_dir(self) -> Path:
        return self._output_dir / SPILL_DIR_NAME

    def _write_spill(self, path: Path, content: str) -> bool:
        spill_dir = path.parent
        try:
            if spill_dir.is_symlink():
                # Refuse to write through a symlinked spill directory rather
                # than following it somewhere unexpected.
                return False
            spill_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(spill_dir, 0o700)
            path.write_text(content, encoding="utf-8")
        except OSError:
            return False
        return True

    def _clear_spill_dir(self) -> None:
        spill_dir = self._spill_dir()
        try:
            if spill_dir.is_symlink() or not spill_dir.is_dir():
                return
            for entry in spill_dir.iterdir():
                # `unlink` never follows a symlink, so a planted link is removed
                # rather than dereferenced; directories are left alone entirely.
                if entry.is_symlink() or entry.is_file():
                    entry.unlink()
        except OSError:
            return

    def _next_shell_call_index(self) -> int:
        self._shell_call_counter += 1
        return self._shell_call_counter

    def _resolve_output_limit(self, args: dict[str, Any]) -> tuple[int, str | None, str | None]:
        """Resolve the output budget for one call: ``(limit, clamp notice, error)``."""
        raw = args.get("max_output_chars")
        if raw is None:
            return self._configured_max_output_chars(), None, None
        if isinstance(raw, bool) or not isinstance(raw, int):
            return (
                0,
                None,
                "shell.max_output_chars must be an integer between 1 and "
                f"{_MAX_SHELL_MAX_OUTPUT_CHARS}.",
            )
        if raw < 1:
            return (
                0,
                None,
                "shell.max_output_chars must be an integer between 1 and "
                f"{_MAX_SHELL_MAX_OUTPUT_CHARS}.",
            )
        if raw > _MAX_SHELL_MAX_OUTPUT_CHARS:
            notice = (
                f"[Requested max_output_chars={raw} exceeds the "
                f"{_MAX_SHELL_MAX_OUTPUT_CHARS} ceiling; clamped to "
                f"{_MAX_SHELL_MAX_OUTPUT_CHARS}.]"
            )
            return _MAX_SHELL_MAX_OUTPUT_CHARS, notice, None
        return raw, None, None

    def _configured_max_output_chars(self) -> int:
        shell_cfg = self._config.get("shell")
        if not isinstance(shell_cfg, dict):
            return DEFAULT_SHELL_MAX_OUTPUT_CHARS
        raw = shell_cfg.get("max_output_chars")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            return DEFAULT_SHELL_MAX_OUTPUT_CHARS
        return min(raw, _MAX_SHELL_MAX_OUTPUT_CHARS)

    def _resolve_workdir(self, raw: Any, *, label: str = "shell") -> tuple[str | None, str | None]:
        """Resolve the `workdir` argument through the file path policy.

        Returns ``(cwd, error)``; ``(None, None)`` when the argument is absent,
        which leaves the child on the tool's default cwd. ``label`` names the
        tool in the refusal, so `shell_start` reports its own argument rather
        than `shell`'s.

        `workdir` is a model-authored path like `file_read.path`, so it goes
        through the same :class:`~agent.files.PathPolicy` gate: absolute POSIX
        path, no ``~`` expansion, no ``..`` segment, inside a root, and the
        read-side symlink rules (a component that resolves out of the roots is
        refused). The refusal quotes only what the caller supplied — never the
        resolved host path — for the reason `agent/files.py` gives: in Yolo the
        roots sit inside a real home directory and a refusal must not become a
        directory-layout oracle.

        When the roots could not be built the argument is refused rather than
        run unchecked: the file tools drop off the action surface in that case,
        and `workdir` must fail closed with them.
        """
        if raw is None:
            return None, None
        if not isinstance(raw, str) or not raw.strip():
            return None, f"{label}.workdir must be a non-empty string when provided."
        user_path = raw.strip()

        files = self._files_or_error(f"{label}.workdir")
        if isinstance(files, ToolResult):
            return None, files.stderr

        resolved = files.policy.resolve_for_read(user_path, must_exist=True)
        if isinstance(resolved, PathPolicyError):
            if resolved.reason == "not_found":
                # Kept as its own sentence because it is the one refusal the
                # model can act on without re-reading the root allowlist.
                return None, f"{label}.workdir does not exist: {_shown(user_path)}"
            return None, f"{label}.workdir: {resolved.message}"
        if not os.path.isdir(resolved):
            return None, f"{label}.workdir is not a directory: {_shown(user_path)}"
        return str(resolved), None

    def _resolve_extra_env(self, raw: Any) -> tuple[dict[str, str], str | None]:
        """Validate the model-supplied `env` mapping against the denylist."""
        if raw is None:
            return {}, None
        if not isinstance(raw, dict):
            return {}, "shell.env must be an object of string keys and values."
        if len(raw) > _SHELL_ENV_MAX_ENTRIES:
            return {}, f"shell.env accepts at most {_SHELL_ENV_MAX_ENTRIES} entries."
        denylist = self._configured_env_denylist()
        extra: dict[str, str] = {}
        for key, value in raw.items():
            if not isinstance(key, str) or not _ENV_NAME_PATTERN.fullmatch(key):
                return {}, (
                    "shell.env keys must be environment variable names "
                    "matching [A-Za-z_][A-Za-z0-9_]*."
                )
            if not isinstance(value, str):
                return {}, f"shell.env value for {key} must be a string."
            if len(value.encode("utf-8")) > _SHELL_ENV_MAX_VALUE_BYTES:
                return {}, (
                    f"shell.env value for {key} exceeds {_SHELL_ENV_MAX_VALUE_BYTES} bytes."
                )
            pattern = _denylisted_pattern(key, denylist)
            if pattern is not None:
                return {}, (
                    f"shell.env key {key} is refused by the shell.env_denylist pattern '{pattern}'."
                )
            extra[key] = value
        return extra, None

    def _configured_env_denylist(self) -> tuple[str, ...]:
        """Denylist patterns from config, defaulting (and failing) closed."""
        shell_cfg = self._config.get("shell")
        if not isinstance(shell_cfg, dict) or "env_denylist" not in shell_cfg:
            return DEFAULT_SHELL_ENV_DENYLIST
        raw = shell_cfg.get("env_denylist")
        if not isinstance(raw, list):
            return DEFAULT_SHELL_ENV_DENYLIST
        patterns = tuple(entry.strip() for entry in raw if isinstance(entry, str) and entry.strip())
        if len(patterns) != len(raw):
            # A malformed entry means the operator's intent is unclear; fall back
            # to the default rather than to a narrower list they did not choose.
            return DEFAULT_SHELL_ENV_DENYLIST
        return patterns

    def _shell_env(self) -> dict[str, str]:
        """Build the shell child environment from the allowlist, not by inheritance."""
        env: dict[str, str] = {}
        for name in (*SHELL_ENV_ALLOWLIST, *self._configured_env_passthrough()):
            value = os.environ.get(name)
            if value is None:
                continue
            env[name] = value
        return env

    def _configured_env_passthrough(self) -> tuple[str, ...]:
        """Operator-added passthrough variable names from `shell.env_passthrough`."""
        shell_cfg = self._config.get("shell")
        if not isinstance(shell_cfg, dict):
            return ()
        raw_names = shell_cfg.get("env_passthrough")
        if not isinstance(raw_names, list):
            return ()
        return tuple(name.strip() for name in raw_names if isinstance(name, str) and name.strip())

    @staticmethod
    def _shell_schema() -> dict[str, Any]:
        return {
            "name": "shell",
            "description": (
                "Runs a bash command in the sandbox. Returns exit_code, stdout, and "
                "stderr; when a stream is cut, also full_stdout_path/full_stderr_path. "
                "Output beyond max_output_chars is shown as head+tail with the middle "
                "dropped; read the rest from the spill path with another shell call "
                "(e.g. sed -n). The command is killed after timeout_seconds (default "
                "60s). Not for calls needing configured integration credentials — "
                "shell never receives them; use http_request instead."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The bash command to run.",
                    },
                    "timeout_seconds": {
                        "type": "number",
                        "default": 60.0,
                        "description": (
                            "Kill the command after this many seconds and return "
                            "exit_code 124 with whatever output was captured."
                        ),
                    },
                    "workdir": {
                        "type": "string",
                        "description": (
                            "Existing directory to run the command in: an absolute "
                            "path inside the allowed roots, with no '..' or '~'. "
                            "Defaults to the agent's current directory."
                        ),
                    },
                    "env": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                        "description": (
                            "Extra environment variables for this command "
                            f"(at most {_SHELL_ENV_MAX_ENTRIES} entries, values under "
                            f"{_SHELL_ENV_MAX_VALUE_BYTES} bytes). Credential-shaped "
                            "names are refused; never put a secret here."
                        ),
                    },
                    "max_output_chars": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": _MAX_SHELL_MAX_OUTPUT_CHARS,
                        "description": (
                            "Character budget for stdout and stderr, split between the "
                            "head and the tail of each. Output beyond it is cut, with a "
                            "notice naming the file holding the full stream."
                        ),
                    },
                },
                "required": ["command"],
                "additionalProperties": False,
            },
        }

    @staticmethod
    def _web_search_schema() -> dict[str, Any]:
        return {
            "name": "web_search",
            "description": (
                "Searches through the host broker: `query`, or `queries` for up "
                "to 4 independent searches — four searches, one turn. `domains` "
                "and `recency_days` filter them all. On success stdout holds JSON "
                "between DATA markers: {results: [{title, url, snippet}]}, or "
                "{groups: [{query, results}], partial} for `queries`; partial "
                "means a rate limit cut it short. Capped at max_results, no "
                "paging — narrow the query. On failure stdout holds the broker's "
                "error JSON; never retry a policy_denied query. Use web_fetch to "
                "read a page."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": (
                            "The search query text, up to "
                            f"{_WEB_SEARCH_MAX_QUERY_CHARS} characters. Mutually "
                            "exclusive with queries."
                        ),
                    },
                    "queries": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": _WEB_SEARCH_MAX_QUERIES,
                        "description": (
                            f"1 to {_WEB_SEARCH_MAX_QUERIES} distinct query "
                            "strings run in one call, each up to "
                            f"{_WEB_SEARCH_MAX_QUERY_CHARS} characters. Mutually "
                            "exclusive with query."
                        ),
                    },
                    "domains": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": _WEB_SEARCH_MAX_DOMAINS,
                        "description": (
                            "Restrict every query to these hostnames, e.g. "
                            '["docs.python.org"]. Lower-case letters, digits, dots '
                            f"and hyphens only, at most {_WEB_SEARCH_MAX_DOMAINS}."
                        ),
                    },
                    "recency_days": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": _WEB_SEARCH_MAX_RECENCY_DAYS,
                        "description": (
                            "Keep only results from the last N days. The engine "
                            "rounds up to its nearest window (day, week, month, "
                            "year); beyond a year there is no filter."
                        ),
                    },
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "description": (
                            "Results per query, 1 to the configured cap. Defaults to the cap."
                        ),
                    },
                },
                "additionalProperties": False,
            },
        }

    @staticmethod
    def _web_fetch_schema() -> dict[str, Any]:
        return {
            "name": "web_fetch",
            "description": (
                "GET url through the host broker. "
                "On success stdout holds JSON between DATA markers: {status_code, "
                "headers, extract, offset, chars_returned, total_chars, has_more, "
                "truncated_by_broker, from_cache, body}. Default extract=text strips the "
                "HTML; markdown keeps links, raw gives the untouched body. While has_more, "
                "re-read the same url with offset, or jump there with find. Repeat "
                "reads are cached. On failure stdout holds the broker's error JSON; "
                "for policy_denied, do not retry the same URL — report reason, "
                "requested_method, requested_url."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "The URL to fetch with GET.",
                    },
                    "extract": {
                        "type": "string",
                        "enum": list(_WEB_FETCH_EXTRACT_MODES),
                        "description": (
                            "How to read the response body: 'text' (default) for "
                            "readable text, 'markdown' when link targets matter, "
                            "'raw' for the body exactly as received."
                        ),
                    },
                    "offset": {
                        "type": "integer",
                        "description": (
                            "Character offset into the extracted text to start "
                            "reading at (default 0). Page with the previous "
                            "response's offset + chars_returned."
                        ),
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": (
                            "Maximum characters to return (default "
                            "shell.max_output_chars, clamped to "
                            "web_fetch.max_output_chars)."
                        ),
                    },
                    "find": {
                        "type": "string",
                        "description": (
                            "Case-insensitive literal substring (1-200 chars). "
                            "Returns up to 10 matches of surrounding text with "
                            "char_offset instead of body; offset is where the "
                            "search starts."
                        ),
                    },
                },
                "required": ["url"],
                "additionalProperties": False,
            },
        }

    def _http_request_schema(self) -> dict[str, Any]:
        return {
            "name": "http_request",
            "description": (
                "Sends method/url (GET/POST/PUT/DELETE/PATCH) through the host "
                "broker, injecting credentials for the named integration when "
                "given. On success, exit_code is 0 and stdout holds JSON between DATA "
                "markers: {status_code, headers, body, truncated}; body is decoded "
                "text cut at a fixed byte cap with no way to fetch the rest. On "
                "failure, stdout holds the broker's error JSON; for "
                "policy_denied, do not retry unchanged — report reason, "
                "requested_method, requested_url."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "method": {
                        "type": "string",
                        "description": ("HTTP method: one of GET, POST, PUT, DELETE, PATCH."),
                    },
                    "url": {
                        "type": "string",
                        "description": "The target URL.",
                    },
                    "integration": {
                        "type": ["string", "null"],
                        "description": (
                            "Named integration from secrets.yaml. Required for authenticated APIs. "
                            "Omit only for unauthenticated GET requests to public URLs."
                        ),
                    },
                    "headers": {
                        "type": "object",
                        "description": (
                            "Extra request headers as string key/value pairs. Headers the "
                            "named integration's policy protects (e.g. Authorization) are "
                            "refused; use `integration` to have credentials injected."
                        ),
                    },
                    "body": {
                        "type": ["string", "null"],
                        "description": "Request body as a string, or null for none.",
                    },
                },
                "required": ["method", "url"],
                "additionalProperties": False,
            },
        }

    def _execute_web_search(self, args: dict[str, Any]) -> ToolResult:
        """Fan one decision out to up to four searches.

        The model picks either `query` (one search, flat `{results}` observation)
        or `queries` (up to four, grouped observation). Either way the broker is
        handed a `queries` list; the single-query observation is unwrapped back
        to the flat shape here so a plain search reads exactly as it always has.
        """
        queries, single, error = _resolve_web_search_queries(args)
        if error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=error)
        domains, error = _resolve_web_search_domains(args.get("domains"))
        if error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=error)
        recency_days, error = _resolve_web_search_recency_days(args.get("recency_days"))
        if error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=error)
        max_results_cap = self._configured_max_results()
        if max_results_cap is None:
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="web_search.max_results must be a positive integer.",
            )
        max_results, error = _resolve_web_search_max_results(
            args.get("max_results"), max_results_cap
        )
        if error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=error)

        payload: dict[str, Any] = {
            "action": "web_search",
            "queries": queries,
            "max_results": max_results,
        }
        if domains:
            payload["domains"] = domains
        if recency_days is not None:
            payload["recency_days"] = recency_days

        outcome = self._call_broker_action(payload, label="web_search")
        if isinstance(outcome, ToolResult):
            return outcome
        if outcome.get("success") is not True or not single:
            # A denial envelope is the model's contract and passes through
            # untouched; so does the grouped envelope the `queries` form asked for.
            return ToolResult(
                exit_code=0 if outcome.get("success") else 1,
                stdout=wrap_external_data(outcome),
                stderr="",
            )
        return ToolResult(
            exit_code=0,
            stdout=wrap_external_data({"success": True, "results": _single_group_results(outcome)}),
            stderr="",
        )

    def _execute_web_fetch(self, args: dict[str, Any]) -> ToolResult:
        url = args.get("url")
        if not isinstance(url, str) or not url.strip():
            return ToolResult(exit_code=1, stdout="", stderr="web_fetch.url must be a string.")
        target_url = url.strip()

        extract_mode, error = _resolve_web_fetch_extract(args.get("extract"))
        if error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=error)
        offset, error = _resolve_web_fetch_offset(args.get("offset"))
        if error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=error)
        find, error = _resolve_web_fetch_find(args.get("find"))
        if error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=error)
        max_chars, clamped_to, error = self._resolve_web_fetch_max_chars(args.get("max_chars"))
        if error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=error)

        from_cache = target_url in self._web_fetch_cache
        outcome = self._web_fetch_page(target_url)
        if isinstance(outcome, ToolResult):
            return outcome
        if outcome.get("success") is not True:
            # The broker's denial envelope is the model's contract (it names
            # reason/requested_url), so it is passed through untouched.
            return ToolResult(exit_code=1, stdout=wrap_external_data(outcome), stderr="")

        # `extract: raw` with no reading arguments is the pre-K1.11 call, and
        # keeps the pre-K1.11 observation byte for byte.
        reading = any(args.get(name) is not None for name in ("offset", "max_chars", "find"))
        if extract_mode == "raw" and not reading:
            return ToolResult(exit_code=0, stdout=wrap_external_data(outcome), stderr="")

        body = outcome.get("body")
        raw_body = body if isinstance(body, str) else ""
        if extract_mode == "raw":
            text = raw_body
        elif extract_mode == "markdown":
            text = textextract.extract(raw_body, "markdown", base_url=target_url)
        else:
            text = textextract.extract(raw_body, "text", base_url=target_url)

        content: dict[str, Any]
        if find is None:
            window = text[offset : offset + max_chars]
            chars_returned = len(window)
            has_more = offset + chars_returned < len(text)
            content = {"body": window}
        else:
            matches, chars_returned, has_more = _find_windows(text, find, offset, max_chars)
            content = {"matches": matches}

        observation: dict[str, Any] = {
            "success": True,
            "status_code": outcome.get("status_code"),
            "headers": _minimized_headers(outcome.get("headers")),
            "extract": extract_mode,
            "offset": offset,
            "chars_returned": chars_returned,
            "total_chars": len(text),
            "has_more": has_more,
            "truncated_by_broker": outcome.get("truncated") is True,
            "from_cache": from_cache,
        }
        if clamped_to is not None:
            observation["max_chars_clamped_to"] = clamped_to
        observation.update(content)
        return ToolResult(exit_code=0, stdout=wrap_external_data(observation), stderr="")

    def _web_fetch_page(self, url: str) -> dict[str, Any] | ToolResult:
        """Return the broker result for ``url``, from cache when it is held.

        A cache hit makes no broker call at all, so paging and searching one
        page cost exactly one fetch. Only successful results are cached, and
        only bodies within `web_fetch.max_response_bytes` — the cache must not
        become a way to pin several megabytes of page in guest memory.
        """
        cached = self._web_fetch_cache.get(url)
        if cached is not None:
            self._web_fetch_cache.move_to_end(url)
            return cached
        outcome = self._call_broker_action({"action": "web_fetch", "url": url}, label="web_fetch")
        if isinstance(outcome, ToolResult):
            return outcome
        if outcome.get("success") is True:
            self._cache_web_fetch_page(url, outcome)
        return outcome

    def _cache_web_fetch_page(self, url: str, result: dict[str, Any]) -> None:
        body = result.get("body")
        if not isinstance(body, str):
            return
        if len(body.encode("utf-8", errors="replace")) > self._configured_max_response_bytes():
            return
        self._web_fetch_cache[url] = result
        self._web_fetch_cache.move_to_end(url)
        while len(self._web_fetch_cache) > _WEB_FETCH_CACHE_ENTRIES:
            self._web_fetch_cache.popitem(last=False)

    def _resolve_web_fetch_max_chars(self, raw: Any) -> tuple[int, int | None, str | None]:
        """Resolve the read budget: ``(max_chars, clamped-to value, error)``.

        The ceiling silently applies to the configured default (that is the
        operator's own arithmetic), but a caller asking for more than the
        ceiling is told what it actually got.
        """
        ceiling = self._configured_web_fetch_max_output_chars()
        if raw is None:
            return min(self._configured_max_output_chars(), ceiling), None, None
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            return 0, None, "web_fetch.max_chars must be an integer greater than zero."
        if raw > ceiling:
            return ceiling, ceiling, None
        return raw, None, None

    def _configured_web_fetch_max_output_chars(self) -> int:
        """`web_fetch.max_output_chars`, defaulting when a host omits the key.

        A host predating this key delivers a `web_fetch` mapping without it, so
        a missing or unusable value falls back rather than failing the guest.
        """
        return _positive_int(
            self._web_fetch_config().get("max_output_chars"),
            DEFAULT_WEB_FETCH_MAX_OUTPUT_CHARS,
        )

    def _configured_max_response_bytes(self) -> int:
        return _positive_int(
            self._web_fetch_config().get("max_response_bytes"),
            DEFAULT_WEB_FETCH_MAX_RESPONSE_BYTES,
        )

    def _web_fetch_config(self) -> dict[str, Any]:
        web_fetch_cfg = self._config.get("web_fetch")
        return web_fetch_cfg if isinstance(web_fetch_cfg, dict) else {}

    def _execute_http_request(self, args: dict[str, Any]) -> ToolResult:
        method_raw = args.get("method")
        if not isinstance(method_raw, str) or not method_raw.strip():
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="http_request.method must be a string.",
            )
        method = method_raw.strip().upper()
        if method not in _HTTP_REQUEST_ALLOWED_METHODS:
            allowed = ", ".join(sorted(_HTTP_REQUEST_ALLOWED_METHODS))
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=f"http_request.method must be one of: {allowed}.",
            )

        url = args.get("url")
        if not isinstance(url, str) or not url.strip():
            return ToolResult(exit_code=1, stdout="", stderr="http_request.url must be a string.")
        target_url = url.strip()

        headers = args.get("headers", {})
        if headers is None:
            headers = {}
        if not isinstance(headers, dict):
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="http_request.headers must be an object when provided.",
            )
        normalized_headers: dict[str, str] = {}
        for key, value in headers.items():
            if not isinstance(key, str) or not isinstance(value, str):
                return ToolResult(
                    exit_code=1,
                    stdout="",
                    stderr="http_request.headers must contain only string keys and values.",
                )
            normalized_headers[key] = value

        integration_raw = args.get("integration")
        if integration_raw is not None and not isinstance(integration_raw, str):
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="http_request.integration must be a string or null.",
            )

        body = args.get("body")
        if body is not None and not isinstance(body, str):
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="http_request.body must be a string or null.",
            )
        return self._dispatch_broker_action(
            {
                "action": "http_request",
                "integration": integration_raw,
                "method": method,
                "url": target_url,
                "headers": normalized_headers,
                "body": body,
            },
            label="http_request",
        )

    def _dispatch_broker_action(self, payload: dict[str, Any], *, label: str) -> ToolResult:
        """Send a broker action and map its success envelope to a ToolResult.

        Shared tail for all broker-backed tools: enforces broker availability,
        surfaces transport failures, validates the success envelope, and wraps the
        response as external data. Per-tool error strings use ``label``.
        """
        outcome = self._call_broker_action(payload, label=label)
        if isinstance(outcome, ToolResult):
            return outcome
        return ToolResult(
            exit_code=0 if outcome.get("success") else 1,
            stdout=wrap_external_data(outcome),
            stderr="",
        )

    def _call_broker_action(
        self, payload: dict[str, Any], *, label: str
    ) -> dict[str, Any] | ToolResult:
        """Call the broker, returning its envelope or the failure to report.

        Split out of ``_dispatch_broker_action`` because ``web_fetch`` needs the
        envelope itself (to cache and to read from) rather than a wrapped
        observation. Per-tool error strings use ``label``.
        """
        if self._broker is None:
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=f"host service broker is not configured for {label}.",
            )
        try:
            result = self._broker.call("broker", payload)
        except HostServiceError as exc:
            return ToolResult(exit_code=1, stdout="", stderr=str(exc))
        success = result.get("success")
        if success is not True and success is not False:
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=f"invalid broker response for {label}: missing success envelope.",
            )
        return result

    def _configured_max_results(self) -> int | None:
        web_search_cfg = self._config.get("web_search", {})
        if not isinstance(web_search_cfg, dict):
            web_search_cfg = {}
        raw_max_results = web_search_cfg.get("max_results", 10)
        if isinstance(raw_max_results, bool):
            return None
        try:
            max_results = int(raw_max_results)
        except (TypeError, ValueError):
            return None
        if max_results <= 0:
            return None
        return max_results

    # --- File tools: file_read, list_dir, file_write, file_edit ---
    #
    # All four funnel their `path` argument through `PathPolicy` before touching
    # the disk, and all four report refusals as `exit_code=1` with the policy's
    # own message, which quotes the string the model supplied and never a
    # resolved host path. Successful observations echo the supplied path back for
    # the same reason: the model can hand it straight to the next call, and the
    # runtime never volunteers the host layout behind it.

    def _files_or_error(self, label: str) -> FilesConfig | ToolResult:
        """Return the file settings, or the failure to report instead.

        Unreachable through `execute` when the config is broken (the tools are
        removed from `_enabled` at construction), but it is what narrows
        ``FilesConfig | None`` for every caller and it keeps a direct call from
        touching the filesystem with no policy behind it.
        """
        if self._files is None:
            reason = self._files_error or "the files configuration is invalid."
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=f"{label} is unavailable: {reason}",
            )
        return self._files

    def _file_read_schema(self) -> dict[str, Any]:
        return {
            "name": "file_read",
            "description": (
                "Reads a UTF-8 text file inside the allowed roots. stdout holds JSON "
                "between DATA markers: {path, offset, chars_returned, total_chars, "
                "has_more, content}. While has_more, read on with offset + "
                "chars_returned. A binary file returns {path, binary, size_bytes} and no "
                "content. Paths must be absolute, with no '..' or '~'; a path outside the "
                "roots is refused. Use list_dir for a directory."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "Absolute path of the file to read, inside the allowed roots."
                        ),
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "default": 0,
                        "description": (
                            "Character offset to start reading at (default 0). Page "
                            "with the previous response's offset + chars_returned."
                        ),
                    },
                    "max_chars": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": MAX_READ_CHARS_CEILING,
                        "description": (
                            "Maximum characters to return. Defaults to the configured "
                            f"files.max_read_chars and is clamped to {MAX_READ_CHARS_CEILING}."
                        ),
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        }

    def _list_dir_schema(self) -> dict[str, Any]:
        return {
            "name": "list_dir",
            "description": (
                "Lists a directory inside the allowed roots. stdout holds JSON between "
                "DATA markers: {path, depth, entry_count, truncated, entries}, where "
                "each entry is {path, type, size_bytes} and type is file, dir or "
                "symlink. Entries are sorted by path; truncated means max_entries was "
                "reached. Symlinks are reported, never followed. Paths must be "
                "absolute, with no '..' or '~'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "Absolute path of the directory to list, inside the allowed roots."
                        ),
                    },
                    "depth": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": MAX_LIST_DIR_DEPTH,
                        "default": DEFAULT_LIST_DIR_DEPTH,
                        "description": (
                            "How many directory levels to descend: 1 (default) lists "
                            f"only this directory, up to {MAX_LIST_DIR_DEPTH}."
                        ),
                    },
                    "max_entries": {
                        "type": "integer",
                        "minimum": 1,
                        "description": (
                            "Maximum entries to return before reporting truncated. "
                            "Defaults to, and is clamped to, files.max_list_entries."
                        ),
                    },
                    "include_hidden": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Include entries whose name starts with a dot (default false)."
                        ),
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        }

    def _file_write_schema(self) -> dict[str, Any]:
        return {
            "name": "file_write",
            "description": (
                "Writes a whole text file inside the allowed roots, atomically. stdout "
                "holds JSON between DATA markers: {path, mode, bytes_written, "
                "total_bytes, created} — byte counts only, never the content back. "
                "mode create (default) fails if the path exists, overwrite replaces it, "
                "append adds to the end. Missing parent directories are created. "
                "Writing through an existing symlink is refused. Use file_edit to "
                "change part of a file."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "Absolute path of the file to write, inside the allowed roots."
                        ),
                    },
                    "content": {
                        "type": "string",
                        "description": (
                            "The text to write, UTF-8. Line endings are written exactly "
                            "as given. Capped at the configured files.max_write_bytes."
                        ),
                    },
                    "mode": {
                        "type": "string",
                        "enum": list(_FILE_WRITE_MODES),
                        "default": "create",
                        "description": (
                            "'create' (default) refuses to touch an existing file, "
                            "'overwrite' replaces its whole content, 'append' adds to "
                            "the end."
                        ),
                    },
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        }

    def _file_edit_schema(self) -> dict[str, Any]:
        return {
            "name": "file_edit",
            "description": (
                "Replaces one exact substring in an existing text file, atomically. "
                "old_str must appear exactly once: zero matches and two or more "
                "matches are both errors, so include surrounding lines until the "
                "snippet is unique. stdout holds JSON between DATA markers: {path, "
                "replaced, line, bytes_written} — byte counts only, never the content "
                "back. Line endings outside old_str are left untouched."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "Absolute path of the existing file to edit, inside the allowed roots."
                        ),
                    },
                    "old_str": {
                        "type": "string",
                        "description": (
                            "The exact text to replace, including indentation and line "
                            "breaks. Must occur exactly once in the file."
                        ),
                    },
                    "new_str": {
                        "type": "string",
                        "description": (
                            "The replacement text. Empty deletes old_str from the file."
                        ),
                    },
                },
                "required": ["path", "old_str", "new_str"],
                "additionalProperties": False,
            },
        }

    def _execute_file_read(self, args: dict[str, Any]) -> ToolResult:
        files = self._files_or_error("file_read")
        if isinstance(files, ToolResult):
            return files

        user_path, error = _require_path("file_read", args.get("path"))
        if error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=error)
        offset, error = _require_non_negative_int("file_read.offset", args.get("offset"))
        if error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=error)
        requested, error = _resolve_read_max_chars(args.get("max_chars"))
        if error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=error)
        max_chars = files.clamp_read_chars(requested)

        resolved = files.policy.resolve_for_read(user_path)
        if isinstance(resolved, PathPolicyError):
            return ToolResult(exit_code=1, stdout="", stderr=resolved.message)
        if os.path.isdir(resolved):
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=f"file_read.path is a directory; use list_dir: {_shown(user_path)}",
            )

        try:
            with open(resolved, "rb") as handle:
                head = handle.read(BINARY_SNIFF_BYTES)
            if is_probably_binary(head):
                # A binary file gets a successful, contentless observation: the
                # model asked a legitimate question ("what is in this file?") and
                # "it is 4 MiB of binary" is the honest answer, not an error.
                binary: dict[str, Any] = {
                    "path": user_path,
                    "binary": True,
                    "size_bytes": os.path.getsize(resolved),
                }
                return ToolResult(exit_code=0, stdout=wrap_external_data(binary), stderr="")
            chunk = read_chunk(resolved, offset, max_chars)
        except OSError as exc:
            return ToolResult(exit_code=1, stdout="", stderr=_io_error("file_read", user_path, exc))

        observation: dict[str, Any] = {
            "path": user_path,
            "offset": offset,
            "chars_returned": len(chunk.chunk),
            "total_chars": chunk.total_chars,
            "has_more": chunk.has_more,
            "content": chunk.chunk,
        }
        return ToolResult(exit_code=0, stdout=wrap_external_data(observation), stderr="")

    def _execute_list_dir(self, args: dict[str, Any]) -> ToolResult:
        files = self._files_or_error("list_dir")
        if isinstance(files, ToolResult):
            return files

        user_path, error = _require_path("list_dir", args.get("path"))
        if error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=error)
        depth, error = _resolve_list_depth(args.get("depth"))
        if error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=error)
        max_entries, error = _resolve_max_entries(args.get("max_entries"), files.max_list_entries)
        if error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=error)
        include_hidden = args.get("include_hidden", False)
        if include_hidden is None:
            include_hidden = False
        if not isinstance(include_hidden, bool):
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="list_dir.include_hidden must be a boolean.",
            )

        resolved = files.policy.resolve_for_read(user_path)
        if isinstance(resolved, PathPolicyError):
            return ToolResult(exit_code=1, stdout="", stderr=resolved.message)
        if not os.path.isdir(resolved):
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=f"list_dir.path is not a directory: {_shown(user_path)}",
            )

        try:
            entries, truncated = _walk_dir(
                resolved,
                PurePosixPath(user_path),
                depth=depth,
                max_entries=max_entries,
                include_hidden=include_hidden,
            )
        except OSError as exc:
            return ToolResult(exit_code=1, stdout="", stderr=_io_error("list_dir", user_path, exc))

        observation = {
            "path": user_path,
            "depth": depth,
            "entry_count": len(entries),
            "truncated": truncated,
            "entries": entries,
        }
        return ToolResult(exit_code=0, stdout=wrap_external_data(observation), stderr="")

    def _execute_file_write(self, args: dict[str, Any]) -> ToolResult:
        files = self._files_or_error("file_write")
        if isinstance(files, ToolResult):
            return files

        user_path, error = _require_path("file_write", args.get("path"))
        if error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=error)
        content = args.get("content")
        if not isinstance(content, str):
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="file_write.content must be a string.",
            )
        mode = args.get("mode", "create")
        if mode is None:
            mode = "create"
        if not isinstance(mode, str) or mode not in _FILE_WRITE_MODES:
            modes = ", ".join(_FILE_WRITE_MODES)
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=f"file_write.mode must be one of: {modes}.",
            )

        # Encoded once, and written as bytes, so a CRLF the model asked for is
        # the CRLF that lands on disk: no newline translation anywhere.
        payload = content.encode("utf-8")
        if len(payload) > files.max_write_bytes:
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=(
                    f"file_write.content is {len(payload)} bytes, over the "
                    f"{files.max_write_bytes} byte limit. Write it in append-mode pieces, "
                    "or produce it in the sandbox with shell."
                ),
            )

        resolved = files.policy.resolve_for_write(user_path)
        if isinstance(resolved, PathPolicyError):
            return ToolResult(exit_code=1, stdout="", stderr=resolved.message)
        symlink_error = _refuse_symlink_target("file_write", user_path)
        if symlink_error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=symlink_error)

        exists = os.path.lexists(resolved)
        if exists and mode == "create":
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=(
                    f"file_write.path already exists: {_shown(user_path)}. "
                    "Use mode 'overwrite' or 'append' to change it."
                ),
            )
        if exists and not os.path.isfile(resolved):
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=f"file_write.path is not a regular file: {_shown(user_path)}",
            )

        if mode == "append" and exists:
            # Append is read-modify-replace so the result is still one atomic
            # `os.replace`, which means the existing content is held in memory:
            # bounded by the same operator-facing number as the payload, rather
            # than by whatever happens to be on disk.
            try:
                existing = Path(resolved).read_bytes()
            except OSError as exc:
                return ToolResult(
                    exit_code=1, stdout="", stderr=_io_error("file_write", user_path, exc)
                )
            if len(existing) > files.max_write_bytes:
                return ToolResult(
                    exit_code=1,
                    stdout="",
                    stderr=(
                        f"file_write cannot append to a file of {len(existing)} bytes, over "
                        f"the {files.max_write_bytes} byte limit; use shell instead."
                    ),
                )
            payload = existing + payload

        failure = _atomic_write_bytes(resolved, payload)
        if failure is not None:
            return ToolResult(
                exit_code=1, stdout="", stderr=_io_error("file_write", user_path, failure)
            )

        observation = {
            "path": user_path,
            "mode": mode,
            "bytes_written": len(content.encode("utf-8")),
            "total_bytes": len(payload),
            "created": not exists,
        }
        return ToolResult(exit_code=0, stdout=wrap_external_data(observation), stderr="")

    def _execute_file_edit(self, args: dict[str, Any]) -> ToolResult:
        files = self._files_or_error("file_edit")
        if isinstance(files, ToolResult):
            return files

        user_path, error = _require_path("file_edit", args.get("path"))
        if error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=error)
        old_str = args.get("old_str")
        if not isinstance(old_str, str) or not old_str:
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="file_edit.old_str must be a non-empty string.",
            )
        new_str = args.get("new_str")
        if not isinstance(new_str, str):
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="file_edit.new_str must be a string.",
            )

        resolved = files.policy.resolve_for_write(user_path, must_exist=True)
        if isinstance(resolved, PathPolicyError):
            return ToolResult(exit_code=1, stdout="", stderr=resolved.message)
        symlink_error = _refuse_symlink_target("file_edit", user_path)
        if symlink_error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=symlink_error)
        if not os.path.isfile(resolved):
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=f"file_edit.path is not a regular file: {_shown(user_path)}",
            )

        try:
            data = Path(resolved).read_bytes()
        except OSError as exc:
            return ToolResult(exit_code=1, stdout="", stderr=_io_error("file_edit", user_path, exc))
        if len(data) > files.max_write_bytes:
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=(
                    f"file_edit cannot edit a file of {len(data)} bytes, over the "
                    f"{files.max_write_bytes} byte limit; use shell instead."
                ),
            )
        if is_probably_binary(data):
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=f"file_edit.path looks like a binary file: {_shown(user_path)}",
            )
        try:
            # Strict decode, unlike `file_read`: a replacement character written
            # back would silently corrupt the bytes it stood in for.
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=f"file_edit.path is not valid UTF-8 text: {_shown(user_path)}",
            )

        matches = text.count(old_str)
        if matches == 0:
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=(
                    "file_edit.old_str was not found in the file. Read the file and copy "
                    "the text to replace exactly, including indentation and line breaks."
                ),
            )
        if matches > 1:
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=(
                    f"file_edit.old_str is ambiguous, {matches} matches, include more "
                    "context so the snippet occurs exactly once."
                ),
            )

        index = text.index(old_str)
        line = text.count("\n", 0, index) + 1
        updated = (text[:index] + new_str + text[index + len(old_str) :]).encode("utf-8")

        failure = _atomic_write_bytes(resolved, updated)
        if failure is not None:
            return ToolResult(
                exit_code=1, stdout="", stderr=_io_error("file_edit", user_path, failure)
            )

        observation = {
            "path": user_path,
            "replaced": True,
            "line": line,
            "bytes_written": len(updated),
        }
        return ToolResult(exit_code=0, stdout=wrap_external_data(observation), stderr="")

    # --- Background sessions: shell_start, shell_poll, shell_write, shell_kill ---
    #
    # The one-shot `shell` tool kills anything that outlives `timeout_seconds`
    # and blocks the loop until it does, which makes a dev server, a full test
    # run or an interactive prompt impossible. These four put such a command in
    # `agent/shell_sessions.py`'s `SessionManager` instead: the agent starts it,
    # polls for new output when it chooses to wait, writes to its stdin, and
    # kills it. Every session belongs to this `Tools` instance, so the manager is
    # per-agent (a subagent builds its own `Tools`, hence its own manager and its
    # own sessions) and dies with the task in `reset_task_state`.

    def _session_manager(self) -> SessionManager:
        """The lazily built session manager, using the configured limits.

        Built here rather than in ``__init__`` so the common case -- an agent that
        never starts a background session -- owns no manager at all. Every limit
        is read defensively: the host validates them, but a Fire guest config
        predating these keys simply omits them, and a manager that refused to be
        built would take the whole tool group down with it.
        """
        if self._sessions is None:
            self._sessions = SessionManager(
                max_sessions=self._configured_max_sessions(),
                buffer_bytes=self._configured_session_buffer_bytes(),
                max_seconds=self._configured_session_max_seconds(),
                env_builder=self._shell_env,
            )
        return self._sessions

    def _configured_max_sessions(self) -> int:
        return _positive_int(self._shell_config().get("max_sessions"), DEFAULT_SHELL_MAX_SESSIONS)

    def _configured_session_buffer_bytes(self) -> int:
        return max(
            MIN_SHELL_SESSION_BUFFER_BYTES,
            _positive_int(
                self._shell_config().get("session_buffer_bytes"),
                DEFAULT_SHELL_SESSION_BUFFER_BYTES,
            ),
        )

    def _configured_session_max_seconds(self) -> float:
        raw = self._shell_config().get("session_max_seconds")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
            return float(DEFAULT_SHELL_SESSION_MAX_SECONDS)
        return float(raw)

    def _shell_config(self) -> dict[str, Any]:
        shell_cfg = self._config.get("shell")
        return shell_cfg if isinstance(shell_cfg, dict) else {}

    def _shell_start_schema(self) -> dict[str, Any]:
        return {
            "name": "shell_start",
            "description": (
                "Starts a bash command as a background session and returns at once. "
                "stdout holds JSON between DATA markers: {session_id, pid}. Read its "
                "output with shell_poll, send it stdin with shell_write, stop it with "
                "shell_kill. Use this for a server, a long build or a program that "
                "prompts; use shell for a command that finishes on its own. Sessions "
                "are killed when the task ends."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The bash command to run in the background.",
                    },
                    "workdir": {
                        "type": "string",
                        "description": (
                            "Existing directory to run the command in: an absolute "
                            "path inside the allowed roots, with no '..' or '~'. "
                            "Defaults to the agent's current directory."
                        ),
                    },
                    "tty": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Give the command a pseudo-terminal (default false), for "
                            "programs that only prompt or page when attached to one. "
                            "stdout and stderr are merged either way."
                        ),
                    },
                },
                "required": ["command"],
                "additionalProperties": False,
            },
        }

    def _shell_poll_schema(self) -> dict[str, Any]:
        return {
            "name": "shell_poll",
            "description": (
                "Reads output a background session produced since the last poll. stdout "
                "holds JSON between DATA markers: {session_id, output, dropped_bytes, "
                "exit_code, running, elapsed_seconds, has_more}; exit_code is null while "
                "it runs, and while has_more there is more buffered output to read. Omit "
                "session_id to list every session with its id, pid, command and state -- "
                "that is how a forgotten session_id is recovered."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {
                        "type": ["string", "null"],
                        "description": (
                            "The session to read, from shell_start. Omit it (or pass "
                            "null) to list all sessions instead of reading one."
                        ),
                    },
                    "max_chars": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": _MAX_SHELL_MAX_OUTPUT_CHARS,
                        "description": (
                            "Character budget for this poll's output (default "
                            "shell.max_output_chars). Output past it is not lost: it "
                            "stays buffered for the next poll."
                        ),
                    },
                    "wait_seconds": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": MAX_YIELD_SECONDS,
                        "default": 0,
                        "description": (
                            "Block up to this long for new output or an exit, returning "
                            f"the moment either happens (default 0, at most "
                            f"{MAX_YIELD_SECONDS:.0f})."
                        ),
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        }

    def _shell_write_schema(self) -> dict[str, Any]:
        return {
            "name": "shell_write",
            "description": (
                "Sends text to a background session's stdin. stdout holds JSON between "
                "DATA markers: {session_id, bytes_written}. Include the trailing newline "
                "yourself -- a line-buffered program reads nothing without one -- then "
                "read the answer with shell_poll. Writing to a session that has already "
                "exited is an error."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {
                        "type": "string",
                        "description": "The session to write to, from shell_start.",
                    },
                    "input": {
                        "type": "string",
                        "description": (
                            "Text to write to the session's stdin, at most "
                            f"{_SHELL_WRITE_MAX_CHARS} characters. End it with a newline "
                            "to submit a line."
                        ),
                    },
                },
                "required": ["session_id", "input"],
                "additionalProperties": False,
            },
        }

    def _shell_kill_schema(self) -> dict[str, Any]:
        return {
            "name": "shell_kill",
            "description": (
                "Stops a background session: SIGTERM to its process group, then SIGKILL "
                "if it ignores that. stdout holds JSON between DATA markers: "
                "{session_id, exit_code, running, elapsed_seconds}. A session that "
                "already exited reports its original exit code. Killing frees one "
                "session slot; output the session already produced can still be read "
                "with shell_poll."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {
                        "type": "string",
                        "description": "The session to stop, from shell_start.",
                    },
                },
                "required": ["session_id"],
                "additionalProperties": False,
            },
        }

    def _execute_shell_start(self, args: dict[str, Any]) -> ToolResult:
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="shell_start.command must be a non-empty string.",
            )
        cwd, workdir_error = self._resolve_workdir(args.get("workdir"), label="shell_start")
        if workdir_error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=workdir_error)
        tty = args.get("tty", False)
        if tty is None:
            tty = False
        if not isinstance(tty, bool):
            return ToolResult(exit_code=1, stdout="", stderr="shell_start.tty must be a boolean.")

        manager = self._session_manager()
        try:
            session_id = manager.start(command, workdir=cwd, tty=tty)
            info = manager.info(session_id)
        except ShellSessionError as exc:
            # Every failure the manager reports is actionable by the model (an
            # empty command, the session limit, a spawn failure), so its own
            # message is the observation.
            return ToolResult(exit_code=1, stdout="", stderr=str(exc))

        observation = {"session_id": session_id, "pid": info["pid"]}
        return ToolResult(exit_code=0, stdout=wrap_external_data(observation), stderr="")

    def _execute_shell_poll(self, args: dict[str, Any]) -> ToolResult:
        limit, clamp_notice, limit_error = self._resolve_poll_max_chars(args.get("max_chars"))
        if limit_error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=limit_error)
        wait_seconds, wait_error = _resolve_wait_seconds(args.get("wait_seconds"))
        if wait_error is not None:
            return ToolResult(exit_code=1, stdout="", stderr=wait_error)

        session_id = args.get("session_id")
        if session_id is None:
            # The listing is the cheap recovery path for a lost id, and it must
            # not bring a manager into existence just to say "no sessions".
            sessions = list(self._sessions.list()) if self._sessions is not None else []
            listing = {"sessions": sessions}
            return ToolResult(exit_code=0, stdout=wrap_external_data(listing), stderr="")
        if not isinstance(session_id, str) or not session_id.strip():
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="shell_poll.session_id must be a non-empty string, or omitted to list.",
            )

        manager = self._session_manager()
        try:
            polled = manager.poll(session_id.strip(), yield_seconds=wait_seconds, max_chars=limit)
            info = manager.info(session_id.strip())
        except SessionNotFound as exc:
            return ToolResult(exit_code=1, stdout="", stderr=_session_not_found(exc))
        except ShellSessionError as exc:
            return ToolResult(exit_code=1, stdout="", stderr=str(exc))

        # The same head+tail cut and the same operator-facing budget as `shell`.
        # Unlike `shell` it is a ceiling rather than a routine event: the manager
        # hands over at most `limit` characters and holds the rest for the next
        # poll, so a session's output is paged, never silently dropped in the
        # middle. `has_more` is what tells the model to poll again.
        shown = truncate_head_tail(str(polled["new_output"]), max_chars=limit).text
        unread = int(info["buffered_bytes"]) + int(info["pending_chars"])
        observation = {
            "session_id": session_id.strip(),
            "output": shown,
            "dropped_bytes": polled["dropped_bytes"],
            "exit_code": polled["exit_code"],
            "running": polled["exit_code"] is None,
            "elapsed_seconds": polled["elapsed_seconds"],
            "has_more": unread > 0,
        }
        return ToolResult(
            exit_code=0,
            stdout=wrap_external_data(observation),
            stderr=clamp_notice or "",
        )

    def _execute_shell_write(self, args: dict[str, Any]) -> ToolResult:
        session_id = args.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="shell_write.session_id must be a non-empty string.",
            )
        text = args.get("input")
        if not isinstance(text, str):
            return ToolResult(exit_code=1, stdout="", stderr="shell_write.input must be a string.")
        if len(text) > _SHELL_WRITE_MAX_CHARS:
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr=(
                    f"shell_write.input is {len(text)} characters, over the "
                    f"{_SHELL_WRITE_MAX_CHARS} limit. Write a file with file_write and have "
                    "the session read that instead."
                ),
            )

        manager = self._session_manager()
        try:
            written = manager.write(session_id.strip(), text)
        except SessionNotFound as exc:
            return ToolResult(exit_code=1, stdout="", stderr=_session_not_found(exc))
        except ShellSessionError as exc:
            return ToolResult(exit_code=1, stdout="", stderr=str(exc))

        observation = {"session_id": session_id.strip(), "bytes_written": written}
        return ToolResult(exit_code=0, stdout=wrap_external_data(observation), stderr="")

    def _execute_shell_kill(self, args: dict[str, Any]) -> ToolResult:
        session_id = args.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="shell_kill.session_id must be a non-empty string.",
            )

        manager = self._session_manager()
        try:
            exit_code = manager.kill(session_id.strip())
            info = manager.info(session_id.strip())
        except SessionNotFound as exc:
            return ToolResult(exit_code=1, stdout="", stderr=_session_not_found(exc))
        except ShellSessionError as exc:
            return ToolResult(exit_code=1, stdout="", stderr=str(exc))

        observation = {
            "session_id": session_id.strip(),
            "exit_code": exit_code,
            "running": bool(info["running"]),
            "elapsed_seconds": info["elapsed_seconds"],
        }
        return ToolResult(exit_code=0, stdout=wrap_external_data(observation), stderr="")

    def _resolve_poll_max_chars(self, raw: Any) -> tuple[int, str | None, str | None]:
        """Resolve one poll's output budget: ``(limit, clamp notice, error)``.

        The same default and the same hard ceiling as `shell`, so both tools
        answer to one operator-facing number.
        """
        if raw is None:
            return self._configured_max_output_chars(), None, None
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            return (
                0,
                None,
                "shell_poll.max_chars must be an integer between 1 and "
                f"{_MAX_SHELL_MAX_OUTPUT_CHARS}.",
            )
        if raw > _MAX_SHELL_MAX_OUTPUT_CHARS:
            notice = (
                f"[Requested max_chars={raw} exceeds the {_MAX_SHELL_MAX_OUTPUT_CHARS} "
                f"ceiling; clamped to {_MAX_SHELL_MAX_OUTPUT_CHARS}.]"
            )
            return _MAX_SHELL_MAX_OUTPUT_CHARS, notice, None
        return raw, None, None


def _resolve_wait_seconds(raw: Any) -> tuple[float, str | None]:
    """Validate `shell_poll.wait_seconds`, clamping to the manager's ceiling.

    Waiting is the agent's own choice, so asking for too much is not an error;
    it is silently held to `MAX_YIELD_SECONDS` because a poll must never hold the
    loop long enough to look like a hang.
    """
    if raw is None:
        return 0.0, None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw < 0:
        return 0.0, "shell_poll.wait_seconds must be a number greater than or equal to zero."
    return min(float(raw), MAX_YIELD_SECONDS), None


def _session_not_found(exc: SessionNotFound) -> str:
    """The manager's message plus the recovery move the model can make."""
    return f"{exc} Call shell_poll with no session_id to list the sessions that exist."


def _runtime_mode(config: dict[str, Any]) -> str:
    """Decide which mode's file-tool defaults apply, from the config `Tools` gets.

    In Yolo the agent is handed the *whole* host config, which carries
    ``mode: yolo``. In Fire the guest is handed the sanitized MMDS payload, which
    deliberately carries no ``mode`` key at all — only the settings the host
    chose to forward. So ``mode: yolo`` is the one positive signal for Yolo, and
    everything else (a guest config, a bare ``{}`` in a test, a garbled value)
    falls to ``fire``, whose defaults are the conservative ones: three fixed
    mount points that exist only inside the microVM, rather than anything derived
    from the host's cwd or home directory.
    """
    return "yolo" if config.get("mode") == "yolo" else "fire"


def _require_path(label: str, raw: Any) -> tuple[str, str | None]:
    """Check that a `path` argument is present and a string, before policy sees it."""
    if not isinstance(raw, str) or not raw.strip():
        return "", f"{label}.path must be a non-empty string."
    return raw.strip(), None


def _require_non_negative_int(field: str, raw: Any) -> tuple[int, str | None]:
    if raw is None:
        return 0, None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return 0, f"{field} must be an integer greater than or equal to zero."
    return raw, None


def _resolve_read_max_chars(raw: Any) -> tuple[int | None, str | None]:
    """Validate `file_read.max_chars`; ``None`` means "use the configured budget"."""
    if raw is None:
        return None, None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return None, "file_read.max_chars must be an integer greater than zero."
    return raw, None


def _resolve_list_depth(raw: Any) -> tuple[int, str | None]:
    if raw is None:
        return DEFAULT_LIST_DIR_DEPTH, None
    if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= MAX_LIST_DIR_DEPTH:
        return 0, f"list_dir.depth must be an integer between 1 and {MAX_LIST_DIR_DEPTH}."
    return raw, None


def _resolve_max_entries(raw: Any, configured: int) -> tuple[int, str | None]:
    """Resolve `max_entries` against the configured cap, which is also the ceiling."""
    if raw is None:
        return configured, None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return 0, "list_dir.max_entries must be an integer greater than zero."
    return min(raw, configured), None


def _refuse_symlink_target(label: str, user_path: str) -> str | None:
    """Refuse a write whose final component is itself a symlink.

    `PathPolicy.resolve_for_write` already refuses a path crossing a symlink that
    leaves the roots; this covers the remaining case, a link *inside* the roots.
    Replacing the link's target rather than the link is the surprising outcome
    either way, and "the model changed a file it did not name" is worth refusing
    even when the file it would have changed was allowed.
    """
    if os.path.islink(user_path):
        return f"{label}.path is a symlink; refusing to write through it: {_shown(user_path)}"
    return None


def _walk_dir(
    root: Path,
    display_root: PurePosixPath,
    *,
    depth: int,
    max_entries: int,
    include_hidden: bool,
) -> tuple[list[dict[str, Any]], bool]:
    """Collect up to ``max_entries`` entries under ``root``, ``depth`` levels deep.

    Paths are reported relative to ``display_root`` — the string the caller
    supplied — not to the resolved directory, so a listing never reveals where an
    in-root symlink actually points.

    Symlinks are reported by type and never descended into: a link is a fact
    about the directory, following it is a second containment question, and
    refusing to ask it also makes a directory loop impossible. Truncation is
    decided during a deterministic sorted-name traversal, so the *set* of entries
    a capped listing returns is stable; the final list is then sorted by path for
    presentation.
    """
    entries: list[dict[str, Any]] = []
    truncated = False

    def visit(current: Path, display: PurePosixPath, level: int) -> None:
        nonlocal truncated
        if truncated:
            return
        try:
            names = sorted(os.listdir(current))
        except OSError:
            # A directory that cannot be listed (permissions, a race) is not a
            # reason to fail the whole call; it simply contributes nothing.
            return
        for name in names:
            if not include_hidden and name.startswith("."):
                continue
            if len(entries) >= max_entries:
                truncated = True
                return
            child = current / name
            child_display = display / name
            try:
                stat = os.lstat(child)
            except OSError:
                continue
            kind = _entry_kind(stat.st_mode)
            entries.append(
                {
                    "path": str(child_display),
                    "type": kind,
                    "size_bytes": int(stat.st_size),
                }
            )
            if kind == "dir" and level < depth:
                visit(child, child_display, level + 1)
                if truncated:
                    return

    visit(root, display_root, 1)
    entries.sort(key=lambda entry: str(entry["path"]))
    return entries, truncated


def _entry_kind(mode: int) -> str:
    """Classify one directory entry from its ``lstat`` mode.

    Symlinks are checked first and reported as ``symlink`` whatever they point
    at, so the model is told about the indirection rather than about the target.
    """
    if stat_module.S_ISLNK(mode):
        return "symlink"
    if stat_module.S_ISDIR(mode):
        return "dir"
    return "file"


def _atomic_write_bytes(target: Path, payload: bytes) -> OSError | None:
    """Replace ``target`` with ``payload`` atomically, or return the failure.

    A temporary file in the *same directory* (so `os.replace` is a rename within
    one filesystem, which is atomic) is written, flushed, fsynced and then
    renamed over the target. Every failure path removes the temporary file, so a
    crash mid-write leaves either the old file untouched or, for a new path, no
    file at all — never a half-written one and never a stray temporary.
    """
    directory = target.parent
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return exc

    handle = None
    tmp_name: str | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=_ATOMIC_WRITE_PREFIX, dir=str(directory))
        handle = os.fdopen(fd, "wb")
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        handle = None
        os.replace(tmp_name, str(target))
        tmp_name = None
    except OSError as exc:
        return exc
    finally:
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return None


def _io_error(label: str, user_path: str, exc: OSError) -> str:
    """Render a filesystem failure without echoing the resolved host path.

    ``OSError.strerror`` is the message without the filename ``str(exc)`` would
    append, so the refusal quotes only the string the caller already supplied.
    """
    detail = exc.strerror or exc.__class__.__name__
    return f"{label} failed on {_shown(user_path)}: {detail}"


def _positive_int(raw: Any, default: int) -> int:
    """Coerce a config value to a positive int, falling back to ``default``."""
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return default
    return raw


def _resolve_web_search_queries(args: dict[str, Any]) -> tuple[list[str], bool, str | None]:
    """Resolve `query` XOR `queries` into the query list sent to the broker.

    The second element says which spelling the model used: it decides whether the
    observation is unwrapped to the flat single-query shape.
    """
    query_raw = args.get("query")
    queries_raw = args.get("queries")
    if query_raw is not None and queries_raw is not None:
        return [], False, "web_search accepts query or queries, not both."
    if query_raw is not None:
        if not isinstance(query_raw, str) or not query_raw.strip():
            return [], True, "web_search.query must be a string."
        query = query_raw.strip()
        if len(query) > _WEB_SEARCH_MAX_QUERY_CHARS:
            return [], True, _web_search_query_length_error()
        return [query], True, None
    if queries_raw is None:
        return [], True, "web_search needs a query or a queries list."
    shape = (
        f"web_search.queries must be a list of 1 to {_WEB_SEARCH_MAX_QUERIES} non-empty strings."
    )
    if not isinstance(queries_raw, list) or not 1 <= len(queries_raw) <= _WEB_SEARCH_MAX_QUERIES:
        return [], False, shape
    queries: list[str] = []
    for item in queries_raw:
        if not isinstance(item, str) or not item.strip():
            return [], False, shape
        query = item.strip()
        if len(query) > _WEB_SEARCH_MAX_QUERY_CHARS:
            return [], False, _web_search_query_length_error()
        # Repeating a query would spend a rate-limit token on an answer the
        # model already has, so duplicates collapse rather than being refused.
        if query not in queries:
            queries.append(query)
    return queries, False, None


def _web_search_query_length_error() -> str:
    return f"web_search queries must be {_WEB_SEARCH_MAX_QUERY_CHARS} characters or fewer."


def _resolve_web_search_domains(raw: Any) -> tuple[list[str], str | None]:
    if raw is None:
        return [], None
    if not isinstance(raw, list) or len(raw) > _WEB_SEARCH_MAX_DOMAINS:
        return [], (
            f"web_search.domains must be a list of at most {_WEB_SEARCH_MAX_DOMAINS} hostnames."
        )
    domains: list[str] = []
    for item in raw:
        domain = item.strip().lower() if isinstance(item, str) else ""
        if not _WEB_SEARCH_DOMAIN_PATTERN.fullmatch(domain):
            return [], "web_search.domains entries must be hostnames matching ^[a-z0-9.-]+$."
        if domain not in domains:
            domains.append(domain)
    return domains, None


def _resolve_web_search_recency_days(raw: Any) -> tuple[int | None, str | None]:
    if raw is None:
        return None, None
    if (
        isinstance(raw, bool)
        or not isinstance(raw, int)
        or not 1 <= raw <= _WEB_SEARCH_MAX_RECENCY_DAYS
    ):
        return None, (
            "web_search.recency_days must be an integer between 1 and "
            f"{_WEB_SEARCH_MAX_RECENCY_DAYS}."
        )
    return raw, None


def _resolve_web_search_max_results(raw: Any, cap: int) -> tuple[int, str | None]:
    """Resolve the per-query result count, defaulting to the configured cap."""
    if raw is None:
        return cap, None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return 0, f"web_search.max_results must be an integer between 1 and {cap}."
    # Asking for more than the operator configured is clamped rather than
    # refused: the model has no way to know the cap before it calls.
    return min(raw, cap), None


def _single_group_results(outcome: dict[str, Any]) -> list[Any]:
    """Pull the one result list out of a broker envelope for a one-query call."""
    results = outcome.get("results")
    if results is None:
        groups = outcome.get("groups")
        if isinstance(groups, list) and groups and isinstance(groups[0], dict):
            results = groups[0].get("results")
    return results if isinstance(results, list) else []


def _resolve_web_fetch_extract(raw: Any) -> tuple[str, str | None]:
    if raw is None:
        return "text", None
    if not isinstance(raw, str) or raw not in _WEB_FETCH_EXTRACT_MODES:
        modes = ", ".join(_WEB_FETCH_EXTRACT_MODES)
        return "", f"web_fetch.extract must be one of: {modes}."
    return raw, None


def _resolve_web_fetch_offset(raw: Any) -> tuple[int, str | None]:
    if raw is None:
        return 0, None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return 0, "web_fetch.offset must be an integer greater than or equal to zero."
    return raw, None


def _resolve_web_fetch_find(raw: Any) -> tuple[str | None, str | None]:
    if raw is None:
        return None, None
    if not isinstance(raw, str) or not 1 <= len(raw) <= _WEB_FETCH_FIND_MAX_CHARS:
        return None, (
            f"web_fetch.find must be a string of 1 to {_WEB_FETCH_FIND_MAX_CHARS} characters."
        )
    return raw, None


def _minimized_headers(raw: Any) -> dict[str, str]:
    """Keep only the few response headers a reader can act on, lower-cased."""
    if not isinstance(raw, dict):
        return {}
    lowered: dict[str, Any] = {}
    for key, value in raw.items():
        if isinstance(key, str):
            lowered.setdefault(key.lower(), value)
    return {
        name: lowered[name] if isinstance(lowered[name], str) else str(lowered[name])
        for name in _WEB_FETCH_KEPT_HEADERS
        if name in lowered
    }


def _find_windows(
    text: str, needle: str, offset: int, max_chars: int
) -> tuple[list[dict[str, Any]], int, bool]:
    """Locate ``needle`` in ``text``, returning ``(windows, chars, has_more)``.

    The search is a case-insensitive literal, run as an escaped regex rather
    than over a lower-cased copy: case folding can change a string's length,
    and ``char_offset`` has to be an index into ``text`` the caller can hand
    straight back as ``offset``.
    """
    pattern = re.compile(re.escape(needle), re.IGNORECASE)
    windows: list[dict[str, Any]] = []
    used = 0
    has_more = False
    for match in pattern.finditer(text, offset):
        if len(windows) >= _WEB_FETCH_FIND_MAX_MATCHES:
            has_more = True
            break
        start = max(0, match.start() - _WEB_FETCH_FIND_WINDOW_CHARS)
        end = min(len(text), match.end() + _WEB_FETCH_FIND_WINDOW_CHARS)
        window = text[start:end]
        remaining = max_chars - used
        if remaining <= 0:
            has_more = True
            break
        if len(window) > remaining:
            # The read budget applies to matches too, so a small max_chars can
            # never be escaped by asking for ten windows instead of one page.
            window = window[:remaining]
            has_more = True
        used += len(window)
        windows.append({"char_offset": match.start(), "text": window})
        if has_more:
            break
    return windows, used, has_more


def _denylisted_pattern(name: str, patterns: tuple[str, ...]) -> str | None:
    """First denylist glob matching ``name``, compared case-insensitively."""
    upper = name.upper()
    for pattern in patterns:
        if fnmatch.fnmatchcase(upper, pattern.upper()):
            return pattern
    return None


def wrap_external_data(payload: dict[str, Any]) -> str:
    body = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    return f"--- BEGIN DATA ---\n{body}\n--- END DATA ---"
