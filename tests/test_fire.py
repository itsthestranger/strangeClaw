"""Tests for Firecracker sandbox helpers."""

from __future__ import annotations

import json
import re
import socket
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest
import responses

from agent.agent import _read_host_service_max_frame_bytes
from agent.files import (
    DEFAULT_MAX_LIST_ENTRIES,
    DEFAULT_MAX_READ_CHARS,
    DEFAULT_MAX_WRITE_BYTES,
    FIRE_DEFAULT_ROOTS,
    MAX_READ_CHARS_CEILING,
)
from agent.protocol import decode_event, encode_event
from agent.tools import (
    CAPABILITY_TOOL_NAMES,
    DEFAULT_SHELL_MAX_SESSIONS,
    DEFAULT_SHELL_SESSION_BUFFER_BYTES,
    DEFAULT_SHELL_SESSION_MAX_SECONDS,
    FILE_TOOL_NAMES,
    SHELL_SESSION_TOOL_NAMES,
    Tools,
)
from agent.transport import DEFAULT_MAX_FRAME_BYTES, derive_max_frame_bytes
from sandbox.fire import (
    DEFAULT_BOOT_ARGS,
    FirecrackerAPIClient,
    FirecrackerAPIError,
    FirecrackerConfig,
    FirecrackerConfigError,
    FirePrebootConfig,
    FireSandbox,
    IptablesManager,
    TapDeviceManager,
    TapNetworkAllocation,
    VMBootError,
    _assert_no_secrets,
    _coerce_agent_config_template,
    _default_popen_factory,
    _max_frame_bytes,
    _sanitize_agent_config_for_mmds,
    configure_microvm_preboot,
    load_firecracker_config,
)
from sandbox.llm_service import DEFAULT_LLM_MAX_REQUEST_BYTES


def test_load_firecracker_config_validates_and_resolves(tmp_path: Path) -> None:
    binary = tmp_path / "firecracker"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    kernel = tmp_path / "vmlinux"
    kernel.write_text("kernel", encoding="utf-8")
    rootfs = tmp_path / "agent.ext4"
    rootfs.write_text("rootfs", encoding="utf-8")

    config = {
        "firecracker": {
            "binary": str(binary),
            "kernel": str(kernel),
            "rootfs": str(rootfs),
            "vcpu": 1,
            "mem_mb": 512,
            "host_iface": None,
            "boot_timeout": 30,
        }
    }
    loaded = load_firecracker_config(config)

    assert loaded.binary == binary.resolve()
    assert loaded.kernel == kernel.resolve()
    assert loaded.rootfs == rootfs.resolve()
    assert loaded.vcpu == 1
    assert loaded.mem_mb == 512
    assert loaded.host_iface is None
    assert loaded.boot_timeout == 30


def test_load_firecracker_config_rejects_missing_kernel(tmp_path: Path) -> None:
    binary = tmp_path / "firecracker"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    rootfs = tmp_path / "agent.ext4"
    rootfs.write_text("rootfs", encoding="utf-8")

    config = {
        "firecracker": {
            "binary": str(binary),
            "kernel": str(tmp_path / "missing-vmlinux"),
            "rootfs": str(rootfs),
            "vcpu": 1,
            "mem_mb": 512,
            "host_iface": "eth0",
            "boot_timeout": 30,
        }
    }

    with pytest.raises(FirecrackerConfigError, match="firecracker\\.kernel file not found"):
        load_firecracker_config(config)


def test_load_firecracker_config_rejects_non_executable_binary(tmp_path: Path) -> None:
    binary = tmp_path / "firecracker"
    binary.write_text("not executable", encoding="utf-8")
    kernel = tmp_path / "vmlinux"
    kernel.write_text("kernel", encoding="utf-8")
    rootfs = tmp_path / "agent.ext4"
    rootfs.write_text("rootfs", encoding="utf-8")

    config = {
        "firecracker": {
            "binary": str(binary),
            "kernel": str(kernel),
            "rootfs": str(rootfs),
            "vcpu": 1,
            "mem_mb": 512,
            "host_iface": "eth0",
            "boot_timeout": 30,
        }
    }

    with pytest.raises(FirecrackerConfigError, match="binary is not executable"):
        load_firecracker_config(config)


def test_load_firecracker_config_parses_log_export(tmp_path: Path) -> None:
    binary = tmp_path / "firecracker"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    kernel = tmp_path / "vmlinux"
    kernel.write_text("kernel", encoding="utf-8")
    rootfs = tmp_path / "agent.ext4"
    rootfs.write_text("rootfs", encoding="utf-8")

    config = {
        "firecracker": {
            "binary": str(binary),
            "kernel": str(kernel),
            "rootfs": str(rootfs),
            "vcpu": 1,
            "mem_mb": 512,
            "host_iface": "eth0",
            "boot_timeout": 30,
            "log_export": {"enabled": True, "max_bytes": 4096},
        }
    }
    loaded = load_firecracker_config(config)

    assert loaded.log_export_enabled is True
    assert loaded.log_export_max_bytes == 4096


def test_default_popen_factory_detaches_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _FakeProcess:
        stderr = None

        def poll(self) -> int | None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            return 0

        def terminate(self) -> None:
            return

        def kill(self) -> None:
            return

    def fake_popen(args: list[str], **kwargs: Any) -> _FakeProcess:
        captured["args"] = list(args)
        captured["kwargs"] = dict(kwargs)
        return _FakeProcess()

    monkeypatch.setattr("sandbox.fire.subprocess.Popen", fake_popen)

    process = _default_popen_factory(["firecracker", "--api-sock", "/tmp/fc.sock"])

    assert isinstance(process, _FakeProcess)
    assert captured["args"] == ["firecracker", "--api-sock", "/tmp/fc.sock"]
    assert captured["kwargs"]["stdin"] is subprocess.DEVNULL
    assert captured["kwargs"]["stdout"] is subprocess.DEVNULL
    assert captured["kwargs"]["stderr"] is subprocess.PIPE
    assert captured["kwargs"]["text"] is True


