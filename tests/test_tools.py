"""Unit tests for built-in tools module."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent.broker_client import HostServiceError
from agent.llm_types import ToolCall
from agent.tools import (
    CAPABILITY_TOOL_NAMES,
    SHELL_ENV_ALLOWLIST,
    SHELL_SESSION_TOOL_NAMES,
    Tools,
)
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


def _rooted_at(tmp_path: Path) -> dict[str, Any]:
    """A config whose only allowed root is `tmp_path`, so `workdir` may name it."""
    return {"files": {"allowed_roots": [str(tmp_path)]}}


def test_tools_shell_workdir_sets_cwd(tmp_path: Path) -> None:
    workdir = tmp_path / "work"
    workdir.mkdir()
    tools = Tools(config=_rooted_at(tmp_path), output_dir=str(tmp_path))

    result = tools.execute(ToolCall(tool="shell", args={"command": "pwd", "workdir": str(workdir)}))

    assert result.exit_code == 0
    assert result.stdout.strip() == str(workdir.resolve())


def test_tools_shell_rejects_missing_workdir(tmp_path: Path) -> None:
    tools = Tools(config=_rooted_at(tmp_path), output_dir=str(tmp_path))

    result = tools.execute(
        ToolCall(tool="shell", args={"command": "pwd", "workdir": str(tmp_path / "nope")})
    )

    assert result.exit_code == 1
    assert "shell.workdir does not exist" in result.stderr


def test_tools_shell_rejects_file_as_workdir(tmp_path: Path) -> None:
    target = tmp_path / "file.txt"
    target.write_text("x", encoding="utf-8")
    tools = Tools(config=_rooted_at(tmp_path), output_dir=str(tmp_path))

    result = tools.execute(ToolCall(tool="shell", args={"command": "pwd", "workdir": str(target)}))

    assert result.exit_code == 1
    assert "shell.workdir is not a directory" in result.stderr


def test_tools_shell_rejects_workdir_outside_the_allowed_roots(tmp_path: Path) -> None:
    tools = Tools(config=_rooted_at(tmp_path), output_dir=str(tmp_path))

    result = tools.execute(ToolCall(tool="shell", args={"command": "pwd", "workdir": "/etc"}))

    assert result.exit_code == 1
    assert "shell.workdir: Path is outside the allowed roots: '/etc'" in result.stderr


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
    tools = Tools(config={"shell": {"env_denylist": ["INTERNAL_*"]}}, output_dir=str(tmp_path))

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

    result = tools.execute(ToolCall(tool="shell", args={"command": "env", "env": {"1BAD": "x"}}))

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
                "queries": ["llm"],
                "max_results": 7,
            },
        )
    ]
    payload = _unwrap_data(result.stdout)
    assert payload["results"] == [{"title": "A", "url": "u", "snippet": "s"}]


def test_tools_web_search_multi_query_payload_carries_every_filter() -> None:
    broker = _recording_broker({"success": True, "groups": [], "partial": False})
    tools = Tools(config={"web_search": {"max_results": 7}}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(
        ToolCall(
            tool="web_search",
            args={
                "queries": ["  llm  ", "agents", "llm"],
                "domains": ["Docs.Python.org", " example.com "],
                "recency_days": 30,
                "max_results": 3,
            },
        )
    )

    assert result.exit_code == 0
    assert broker.calls == [
        (
            "broker",
            {
                "action": "web_search",
                "queries": ["llm", "agents"],
                "max_results": 3,
                "domains": ["docs.python.org", "example.com"],
                "recency_days": 30,
            },
        )
    ]


def test_tools_web_search_groups_envelope_passes_through() -> None:
    envelope = {
        "success": True,
        "groups": [
            {"query": "a", "results": [{"title": "A", "url": "u", "snippet": "s"}]},
            {"query": "b", "results": []},
        ],
        "partial": True,
    }
    broker = _recording_broker(envelope)
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(ToolCall(tool="web_search", args={"queries": ["a", "b"]}))

    assert result.exit_code == 0
    assert _unwrap_data(result.stdout) == envelope


def test_tools_web_search_clamps_max_results_to_configured_cap() -> None:
    broker = _recording_broker({"success": True, "results": []})
    tools = Tools(config={"web_search": {"max_results": 5}}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(ToolCall(tool="web_search", args={"query": "llm", "max_results": 99}))

    assert result.exit_code == 0
    assert broker.calls[0][1]["max_results"] == 5


@pytest.mark.parametrize(
    ("args", "expected_error"),
    [
        ({"query": "a", "queries": ["b"]}, "web_search accepts query or queries, not both."),
        ({}, "web_search needs a query or a queries list."),
        ({"query": "   "}, "web_search.query must be a string."),
        ({"queries": []}, "web_search.queries must be a list of 1 to 4 non-empty strings."),
        (
            {"queries": ["a", "b", "c", "d", "e"]},
            "web_search.queries must be a list of 1 to 4 non-empty strings.",
        ),
        ({"queries": ["a", ""]}, "web_search.queries must be a list of 1 to 4 non-empty strings."),
        ({"queries": "a"}, "web_search.queries must be a list of 1 to 4 non-empty strings."),
        (
            {"queries": [{"q": "a"}]},
            "web_search.queries must be a list of 1 to 4 non-empty strings.",
        ),
        ({"query": "x" * 401}, "web_search queries must be 400 characters or fewer."),
        ({"queries": ["ok", "x" * 401]}, "web_search queries must be 400 characters or fewer."),
        (
            {"query": "a", "domains": ["Not A Host"]},
            "web_search.domains entries must be hostnames matching ^[a-z0-9.-]+$.",
        ),
        (
            {"query": "a", "domains": ["a.com/path"]},
            "web_search.domains entries must be hostnames matching ^[a-z0-9.-]+$.",
        ),
        (
            {"query": "a", "domains": [f"d{n}.com" for n in range(11)]},
            "web_search.domains must be a list of at most 10 hostnames.",
        ),
        (
            {"query": "a", "recency_days": 0},
            "web_search.recency_days must be an integer between 1 and 3650.",
        ),
        (
            {"query": "a", "recency_days": 3651},
            "web_search.recency_days must be an integer between 1 and 3650.",
        ),
        (
            {"query": "a", "recency_days": True},
            "web_search.recency_days must be an integer between 1 and 3650.",
        ),
        (
            {"query": "a", "max_results": 0},
            "web_search.max_results must be an integer between 1 and 10.",
        ),
    ],
)
def test_tools_web_search_rejects_malformed_arguments(
    args: dict[str, Any],
    expected_error: str,
) -> None:
    broker = _recording_broker({"success": True, "results": []})
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(ToolCall(tool="web_search", args=args))

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == expected_error
    assert broker.calls == []


def test_tools_web_search_schema_names_every_argument() -> None:
    schema = next(item for item in _every_tool().schema() if item["name"] == "web_search")

    properties = schema["parameters"]["properties"]
    assert set(properties) == {"query", "queries", "domains", "recency_days", "max_results"}
    assert schema["parameters"]["additionalProperties"] is False
    # Neither spelling is required on its own; the executor enforces the XOR.
    assert "required" not in schema["parameters"]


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
    assert broker.calls == [("broker", {"action": "web_fetch", "url": "https://example.com"})]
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
    assert result.stderr == "invalid broker response for http_request: missing success envelope."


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


def _every_tool() -> Tools:
    """A `Tools` with every capability tool on, background sessions included.

    `Tools(config={})` leaves the default-off session tools out of the schema, so
    the schema-shape tests below would silently stop covering four tools.
    """
    return Tools(config={"tools": {"shell_sessions": True}})


def test_capability_tool_schema_parameters_all_have_descriptions() -> None:
    """Every parameter LiteLLM would forward to native tool calling is described."""
    schemas = _every_tool().schema()

    for tool_schema in schemas:
        properties = tool_schema["parameters"]["properties"]
        for param_name, param_schema in properties.items():
            description = param_schema.get("description")
            assert isinstance(description, str) and description.strip(), (
                f"{tool_schema['name']}.{param_name} is missing a non-empty description"
            )


def test_capability_tool_descriptions_are_at_most_80_words() -> None:
    """Tool descriptions sit in every execution turn's token budget (K1.8)."""
    schemas = _every_tool().schema()

    for tool_schema in schemas:
        word_count = len(tool_schema["description"].split())
        assert word_count <= 80, (
            f"{tool_schema['name']} description is {word_count} words, over the 80 word cap"
        )


