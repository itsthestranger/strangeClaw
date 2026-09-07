"""Unit tests for built-in tools module."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent.broker_client import HostServiceError
from agent.llm_types import ToolCall
from agent.tools import SHELL_ENV_ALLOWLIST, Tools
from tests.fakes import FakeBrokerClient


def _recording_broker(result: dict[str, Any]) -> FakeBrokerClient:
    """Broker fake answering every ``broker`` call with ``result``."""
    return FakeBrokerClient({"broker": result})


def _raising_broker(message: str) -> FakeBrokerClient:
    """Broker fake failing every ``broker`` call with ``message``."""
    return FakeBrokerClient({"broker": HostServiceError(message)})


def test_tools_shell_execute_success() -> None:
    tools = Tools(config={})

    result = tools.execute(ToolCall(tool="shell", args={"command": "printf 'hello'"}))

    assert result.exit_code == 0
    assert result.stdout == "hello"
    assert result.stderr == ""


def test_tools_schema_excludes_disabled_shell() -> None:
    tools = Tools(config={"tools": {"shell": False}})

    schema = tools.schema()

    assert all(item["name"] != "shell" for item in schema)
    assert "shell" not in tools.list_enabled()


def test_tools_execute_rejects_disabled_tool() -> None:
    tools = Tools(config={"tools": {"shell": False}})

    result = tools.execute(ToolCall(tool="shell", args={"command": "echo should-not-run"}))

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == "tool shell is not enabled."


def test_tools_shell_output_truncates_long_text(tmp_path: Path) -> None:
    tools = Tools(config={}, output_dir=str(tmp_path))
    command = "python - <<'PY'\nprint('a' * 9005)\nPY"

    result = tools.execute(ToolCall(tool="shell", args={"command": command}))

    assert result.exit_code == 0
    assert "[Showing first" in result.stdout
    assert "omitted." in result.stdout
    assert len(result.stdout) < 9005


def test_tools_shell_output_spills_full_stream(tmp_path: Path) -> None:
    tools = Tools(config={}, output_dir=str(tmp_path))
    tools.reset_task_state("session-abc")
    command = "python - <<'PY'\nprint('a' * 9005)\nPY"

    result = tools.execute(ToolCall(tool="shell", args={"command": command}))

    assert result.full_stdout_path == str(tmp_path / ".logs" / "session-abc-1.out")
    assert result.full_stderr_path is None
    spill = Path(result.full_stdout_path)
    assert spill.read_text(encoding="utf-8") == "a" * 9005 + "\n"
    # The notice names the file the model can read the rest from.
    assert result.full_stdout_path in result.stdout
    assert (tmp_path / ".logs").stat().st_mode & 0o777 == 0o700


def test_tools_shell_short_output_is_not_spilled(tmp_path: Path) -> None:
    tools = Tools(config={}, output_dir=str(tmp_path))

    result = tools.execute(ToolCall(tool="shell", args={"command": "printf hello"}))

    assert result.stdout == "hello"
    assert result.full_stdout_path is None
    assert not (tmp_path / ".logs").exists()


def test_tools_shell_honours_configured_max_output_chars(tmp_path: Path) -> None:
    tools = Tools(config={"shell": {"max_output_chars": 40}}, output_dir=str(tmp_path))

    result = tools.execute(
        ToolCall(tool="shell", args={"command": "python -c \"print('b' * 500)\""})
    )

    assert result.exit_code == 0
    assert "[Showing first 20 and last 20 of 501 chars; 461 omitted." in result.stdout


def test_tools_shell_per_call_max_output_chars_overrides_config(tmp_path: Path) -> None:
    tools = Tools(config={"shell": {"max_output_chars": 40}}, output_dir=str(tmp_path))

    result = tools.execute(
        ToolCall(
            tool="shell",
            args={"command": "python -c \"print('b' * 500)\"", "max_output_chars": 600},
        )
    )

    assert result.stdout == "b" * 500 + "\n"
    assert result.full_stdout_path is None


def test_tools_shell_clamps_oversized_max_output_chars(tmp_path: Path) -> None:
    tools = Tools(config={}, output_dir=str(tmp_path))

    result = tools.execute(
        ToolCall(
            tool="shell",
            args={"command": "printf hi", "max_output_chars": 10_000_000},
        )
    )

    assert result.exit_code == 0
    assert result.stdout == "hi"
    assert "clamped to 100000" in result.stderr


def test_tools_shell_rejects_non_integer_max_output_chars(tmp_path: Path) -> None:
    tools = Tools(config={}, output_dir=str(tmp_path))

    result = tools.execute(
        ToolCall(tool="shell", args={"command": "printf hi", "max_output_chars": "big"})
    )

    assert result.exit_code == 1
    assert "shell.max_output_chars must be an integer" in result.stderr


def test_tools_reset_task_state_clears_spill_directory(tmp_path: Path) -> None:
    tools = Tools(config={"shell": {"max_output_chars": 20}}, output_dir=str(tmp_path))
    tools.reset_task_state("first")
    tools.execute(ToolCall(tool="shell", args={"command": "python -c \"print('c' * 400)\""}))
    spill_dir = tmp_path / ".logs"
    assert list(spill_dir.iterdir())

    tools.reset_task_state("second")

    assert list(spill_dir.iterdir()) == []


def test_tools_reset_task_state_leaves_symlinks_undereferenced(tmp_path: Path) -> None:
    spill_dir = tmp_path / ".logs"
    spill_dir.mkdir()
    target = tmp_path / "keep-me.txt"
    target.write_text("precious", encoding="utf-8")
    (spill_dir / "link").symlink_to(target)
    tools = Tools(config={}, output_dir=str(tmp_path))

    tools.reset_task_state("task")

    assert not (spill_dir / "link").exists()
    assert target.read_text(encoding="utf-8") == "precious"


def test_tools_shell_workdir_sets_cwd(tmp_path: Path) -> None:
    workdir = tmp_path / "work"
    workdir.mkdir()
    tools = Tools(config={}, output_dir=str(tmp_path))

    result = tools.execute(
        ToolCall(tool="shell", args={"command": "pwd", "workdir": str(workdir)})
    )

    assert result.exit_code == 0
    assert result.stdout.strip() == str(workdir.resolve())


def test_tools_shell_rejects_missing_workdir(tmp_path: Path) -> None:
    tools = Tools(config={}, output_dir=str(tmp_path))

    result = tools.execute(
        ToolCall(tool="shell", args={"command": "pwd", "workdir": str(tmp_path / "nope")})
    )

    assert result.exit_code == 1
    assert "shell.workdir does not exist" in result.stderr


def test_tools_shell_rejects_file_as_workdir(tmp_path: Path) -> None:
    target = tmp_path / "file.txt"
    target.write_text("x", encoding="utf-8")
    tools = Tools(config={}, output_dir=str(tmp_path))

    result = tools.execute(
        ToolCall(tool="shell", args={"command": "pwd", "workdir": str(target)})
    )

    assert result.exit_code == 1
    assert "shell.workdir is not a directory" in result.stderr


def test_tools_shell_env_reaches_child(tmp_path: Path) -> None:
    tools = Tools(config={}, output_dir=str(tmp_path))

    result = tools.execute(
        ToolCall(tool="shell", args={"command": 'printf "$FOO"', "env": {"FOO": "bar"}})
    )

    assert result.exit_code == 0
    assert result.stdout == "bar"


def test_tools_shell_env_refuses_denylisted_name(tmp_path: Path) -> None:
    tools = Tools(config={}, output_dir=str(tmp_path))

    result = tools.execute(
        ToolCall(
            tool="shell",
            args={"command": "env", "env": {"AWS_SECRET_ACCESS_KEY": "x"}},
        )
    )

    assert result.exit_code == 1
    assert "AWS_SECRET_ACCESS_KEY" in result.stderr
    assert "shell.env_denylist" in result.stderr


def test_tools_shell_env_denylist_is_case_insensitive(tmp_path: Path) -> None:
    tools = Tools(config={}, output_dir=str(tmp_path))

    result = tools.execute(
        ToolCall(tool="shell", args={"command": "env", "env": {"my_api_key": "x"}})
    )

    assert result.exit_code == 1
    assert "'*KEY*'" in result.stderr


def test_tools_shell_env_denylist_can_be_replaced_by_config(tmp_path: Path) -> None:
    tools = Tools(
        config={"shell": {"env_denylist": ["INTERNAL_*"]}}, output_dir=str(tmp_path)
    )

    allowed = tools.execute(
        ToolCall(tool="shell", args={"command": 'printf "$MY_KEY"', "env": {"MY_KEY": "ok"}})
    )
    refused = tools.execute(
        ToolCall(tool="shell", args={"command": "env", "env": {"INTERNAL_THING": "x"}})
    )

    assert allowed.stdout == "ok"
    assert refused.exit_code == 1
    assert "'INTERNAL_*'" in refused.stderr


def test_tools_shell_env_denylist_falls_back_when_config_is_malformed(tmp_path: Path) -> None:
    """A malformed denylist must not silently disable the denylist."""
    tools = Tools(config={"shell": {"env_denylist": "AWS_*"}}, output_dir=str(tmp_path))

    result = tools.execute(
        ToolCall(tool="shell", args={"command": "env", "env": {"API_TOKEN": "x"}})
    )

    assert result.exit_code == 1
    assert "'*TOKEN*'" in result.stderr


def test_tools_shell_env_rejects_invalid_name(tmp_path: Path) -> None:
    tools = Tools(config={}, output_dir=str(tmp_path))

    result = tools.execute(
        ToolCall(tool="shell", args={"command": "env", "env": {"1BAD": "x"}})
    )

    assert result.exit_code == 1
    assert "environment variable names" in result.stderr


def test_tools_shell_env_rejects_too_many_entries(tmp_path: Path) -> None:
    tools = Tools(config={}, output_dir=str(tmp_path))
    env = {f"VAR_{index}": "x" for index in range(33)}

    result = tools.execute(ToolCall(tool="shell", args={"command": "env", "env": env}))

    assert result.exit_code == 1
    assert "at most 32 entries" in result.stderr


def test_tools_shell_env_rejects_oversized_value(tmp_path: Path) -> None:
    tools = Tools(config={}, output_dir=str(tmp_path))

    result = tools.execute(
        ToolCall(tool="shell", args={"command": "env", "env": {"BLOB": "x" * 4097}})
    )

    assert result.exit_code == 1
    assert "exceeds 4096 bytes" in result.stderr


def test_tools_shell_env_layers_over_the_inherited_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The allowlist decides what is inherited; `env` only adds on top of it."""
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("FAKE_API_KEY", "sk-do-not-leak")
    tools = Tools(config={}, output_dir=str(tmp_path))

    result = tools.execute(
        ToolCall(
            tool="shell",
            args={
                "command": 'echo "tz=${TZ-unset} extra=${EXTRA-unset} leak=${FAKE_API_KEY-unset}"',
                "env": {"EXTRA": "added"},
            },
        )
    )

    assert result.stdout.strip() == "tz=UTC extra=added leak=unset"


