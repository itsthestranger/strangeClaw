"""Tests for config loading and validation."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest
import yaml

import config as config_module
from agent.agent import _read_host_service_max_frame_bytes
from agent.files import (
    DEFAULT_MAX_LIST_ENTRIES,
    DEFAULT_MAX_READ_CHARS,
    DEFAULT_MAX_WRITE_BYTES,
    MAX_READ_CHARS_CEILING,
)
from agent.tools import DEFAULT_SHELL_ENV_DENYLIST
from config import ConfigError, default_host_timezone, load_config
from sandbox.fire import _max_frame_bytes, _sanitize_agent_config_for_mmds


def _base_config(api_key: str = "${ANTHROPIC_API_KEY}") -> dict[str, Any]:
    return {
        "mode": "yolo",
        "adapters": {"enabled": ["cli"]},
        "approval_mode": "review",
        "llm": {
            "model": "anthropic/claude-sonnet-4-20250514",
            "api_key": api_key,
            "max_tokens": 4096,
            "temperature": 0.2,
        },
        "context": {
            "token_budget": 4000,
            "summary_threshold": 10,
        },
        "loop": {"max_iterations": 50},
        "skills": {"directory": "./skills"},
        "firecracker": {
            "binary": "/usr/local/bin/firecracker",
            "kernel": "./firecracker/kernel/vmlinux",
            "rootfs": "./firecracker/rootfs/agent.ext4",
            "vcpu": 1,
            "mem_mb": 512,
            "host_iface": None,
            "boot_timeout": 30,
            "tap_subnet_base": "172.16.0.0",
        },
        "telegram": {"token": ""},
    }


def _write_config(path: Path, config: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        yaml.safe_dump(config, handle)


def test_load_config_uses_user_path_when_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SC_TEST_KEY", "test-user-key")
    user_config = tmp_path / ".strangeclaw" / "config.yaml"
    _write_config(user_config, _base_config(api_key="${SC_TEST_KEY}"))

    loaded = load_config()

    assert loaded["llm"]["api_key"] == "test-user-key"


def test_load_config_falls_back_to_example_when_user_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fallback-key")

    loaded = load_config()

    assert isinstance(loaded["llm"]["api_key"], str)
    assert loaded["llm"]["api_key"] != ""
    assert isinstance(loaded["mode"], str)


def test_load_config_reports_missing_required_fields(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    del config["llm"]["model"]
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"llm\.model"):
        load_config(config_path)


def test_load_config_reports_missing_environment_variable(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, _base_config(api_key="${THIS_KEY_DOES_NOT_EXIST}"))

    with pytest.raises(ConfigError, match="THIS_KEY_DOES_NOT_EXIST"):
        load_config(config_path)


def test_load_config_normalizes_shell_env_passthrough(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config = _base_config(api_key="plain-key")
    config["shell"] = {"env_passthrough": [" SC_TOKEN ", "SC_TOKEN", "GIT_SSH_COMMAND"]}
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["shell"]["env_passthrough"] == ["SC_TOKEN", "GIT_SSH_COMMAND"]


def test_load_config_rejects_non_list_shell_env_passthrough(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config = _base_config(api_key="plain-key")
    config["shell"] = {"env_passthrough": "SC_TOKEN"}
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match="shell.env_passthrough must be a list"):
        load_config(config_path)


def test_load_config_rejects_invalid_shell_env_passthrough_entry(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config = _base_config(api_key="plain-key")
    config["shell"] = {"env_passthrough": ["SC_TOKEN=value"]}
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match="environment variable names"):
        load_config(config_path)


def test_load_config_rejects_non_mapping_shell_section(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config = _base_config(api_key="plain-key")
    config["shell"] = ["SC_TOKEN"]
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match="Config field shell must be a mapping"):
        load_config(config_path)


def test_load_config_maps_deprecated_context_max_output_chars(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The dead `context.max_output_chars` knob (backlog D7) now warns and maps."""
    config_path = tmp_path / "config.yaml"
    config = _base_config(api_key="plain-key")
    config["context"]["max_output_chars"] = 20
    _write_config(config_path, config)

    with caplog.at_level(logging.WARNING, logger="config"):
        loaded = load_config(config_path)

    assert loaded["shell"]["max_output_chars"] == 20
    assert "max_output_chars" not in loaded["context"]
    assert any(
        "context.max_output_chars is deprecated" in record.message
        and "shell.max_output_chars" in record.message
        for record in caplog.records
    )