def test_capability_tool_schema_names_snapshot() -> None:
    """`Tools.schema()` exposes every registered capability tool when all are on."""
    schemas = _every_tool().schema()

    assert {item["name"] for item in schemas} == set(CAPABILITY_TOOL_NAMES)
    assert set(CAPABILITY_TOOL_NAMES) == {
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
    }


def test_default_schema_omits_the_background_session_tools() -> None:
    """The session tools are the one capability group that defaults off."""
    schemas = Tools(config={}).schema()

    assert {item["name"] for item in schemas} == set(CAPABILITY_TOOL_NAMES) - set(
        SHELL_SESSION_TOOL_NAMES
    )


# --- web_fetch reading: extract, offset, max_chars, find, and the page cache ---

# The observation `web_fetch` produced before reading arguments existed. An
# `extract: raw` call with no reading arguments must still produce exactly this,
# byte for byte, so an agent (or operator) relying on the old envelope is not
# broken by the new one.
_LEGACY_WEB_FETCH_STDOUT = (
    '--- BEGIN DATA ---\n{"success":true,"status_code":200,"headers":'
    '{"Content-Type":"text/html; charset=utf-8","Server":"nginx"},"body":'
    '"<html><body><p>Hello</p></body></html>","truncated":false}\n--- END DATA ---'
)

