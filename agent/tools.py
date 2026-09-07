"""Built-in tool primitives for strangeclaw."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.broker_client import BrokerClient, HostServiceError
from agent.llm_types import ToolCall
from agent.truncate import truncate_head_tail

_DEFAULT_SHELL_TIMEOUT_SECONDS = 60.0
_HTTP_REQUEST_ALLOWED_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH"}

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
CAPABILITY_TOOL_NAMES: tuple[str, ...] = ("shell", "web_search", "web_fetch", "http_request")

_SPAWN_SUBAGENT_TOGGLE = "spawn_subagent"


def default_tool_toggles() -> dict[str, bool]:
    """Default enable/disable state for every config-toggleable tool.

    Capability tools default on; the `spawn_subagent` orchestration capability
    defaults off (both it and `subagents.enabled` must be set to run children).
    """
    toggles: dict[str, bool] = {name: True for name in CAPABILITY_TOOL_NAMES}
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
        raw_tools = config.get("tools")
        if isinstance(raw_tools, dict):
            enabled: set[str] = {
                name
                for name in CAPABILITY_TOOL_NAMES
                if bool(raw_tools.get(name, True))
            }
        else:
            enabled = set(CAPABILITY_TOOL_NAMES)
        self._enabled = enabled

    def list_enabled(self) -> list[str]:
        """Return enabled tool names."""
        return sorted(self._enabled)

    def reset_task_state(self, task_id: str | None = None) -> None:
        """Drop per-task shell state: clear spilled output and restart numbering.

        Called by the agent at task start and on stop. Spill files are scratch
        for one task only; leaving them would let a later task read (and export)
        output it never produced, and would let the ``<task>-<n>`` names collide.
        """
        self._clear_spill_dir()
        self._task_counter += 1
        label = _TASK_LABEL_UNSAFE.sub("-", task_id or "").strip("-")[:48]
        self._task_label = label or f"task{self._task_counter}"
        self._shell_call_counter = 0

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

        cwd, workdir_error = _resolve_workdir(args.get("workdir"))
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

    def _resolve_output_limit(
        self, args: dict[str, Any]
    ) -> tuple[int, str | None, str | None]:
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
            if not isinstance(key, str) or not _ENV_NAME_PATTERN.match(key):
                return {}, (
                    "shell.env keys must be environment variable names "
                    "matching [A-Za-z_][A-Za-z0-9_]*."
                )
            if not isinstance(value, str):
                return {}, f"shell.env value for {key} must be a string."
            if len(value.encode("utf-8")) > _SHELL_ENV_MAX_VALUE_BYTES:
                return {}, (
                    f"shell.env value for {key} exceeds "
                    f"{_SHELL_ENV_MAX_VALUE_BYTES} bytes."
                )
            pattern = _denylisted_pattern(key, denylist)
            if pattern is not None:
                return {}, (
                    f"shell.env key {key} is refused by the "
                    f"shell.env_denylist pattern '{pattern}'."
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
        patterns = tuple(
            entry.strip() for entry in raw if isinstance(entry, str) and entry.strip()
        )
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
        return tuple(
            name.strip() for name in raw_names if isinstance(name, str) and name.strip()
        )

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
                            "Existing directory to run the command in. "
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
                "Runs `query` against the configured search engine through the host "
                "broker. On success, exit_code is 0 and stdout holds JSON between DATA "
                "markers: {results: [{title, url, snippet}]}, capped at the configured "
                "max_results with no paging — narrow the query for different "
                "results. On failure, stdout holds the broker's error JSON; for "
                "policy_denied, do not retry the same query — report reason, "
                "requested_method, requested_url. Use web_fetch to read a page's "
                "content."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "The search query text.",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        }

    @staticmethod
    def _web_fetch_schema() -> dict[str, Any]:
        return {
            "name": "web_fetch",
            "description": (
                "Fetches url with GET through the host broker. On success, "
                "exit_code is 0 and stdout holds JSON between DATA markers: {status_code, "
                "headers, body, truncated}; body is decoded text cut at a fixed "
                "byte cap with no way to fetch the rest. On failure, stdout holds "
                "the broker's error JSON; for policy_denied, do not retry the "
                "same URL — report reason, requested_method, requested_url. Use "
                "http_request for authenticated requests or other methods."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "The URL to fetch with GET.",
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
                        "description": (
                            "HTTP method: one of GET, POST, PUT, DELETE, PATCH."
                        ),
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
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            return ToolResult(exit_code=1, stdout="", stderr="web_search.query must be a string.")
        max_results = self._configured_max_results()
        if max_results is None:
            return ToolResult(
                exit_code=1,
                stdout="",
                stderr="web_search.max_results must be a positive integer.",
            )
        return self._dispatch_broker_action(
            {
                "action": "web_search",
                "query": query.strip(),
                "max_results": max_results,
            },
            label="web_search",
        )

    def _execute_web_fetch(self, args: dict[str, Any]) -> ToolResult:
        url = args.get("url")
        if not isinstance(url, str) or not url.strip():
            return ToolResult(exit_code=1, stdout="", stderr="web_fetch.url must be a string.")
        return self._dispatch_broker_action(
            {"action": "web_fetch", "url": url.strip()},
            label="web_fetch",
        )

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
        return ToolResult(
            exit_code=0 if success else 1,
            stdout=wrap_external_data(result),
            stderr="",
        )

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


def _resolve_workdir(raw: Any) -> tuple[str | None, str | None]:
    """Validate the `workdir` argument, returning ``(cwd, error)``."""
    if raw is None:
        return None, None
    if not isinstance(raw, str) or not raw.strip():
        return None, "shell.workdir must be a non-empty string when provided."
    candidate = Path(raw.strip()).expanduser()
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None, f"shell.workdir does not exist: {raw}"
    if not resolved.is_dir():
        return None, f"shell.workdir is not a directory: {raw}"
    return str(resolved), None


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
