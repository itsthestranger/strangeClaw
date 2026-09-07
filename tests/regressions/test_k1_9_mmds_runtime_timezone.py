"""Regression tests for the `runtime` block crossing into the guest (K1.9).

`runtime.timezone` is the one string K1 adds to the host/guest boundary. Two
failure modes have to stay closed:

1. **An over-broad `runtime` block.** The MMDS sanitizer is an explicit
   whitelist. If it forwarded the host's `runtime` section wholesale, every
   future host-only key added under `runtime` -- a path, a credential, an
   internal endpoint -- would start leaking into the untrusted guest silently,
   with no code change and no review. Only `timezone` may cross, and only as a
   string.

2. **An unvalidated string reaching the guest.** The name is re-checked against
   the host's own tz database before it crosses, and anything missing,
   non-string, or unknown becomes `"UTC"` host-side, so the guest is never
   handed an attacker-shaped value to feed to `zoneinfo`.

The mirror-image failure is the guest crashing on what the host did or did not
send: a guest booted by a host that predates the key (no `runtime` at all) must
fall back to `"UTC"` and keep running, and the guest-side validator must still
reject a `runtime` that is not a mapping rather than trusting the shape.
"""

from __future__ import annotations

from typing import Any

import pytest

import agent.agent as agent_module
from sandbox.fire import (
    FirecrackerConfigError,
    _sanitize_agent_config_for_mmds,
    _validate_agent_config_payload,
)


def _host_config(runtime: Any) -> dict[str, Any]:
    """A minimal host config carrying the given `runtime` section verbatim."""
    return {
        "llm": {"model": "openai/gpt-4.1-mini", "api_key": "sk-host"},
        "runtime": runtime,
    }


def test_sanitizer_forwards_only_the_timezone_key() -> None:
    """Everything else under `runtime` is dropped, not forwarded."""
    sanitized = _sanitize_agent_config_for_mmds(
        _host_config(
            {
                "timezone": "Europe/Vienna",
                # Anything a future host-side `runtime` section might hold.
                "secrets_path": "/home/user/.strangeclaw/secrets.yaml",
                "api_key": "sk-host-secret",
                "host_iface": "wlan0",
                "debug": True,
            }
        )
    )

    assert sanitized["runtime"] == {"timezone": "Europe/Vienna"}
    assert set(sanitized["runtime"]) == {"timezone"}


def test_sanitizer_does_not_leak_dropped_runtime_values_anywhere() -> None:
    """A dropped key must not reappear elsewhere in the payload."""
    sanitized = _sanitize_agent_config_for_mmds(
        _host_config({"timezone": "UTC", "api_key": "sk-host-secret"})
    )

    assert "sk-host-secret" not in repr(sanitized)


@pytest.mark.parametrize(
    "runtime",
    [
        # Missing outright, and every shape a hand-edited config can produce.
        {},
        {"timezone": None},
        {"timezone": ""},
        {"timezone": "   "},
        {"timezone": 42},
        {"timezone": True},
        {"timezone": ["Europe/Vienna"]},
        {"timezone": {"name": "Europe/Vienna"}},
        # Unknown to the tz database, including path-shaped values.
        {"timezone": "Not/AZone"},
        {"timezone": "Europe/Viena"},
        {"timezone": "../../etc/passwd"},
        {"timezone": "/etc/localtime"},
        {"timezone": "Europe/Vienna\x00"},
        # A `runtime` that is not a mapping at all.
        "Europe/Vienna",
        ["Europe/Vienna"],
        None,
        42,
    ],
)
def test_sanitizer_substitutes_utc_for_anything_unusable(runtime: Any) -> None:
    sanitized = _sanitize_agent_config_for_mmds(_host_config(runtime))

    assert sanitized["runtime"] == {"timezone": "UTC"}


def test_sanitizer_emits_a_runtime_block_even_without_one() -> None:
    """A config with no `runtime` still tells the guest a zone, rather than nothing."""
    sanitized = _sanitize_agent_config_for_mmds(
        {"llm": {"model": "openai/gpt-4.1-mini", "api_key": "sk-host"}}
    )

    assert sanitized["runtime"] == {"timezone": "UTC"}


def test_sanitized_payload_always_passes_the_guest_side_validator() -> None:
    """Whatever the host produces must be accepted guest-side, or the VM never boots."""
    for runtime in ({"timezone": "Asia/Tokyo"}, {"timezone": 42}, "nope", None):
        _validate_agent_config_payload(_sanitize_agent_config_for_mmds(_host_config(runtime)))


@pytest.mark.parametrize("runtime", ["Europe/Vienna", ["Europe/Vienna"], 42, True])
def test_guest_validator_rejects_a_non_mapping_runtime(runtime: Any) -> None:
    with pytest.raises(FirecrackerConfigError, match="config.runtime must be an object"):
        _validate_agent_config_payload({"runtime": runtime})


@pytest.mark.parametrize("timezone_value", [42, True, ["Europe/Vienna"], {"name": "UTC"}])
def test_guest_validator_rejects_a_non_string_timezone(timezone_value: Any) -> None:
    with pytest.raises(FirecrackerConfigError, match="config.runtime.timezone must be a string"):
        _validate_agent_config_payload({"runtime": {"timezone": timezone_value}})


def test_guest_validator_accepts_a_payload_with_no_runtime_key() -> None:
    """Version skew: a host predating the key must not fail pre-boot validation."""
    _validate_agent_config_payload({"approval_mode": "review"})


@pytest.mark.parametrize(
    "guest_config",
    [
        # A host that predates the key sends no `runtime` at all.
        {"llm": {"model": "m", "api_key": "k"}},
        # And these shapes cannot reach a guest through the sanitizer, but the
        # guest must not crash on a hand-written /run/strangeclaw/config.json.
        {"runtime": None},
        {"runtime": "Europe/Vienna"},
        {"runtime": {}},
        {"runtime": {"timezone": None}},
        {"runtime": {"timezone": 42}},
        {"runtime": {"timezone": "Not/AZone"}},
        {"runtime": {"timezone": "../../etc/passwd"}},
    ],
)
def test_guest_falls_back_to_utc_without_raising(guest_config: dict[str, Any]) -> None:
    block = agent_module.build_now_block(
        agent_module._read_runtime_timezone(guest_config)
    )

    assert block["timezone"] == "UTC"
    assert block["iso"].endswith("+00:00")