def test_load_config_prefers_shell_max_output_chars_over_deprecated_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config_path = tmp_path / "config.yaml"
    config = _base_config(api_key="plain-key")
    config["context"]["max_output_chars"] = 20
    config["shell"] = {"max_output_chars": 500}
    _write_config(config_path, config)

    with caplog.at_level(logging.WARNING, logger="config"):
        loaded = load_config(config_path)

    assert loaded["shell"]["max_output_chars"] == 500


def test_load_config_rejects_non_positive_shell_max_output_chars(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config = _base_config(api_key="plain-key")
    config["shell"] = {"max_output_chars": 0}
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match="shell.max_output_chars must be greater than zero"):
        load_config(config_path)


def test_load_config_defaults_the_shell_session_limits(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config = _base_config(api_key="plain-key")
    config["shell"] = {"max_output_chars": 8000}
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["shell"]["max_sessions"] == 3
    assert loaded["shell"]["session_buffer_bytes"] == 256 * 1024
    assert loaded["shell"]["session_max_seconds"] == 900


def test_load_config_keeps_operator_shell_session_limits(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config = _base_config(api_key="plain-key")
    config["shell"] = {
        "max_sessions": 1,
        "session_buffer_bytes": 4096,
        "session_max_seconds": 60,
    }
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["shell"]["max_sessions"] == 1
    assert loaded["shell"]["session_buffer_bytes"] == 4096
    assert loaded["shell"]["session_max_seconds"] == 60


@pytest.mark.parametrize(
    ("key", "value", "match"),
    [
        ("max_sessions", 0, "shell.max_sessions must be greater than zero"),
        ("max_sessions", "three", "shell.max_sessions must be an integer"),
        ("session_buffer_bytes", 512, "shell.session_buffer_bytes must be at least 1024"),
        ("session_buffer_bytes", -1, "shell.session_buffer_bytes must be greater than zero"),
        ("session_max_seconds", 0, "shell.session_max_seconds must be greater than zero"),
        ("session_max_seconds", True, "shell.session_max_seconds must be an integer"),
    ],
)
def test_load_config_rejects_bad_shell_session_limits(
    tmp_path: Path, key: str, value: object, match: str
) -> None:
    config_path = tmp_path / "config.yaml"
    config = _base_config(api_key="plain-key")
    config["shell"] = {key: value}
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=match):
        load_config(config_path)


def test_load_config_accepts_the_shell_sessions_toggle(tmp_path: Path) -> None:
    """One toggle for four tools, and it is the only key that grants them."""
    config_path = tmp_path / "config.yaml"
    config = _base_config(api_key="plain-key")
    config["tools"] = {"shell": True, "shell_sessions": True}
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["tools"]["shell_sessions"] is True


def test_load_config_warns_and_drops_per_session_tool_toggles(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`tools.shell_start` is not config surface: it is an unknown tool name."""
    config_path = tmp_path / "config.yaml"
    config = _base_config(api_key="plain-key")
    config["tools"] = {"shell_start": True, "shell_poll": True}
    _write_config(config_path, config)

    with caplog.at_level(logging.WARNING, logger="config"):
        loaded = load_config(config_path)

    assert "shell_start" not in loaded["tools"]
    assert "shell_poll" not in loaded["tools"]
    assert loaded["tools"]["shell_sessions"] is False
    assert "Unknown tool name in config.tools" in caplog.text


def test_load_config_normalizes_shell_env_denylist(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config = _base_config(api_key="plain-key")
    config["shell"] = {"env_denylist": [" *CREDENTIAL* ", "*CREDENTIAL*"]}
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["shell"]["env_denylist"] == ["*CREDENTIAL*"]


def test_load_config_falls_back_to_default_env_denylist_on_bad_entry(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A malformed denylist falls back to the default, never to an empty list."""
    config_path = tmp_path / "config.yaml"
    config = _base_config(api_key="plain-key")
    config["shell"] = {"env_denylist": ["*KEY*", 7]}
    _write_config(config_path, config)

    with caplog.at_level(logging.WARNING, logger="config"):
        loaded = load_config(config_path)

    assert loaded["shell"]["env_denylist"] == list(DEFAULT_SHELL_ENV_DENYLIST)
    assert any("env_denylist" in record.message for record in caplog.records)


def test_load_config_reports_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Config file not found"):
        load_config(tmp_path / "does-not-exist.yaml")


def test_load_config_sets_optional_defaults(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, _base_config(api_key="plain-key"))

    loaded = load_config(config_path)

    assert loaded["llm"]["api_base"] is None
    assert loaded["tools"] == {
        "shell": True,
        "web_search": True,
        "web_fetch": True,
        "http_request": True,
        "file_read": True,
        "list_dir": True,
        "file_write": True,
        "file_edit": True,
        "shell_sessions": False,
        "spawn_subagent": False,
    }
    assert loaded["subagents"] == {
        "enabled": False,
        "max_children_per_task": 3,
        "max_iterations": 20,
        "timeout_seconds": 600,
        "max_context_chars": 20000,
        "max_result_chars": 20000,
        "max_files_bytes": 10 * 1024 * 1024,
        "journal_events": "summary",
    }
    assert loaded["web_search"] == {
        "endpoint": "https://api.search.brave.com/res/v1/web/search",
        "format": "brave",
        "max_results": 10,
    }
    assert loaded["shell"] == {
        "env_passthrough": [],
        "env_denylist": ["*KEY*", "*TOKEN*", "*SECRET*", "*PASSWORD*", "AWS_*", "GOOGLE_*"],
        "max_output_chars": 8000,
        "max_sessions": 3,
        "session_buffer_bytes": 262144,
        "session_max_seconds": 900,
    }
    assert loaded["web_fetch"] == {"max_response_bytes": 524288, "max_output_chars": 20000}
    assert loaded["skills"] == {"directory": "./skills", "max_file_chars": 20000}
    assert loaded["host_services"] == {
        "llm_timeout_seconds": 120,
        "llm_max_request_bytes": 2 * 1024 * 1024,
        "max_frame_bytes": 4 * 1024 * 1024,
    }
    assert loaded["firecracker"]["log_export"] == {"enabled": False, "max_bytes": 32 * 1024}
    assert loaded["firecracker"]["lifecycle_status_messages"] is True
    assert loaded["firecracker"]["session_idle_timeout_seconds"] == 1800
    assert loaded["coordinator"] == {"max_active_sessions": 8}
    assert loaded["session_journal"] == {"enabled": False, "max_bytes": 1 * 1024 * 1024}


def test_load_config_coordinator_override_max_active_sessions(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["coordinator"] = {"max_active_sessions": 3}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["coordinator"] == {"max_active_sessions": 3}


def test_load_config_rejects_invalid_coordinator_max_active_sessions(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["coordinator"] = {"max_active_sessions": 0}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"coordinator\.max_active_sessions"):
        load_config(config_path)


def test_load_config_defaults_skills_section_when_missing(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    del config["skills"]
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["skills"] == {"directory": "./skills", "max_file_chars": 20000}


def test_load_config_defaults_skills_directory_when_missing(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["skills"] = {"max_file_chars": 12345}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["skills"] == {"directory": "./skills", "max_file_chars": 12345}


def test_load_config_rejects_invalid_skills_directory(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["skills"]["directory"] = "   "
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"skills\.directory"):
        load_config(config_path)


def test_load_config_rejects_invalid_llm_api_base_type(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["llm"]["api_base"] = 123
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"llm\.api_base"):
        load_config(config_path)


@pytest.mark.parametrize(
    "host_services",
    [
        {"llm_timeout_seconds": 0, "llm_max_request_bytes": 1024},
        {"llm_timeout_seconds": 30, "llm_max_request_bytes": 0},
        {"llm_timeout_seconds": True, "llm_max_request_bytes": 1024},
        {"llm_timeout_seconds": 30, "llm_max_request_bytes": False},
        {"llm_timeout_seconds": "30", "llm_max_request_bytes": 1024},
        {"llm_timeout_seconds": 30.5, "llm_max_request_bytes": 1024},
        {"llm_timeout_seconds": 30, "llm_max_request_bytes": "1024"},
        {"llm_timeout_seconds": 30, "llm_max_request_bytes": 1024.5},
        {"llm_timeout_seconds": 30, "llm_max_request_bytes": 1024, "max_frame_bytes": 0},
        {"llm_timeout_seconds": 30, "llm_max_request_bytes": 1024, "max_frame_bytes": True},
        {"llm_timeout_seconds": 30, "llm_max_request_bytes": 1024, "max_frame_bytes": "4096"},
        {"llm_timeout_seconds": 30, "llm_max_request_bytes": 1024, "max_frame_bytes": 4096.5},
        # max_frame_bytes must leave room for the largest legitimate LLM payload.
        {"llm_timeout_seconds": 30, "llm_max_request_bytes": 4096, "max_frame_bytes": 4096},
        {"llm_timeout_seconds": 30, "llm_max_request_bytes": 4096, "max_frame_bytes": 2048},
    ],
)
def test_load_config_rejects_invalid_host_services(
    tmp_path: Path,
    host_services: dict[str, Any],
) -> None:
    config = _base_config(api_key="plain-key")
    config["host_services"] = host_services
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"host_services"):
        load_config(config_path)


def test_load_config_derives_max_frame_bytes_from_raised_request_cap(tmp_path: Path) -> None:
    """A config predating max_frame_bytes that raised the request cap must still load."""
    config = _base_config(api_key="plain-key")
    config["host_services"] = {
        "llm_timeout_seconds": 120,
        "llm_max_request_bytes": 8 * 1024 * 1024,
    }
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["host_services"]["max_frame_bytes"] == 16 * 1024 * 1024
    assert loaded["host_services"]["max_frame_bytes"] > 8 * 1024 * 1024


@pytest.mark.parametrize(
    ("llm_max_request_bytes", "expected_max_frame_bytes"),
    [
        (1024, 4 * 1024 * 1024),
        (2 * 1024 * 1024, 4 * 1024 * 1024),
        (4 * 1024 * 1024, 8 * 1024 * 1024),
        (8 * 1024 * 1024, 16 * 1024 * 1024),
    ],
)
def test_load_config_derived_max_frame_bytes_always_clears_request_cap(
    tmp_path: Path,
    llm_max_request_bytes: int,
    expected_max_frame_bytes: int,
) -> None:
    config = _base_config(api_key="plain-key")
    config["host_services"] = {
        "llm_timeout_seconds": 120,
        "llm_max_request_bytes": llm_max_request_bytes,
    }
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["host_services"]["max_frame_bytes"] == expected_max_frame_bytes
    assert loaded["host_services"]["max_frame_bytes"] > llm_max_request_bytes


def test_derived_max_frame_bytes_is_what_host_and_guest_enforce(tmp_path: Path) -> None:
    """The derived cap, not the bare constant, reaches both transport readers."""
    config = _base_config(api_key="plain-key")
    config["host_services"] = {
        "llm_timeout_seconds": 120,
        "llm_max_request_bytes": 8 * 1024 * 1024,
    }
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    host_cap = _max_frame_bytes(loaded)
    guest_cap = _read_host_service_max_frame_bytes(_sanitize_agent_config_for_mmds(loaded))

    assert host_cap == 16 * 1024 * 1024
    assert guest_cap == host_cap


def test_load_config_rejects_explicitly_conflicting_frame_cap(tmp_path: Path) -> None:
    """An operator who sets both keys in conflict still gets a hard failure."""
    config = _base_config(api_key="plain-key")
    config["host_services"] = {
        "llm_timeout_seconds": 120,
        "llm_max_request_bytes": 8 * 1024 * 1024,
        "max_frame_bytes": 4 * 1024 * 1024,
    }
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"max_frame_bytes must be greater than"):
        load_config(config_path)


def test_load_config_rejects_invalid_fire_log_export_fields(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["firecracker"]["log_export"] = {"enabled": "yes", "max_bytes": "huge"}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"log_export\.enabled"):
        load_config(config_path)

    config["firecracker"]["log_export"] = {"enabled": True, "max_bytes": 0}
    _write_config(config_path, config)
    with pytest.raises(ConfigError, match=r"log_export\.max_bytes"):
        load_config(config_path)


def test_load_config_rejects_invalid_fire_lifecycle_status_messages(
    tmp_path: Path,
) -> None:
    config = _base_config(api_key="plain-key")
    config["firecracker"]["lifecycle_status_messages"] = "yes"
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"lifecycle_status_messages"):
        load_config(config_path)


def test_load_config_rejects_invalid_fire_session_idle_timeout_seconds(
    tmp_path: Path,
) -> None:
    config = _base_config(api_key="plain-key")
    config["firecracker"]["session_idle_timeout_seconds"] = -1
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"session_idle_timeout_seconds"):
        load_config(config_path)


def test_load_config_warns_on_unknown_tool_names(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = _base_config(api_key="plain-key")
    config["tools"] = {"shell": True, "not_a_real_tool": False}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with caplog.at_level("WARNING"):
        loaded = load_config(config_path)

    assert loaded["tools"]["shell"] is True
    assert "not_a_real_tool" not in loaded["tools"]
    assert "Unknown tool name in config.tools" in caplog.text


def test_load_config_rejects_invalid_web_search_format(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["web_search"] = {"endpoint": "http://localhost:8080/search", "format": "duck"}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"web_search\.format"):
        load_config(config_path)


def test_load_config_allows_brave_without_web_search_api_key(
    tmp_path: Path,
) -> None:
    config = _base_config(api_key="plain-key")
    config["web_search"] = {
        "endpoint": "https://api.search.brave.com/res/v1/web/search",
        "format": "brave",
    }
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["web_search"]["format"] == "brave"
    assert "api_key" not in loaded["web_search"]


def test_load_config_rejects_legacy_web_search_api_key(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["web_search"] = {
        "endpoint": "https://api.search.brave.com/res/v1/web/search",
        "format": "brave",
        "api_key": "secret-key",
    }
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(
        ConfigError,
        match=(
            r"web_search\.api_key is no longer supported\. Move search credentials to "
            r"~/.strangeclaw/secrets\.yaml under credentials\._web_search\.token\."
        ),
    ):
        load_config(config_path)


def test_load_config_accepts_empty_legacy_web_search_api_key_and_strips_it(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["web_search"] = {
        "endpoint": "https://api.search.brave.com/res/v1/web/search",
        "format": "brave",
        "api_key": "",
    }
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["web_search"] == {
        "endpoint": "https://api.search.brave.com/res/v1/web/search",
        "format": "brave",
        "max_results": 10,
    }


def test_load_config_rejects_legacy_web_fetch_max_chars(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["web_fetch"] = {"max_chars": 20000}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(
        ConfigError,
        match=r"web_fetch\.max_chars has been removed.*max_response_bytes",
    ):
        load_config(config_path)


def test_load_config_rejects_invalid_web_fetch_max_response_bytes(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["web_fetch"] = {"max_response_bytes": 0}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"web_fetch\.max_response_bytes"):
        load_config(config_path)


def test_load_config_defaults_web_fetch_max_output_chars(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["web_fetch"] = {"max_response_bytes": 1024}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["web_fetch"] == {"max_response_bytes": 1024, "max_output_chars": 20000}


def test_load_config_accepts_web_fetch_max_output_chars(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["web_fetch"] = {"max_output_chars": 5000}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["web_fetch"]["max_output_chars"] == 5000


@pytest.mark.parametrize("value", [0, -1, True, "many"])
def test_load_config_rejects_invalid_web_fetch_max_output_chars(
    tmp_path: Path, value: object
) -> None:
    config = _base_config(api_key="plain-key")
    config["web_fetch"] = {"max_output_chars": value}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"web_fetch\.max_output_chars"):
        load_config(config_path)


def test_load_config_rejects_legacy_integrations_field(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["integrations"] = {}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"integrations is no longer supported"):
        load_config(config_path)


def test_load_config_rejects_invalid_skills_max_file_chars(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["skills"]["max_file_chars"] = 0
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"skills\.max_file_chars"):
        load_config(config_path)


def test_fire_sanitized_skills_match_loaded_config_defaults(tmp_path: Path) -> None:
    from sandbox.fire import _sanitize_agent_config_for_mmds

    config = _base_config(api_key="plain-key")
    del config["skills"]
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)
    fire_payload = _sanitize_agent_config_for_mmds(loaded)

    assert fire_payload["skills"] == loaded["skills"]
    assert fire_payload["web_search"] == loaded["web_search"]
    assert fire_payload["web_search"]["max_results"] == 10
    assert "api_key" not in fire_payload["web_search"]
    assert "llm" not in fire_payload
    assert "integrations" not in fire_payload


def test_load_config_rejects_invalid_session_journal_fields(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["session_journal"] = {"enabled": "yes", "max_bytes": "huge"}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"session_journal\.enabled"):
        load_config(config_path)

    config["session_journal"] = {"enabled": True, "max_bytes": 0}
    _write_config(config_path, config)
    with pytest.raises(ConfigError, match=r"session_journal\.max_bytes"):
        load_config(config_path)


def test_load_config_subagents_overrides(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["tools"] = {"shell": True, "spawn_subagent": True}
    config["subagents"] = {
        "enabled": True,
        "max_children_per_task": 1,
        "max_iterations": 5,
        "timeout_seconds": 30,
        "max_context_chars": 1000,
        "max_result_chars": 2000,
        "max_files_bytes": 4096,
        "journal_events": "FULL",
    }
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["tools"]["spawn_subagent"] is True
    assert loaded["subagents"] == {
        "enabled": True,
        "max_children_per_task": 1,
        "max_iterations": 5,
        "timeout_seconds": 30,
        "max_context_chars": 1000,
        "max_result_chars": 2000,
        "max_files_bytes": 4096,
        "journal_events": "full",
    }


def test_load_config_spawn_subagent_defaults_false_when_tools_present(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["tools"] = {"shell": True}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["tools"]["spawn_subagent"] is False


@pytest.mark.parametrize(
    ("field", "value", "pattern"),
    [
        ("enabled", "yes", r"subagents\.enabled"),
        ("max_children_per_task", 0, r"subagents\.max_children_per_task"),
        ("max_iterations", True, r"subagents\.max_iterations"),
        ("timeout_seconds", -1, r"subagents\.timeout_seconds"),
        ("max_files_bytes", "huge", r"subagents\.max_files_bytes"),
        ("journal_events", "verbose", r"subagents\.journal_events"),
    ],
)
def test_load_config_rejects_invalid_subagents_fields(
    tmp_path: Path,
    field: str,
    value: Any,
    pattern: str,
) -> None:
    config = _base_config(api_key="plain-key")
    config["subagents"] = {field: value}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=pattern):
        load_config(config_path)


def test_fire_mmds_payload_includes_subagent_settings_and_no_secrets(tmp_path: Path) -> None:
    from sandbox.fire import _sanitize_agent_config_for_mmds

    config = _base_config(api_key="super-secret-llm-key")
    config["tools"] = {"shell": True, "spawn_subagent": True}
    config["subagents"] = {"enabled": True, "max_iterations": 7}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)
    fire_payload = _sanitize_agent_config_for_mmds(loaded)

    assert fire_payload["tools"]["spawn_subagent"] is True
    assert fire_payload["subagents"] == {
        "enabled": True,
        "max_children_per_task": 3,
        "max_iterations": 7,
        "timeout_seconds": 600,
        "max_context_chars": 20000,
        "max_result_chars": 20000,
        "max_files_bytes": 10 * 1024 * 1024,
        "journal_events": "summary",
    }
    # No credential or LLM provider material is delivered to the guest.
    assert "llm" not in fire_payload
    assert "super-secret-llm-key" not in json.dumps(fire_payload)


def test_load_config_defaults_runtime_timezone_to_the_host_zone(tmp_path: Path) -> None:
    """Absent `runtime`, the section is materialised from the host's own zone."""
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, _base_config(api_key="plain-key"))

    loaded = load_config(config_path)

    # ./test.sh pins TZ=UTC, so this is the developer-machine-independent value.
    assert loaded["runtime"] == {"timezone": "UTC"}


def test_load_config_defaults_timezone_when_runtime_present_without_it(
    tmp_path: Path,
) -> None:
    config = _base_config(api_key="plain-key")
    config["runtime"] = {}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    assert load_config(config_path)["runtime"]["timezone"] == "UTC"


def test_load_config_accepts_and_strips_a_valid_timezone(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["runtime"] = {"timezone": "  Europe/Vienna  "}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    assert load_config(config_path)["runtime"]["timezone"] == "Europe/Vienna"


@pytest.mark.parametrize(
    "timezone_value",
    ["Not/AZone", "Europe/Viena", "PST", "../../etc/passwd", "/etc/localtime", ""],
)
def test_load_config_rejects_an_unknown_timezone(tmp_path: Path, timezone_value: str) -> None:
    config = _base_config(api_key="plain-key")
    config["runtime"] = {"timezone": timezone_value}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError) as excinfo:
        load_config(config_path)

    assert "runtime.timezone" in str(excinfo.value)


@pytest.mark.parametrize("timezone_value", [42, True, ["Europe/Vienna"], {"name": "UTC"}])
def test_load_config_rejects_a_non_string_timezone(tmp_path: Path, timezone_value: Any) -> None:
    config = _base_config(api_key="plain-key")
    config["runtime"] = {"timezone": timezone_value}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match="runtime.timezone"):
        load_config(config_path)


def test_load_config_rejects_non_mapping_runtime_section(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["runtime"] = "Europe/Vienna"
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match="runtime must be a mapping"):
        load_config(config_path)


def test_default_host_timezone_prefers_a_valid_tz_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TZ", "Asia/Tokyo")

    assert default_host_timezone() == "Asia/Tokyo"


def test_default_host_timezone_ignores_a_posix_tz_string(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`TZ=CET-1CEST,M3.5.0,M10.5.0/3` names no IANA zone; fall through, not crash."""
    monkeypatch.setenv("TZ", "CET-1CEST,M3.5.0,M10.5.0/3")
    monkeypatch.setattr(config_module, "_LOCALTIME_PATH", tmp_path / "missing")

    assert default_host_timezone() == "UTC"


def test_default_host_timezone_reads_the_localtime_symlink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("TZ", raising=False)
    link = tmp_path / "localtime"
    link.symlink_to("../usr/share/zoneinfo/Europe/Vienna")
    monkeypatch.setattr(config_module, "_LOCALTIME_PATH", link)

    assert default_host_timezone() == "Europe/Vienna"


def test_default_host_timezone_falls_back_to_utc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("TZ", raising=False)
    link = tmp_path / "localtime"
    link.symlink_to("/somewhere/else/Europe/Vienna")
    monkeypatch.setattr(config_module, "_LOCALTIME_PATH", link)

    assert default_host_timezone() == "UTC"


def test_load_config_accepts_and_normalizes_skills_max_activated(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["skills"]["max_activated"] = "3"
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["skills"]["max_activated"] == 3


def test_load_config_leaves_skills_max_activated_absent_when_unset(tmp_path: Path) -> None:
    """The agent owns the default (6), so an omitted key must stay omitted."""
    config = _base_config(api_key="plain-key")
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert "max_activated" not in loaded["skills"]


@pytest.mark.parametrize("value", [0, -1, "many", True, None])
def test_load_config_rejects_invalid_skills_max_activated(tmp_path: Path, value: Any) -> None:
    config = _base_config(api_key="plain-key")
    config["skills"]["max_activated"] = value
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"skills\.max_activated"):
        load_config(config_path)


def test_fire_sanitizer_forwards_skills_max_activated_to_the_guest(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["skills"]["max_activated"] = 4
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert _sanitize_agent_config_for_mmds(loaded)["skills"]["max_activated"] == 4


# --- files -----------------------------------------------------------------


def test_load_config_fills_files_defaults_without_inventing_roots(tmp_path: Path) -> None:
    """An absent `files` section becomes the caps; `allowed_roots` stays absent.

    The roots default per mode inside the runtime (fixed mount points in Fire, a
    workspace plus the session outputs directory in Yolo), and only the runtime
    knows the session's outputs directory — so materializing a root list here
    would freeze the wrong answer.
    """
    config = _base_config(api_key="plain-key")
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["files"] == {
        "max_read_chars": DEFAULT_MAX_READ_CHARS,
        "max_write_bytes": DEFAULT_MAX_WRITE_BYTES,
        "max_list_entries": DEFAULT_MAX_LIST_ENTRIES,
    }


def test_load_config_accepts_a_full_files_section(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["mode"] = "fire"
    config["files"] = {
        "allowed_roots": ["/workspace", "/output/"],
        "max_read_chars": 1000,
        "max_write_bytes": 2048,
        "max_list_entries": 25,
    }
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["files"] == {
        "allowed_roots": ["/workspace", "/output"],
        "max_read_chars": 1000,
        "max_write_bytes": 2048,
        "max_list_entries": 25,
    }


def test_load_config_rejects_non_mapping_files_section(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["files"] = ["/workspace"]
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match="Config field files must be a mapping"):
        load_config(config_path)


def test_load_config_rejects_an_unknown_files_key(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["files"] = {"allowed_root": ["/workspace"]}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=r"Unknown config field\(s\) under files: allowed_root"):
        load_config(config_path)


def test_load_config_rejects_more_than_sixteen_roots(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["mode"] = "fire"
    config["files"] = {"allowed_roots": [f"/r{index}" for index in range(17)]}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match="at most 16 roots"):
        load_config(config_path)


@pytest.mark.parametrize("root", ["~", "~/work", "~other/work"])
def test_load_config_refuses_a_tilde_root_in_fire_mode(tmp_path: Path, root: str) -> None:
    """Fire roots are guest paths, so a host-only spelling must not reach MMDS."""
    config = _base_config(api_key="plain-key")
    config["mode"] = "fire"
    config["files"] = {"allowed_roots": [root]}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match="must not start with '~' in Fire mode"):
        load_config(config_path)


def test_load_config_refuses_a_relative_root_in_fire_mode(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["mode"] = "fire"
    config["files"] = {"allowed_roots": ["./work"]}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match="must be absolute POSIX paths"):
        load_config(config_path)


def test_load_config_refuses_a_traversal_root_in_either_mode(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["files"] = {"allowed_roots": ["/srv/../etc"]}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match="must not contain '\\.\\.'"):
        load_config(config_path)


def test_load_config_expands_tilde_and_relative_roots_in_yolo_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Yolo roots name host directories, so the host resolves both spellings."""
    home = tmp_path / "home"
    (home / "notes").mkdir(parents=True)
    cwd = tmp_path / "cwd"
    (cwd / "work").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(cwd)

    config = _base_config(api_key="plain-key")
    config["mode"] = "yolo"
    config["files"] = {"allowed_roots": ["~/notes", "./work"]}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    loaded = load_config(config_path)

    assert loaded["files"]["allowed_roots"] == [
        str((home / "notes").resolve()),
        str((cwd / "work").resolve()),
    ]
    assert all(root.startswith("/") for root in loaded["files"]["allowed_roots"])
    assert not any("~" in root for root in loaded["files"]["allowed_roots"])


def test_load_config_refuses_a_bare_tilde_root_that_is_the_filesystem_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`~` expanding to `/` is refused; a root allowlist of everything is not one."""
    monkeypatch.setenv("HOME", "/")
    config = _base_config(api_key="plain-key")
    config["mode"] = "yolo"
    config["files"] = {"allowed_roots": ["~"]}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match="resolves to the filesystem root"):
        load_config(config_path)


@pytest.mark.parametrize("key", ["max_read_chars", "max_write_bytes", "max_list_entries"])
@pytest.mark.parametrize("value", [0, -1, True, "many", None])
def test_load_config_rejects_invalid_files_caps(tmp_path: Path, key: str, value: Any) -> None:
    config = _base_config(api_key="plain-key")
    config["files"] = {key: value}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(ConfigError, match=rf"files\.{key}"):
        load_config(config_path)


def test_load_config_rejects_a_read_budget_above_the_ceiling(tmp_path: Path) -> None:
    config = _base_config(api_key="plain-key")
    config["files"] = {"max_read_chars": MAX_READ_CHARS_CEILING + 1}
    config_path = tmp_path / "config.yaml"
    _write_config(config_path, config)

    with pytest.raises(
        ConfigError, match=f"files.max_read_chars must be at most {MAX_READ_CHARS_CEILING}"
    ):
        load_config(config_path)
