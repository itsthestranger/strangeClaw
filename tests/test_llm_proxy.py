"""Tests for guest-side LLM proxy runtime."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

import pytest

from agent.broker_client import BrokerClient, HostServiceError
from agent.llm_proxy import LLMProxyRuntime
from agent.llm_types import (
    CONTEXT_OVERFLOW_ERROR_KIND,
    RUNTIME_ERROR_KIND,
    LLMContextOverflowError,
    LLMRuntimeError,
)


class _FakeClient:
    def __init__(
        self,
        handler: Callable[[str, dict[str, Any]], dict[str, Any]],
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._handler = handler

    def call(self, service: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((service, payload))
        return self._handler(service, payload)


def test_llm_proxy_complete_sends_payload_and_deserializes_response() -> None:
    def handler(service: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert service == "llm"
        assert payload == {
            "action": "complete",
            "messages": [{"role": "user", "content": "hi"}],
            "action_schema": [{"name": "agent_done"}],
        }
        return {
            "success": True,
            "text": "",
            "action": {"tool": "agent_done", "args": {"reply": "ok"}, "reason": "done"},
            "usage": {"input_tokens": 1, "output_tokens": 2},
        }

    fake = _FakeClient(handler)
    runtime = LLMProxyRuntime(cast(BrokerClient, fake))

    response = runtime.complete(
        [{"role": "user", "content": "hi"}],
        action_schema=[{"name": "agent_done"}],
    )

    assert response.action is not None
    assert response.action.tool == "agent_done"
    assert response.action.args == {"reply": "ok"}
    assert response.action.reason == "done"
    assert response.usage == {"input_tokens": 1, "output_tokens": 2}
    assert fake.calls


def test_llm_proxy_count_tokens_sends_payload_and_returns_int() -> None:
    def handler(service: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert service == "llm"
        assert payload == {
            "action": "count_tokens",
            "messages": [{"role": "user", "content": "hi"}],
        }
        return {"success": True, "tokens": 42}

    runtime = LLMProxyRuntime(cast(BrokerClient, _FakeClient(handler)))

    assert runtime.count_tokens([{"role": "user", "content": "hi"}]) == 42


def test_llm_proxy_reraises_host_service_error_as_runtime_error() -> None:
    class FailingClient:
        def call(self, service: str, payload: dict[str, Any]) -> dict[str, Any]:
            del service
            del payload
            raise HostServiceError("sentinel failure")

    runtime = LLMProxyRuntime(cast(BrokerClient, FailingClient()))

    with pytest.raises(LLMRuntimeError, match="sentinel failure"):
        runtime.complete([])


def test_llm_proxy_service_failure_payload_raises_runtime_error() -> None:
    runtime = LLMProxyRuntime(
        cast(
            BrokerClient,
            _FakeClient(lambda _service, _payload: {"success": False, "error": "too large"}),
        )
    )

    with pytest.raises(LLMRuntimeError, match="too large"):
        runtime.complete([])


def test_llm_proxy_rejects_missing_success_envelope() -> None:
    runtime = LLMProxyRuntime(
        cast(BrokerClient, _FakeClient(lambda _service, _payload: {"text": "missing"}))
    )

    with pytest.raises(LLMRuntimeError, match="missing success envelope"):
        runtime.complete([])


def test_llm_proxy_rejects_malformed_complete_action() -> None:
    runtime = LLMProxyRuntime(
        cast(
            BrokerClient,
            _FakeClient(
                lambda _service, _payload: {
                    "success": True,
                    "action": {"tool": "x"},
                }
            ),
        )
    )

    with pytest.raises(LLMRuntimeError, match="tool and args"):
        runtime.complete([])


def test_llm_proxy_complete_carries_decision_rejection_reason() -> None:
    reason = "You emitted 2 tool calls. Emit exactly one structured decision per turn."
    runtime = LLMProxyRuntime(
        cast(
            BrokerClient,
            _FakeClient(
                lambda _service, _payload: {
                    "success": True,
                    "text": "",
                    "action": None,
                    "usage": None,
                    "action_error": reason,
                }
            ),
        )
    )

    response = runtime.complete([])

    assert response.action is None
    assert response.action_error == reason


def test_llm_proxy_tolerates_host_omitting_action_error() -> None:
    """An older host predating the field must not break a newer guest."""
    runtime = LLMProxyRuntime(
        cast(
            BrokerClient,
            _FakeClient(
                lambda _service, _payload: {
                    "success": True,
                    "text": "",
                    "action": None,
                    "usage": None,
                }
            ),
        )
    )

    assert runtime.complete([]).action_error is None


def test_llm_proxy_rejects_non_string_action_error() -> None:
    runtime = LLMProxyRuntime(
        cast(
            BrokerClient,
            _FakeClient(
                lambda _service, _payload: {
                    "success": True,
                    "text": "",
                    "action": None,
                    "action_error": {"reason": "nope"},
                }
            ),
        )
    )

    with pytest.raises(LLMRuntimeError, match="action_error must be a string"):
        runtime.complete([])


def test_llm_proxy_maps_a_context_overflow_envelope_back_to_the_typed_error() -> None:
    """The classification the host made must survive the envelope round trip.

    Without this the guest loop sees a plain ``LLMRuntimeError``, records it as an
    observation, and retries with a context that is now larger -- the livelock
    K1.5 removes.
    """
    runtime = LLMProxyRuntime(
        cast(
            BrokerClient,
            _FakeClient(
                lambda _service, _payload: {
                    "success": False,
                    "error": "maximum context length is 8192 tokens",
                    "error_kind": CONTEXT_OVERFLOW_ERROR_KIND,
                }
            ),
        )
    )

    with pytest.raises(LLMContextOverflowError, match="maximum context length"):
        runtime.complete([])


def test_llm_proxy_keeps_a_generic_failure_generic() -> None:
    runtime = LLMProxyRuntime(
        cast(
            BrokerClient,
            _FakeClient(
                lambda _service, _payload: {
                    "success": False,
                    "error": "upstream exploded",
                    "error_kind": RUNTIME_ERROR_KIND,
                }
            ),
        )
    )

    with pytest.raises(LLMRuntimeError) as excinfo:
        runtime.complete([])

    assert not isinstance(excinfo.value, LLMContextOverflowError)


def test_llm_proxy_tolerates_a_host_that_sends_no_error_kind() -> None:
    # Version skew: a host predating the tag omits it, which must read as the
    # generic runtime failure it did before overflow recovery existed.
    runtime = LLMProxyRuntime(
        cast(
            BrokerClient,
            _FakeClient(lambda _service, _payload: {"success": False, "error": "legacy host"}),
        )
    )

    with pytest.raises(LLMRuntimeError, match="legacy host") as excinfo:
        runtime.complete([])

    assert not isinstance(excinfo.value, LLMContextOverflowError)


def test_llm_proxy_count_tokens_failure_carries_the_same_classification() -> None:
    runtime = LLMProxyRuntime(
        cast(
            BrokerClient,
            _FakeClient(
                lambda _service, _payload: {
                    "success": False,
                    "error": "context window exceeded",
                    "error_kind": CONTEXT_OVERFLOW_ERROR_KIND,
                }
            ),
        )
    )

    with pytest.raises(LLMContextOverflowError):
        runtime.count_tokens([])
