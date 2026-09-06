"""Shared pytest configuration and fixtures for strangeclaw's test suite.

Registers the ``live`` marker used to opt individual tests into making real,
credentialed calls (real API keys, real network access). Those tests are
skipped by default so the ordinary test run stays hermetic and keyless; set
``STRANGECLAW_LIVE_TESTS=1`` (or run ``./test.sh --live``) to enable them.

Also provides the fixtures shared across modules: the loopback fake provider
(``fake_provider``) that lets a real ``LLMClient`` be exercised end to end, the
in-process collaborator fakes, and small builders for skills directories,
config dicts, and wired ``Agent`` instances.
"""

from __future__ import annotations

import copy
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from agent.agent import Agent
from agent.llm_types import LLMRuntime
from agent.transport import InProcessTransport
from tests.fake_provider import FakeProviderServer
from tests.fakes import FakeBrokerClient, skill_md

REPO_ROOT = Path(__file__).resolve().parents[1]


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "live: opt-in test that requires real credentials/network access; "
        "skipped unless STRANGECLAW_LIVE_TESTS=1",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if os.environ.get("STRANGECLAW_LIVE_TESTS") == "1":
        return
    skip_live = pytest.mark.skip(reason="requires STRANGECLAW_LIVE_TESTS=1")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)


@pytest.fixture
def fake_provider() -> Iterator[FakeProviderServer]:
    """Yield a running loopback OpenAI-compatible provider.

    Teardown fails the test when the server recorded a problem of its own (an
    exhausted script, a step that raised, an unexpected path), because those
    surface to the client as a generic 500 and would otherwise be mistaken for
    provider behaviour under test. A test that deliberately exhausts the script
    must clear ``server.errors`` before it returns.
    """
    server = FakeProviderServer().start()
    try:
        yield server
    finally:
        errors = list(server.errors)
        server.stop()
        assert not errors, f"fake provider recorded server-side errors: {errors}"


@pytest.fixture
def fake_broker() -> FakeBrokerClient:
    """Return a broker fake with no scripted services."""
    return FakeBrokerClient({})


@pytest.fixture
def tmp_skills_dir(tmp_path: Path) -> Callable[[dict[str, str]], Path]:
    """Return a factory that writes ``skills/<name>/SKILL.md`` files.

    The factory takes ``{skill_name: skill_md_text}`` and returns the skills
    root. Use ``tests.fakes.skill_md`` to build a minimal valid document rather
    than repeating the front matter::

        root = tmp_skills_dir({"demo": skill_md("demo")})
    """

    def _build(skills: dict[str, str]) -> Path:
        root = tmp_path / "skills"
        root.mkdir(parents=True, exist_ok=True)
        for name, text in skills.items():
            skill_dir = root / name
            skill_dir.mkdir(parents=True, exist_ok=True)
            (skill_dir / "SKILL.md").write_text(text, encoding="utf-8")
        return root

    return _build


@pytest.fixture
def sample_config() -> dict[str, Any]:
    """Return a fresh deep copy of the parsed ``config.example.yaml``."""
    raw = (REPO_ROOT / "config.example.yaml").read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    assert isinstance(parsed, dict), "config.example.yaml must parse to a mapping"
    return copy.deepcopy(parsed)


class AgentFactory:
    """Callable that builds an ``Agent`` wired to an in-process transport pair."""

    def __call__(
        self,
        *,
        llm: LLMRuntime | None = None,
        broker: Any = None,
        skills_dir: str | Path | None = None,
        agent_config: dict[str, Any] | None = None,
        config_overrides: dict[str, Any] | None = None,
        **agent_kwargs: Any,
    ) -> tuple[Agent, InProcessTransport]:
        """Return ``(agent, host_transport)`` for a freshly wired agent."""
        config: dict[str, Any] = dict(
            agent_config
            if agent_config is not None
            else {"llm": {"model": "fake/model", "api_key": "fake-key"}}
        )
        if config_overrides:
            config.update(copy.deepcopy(config_overrides))

        host_transport, agent_transport = InProcessTransport.pair()
        agent = Agent(
            transport=agent_transport,
            skills_dir=str(skills_dir if skills_dir is not None else REPO_ROOT / "skills"),
            agent_config=config,
            llm_runtime=llm,
            broker=broker,
            **agent_kwargs,
        )
        return agent, host_transport


@pytest.fixture
def make_agent() -> AgentFactory:
    """Return a factory building ``(agent, host_transport)`` pairs."""
    return AgentFactory()


__all__ = [
    "AgentFactory",
    "FakeBrokerClient",
    "FakeProviderServer",
    "REPO_ROOT",
    "skill_md",
]
