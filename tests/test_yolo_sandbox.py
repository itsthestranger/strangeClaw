"""Tests for YoloSandbox."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from agent.llm_types import LLMResponse, ToolCall
from agent.tools import Tools
from config import load_config
from sandbox import yolo
from sandbox.yolo import YoloSandbox


class ScriptedLLM:
    """Deterministic LLM used for sandbox tests."""

    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = responses

    def complete(
        self,
        messages: list[dict[str, Any]],
        action_schema: dict[str, Any] | list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        del messages
        del action_schema
        if not self._responses:
            raise AssertionError("ScriptedLLM exhausted responses.")
        return self._responses.pop(0)

    def count_tokens(self, messages: list[dict[str, Any]]) -> int:
        del messages
        return 1


def _skills_root() -> Path:
    return Path(__file__).resolve().parents[1] / "skills"


def _task_event(*, approval_mode: str) -> dict[str, Any]:
    return {
        "type": "task",
        "text": "say hello",
        "session_id": "sess-1",
        "approval_mode": approval_mode,
    }


def test_yolo_sandbox_runs_agent_and_exchanges_events() -> None:
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["do it"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(
                    tool="agent_done",
                    args={"reply": "hello"},
                ),
                usage=None,
            ),
        ]
    )
    sandbox = YoloSandbox(
        skills_dir=str(_skills_root()),
        llm_runtime=scripted_llm,
        agent_config={"llm": {"model": "fake/model", "api_key": "fake-key"}},
    )
    sandbox.run(_task_event(approval_mode="auto"))

    first = sandbox.receive(timeout_seconds=2.0)
    assert first is not None
    assert first["type"] == "message"
    assert first["role"] == "plan"

    done = sandbox.receive(timeout_seconds=2.0)
    assert done is not None
    assert done["type"] == "done"
    assert done["reply"] == "hello"

    sandbox.stop()


def test_yolo_sandbox_receive_returns_none_on_timeout() -> None:
    scripted_llm = ScriptedLLM(
        responses=[LLMResponse(text='{"steps":["wait"]}', action=None, usage=None)]
    )
    sandbox = YoloSandbox(
        skills_dir=str(_skills_root()),
        llm_runtime=scripted_llm,
        agent_config={"llm": {"model": "fake/model", "api_key": "fake-key"}},
    )
    sandbox.run(_task_event(approval_mode="review"))

    plan = sandbox.receive(timeout_seconds=2.0)
    assert plan is not None
    assert plan["type"] == "message"
    assert plan["role"] == "plan"

    timeout_event = sandbox.receive(timeout_seconds=0.2)
    assert timeout_event is None

    sandbox.stop()


def test_yolo_sandbox_lifecycle_send_task_starts_fresh_runtime() -> None:
    scripted_llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["first"]}', action=None, usage=None),
            LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": "one"})),
            LLMResponse(text='{"steps":["second"]}', action=None, usage=None),
            LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": "two"})),
        ]
    )
    sandbox = YoloSandbox(
        skills_dir=str(_skills_root()),
        llm_runtime=scripted_llm,
        agent_config={"llm": {"model": "fake/model", "api_key": "fake-key"}},
    )

    assert sandbox.is_running() is False
    sandbox.start()
    assert sandbox.is_running() is True

    sandbox.send_task(_task_event(approval_mode="auto"))
    assert sandbox.receive(timeout_seconds=2.0)["role"] == "plan"  # type: ignore[index]
    done_one = sandbox.receive(timeout_seconds=2.0)
    assert done_one is not None
    assert done_one["reply"] == "one"
    assert sandbox.is_running() is True

    sandbox.send_task({**_task_event(approval_mode="auto"), "text": "say bye"})
    assert sandbox.receive(timeout_seconds=2.0)["role"] == "plan"  # type: ignore[index]
    done_two = sandbox.receive(timeout_seconds=2.0)
    assert done_two is not None
    assert done_two["reply"] == "two"

    sandbox.stop()
    sandbox.stop()
    assert sandbox.is_running() is False


def test_yolo_sandbox_stop_after_start_without_task_marks_not_running() -> None:
    sandbox = YoloSandbox(
        skills_dir=str(_skills_root()),
        llm_runtime=ScriptedLLM([]),
        agent_config={"llm": {"model": "fake/model", "api_key": "fake-key"}},
    )

    assert sandbox.is_running() is False
    sandbox.start()
    assert sandbox.is_running() is True

    sandbox.stop()
    assert sandbox.is_running() is False


# --- per-session outputs directory and file roots ---


class _CapturingAgent:
    """Stands in for `Agent` so a test can see the arguments it was built with."""

    last_kwargs: dict[str, Any] = {}

    def __init__(self, **kwargs: Any) -> None:
        type(self).last_kwargs = dict(kwargs)

    def run(self) -> None:
        return None


def _yolo_config(**extra: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "mode": "yolo",
        "llm": {"model": "fake/model", "api_key": "fake-key"},
    }
    config.update(extra)
    return config


def _capture_agent_kwargs(
    monkeypatch: pytest.MonkeyPatch,
    *,
    agent_config: dict[str, Any],
    session_id: str | None,
    task_session_id: str = "sess-1",
    output_dir: str | None = None,
) -> dict[str, Any]:
    monkeypatch.setattr(yolo, "Agent", _CapturingAgent)
    sandbox = YoloSandbox(
        skills_dir=str(_skills_root()),
        llm_runtime=ScriptedLLM([]),
        agent_config=agent_config,
        output_dir=output_dir,
    )
    sandbox.start(session_id=session_id)
    task = _task_event(approval_mode="auto")
    task["session_id"] = task_session_id
    sandbox.send_task(task)
    sandbox.stop()
    return dict(_CapturingAgent.last_kwargs)


def test_yolo_sandbox_gives_the_agent_a_per_session_outputs_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owed defect: the outputs directory was the literal `/output`."""
    monkeypatch.setenv("HOME", str(tmp_path))

    kwargs = _capture_agent_kwargs(monkeypatch, agent_config=_yolo_config(), session_id="sess-out")

    expected = tmp_path / ".strangeclaw" / "sessions" / "sess-out" / "outputs"
    assert kwargs["output_dir"] == str(expected)
    assert expected.is_dir()


