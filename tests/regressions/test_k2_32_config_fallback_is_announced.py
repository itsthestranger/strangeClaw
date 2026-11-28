"""Guards the config fallback and the LiteLLM banner against silent, noisy failure.

Defect (backlog task K2.32): the operator launched Fire mode with `sudo
--preserve-env=HOME ...`, but on that machine sudo reset `HOME` to `/root`
anyway. `_resolve_config_path` looked for `/root/.strangeclaw/config.yaml`,
found nothing, and silently fell back to the repository's example config. The
whole session then ran with a config nobody chose -- the wrong model, the
example iteration cap, no journal, state written under `/root` -- and nothing
said so. On top of that, LiteLLM printed its "Provider List" / "Give Feedback /
Get Help" banner on every provider failure, burying the one useful error line.

These tests pin the fix: falling back to the example config is announced once
at WARNING, naming the missing user config, the `HOME` that was searched and
the example file used instead; the normal path and an explicit config path stay
silent; and `agent.llm` turns LiteLLM's debug banner off.
"""

from __future__ import annotations

import logging
from pathlib import Path

import litellm
import pytest

import agent.llm  # noqa: F401  (imported for its side effect on litellm)
from config import DEFAULT_FALLBACK_CONFIG, _resolve_config_path


def _fallback_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == "config"
        and record.levelno == logging.WARNING
        and "falling back" in record.getMessage()
    ]


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point HOME (and so Path.home()) at an empty tmp dir, never the real one."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    assert Path.home() == home
    return home


def test_missing_user_config_falls_back_with_one_warning(
    isolated_home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="config"):
        resolved = _resolve_config_path(None)

    assert resolved == DEFAULT_FALLBACK_CONFIG
    warnings = _fallback_warnings(caplog)
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert str(isolated_home / ".strangeclaw" / "config.yaml") in message
    assert f"HOME={isolated_home}" in message
    assert str(DEFAULT_FALLBACK_CONFIG) in message
    assert 'sudo env HOME="$HOME"' in message


def test_existing_user_config_is_used_silently(
    isolated_home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    user_config = isolated_home / ".strangeclaw" / "config.yaml"
    user_config.parent.mkdir()
    user_config.write_text("llm: {}\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="config"):
        resolved = _resolve_config_path(None)

    assert resolved == user_config
    assert _fallback_warnings(caplog) == []


def test_explicit_config_path_never_logs_the_fallback_warning(
    isolated_home: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    explicit = tmp_path / "explicit.yaml"
    explicit.write_text("llm: {}\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="config"):
        resolved = _resolve_config_path(explicit)

    assert resolved == explicit
    assert _fallback_warnings(caplog) == []


def test_litellm_debug_banner_is_suppressed() -> None:
    assert litellm.suppress_debug_info is True
