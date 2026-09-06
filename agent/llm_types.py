"""Shared LLM runtime types with no provider dependencies."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(slots=True)
class ToolCall:
    """Normalized tool call."""

    tool: str
    args: dict[str, Any]
    reason: str | None = None


@dataclass(slots=True)
class LLMResponse:
    """Normalized model response.

    ``action_error`` states the concrete violation (wrong number of tool calls,
    unparseable arguments, ...) whenever ``action`` is ``None`` and a structured
    decision was requested. It is ``None`` on success and whenever no structured
    decision was asked for.
    """

    text: str
    action: ToolCall | None
    usage: dict[str, int] | None = None
    action_error: str | None = None


class LLMRuntimeError(RuntimeError):
    """Raised when an LLM runtime transport or service call fails."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class LLMContextOverflowError(LLMRuntimeError):
    """Raised when the provider rejected a request for exceeding its context window.

    Kept distinct from a plain :class:`LLMRuntimeError` because the two demand
    opposite responses. A generic runtime failure is transient: the loop records
    it as an observation and tries again. An overflow is not: re-sending the same
    prompt cannot succeed, and appending the failure to history makes the context
    that just overflowed strictly larger. The caller must shrink the context
    before retrying, so it needs to tell the two apart.
    """


# Wire tag carried on a host `llm` service failure envelope to name a context
# overflow, so the guest-side proxy can rebuild the typed error after the
# exception has been flattened to a string by the host-service boundary. A host
# predating this tag simply omits it, which reads as `RUNTIME_ERROR_KIND`.
CONTEXT_OVERFLOW_ERROR_KIND = "context_overflow"
RUNTIME_ERROR_KIND = "runtime"


class LLMRuntime(Protocol):
    """Minimal runtime contract for agent-facing LLM backends."""

    def complete(
        self,
        messages: list[dict[str, Any]],
        action_schema: dict[str, Any] | list[dict[str, Any]] | None = None,
    ) -> LLMResponse: ...

    def count_tokens(self, messages: list[dict[str, Any]]) -> int: ...
