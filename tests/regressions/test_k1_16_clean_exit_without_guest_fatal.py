"""Regression tests for a clean Fire exit not being reported as a guest crash (K1.16).

Seen on the K1 release-gate run: `/exit` on an idle persistent session printed
`=== STRANGECLAW GUEST FATAL ===` to the guest console. The coordinator drops a
session's worker when its task completes, so nothing sent the guest a `stop`;
`FireSandbox.stop()` closed the vsock first, the guest's blocking idle receive
raised, and the entrypoint's last-resort handler reported a crash. That marker
is the operator's only crash signal from inside the VM, so it must not fire on
every clean exit. Two behaviours are defended, either of which alone closes it:

1. `FireSandbox.stop()` sends `stop` over the vsock and gives the guest a grace
   period to leave before the connection is closed. A send that fails (guest
   already gone) must not stall or break the rest of teardown.
2. The guest treats a transport closed while idle as a clean exit and returns
   from `run_forever`; a transport failure during a task still propagates so a
   real crash keeps its marker.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent.agent import Agent
from sandbox.fire import FireSandbox
from tests.fakes import ScriptedLLM
from tests.test_fire import (
    _agent_config,
    _build_allocation,
    _build_firecracker_config,
    _CopyingCommandRunner,
    _FakeApiFactory,
    _FakeCidManager,
    _FakeConnectedSocket,
    _FakeIptablesManager,
    _FakePopenFactory,
    _FakeSocketFactory,
    _FakeTapManager,
)


class _OrderCheckingSocket(_FakeConnectedSocket):
    """Fails the test if anything is sent after the connection was closed."""

    def sendall(self, payload: bytes) -> None:
        assert not self.closed, "payload sent on a closed vsock connection"
        super().sendall(payload)


class _SendFailsSocket(_FakeConnectedSocket):
    def sendall(self, payload: bytes) -> None:
        if b"CONNECT" in payload:
            super().sendall(payload)
            return
        raise OSError("Broken pipe")


def _sandbox(tmp_path: Path, socket: _FakeConnectedSocket) -> tuple[FireSandbox, _FakePopenFactory]:
    process_factory = _FakePopenFactory()
    sandbox = FireSandbox(
        firecracker_config=_build_firecracker_config(tmp_path),
        agent_config=_agent_config(
            model="openai/gpt-4.1-mini", api_key="sk-host", max_tokens=1024, temperature=0.2
        ),
        tap_manager=_FakeTapManager(_build_allocation()),
        iptables_manager=_FakeIptablesManager(),
        cid_manager=_FakeCidManager(cid=52),
        api_client_factory=_FakeApiFactory().make,
        command_runner=_CopyingCommandRunner(),
        popen_factory=process_factory,
        unix_socket_factory=_FakeSocketFactory(sockets=[socket]),
        temp_root=tmp_path,
        install_exit_handlers=False,
    )
    return sandbox, process_factory


def _decoded_events(socket: _FakeConnectedSocket) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for payload in socket.sent:
        text = payload.decode("utf-8").strip()
        if text.startswith("{"):
            events.append(json.loads(text))
    return events


def test_fire_stop_sends_stop_to_the_guest_before_closing_the_vsock(tmp_path: Path) -> None:
    socket = _OrderCheckingSocket(recv_chunks=[b'OK 100\n{"type":"agent_ready"}\n'])
    sandbox, process_factory = _sandbox(tmp_path, socket)
    sandbox.start(session_id="sess-1")

    sandbox.stop()

    assert _decoded_events(socket)[-1] == {"type": "stop"}
    assert socket.closed is True
    assert process_factory.processes[0].poll() is not None
    assert sandbox.is_running() is False


def test_fire_stop_completes_teardown_when_the_stop_send_fails(tmp_path: Path) -> None:
    socket = _SendFailsSocket(recv_chunks=[b'OK 100\n{"type":"agent_ready"}\n'])
    sandbox, process_factory = _sandbox(tmp_path, socket)
    sandbox.start(session_id="sess-1")

    sandbox.stop()

    assert _decoded_events(socket) == []
    assert socket.closed is True
    assert process_factory.processes[0].poll() is not None
    assert sandbox.is_running() is False


class _ClosedTransport:
    """A transport whose host end has gone away."""

    def __init__(self, events: list[dict[str, Any]] | None = None) -> None:
        self._events = list(events or [])
        self.sent: list[dict[str, Any]] = []

    def receive(self, timeout_seconds: float | None = None) -> dict[str, Any] | None:
        del timeout_seconds
        if self._events:
            return self._events.pop(0)
        raise RuntimeError("Transport is closed.")

    def send(self, event: dict[str, Any]) -> None:
        raise RuntimeError("Transport is closed.")

    def close(self) -> None:
        return


def _skills_root() -> Path:
    return Path(__file__).resolve().parents[2] / "skills"


def test_guest_returns_cleanly_when_the_transport_closes_while_idle() -> None:
    agent = Agent(
        transport=_ClosedTransport(),  # type: ignore[arg-type]
        skills_dir=str(_skills_root()),
        llm_runtime=ScriptedLLM(responses=[]),
    )

    agent.run_forever()  # must return, not raise


def test_guest_still_raises_when_the_transport_fails_during_a_task() -> None:
    task = {
        "type": "task",
        "text": "say hello",
        "session_id": "sess-1",
        "approval_mode": "auto",
    }
    agent = Agent(
        transport=_ClosedTransport(events=[task]),  # type: ignore[arg-type]
        skills_dir=str(_skills_root()),
        llm_runtime=ScriptedLLM(responses=[]),
    )

    with pytest.raises(RuntimeError, match="Transport is closed"):
        agent.run_forever()
