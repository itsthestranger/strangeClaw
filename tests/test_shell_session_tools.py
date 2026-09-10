"""Tests for the background-session tools: shell_start/poll/write/kill.

Covers the single `tools.shell_sessions` toggle that gates all four, the
observation contracts (including the listing `shell_poll` returns when no
`session_id` is given), argument validation, the paged output budget, task-end
cleanup through `Tools.reset_task_state()`, and the per-`Tools` ownership that
keeps one agent's sessions invisible to another's.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import agent.agent as agent_module
from agent.agent import Agent
from agent.llm_types import LLMResponse, ToolCall
from agent.tools import (
    CAPABILITY_TOOL_NAMES,
    DEFAULT_SHELL_MAX_SESSIONS,
    DEFAULT_SHELL_SESSION_BUFFER_BYTES,
    DEFAULT_SHELL_SESSION_MAX_SECONDS,
    SHELL_SESSION_TOOL_NAMES,
    SHELL_SESSIONS_TOGGLE,
    Tools,
    default_tool_toggles,
)
from agent.transport import InProcessTransport

# A command that echoes one line of stdin back in upper case and exits, which is
# the smallest thing that exercises start -> write -> poll -> exit end to end.
UPPERCASE_LINE = (
    "python3 -c 'import sys; print(sys.stdin.readline().strip().upper()); sys.stdout.flush()'"  # noqa: E501
)


def _sessions_config(**shell: Any) -> dict[str, Any]:
    config: dict[str, Any] = {"tools": {SHELL_SESSIONS_TOGGLE: True}}
    if shell:
        config["shell"] = shell
    return config


@pytest.fixture
def tools() -> Iterator[Tools]:
    """A `Tools` with background sessions enabled, torn down after each test."""
    instance = Tools(config=_sessions_config())
    try:
        yield instance
    finally:
        instance.shutdown()


def _payload(result: Any) -> dict[str, Any]:
    """The JSON object inside an observation's DATA markers."""
    prefix = "--- BEGIN DATA ---\n"
    suffix = "\n--- END DATA ---"
    assert result.stdout.startswith(prefix), result.stdout
    assert result.stdout.endswith(suffix), result.stdout
    loaded = json.loads(result.stdout[len(prefix) : -len(suffix)])
    assert isinstance(loaded, dict)
    return loaded


def _start(tools: Tools, command: str, **args: Any) -> dict[str, Any]:
    result = tools.execute(ToolCall(tool="shell_start", args={"command": command, **args}))
    assert result.exit_code == 0, result.stderr
    return _payload(result)


def _poll(tools: Tools, session_id: str | None = None, **args: Any) -> dict[str, Any]:
    call_args: dict[str, Any] = dict(args)
    if session_id is not None:
        call_args["session_id"] = session_id
    result = tools.execute(ToolCall(tool="shell_poll", args=call_args))
    assert result.exit_code == 0, result.stderr
    return _payload(result)


def _poll_until(
    tools: Tools,
    session_id: str,
    predicate: Any,
    timeout: float = 8.0,
) -> tuple[str, dict[str, Any]]:
    """Poll until ``predicate(collected_output, observation)`` holds."""
    collected = ""
    deadline = time.monotonic() + timeout
    observation: dict[str, Any] = {}
    while time.monotonic() < deadline:
        observation = _poll(tools, session_id, wait_seconds=1)
        collected += str(observation["output"])
        if predicate(collected, observation):
            return collected, observation
    raise AssertionError(f"predicate never held; collected {collected!r}, last {observation!r}")


# --- the toggle: one config key, four tools ---


def test_the_four_tools_are_registered_capabilities() -> None:
    for name in SHELL_SESSION_TOOL_NAMES:
        assert name in CAPABILITY_TOOL_NAMES


def test_toggle_off_hides_every_session_tool() -> None:
    """Done-when condition: with the toggle off, none of the four is in the schema."""
    off = Tools(config={"tools": {SHELL_SESSIONS_TOGGLE: False}})

    names = {item["name"] for item in off.schema()}
    for name in SHELL_SESSION_TOOL_NAMES:
        assert name not in names
        assert name not in off.list_enabled()