_LEGACY_WEB_FETCH_RESULT: dict[str, Any] = {
    "success": True,
    "status_code": 200,
    "headers": {"Content-Type": "text/html; charset=utf-8", "Server": "nginx"},
    "body": "<html><body><p>Hello</p></body></html>",
    "truncated": False,
}


class _PageBroker:
    """Broker fake serving one body per URL and counting every call.

    ``FakeBrokerClient`` keys on the service name, which cannot distinguish two
    URLs; the cache tests need per-URL bodies and an exact call count.
    """

    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = dict(pages)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, service: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((service, payload))
        url = str(payload.get("url", ""))
        return {
            "success": True,
            "status_code": 200,
            "headers": {"Content-Type": "text/html"},
            "body": self.pages.get(url, f"<p>{url}</p>"),
            "truncated": False,
        }

    def urls_fetched(self) -> list[str]:
        return [str(payload.get("url")) for _, payload in self.calls]


def _fetch(tools: Tools, url: str, **args: Any) -> dict[str, Any]:
    """Run one `web_fetch` and return its unwrapped observation."""
    result = tools.execute(ToolCall(tool="web_fetch", args={"url": url, **args}))
    assert result.exit_code == 0, result.stderr
    return _unwrap_data(result.stdout)


def test_tools_web_fetch_defaults_to_text_extraction() -> None:
    broker = _recording_broker(
        {
            "success": True,
            "status_code": 200,
            "headers": {"Content-Type": "text/html"},
            "body": "<html><head><title>Doc</title></head><body><p>Hello <b>there</b></p>"
            "<script>var x = 1;</script></body></html>",
            "truncated": False,
        }
    )
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    payload = _fetch(tools, "https://example.com")

    assert payload["extract"] == "text"
    assert payload["body"] == "Doc\n\nHello there"
    assert "<p>" not in payload["body"]
    assert "var x" not in payload["body"]
    assert payload["offset"] == 0
    assert payload["total_chars"] == len(payload["body"])
    assert payload["has_more"] is False
    assert payload["truncated_by_broker"] is False


def test_tools_web_fetch_markdown_extraction_keeps_link_targets() -> None:
    broker = _recording_broker(
        {
            "success": True,
            "status_code": 200,
            "headers": {"Content-Type": "text/html"},
            "body": '<html><body><h2>Docs</h2><p><a href="/guide">Guide</a></p></body></html>',
            "truncated": False,
        }
    )
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    payload = _fetch(tools, "https://example.com/index.html", extract="markdown")

    assert payload["extract"] == "markdown"
    assert "## Docs" in payload["body"]
    # Relative links are resolved against the fetched URL, so a link target the
    # model reads back is directly fetchable.
    assert "[Guide](https://example.com/guide)" in payload["body"]


def test_tools_web_fetch_raw_without_reading_args_is_the_legacy_envelope() -> None:
    """The pre-K1.11 observation survives byte for byte."""
    broker = _recording_broker(_LEGACY_WEB_FETCH_RESULT)
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(
        ToolCall(tool="web_fetch", args={"url": "https://example.com", "extract": "raw"})
    )

    assert result.exit_code == 0
    assert result.stdout == _LEGACY_WEB_FETCH_STDOUT


def test_tools_web_fetch_raw_with_reading_args_uses_the_new_envelope() -> None:
    broker = _recording_broker(_LEGACY_WEB_FETCH_RESULT)
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    payload = _fetch(tools, "https://example.com", extract="raw", offset=6)

    assert payload["extract"] == "raw"
    assert payload["offset"] == 6
    # `raw` still means "the body, unparsed" — only the window moved.
    assert payload["body"] == _LEGACY_WEB_FETCH_RESULT["body"][6:]
    assert payload["total_chars"] == len(_LEGACY_WEB_FETCH_RESULT["body"])