def test_default_popen_factory_captures_guest_console(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {}

    class _FakeProcess:
        stderr = None

        def poll(self) -> int | None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            return 0

        def terminate(self) -> None:
            return

        def kill(self) -> None:
            return

    def fake_popen(args: list[str], **kwargs: Any) -> _FakeProcess:
        captured["kwargs"] = dict(kwargs)
        return _FakeProcess()

    monkeypatch.setattr("sandbox.fire.subprocess.Popen", fake_popen)

    console_path = tmp_path / "console.log"
    process = _default_popen_factory(
        ["firecracker", "--api-sock", "/tmp/fc.sock"], console_path=str(console_path)
    )

    assert isinstance(process, _FakeProcess)
    # Firecracker stdout (the guest serial console) is redirected to the file...
    stdout = captured["kwargs"]["stdout"]
    assert getattr(stdout, "name", None) == str(console_path)
    # ...the file is created, and the parent's handle is closed (fd lives in child).
    assert console_path.exists()
    assert stdout.closed is True


def test_configure_microvm_preboot_calls_put_in_required_sequence(tmp_path: Path) -> None:
    config = _build_firecracker_config(tmp_path)
    rootfs_copy = tmp_path / "rootfs-copy.ext4"
    rootfs_copy.write_text("copy", encoding="utf-8")
    preboot = FirePrebootConfig(
        rootfs_path=rootfs_copy,
        tap_name="fc-testtap",
        guest_mac="06:00:AC:10:00:02",
        guest_cid=52,
        vsock_uds_path=tmp_path / "fire.vsock",
        log_path=tmp_path / "firecracker.log",
        network={
            "ip": "172.16.0.2",
            "gateway": "172.16.0.1",
            "netmask": "255.255.255.252",
            "dns": ["8.8.8.8", "1.1.1.1"],
        },
        agent_config={
            "tools": {
                "shell": True,
                "web_search": True,
                "web_fetch": True,
                "http_request": True,
            },
            "web_search": {
                "endpoint": "https://api.search.brave.com/res/v1/web/search",
                "format": "brave",
            },
            "web_fetch": {"max_response_bytes": 524288},
            "skills": {"directory": "./skills", "max_file_chars": 20000},
            "approval_mode": "review",
            "max_iterations": 50,
            "context": {"token_budget": 4000, "summary_threshold": 10},
            "host_services": {"llm_timeout_seconds": 120},
        },
    )

    calls: list[tuple[str, dict[str, Any]]] = []

    class RecordingClient:
        def put(self, path: str, payload: Mapping[str, Any]) -> None:
            calls.append((path, dict(payload)))

    configure_microvm_preboot(
        api_client=RecordingClient(),
        config=config,
        preboot=preboot,
    )

    assert [path for path, _ in calls] == [
        "/boot-source",
        "/drives/rootfs",
        "/machine-config",
        "/network-interfaces/eth0",
        "/vsock",
        "/logger",
        "/mmds/config",
        "/mmds",
        "/actions",
    ]
    assert calls[0][1]["boot_args"] == DEFAULT_BOOT_ARGS
    assert calls[3][1]["guest_mac"] == "06:00:AC:10:00:02"
    assert calls[5][1]["log_path"] == str(preboot.log_path)
    assert calls[7][1] == {"network": preboot.network, "config": preboot.agent_config}
    assert calls[8][1] == {"action_type": "InstanceStart"}


def test_configure_microvm_preboot_rejects_invalid_guest_mac(tmp_path: Path) -> None:
    config = _build_firecracker_config(tmp_path)
    rootfs_copy = tmp_path / "rootfs-copy.ext4"
    rootfs_copy.write_text("copy", encoding="utf-8")
    preboot = FirePrebootConfig(
        rootfs_path=rootfs_copy,
        tap_name="fc-testtap",
        guest_mac="bad-mac",
        guest_cid=52,
        vsock_uds_path=tmp_path / "fire.vsock",
        log_path=tmp_path / "firecracker.log",
        network={
            "ip": "172.16.0.2",
            "gateway": "172.16.0.1",
            "netmask": "255.255.255.252",
            "dns": ["8.8.8.8"],
        },
        agent_config={"host_services": {"llm_timeout_seconds": 120}},
    )

    with pytest.raises(FirecrackerConfigError, match="Invalid guest MAC format"):
        configure_microvm_preboot(
            api_client=_NoopClient(),
            config=config,
            preboot=preboot,
        )


def test_assert_no_secrets_raises_on_token_leak() -> None:
    with pytest.raises(ValueError, match=r"credential leaked into MMDS: notion"):
        _assert_no_secrets(
            mmds_json='{"config":{"web_search":{"endpoint":"x"}},"token":"notion-secret"}',
            credentials={
                "notion": {"token": "notion-secret"},
                "_web_search": {"token": "search-secret"},
            },
        )


def test_assert_no_secrets_raises_on_llm_api_key_leak() -> None:
    with pytest.raises(ValueError, match="LLM API key leaked into MMDS"):
        _assert_no_secrets(
            mmds_json='{"config":{"host_services":{"llm_timeout_seconds":120}},"leak":"sk-host"}',
            credentials={},
            llm_config={"api_key": "sk-host"},
        )


def test_configure_microvm_preboot_rejects_credentials_in_mmds_payload(tmp_path: Path) -> None:
    config = _build_firecracker_config(tmp_path)
    preboot = _build_preboot_config(
        tmp_path,
        agent_config={
            "web_search": {
                "endpoint": "https://api.search.brave.com/res/v1/web/search",
                "format": "brave",
            },
            "skills": {"directory": "./skills", "max_file_chars": 20000},
            "leak": "ghp-secret-leak",
        },
    )

    with pytest.raises(ValueError, match=r"credential leaked into MMDS: github"):
        configure_microvm_preboot(
            api_client=_NoopClient(),
            config=config,
            preboot=preboot,
            credentials={"github": {"token": "ghp-secret-leak"}},
        )


def test_configure_microvm_preboot_rejects_invalid_tap_name(tmp_path: Path) -> None:
    config = _build_firecracker_config(tmp_path)
    preboot = _build_preboot_config(
        tmp_path,
        tap_name="tap-name-too-long!",
    )

    with pytest.raises(FirecrackerConfigError, match="tap_name has invalid format"):
        configure_microvm_preboot(
            api_client=_NoopClient(),
            config=config,
            preboot=preboot,
        )


def test_configure_microvm_preboot_rejects_invalid_network_ip(tmp_path: Path) -> None:
    config = _build_firecracker_config(tmp_path)
    preboot = _build_preboot_config(
        tmp_path,
        network={
            "ip": "",
            "gateway": "172.16.0.1",
            "netmask": "255.255.255.252",
            "dns": ["8.8.8.8"],
        },
    )

    with pytest.raises(FirecrackerConfigError, match=r"network\.ip must be a non-empty string"):
        configure_microvm_preboot(
            api_client=_NoopClient(),
            config=config,
            preboot=preboot,
        )


def test_configure_microvm_preboot_rejects_invalid_host_service_timeout(tmp_path: Path) -> None:
    config = _build_firecracker_config(tmp_path)
    preboot = _build_preboot_config(
        tmp_path,
        agent_config={"host_services": {"llm_timeout_seconds": 0}},
    )

    with pytest.raises(
        FirecrackerConfigError,
        match=r"config\.host_services\.llm_timeout_seconds must be greater than zero",
    ):
        configure_microvm_preboot(
            api_client=_NoopClient(),
            config=config,
            preboot=preboot,
        )


def test_fire_guest_rootfs_excludes_host_only_llm_and_html_parser_dependencies() -> None:
    project_root = Path(__file__).resolve().parents[1]
    dockerfile = project_root / "firecracker" / "rootfs" / "Dockerfile"
    non_comment_lines = "\n".join(
        line
        for line in dockerfile.read_text(encoding="utf-8").splitlines()
        if not line.strip().startswith("#")
    ).lower()

    assert "agent/llm.py" not in non_comment_lines
    assert "litellm" not in non_comment_lines
    assert "trafilatura" not in non_comment_lines
    assert "requests" not in non_comment_lines
    assert "agent/llm_proxy.py" in non_comment_lines
    assert "'pyyaml>=6.0.1'" in non_comment_lines


def test_firecracker_api_client_put_raises_on_non_2xx() -> None:
    response = _FakeResponse(status=400, body='{"fault_message":"bad request"}')
    connection = _FakeConnection(response=response)

    def factory(api_socket_path: str, timeout_seconds: float) -> _FakeConnection:
        assert api_socket_path == "/tmp/fire.sock"
        assert timeout_seconds == 3.0
        return connection

    client = FirecrackerAPIClient(
        api_socket_path="/tmp/fire.sock",
        timeout_seconds=3.0,
        connection_factory=factory,
    )

    with pytest.raises(FirecrackerAPIError, match="HTTP 400"):
        client.put("/machine-config", {"vcpu_count": 1, "mem_size_mib": 512})
    assert connection.closed is True
    assert connection.request_calls[0]["method"] == "PUT"
    assert connection.request_calls[0]["url"] == "/machine-config"


def test_tap_device_manager_allocates_sequential_subnets(tmp_path: Path) -> None:
    runner = _FakeCommandRunner(
        route_json='[{"dev":"eth0"}]',
        route_text="default via 192.168.1.1 dev eth0 proto dhcp",
    )
    manager = TapDeviceManager(
        host_iface=None,
        counter_path=tmp_path / "tap_counter",
        command_runner=runner,
    )

    first = manager.create(session_id="session-1")
    second = manager.create(session_id="session-2")

    assert first.tap_ip == "172.16.0.1"
    assert first.guest_ip == "172.16.0.2"
    assert second.tap_ip == "172.16.0.5"
    assert second.guest_ip == "172.16.0.6"
    assert first.host_iface == "eth0"
    assert second.host_iface == "eth0"
    assert len(first.tap_name) <= 15
    assert len(second.tap_name) <= 15
    assert first.tap_name != second.tap_name


def test_tap_device_manager_retries_on_ip_collision(tmp_path: Path) -> None:
    runner = _FakeCommandRunner(
        route_json='[{"dev":"eth9"}]',
        route_text="default via 10.0.0.1 dev eth9",
        addr_outputs=[
            "2: stale0    inet 172.16.0.1/30 brd 172.16.0.3 scope global stale0",
            "",
        ],
    )
    counter_path = tmp_path / "tap_counter"
    manager = TapDeviceManager(
        host_iface="eth9",
        counter_path=counter_path,
        command_runner=runner,
    )

    allocation = manager.create(session_id="session-collision")

    assert allocation.session_index == 1
    assert allocation.tap_ip == "172.16.0.5"
    assert allocation.guest_ip == "172.16.0.6"
    assert counter_path.read_text(encoding="utf-8").strip() == "2"


def test_tap_device_manager_detects_host_iface_from_text_route(tmp_path: Path) -> None:
    runner = _FakeCommandRunner(
        route_json="not-json",
        route_text="default via 192.168.0.1 dev wlan0 proto dhcp src 192.168.0.200",
    )
    manager = TapDeviceManager(
        host_iface=None,
        counter_path=tmp_path / "tap_counter",
        command_runner=runner,
    )

    allocation = manager.create(session_id="session-route-fallback")

    assert allocation.host_iface == "wlan0"


def test_tap_device_manager_rejects_invalid_session_id(tmp_path: Path) -> None:
    runner = _FakeCommandRunner(
        route_json='[{"dev":"eth0"}]',
        route_text="default via 192.168.1.1 dev eth0",
    )
    manager = TapDeviceManager(
        host_iface=None,
        counter_path=tmp_path / "tap_counter",
        command_runner=runner,
    )

    with pytest.raises(FirecrackerConfigError, match="Invalid session_id format"):
        manager.create(session_id="bad/session")


def test_tap_device_manager_destroy_never_raises(tmp_path: Path) -> None:
    runner = _FakeCommandRunner(
        route_json='[{"dev":"eth0"}]',
        route_text="default via 192.168.1.1 dev eth0",
        fail_link_del=True,
    )
    manager = TapDeviceManager(
        host_iface="eth0",
        counter_path=tmp_path / "tap_counter",
        command_runner=runner,
    )

    manager.destroy("fc123456789abc")


def test_iptables_manager_apply_adds_required_rules() -> None:
    runner = _ScriptedCommandRunner(
        returncodes={
            (
                "iptables",
                "-C",
                "FORWARD",
                "-m",
                "conntrack",
                "--ctstate",
                "RELATED,ESTABLISHED",
                "-j",
                "ACCEPT",
            ): [1]
        }
    )
    manager = IptablesManager(command_runner=runner)

    manager.apply(_build_allocation())

    assert (
        "iptables",
        "-A",
        "FORWARD",
        "-m",
        "conntrack",
        "--ctstate",
        "RELATED,ESTABLISHED",
        "-j",
        "ACCEPT",
    ) in runner.calls_as_tuples()
    assert (
        "iptables",
        "-t",
        "nat",
        "-A",
        "POSTROUTING",
        "-o",
        "eth0",
        "-s",
        "172.16.0.2",
        "-j",
        "MASQUERADE",
    ) in runner.calls_as_tuples()
    assert (
        "iptables",
        "-A",
        "FORWARD",
        "-i",
        "fc123456789abc",
        "-o",
        "eth0",
        "-j",
        "ACCEPT",
    ) in runner.calls_as_tuples()
    assert (
        "iptables",
        "-A",
        "INPUT",
        "-i",
        "fc123456789abc",
        "-j",
        "DROP",
    ) in runner.calls_as_tuples()


def test_iptables_manager_apply_skips_conntrack_when_existing() -> None:
    runner = _ScriptedCommandRunner()
    manager = IptablesManager(command_runner=runner)

    manager.apply(_build_allocation())

    assert (
        "iptables",
        "-A",
        "FORWARD",
        "-m",
        "conntrack",
        "--ctstate",
        "RELATED,ESTABLISHED",
        "-j",
        "ACCEPT",
    ) not in runner.calls_as_tuples()


def test_iptables_manager_cleanup_removes_conntrack_when_no_fire_taps() -> None:
    runner = _ScriptedCommandRunner(
        outputs={
            ("ip", "-o", "link", "show"): "",
        }
    )
    manager = IptablesManager(command_runner=runner)

    manager.cleanup(_build_allocation())

    assert (
        "iptables",
        "-D",
        "FORWARD",
        "-m",
        "conntrack",
        "--ctstate",
        "RELATED,ESTABLISHED",
        "-j",
        "ACCEPT",
    ) in runner.calls_as_tuples()


def test_iptables_manager_cleanup_keeps_conntrack_with_active_fire_taps() -> None:
    runner = _ScriptedCommandRunner(
        outputs={
            (
                "ip",
                "-o",
                "link",
                "show",
            ): "7: fc0123456789ab: <BROADCAST,MULTICAST> mtu 1500 state DOWN",
        }
    )
    manager = IptablesManager(command_runner=runner)

    manager.cleanup(_build_allocation())

    assert (
        "iptables",
        "-D",
        "FORWARD",
        "-m",
        "conntrack",
        "--ctstate",
        "RELATED,ESTABLISHED",
        "-j",
        "ACCEPT",
    ) not in runner.calls_as_tuples()


def test_iptables_manager_cleanup_never_raises_on_command_errors() -> None:
    runner = _ScriptedCommandRunner(default_returncode=1)
    manager = IptablesManager(command_runner=runner)

    manager.cleanup(_build_allocation())


def test_iptables_manager_apply_raises_on_command_failure() -> None:
    runner = _ScriptedCommandRunner(
        returncodes={
            (
                "iptables",
                "-t",
                "nat",
                "-A",
                "POSTROUTING",
                "-o",
                "eth0",
                "-s",
                "172.16.0.2",
                "-j",
                "MASQUERADE",
            ): [1]
        }
    )
    manager = IptablesManager(command_runner=runner)

    with pytest.raises(
        FirecrackerConfigError,
        match="Command failed: iptables -t nat -A POSTROUTING",
    ):
        manager.apply(_build_allocation())


def test_fire_sandbox_run_sends_task_after_agent_ready(tmp_path: Path) -> None:
    config = _build_firecracker_config(tmp_path)
    command_runner = _CopyingCommandRunner()
    tap_manager = _FakeTapManager(_build_allocation())
    iptables_manager = _FakeIptablesManager()
    cid_manager = _FakeCidManager(cid=52)
    api_factory = _FakeApiFactory()
    process_factory = _FakePopenFactory()
    socket_factory = _FakeSocketFactory(
        sockets=[
            _FakeConnectedSocket(
                recv_chunks=[b'OK 100\n{"type":"agent_ready"}\n'],
            )
        ]
    )

    sandbox = FireSandbox(
        firecracker_config=config,
        agent_config=_agent_config(
            model="openai/gpt-4.1-mini",
            api_key="sk-host",
            max_tokens=1024,
            temperature=0.2,
        ),
        tap_manager=tap_manager,
        iptables_manager=iptables_manager,
        cid_manager=cid_manager,
        api_client_factory=api_factory.make,
        command_runner=command_runner,
        popen_factory=process_factory,
        unix_socket_factory=socket_factory,
        temp_root=tmp_path,
        install_exit_handlers=False,
    )

    task = {
        "type": "task",
        "text": "hello",
        "session_id": "sess-1",
        "approval_mode": "review",
    }
    sandbox.run(task)

    sent_payloads = socket_factory.sockets[0].sent
    assert sent_payloads[0] == b"CONNECT 5000\n"
    assert b'"type":"task"' in sent_payloads[1]
    assert b'"llm"' not in sent_payloads[1]
    assert tap_manager.create_calls == ["sess-1"]
    assert iptables_manager.applied is True
    assert cid_manager.allocated == 52
    assert api_factory.paths() == [
        "/boot-source",
        "/drives/rootfs",
        "/machine-config",
        "/network-interfaces/eth0",
        "/vsock",
        "/logger",
        "/mmds/config",
        "/mmds",
        "/actions",
    ]
    mmds_payload = api_factory.payload_for("/mmds")
    assert mmds_payload["config"]["web_search"] == {
        "endpoint": "https://api.search.brave.com/res/v1/web/search",
        "format": "brave",
        "max_results": 10,
    }
    assert mmds_payload["config"]["host_services"] == {
        "llm_timeout_seconds": 120,
        "max_frame_bytes": 4 * 1024 * 1024,
    }
    assert "llm_max_request_bytes" not in mmds_payload["config"]["host_services"]
    # No `runtime` in this agent config, so the guest is told the safe default
    # rather than nothing at all.
    assert mmds_payload["config"]["runtime"] == {"timezone": "UTC"}
    assert "llm" not in mmds_payload["config"]
    assert "api_key" not in mmds_payload["config"]["web_search"]
    assert "credentials" not in mmds_payload["config"]
    assert "integrations" not in mmds_payload["config"]

    sandbox.stop()
    assert iptables_manager.cleaned is True
    assert tap_manager.destroyed == ["fc123456789abc"]
    assert cid_manager.released == [52]


def test_fire_sandbox_start_send_task_stop_lifecycle(tmp_path: Path) -> None:
    config = _build_firecracker_config(tmp_path)
    command_runner = _CopyingCommandRunner()
    tap_manager = _FakeTapManager(_build_allocation())
    iptables_manager = _FakeIptablesManager()
    cid_manager = _FakeCidManager(cid=52)
    api_factory = _FakeApiFactory()
    process_factory = _FakePopenFactory()
    socket_factory = _FakeSocketFactory(
        sockets=[
            _FakeConnectedSocket(
                recv_chunks=[b'OK 100\n{"type":"agent_ready"}\n'],
            )
        ]
    )
    sandbox = FireSandbox(
        firecracker_config=config,
        agent_config=_agent_config(
            model="openai/gpt-4.1-mini",
            api_key="sk-host",
            max_tokens=1024,
            temperature=0.2,
        ),
        tap_manager=tap_manager,
        iptables_manager=iptables_manager,
        cid_manager=cid_manager,
        api_client_factory=api_factory.make,
        command_runner=command_runner,
        popen_factory=process_factory,
        unix_socket_factory=socket_factory,
        temp_root=tmp_path,
        install_exit_handlers=False,
    )

    assert sandbox.is_running() is False
    sandbox.start()
    assert sandbox.is_running() is True
    assert tap_manager.create_calls == ["default"]
    assert socket_factory.sockets[0].sent == [b"CONNECT 5000\n"]

    sandbox.send_task(
        {
            "type": "task",
            "text": "hello",
            "session_id": "sess-1",
            "approval_mode": "review",
        }
    )
    sent_payloads = socket_factory.sockets[0].sent
    assert b'"type":"task"' in sent_payloads[1]
    assert b'"llm"' not in sent_payloads[1]

    sandbox.stop()
    sandbox.stop()
    assert sandbox.is_running() is False
    assert iptables_manager.cleaned is True
    assert tap_manager.destroyed == [_build_allocation().tap_name]


def _console_diagnostics_sandbox(
    tmp_path: Path,
) -> tuple[FireSandbox, _FakePopenFactory, _FakeSocketFactory]:
    process_factory = _FakePopenFactory()
    socket_factory = _FakeSocketFactory(
        sockets=[_FakeConnectedSocket(recv_chunks=[b'OK 100\n{"type":"agent_ready"}\n'])]
    )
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
        unix_socket_factory=socket_factory,
        temp_root=tmp_path,
        install_exit_handlers=False,
    )
    return sandbox, process_factory, socket_factory