def test_sessions_default_off_with_no_tools_block() -> None:
    """A default-off capability must not be switched on by an absent config key."""
    configs: list[dict[str, Any]] = [{}, {"tools": {}}, {"tools": "not-a-mapping"}]
    for config in configs:
        bare = Tools(config=config)
        for name in SHELL_SESSION_TOOL_NAMES:
            assert name not in bare.list_enabled()


def test_one_toggle_enables_all_four(tools: Tools) -> None:
    enabled = tools.list_enabled()

    for name in SHELL_SESSION_TOOL_NAMES:
        assert name in enabled
    assert {item["name"] for item in tools.schema()} >= set(SHELL_SESSION_TOOL_NAMES)


def test_default_toggles_offer_the_group_key_and_no_per_tool_keys() -> None:
    """config.py derives the accepted toggle names from this mapping."""
    toggles = default_tool_toggles()

    assert toggles[SHELL_SESSIONS_TOGGLE] is False
    for name in SHELL_SESSION_TOOL_NAMES:
        assert name not in toggles


def test_a_disabled_session_tool_refuses_execution() -> None:
    off = Tools(config={"tools": {SHELL_SESSIONS_TOGGLE: False}})

    result = off.execute(ToolCall(tool="shell_start", args={"command": "sleep 30"}))

    assert result.exit_code == 1
    assert result.stderr == "tool shell_start is not enabled."


def test_per_tool_keys_narrow_an_internally_built_config() -> None:
    """The shape subagent narrowing and the MMDS payload use: explicit per tool."""
    narrowed = Tools(
        config={
            "tools": {
                "shell_start": False,
                "shell_poll": True,
                "shell_write": False,
                "shell_kill": False,
            }
        }
    )

    assert "shell_poll" in narrowed.list_enabled()
    assert "shell_start" not in narrowed.list_enabled()


# --- start / write / poll / kill ---


def test_start_write_poll_round_trip(tools: Tools) -> None:
    started = _start(tools, UPPERCASE_LINE)
    assert isinstance(started["session_id"], str) and started["session_id"]
    assert isinstance(started["pid"], int) and started["pid"] > 0

    written = tools.execute(
        ToolCall(
            tool="shell_write",
            args={"session_id": started["session_id"], "input": "hello\n"},
        )
    )
    assert written.exit_code == 0
    assert _payload(written) == {"session_id": started["session_id"], "bytes_written": 6}

    output, observation = _poll_until(
        tools, started["session_id"], lambda text, _obs: "HELLO" in text
    )
    assert "HELLO" in output
    assert observation["session_id"] == started["session_id"]
    assert observation["dropped_bytes"] == 0
    assert observation["elapsed_seconds"] >= 0.0


def test_poll_reports_the_exit_code_and_stops_running(tools: Tools) -> None:
    started = _start(tools, "echo done-here; exit 7")

    _output, observation = _poll_until(
        tools, started["session_id"], lambda _text, obs: obs["exit_code"] is not None
    )

    assert observation["exit_code"] == 7
    assert observation["running"] is False


def test_kill_stops_a_running_session_and_reports_it(tools: Tools) -> None:
    started = _start(tools, "sleep 60")

    killed = tools.execute(ToolCall(tool="shell_kill", args={"session_id": started["session_id"]}))

    assert killed.exit_code == 0
    payload = _payload(killed)
    assert payload["session_id"] == started["session_id"]
    assert payload["running"] is False
    assert payload["exit_code"] is not None
    with pytest.raises(ChildProcessError):
        # The manager waited on the child, so it is reaped, not a zombie.
        os.waitpid(int(started["pid"]), os.WNOHANG)


def test_output_the_session_produced_survives_the_kill(tools: Tools) -> None:
    started = _start(tools, "echo before-kill; sleep 60")
    _poll_until(tools, started["session_id"], lambda text, _obs: "before-kill" in text)

    tools.execute(ToolCall(tool="shell_kill", args={"session_id": started["session_id"]}))
    after = _poll(tools, started["session_id"])

    assert after["running"] is False
    assert after["exit_code"] is not None


