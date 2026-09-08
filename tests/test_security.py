"""Security-focused tests."""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

import pytest

import session
from adapters.cli import CLIAdapter
from agent.skills import Skills, SkillsError
from sandbox.broker import RequestBroker
from tests.broker_helpers import _broker_config, _credentials, _fake_getaddrinfo


class FakeSandbox:
    """Minimal sandbox stub for persistence tests."""

    def __init__(self, done_event: dict[str, Any]) -> None:
        self._events = [done_event]

    def run(self, task: dict[str, Any]) -> None:
        del task

    def send(self, event: dict[str, Any]) -> None:
        del event

    def receive(self, timeout_seconds: float | None = None) -> dict[str, Any] | None:
        del timeout_seconds
        if not self._events:
            return None
        return self._events.pop(0)

    def stop(self) -> None:
        return


def _skills_root() -> Path:
    return Path(__file__).resolve().parents[1] / "skills"


def test_session_id_sanitization_rejects_invalid_characters() -> None:
    with pytest.raises(session.SessionError, match="Invalid session_id"):
        session.create("abc/def")
    with pytest.raises(session.SessionError, match="Invalid session_id"):
        session.create("abc def")
    with pytest.raises(session.SessionError, match="Invalid session_id"):
        session.create("abc_def")


def test_read_file_unknown_skill_raises() -> None:
    skills = Skills(str(_skills_root()))

    with pytest.raises(SkillsError, match="Unknown skill"):
        skills.read_file("shell", "../outside.txt")


def test_api_key_not_persisted_to_session_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    secret = "sk-test-secret-123"
    done_event = {
        "type": "done",
        "success": True,
        "reply": "done",
        "state": {
            "goal": "x",
            "llm": {"api_key": secret, "model": "fake"},
            "history": [{"step": 1, "api_key": secret}],
        },
        "files": [],
    }
    answers = iter(["save it", "/quit"])
    adapter = CLIAdapter(sandbox=FakeSandbox(done_event), input_func=lambda _: next(answers))

    adapter.run()

    sessions_dir = tmp_path / ".strangeclaw" / "sessions"
    state_files = list(sessions_dir.rglob("state.json"))
    assert len(state_files) == 1
    content = state_files[0].read_text(encoding="utf-8")
    assert secret not in content
    loaded = json.loads(content)
    assert loaded["llm"]["api_key"] == "[REDACTED]"


def test_broker_denies_dns_rebinding_to_a_private_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rebinding resolver must never get the broker to connect privately.

    The pre-flight check and the connect both use the *first* answer (K1.13):
    when that answer is private the request is denied outright, and when it is
    public the connection is pinned to it, so a later private answer is unused.
    """
    answers = iter(["10.0.0.5", "93.184.216.34"])

    def _rebinding(host: str, port: object) -> list[object]:
        _ = (host, port)
        return list(_fake_getaddrinfo(next(answers)))

    monkeypatch.setattr(socket, "getaddrinfo", _rebinding)
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())

    result = broker.handle({"action": "web_fetch", "url": "https://rebind.example.com/x"})

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "resolves to blocked address 10.0.0.5" in str(result["reason"])


def test_broker_denies_metadata_host_before_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def _resolver(host: str, port: object) -> list[object]:
        _ = (host, port)
        raise AssertionError("denied hosts must never reach the resolver")

    monkeypatch.setattr(socket, "getaddrinfo", _resolver)
    broker = RequestBroker(credentials=_credentials(), config=_broker_config())

    result = broker.handle(
        {"action": "web_fetch", "url": "http://169.254.169.254/latest/meta-data"}
    )

    assert result["success"] is False
    assert result["error"] == "policy_denied"
    assert "matches denied pattern" in str(result["reason"])