def test_tools_web_fetch_offset_pages_through_extracted_text() -> None:
    body = "".join(f"<p>chunk{index:02d}</p>" for index in range(20))
    broker = _recording_broker(
        {
            "success": True,
            "status_code": 200,
            "headers": {"Content-Type": "text/html"},
            "body": body,
            "truncated": False,
        }
    )
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    first = _fetch(tools, "https://example.com", max_chars=40)
    second = _fetch(
        tools,
        "https://example.com",
        offset=first["offset"] + first["chars_returned"],
        max_chars=40,
    )

    assert first["chars_returned"] == 40
    assert first["has_more"] is True
    assert second["offset"] == 40
    assert second["chars_returned"] > 0
    assert first["total_chars"] == second["total_chars"]
    whole = _fetch(tools, "https://example.com")
    assert whole["body"].startswith(first["body"] + second["body"])
    assert whole["has_more"] is False


def test_tools_web_fetch_repeat_reads_make_no_second_broker_call() -> None:
    broker = _PageBroker({"https://example.com": "<p>" + "word " * 500 + "</p>"})
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    _fetch(tools, "https://example.com", max_chars=100)
    _fetch(tools, "https://example.com", offset=100, max_chars=100)
    _fetch(tools, "https://example.com", extract="markdown")
    _fetch(tools, "https://example.com", find="word")

    assert len(broker.calls) == 1


def test_tools_web_fetch_find_returns_bounded_case_insensitive_windows() -> None:
    filler = "." * 1000
    body = filler.join(["start"] + ["NeEdLe"] * 12)
    broker = _recording_broker(
        {
            "success": True,
            "status_code": 200,
            "headers": {"Content-Type": "text/plain"},
            "body": body,
            "truncated": False,
        }
    )
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    payload = _fetch(tools, "https://example.com", extract="raw", find="needle")

    matches = payload["matches"]
    assert "body" not in payload
    assert len(matches) == 10
    assert payload["has_more"] is True
    for match in matches:
        # `char_offset` is an index into the extracted text: it must land on the
        # match itself, so the model can hand it straight back as `offset`.
        assert body[match["char_offset"] : match["char_offset"] + 6] == "NeEdLe"
        assert len(match["text"]) == 300 + len("NeEdLe") + 300
    assert payload["chars_returned"] == sum(len(match["text"]) for match in matches)


def test_tools_web_fetch_find_starts_searching_at_offset() -> None:
    body = "alpha" + "." * 500 + "alpha"
    broker = _recording_broker(
        {
            "success": True,
            "status_code": 200,
            "headers": {"Content-Type": "text/plain"},
            "body": body,
            "truncated": False,
        }
    )
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    payload = _fetch(tools, "https://example.com", extract="raw", find="alpha", offset=1)

    assert [match["char_offset"] for match in payload["matches"]] == [505]
    assert payload["offset"] == 1


def test_tools_web_fetch_rejects_overlong_find() -> None:
    broker = _recording_broker(_LEGACY_WEB_FETCH_RESULT)
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(
        ToolCall(tool="web_fetch", args={"url": "https://example.com", "find": "x" * 201})
    )

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == "web_fetch.find must be a string of 1 to 200 characters."
    assert broker.calls == []


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"extract": "summary"}, "web_fetch.extract must be one of: raw, text, markdown."),
        (
            {"offset": -1},
            "web_fetch.offset must be an integer greater than or equal to zero.",
        ),
        (
            {"offset": True},
            "web_fetch.offset must be an integer greater than or equal to zero.",
        ),
        ({"max_chars": 0}, "web_fetch.max_chars must be an integer greater than zero."),
        ({"max_chars": "lots"}, "web_fetch.max_chars must be an integer greater than zero."),
        ({"find": ""}, "web_fetch.find must be a string of 1 to 200 characters."),
    ],
)
def test_tools_web_fetch_rejects_invalid_reading_arguments(
    args: dict[str, Any], expected: str
) -> None:
    broker = _recording_broker(_LEGACY_WEB_FETCH_RESULT)
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(ToolCall(tool="web_fetch", args={"url": "https://e.com", **args}))

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == expected
    assert broker.calls == []


def test_tools_web_fetch_cache_evicts_the_least_recently_used_page() -> None:
    urls = [f"https://example.com/{index}" for index in range(4)]
    broker = _PageBroker({url: f"<p>page {url}</p>" for url in urls})
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    for url in urls[:3]:
        _fetch(tools, url)
    _fetch(tools, urls[0])  # refreshes urls[0], making urls[1] the oldest
    _fetch(tools, urls[3])  # evicts urls[1]

    assert broker.urls_fetched() == [urls[0], urls[1], urls[2], urls[3]]

    _fetch(tools, urls[2])  # still cached
    assert len(broker.calls) == 4
    _fetch(tools, urls[1])  # evicted, so refetched
    assert broker.urls_fetched()[-1] == urls[1]
    assert len(broker.calls) == 5


