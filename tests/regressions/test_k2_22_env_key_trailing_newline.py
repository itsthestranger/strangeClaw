"""Regression test for the shell `env` key validator (K2.22).

The env-name pattern was applied with `re.match` and a `$` anchor. Python's
`$` also matches just before a trailing newline, so a key such as
`"AWS_SECRET_ACCESS_KEY\\n"` passed validation and then evaded every denylist
entry anchored at its end (an exact name, or a `*_TOKEN`-style suffix glob).
The shipped `*...*` globs still caught it, but an operator's own tighter
denylist was silently narrowed by one trailing byte. The fix is `fullmatch`.
"""

from __future__ import annotations

from pathlib import Path

from agent.llm_types import ToolCall
from agent.tools import Tools


def _tools(tmp_path: Path, denylist: list[str]) -> Tools:
    return Tools(config={"shell": {"env_denylist": denylist}}, output_dir=str(tmp_path))


def test_env_key_with_trailing_newline_is_rejected_by_name_validation(tmp_path: Path) -> None:
    tools = _tools(tmp_path, ["AWS_SECRET_ACCESS_KEY"])

    result = tools.execute(
        ToolCall(tool="shell", args={"command": "env", "env": {"AWS_SECRET_ACCESS_KEY\n": "x"}})
    )

    assert result.exit_code == 1
    assert "environment variable names" in result.stderr


def test_env_key_with_trailing_newline_cannot_evade_suffix_glob(tmp_path: Path) -> None:
    tools = _tools(tmp_path, ["*_TOKEN"])

    result = tools.execute(
        ToolCall(tool="shell", args={"command": "env", "env": {"MY_TOKEN\n": "x"}})
    )

    assert result.exit_code == 1
    assert "MY_TOKEN" not in result.stdout


def test_plain_env_key_still_reaches_the_child(tmp_path: Path) -> None:
    tools = _tools(tmp_path, ["*_TOKEN"])

    result = tools.execute(
        ToolCall(tool="shell", args={"command": 'printf %s "$MY_VAR"', "env": {"MY_VAR": "ok"}})
    )

    assert result.exit_code == 0
    assert "ok" in result.stdout
