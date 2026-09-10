"""Regression tests for tool-output truncation and spill (K1.7, absorbing D7).

Two separate defects are pinned here.

**The knob that lied (`D7`).** `context.max_output_chars` was a required config
field, validated by `config.py`, defaulted twice in `sandbox/fire.py`, shipped to
the guest over MMDS, and carried in three test fixtures — and read by no code at
all. The shell tool truncated at a hardcoded `_OUTPUT_CHUNK_SIZE = 4000`, so
setting the key to `20` (or to `2_000_000`) changed nothing whatsoever. An
operator turning that dial got silence, not an error. The cap now lives at
`shell.max_output_chars`, which the shell tool actually reads; the old key is
accepted for one release, warns, and maps onto the new one instead of being
quietly ignored.

**The unrecoverable middle cut.** The old truncation was
`text[:4000] + "...[truncated N chars]..." + text[-4000:]`: character-counted,
line-blind, byte-blind, and — worst — terminal. A 4 MB build log came back with
its middle gone and *no way to get it back*: no file, no offsets, no command to
run. The agent could not even tell whether what it lost was the compiler error it
was looking for. Truncation now states what was cut in lines, bytes and chars,
the untruncated stream is spilled to `<output_dir>/.logs/<task>-<n>.{out,err}`
inside the sandbox, and the notice names that path so the next `shell` call can
`sed`/`grep`/`wc` it. Those spill files are scratch: they are cleared at task
start and on stop, and excluded from the `done.files` export so a multi-megabyte
log never rides out of the sandbox as a deliverable.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

import pytest

from agent.llm_types import LLMResponse, ToolCall
from agent.tools import Tools
from agent.transport import InProcessTransport
from config import load_config
from tests.conftest import AgentFactory
from tests.fakes import ScriptedLLM

# Comfortably over the 8000-char default, and over any single read buffer, so the
# spill path is exercised on a stream that truly cannot be shown inline.
_MEGABYTES = 3
_BIG_OUTPUT_COMMAND = f"python -c \"print('x' * {_MEGABYTES * 1024 * 1024})\""


def _collect_until_done(host_transport: InProcessTransport) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    while True:
        event = host_transport.receive(timeout_seconds=5.0)
        assert event is not None, "Timed out waiting for agent event."
        events.append(event)
        if event["type"] == "done":
            return events


def test_multimegabyte_output_is_truncated_spilled_and_retrievable(tmp_path: Path) -> None:
    """The whole affordance, end to end: cut, notice, spill, and read it back."""
    tools = Tools(config={}, output_dir=str(tmp_path))
    tools.reset_task_state("sess-1")

    result = tools.execute(ToolCall(tool="shell", args={"command": _BIG_OUTPUT_COMMAND}))

    total_chars = _MEGABYTES * 1024 * 1024 + 1
    assert result.exit_code == 0
    # Head *and* tail survive: an error at the end of a build log is the half
    # that matters, and the old head-only style would have dropped it.
    assert result.stdout.startswith("x" * 4000)
    assert result.stdout.rstrip("\n").endswith("x" * 3000)
    assert len(result.stdout) < 9000
    assert f"of {total_chars} chars" in result.stdout
    assert "omitted." in result.stdout

    spill_path = result.full_stdout_path
    assert spill_path == str(tmp_path / ".logs" / "sess-1-1.out")
    assert spill_path in result.stdout

    # The notice is actionable: a following shell call reads the spilled stream.
    follow_up = tools.execute(ToolCall(tool="shell", args={"command": f"wc -c < {spill_path}"}))
    assert follow_up.exit_code == 0
    assert follow_up.stdout.strip() == str(total_chars)


def test_spill_files_are_scoped_per_task_and_cleared_on_reset(tmp_path: Path) -> None:
    tools = Tools(config={"shell": {"max_output_chars": 40}}, output_dir=str(tmp_path))
    spill_dir = tmp_path / ".logs"

    tools.reset_task_state("sess-1")
    first = tools.execute(ToolCall(tool="shell", args={"command": "python -c \"print('a'*400)\""}))
    second = tools.execute(ToolCall(tool="shell", args={"command": "python -c \"print('b'*400)\""}))
    assert first.full_stdout_path == str(spill_dir / "sess-1-1.out")
    assert second.full_stdout_path == str(spill_dir / "sess-1-2.out")

    tools.reset_task_state("sess-2")

    assert list(spill_dir.iterdir()) == []
    third = tools.execute(ToolCall(tool="shell", args={"command": "python -c \"print('c'*400)\""}))
    assert third.full_stdout_path == str(spill_dir / "sess-2-1.out")


def test_stderr_is_spilled_separately_from_stdout(tmp_path: Path) -> None:
    tools = Tools(config={"shell": {"max_output_chars": 40}}, output_dir=str(tmp_path))
    tools.reset_task_state("sess-1")

    result = tools.execute(
        ToolCall(
            tool="shell",
            args={"command": "python -c \"import sys; sys.stderr.write('e'*400)\""},
        )
    )

    assert result.full_stdout_path is None
    assert result.full_stderr_path == str(tmp_path / ".logs" / "sess-1-1.err")
    assert Path(result.full_stderr_path).read_text(encoding="utf-8") == "e" * 400


def test_per_call_max_output_chars_overrides_and_clamps(tmp_path: Path) -> None:
    tools = Tools(config={"shell": {"max_output_chars": 40}}, output_dir=str(tmp_path))
    command = "python -c \"print('d' * 500)\""

    raised = tools.execute(
        ToolCall(tool="shell", args={"command": command, "max_output_chars": 600})
    )
    lowered = tools.execute(
        ToolCall(tool="shell", args={"command": command, "max_output_chars": 30})
    )
    clamped = tools.execute(
        ToolCall(tool="shell", args={"command": command, "max_output_chars": 10_000_000})
    )
    rejected = tools.execute(
        ToolCall(tool="shell", args={"command": command, "max_output_chars": 4.5})
    )

    assert raised.stdout == "d" * 500 + "\n"
    assert "[Showing first 15 and last 15 of 501 chars" in lowered.stdout
    assert clamped.stdout == "d" * 500 + "\n"
    assert "clamped to 100000" in clamped.stderr
    assert rejected.exit_code == 1
    assert "must be an integer between 1 and 100000" in rejected.stderr


def test_deprecated_context_max_output_chars_warns_and_reaches_the_shell_tool(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """`context.max_output_chars: 20` no longer silently does nothing (D7)."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "\n".join(
            [
                "mode: yolo",
                "adapters:",
                "  enabled: [cli]",
                "approval_mode: review",
                "llm:",
                "  model: fake/model",
                "  api_key: fake-key",
                "  max_tokens: 4096",
                "  temperature: 0.2",
                "context:",
                "  token_budget: 4000",
                "  summary_threshold: 10",
                "  max_output_chars: 20",
                "loop:",
                "  max_iterations: 50",
                "firecracker:",
                "  binary: /usr/local/bin/firecracker",
                "  kernel: ./firecracker/kernel/vmlinux",
                "  rootfs: ./firecracker/rootfs/agent.ext4",
                "  vcpu: 1",
                "  mem_mb: 512",
                "  host_iface: null",
                "  boot_timeout: 30",
                "  tap_subnet_base: 172.16.0.0",
                "telegram:",
                "  token: ''",
            ]
        ),
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger="config"):
        loaded = load_config(config_path)

    assert loaded["shell"]["max_output_chars"] == 20
    assert any(
        "context.max_output_chars is deprecated" in record.message for record in caplog.records
    )

    # And the mapped value is the one the tool actually enforces.
    tools = Tools(config=loaded, output_dir=str(tmp_path))
    result = tools.execute(ToolCall(tool="shell", args={"command": "python -c \"print('e'*500)\""}))
    assert "[Showing first 10 and last 10 of 501 chars" in result.stdout