def test_tty_mode_gives_the_session_a_terminal(tools: Tools) -> None:
    started = _start(
        tools,
        "python3 -c 'import sys; print(\"isatty\", sys.stdout.isatty())'",
        tty=True,
    )

    output, _observation = _poll_until(
        tools, started["session_id"], lambda text, _obs: "isatty" in text
    )

    assert "isatty True" in output


def test_workdir_is_honoured(tmp_path: Path) -> None:
    # `workdir` goes through the file path policy (K2.24), so this `Tools` is
    # rooted at the directory the session is asked to run in.
    config = _sessions_config()
    config["files"] = {"allowed_roots": [str(tmp_path)]}
    instance = Tools(config=config, output_dir=str(tmp_path))
    try:
        started = _start(instance, "pwd", workdir=str(tmp_path))

        output, _observation = _poll_until(
            instance, started["session_id"], lambda text, _obs: str(tmp_path) in text
        )
    finally:
        instance.shutdown()

    assert str(tmp_path) in output


# --- the listing: recovering a lost session id ---


def test_poll_without_a_session_id_lists_sessions(tools: Tools) -> None:
    first = _start(tools, "sleep 60")
    second = _start(tools, "sleep 60")

    listing = _poll(tools)

    entries = {str(entry["session_id"]): entry for entry in listing["sessions"]}
    assert set(entries) == {first["session_id"], second["session_id"]}
    assert entries[first["session_id"]]["command"] == "sleep 60"
    assert entries[first["session_id"]]["running"] is True
    assert entries[first["session_id"]]["pid"] == first["pid"]


def test_listing_is_empty_and_starts_nothing_before_the_first_session(tools: Tools) -> None:
    assert _poll(tools) == {"sessions": []}


def test_unknown_session_id_points_at_the_listing(tools: Tools) -> None:
    for tool in ("shell_poll", "shell_write", "shell_kill"):
        args: dict[str, Any] = {"session_id": "deadbe"}
        if tool == "shell_write":
            args["input"] = "x\n"
        result = tools.execute(ToolCall(tool=tool, args=args))

        assert result.exit_code == 1
        assert "deadbe" in result.stderr
        assert "no session_id" in result.stderr


# --- limits and argument validation ---


def test_max_sessions_is_enforced_and_explained() -> None:
    limited = Tools(config=_sessions_config(max_sessions=1))
    try:
        _start(limited, "sleep 60")

        refused = limited.execute(ToolCall(tool="shell_start", args={"command": "sleep 60"}))

        assert refused.exit_code == 1
        assert "1 of 1" in refused.stderr
    finally:
        limited.shutdown()


def test_poll_pages_output_within_the_configured_budget() -> None:
    budgeted = Tools(config=_sessions_config(max_output_chars=10))
    try:
        started = _start(budgeted, "printf '0123456789abcdefghij'")

        first = _poll(budgeted, started["session_id"], wait_seconds=2)
        assert len(str(first["output"])) <= 10
        assert first["has_more"] is True

        rest, _observation = _poll_until(
            budgeted, started["session_id"], lambda text, _obs: "ghij" in text
        )
        # Nothing was dropped in the middle: the whole stream arrives, paged.
        assert (str(first["output"]) + rest).startswith("0123456789")
        assert "abcdefghij" in str(first["output"]) + rest
    finally:
        budgeted.shutdown()


def test_per_call_max_chars_overrides_the_configured_budget() -> None:
    budgeted = Tools(config=_sessions_config(max_output_chars=4))
    try:
        started = _start(budgeted, "printf '0123456789'")

        observation = _poll(budgeted, started["session_id"], wait_seconds=2, max_chars=10)

        assert observation["output"] == "0123456789"
    finally:
        budgeted.shutdown()


def test_max_chars_over_the_ceiling_is_clamped_with_a_notice(tools: Tools) -> None:
    started = _start(tools, "printf 'x'")

    result = tools.execute(
        ToolCall(
            tool="shell_poll",
            args={"session_id": started["session_id"], "wait_seconds": 2, "max_chars": 10**7},
        )
    )

    assert result.exit_code == 0
    assert "clamped to 100000" in result.stderr