def test_tools_web_fetch_does_not_cache_an_oversized_body() -> None:
    broker = _PageBroker({"https://example.com": "<p>" + "x" * 200 + "</p>"})
    tools = Tools(
        config={"web_fetch": {"max_response_bytes": 32}},
        broker=broker,  # type: ignore[arg-type]
    )

    _fetch(tools, "https://example.com")
    _fetch(tools, "https://example.com")

    assert len(broker.calls) == 2


def test_tools_web_fetch_reset_task_state_clears_the_cache() -> None:
    broker = _PageBroker({"https://example.com": "<p>hello</p>"})
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    _fetch(tools, "https://example.com")
    _fetch(tools, "https://example.com")
    assert len(broker.calls) == 1

    tools.reset_task_state("next-task")
    _fetch(tools, "https://example.com")

    assert len(broker.calls) == 2


def test_tools_web_fetch_minimizes_response_headers() -> None:
    broker = _recording_broker(
        {
            "success": True,
            "status_code": 200,
            "headers": {
                "Content-Type": "text/html; charset=utf-8",
                "Content-Length": "42",
                "LAST-MODIFIED": "Wed, 21 Oct 2015 07:28:00 GMT",
                "Set-Cookie": "session=secret",
                "Server": "nginx",
                "X-Request-Id": "abc123",
            },
            "body": "<p>hi</p>",
            "truncated": False,
        }
    )
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    payload = _fetch(tools, "https://example.com")

    assert payload["headers"] == {
        "content-type": "text/html; charset=utf-8",
        "content-length": "42",
        "last-modified": "Wed, 21 Oct 2015 07:28:00 GMT",
    }


def test_tools_web_fetch_clamps_max_chars_to_the_configured_ceiling() -> None:
    broker = _recording_broker(
        {
            "success": True,
            "status_code": 200,
            "headers": {"Content-Type": "text/plain"},
            "body": "y" * 500,
            "truncated": False,
        }
    )
    tools = Tools(
        config={"web_fetch": {"max_output_chars": 50}},
        broker=broker,  # type: ignore[arg-type]
    )

    payload = _fetch(tools, "https://example.com", extract="raw", max_chars=400)

    assert payload["max_chars_clamped_to"] == 50
    assert payload["chars_returned"] == 50
    assert payload["has_more"] is True


def test_tools_web_fetch_falls_back_to_the_default_ceiling_without_config() -> None:
    """A host predating `web_fetch.max_output_chars` must not break the guest."""
    broker = _recording_broker(
        {
            "success": True,
            "status_code": 200,
            "headers": {"Content-Type": "text/plain"},
            "body": "z" * 30000,
            "truncated": False,
        }
    )
    tools = Tools(config={"web_fetch": {"max_response_bytes": 524288}}, broker=broker)  # type: ignore[arg-type]

    payload = _fetch(tools, "https://example.com", extract="raw", max_chars=25000)

    assert payload["max_chars_clamped_to"] == 20000
    assert payload["chars_returned"] == 20000


def test_tools_web_fetch_passes_a_broker_denial_through_unchanged() -> None:
    denial = {
        "success": False,
        "error": "policy_denied",
        "reason": "host 127.0.0.1 is not public",
        "requested_method": "GET",
        "requested_url": "http://127.0.0.1/private",
    }
    broker = _recording_broker(denial)
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    result = tools.execute(
        ToolCall(tool="web_fetch", args={"url": "http://127.0.0.1/private", "extract": "text"})
    )

    assert result.exit_code == 1
    assert result.stderr == ""
    assert _unwrap_data(result.stdout) == denial


def test_tools_web_fetch_does_not_cache_a_failed_fetch() -> None:
    broker = _recording_broker({"success": False, "error": "Timeout", "detail": "slow"})
    tools = Tools(config={}, broker=broker)  # type: ignore[arg-type]

    tools.execute(ToolCall(tool="web_fetch", args={"url": "https://example.com"}))
    tools.execute(ToolCall(tool="web_fetch", args={"url": "https://example.com"}))

    assert len(broker.calls) == 2


def test_tools_web_fetch_schema_documents_the_reading_arguments() -> None:
    schema = next(item for item in Tools(config={}).schema() if item["name"] == "web_fetch")

    properties = schema["parameters"]["properties"]
    assert set(properties) == {"url", "extract", "offset", "max_chars", "find"}
    assert properties["extract"]["enum"] == ["raw", "text", "markdown"]
    assert schema["parameters"]["required"] == ["url"]
    assert schema["parameters"]["additionalProperties"] is False