def test_fire_sandbox_threads_console_path_to_factory(tmp_path: Path) -> None:
    sandbox, process_factory, _ = _console_diagnostics_sandbox(tmp_path)
    sandbox.start(session_id="sess-1")
    try:
        assert len(process_factory.console_paths) == 1
        console_path = process_factory.console_paths[0]
        assert console_path is not None
        assert console_path.endswith("console.log")
    finally:
        sandbox.stop()


def test_unexpected_disconnect_surfaces_redacted_guest_console_tail(tmp_path: Path) -> None:
    sandbox, _, _ = _console_diagnostics_sandbox(tmp_path)
    sandbox.start(session_id="sess-1")
    try:
        # Simulate the guest writing a fatal traceback to its serial console
        # (captured by the host) right before the agent process dies.
        assert sandbox._console_log_path is not None
        sandbox._console_log_path.write_text(
            "=== STRANGECLAW GUEST FATAL ===\n"
            "Traceback (most recent call last):\n"
            '  File "agent/subagents.py", line 99, in run\n'
            "RuntimeError: boom token=sk-should-be-redacted\n",
            encoding="utf-8",
        )
        with pytest.raises(RuntimeError) as exc_info:
            sandbox.receive()
        message = str(exc_info.value)
        assert "Guest vsock connection closed unexpectedly." in message
        assert "STRANGECLAW GUEST FATAL" in message
        assert "agent/subagents.py" in message
        # The redaction patterns still apply to console content.
        assert "sk-should-be-redacted" not in message
    finally:
        sandbox.stop()


def test_fire_sandbox_reuses_started_vm_for_sequential_tasks(tmp_path: Path) -> None:
    config = _build_firecracker_config(tmp_path)
    command_runner = _CopyingCommandRunner()
    tap_manager = _FakeTapManager(_build_allocation())
    iptables_manager = _FakeIptablesManager()
    cid_manager = _FakeCidManager(cid=52)
    api_factory = _FakeApiFactory()
    process_factory = _FakePopenFactory()
    event_stream: list[dict[str, Any]] = [
        {"type": "agent_ready"},
        {"type": "message", "role": "plan", "content": {"steps": ["first"]}},
        {
            "type": "done",
            "success": True,
            "reply": "first done",
            "state": {"goal": "first", "history": []},
            "files": [],
        },
        {"type": "message", "role": "plan", "content": {"steps": ["second"]}},
        {
            "type": "done",
            "success": True,
            "reply": "second done",
            "state": {"goal": "second", "history": []},
            "files": [],
        },
    ]
    stream_chunk = b"OK 100\n" + "".join(encode_event(event) for event in event_stream).encode(
        "utf-8"
    )
    socket_factory = _FakeSocketFactory(sockets=[_FakeConnectedSocket(recv_chunks=[stream_chunk])])
    sandbox = FireSandbox(
        firecracker_config=config,
        agent_config=_agent_config(
            model="openai/gpt-4.1-mini",
            api_key="sk-host",
            max_tokens=1024,
            temperature=0.2,
        ),
        tap_manager=tap_manager,
        iptables_manager=iptables_manager,
        cid_manager=cid_manager,
        api_client_factory=api_factory.make,
        command_runner=command_runner,
        popen_factory=process_factory,
        unix_socket_factory=socket_factory,
        temp_root=tmp_path,
        install_exit_handlers=False,
    )

    sandbox.start(session_id="sess-persist")
    assert len(process_factory.processes) == 1
    assert tap_manager.create_calls == ["sess-persist"]

    sandbox.send_task(
        {
            "type": "task",
            "text": "first",
            "session_id": "sess-persist",
            "approval_mode": "auto",
        }
    )
    first_plan = sandbox.receive(timeout_seconds=1.0)
    first_done = sandbox.receive(timeout_seconds=1.0)
    assert first_plan is not None
    assert first_plan["role"] == "plan"
    assert first_done is not None
    assert first_done["reply"] == "first done"
    assert sandbox.is_running() is True

    sandbox.send_task(
        {
            "type": "task",
            "text": "second",
            "session_id": "sess-persist",
            "approval_mode": "auto",
        }
    )
    second_plan = sandbox.receive(timeout_seconds=1.0)
    second_done = sandbox.receive(timeout_seconds=1.0)
    assert second_plan is not None
    assert second_plan["role"] == "plan"
    assert second_done is not None
    assert second_done["reply"] == "second done"

    sent_payloads = socket_factory.sockets[0].sent
    assert len(process_factory.processes) == 1
    assert sent_payloads[0] == b"CONNECT 5000\n"
    assert b'"text":"first"' in sent_payloads[1]
    assert b'"text":"second"' in sent_payloads[2]

    sandbox.stop()
    assert tap_manager.destroyed == [_build_allocation().tap_name]


def test_fire_sandbox_persistent_vm_preserves_guest_file_state_between_tasks(
    tmp_path: Path,
) -> None:
    config = _build_firecracker_config(tmp_path)
    command_runner = _CopyingCommandRunner()
    tap_manager = _FakeTapManager(_build_allocation())
    iptables_manager = _FakeIptablesManager()
    cid_manager = _FakeCidManager(cid=52)
    api_factory = _FakeApiFactory()
    process_factory = _FakePopenFactory()
    event_stream: list[dict[str, Any]] = [
        {"type": "agent_ready"},
        {
            "type": "action",
            "tool": "shell",
            "args": {"command": "printf hello > /tmp/c9-persist.txt"},
            "result": {"exit_code": 0, "stdout": "", "stderr": ""},
        },
        {
            "type": "done",
            "success": True,
            "reply": "wrote file",
            "state": {"goal": "first", "history": []},
            "files": [],
        },
        {
            "type": "action",
            "tool": "shell",
            "args": {"command": "cat /tmp/c9-persist.txt"},
            "result": {"exit_code": 0, "stdout": "hello", "stderr": ""},
        },
        {
            "type": "done",
            "success": True,
            "reply": "read file",
            "state": {"goal": "second", "history": []},
            "files": [],
        },
    ]
    socket_factory = _FakeSocketFactory(
        sockets=[
            _FakeConnectedSocket(
                recv_chunks=[
                    b"OK 100\n"
                    + "".join(encode_event(event) for event in event_stream).encode("utf-8")
                ]
            )
        ]
    )
    sandbox = FireSandbox(
        firecracker_config=config,
        agent_config=_agent_config(
            model="openai/gpt-4.1-mini",
            api_key="sk-host",
            max_tokens=1024,
            temperature=0.2,
        ),
        tap_manager=tap_manager,
        iptables_manager=iptables_manager,
        cid_manager=cid_manager,
        api_client_factory=api_factory.make,
        command_runner=command_runner,
        popen_factory=process_factory,
        unix_socket_factory=socket_factory,
        temp_root=tmp_path,
        install_exit_handlers=False,
    )

    sandbox.start(session_id="sess-file-persist")
    sandbox.send_task(
        {
            "type": "task",
            "text": "write persistent file",
            "session_id": "sess-file-persist",
            "approval_mode": "auto",
        }
    )
    first_action = sandbox.receive(timeout_seconds=1.0)
    first_done = sandbox.receive(timeout_seconds=1.0)
    sandbox.send_task(
        {
            "type": "task",
            "text": "read persistent file",
            "session_id": "sess-file-persist",
            "approval_mode": "auto",
        }
    )
    second_action = sandbox.receive(timeout_seconds=1.0)
    second_done = sandbox.receive(timeout_seconds=1.0)

    try:
        assert len(process_factory.processes) == 1
        assert first_action is not None
        assert first_action["tool"] == "shell"
        assert first_action["args"]["command"] == "printf hello > /tmp/c9-persist.txt"
        assert first_done is not None
        assert first_done["reply"] == "wrote file"
        assert second_action is not None
        assert second_action["args"]["command"] == "cat /tmp/c9-persist.txt"
        assert second_action["result"]["stdout"] == "hello"
        assert second_done is not None
        assert second_done["reply"] == "read file"
    finally:
        sandbox.stop()


def test_fire_sandbox_send_task_requires_running_vm(tmp_path: Path) -> None:
    sandbox = FireSandbox(
        firecracker_config=_build_firecracker_config(tmp_path),
        agent_config=_agent_config(
            model="openai/gpt-4.1-mini",
            api_key="sk-host",
            max_tokens=1024,
            temperature=0.2,
        ),
        install_exit_handlers=False,
    )

    with pytest.raises(RuntimeError, match="FireSandbox is not running"):
        sandbox.send_task(
            {
                "type": "task",
                "text": "hello",
                "session_id": "sess-1",
                "approval_mode": "review",
            }
        )


def test_fire_sandbox_autonomous_event_stream_replan_read_and_done(tmp_path: Path) -> None:
    config = _build_firecracker_config(tmp_path)
    command_runner = _CopyingCommandRunner()
    tap_manager = _FakeTapManager(_build_allocation())
    iptables_manager = _FakeIptablesManager()
    cid_manager = _FakeCidManager(cid=52)
    api_factory = _FakeApiFactory()
    process_factory = _FakePopenFactory()

    event_stream: list[dict[str, Any]] = [
        {"type": "agent_ready"},
        {
            "type": "message",
            "role": "plan",
            "content": {
                "goal": "integration task",
                "steps": ["inspect"],
                "referenced_skills": [],
            },
        },
        {
            "type": "message",
            "role": "plan",
            "content": {
                "goal": "integration task",
                "steps": ["read reference", "finish"],
                "referenced_skills": ["demo"],
            },
        },
        {
            "type": "action",
            "tool": "agent_read_skill_file",
            "args": {"skill": "demo", "path": "references/notes.md"},
            "result": {"exit_code": 0, "stdout": "skill-reference-content\n", "stderr": ""},
        },
        {
            "type": "action",
            "tool": "shell",
            "args": {"command": "printf integrated"},
            "result": {"exit_code": 0, "stdout": "integrated", "stderr": ""},
        },
        {
            "type": "done",
            "success": True,
            "reply": "autonomous done",
            "state": {
                "goal": "integration task",
                "plan": {"steps": ["read reference", "finish"], "referenced_skills": ["demo"]},
                "history": [],
                "summary": "",
            },
            "files": [
                {
                    "path": "artifact.txt",
                    "content_b64": "aW50ZWdyYXRlZA==",
                    "size_bytes": 10,
                }
            ],
        },
    ]
    stream_chunk = b"OK 100\n" + "".join(encode_event(event) for event in event_stream).encode(
        "utf-8"
    )
    socket_factory = _FakeSocketFactory(sockets=[_FakeConnectedSocket(recv_chunks=[stream_chunk])])

    sandbox = FireSandbox(
        firecracker_config=config,
        agent_config=_agent_config(
            model="openai/gpt-4.1-mini",
            api_key="sk-host",
            max_tokens=1024,
            temperature=0.2,
        ),
        tap_manager=tap_manager,
        iptables_manager=iptables_manager,
        cid_manager=cid_manager,
        api_client_factory=api_factory.make,
        command_runner=command_runner,
        popen_factory=process_factory,
        unix_socket_factory=socket_factory,
        temp_root=tmp_path,
        install_exit_handlers=False,
    )

    task = {
        "type": "task",
        "text": "integration task",
        "session_id": "sess-c33g-fire",
        "approval_mode": "auto",
    }
    sandbox.run(task)
    events: list[dict[str, Any]] = []
    while True:
        event = sandbox.receive(timeout_seconds=1.0)
        assert event is not None
        events.append(event)
        if event.get("type") == "done":
            break

    # Capture preboot payload assertions before stop() issues CtrlAltDel API calls.
    mmds_payload = api_factory.payload_for("/mmds")

    try:
        # Fire task events do not carry LLM config.
        sent_payloads = socket_factory.sockets[0].sent
        assert sent_payloads[0] == b"CONNECT 5000\n"
        assert b'"type":"task"' in sent_payloads[1]
        assert b'"approval_mode":"auto"' in sent_payloads[1]
        assert b'"llm"' not in sent_payloads[1]
        assert "llm" not in mmds_payload["config"]
        assert mmds_payload["config"]["skills"]["max_file_chars"] == 20000
        assert mmds_payload["config"]["host_services"] == {
            "llm_timeout_seconds": 120,
            "max_frame_bytes": 4 * 1024 * 1024,
        }

        # Deterministic autonomous loop stream includes replan, skill-file read, and done.
        plan_events = [
            event
            for event in events
            if event.get("type") == "message" and event.get("role") == "plan"
        ]
        assert len(plan_events) == 2
        read_actions = [
            event
            for event in events
            if event.get("type") == "action" and event.get("tool") == "agent_read_skill_file"
        ]
        assert read_actions
        assert read_actions[0]["result"]["exit_code"] == 0

        done_event = events[-1]
        assert done_event["type"] == "done"
        assert done_event["success"] is True
        assert done_event["reply"] == "autonomous done"
        assert done_event["files"]
        assert done_event["files"][0]["path"] == "artifact.txt"
        assert not done_event["files"][0]["path"].startswith("/")
    finally:
        sandbox.stop()