def test_shell_schema_advertises_new_arguments() -> None:
    schema = next(item for item in Tools(config={}).schema() if item["name"] == "shell")
    properties = schema["parameters"]["properties"]

    assert set(properties) == {
        "command",
        "timeout_seconds",
        "workdir",
        "env",
        "max_output_chars",
    }
    assert schema["parameters"]["additionalProperties"] is False
    assert properties["max_output_chars"]["maximum"] == 100000


def test_tools_shell_does_not_leak_unallowlisted_parent_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_API_KEY", "sk-do-not-leak")
    tools = Tools(config={})

    result = tools.execute(
        ToolCall(tool="shell", args={"command": 'echo "seen=[${FAKE_API_KEY-unset}]"'})
    )

    assert result.exit_code == 0
    assert "sk-do-not-leak" not in result.stdout
    assert result.stdout.strip() == "seen=[unset]"


def test_tools_shell_runs_real_command_under_stripped_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_API_KEY", "sk-do-not-leak")
    tools = Tools(config={})

    # `cat` is resolved through PATH, so this fails if the allowlist strips the
    # environment down to something bash cannot work in.
    result = tools.execute(ToolCall(tool="shell", args={"command": "echo ready | cat"}))

    assert result.exit_code == 0
    assert result.stdout.strip() == "ready"
    assert result.stderr == ""


