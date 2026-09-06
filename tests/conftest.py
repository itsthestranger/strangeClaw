"""Shared pytest configuration for strangeclaw's test suite.

Registers the ``live`` marker used to opt individual tests into making real,
credentialed calls (real API keys, real network access). Those tests are
skipped by default so the ordinary test run stays hermetic and keyless; set
``STRANGECLAW_LIVE_TESTS=1`` (or run ``./test.sh --live``) to enable them.
"""

from __future__ import annotations

import os

import pytest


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
