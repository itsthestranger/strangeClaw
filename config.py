"""Configuration loading for strangeclaw."""

from __future__ import annotations

import logging
import os
import re
import zoneinfo
from pathlib import Path, PurePosixPath
from typing import Any, cast

import yaml

from agent.files import (
    DEFAULT_MAX_LIST_ENTRIES,
    DEFAULT_MAX_READ_CHARS,
    DEFAULT_MAX_WRITE_BYTES,
    MAX_READ_CHARS_CEILING,
    FilesConfigError,
    parse_allowed_roots,
)
from agent.tools import (
    DEFAULT_SHELL_ENV_DENYLIST,
    DEFAULT_SHELL_MAX_OUTPUT_CHARS,
    DEFAULT_SHELL_MAX_SESSIONS,
    DEFAULT_SHELL_SESSION_BUFFER_BYTES,
    DEFAULT_SHELL_SESSION_MAX_SECONDS,
    MIN_SHELL_SESSION_BUFFER_BYTES,
    default_tool_toggles,
)
from agent.transport import derive_max_frame_bytes

DEFAULT_FALLBACK_CONFIG = Path(__file__).resolve().parent / "config.example.yaml"
ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
ENV_VAR_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
LOGGER = logging.getLogger(__name__)
DEFAULT_TIMEZONE = "UTC"
_LOCALTIME_PATH = Path("/etc/localtime")
# Config-toggleable tool names = capability tools + the spawn_subagent toggle,
# derived from the canonical registry in agent.tools so the two never drift.
_KNOWN_TOOL_NAMES = set(default_tool_toggles())

REQUIRED_FIELDS: tuple[tuple[str, ...], ...] = (
    ("mode",),
    ("adapters", "enabled"),
    ("approval_mode",),
    ("llm", "model"),
    ("llm", "api_key"),
    ("llm", "max_tokens"),
    ("llm", "temperature"),
    ("context", "token_budget"),
    ("context", "summary_threshold"),
    ("loop", "max_iterations"),
    ("firecracker", "binary"),
    ("firecracker", "kernel"),
    ("firecracker", "rootfs"),
    ("firecracker", "vcpu"),
    ("firecracker", "mem_mb"),
    ("firecracker", "host_iface"),
    ("firecracker", "boot_timeout"),
    ("firecracker", "tap_subnet_base"),
    ("telegram", "token"),
)


class ConfigError(ValueError):
    """Raised when configuration cannot be loaded or validated."""


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    """Load and validate strangeclaw configuration."""
    source_path = _resolve_config_path(config_path)
    raw = _load_yaml(source_path)
    resolved_any = _resolve_env_vars(raw, path=())
    if not isinstance(resolved_any, dict):
        raise ConfigError(f"Config file {source_path} must contain a top-level mapping.")
    resolved = cast(dict[str, Any], resolved_any)
    _validate_required_fields(resolved, source_path)
    _validate_optional_fields(resolved)
    return resolved


def _resolve_config_path(config_path: Path | None) -> Path:
    default_user_config = Path.home() / ".strangeclaw" / "config.yaml"
    if config_path is not None:
        path = config_path.expanduser()
        if not path.exists():
            raise ConfigError(f"Config file not found: {path}")
        return path

    if default_user_config.exists():
        return default_user_config
    if DEFAULT_FALLBACK_CONFIG.exists():
        LOGGER.warning(
            "No user config at %s (HOME=%s); falling back to the example config %s. "
            "Under sudo, HOME may be reset to the target user's home; "
            'launch with `sudo env HOME="$HOME" ...` to keep your own config.',
            default_user_config,
            os.environ.get("HOME", ""),
            DEFAULT_FALLBACK_CONFIG,
        )
        return DEFAULT_FALLBACK_CONFIG
    raise ConfigError(
        "No configuration found. Expected either "
        f"{default_user_config} or {DEFAULT_FALLBACK_CONFIG}."
    )


