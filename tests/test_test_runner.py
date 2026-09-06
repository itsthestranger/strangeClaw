"""Tests for the hermetic test runner (test.sh) and its guarantees.

Some of these tests only make assertions about the environment when run
*through* test.sh (detected via STRANGECLAW_TEST_ROOT); they skip cleanly
under a plain `pytest` invocation. Others shell out to test.sh directly as
subprocesses to exercise its guarded cleanup and end-to-end behaviour.
"""

from __future__ import annotations

import fnmatch
import os
import subprocess
from pathlib import Path

import pytest

import host_secrets

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_SH = REPO_ROOT / "test.sh"
MARKER_NAME = ".strangeclaw-test-root"

_SUSPICIOUS_GLOBS = (
    "*KEY*",
    "*TOKEN*",
    "*SECRET*",
    "*PASSWORD*",
    "AWS_*",
    "GOOGLE_*",
    "OPENAI*",
    "ANTHROPIC*",
)

# Variables the runner itself is required to set (per test.sh's allowlist)
# that happen to match one of the globs above without carrying a credential
# value. STRANGECLAW_TEST_ROOT is a path, not a secret, and does not actually
# match any glob; AWS_EC2_METADATA_DISABLED is a safety flag ("true"), not an
# AWS credential, even though its name matches "AWS_*".
_EXPECTED_NON_SECRET_NAMES = {"STRANGECLAW_TEST_ROOT", "AWS_EC2_METADATA_DISABLED"}


def _matches_suspicious_glob(name: str) -> str | None:
    upper = name.upper()
    for pattern in _SUSPICIOUS_GLOBS:
        if fnmatch.fnmatch(upper, pattern):
            return pattern
    return None


def test_runner_environment_is_hermetic() -> None:
    test_root = os.environ.get("STRANGECLAW_TEST_ROOT")
    if not test_root:
        pytest.skip("not running under test.sh (STRANGECLAW_TEST_ROOT unset)")

    root_path = Path(test_root).resolve()

    home = Path(os.environ["HOME"]).resolve()
    assert root_path in home.parents or home == root_path

    real_secrets = Path.home() / ".strangeclaw" / "secrets.yaml"
    assert not real_secrets.exists()

    default_secrets_path = host_secrets.DEFAULT_SECRETS_PATH.resolve()
    assert root_path in default_secrets_path.parents or default_secrets_path == root_path
    assert host_secrets.load_secrets() == {}

    assert os.environ.get("TZ") == "UTC"

    # STRANGECLAW_TEST_ROOT itself must never be flagged as a credential-like
    # variable, and no other variable in the child environment may be either
    # (aside from the runner's own known-safe, non-secret allowlist entries).
    assert _matches_suspicious_glob("STRANGECLAW_TEST_ROOT") is None
    offenders = {
        name: _matches_suspicious_glob(name)
        for name in os.environ
        if name not in _EXPECTED_NON_SECRET_NAMES and _matches_suspicious_glob(name) is not None
    }
    assert offenders == {}


def test_cleanup_guard_refuses_unmarked_directory(tmp_path: Path) -> None:
    target = tmp_path / "unmarked"
    target.mkdir()

    result = subprocess.run(
        ["bash", str(TEST_SH), "--cleanup", str(target)],
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert target.exists()


def test_cleanup_guard_removes_marked_directory(tmp_path: Path) -> None:
    target = tmp_path / "marked"
    target.mkdir()
    (target / MARKER_NAME).write_text("test-token\n", encoding="utf-8")

    result = subprocess.run(
        ["bash", str(TEST_SH), "--cleanup", str(target)],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert not target.exists()


def test_runner_collects_cleanly_from_polluted_environment(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    strangeclaw_dir = fake_home / ".strangeclaw"
    strangeclaw_dir.mkdir(parents=True)
    (strangeclaw_dir / "secrets.yaml").write_text("credentials: {}\n", encoding="utf-8")

    polluted_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(fake_home),
        "OPENAI_API_KEY": "fake",
    }

    result = subprocess.run(
        ["bash", str(TEST_SH), "--collect-only", "-q", "tests/test_session.py"],
        cwd=str(REPO_ROOT),
        env=polluted_env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.live
def test_live_marked_test_is_skipped_without_opt_in() -> None:
    if os.environ.get("STRANGECLAW_LIVE_TESTS") != "1":
        pytest.fail(
            "a live-marked test executed even though STRANGECLAW_LIVE_TESTS "
            "is not set to '1'; the opt-in skip mechanism is broken"
        )