def test_dropped_bytes_are_reported_when_the_ring_overflows() -> None:
    tiny = Tools(config=_sessions_config(session_buffer_bytes=1024))
    try:
        started = _start(tiny, "python3 -c 'import sys; sys.stdout.write(\"x\" * 200000)'")

        _output, observation = _poll_until(
            tiny,
            started["session_id"],
            lambda _text, obs: int(obs["dropped_bytes"]) > 0,
            timeout=15.0,
        )

        assert observation["dropped_bytes"] > 0
    finally:
        tiny.shutdown()


@pytest.mark.parametrize(
    ("tool", "args", "expected"),
    [
        ("shell_start", {}, "shell_start.command must be a non-empty string."),
        ("shell_start", {"command": "  "}, "shell_start.command must be a non-empty string."),
        (
            "shell_start",
            {"command": "true", "tty": "yes"},
            "shell_start.tty must be a boolean.",
        ),
        (
            "shell_start",
            {"command": "true", "workdir": "/nope/not/here"},
            "shell_start.workdir: Path is outside the allowed roots: '/nope/not/here'",
        ),
        (
            "shell_poll",
            {"session_id": "  "},
            "shell_poll.session_id must be a non-empty string, or omitted to list.",
        ),
        (
            "shell_poll",
            {"session_id": "abc", "max_chars": 0},
            "shell_poll.max_chars must be an integer between 1 and 100000.",
        ),
        (
            "shell_poll",
            {"session_id": "abc", "wait_seconds": -1},
            "shell_poll.wait_seconds must be a number greater than or equal to zero.",
        ),
        ("shell_write", {"input": "x"}, "shell_write.session_id must be a non-empty string."),
        ("shell_write", {"session_id": "abc"}, "shell_write.input must be a string."),
        ("shell_kill", {}, "shell_kill.session_id must be a non-empty string."),
    ],
)
def test_argument_validation(
    tools: Tools,
    tool: str,
    args: dict[str, Any],
    expected: str,
) -> None:
    result = tools.execute(ToolCall(tool=tool, args=args))

    assert result.exit_code == 1
    assert result.stderr == expected
    assert result.stdout == ""


def test_write_payload_is_capped(tools: Tools) -> None:
    started = _start(tools, "cat")

    result = tools.execute(
        ToolCall(
            tool="shell_write",
            args={"session_id": started["session_id"], "input": "x" * 4097},
        )
    )

    assert result.exit_code == 1
    assert "over the 4096 limit" in result.stderr


def test_write_to_a_finished_session_is_an_error(tools: Tools) -> None:
    started = _start(tools, "exit 0")
    _poll_until(tools, started["session_id"], lambda _text, obs: obs["exit_code"] is not None)

    result = tools.execute(
        ToolCall(
            tool="shell_write",
            args={"session_id": started["session_id"], "input": "too late\n"},
        )
    )

    assert result.exit_code == 1
    assert "already exited" in result.stderr


def test_wait_seconds_returns_early_when_the_session_exits(tools: Tools) -> None:
    started = _start(tools, "exit 0")

    began = time.monotonic()
    observation = _poll(tools, started["session_id"], wait_seconds=999)
    elapsed = time.monotonic() - began

    # 999 is clamped to the 30s ceiling, and the exit ends the wait long before it.
    assert observation["exit_code"] == 0
    assert elapsed < 10.0


def test_configured_limits_reach_the_manager() -> None:
    configured = Tools(config=_sessions_config(max_sessions=2, session_max_seconds=5))
    try:
        assert configured._configured_max_sessions() == 2
        assert configured._configured_session_max_seconds() == 5.0
        # A guest config predating these keys omits them: defaults, not a crash.
        default = Tools(config=_sessions_config())
        assert default._configured_max_sessions() == DEFAULT_SHELL_MAX_SESSIONS
        assert default._configured_session_buffer_bytes() == DEFAULT_SHELL_SESSION_BUFFER_BYTES
        assert default._configured_session_max_seconds() == float(DEFAULT_SHELL_SESSION_MAX_SECONDS)
        # Below the manager's own floor the ring is raised, never refused.
        floored = Tools(config=_sessions_config(session_buffer_bytes=1))
        assert floored._configured_session_buffer_bytes() == 1024
    finally:
        configured.shutdown()