def test_yolo_sandbox_falls_back_to_the_task_session_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run()` skips `start(session_id=...)`, so the task event names the session."""
    monkeypatch.setenv("HOME", str(tmp_path))

    kwargs = _capture_agent_kwargs(
        monkeypatch,
        agent_config=_yolo_config(),
        session_id=None,
        task_session_id="sess-from-task",
    )

    assert kwargs["output_dir"] == str(
        tmp_path / ".strangeclaw" / "sessions" / "sess-from-task" / "outputs"
    )


@pytest.mark.parametrize("session_id", [None, "not/a/session/id"])
def test_yolo_sandbox_uses_a_named_fallback_session_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_id: str | None
) -> None:
    """No usable session id still yields a real directory, never `/output`.

    The event protocol requires a `session_id` on a task, so neither case arises
    on the normal path; the resolver is asked directly rather than through a task
    the transport would reject.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    sandbox = YoloSandbox(
        skills_dir=str(_skills_root()),
        llm_runtime=ScriptedLLM([]),
        agent_config=_yolo_config(),
    )
    sandbox.start(session_id=session_id)

    resolved = sandbox._resolve_output_dir({"type": "task", "text": "hi"})

    assert resolved == str(
        tmp_path / ".strangeclaw" / "sessions" / yolo.FALLBACK_SESSION_ID / "outputs"
    )
    assert Path(resolved).is_dir()


def test_yolo_sandbox_honours_an_explicit_output_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    explicit = tmp_path / "explicit-outputs"

    kwargs = _capture_agent_kwargs(
        monkeypatch,
        agent_config=_yolo_config(),
        session_id="sess-out",
        output_dir=str(explicit),
    )

    assert kwargs["output_dir"] == str(explicit)


def test_yolo_agent_config_carries_absolute_roots_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Yolo `allowed_roots: ["~", "./work"]` resolves on the host, tilde and all.

    The config the Agent (and so `Tools`) is handed must hold absolute paths only:
    the policy refuses a leading `~` outright, so a tilde that survived config load
    would silently cost the agent a root it was configured to have.
    """
    home = tmp_path / "home"
    home.mkdir()
    cwd = tmp_path / "cwd"
    (cwd / "work").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(cwd)

    raw = {
        "mode": "yolo",
        "adapters": {"enabled": ["cli"]},
        "approval_mode": "auto",
        "llm": {
            "model": "fake/model",
            "api_key": "fake-key",
            "max_tokens": 1024,
            "temperature": 0.2,
        },
        "context": {"token_budget": 4000, "summary_threshold": 10},
        "loop": {"max_iterations": 50},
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
        "files": {"allowed_roots": ["~", "./work"]},
    }
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    loaded = load_config(config_path)

    kwargs = _capture_agent_kwargs(monkeypatch, agent_config=loaded, session_id="sess-roots")

    handed = kwargs["agent_config"]
    assert handed["files"]["allowed_roots"] == [str(home), str(cwd / "work")]
    assert all(root.startswith("/") for root in handed["files"]["allowed_roots"])
    assert "~" not in yaml.safe_dump(handed["files"])

    # And the roots the file tools actually build from that config.
    tools = Tools(config=handed, output_dir=kwargs["output_dir"])
    files = tools.files_config
    assert files is not None
    assert files.allowed_roots == (home, cwd / "work")
    # The outputs directory sits under the expanded `~`, so it is already writable.
    outputs = Path(kwargs["output_dir"])
    assert isinstance(files.policy.resolve_for_write(str(outputs / "report.md")), Path)


def test_yolo_outputs_dir_is_added_as_a_root_when_no_configured_root_covers_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    work = tmp_path / "work"
    work.mkdir()
    outputs = tmp_path / "session-outputs"

    tools = Tools(
        config={"mode": "yolo", "files": {"allowed_roots": [str(work)]}},
        output_dir=str(outputs),
    )

    files = tools.files_config
    assert files is not None
    assert files.allowed_roots == (work, outputs)