def test_shell_env_refuses_credential_shaped_names_but_passes_ordinary_ones(
    tmp_path: Path,
) -> None:
    tools = Tools(config={}, output_dir=str(tmp_path))

    refused = tools.execute(
        ToolCall(tool="shell", args={"command": "env", "env": {"AWS_SECRET_ACCESS_KEY": "x"}})
    )
    allowed = tools.execute(
        ToolCall(tool="shell", args={"command": 'printf "$FOO"', "env": {"FOO": "bar"}})
    )

    assert refused.exit_code == 1
    assert "AWS_SECRET_ACCESS_KEY" in refused.stderr
    assert "shell.env_denylist" in refused.stderr
    assert allowed.exit_code == 0
    assert allowed.stdout == "bar"


def test_shell_workdir_sets_cwd_and_a_missing_directory_is_refused(tmp_path: Path) -> None:
    workdir = tmp_path / "project"
    workdir.mkdir()
    # `workdir` goes through the file path policy (K2.24), so the directory has
    # to sit inside an allowed root for this K1.7 behaviour to be reachable.
    tools = Tools(config={"files": {"allowed_roots": [str(tmp_path)]}}, output_dir=str(tmp_path))

    ran = tools.execute(ToolCall(tool="shell", args={"command": "pwd", "workdir": str(workdir)}))
    refused = tools.execute(
        ToolCall(tool="shell", args={"command": "pwd", "workdir": str(tmp_path / "absent")})
    )

    assert ran.stdout.strip() == str(workdir.resolve())
    assert refused.exit_code == 1
    assert "shell.workdir does not exist" in refused.stderr


def test_spilled_output_is_absent_from_done_files(tmp_path: Path, make_agent: AgentFactory) -> None:
    """A multi-megabyte spill must never ride out of the sandbox on `done.files`."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["overflow the output budget"]}', action=None),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="shell",
                    args={
                        "command": (f"{_BIG_OUTPUT_COMMAND}; printf kept > deliverable.txt"),
                        "workdir": str(output_dir),
                    },
                ),
            ),
            LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": "done"})),
        ]
    )
    agent, host_transport = make_agent(
        llm=scripted_llm,
        # `workdir` goes through the file path policy (K2.24), so the output
        # directory the command runs in has to be an allowed root.
        config_overrides={"files": {"allowed_roots": [str(output_dir)]}},
        output_dir=str(output_dir),
        max_iterations=5,
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(
        {
            "type": "task",
            "text": "produce a lot of output",
            "session_id": "sess-spill",
            "approval_mode": "auto",
        }
    )
    events = _collect_until_done(host_transport)
    worker.join(timeout=5.0)

    shell_action = next(
        event for event in events if event["type"] == "action" and event["tool"] == "shell"
    )
    spill_path = shell_action["result"]["full_stdout_path"]
    assert spill_path == str(output_dir / ".logs" / "sess-spill-1.out")
    # Spill files are per-task scratch: the model can `grep` them while the task
    # runs, and the run's task-end reset removes them along with any background
    # sessions, the same as the persistent loop does on `stop`.
    assert not Path(spill_path).exists()

    done = events[-1]
    exported = {entry["path"] for entry in done["files"]}
    assert exported == {"deliverable.txt"}
    assert not any(path.startswith(".logs") for path in exported)