def test_fire_sandbox_handles_broker_requests_without_adapter_visibility(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reflected_token = "fire-broker-secret-token"
    monkeypatch.setattr(
        "sandbox.fire.load_secrets",
        lambda: {
            "notion": {
                "name": "notion",
                "auth_type": "bearer",
                "token": reflected_token,
                "allowed_hosts": ["api.notion.com"],
                "allowed_methods": ["GET"],
                "allowed_paths": ["/v1/*"],
                "protected_headers": ["Authorization"],
                "default_headers": {},
                "max_response_bytes": 4096,
                "rate_limit": None,
            }
        },
    )
    monkeypatch.setattr(
        "sandbox.broker.RequestBroker._handle_list_integrations",
        lambda self, payload: {  # noqa: ARG005
            "success": True,
            "integrations": ["notion"],
            "echo": reflected_token,
        },
    )

    config = _build_firecracker_config(tmp_path)
    command_runner = _CopyingCommandRunner()
    tap_manager = _FakeTapManager(_build_allocation())
    iptables_manager = _FakeIptablesManager()
    cid_manager = _FakeCidManager(cid=52)
    api_factory = _FakeApiFactory()
    process_factory = _FakePopenFactory()

    event_stream: list[dict[str, Any]] = [
        {"type": "agent_ready"},
        {
            "type": "broker_request",
            "request_id": "req-1",
            "service": "broker",
            "payload": {"action": "list_integrations"},
        },
        {"type": "message", "role": "status", "content": "working"},
        {
            "type": "done",
            "success": True,
            "reply": "ok",
            "state": {"goal": "x"},
            "files": [],
        },
    ]
    stream_chunk = b"OK 100\n" + "".join(encode_event(event) for event in event_stream).encode(
        "utf-8"
    )
    socket_factory = _FakeSocketFactory(sockets=[_FakeConnectedSocket(recv_chunks=[stream_chunk])])
    sandbox = FireSandbox(
        firecracker_config=config,
        agent_config=_agent_config(
            model="openai/gpt-4.1-mini",
            api_key="sk-host",
            max_tokens=1024,
            temperature=0.2,
        ),
        tap_manager=tap_manager,
        iptables_manager=iptables_manager,
        cid_manager=cid_manager,
        api_client_factory=api_factory.make,
        command_runner=command_runner,
        popen_factory=process_factory,
        unix_socket_factory=socket_factory,
        temp_root=tmp_path,
        install_exit_handlers=False,
    )

    try:
        sandbox.run(
            {
                "type": "task",
                "text": "broker roundtrip",
                "session_id": "sess-broker-fire",
                "approval_mode": "auto",
            }
        )
        event_one = sandbox.receive(timeout_seconds=1.0)
        event_two = sandbox.receive(timeout_seconds=1.0)
        assert event_one == {"type": "message", "role": "status", "content": "working"}
        assert event_two is not None
        assert event_two["type"] == "done"

        sent_payloads = socket_factory.sockets[0].sent
        decoded_sent = [
            payload.decode("utf-8", errors="replace")
            for payload in sent_payloads
            if payload.startswith(b"{")
        ]
        assert any('"type":"broker_response"' in payload for payload in decoded_sent)
        assert any('"request_id":"req-1"' in payload for payload in decoded_sent)
        broker_payloads = [
            payload for payload in decoded_sent if '"type":"broker_response"' in payload
        ]
        assert broker_payloads
        for payload in broker_payloads:
            assert reflected_token not in payload
            assert "[REDACTED]" in payload
    finally:
        sandbox.stop()


@responses.activate
def test_fire_sandbox_broker_http_fetch_search_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github_token = "ghp-fire-integration-token"
    search_token = "brave-fire-integration-token"
    credentials = {
        "github": {
            "auth_type": "bearer",
            "token": github_token,
            "allowed_hosts": ["api.github.com"],
            "allowed_methods": ["GET"],
            "allowed_paths": ["/user/repos"],
            "protected_headers": ["Authorization"],
            "default_headers": {"Accept": "application/json"},
            "max_response_bytes": 4096,
            "rate_limit": None,
        },
        "_web_search": {
            "auth_type": "header",
            "header_name": "X-Subscription-Token",
            "token": search_token,
            "allowed_hosts": ["api.search.brave.com"],
            "allowed_methods": ["GET"],
            "allowed_paths": ["/*"],
            "protected_headers": ["Authorization"],
            "default_headers": {},
            "max_response_bytes": 4096,
            "rate_limit": None,
        },
    }
    monkeypatch.setattr("sandbox.fire.load_secrets", lambda: credentials)
    monkeypatch.setattr(
        "sandbox.broker.socket.getaddrinfo",
        lambda host, port: [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                ("93.184.216.34", int(port or 443)),
            )
        ],
    )
    responses.get(
        "https://api.github.com/user/repos",
        json=[{"name": "strangeclaw"}],
        headers={"X-Test": "github"},
    )
    responses.get(
        "https://example.com/page",
        body="<html><body><h1>Fire raw HTML</h1></body></html>",
        headers={"Content-Type": "text/html"},
    )
    responses.get(
        "https://api.search.brave.com/res/v1/web/search",
        json={
            "web": {
                "results": [
                    {
                        "title": "Fire Result",
                        "url": "https://example.com/page",
                        "description": "Fire search snippet",
                    }
                ]
            }
        },
        match=[
            responses.matchers.query_param_matcher(
                {"q": "strangeclaw fire"},
                strict_match=True,
            )
        ],
    )

    config = _build_firecracker_config(tmp_path)
    api_factory = _FakeApiFactory()
    event_stream: list[dict[str, Any]] = [
        {"type": "agent_ready"},
        {
            "type": "broker_request",
            "request_id": "http-1",
            "service": "broker",
            "payload": {
                "action": "http_request",
                "integration": "github",
                "method": "GET",
                "url": "https://api.github.com/user/repos",
                "headers": {},
                "body": None,
            },
        },
        {
            "type": "broker_request",
            "request_id": "fetch-1",
            "service": "broker",
            "payload": {"action": "web_fetch", "url": "https://example.com/page"},
        },
        {
            "type": "broker_request",
            "request_id": "search-1",
            "service": "broker",
            "payload": {"action": "web_search", "query": "strangeclaw fire"},
        },
        {
            "type": "action",
            "tool": "shell",
            "args": {"command": "curl -s https://example.com"},
            "result": {
                "exit_code": 0,
                "stdout": "<html><title>Example Domain</title></html>",
                "stderr": "",
            },
        },
        {
            "type": "done",
            "success": True,
            "reply": "fire broker done",
            "state": {"goal": "broker fire", "history": []},
            "files": [],
        },
    ]
    socket_factory = _FakeSocketFactory(
        sockets=[
            _FakeConnectedSocket(
                recv_chunks=[
                    b"OK 100\n"
                    + "".join(encode_event(event) for event in event_stream).encode("utf-8")
                ]
            )
        ]
    )
    agent_config = _agent_config(
        model="openai/gpt-4.1-mini",
        api_key="sk-host-fire-llm-key",
        max_tokens=1024,
        temperature=0.2,
    )
    sandbox = FireSandbox(
        firecracker_config=config,
        agent_config=agent_config,
        tap_manager=_FakeTapManager(_build_allocation()),
        iptables_manager=_FakeIptablesManager(),
        cid_manager=_FakeCidManager(cid=52),
        api_client_factory=api_factory.make,
        command_runner=_CopyingCommandRunner(),
        popen_factory=_FakePopenFactory(),
        unix_socket_factory=socket_factory,
        temp_root=tmp_path,
        install_exit_handlers=False,
    )

    try:
        sandbox.run(
            {
                "type": "task",
                "text": "fire broker end to end",
                "session_id": "sess-fire-broker-e2e",
                "approval_mode": "auto",
            }
        )
        action = sandbox.receive(timeout_seconds=1.0)
        done = sandbox.receive(timeout_seconds=1.0)
        assert action is not None
        assert action["tool"] == "shell"
        assert action["args"]["command"] == "curl -s https://example.com"
        assert "Example Domain" in action["result"]["stdout"]
        assert done is not None
        assert done["type"] == "done"

        sent_events = _decode_sent_events(socket_factory.sockets[0])
        broker_responses = [
            event for event in sent_events if event.get("type") == "broker_response"
        ]
        by_id = {event["request_id"]: event for event in broker_responses}
        assert set(by_id) == {"http-1", "fetch-1", "search-1"}

        http_payload = by_id["http-1"]["payload"]
        assert http_payload["success"] is True
        assert http_payload["status_code"] == 200
        assert http_payload["headers"]["X-Test"] == "github"
        assert "strangeclaw" in http_payload["body"]

        fetch_payload = by_id["fetch-1"]["payload"]
        assert fetch_payload["success"] is True
        assert fetch_payload["status_code"] == 200
        assert "Fire raw HTML" in fetch_payload["body"]
        assert set(fetch_payload) == {
            "success",
            "status_code",
            "headers",
            "body",
            "truncated",
        }

        search_payload = by_id["search-1"]["payload"]
        assert search_payload == {
            "success": True,
            "results": [
                {
                    "title": "Fire Result",
                    "url": "https://example.com/page",
                    "snippet": "Fire search snippet",
                }
            ],
        }

        rendered_sent = json.dumps(sent_events, ensure_ascii=True, sort_keys=True)
        rendered_mmds = json.dumps(
            api_factory.payload_for("/mmds"),
            ensure_ascii=True,
            sort_keys=True,
        )
        assert github_token not in rendered_sent
        assert search_token not in rendered_sent
        assert "sk-host-fire-llm-key" not in rendered_sent
        assert github_token not in rendered_mmds
        assert search_token not in rendered_mmds
        assert "sk-host-fire-llm-key" not in rendered_mmds
        assert "llm" not in api_factory.payload_for("/mmds")["config"]
        assert api_factory.payload_for("/mmds")["config"]["host_services"] == {
            "llm_timeout_seconds": 120,
            "max_frame_bytes": 4 * 1024 * 1024,
        }
    finally:
        sandbox.stop()


def test_fire_sandbox_web_fetch_ssrf_denial_round_trip(tmp_path: Path) -> None:
    config = _build_firecracker_config(tmp_path)
    event_stream: list[dict[str, Any]] = [
        {"type": "agent_ready"},
        {
            "type": "broker_request",
            "request_id": "fetch-denied",
            "service": "broker",
            "payload": {"action": "web_fetch", "url": "http://127.0.0.1/private"},
        },
        {
            "type": "done",
            "success": False,
            "reply": "denied",
            "state": {"goal": "fetch"},
            "files": [],
        },
    ]
    socket_factory = _FakeSocketFactory(
        sockets=[
            _FakeConnectedSocket(
                recv_chunks=[
                    b"OK 100\n"
                    + "".join(encode_event(event) for event in event_stream).encode("utf-8")
                ]
            )
        ]
    )
    sandbox = FireSandbox(
        firecracker_config=config,
        agent_config=_agent_config(
            model="openai/gpt-4.1-mini",
            api_key="sk-host",
            max_tokens=1024,
            temperature=0.2,
        ),
        tap_manager=_FakeTapManager(_build_allocation()),
        iptables_manager=_FakeIptablesManager(),
        cid_manager=_FakeCidManager(cid=52),
        api_client_factory=_FakeApiFactory().make,
        command_runner=_CopyingCommandRunner(),
        popen_factory=_FakePopenFactory(),
        unix_socket_factory=socket_factory,
        temp_root=tmp_path,
        install_exit_handlers=False,
    )

    try:
        sandbox.run(
            {
                "type": "task",
                "text": "fire ssrf",
                "session_id": "sess-fire-ssrf",
                "approval_mode": "auto",
            }
        )
        done = sandbox.receive(timeout_seconds=1.0)
        assert done is not None
        assert done["type"] == "done"
        broker_response = next(
            event
            for event in _decode_sent_events(socket_factory.sockets[0])
            if event.get("request_id") == "fetch-denied"
        )
        payload = broker_response["payload"]
        assert payload["success"] is False
        assert payload["error"] == "policy_denied"
        assert payload["integration"] == "_web_fetch"
        assert "SSRF" in payload["reason"]
    finally:
        sandbox.stop()