def _load_yaml(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            loaded = yaml.safe_load(handle)
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc

    if not isinstance(loaded, dict):
        raise ConfigError(f"Config file {path} must contain a top-level mapping.")
    return cast(dict[str, Any], loaded)


def _resolve_env_vars(value: Any, path: tuple[str, ...]) -> Any:
    if isinstance(value, dict):
        return {key: _resolve_env_vars(item, path + (str(key),)) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve_env_vars(item, path + (str(index),)) for index, item in enumerate(value)]
    if isinstance(value, str):
        return ENV_PATTERN.sub(lambda match: _lookup_env(match.group(1), path), value)
    return value


def _lookup_env(var_name: str, path: tuple[str, ...]) -> str:
    value = os.getenv(var_name)
    if value is None:
        dotted_path = ".".join(path) if path else "<root>"
        raise ConfigError(
            f"Missing environment variable '{var_name}' required by config field '{dotted_path}'."
        )
    return value


def _validate_required_fields(config: dict[str, Any], source_path: Path) -> None:
    missing: list[str] = []
    for field_path in REQUIRED_FIELDS:
        current: Any = config
        valid = True
        for key in field_path:
            if not isinstance(current, dict) or key not in current:
                valid = False
                break
            current = current[key]
        if not valid:
            missing.append(".".join(field_path))

    if missing:
        missing_text = ", ".join(missing)
        raise ConfigError(f"Missing required config fields in {source_path}: {missing_text}")


def _validate_optional_fields(config: dict[str, Any]) -> None:
    _validate_legacy_integrations_field(config)
    _validate_llm_optional_fields(config)
    _validate_coordinator_optional_fields(config)
    _validate_subagents_optional_fields(config)
    _validate_tools_optional_fields(config)
    _validate_shell_optional_fields(config)
    _validate_files_optional_fields(config)
    _validate_web_search_optional_fields(config)
    _validate_web_fetch_optional_fields(config)
    _validate_skills_optional_fields(config)
    _validate_host_services_optional_fields(config)
    _validate_firecracker_optional_fields(config)
    _validate_session_journal_optional_fields(config)
    _validate_runtime_optional_fields(config)


def _validate_legacy_integrations_field(config: dict[str, Any]) -> None:
    if "integrations" not in config:
        return
    raise ConfigError(
        "Config field integrations is no longer supported. "
        "Move external API credentials to ~/.strangeclaw/secrets.yaml."
    )


def _validate_llm_optional_fields(config: dict[str, Any]) -> None:
    llm_section = config.get("llm")
    if not isinstance(llm_section, dict):
        raise ConfigError("Config field llm must be a mapping.")

    if "api_base" not in llm_section:
        llm_section["api_base"] = None
        return

    api_base = llm_section["api_base"]
    if api_base is None:
        return
    if not isinstance(api_base, str) or not api_base.strip():
        raise ConfigError("Config field llm.api_base must be a non-empty string or null.")
    llm_section["api_base"] = api_base.strip()


def _validate_coordinator_optional_fields(config: dict[str, Any]) -> None:
    coordinator_section = config.get("coordinator")
    if coordinator_section is None:
        config["coordinator"] = {"max_active_sessions": 8}
        return
    if not isinstance(coordinator_section, dict):
        raise ConfigError("Config field coordinator must be a mapping.")

    max_active_sessions_raw = coordinator_section.get("max_active_sessions", 8)
    if isinstance(max_active_sessions_raw, bool):
        raise ConfigError("Config field coordinator.max_active_sessions must be an integer.")
    try:
        max_active_sessions = int(max_active_sessions_raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(
            "Config field coordinator.max_active_sessions must be an integer."
        ) from exc
    if max_active_sessions <= 0:
        raise ConfigError("Config field coordinator.max_active_sessions must be greater than zero.")
    coordinator_section["max_active_sessions"] = max_active_sessions


def _validate_subagents_optional_fields(config: dict[str, Any]) -> None:
    defaults: dict[str, Any] = {
        "enabled": False,
        "max_children_per_task": 3,
        "max_iterations": 20,
        "timeout_seconds": 600,
        "max_context_chars": 20000,
        "max_result_chars": 20000,
        "max_files_bytes": 10 * 1024 * 1024,
        "journal_events": "summary",
    }
    section = config.get("subagents")
    if section is None:
        config["subagents"] = dict(defaults)
        return
    if not isinstance(section, dict):
        raise ConfigError("Config field subagents must be a mapping.")

    enabled = section.get("enabled", defaults["enabled"])
    if not isinstance(enabled, bool):
        raise ConfigError("Config field subagents.enabled must be a boolean.")

    normalized: dict[str, Any] = {"enabled": enabled}
    for key in (
        "max_children_per_task",
        "max_iterations",
        "timeout_seconds",
        "max_context_chars",
        "max_result_chars",
        "max_files_bytes",
    ):
        normalized[key] = _require_positive_int(section.get(key, defaults[key]), f"subagents.{key}")

    journal_events_raw = section.get("journal_events", defaults["journal_events"])
    if not isinstance(journal_events_raw, str):
        raise ConfigError("Config field subagents.journal_events must be a string.")
    journal_events = journal_events_raw.strip().lower()
    if journal_events not in {"none", "summary", "full"}:
        raise ConfigError(
            "Config field subagents.journal_events must be one of: none, summary, full."
        )
    normalized["journal_events"] = journal_events

    config["subagents"] = normalized


def _require_positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"Config field {field_name} must be an integer.")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Config field {field_name} must be an integer.") from exc
    if result <= 0:
        raise ConfigError(f"Config field {field_name} must be greater than zero.")
    return result


def _validate_tools_optional_fields(config: dict[str, Any]) -> None:
    tools_section = config.get("tools")
    default_tools = default_tool_toggles()
    if tools_section is None:
        config["tools"] = default_tools
        return
    if not isinstance(tools_section, dict):
        raise ConfigError("Config field tools must be a mapping.")

    normalized = dict(default_tools)
    for key, value in tools_section.items():
        if not isinstance(key, str):
            raise ConfigError("Config field tools keys must be strings.")
        if not isinstance(value, bool):
            raise ConfigError(f"Config field tools.{key} must be a boolean.")
        if key not in _KNOWN_TOOL_NAMES:
            LOGGER.warning(
                "Unknown tool name in config.tools: %s. Supported tools: %s",
                key,
                ", ".join(sorted(_KNOWN_TOOL_NAMES)),
            )
            continue
        normalized[key] = value
    config["tools"] = normalized


def _validate_shell_optional_fields(config: dict[str, Any]) -> None:
    """Normalize the `shell` section: env passthrough, env denylist, output cap.

    The shell tool builds its child environment from a fixed allowlist rather
    than inheriting the parent environment; `env_passthrough` names the extra
    variables an operator wants forwarded, and defaults to empty. `env_denylist`
    is the other half of that composition: the allowlist decides what is
    inherited, the denylist decides which names the *model* may add through the
    tool's `env` argument. `max_output_chars` is the shell output budget, and
    `max_sessions`/`session_buffer_bytes`/`session_max_seconds` bound the
    background sessions the `shell_start` family runs.
    """
    shell_section = config.get("shell")
    if shell_section is None:
        shell_section = {}
        config["shell"] = shell_section
    if not isinstance(shell_section, dict):
        raise ConfigError("Config field shell must be a mapping.")

    _normalize_shell_env_passthrough(shell_section)
    _normalize_shell_env_denylist(shell_section)
    _normalize_shell_max_output_chars(config, shell_section)
    _normalize_shell_session_limits(shell_section)


def _normalize_shell_env_passthrough(shell_section: dict[str, Any]) -> None:
    raw_names = shell_section.get("env_passthrough")
    if raw_names is None:
        shell_section["env_passthrough"] = []
        return
    if not isinstance(raw_names, list):
        raise ConfigError("Config field shell.env_passthrough must be a list.")

    normalized: list[str] = []
    for entry in raw_names:
        if not isinstance(entry, str) or not ENV_VAR_NAME_PATTERN.match(entry.strip()):
            raise ConfigError(
                "Config field shell.env_passthrough entries must be environment variable names."
            )
        name = entry.strip()
        if name not in normalized:
            normalized.append(name)
    shell_section["env_passthrough"] = normalized


def _normalize_shell_env_denylist(shell_section: dict[str, Any]) -> None:
    raw_patterns = shell_section.get("env_denylist")
    if raw_patterns is None:
        shell_section["env_denylist"] = list(DEFAULT_SHELL_ENV_DENYLIST)
        return
    if not isinstance(raw_patterns, list):
        LOGGER.warning(
            "Config field shell.env_denylist must be a list of patterns; "
            "falling back to the default denylist %s.",
            ", ".join(DEFAULT_SHELL_ENV_DENYLIST),
        )
        shell_section["env_denylist"] = list(DEFAULT_SHELL_ENV_DENYLIST)
        return

    normalized: list[str] = []
    for entry in raw_patterns:
        if not isinstance(entry, str) or not entry.strip():
            LOGGER.warning(
                "Config field shell.env_denylist entries must be non-empty strings; "
                "falling back to the default denylist %s.",
                ", ".join(DEFAULT_SHELL_ENV_DENYLIST),
            )
            shell_section["env_denylist"] = list(DEFAULT_SHELL_ENV_DENYLIST)
            return
        pattern = entry.strip()
        if pattern not in normalized:
            normalized.append(pattern)
    shell_section["env_denylist"] = normalized


def _normalize_shell_max_output_chars(
    config: dict[str, Any], shell_section: dict[str, Any]
) -> None:
    """Set `shell.max_output_chars`, honouring the deprecated `context` key once.

    `context.max_output_chars` was validated and shipped to the guest but read by
    nothing (backlog `D7`). It is accepted for one release: the value maps onto
    the key that is actually read, with a warning naming it, and is then dropped
    so it cannot go on looking like a live knob.
    """
    legacy_section = config.get("context")
    if isinstance(legacy_section, dict) and "max_output_chars" in legacy_section:
        legacy_value = legacy_section.pop("max_output_chars")
        LOGGER.warning(
            "Config field context.max_output_chars is deprecated and will be removed; "
            "use shell.max_output_chars instead."
        )
        if "max_output_chars" not in shell_section:
            shell_section["max_output_chars"] = legacy_value

    raw_value = shell_section.get("max_output_chars", DEFAULT_SHELL_MAX_OUTPUT_CHARS)
    if isinstance(raw_value, bool):
        raise ConfigError("Config field shell.max_output_chars must be an integer.")
    try:
        max_output_chars = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise ConfigError("Config field shell.max_output_chars must be an integer.") from exc
    if max_output_chars <= 0:
        raise ConfigError("Config field shell.max_output_chars must be greater than zero.")
    shell_section["max_output_chars"] = max_output_chars


def _normalize_shell_session_limits(shell_section: dict[str, Any]) -> None:
    """Set the three background-session limits, or reject an unusable value.

    These bound the `shell_start` / `shell_poll` / `shell_write` / `shell_kill`
    group: how many commands may run in the background at once, how much
    undelivered output each keeps before the oldest bytes are dropped, and how
    long one may live before the watchdog kills it. They are normalized here (and
    forwarded to a Fire guest) rather than defaulted inside the tool, so an
    operator's number is either honoured or reported -- never quietly replaced.
    The buffer has a floor because a ring smaller than one read chunk cannot hold
    a line of output; the session manager refuses to be built below it.
    """
    shell_section["max_sessions"] = _require_positive_int(
        shell_section.get("max_sessions", DEFAULT_SHELL_MAX_SESSIONS),
        "shell.max_sessions",
    )
    buffer_bytes = _require_positive_int(
        shell_section.get("session_buffer_bytes", DEFAULT_SHELL_SESSION_BUFFER_BYTES),
        "shell.session_buffer_bytes",
    )
    if buffer_bytes < MIN_SHELL_SESSION_BUFFER_BYTES:
        raise ConfigError(
            "Config field shell.session_buffer_bytes must be at least "
            f"{MIN_SHELL_SESSION_BUFFER_BYTES} bytes."
        )
    shell_section["session_buffer_bytes"] = buffer_bytes
    shell_section["session_max_seconds"] = _require_positive_int(
        shell_section.get("session_max_seconds", DEFAULT_SHELL_SESSION_MAX_SECONDS),
        "shell.session_max_seconds",
    )


_FILES_KEYS = ("allowed_roots", "max_read_chars", "max_write_bytes", "max_list_entries")


def _validate_files_optional_fields(config: dict[str, Any]) -> None:
    """Normalize the `files` section: the root allowlist and the three caps.

    The whole section is optional, and an absent `allowed_roots` stays absent so
    the runtime applies the defaults for the mode it is in (fixed guest mount
    points in Fire, a workspace under the cwd plus the session outputs directory
    in Yolo). What is present is validated here and *fatal* when wrong: a typo in
    a root must stop startup rather than silently widen or narrow what the agent
    may touch.

    Where `~` and relative roots are accepted is a mode question. In Yolo the
    roots name host directories, so `~`, `~user` and paths relative to the
    process cwd are expanded and resolved **here, on the host**, and the section
    is rewritten with the absolute results — nothing downstream, and no agent
    prompt, ever sees a tilde. In Fire the roots name mount points inside the
    microVM, where neither form means anything and expanding one would leak a host
    directory name into the guest, so both are refused with a message saying so.
    An unknown or missing `mode` is treated as Fire, matching the runtime's own
    fallback: the conservative reading is the safe one.
    """
    section = config.get("files")
    if section is None:
        section = {}
        config["files"] = section
    if not isinstance(section, dict):
        raise ConfigError("Config field files must be a mapping.")

    unknown = sorted(str(key) for key in section if key not in _FILES_KEYS)
    if unknown:
        raise ConfigError(
            f"Unknown config field(s) under files: {', '.join(unknown)}. "
            f"Supported fields: {', '.join(_FILES_KEYS)}."
        )

    if "allowed_roots" in section:
        try:
            roots = parse_allowed_roots(
                section["allowed_roots"],
                expand_host_paths=config.get("mode") == "yolo",
            )
        except FilesConfigError as exc:
            raise ConfigError(str(exc)) from exc
        section["allowed_roots"] = [str(root) for root in roots]

    max_read_chars = _require_positive_int(
        section.get("max_read_chars", DEFAULT_MAX_READ_CHARS), "files.max_read_chars"
    )
    if max_read_chars > MAX_READ_CHARS_CEILING:
        raise ConfigError(
            f"Config field files.max_read_chars must be at most {MAX_READ_CHARS_CEILING}."
        )
    section["max_read_chars"] = max_read_chars
    section["max_write_bytes"] = _require_positive_int(
        section.get("max_write_bytes", DEFAULT_MAX_WRITE_BYTES), "files.max_write_bytes"
    )
    section["max_list_entries"] = _require_positive_int(
        section.get("max_list_entries", DEFAULT_MAX_LIST_ENTRIES), "files.max_list_entries"
    )


def _validate_web_search_optional_fields(config: dict[str, Any]) -> None:
    web_search = config.get("web_search")
    if web_search is None:
        config["web_search"] = {
            "endpoint": "https://api.search.brave.com/res/v1/web/search",
            "format": "brave",
            "max_results": 10,
        }
        web_search = config["web_search"]
    if not isinstance(web_search, dict):
        raise ConfigError("Config field web_search must be a mapping.")

    endpoint = web_search.get("endpoint", "https://api.search.brave.com/res/v1/web/search")
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise ConfigError("Config field web_search.endpoint must be a non-empty string.")
    web_search["endpoint"] = endpoint.strip()

    fmt = web_search.get("format", "brave")
    if not isinstance(fmt, str):
        raise ConfigError("Config field web_search.format must be a string.")
    normalized_format = fmt.strip().lower()
    if normalized_format not in {"brave", "searxng"}:
        raise ConfigError("Config field web_search.format must be either 'brave' or 'searxng'.")
    web_search["format"] = normalized_format

    if "api_key" in web_search:
        api_key = web_search.get("api_key")
        if not isinstance(api_key, str):
            raise ConfigError("Config field web_search.api_key must be a string when provided.")
        if api_key.strip():
            raise ConfigError(
                "web_search.api_key is no longer supported. Move search credentials to "
                "~/.strangeclaw/secrets.yaml under credentials._web_search.token."
            )
        web_search.pop("api_key", None)

    max_results_raw = web_search.get("max_results", 10)
    if isinstance(max_results_raw, bool):
        raise ConfigError("Config field web_search.max_results must be an integer.")
    try:
        max_results = int(max_results_raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError("Config field web_search.max_results must be an integer.") from exc
    if max_results <= 0:
        raise ConfigError("Config field web_search.max_results must be greater than zero.")
    web_search["max_results"] = max_results


def _validate_web_fetch_optional_fields(config: dict[str, Any]) -> None:
    web_fetch = config.get("web_fetch")
    if web_fetch is None:
        config["web_fetch"] = {"max_response_bytes": 524288, "max_output_chars": 20000}
        return
    if not isinstance(web_fetch, dict):
        raise ConfigError("Config field web_fetch must be a mapping.")

    if "max_chars" in web_fetch:
        raise ConfigError(
            "Config field web_fetch.max_chars has been removed. Use "
            "web_fetch.max_response_bytes instead."
        )

    max_response_bytes_raw = web_fetch.get("max_response_bytes", 524288)
    if isinstance(max_response_bytes_raw, bool):
        raise ConfigError("Config field web_fetch.max_response_bytes must be an integer.")
    try:
        max_response_bytes = int(max_response_bytes_raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError("Config field web_fetch.max_response_bytes must be an integer.") from exc
    if max_response_bytes <= 0:
        raise ConfigError("Config field web_fetch.max_response_bytes must be greater than zero.")
    web_fetch["max_response_bytes"] = max_response_bytes

    max_output_chars_raw = web_fetch.get("max_output_chars", 20000)
    if isinstance(max_output_chars_raw, bool):
        raise ConfigError("Config field web_fetch.max_output_chars must be an integer.")
    try:
        max_output_chars = int(max_output_chars_raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError("Config field web_fetch.max_output_chars must be an integer.") from exc
    if max_output_chars <= 0:
        raise ConfigError("Config field web_fetch.max_output_chars must be greater than zero.")
    web_fetch["max_output_chars"] = max_output_chars


def _validate_skills_optional_fields(config: dict[str, Any]) -> None:
    skills = config.get("skills")
    if skills is None:
        config["skills"] = {"directory": "./skills", "max_file_chars": 20000}
        skills = config["skills"]
    if not isinstance(skills, dict):
        raise ConfigError("Config field skills must be a mapping.")

    directory_raw = skills.get("directory", "./skills")
    if not isinstance(directory_raw, str) or not directory_raw.strip():
        raise ConfigError("Config field skills.directory must be a non-empty string.")
    skills["directory"] = directory_raw.strip()

    max_file_chars_raw = skills.get("max_file_chars", 20000)
    if isinstance(max_file_chars_raw, bool):
        raise ConfigError("Config field skills.max_file_chars must be an integer.")
    try:
        max_file_chars = int(max_file_chars_raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError("Config field skills.max_file_chars must be an integer.") from exc
    if max_file_chars <= 0:
        raise ConfigError("Config field skills.max_file_chars must be greater than zero.")
    skills["max_file_chars"] = max_file_chars

    # Validated only when present. The agent applies its own default (6), so an
    # omitted key must stay omitted rather than being materialized here.
    if "max_activated" in skills:
        max_activated_raw = skills["max_activated"]
        if isinstance(max_activated_raw, bool):
            raise ConfigError("Config field skills.max_activated must be an integer.")
        try:
            max_activated = int(max_activated_raw)
        except (TypeError, ValueError) as exc:
            raise ConfigError("Config field skills.max_activated must be an integer.") from exc
        if max_activated <= 0:
            raise ConfigError("Config field skills.max_activated must be greater than zero.")
        skills["max_activated"] = max_activated


def _validate_host_services_optional_fields(config: dict[str, Any]) -> None:
    host_services = config.get("host_services")
    if host_services is None:
        default_llm_max_request_bytes = 2 * 1024 * 1024
        config["host_services"] = {
            "llm_timeout_seconds": 120,
            "llm_max_request_bytes": default_llm_max_request_bytes,
            "max_frame_bytes": derive_max_frame_bytes(default_llm_max_request_bytes),
        }
        return
    if not isinstance(host_services, dict):
        raise ConfigError("Config field host_services must be a mapping.")

    llm_timeout_raw = host_services.get("llm_timeout_seconds", 120)
    if isinstance(llm_timeout_raw, bool):
        raise ConfigError("Config field host_services.llm_timeout_seconds must be an integer.")
    if not isinstance(llm_timeout_raw, int):
        raise ConfigError("Config field host_services.llm_timeout_seconds must be an integer.")
    llm_timeout_seconds = llm_timeout_raw
    if llm_timeout_seconds <= 0:
        raise ConfigError(
            "Config field host_services.llm_timeout_seconds must be greater than zero."
        )
    host_services["llm_timeout_seconds"] = llm_timeout_seconds

    llm_max_request_bytes_raw = host_services.get("llm_max_request_bytes", 2 * 1024 * 1024)
    if isinstance(llm_max_request_bytes_raw, bool):
        raise ConfigError("Config field host_services.llm_max_request_bytes must be an integer.")
    if not isinstance(llm_max_request_bytes_raw, int):
        raise ConfigError("Config field host_services.llm_max_request_bytes must be an integer.")
    llm_max_request_bytes = llm_max_request_bytes_raw
    if llm_max_request_bytes <= 0:
        raise ConfigError(
            "Config field host_services.llm_max_request_bytes must be greater than zero."
        )
    host_services["llm_max_request_bytes"] = llm_max_request_bytes

    max_frame_bytes_raw = host_services.get(
        "max_frame_bytes", derive_max_frame_bytes(llm_max_request_bytes)
    )
    if isinstance(max_frame_bytes_raw, bool):
        raise ConfigError("Config field host_services.max_frame_bytes must be an integer.")
    if not isinstance(max_frame_bytes_raw, int):
        raise ConfigError("Config field host_services.max_frame_bytes must be an integer.")
    max_frame_bytes = max_frame_bytes_raw
    if max_frame_bytes <= 0:
        raise ConfigError("Config field host_services.max_frame_bytes must be greater than zero.")
    if max_frame_bytes <= llm_max_request_bytes:
        # Only reachable when the operator set both keys in conflict: the
        # derived default always clears the request cap. The frame cap bounds
        # the whole JSON envelope, so it has to leave room for the largest
        # legitimate payload the LLM proxy will accept.
        raise ConfigError(
            "Config field host_services.max_frame_bytes must be greater than "
            "host_services.llm_max_request_bytes."
        )
    host_services["max_frame_bytes"] = max_frame_bytes


def _validate_firecracker_optional_fields(config: dict[str, Any]) -> None:
    firecracker_section = config.get("firecracker")
    if not isinstance(firecracker_section, dict):
        raise ConfigError("Config field firecracker must be a mapping.")

    log_export = firecracker_section.get("log_export")
    if log_export is None:
        firecracker_section["log_export"] = {"enabled": False, "max_bytes": 32 * 1024}
        log_export = firecracker_section["log_export"]
    if not isinstance(log_export, dict):
        raise ConfigError("Config field firecracker.log_export must be a mapping.")

    log_export_enabled = log_export.get("enabled", False)
    if not isinstance(log_export_enabled, bool):
        raise ConfigError("Config field firecracker.log_export.enabled must be a boolean.")

    max_bytes_raw = log_export.get("max_bytes", 32 * 1024)
    if isinstance(max_bytes_raw, bool):
        raise ConfigError("Config field firecracker.log_export.max_bytes must be an integer.")
    try:
        max_bytes = int(max_bytes_raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(
            "Config field firecracker.log_export.max_bytes must be an integer."
        ) from exc
    if max_bytes <= 0:
        raise ConfigError(
            "Config field firecracker.log_export.max_bytes must be greater than zero."
        )

    log_export["enabled"] = log_export_enabled
    log_export["max_bytes"] = max_bytes

    lifecycle_status_messages = firecracker_section.get("lifecycle_status_messages", True)
    if not isinstance(lifecycle_status_messages, bool):
        raise ConfigError("Config field firecracker.lifecycle_status_messages must be a boolean.")
    firecracker_section["lifecycle_status_messages"] = lifecycle_status_messages

    timeout_raw = firecracker_section.get("session_idle_timeout_seconds", 1800)
    if isinstance(timeout_raw, bool):
        raise ConfigError(
            "Config field firecracker.session_idle_timeout_seconds must be an integer."
        )
    try:
        timeout = int(timeout_raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(
            "Config field firecracker.session_idle_timeout_seconds must be an integer."
        ) from exc
    if timeout < 0:
        raise ConfigError(
            "Config field firecracker.session_idle_timeout_seconds "
            "must be greater than or equal to zero."
        )
    firecracker_section["session_idle_timeout_seconds"] = timeout


def _validate_session_journal_optional_fields(config: dict[str, Any]) -> None:
    journal_section = config.get("session_journal")
    if journal_section is None:
        config["session_journal"] = {"enabled": False, "max_bytes": 1 * 1024 * 1024}
        return
    if not isinstance(journal_section, dict):
        raise ConfigError("Config field session_journal must be a mapping.")

    enabled = journal_section.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("Config field session_journal.enabled must be a boolean.")

    max_bytes_raw = journal_section.get("max_bytes", 1 * 1024 * 1024)
    if isinstance(max_bytes_raw, bool):
        raise ConfigError("Config field session_journal.max_bytes must be an integer.")
    try:
        max_bytes = int(max_bytes_raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError("Config field session_journal.max_bytes must be an integer.") from exc
    if max_bytes <= 0:
        raise ConfigError("Config field session_journal.max_bytes must be greater than zero.")

    journal_section["enabled"] = enabled
    journal_section["max_bytes"] = max_bytes


def _validate_runtime_optional_fields(config: dict[str, Any]) -> None:
    runtime_section = config.get("runtime")
    if runtime_section is None:
        config["runtime"] = {"timezone": default_host_timezone()}
        return
    if not isinstance(runtime_section, dict):
        raise ConfigError("Config field runtime must be a mapping.")

    raw_timezone = runtime_section.get("timezone")
    if raw_timezone is None:
        runtime_section["timezone"] = default_host_timezone()
        return
    if not isinstance(raw_timezone, str) or not raw_timezone.strip():
        raise ConfigError(
            "Config field runtime.timezone must be a non-empty IANA time zone name, "
            "for example 'Europe/Vienna'."
        )
    timezone_name = raw_timezone.strip()
    if not is_valid_timezone(timezone_name):
        raise ConfigError(
            f"Config field runtime.timezone is not a known IANA time zone name: {timezone_name!r}."
        )
    runtime_section["timezone"] = timezone_name


def is_valid_timezone(name: str) -> bool:
    """Return whether ``name`` names a time zone this host's tz database knows.

    ``UTC`` is always accepted: a host whose tz database is missing entirely
    would otherwise reject the very default this module falls back to.
    """
    if name == DEFAULT_TIMEZONE:
        return True
    try:
        zoneinfo.ZoneInfo(name)
    except (ValueError, KeyError, OSError):
        # ZoneInfoNotFoundError subclasses KeyError; a malformed key (absolute
        # path, traversal) raises ValueError; an unreadable tz database, OSError.
        return False
    return True


def default_host_timezone() -> str:
    """Resolve the host's local IANA zone name, falling back to ``UTC``.

    Stdlib only, and deliberately name-based: a ``TZ`` naming a zone the tz
    database knows wins, then the zone name embedded in the ``/etc/localtime``
    symlink target. Anything else (a POSIX ``TZ`` string, a copied rather than
    symlinked ``/etc/localtime``, no tz database) resolves to ``UTC``.
    """
    tz_env = os.getenv("TZ")
    if isinstance(tz_env, str):
        # A leading ':' is the POSIX "implementation-defined" prefix and is
        # not part of the zone name.
        candidate = tz_env.strip().lstrip(":").strip()
        if candidate and is_valid_timezone(candidate):
            return candidate

    try:
        if _LOCALTIME_PATH.is_symlink():
            target = PurePosixPath(os.readlink(_LOCALTIME_PATH)).parts
            if "zoneinfo" in target:
                index = len(target) - 1 - target[::-1].index("zoneinfo")
                candidate = "/".join(target[index + 1 :])
                if candidate and is_valid_timezone(candidate):
                    return candidate
    except OSError:
        pass

    return DEFAULT_TIMEZONE
