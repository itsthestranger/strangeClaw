"""Guards the native tool-calling probe's outcome against being invisible on the host.

Defect (backlog task K2.41): the probe logs the mode it resolved at INFO and
every fallback to schema-in-prompt at WARNING. The host process never
configured logging -- only the guest agent calls `logging.basicConfig` -- so
Python's last-resort handler printed WARNING and above and nothing else. In a
real release-gate run the operator saw no probe line at all: the success line,
the one piece of evidence the gate checklist asks for about which mode the
session used, never reached the terminal, and "no warning appeared" was all
that was left to go on.

These tests pin the host-side setup: with it, a successful probe prints
`native tool-calling probe: mode=...` to stderr exactly once and a fallback
prints its warning exactly once (not a second time through the last-resort
handler), INFO records from every other logger stay hidden, and calling the
setup again does not duplicate lines. Logging state is restored after each test.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Iterator
from typing import Any

import pytest

import main
from agent.llm import PROBE_LOGGER_NAME, _ProbeStderrHandler, configure_probe_logging
from tests.fake_provider import (
    FakeProviderServer,
    error_response,
    text_response,
    tool_call_response,
)

ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"tool": {"type": "string"}, "args": {"type": "object"}},
    "required": ["tool", "args"],
    "additionalProperties": False,
}

PROMPT_MODE_ACTION = '{"tool": "shell", "args": {"command": "printf x"}}'


def _messages() -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": "You are a test agent."},
        {"role": "user", "content": "do the thing"},
    ]


@pytest.fixture
def host_logging() -> Iterator[None]:
    """Run the host logging setup, then put the probe logger back as it was."""
    logger = logging.getLogger(PROBE_LOGGER_NAME)
    saved_handlers = list(logger.handlers)
    saved_level = logger.level
    saved_propagate = logger.propagate
    logger.handlers = [h for h in saved_handlers if not isinstance(h, _ProbeStderrHandler)]
    logger.setLevel(logging.NOTSET)
    configure_probe_logging()
    try:
        yield
    finally:
        logger.handlers = saved_handlers
        logger.setLevel(saved_level)
        logger.propagate = saved_propagate


def _stderr_lines(capsys: pytest.CaptureFixture[str]) -> list[str]:
    return [line for line in capsys.readouterr().err.splitlines() if line.strip()]


def test_successful_probe_prints_the_resolved_mode_once(
    fake_provider: FakeProviderServer,
    host_logging: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_provider.script(
        [
            tool_call_response("submit_tool_call", {"tool": "probe", "args": {}}),
            tool_call_response("shell", {"command": "printf probed"}),
        ]
    )
    client = fake_provider.client(native_probe=True)

    client.complete(_messages(), ACTION_SCHEMA)
    # A second request reuses the cached mode and must not announce it again.
    fake_provider.script([tool_call_response("shell", {"command": "printf again"})])
    client.complete(_messages(), ACTION_SCHEMA)

    lines = [line for line in _stderr_lines(capsys) if "native tool-calling probe" in line]
    assert lines == ["native tool-calling probe: mode=auto"]


def test_fallback_warning_is_printed_exactly_once(
    fake_provider: FakeProviderServer,
    host_logging: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_provider.script(
        [
            error_response(404, "No endpoints found that support tool use"),
            text_response(PROMPT_MODE_ACTION),
        ]
    )
    client = fake_provider.client(native_probe=True, native_fallback_to_prompt=True)

    client.complete(_messages(), ACTION_SCHEMA)

    lines = [line for line in _stderr_lines(capsys) if "native tool-calling probe" in line]
    assert len(lines) == 1
    assert lines[0].startswith("native tool-calling probe: mode=prompt, falling back")
    assert "No endpoints found that support tool use" in lines[0]


def test_info_records_from_other_loggers_stay_hidden(
    fake_provider: FakeProviderServer,
    host_logging: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    logging.getLogger("LiteLLM").info("litellm chatter")
    logging.getLogger("httpx").info("httpx chatter")
    logging.getLogger("coordinator").info("coordinator chatter")
    logging.getLogger("agent.llm").info("agent.llm chatter")

    # The real client logs its own per-client INFO lines on agent.llm too.
    fake_provider.script(
        [
            tool_call_response("submit_tool_call", {"tool": "probe", "args": {}}),
            tool_call_response("shell", {"command": "printf probed"}),
        ]
    )
    fake_provider.client(native_probe=True).complete(_messages(), ACTION_SCHEMA)

    err = capsys.readouterr().err
    assert "chatter" not in err
    assert "parallel_tool_calls" not in err
    assert "native tool-calling probe: mode=auto" in err


def test_configuring_twice_does_not_duplicate_lines(
    fake_provider: FakeProviderServer,
    host_logging: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_probe_logging()
    configure_probe_logging()
    probe_logger = logging.getLogger(PROBE_LOGGER_NAME)
    assert sum(isinstance(h, _ProbeStderrHandler) for h in probe_logger.handlers) == 1

    fake_provider.script(
        [
            tool_call_response("submit_tool_call", {"tool": "probe", "args": {}}),
            tool_call_response("shell", {"command": "printf probed"}),
        ]
    )
    fake_provider.client(native_probe=True).complete(_messages(), ACTION_SCHEMA)

    lines = [line for line in _stderr_lines(capsys) if "native tool-calling probe" in line]
    assert lines == ["native tool-calling probe: mode=auto"]


def test_host_entrypoint_sets_the_probe_logging_up() -> None:
    """`main.main` sets the probe logging up, so the host wiring stays defended."""
    assert main.configure_probe_logging is configure_probe_logging
    assert "configure_probe_logging()" in inspect.getsource(main.main)