def test_tools_shell_passes_allowlisted_parent_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")
    tools = Tools(config={})

    result = tools.execute(ToolCall(tool="shell", args={"command": 'echo "tz=${TZ-unset}"'}))

    assert result.exit_code == 0
    assert result.stdout.strip() == "tz=UTC"


def test_tools_shell_forwards_configured_env_passthrough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SC_EXTRA_PASSTHROUGH", "forwarded")
    tools = Tools(config={"shell": {"env_passthrough": ["SC_EXTRA_PASSTHROUGH"]}})

    result = tools.execute(
        ToolCall(tool="shell", args={"command": 'echo "extra=${SC_EXTRA_PASSTHROUGH-unset}"'})
    )

    assert result.exit_code == 0
    assert result.stdout.strip() == "extra=forwarded"


def test_shell_env_omits_allowlisted_variable_absent_from_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TZ", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("FAKE_API_KEY", "sk-do-not-leak")
    tools = Tools(config={})

    env = tools._shell_env()

    # Absent means unset in the child, not set to an empty string.
    assert "TZ" not in env
    assert env["PATH"] == "/usr/bin"
    assert "FAKE_API_KEY" not in env
    assert set(env) <= set(SHELL_ENV_ALLOWLIST)


def test_shell_env_ignores_malformed_passthrough_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SC_EXTRA_PASSTHROUGH", "forwarded")
    tools = Tools(config={"shell": {"env_passthrough": "SC_EXTRA_PASSTHROUGH"}})

    assert "SC_EXTRA_PASSTHROUGH" not in tools._shell_env()