def test_fire_sandbox_registers_llm_host_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sandbox.fire.load_secrets", lambda: {})
    service_configs: list[dict[str, Any]] = []

    class FakeLLMService:
        def __init__(self, config: dict[str, Any]) -> None:
            service_configs.append(config)

        def handle(self, payload: dict[str, Any]) -> dict[str, Any]:
            assert payload == {"action": "count_tokens", "messages": []}
            return {"success": True, "tokens": 7}

    monkeypatch.setattr("sandbox.fire.LLMService", FakeLLMService)

    config = _build_firecracker_config(tmp_path)
    socket_factory = _FakeSocketFactory(
        sockets=[
            _FakeConnectedSocket(
                recv_chunks=[
                    b"OK 100\n"
                    + encode_event({"type": "agent_ready"}).encode("utf-8")
                    + encode_event(
                        {
                            "type": "broker_request",
                            "request_id": "llm-1",
                            "service": "llm",
                            "payload": {"action": "count_tokens", "messages": []},
                        }
                    ).encode("utf-8")
                    + encode_event(
                        {
                            "type": "done",
                            "success": True,
                            "reply": "ok",
                            "state": {},
                            "files": [],
                        }
                    ).encode("utf-8")
                ]
            )
        ]
    )
    agent_config = _agent_config(
        model="openai/gpt-4.1-mini",
        api_key="sk-host",
        max_tokens=1024,
        temperature=0.2,
    )
    agent_config["host_services"] = {
        "llm_timeout_seconds": 17,
        "llm_max_request_bytes": 12345,
    }
    sandbox = FireSandbox(
        firecracker_config=config,
        agent_config=agent_config,
        tap_manager=_FakeTapManager(_build_allocation()),
        iptables_manager=_FakeIptablesManager(),
        cid_manager=_FakeCidManager(cid=52),
        api_client_factory=_FakeApiFactory().make,
        command_runner=_CopyingCommandRunner(),
        popen_factory=_FakePopenFactory(),
        unix_socket_factory=socket_factory,
        temp_root=tmp_path,
        install_exit_handlers=False,
    )

    try:
        sandbox.run(
            {
                "type": "task",
                "text": "llm service",
                "session_id": "sess-llm-fire",
                "approval_mode": "auto",
            }
        )
        event = sandbox.receive(timeout_seconds=1.0)
        assert event is not None
        assert event["type"] == "done"
        assert service_configs == [agent_config]
        assert service_configs[0]["host_services"]["llm_max_request_bytes"] == 12345
        sent_payloads = [
            payload.decode("utf-8", errors="replace")
            for payload in socket_factory.sockets[0].sent
            if payload.startswith(b"{")
        ]
        assert any('"request_id":"llm-1"' in payload for payload in sent_payloads)
        assert any('"tokens":7' in payload for payload in sent_payloads)
    finally:
        sandbox.stop()


def test_fire_sandbox_llm_proxy_complete_round_trip_and_transient_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sandbox.fire.load_secrets", lambda: {})
    service_payloads: list[dict[str, Any]] = []

    class FakeLLMService:
        def __init__(self, config: dict[str, Any]) -> None:
            assert config["llm"]["api_key"] == "sk-host-fire-proxy"

        def handle(self, payload: dict[str, Any]) -> dict[str, Any]:
            service_payloads.append(payload)
            if len(service_payloads) == 1:
                return {"success": False, "error": "temporary host llm failure"}
            assert payload["action"] == "complete"
            assert payload["messages"] == [{"role": "user", "content": "continue"}]
            assert payload["action_schema"] == [{"name": "agent_done"}]
            return {
                "success": True,
                "text": "",
                "action": {
                    "tool": "agent_done",
                    "args": {"reply": "proxy ok"},
                    "reason": "complete",
                },
                "usage": {"input_tokens": 3, "output_tokens": 2},
            }

    monkeypatch.setattr("sandbox.fire.LLMService", FakeLLMService)

    config = _build_firecracker_config(tmp_path)
    socket_factory = _FakeSocketFactory(
        sockets=[
            _FakeConnectedSocket(
                recv_chunks=[
                    b"OK 100\n"
                    + encode_event({"type": "agent_ready"}).encode("utf-8")
                    + encode_event(
                        {
                            "type": "broker_request",
                            "request_id": "llm-fail",
                            "service": "llm",
                            "payload": {
                                "action": "complete",
                                "messages": [{"role": "user", "content": "continue"}],
                                "action_schema": [{"name": "agent_done"}],
                            },
                        }
                    ).encode("utf-8")
                    + encode_event(
                        {
                            "type": "action",
                            "tool": "agent_decision_error",
                            "args": {"category": "llm_runtime_error"},
                            "result": {
                                "exit_code": 1,
                                "stdout": "",
                                "stderr": "temporary host llm failure",
                            },
                        }
                    ).encode("utf-8")
                    + encode_event(
                        {
                            "type": "broker_request",
                            "request_id": "llm-ok",
                            "service": "llm",
                            "payload": {
                                "action": "complete",
                                "messages": [{"role": "user", "content": "continue"}],
                                "action_schema": [{"name": "agent_done"}],
                            },
                        }
                    ).encode("utf-8")
                    + encode_event(
                        {
                            "type": "done",
                            "success": True,
                            "reply": "proxy ok",
                            "state": {"goal": "llm proxy"},
                            "files": [],
                        }
                    ).encode("utf-8")
                ]
            )
        ]
    )
    sandbox = FireSandbox(
        firecracker_config=config,
        agent_config=_agent_config(
            model="openai/gpt-4.1-mini",
            api_key="sk-host-fire-proxy",
            max_tokens=1024,
            temperature=0.2,
        ),
        tap_manager=_FakeTapManager(_build_allocation()),
        iptables_manager=_FakeIptablesManager(),
        cid_manager=_FakeCidManager(cid=52),
        api_client_factory=_FakeApiFactory().make,
        command_runner=_CopyingCommandRunner(),
        popen_factory=_FakePopenFactory(),
        unix_socket_factory=socket_factory,
        temp_root=tmp_path,
        install_exit_handlers=False,
    )

    try:
        sandbox.run(
            {
                "type": "task",
                "text": "fire llm proxy",
                "session_id": "sess-fire-llm-proxy",
                "approval_mode": "auto",
            }
        )
        error_observation = sandbox.receive(timeout_seconds=1.0)
        done = sandbox.receive(timeout_seconds=1.0)
        assert error_observation is not None
        assert error_observation["tool"] == "agent_decision_error"
        assert error_observation["args"] == {"category": "llm_runtime_error"}
        assert done is not None
        assert done["reply"] == "proxy ok"

        broker_responses = [
            event
            for event in _decode_sent_events(socket_factory.sockets[0])
            if event.get("type") == "broker_response"
        ]
        by_id = {event["request_id"]: event for event in broker_responses}
        assert by_id["llm-fail"]["payload"] == {
            "success": False,
            "error": "temporary host llm failure",
        }
        assert by_id["llm-ok"]["payload"]["success"] is True
        assert by_id["llm-ok"]["payload"]["action"]["tool"] == "agent_done"
        assert len(service_payloads) == 2
    finally:
        sandbox.stop()


def test_fire_sandbox_connect_retries_with_new_socket(tmp_path: Path) -> None:
    config = _build_firecracker_config(tmp_path)
    vsock_path = tmp_path / "fire.vsock"
    vsock_path.write_text("", encoding="utf-8")

    first = _FakeConnectedSocket(connect_error=OSError("connection refused"))
    second = _FakeConnectedSocket(recv_chunks=[b"OK 101\n"])
    socket_factory = _FakeSocketFactory([first, second])
    sandbox = FireSandbox(
        firecracker_config=config,
        agent_config=_agent_config(
            model="openai/gpt-4.1-mini",
            api_key="sk-host",
            max_tokens=1024,
            temperature=0.2,
        ),
        tap_manager=_FakeTapManager(_build_allocation()),
        iptables_manager=_FakeIptablesManager(),
        cid_manager=_FakeCidManager(cid=52),
        api_client_factory=_FakeApiFactory().make,
        command_runner=_CopyingCommandRunner(),
        popen_factory=_FakePopenFactory(),
        unix_socket_factory=socket_factory,
        temp_root=tmp_path,
        sleep=lambda _seconds: None,
        install_exit_handlers=False,
    )
    sandbox._vsock_uds_path = vsock_path  # noqa: SLF001

    conn = sandbox._connect_vsock_with_retry(timeout_seconds=1.0)  # noqa: SLF001
    assert conn is second
    assert len(socket_factory.sockets) == 2


def test_fire_sandbox_run_raises_boot_error_with_diagnostics(tmp_path: Path) -> None:
    config = _build_firecracker_config(tmp_path)
    command_runner = _CopyingCommandRunner()
    tap_manager = _FakeTapManager(_build_allocation())
    iptables_manager = _FakeIptablesManager()
    cid_manager = _FakeCidManager(cid=52)
    api_factory = _FakeApiFactory()
    process_factory = _FakePopenFactory()
    socket_factory = _FakeSocketFactory([_FakeConnectedSocket(recv_chunks=[b"BAD\n"])])

    sandbox = FireSandbox(
        firecracker_config=config,
        agent_config=_agent_config(
            model="openai/gpt-4.1-mini",
            api_key="sk-host",
            max_tokens=1024,
            temperature=0.2,
        ),
        tap_manager=tap_manager,
        iptables_manager=iptables_manager,
        cid_manager=cid_manager,
        api_client_factory=api_factory.make,
        command_runner=command_runner,
        popen_factory=process_factory,
        unix_socket_factory=socket_factory,
        temp_root=tmp_path,
        install_exit_handlers=False,
    )

    with pytest.raises(VMBootError, match="firecracker log tail"):
        sandbox.run(
            {
                "type": "task",
                "text": "hello",
                "session_id": "sess-2",
                "approval_mode": "review",
            }
        )


def test_fire_sandbox_boot_diagnostics_redacts_sensitive_log_content(tmp_path: Path) -> None:
    config = _build_firecracker_config(tmp_path)
    command_runner = _CopyingCommandRunner()
    tap_manager = _FakeTapManager(_build_allocation())
    iptables_manager = _FakeIptablesManager()
    cid_manager = _FakeCidManager(cid=52)
    process_factory = _SecretPopenFactory()
    socket_factory = _FakeSocketFactory([_FakeConnectedSocket(recv_chunks=[b"BAD\n"])])
    api_factory = _SecretApiFactory()

    sandbox = FireSandbox(
        firecracker_config=config,
        agent_config=_agent_config(
            model="openai/gpt-4.1-mini",
            api_key="sk-host",
            max_tokens=1024,
            temperature=0.2,
        ),
        tap_manager=tap_manager,
        iptables_manager=iptables_manager,
        cid_manager=cid_manager,
        api_client_factory=api_factory.make,
        command_runner=command_runner,
        popen_factory=process_factory,
        unix_socket_factory=socket_factory,
        temp_root=tmp_path,
        install_exit_handlers=False,
    )

    with pytest.raises(VMBootError) as excinfo:
        sandbox.run(
            {
                "type": "task",
                "text": "hello",
                "session_id": "sess-redact",
                "approval_mode": "review",
            }
        )

    err_text = str(excinfo.value)
    assert "sk-secret-stderr" not in err_text
    assert "sk-secret-log" not in err_text
    assert "[REDACTED]" in err_text


def test_fire_sandbox_stop_never_raises_and_is_idempotent(tmp_path: Path) -> None:
    config = _build_firecracker_config(tmp_path)
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()

    sandbox = FireSandbox(
        firecracker_config=config,
        agent_config=_agent_config(
            model="openai/gpt-4.1-mini",
            api_key="sk-host",
            max_tokens=1024,
            temperature=0.2,
        ),
        tap_manager=_RaisingTapManager(_build_allocation()),
        iptables_manager=_RaisingIptablesManager(),
        cid_manager=_RaisingCidManager(cid=52),
        api_client_factory=_FakeApiFactory().make,
        command_runner=_CopyingCommandRunner(),
        popen_factory=_FakePopenFactory(),
        unix_socket_factory=_FakeSocketFactory([]),
        temp_root=tmp_path,
        install_exit_handlers=False,
    )
    sandbox._allocation = _build_allocation()  # noqa: SLF001
    sandbox._guest_cid = 52  # noqa: SLF001
    sandbox._session_temp_dir = runtime_dir  # noqa: SLF001
    sandbox._process = cast(Any, _FakeProcess())  # noqa: SLF001

    sandbox.stop()
    sandbox.stop()

    assert not runtime_dir.exists()
    assert sandbox._allocation is None  # noqa: SLF001
    assert sandbox._guest_cid is None  # noqa: SLF001
    assert sandbox._session_temp_dir is None  # noqa: SLF001