# --- task-end cleanup and per-Tools ownership ---


def test_reset_task_state_kills_and_forgets_every_session(tools: Tools) -> None:
    """`Agent` already calls this at task start and on stop, so this is the cleanup."""
    started = _start(tools, "sleep 60")
    pid = int(started["pid"])

    tools.reset_task_state("next-task")

    assert _poll(tools) == {"sessions": []}
    with pytest.raises(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)
    stale = tools.execute(ToolCall(tool="shell_poll", args={"session_id": started["session_id"]}))
    assert stale.exit_code == 1


def test_two_tools_instances_own_separate_sessions() -> None:
    """A subagent builds its own `Tools`, so a parent's session is invisible to it."""
    parent = Tools(config=_sessions_config())
    child = Tools(config=_sessions_config())
    try:
        started = _start(parent, "sleep 60")

        assert _poll(child) == {"sessions": []}
        assert [entry["session_id"] for entry in _poll(parent)["sessions"]] == [
            started["session_id"]
        ]

        for tool in ("shell_poll", "shell_kill"):
            refused = child.execute(ToolCall(tool=tool, args={"session_id": started["session_id"]}))
            assert refused.exit_code == 1
            assert "No background session" in refused.stderr

        # And the parent's session is untouched by the child's attempts.
        assert _poll(parent, started["session_id"])["running"] is True
    finally:
        parent.shutdown()
        child.shutdown()


def test_shutdown_kills_sessions_and_is_idempotent() -> None:
    instance = Tools(config=_sessions_config())
    started = _start(instance, "sleep 60")

    instance.shutdown()
    instance.shutdown()

    with pytest.raises(ChildProcessError):
        os.waitpid(int(started["pid"]), os.WNOHANG)


# --- Yolo loop integration: the whole cycle through a real agent ---


class _SessionScriptLLM:
    """An `LLMRuntime` that reads the live session id back out of its own prompt.

    A fully pre-scripted decision list cannot drive these tools: the `session_id`
    only exists once `shell_start` has run. This fake therefore takes decisions as
    templates and substitutes the most recent id it has seen in an observation,
    which is exactly the round trip the model has to make.
    """

    def __init__(self, decisions: list[Any]) -> None:
        self._decisions = decisions
        self.session_ids: list[str] = []

    def complete(
        self,
        messages: list[dict[str, Any]],
        action_schema: dict[str, Any] | list[dict[str, Any]] | None = None,
    ) -> Any:
        del action_schema
        # The observation reaches the prompt as JSON inside a JSON string, so the
        # quoting around the id is escaped an unhelpful number of times.
        rendered = json.dumps(messages)
        found = re.findall(r'session_id[\\":\s]*([0-9a-f]{4,12})', rendered)
        if found:
            self.session_ids.append(found[-1])
        if not self._decisions:
            raise AssertionError("_SessionScriptLLM exhausted decisions.")
        decision = self._decisions.pop(0)
        session_id = self.session_ids[-1] if self.session_ids else ""
        return decision(session_id)

    def count_tokens(self, messages: list[dict[str, Any]]) -> int:
        del messages
        return 1


def _plan_response(steps: str) -> Any:
    return lambda _session_id: LLMResponse(
        text=json.dumps({"goal": "g", "steps": [steps], "referenced_skills": []}),
        action=None,
        usage=None,
    )


def _tool_response(tool: str, **args: Any) -> Any:
    def build(session_id: str) -> LLMResponse:
        resolved = {
            key: (session_id if value == "<session>" else value) for key, value in args.items()
        }
        return LLMResponse(text="", action=ToolCall(tool=tool, args=resolved), usage=None)

    return build