def test_tools_web_search_calls_broker_with_expected_payload() -> None:
    broker = _recording_broker(
        {"success": True, "results": [{"title": "A", "url": "u", "snippet": "s"}]}
    )
    tools = Tools(config={"web_search": {"max_results": 7}}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(ToolCall(tool="web_search", args={"query": "llm"}))

    assert result.exit_code == 0
    assert result.stderr == ""
    assert broker.calls == [
        (
            "broker",
            {
                "action": "web_search",
                "query": "llm",
                "max_results": 7,
            },
        )
    ]
    payload = _unwrap_data(result.stdout)
    assert payload["results"] == [{"title": "A", "url": "u", "snippet": "s"}]


def test_tools_web_search_broker_denial_returns_wrapped_error_payload() -> None:
    broker = _recording_broker({"success": False, "error": "policy_denied", "reason": "nope"})
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(ToolCall(tool="web_search", args={"query": "llm"}))

    assert result.exit_code == 1
    assert result.stderr == ""
    payload = _unwrap_data(result.stdout)
    assert payload["error"] == "policy_denied"


def test_tools_web_search_handles_host_service_error() -> None:
    tools = Tools(config={}, broker=_raising_broker("broker down"))  # type: ignore[arg-type]

    result = tools.execute(ToolCall(tool="web_search", args={"query": "llm"}))

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == "broker down"


def test_tools_web_search_rejects_missing_success_envelope() -> None:
    broker = _recording_broker({"results": [{"title": "A", "url": "u", "snippet": "s"}]})
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(ToolCall(tool="web_search", args={"query": "llm"}))

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == "invalid broker response for web_search: missing success envelope."


def test_tools_web_fetch_calls_broker_with_expected_payload() -> None:
    broker = _recording_broker(
        {
            "success": True,
            "status_code": 200,
            "headers": {"Content-Type": "text/plain"},
            "body": "hello",
            "truncated": False,
        }
    )
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(ToolCall(tool="web_fetch", args={"url": "https://example.com"}))

    assert result.exit_code == 0
    assert broker.calls == [
        ("broker", {"action": "web_fetch", "url": "https://example.com"})
    ]
    payload = _unwrap_data(result.stdout)
    assert payload["body"] == "hello"


def test_tools_web_fetch_handles_host_service_error() -> None:
    tools = Tools(config={}, broker=_raising_broker("timeout"))  # type: ignore[arg-type]

    result = tools.execute(ToolCall(tool="web_fetch", args={"url": "https://example.com"}))

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == "timeout"


def test_tools_web_fetch_rejects_missing_success_envelope() -> None:
    broker = _recording_broker({"status_code": 200, "body": "hello"})
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(ToolCall(tool="web_fetch", args={"url": "https://example.com"}))

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == "invalid broker response for web_fetch: missing success envelope."


def test_tools_http_request_schema_includes_integration_description() -> None:
    tools = Tools(config={})

    schema = next(item for item in tools.schema() if item["name"] == "http_request")

    integration = schema["parameters"]["properties"]["integration"]
    assert integration["type"] == ["string", "null"]
    assert "Named integration from secrets.yaml" in integration["description"]


def test_tools_http_request_calls_broker_with_expected_payload() -> None:
    broker = _recording_broker(
        {
            "success": True,
            "status_code": 201,
            "headers": {"Content-Type": "application/json"},
            "body": '{"ok":true}',
            "truncated": False,
        }
    )
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(
        ToolCall(
            tool="http_request",
            args={
                "method": "post",
                "url": "https://api.example.com/items",
                "integration": "github",
                "headers": {"Accept": "application/json"},
                "body": '{"name":"x"}',
            },
        )
    )

    assert result.exit_code == 0
    assert broker.calls == [
        (
            "broker",
            {
                "action": "http_request",
                "integration": "github",
                "method": "POST",
                "url": "https://api.example.com/items",
                "headers": {"Accept": "application/json"},
                "body": '{"name":"x"}',
            },
        )
    ]
    payload = _unwrap_data(result.stdout)
    assert payload["status_code"] == 201
    assert payload["body"] == '{"ok":true}'
    assert _wrapper_count(result.stdout) == 1


def test_tools_http_request_broker_denial_returns_wrapped_payload() -> None:
    broker = _recording_broker(
        {
            "success": False,
            "error": "policy_denied",
            "reason": "path not allowed",
            "requested_url": "https://api.example.com/admin",
        }
    )
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(
        ToolCall(
            tool="http_request",
            args={"method": "GET", "url": "https://api.example.com/admin"},
        )
    )

    assert result.exit_code == 1
    assert result.stderr == ""
    payload = _unwrap_data(result.stdout)
    assert payload["error"] == "policy_denied"
    assert _wrapper_count(result.stdout) == 1


def test_tools_web_search_output_uses_single_data_wrapper() -> None:
    broker = _recording_broker({"success": True, "results": []})
    tools = Tools(config={"web_search": {"max_results": 10}}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(ToolCall(tool="web_search", args={"query": "test"}))

    assert result.exit_code == 0
    assert _wrapper_count(result.stdout) == 1


def test_tools_web_fetch_output_uses_single_data_wrapper() -> None:
    broker = _recording_broker(
        {
            "success": True,
            "status_code": 200,
            "headers": {"Content-Type": "text/plain"},
            "body": "hello",
            "truncated": False,
        }
    )
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(ToolCall(tool="web_fetch", args={"url": "https://example.com"}))

    assert result.exit_code == 0
    assert _wrapper_count(result.stdout) == 1


def test_tools_http_request_body_preserves_raw_broker_value() -> None:
    broker = _recording_broker(
        {
            "success": True,
            "status_code": 200,
            "headers": {"Content-Type": "application/json"},
            "body": "raw-upstream-body",
            "truncated": False,
        }
    )
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(
        ToolCall(
            tool="http_request",
            args={"method": "GET", "url": "https://api.example.com"},
        )
    )

    assert result.exit_code == 0
    payload = _unwrap_data(result.stdout)
    assert payload["body"] == "raw-upstream-body"
    assert isinstance(payload["body"], str)
    assert not payload["body"].startswith("--- BEGIN DATA ---")
    assert _wrapper_count(result.stdout) == 1


def test_tools_http_request_invalid_method_rejected() -> None:
    tools = Tools(config={})

    result = tools.execute(
        ToolCall(
            tool="http_request",
            args={"method": "OPTIONS", "url": "https://api.example.com"},
        )
    )

    assert result.exit_code == 1
    assert "http_request.method must be one of" in result.stderr


def test_tools_http_request_handles_host_service_error() -> None:
    tools = Tools(config={}, broker=_raising_broker("offline"))  # type: ignore[arg-type]

    result = tools.execute(
        ToolCall(
            tool="http_request",
            args={"method": "GET", "url": "https://api.example.com"},
        )
    )

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == "offline"


def test_tools_http_request_rejects_missing_success_envelope() -> None:
    broker = _recording_broker(
        {"status_code": 200, "body": "ok", "headers": {}, "truncated": False}
    )
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(
        ToolCall(tool="http_request", args={"method": "GET", "url": "https://api.example.com"})
    )

    assert result.exit_code == 1
    assert result.stdout == ""
    assert (
        result.stderr
        == "invalid broker response for http_request: missing success envelope."
    )


def test_tools_does_not_emit_legacy_web_search_key_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("WARNING")

    _ = Tools(config={"web_search": {"api_key": ""}})

    assert "web_search.api_key" not in caplog.text


def _unwrap_data(text: str) -> dict[str, Any]:
    prefix = "--- BEGIN DATA ---\n"
    suffix = "\n--- END DATA ---"
    assert text.startswith(prefix)
    assert text.endswith(suffix)
    payload = text[len(prefix) : -len(suffix)]
    loaded = json.loads(payload)
    assert isinstance(loaded, dict)
    return loaded


def _wrapper_count(text: str) -> int:
    return text.count("--- BEGIN DATA ---")


def test_capability_tool_schema_parameters_all_have_descriptions() -> None:
    """Every parameter LiteLLM would forward to native tool calling is described."""
    schemas = Tools(config={}).schema()

    for tool_schema in schemas:
        properties = tool_schema["parameters"]["properties"]
        for param_name, param_schema in properties.items():
            description = param_schema.get("description")
            assert isinstance(description, str) and description.strip(), (
                f"{tool_schema['name']}.{param_name} is missing a non-empty description"
            )


def test_capability_tool_descriptions_are_at_most_80_words() -> None:
    """Tool descriptions sit in every execution turn's token budget (K1.8)."""
    schemas = Tools(config={}).schema()

    for tool_schema in schemas:
        word_count = len(tool_schema["description"].split())
        assert word_count <= 80, (
            f"{tool_schema['name']} description is {word_count} words, over the 80 word cap"
        )


def test_capability_tool_schema_names_snapshot() -> None:
    """The set of schema names `Tools.schema()` exposes is exactly the four builtins."""
    schemas = Tools(config={}).schema()

    assert {item["name"] for item in schemas} == {
        "shell",
        "web_search",
        "web_fetch",
        "http_request",
    }