def test_fire_sandbox_stop_exports_redacted_log_artifact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    config = _build_firecracker_config(
        tmp_path,
        log_export_enabled=True,
        log_export_max_bytes=128,
    )
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    log_path = runtime_dir / "firecracker.log"
    log_path.write_text(
        "\n".join(
            [
                "line-before-tail",
                "token=abc123",
                "Authorization: Bearer super-secret",
                "api_key=sk-test-secret-123456",
            ]
        ),
        encoding="utf-8",
    )

    sandbox = FireSandbox(
        firecracker_config=config,
        agent_config=_agent_config(
            model="openai/gpt-4.1-mini",
            api_key="sk-host",
            max_tokens=1024,
            temperature=0.2,
        ),
        tap_manager=_RaisingTapManager(_build_allocation()),
        iptables_manager=_RaisingIptablesManager(),
        cid_manager=_RaisingCidManager(cid=52),
        api_client_factory=_FakeApiFactory().make,
        command_runner=_CopyingCommandRunner(),
        popen_factory=_FakePopenFactory(),
        unix_socket_factory=_FakeSocketFactory([]),
        temp_root=tmp_path,
        install_exit_handlers=False,
    )
    sandbox._session_id = "sess-log-export"  # noqa: SLF001
    sandbox._log_path = log_path  # noqa: SLF001
    sandbox._session_temp_dir = runtime_dir  # noqa: SLF001
    sandbox._process = cast(Any, _FakeProcess())  # noqa: SLF001

    sandbox.stop()

    artifact = (
        tmp_path
        / ".strangeclaw"
        / "sessions"
        / "sess-log-export"
        / "outputs"
        / "system"
        / "firecracker.log.tail.txt"
    )
    assert artifact.exists()
    content = artifact.read_text(encoding="utf-8")
    assert "abc123" not in content
    assert "super-secret" not in content
    assert "sk-test-secret-123456" not in content
    assert "[REDACTED]" in content
    assert len(content.encode("utf-8")) <= 128 + 1


def _build_firecracker_config(
    tmp_path: Path,
    *,
    log_export_enabled: bool = False,
    log_export_max_bytes: int = 32 * 1024,
) -> FirecrackerConfig:
    binary = tmp_path / "firecracker"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    kernel = tmp_path / "vmlinux"
    kernel.write_text("kernel", encoding="utf-8")
    rootfs = tmp_path / "agent.ext4"
    rootfs.write_text("rootfs", encoding="utf-8")
    return FirecrackerConfig(
        binary=binary,
        kernel=kernel,
        rootfs=rootfs,
        vcpu=1,
        mem_mb=512,
        host_iface="eth0",
        boot_timeout=30,
        log_export_enabled=log_export_enabled,
        log_export_max_bytes=log_export_max_bytes,
    )


def _build_preboot_config(tmp_path: Path, **overrides: Any) -> FirePrebootConfig:
    rootfs_copy = tmp_path / "rootfs-copy.ext4"
    rootfs_copy.write_text("copy", encoding="utf-8")
    agent_config = _agent_config(
        model="openai/gpt-4.1-mini",
        api_key="sk-test",
        max_tokens=1024,
        temperature=0.2,
    )
    agent_config.pop("llm", None)
    params: dict[str, Any] = {
        "rootfs_path": rootfs_copy,
        "tap_name": "fc-testtap",
        "guest_mac": "06:00:AC:10:00:02",
        "guest_cid": 52,
        "vsock_uds_path": tmp_path / "fire.vsock",
        "log_path": tmp_path / "firecracker.log",
        "network": {
            "ip": "172.16.0.2",
            "gateway": "172.16.0.1",
            "netmask": "255.255.255.252",
            "dns": ["8.8.8.8", "1.1.1.1"],
        },
        "agent_config": agent_config,
    }
    params.update(overrides)
    return FirePrebootConfig(**params)


