"""Guard test: every key in config.example.yaml is documented.

``config.example.yaml`` is the shipped surface of the configuration file, and
``docs/configuration.md`` is the only prose that explains it. A key added to the
example without a matching paragraph is a knob nobody outside the diff knows
exists, so this test walks the example's top-level and second-level keys and
asserts each name appears somewhere in the documentation.

The example also carries fully commented-out blocks (``# runtime:`` and its
``#   timezone:``) that PyYAML never sees, so those are scanned for separately
from the raw text.

The match is on the bare key name as a word, so a mention in a YAML snippet, a
table cell or backticked prose all count. This is a "documented at all" check,
not a check that the documentation is any good.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_EXAMPLE = REPO_ROOT / "config.example.yaml"
CONFIG_DOCS = REPO_ROOT / "docs" / "configuration.md"

# A commented-out top-level key: "# runtime:" at column 0.
_COMMENTED_TOP_LEVEL = re.compile(r"^# ?([a-z_]+):", re.MULTILINE)
# A commented-out second-level key: "#   timezone:" under one of the above.
_COMMENTED_SECOND_LEVEL = re.compile(r"^#   ([a-z_]+):", re.MULTILINE)


def _documented(name: str, docs: str) -> bool:
    return re.search(rf"\b{re.escape(name)}\b", docs) is not None


def _live_keys() -> list[str]:
    """Top-level and second-level keys PyYAML can see in the example."""
    loaded: Any = yaml.safe_load(CONFIG_EXAMPLE.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict), "config.example.yaml must parse to a mapping"

    keys: list[str] = []
    for top, value in loaded.items():
        keys.append(str(top))
        if isinstance(value, dict):
            keys.extend(f"{top}.{second}" for second in value)
    return keys


def _commented_keys() -> list[str]:
    """Keys inside fully commented-out blocks, which PyYAML never sees.

    ``runtime.timezone`` is shipped commented out because the default is
    host-derived, but it is still a real key and still needs documenting.
    """
    text = CONFIG_EXAMPLE.read_text(encoding="utf-8")
    tops = _COMMENTED_TOP_LEVEL.findall(text)
    keys: list[str] = list(tops)
    if tops:
        keys.extend(_COMMENTED_SECOND_LEVEL.findall(text))
    return keys


def test_config_example_keys_are_documented() -> None:
    docs = CONFIG_DOCS.read_text(encoding="utf-8")
    keys = _live_keys() + _commented_keys()
    assert keys, "no keys parsed out of config.example.yaml"

    missing = sorted({key for key in keys if not _documented(key.rsplit(".", 1)[-1], docs)})
    assert not missing, (
        "config.example.yaml keys with no mention in docs/configuration.md:\n  "
        + "\n  ".join(missing)
    )


def test_commented_runtime_timezone_is_covered() -> None:
    """The commented-out block scan actually finds `runtime.timezone`."""
    commented = _commented_keys()
    assert "runtime" in commented
    assert "timezone" in commented


def test_k1_keys_are_documented() -> None:
    """The keys milestone K1 added, named explicitly so a rename is caught."""
    docs = CONFIG_DOCS.read_text(encoding="utf-8")
    for name in (
        "timezone",
        "max_output_chars",
        "env_denylist",
        "denied_hosts",
    ):
        assert _documented(name, docs), f"K1 config key {name!r} is undocumented"


def test_denied_hosts_is_documented_as_a_third_level_key() -> None:
    """`broker.public_policy.denied_hosts` is nested one level deeper than the walk."""
    loaded: Any = yaml.safe_load(CONFIG_EXAMPLE.read_text(encoding="utf-8"))
    public_policy = loaded["broker"]["public_policy"]
    assert "denied_hosts" in public_policy
    assert _documented("denied_hosts", CONFIG_DOCS.read_text(encoding="utf-8"))