def _session_agent_config() -> dict[str, Any]:
    return {
        "llm": {"model": "fake/model", "api_key": "fake-key"},
        "tools": {SHELL_SESSIONS_TOGGLE: True},
    }


def _run_agent_task(
    llm: _SessionScriptLLM,
    tmp_path: Any,
    *,
    config: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], Tools]:
    """Run one task through a real `Agent`, then stop it, and return its `Tools`.

    `run_forever` plus a `stop` while idle is the lifecycle whose cleanup this
    exercises: `Agent` calls `Tools.reset_task_state()` at task start and on stop.
    """
    built: list[Tools] = []

    class _RecordingTools(Tools):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            built.append(self)

    host_transport, agent_transport = InProcessTransport.pair()
    with patch.object(agent_module, "Tools", _RecordingTools):
        agent = Agent(
            transport=agent_transport,
            skills_dir=str(Path(__file__).resolve().parents[1] / "skills"),
            agent_config=config or _session_agent_config(),
            output_dir=str(tmp_path / "output"),
            llm_runtime=llm,  # type: ignore[arg-type]
        )
    thread = threading.Thread(target=agent.run_forever, daemon=True)
    thread.start()
    try:
        host_transport.send(
            {
                "type": "task",
                "text": "drive a background session",
                "session_id": "sess-sessions",
                "approval_mode": "auto",
            }
        )
        events: list[dict[str, Any]] = []
        while True:
            event = host_transport.receive(timeout_seconds=20.0)
            assert event is not None, f"Timed out waiting for events; got {events!r}"
            events.append(event)
            if event["type"] == "done":
                break
        host_transport.send({"type": "stop"})
        thread.join(timeout=10.0)
        assert not thread.is_alive()
    finally:
        host_transport.close()
        agent_transport.close()
    assert len(built) == 1
    return events, built[0]


def test_agent_loop_drives_a_session_and_leaves_nothing_behind(tmp_path: Any) -> None:
    """start -> write -> poll -> kill -> agent_done, then no session survives."""
    llm = _SessionScriptLLM(
        [
            _plan_response("talk to a background process"),
            _tool_response("shell_start", command=UPPERCASE_LINE),
            _tool_response("shell_write", session_id="<session>", input="hello\n"),
            _tool_response("shell_poll", session_id="<session>", wait_seconds=5),
            _tool_response("shell_poll", session_id="<session>", wait_seconds=5),
            _tool_response("shell_kill", session_id="<session>"),
            _tool_response("agent_done", reply="talked to the session"),
        ]
    )

    events, tools = _run_agent_task(llm, tmp_path)

    actions = [event for event in events if event["type"] == "action"]
    assert [action["tool"] for action in actions] == [
        "shell_start",
        "shell_write",
        "shell_poll",
        "shell_poll",
        "shell_kill",
    ]
    for action in actions:
        assert action["result"]["exit_code"] == 0, action

    started = json.loads(actions[0]["result"]["stdout"].split("\n")[1])
    polled = "".join(str(action["result"]["stdout"]) for action in actions[2:4])
    assert "HELLO" in polled
    assert events[-1]["success"] is True

    # Task end: the manager is empty and the child has been reaped.
    listing = tools.execute(ToolCall(tool="shell_poll", args={}))
    assert _payload(listing) == {"sessions": []}
    with pytest.raises(ChildProcessError):
        os.waitpid(int(started["pid"]), os.WNOHANG)


def test_agent_action_surface_omits_the_session_tools_when_off(tmp_path: Any) -> None:
    llm = _SessionScriptLLM(
        [
            _plan_response("do nothing much"),
            _tool_response("agent_done", reply="nothing to do"),
        ]
    )
    config = _session_agent_config()
    config["tools"] = {SHELL_SESSIONS_TOGGLE: False}

    events, tools = _run_agent_task(llm, tmp_path, config=config)

    assert events[-1]["type"] == "done"
    assert set(tools.list_enabled()).isdisjoint(SHELL_SESSION_TOOL_NAMES)
    surface = {schema["name"] for schema in tools.schema()}
    assert surface.isdisjoint(SHELL_SESSION_TOOL_NAMES)