def _agent_config(
    model: str,
    api_key: str,
    max_tokens: int,
    temperature: float,
    api_base: str | None = None,
) -> dict[str, Any]:
    llm: dict[str, Any] = {
        "model": model,
        "api_key": api_key,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if api_base is not None:
        llm["api_base"] = api_base
    return {
        "llm": llm,
        "tools": {
            "shell": True,
            "web_search": True,
            "web_fetch": True,
            "http_request": True,
        },
        "web_search": {
            "endpoint": "https://api.search.brave.com/res/v1/web/search",
            "format": "brave",
            "max_results": 10,
        },
        "web_fetch": {"max_response_bytes": 524288},
        "skills": {"directory": "./skills", "max_file_chars": 20000},
        "approval_mode": "review",
        "max_iterations": 50,
        "context": {"token_budget": 4000, "summary_threshold": 10},
        "host_services": {
            "llm_timeout_seconds": 120,
            "llm_max_request_bytes": 2 * 1024 * 1024,
        },
    }


def _build_allocation() -> TapNetworkAllocation:
    return TapNetworkAllocation(
        session_id="session-test",
        session_index=0,
        tap_name="fc123456789abc",
        tap_ip="172.16.0.1",
        guest_ip="172.16.0.2",
        host_iface="eth0",
    )


def _decode_sent_events(socket: _FakeConnectedSocket) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for payload in socket.sent:
        if not payload.startswith(b"{"):
            continue
        for line in payload.decode("utf-8", errors="replace").splitlines():
            events.append(decode_event(line))
    return events


class _NoopClient:
    def put(self, path: str, payload: Mapping[str, Any]) -> None:
        del path
        del payload


@dataclass
class _FakeResponse:
    status: int
    body: str

    def read(self) -> bytes:
        return self.body.encode("utf-8")


class _FakeConnection:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response
        self.request_calls: list[dict[str, Any]] = []
        self.closed = False

    def request(
        self,
        method: str,
        url: str,
        body: str,
        headers: Mapping[str, str],
    ) -> None:
        self.request_calls.append(
            {
                "method": method,
                "url": url,
                "body": body,
                "headers": headers,
            }
        )

    def getresponse(self) -> _FakeResponse:
        return self._response

    def close(self) -> None:
        self.closed = True


class _FakeCommandRunner:
    def __init__(
        self,
        *,
        route_json: str,
        route_text: str,
        addr_outputs: list[str] | None = None,
        fail_link_del: bool = False,
    ) -> None:
        self._route_json = route_json
        self._route_text = route_text
        self._addr_outputs = list(addr_outputs or [])
        self._fail_link_del = fail_link_del
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        key = tuple(args)
        if key == ("ip", "-j", "route", "list", "default"):
            return subprocess.CompletedProcess(
                args=args,
                returncode=0,
                stdout=self._route_json,
                stderr="",
            )
        if key == ("ip", "route", "show", "default"):
            return subprocess.CompletedProcess(
                args=args,
                returncode=0,
                stdout=self._route_text,
                stderr="",
            )
        if key == ("ip", "-4", "-o", "addr", "show"):
            stdout = ""
            if self._addr_outputs:
                stdout = self._addr_outputs.pop(0)
            return subprocess.CompletedProcess(args=args, returncode=0, stdout=stdout, stderr="")
        if len(args) >= 4 and args[:3] == ["ip", "link", "del"] and self._fail_link_del:
            return subprocess.CompletedProcess(
                args=args,
                returncode=1,
                stdout="",
                stderr="Cannot find device",
            )
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")


class _ScriptedCommandRunner:
    def __init__(
        self,
        *,
        returncodes: dict[tuple[str, ...], list[int]] | None = None,
        outputs: dict[tuple[str, ...], str] | None = None,
        default_returncode: int = 0,
    ) -> None:
        self._returncodes = {key: list(values) for key, values in (returncodes or {}).items()}
        self._outputs = dict(outputs or {})
        self._default_returncode = default_returncode
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        key = tuple(args)
        returncode = self._default_returncode
        if key in self._returncodes and self._returncodes[key]:
            returncode = self._returncodes[key].pop(0)
        stdout = self._outputs.get(key, "")
        stderr = "" if returncode == 0 else "error"
        return subprocess.CompletedProcess(
            args=args,
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
        )

    def calls_as_tuples(self) -> list[tuple[str, ...]]:
        return [tuple(call) for call in self.calls]


class _CopyingCommandRunner:
    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        if len(args) == 4 and args[0] == "cp":
            source = Path(args[2])
            dest = Path(args[3])
            dest.write_bytes(source.read_bytes())
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")


class _FakeTapManager:
    def __init__(self, allocation: TapNetworkAllocation) -> None:
        self._allocation = allocation
        self.create_calls: list[str] = []
        self.destroyed: list[str] = []

    def create(self, *, session_id: str, max_retries: int = 16) -> TapNetworkAllocation:
        del max_retries
        self.create_calls.append(session_id)
        return self._allocation

    def destroy(self, tap_name: str) -> None:
        self.destroyed.append(tap_name)


class _FakeIptablesManager:
    def __init__(self) -> None:
        self.applied = False
        self.cleaned = False

    def apply(
        self,
        allocation: TapNetworkAllocation,
    ) -> None:
        del allocation
        self.applied = True

    def cleanup(
        self,
        allocation: TapNetworkAllocation,
    ) -> None:
        del allocation
        self.cleaned = True


class _RaisingIptablesManager:
    def apply(
        self,
        allocation: TapNetworkAllocation,
    ) -> None:
        del allocation

    def cleanup(
        self,
        allocation: TapNetworkAllocation,
    ) -> None:
        del allocation
        raise RuntimeError("cleanup failed")


class _FakeCidManager:
    def __init__(self, cid: int) -> None:
        self.allocated = cid
        self.released: list[int] = []

    def allocate(self, *, attempts: int = 10) -> int:
        del attempts
        return self.allocated

    def release(self, cid: int) -> None:
        self.released.append(cid)


class _RaisingCidManager:
    def __init__(self, cid: int) -> None:
        self.allocated = cid

    def allocate(self, *, attempts: int = 10) -> int:
        del attempts
        return self.allocated

    def release(self, cid: int) -> None:
        del cid
        raise RuntimeError("release failed")


class _FakeApiFactory:
    def __init__(self) -> None:
        self._clients: list[_FakeApiClient] = []

    def make(self, api_socket: str) -> _FakeApiClient:
        client = _FakeApiClient(api_socket=Path(api_socket))
        self._clients.append(client)
        return client

    def paths(self) -> list[str]:
        if not self._clients:
            return []
        return [path for path, _payload in self._clients[-1].calls]

    def payload_for(self, path: str) -> dict[str, Any]:
        if not self._clients:
            raise AssertionError("No API clients recorded.")
        for call_path, payload in self._clients[-1].calls:
            if call_path == path:
                return payload
        raise AssertionError(f"No payload recorded for path {path}.")


class _FakeApiClient:
    def __init__(self, api_socket: Path) -> None:
        self._api_socket = api_socket
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._vsock_uds: Path | None = None

    def put(self, path: str, payload: Mapping[str, Any]) -> None:
        self.calls.append((path, dict(payload)))
        if path == "/vsock":
            uds_path = payload.get("uds_path")
            if isinstance(uds_path, str):
                self._vsock_uds = Path(uds_path)
        if path == "/actions" and self._vsock_uds is not None:
            self._vsock_uds.write_text("", encoding="utf-8")


class _SecretApiFactory:
    def __init__(self) -> None:
        self._clients: list[_SecretApiClient] = []

    def make(self, api_socket: str) -> _SecretApiClient:
        client = _SecretApiClient(api_socket=Path(api_socket))
        self._clients.append(client)
        return client


class _SecretApiClient(_FakeApiClient):
    def put(self, path: str, payload: Mapping[str, Any]) -> None:
        super().put(path, payload)
        if path == "/logger":
            log_path = payload.get("log_path")
            if isinstance(log_path, str):
                Path(log_path).write_text(
                    "Authorization: Bearer sk-secret-log\n",
                    encoding="utf-8",
                )


class _FakePopenFactory:
    def __init__(self) -> None:
        self.processes: list[_FakeProcess] = []
        self.console_paths: list[str | None] = []

    def __call__(self, args: list[str], *, console_path: str | None = None) -> _FakeProcess:
        api_index = args.index("--api-sock") + 1
        api_path = Path(args[api_index])
        api_path.write_text("", encoding="utf-8")
        self.console_paths.append(console_path)
        process = _FakeProcess()
        self.processes.append(process)
        return process


class _SecretPopenFactory:
    def __call__(self, args: list[str], *, console_path: str | None = None) -> _FakeProcess:
        del console_path
        api_index = args.index("--api-sock") + 1
        api_path = Path(args[api_index])
        api_path.write_text("", encoding="utf-8")
        process = _FakeProcess()
        process.stderr = _FakeStderr("api_key=sk-secret-stderr")
        return process


class _FakeProcess:
    def __init__(self) -> None:
        self._running = True
        self.stderr = _FakeStderr("")

    def poll(self) -> int | None:
        return None if self._running else 0

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        self._running = False
        return 0

    def terminate(self) -> None:
        self._running = False

    def kill(self) -> None:
        self._running = False


class _FakeStderr:
    def __init__(self, content: str) -> None:
        self._content = content

    def read(self) -> str:
        return self._content


class _FakeSocketFactory:
    def __init__(self, sockets: list[_FakeConnectedSocket]) -> None:
        self.sockets = sockets
        self._index = 0

    def __call__(self) -> _FakeConnectedSocket:
        if self._index >= len(self.sockets):
            raise AssertionError("No more fake sockets configured.")
        sock = self.sockets[self._index]
        self._index += 1
        return sock


class _FakeConnectedSocket:
    def __init__(
        self,
        *,
        recv_chunks: list[bytes] | None = None,
        connect_error: Exception | None = None,
    ) -> None:
        self._recv_chunks = list(recv_chunks or [])
        self._connect_error = connect_error
        self.sent: list[bytes] = []
        self.closed = False

    def settimeout(self, timeout: float | None) -> None:
        del timeout

    def connect(self, address: Any) -> None:
        del address
        if self._connect_error is not None:
            raise self._connect_error

    def sendall(self, payload: bytes) -> None:
        self.sent.append(payload)

    def recv(self, bufsize: int) -> bytes:
        del bufsize
        if not self._recv_chunks:
            return b""
        return self._recv_chunks.pop(0)

    def close(self) -> None:
        self.closed = True


class _RaisingTapManager:
    def __init__(self, allocation: TapNetworkAllocation) -> None:
        self._allocation = allocation

    def create(self, *, session_id: str, max_retries: int = 16) -> TapNetworkAllocation:
        del session_id
        del max_retries
        return self._allocation

    def destroy(self, tap_name: str) -> None:
        del tap_name
        raise RuntimeError("destroy failed")


def test_guest_rootfs_dockerfile_ships_all_guest_agent_modules() -> None:
    """Every agent module must be shipped to the guest rootfs or explicitly host-only.

    The Fire guest runs the agent code baked into the rootfs by the Dockerfile,
    which copies an explicit allowlist of ``agent/*.py`` files. A module that
    exists in ``agent/`` but is neither in that allowlist nor declared host-only
    would import fine in Yolo yet raise ``ModuleNotFoundError`` in the guest
    (exactly how ``agent/subagents.py`` once crashed Fire-mode spawns).
    """
    project_root = Path(__file__).resolve().parents[1]
    agent_dir = project_root / "agent"
    dockerfile = (project_root / "firecracker" / "rootfs" / "Dockerfile").read_text(
        encoding="utf-8"
    )

    # Intentionally host-only modules (e.g. the direct LiteLLM client) that must
    # never be copied into the minimal guest. Keep in sync with the Dockerfile.
    host_only = {"llm.py"}

    all_modules = {path.name for path in agent_dir.glob("*.py")}
    # Ignore comment lines so a host-only module mentioned in prose (e.g. the
    # note explaining why agent/llm.py is excluded) is not mistaken for a COPY.
    copy_text = "\n".join(
        line for line in dockerfile.splitlines() if not line.lstrip().startswith("#")
    )
    shipped = set(re.findall(r"agent/([A-Za-z0-9_]+\.py)", copy_text))

    expected_guest_modules = all_modules - host_only
    missing = sorted(expected_guest_modules - shipped)
    assert not missing, f"agent modules not shipped to guest rootfs: {missing}"

    # And nothing host-only sneaks into the guest image.
    assert not (shipped & host_only), "host-only module copied into guest rootfs"


class _EndlessNoNewlineSocket:
    """A peer that streams bytes forever and never sends a frame delimiter."""

    def __init__(self, chunk: bytes = b"x" * 4096) -> None:
        self._chunk = chunk
        self.recv_calls = 0
        self.closed = False
        self.sent: list[bytes] = []

    def settimeout(self, timeout: float | None) -> None:
        del timeout

    def connect(self, address: Any) -> None:
        del address

    def sendall(self, payload: bytes) -> None:
        self.sent.append(payload)

    def recv(self, bufsize: int) -> bytes:
        del bufsize
        self.recv_calls += 1
        return self._chunk

    def close(self) -> None:
        self.closed = True


def _frame_reader_sandbox(tmp_path: Path, *, max_frame_bytes: int) -> FireSandbox:
    agent_config = _agent_config(
        model="openai/gpt-4.1-mini",
        api_key="sk-host",
        max_tokens=1024,
        temperature=0.2,
    )
    agent_config["host_services"] = {
        "llm_timeout_seconds": 120,
        "llm_max_request_bytes": 1024,
        "max_frame_bytes": max_frame_bytes,
    }
    return FireSandbox(
        firecracker_config=_build_firecracker_config(tmp_path),
        agent_config=agent_config,
        temp_root=tmp_path,
        install_exit_handlers=False,
    )


def test_fire_recv_buffer_is_bounded_for_stream_without_newline(tmp_path: Path) -> None:
    """A guest that never sends a newline must fail fast, not grow the host buffer."""
    cap = 64 * 1024
    sandbox = _frame_reader_sandbox(tmp_path, max_frame_bytes=cap)
    conn = _EndlessNoNewlineSocket()
    sandbox._vsock_conn = cast(Any, conn)

    with pytest.raises(RuntimeError, match=r"exceeded max_frame_bytes \(65536\)"):
        sandbox._receive_raw_event(timeout_seconds=30.0)

    # Bounded: the reader stopped within one chunk of the cap instead of looping.
    assert conn.recv_calls <= (cap // 4096) + 1
    # Clean: decoder state is reset and the connection is dropped.
    assert sandbox._recv_buffer == ""
    assert conn.closed is True
    assert sandbox._vsock_conn is None
    # The failed stream is never resumed.
    with pytest.raises(RuntimeError, match=r"exceeded max_frame_bytes"):
        sandbox._receive_raw_event(timeout_seconds=30.0)


def test_fire_recv_buffer_cap_survives_receive_timeouts(tmp_path: Path) -> None:
    """The cap applies to buffer state accumulated across separate receive calls."""
    sandbox = _frame_reader_sandbox(tmp_path, max_frame_bytes=8192)
    sandbox._recv_buffer = "y" * 8000
    conn = _EndlessNoNewlineSocket(chunk=b"z" * 500)
    sandbox._vsock_conn = cast(Any, conn)

    with pytest.raises(RuntimeError, match=r"exceeded max_frame_bytes"):
        sandbox._receive_raw_event(timeout_seconds=30.0)

    assert conn.recv_calls == 1
    assert sandbox._recv_buffer == ""


def test_fire_receive_reports_truncated_final_frame_on_eof(tmp_path: Path) -> None:
    sandbox = _frame_reader_sandbox(tmp_path, max_frame_bytes=64 * 1024)
    conn = _FakeConnectedSocket(recv_chunks=[b'{"type":"do'])
    sandbox._vsock_conn = cast(Any, conn)

    with pytest.raises(RuntimeError, match=r"truncated final frame of 11 bytes"):
        sandbox._receive_raw_event(timeout_seconds=30.0)
    assert sandbox._recv_buffer == ""


def test_fire_receive_reports_clean_eof_without_truncation_note(tmp_path: Path) -> None:
    sandbox = _frame_reader_sandbox(tmp_path, max_frame_bytes=64 * 1024)
    conn = _FakeConnectedSocket(recv_chunks=[])
    sandbox._vsock_conn = cast(Any, conn)

    with pytest.raises(RuntimeError) as excinfo:
        sandbox._receive_raw_event(timeout_seconds=30.0)
    assert "closed unexpectedly" in str(excinfo.value)
    assert "truncated final frame" not in str(excinfo.value)


def test_fire_receive_handles_normal_and_split_frames_under_cap(tmp_path: Path) -> None:
    """Normal traffic, including frames split across reads, is unaffected."""
    sandbox = _frame_reader_sandbox(tmp_path, max_frame_bytes=64 * 1024)
    conn = _FakeConnectedSocket(
        recv_chunks=[
            b'{"type":"agent_read',
            b'y"}\n{"type":"st',
            b'op"}\n',
        ]
    )
    sandbox._vsock_conn = cast(Any, conn)

    assert sandbox._receive_raw_event(timeout_seconds=30.0) == {"type": "agent_ready"}
    assert sandbox._receive_raw_event(timeout_seconds=30.0) == {"type": "stop"}
    assert sandbox._recv_buffer == ""


def test_fire_handshake_line_read_is_bounded(tmp_path: Path) -> None:
    sandbox = _frame_reader_sandbox(tmp_path, max_frame_bytes=16 * 1024)
    conn = _EndlessNoNewlineSocket()

    with pytest.raises(VMBootError, match=r"handshake line exceeded max_frame_bytes"):
        sandbox._recv_line_bytes(cast(Any, conn), timeout_seconds=1.0)

    assert conn.recv_calls <= (16 * 1024 // 4096) + 1


def test_fire_handshake_line_read_reports_truncation_on_eof(tmp_path: Path) -> None:
    sandbox = _frame_reader_sandbox(tmp_path, max_frame_bytes=16 * 1024)
    conn = _FakeConnectedSocket(recv_chunks=[b"OK 10"])

    with pytest.raises(VMBootError, match=r"truncated handshake line of 5 bytes"):
        sandbox._recv_line_bytes(cast(Any, conn), timeout_seconds=1.0)


def test_fire_handshake_remainder_respects_frame_cap(tmp_path: Path) -> None:
    """The handshake remainder is appended through the same bounded path."""
    sandbox = _frame_reader_sandbox(tmp_path, max_frame_bytes=1024)
    conn = _FakeConnectedSocket(recv_chunks=[b"OK 100\n" + b"q" * 2048])

    with pytest.raises(RuntimeError, match=r"exceeded max_frame_bytes"):
        sandbox._recv_line_bytes(cast(Any, conn), timeout_seconds=1.0)
    assert sandbox._recv_buffer == ""


def test_fire_handshake_remainder_is_kept_under_the_cap(tmp_path: Path) -> None:
    sandbox = _frame_reader_sandbox(tmp_path, max_frame_bytes=64 * 1024)
    conn = _FakeConnectedSocket(recv_chunks=[b'OK 100\n{"type":"agent_ready"}\n'])

    assert sandbox._recv_line_bytes(cast(Any, conn), timeout_seconds=1.0) == b"OK 100"
    assert sandbox._recv_buffer == '{"type":"agent_ready"}\n'


def test_fire_max_frame_bytes_defaults_when_unconfigured(tmp_path: Path) -> None:
    sandbox = FireSandbox(
        firecracker_config=_build_firecracker_config(tmp_path),
        agent_config=_agent_config(
            model="openai/gpt-4.1-mini",
            api_key="sk-host",
            max_tokens=1024,
            temperature=0.2,
        ),
        temp_root=tmp_path,
        install_exit_handlers=False,
    )
    assert sandbox._max_frame_bytes == 4 * 1024 * 1024
    assert sandbox._max_frame_bytes > DEFAULT_LLM_MAX_REQUEST_BYTES


def _frame_cap_agent_config(max_frame_bytes: int | None) -> dict[str, Any]:
    agent_config = _agent_config(
        model="openai/gpt-4.1-mini",
        api_key="sk-host",
        max_tokens=1024,
        temperature=0.2,
    )
    host_services: dict[str, Any] = {
        "llm_timeout_seconds": 120,
        "llm_max_request_bytes": 2 * 1024 * 1024,
    }
    if max_frame_bytes is not None:
        host_services["max_frame_bytes"] = max_frame_bytes
    agent_config["host_services"] = host_services
    return agent_config


def test_mmds_sanitizer_publishes_configured_max_frame_bytes() -> None:
    """The frame cap must survive MMDS sanitization, or the guest cannot honour it."""
    sanitized = _sanitize_agent_config_for_mmds(_frame_cap_agent_config(16 * 1024 * 1024))

    assert sanitized["host_services"]["max_frame_bytes"] == 16 * 1024 * 1024
    # Host-only policy limits still stay behind the boundary.
    assert "llm_max_request_bytes" not in sanitized["host_services"]


def test_mmds_sanitizer_falls_back_to_default_max_frame_bytes() -> None:
    sanitized = _sanitize_agent_config_for_mmds(_frame_cap_agent_config(None))

    assert sanitized["host_services"]["max_frame_bytes"] == 4 * 1024 * 1024


def test_llm_config_fallback_template_derives_its_own_frame_cap() -> None:
    """The llm_config fallback template must derive its cap, not hardcode a literal.

    It is the one host_services block that never passes through config.py, so a
    hardcoded constant here would silently stop matching the derivation rule if
    either default moved.
    """
    template = _coerce_agent_config_template(
        llm_config={"model": "m", "api_key": "k"}, agent_config=None
    )
    host_services = template["host_services"]

    assert host_services["llm_max_request_bytes"] == DEFAULT_LLM_MAX_REQUEST_BYTES
    assert host_services["max_frame_bytes"] == derive_max_frame_bytes(DEFAULT_LLM_MAX_REQUEST_BYTES)
    # The invariant config.py enforces must hold here too.
    assert host_services["max_frame_bytes"] > host_services["llm_max_request_bytes"]


def test_fallback_template_and_config_agree_on_the_implicit_cap() -> None:
    """Both implicit-cap paths derive identically, so the two cannot drift apart."""
    template_cap = _coerce_agent_config_template(
        llm_config={"model": "m", "api_key": "k"}, agent_config=None
    )["host_services"]["max_frame_bytes"]

    assert template_cap == derive_max_frame_bytes(DEFAULT_LLM_MAX_REQUEST_BYTES)
    assert _max_frame_bytes({"host_services": {}}) == DEFAULT_MAX_FRAME_BYTES


@pytest.mark.parametrize("configured", [None, 1024 * 1024, 4 * 1024 * 1024, 32 * 1024 * 1024])
def test_host_and_guest_frame_caps_cannot_diverge(configured: int | None) -> None:
    """Whatever the host reader enforces is exactly what the guest transport enforces."""
    agent_config = _frame_cap_agent_config(configured)
    sanitized = _sanitize_agent_config_for_mmds(agent_config)

    host_cap = _max_frame_bytes(agent_config)
    guest_cap = _read_host_service_max_frame_bytes(sanitized)

    assert guest_cap == host_cap


def test_mmds_sanitizer_forwards_a_configured_timezone() -> None:
    agent_config = _agent_config(
        model="openai/gpt-4.1-mini",
        api_key="sk-host",
        max_tokens=1024,
        temperature=0.2,
    )
    agent_config["runtime"] = {"timezone": "Europe/Vienna"}

    sanitized = _sanitize_agent_config_for_mmds(agent_config)

    assert sanitized["runtime"] == {"timezone": "Europe/Vienna"}


def test_mmds_sanitizer_defaults_web_fetch_max_output_chars() -> None:
    """A host config predating the key must still deliver one to the guest."""
    agent_config = _agent_config(
        model="openai/gpt-4.1-mini",
        api_key="sk-host",
        max_tokens=1024,
        temperature=0.2,
    )
    agent_config["web_fetch"] = {"max_response_bytes": 1024}

    sanitized = _sanitize_agent_config_for_mmds(agent_config)

    assert sanitized["web_fetch"] == {"max_response_bytes": 1024, "max_output_chars": 20000}


def test_llm_config_fallback_template_carries_a_runtime_timezone() -> None:
    """The template path never reaches the sanitizer, so it must default too."""
    template = _coerce_agent_config_template(
        llm_config={"model": "m", "api_key": "k"}, agent_config=None
    )

    assert template["runtime"] == {"timezone": "UTC"}


def test_mmds_sanitizer_forwards_the_file_tool_toggles() -> None:
    """The `tools` toggles for the file tools reach the guest config."""
    agent_config = _agent_config(
        model="openai/gpt-4.1-mini",
        api_key="sk-host",
        max_tokens=1024,
        temperature=0.2,
    )
    agent_config["tools"] = {
        "shell": True,
        "web_search": False,
        "web_fetch": False,
        "http_request": False,
        "file_read": True,
        "list_dir": True,
        "file_write": False,
        "file_edit": False,
    }

    sanitized = _sanitize_agent_config_for_mmds(agent_config)

    assert sanitized["tools"] == {
        "shell": True,
        "web_search": False,
        "web_fetch": False,
        "http_request": False,
        "file_read": True,
        "list_dir": True,
        "file_write": False,
        "file_edit": False,
        # The session tools follow their group toggle, which is absent here.
        "shell_start": False,
        "shell_poll": False,
        "shell_write": False,
        "shell_kill": False,
        "spawn_subagent": False,
    }


def test_guest_tools_honour_the_toggles_that_crossed_via_mmds() -> None:
    """Round trip: what the sanitizer forwards is what the guest `Tools` enables."""
    agent_config = _agent_config(
        model="openai/gpt-4.1-mini",
        api_key="sk-host",
        max_tokens=1024,
        temperature=0.2,
    )
    agent_config["tools"] = {name: False for name in CAPABILITY_TOOL_NAMES}
    agent_config["tools"]["file_read"] = True

    sanitized = _sanitize_agent_config_for_mmds(agent_config)
    guest_tools = Tools(config=dict(sanitized))

    assert guest_tools.list_enabled() == ["file_read"]
    assert {item["name"] for item in guest_tools.schema()} == {"file_read"}
    # No `files` section was configured, so the guest applies its own fixed mount
    # points rather than anything derived from the host.
    files = guest_tools.files_config
    assert files is not None
    assert [str(root) for root in files.allowed_roots] == list(FIRE_DEFAULT_ROOTS)


def test_guest_tools_build_the_roots_that_crossed_via_mmds() -> None:
    """Round trip: a configured `files` section reaches the guest's `PathPolicy`.

    The roots are guest paths, so the strings the host validated are the strings
    the guest builds its allowlist from — no expansion, no substitution.
    """
    agent_config = _agent_config(
        model="openai/gpt-4.1-mini",
        api_key="sk-host",
        max_tokens=1024,
        temperature=0.2,
    )
    agent_config["files"] = {
        "allowed_roots": ["/workspace", "/srv/data"],
        "max_read_chars": 1234,
        "max_write_bytes": 4096,
        "max_list_entries": 7,
    }

    sanitized = _sanitize_agent_config_for_mmds(agent_config)

    assert sanitized["files"] == {
        "allowed_roots": ["/workspace", "/srv/data"],
        "max_read_chars": 1234,
        "max_write_bytes": 4096,
        "max_list_entries": 7,
    }
    # Strings only: the payload has to survive a JSON round trip through MMDS.
    assert json.loads(json.dumps(sanitized))["files"] == sanitized["files"]

    guest_tools = Tools(config=dict(sanitized))
    files = guest_tools.files_config
    assert files is not None
    assert [str(root) for root in files.allowed_roots] == ["/workspace", "/srv/data"]
    assert files.max_read_chars == 1234
    assert files.max_write_bytes == 4096
    assert files.max_list_entries == 7


def test_mmds_files_block_carries_the_caps_when_no_roots_are_configured() -> None:
    agent_config = _agent_config(
        model="openai/gpt-4.1-mini",
        api_key="sk-host",
        max_tokens=1024,
        temperature=0.2,
    )

    sanitized = _sanitize_agent_config_for_mmds(agent_config)

    assert sanitized["files"] == {
        "max_read_chars": DEFAULT_MAX_READ_CHARS,
        "max_write_bytes": DEFAULT_MAX_WRITE_BYTES,
        "max_list_entries": DEFAULT_MAX_LIST_ENTRIES,
    }


@pytest.mark.parametrize("root", ["~", "~/work", "./work", "/srv/../etc", ""])
def test_mmds_sanitizer_refuses_a_host_only_root_spelling(root: str) -> None:
    """A tilde or relative root would put a host path into the guest payload."""
    agent_config = _agent_config(
        model="openai/gpt-4.1-mini",
        api_key="sk-host",
        max_tokens=1024,
        temperature=0.2,
    )
    agent_config["files"] = {"allowed_roots": [root]}

    with pytest.raises(FirecrackerConfigError, match="config.files.allowed_roots is invalid"):
        _sanitize_agent_config_for_mmds(agent_config)


def test_mmds_sanitizer_never_forwards_a_tilde_root(tmp_path: Path) -> None:
    """End to end: a Yolo-style `~` root cannot reach MMDS even via load_config.

    `load_config` expands it host-side only for Yolo; the same config read as Fire
    is refused outright, so no MMDS payload can carry a tilde either way.
    """
    home = tmp_path / "home"
    (home / "notes").mkdir(parents=True)
    config = {
        "mode": "fire",
        "files": {"allowed_roots": ["~/notes"]},
    }

    with pytest.raises(FirecrackerConfigError, match="config.files.allowed_roots is invalid"):
        _sanitize_agent_config_for_mmds(config)


@pytest.mark.parametrize(
    ("caps", "expected"),
    (
        ({"max_read_chars": 0}, DEFAULT_MAX_READ_CHARS),
        ({"max_read_chars": True}, DEFAULT_MAX_READ_CHARS),
        ({"max_read_chars": "4000"}, DEFAULT_MAX_READ_CHARS),
        ({"max_read_chars": MAX_READ_CHARS_CEILING + 1}, MAX_READ_CHARS_CEILING),
    ),
)
def test_mmds_files_caps_fall_back_to_documented_values(
    caps: dict[str, object], expected: int
) -> None:
    agent_config = _agent_config(
        model="openai/gpt-4.1-mini",
        api_key="sk-host",
        max_tokens=1024,
        temperature=0.2,
    )
    agent_config["files"] = caps

    sanitized = _sanitize_agent_config_for_mmds(agent_config)

    assert sanitized["files"]["max_read_chars"] == expected


def test_mmds_sanitizer_defaults_file_tools_on_when_tools_is_absent() -> None:
    agent_config = _agent_config(
        model="openai/gpt-4.1-mini",
        api_key="sk-host",
        max_tokens=1024,
        temperature=0.2,
    )
    agent_config.pop("tools")

    sanitized = _sanitize_agent_config_for_mmds(agent_config)

    for name in FILE_TOOL_NAMES:
        assert sanitized["tools"][name] is True


# --- background sessions: one toggle and three limits crossing MMDS ---


def _session_agent_config(**tools: Any) -> dict[str, Any]:
    agent_config = _agent_config(
        model="openai/gpt-4.1-mini",
        api_key="sk-host",
        max_tokens=1024,
        temperature=0.2,
    )
    agent_config["tools"] = {name: False for name in CAPABILITY_TOOL_NAMES if name != "shell"}
    agent_config["tools"]["shell"] = True
    agent_config["tools"].update(tools)
    return agent_config


def test_mmds_sanitizer_resolves_session_tools_from_the_group_toggle() -> None:
    """The four tools default *off*, so the whitelist's default-on rule must not win."""
    enabled = _sanitize_agent_config_for_mmds(_session_agent_config(shell_sessions=True))
    disabled = _sanitize_agent_config_for_mmds(_session_agent_config(shell_sessions=False))
    absent = _sanitize_agent_config_for_mmds(_session_agent_config())

    for name in SHELL_SESSION_TOOL_NAMES:
        assert enabled["tools"][name] is True
        assert disabled["tools"][name] is False
        assert absent["tools"][name] is False


def test_mmds_sanitizer_ignores_per_tool_session_keys_from_the_host() -> None:
    """Only the group toggle decides: a stray per-tool key cannot widen the guest."""
    sanitized = _sanitize_agent_config_for_mmds(
        _session_agent_config(shell_sessions=False, shell_start=True)
    )

    assert sanitized["tools"]["shell_start"] is False


def test_mmds_sanitizer_forwards_the_session_limits() -> None:
    agent_config = _session_agent_config(shell_sessions=True)
    agent_config["shell"] = {
        "max_sessions": 5,
        "session_buffer_bytes": 8192,
        "session_max_seconds": 60,
    }

    sanitized = _sanitize_agent_config_for_mmds(agent_config)

    assert sanitized["shell"]["max_sessions"] == 5
    assert sanitized["shell"]["session_buffer_bytes"] == 8192
    assert sanitized["shell"]["session_max_seconds"] == 60


def test_mmds_sanitizer_defaults_unusable_session_limits() -> None:
    agent_config = _session_agent_config(shell_sessions=True)
    agent_config["shell"] = {
        "max_sessions": 0,
        "session_buffer_bytes": 16,
        "session_max_seconds": "soon",
    }

    sanitized = _sanitize_agent_config_for_mmds(agent_config)

    assert sanitized["shell"]["max_sessions"] == DEFAULT_SHELL_MAX_SESSIONS
    assert sanitized["shell"]["session_buffer_bytes"] == DEFAULT_SHELL_SESSION_BUFFER_BYTES
    assert sanitized["shell"]["session_max_seconds"] == DEFAULT_SHELL_SESSION_MAX_SECONDS


def test_guest_tools_round_trip_the_session_toggle_and_limits() -> None:
    """What the sanitizer forwards is what the guest `Tools` enables and uses."""
    agent_config = _session_agent_config(shell_sessions=True)
    agent_config["shell"] = {"max_sessions": 2, "session_max_seconds": 30}

    sanitized = _sanitize_agent_config_for_mmds(agent_config)
    guest_tools = Tools(config=dict(sanitized))
    try:
        enabled = guest_tools.list_enabled()
        for name in SHELL_SESSION_TOOL_NAMES:
            assert name in enabled
        assert {item["name"] for item in guest_tools.schema()} >= set(SHELL_SESSION_TOOL_NAMES)
        assert guest_tools._configured_max_sessions() == 2
        assert guest_tools._configured_session_max_seconds() == 30.0
    finally:
        guest_tools.shutdown()


def test_guest_tools_have_no_session_tools_when_the_toggle_is_off() -> None:
    sanitized = _sanitize_agent_config_for_mmds(_session_agent_config(shell_sessions=False))

    guest_tools = Tools(config=dict(sanitized))

    assert set(guest_tools.list_enabled()).isdisjoint(SHELL_SESSION_TOOL_NAMES)
    assert {item["name"] for item in guest_tools.schema()}.isdisjoint(SHELL_SESSION_TOOL_NAMES)


def test_llm_config_fallback_template_carries_the_session_limits() -> None:
    """The template path never reaches the sanitizer, so it must default too."""
    template = _coerce_agent_config_template(
        llm_config={"model": "m", "api_key": "k"}, agent_config=None
    )

    assert template["shell"]["max_sessions"] == DEFAULT_SHELL_MAX_SESSIONS
    assert template["shell"]["session_buffer_bytes"] == DEFAULT_SHELL_SESSION_BUFFER_BYTES
    assert template["shell"]["session_max_seconds"] == DEFAULT_SHELL_SESSION_MAX_SECONDS
    assert template["tools"]["shell_sessions"] is False
