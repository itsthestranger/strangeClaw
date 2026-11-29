"""LiteLLM wrapper."""

from __future__ import annotations

import json
import logging
import sys
from typing import Any

import litellm

from agent.llm_types import (
    LLMContextOverflowError,
    LLMResponse,
    LLMRuntimeError,
    ToolCall,
)

LOGGER = logging.getLogger(__name__)
# The probe's outcome has its own logger so the host can show it at INFO without
# opting every other agent.llm record into the terminal.
PROBE_LOGGER_NAME = f"{__name__}.probe"
PROBE_LOGGER = logging.getLogger(PROBE_LOGGER_NAME)


class _ProbeStderrHandler(logging.Handler):
    """Writes to whatever ``sys.stderr`` is at emit time, so a swapped stream is honoured."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            stream = sys.stderr
            stream.write(self.format(record) + "\n")
            stream.flush()
        except Exception:
            self.handleError(record)


def configure_probe_logging() -> None:
    """Show the native tool-calling probe's outcome on the host terminal.

    The host never configures logging, so Python's last-resort handler prints
    WARNING and above only and the INFO line naming the resolved mode was
    invisible. Only the probe's own logger is opted in to INFO: every other
    INFO record (LiteLLM, httpx, the coordinator) stays hidden. Having its own
    handler also stops the last-resort handler from printing a probe warning a
    second time. Safe to call more than once.
    """
    logger = logging.getLogger(PROBE_LOGGER_NAME)
    if any(isinstance(handler, _ProbeStderrHandler) for handler in logger.handlers):
        return
    handler = _ProbeStderrHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


# LiteLLM prints a "Provider List" / "Give Feedback / Get Help" banner on every
# provider failure, which buries the one useful error line.
litellm.suppress_debug_info = True

# Appended to every rejection reason so the model is told the rule it broke, not
# just the symptom. The one-decision-per-turn invariant itself never relaxes.
ONE_DECISION_RULE = "Emit exactly one structured decision per turn."

# Longest fragment of a model-authored payload echoed back inside a rejection
# reason. Long enough to be recognisable, short enough not to flood the prompt.
_REASON_PREVIEW_LIMIT = 160

# Token budget for one capability probe. The probe schema is a single tiny tool
# and the reply is thrown away, so the cost is negligible -- but a reasoning
# model spends its first tokens thinking, and a budget of a handful of tokens
# cuts it off before it can reach the tool call and makes a capable endpoint
# look incapable.
_PROBE_MAX_TOKENS = 256

# Reason recorded when a probe reply arrived intact and simply carried no tool
# call. That is the one genuine "this endpoint has no native tool calling"
# signal; every other failure is about the request, not the capability.
_NO_TOOL_CALL_PROBE_REASON = "no tool call in probe reply"

# The probe's whole conversation. It names the probe tool and asks for the call
# outright: under `tool_choice: auto` a model told only "probe" may answer in
# text, and that reply would be misread as "this endpoint has no native tool
# calling".
_PROBE_SYSTEM_MESSAGE = "Tool-calling capability check. Answer only with a tool call."
_PROBE_USER_MESSAGE = 'Call the submit_tool_call tool once with {"tool": "probe", "args": {}}.'

# Lower-cased fragments that identify a context-window rejection in a provider
# error message. Providers disagree on wording and only some of them set a
# machine-readable code, so message matching is the portable half of the test.
_CONTEXT_OVERFLOW_PATTERNS: tuple[str, ...] = (
    "context_length_exceeded",
    "maximum context length",
    "context window",
    "prompt is too long",
    "too many tokens",
    "input length",
    "exceeds the model's max",
)


class LLMClient:
    """Unified model client."""

    def __init__(
        self,
        model: str,
        api_key: str,
        max_tokens: int = 4096,
        temperature: float = 0.2,
        timeout_seconds: float = 60.0,
        max_retries: int = 2,
        provider_settings: dict[str, Any] | None = None,
        structured_output: str = "native",
        native_tool_choice: str = "auto",
        native_fallback_to_prompt: bool = True,
        native_probe: bool = True,
    ) -> None:
        self.model = model
        self.api_key = api_key
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.provider_settings = provider_settings or {}
        self.structured_output = structured_output
        self.native_tool_choice = native_tool_choice
        self.native_fallback_to_prompt = native_fallback_to_prompt
        self.native_probe = native_probe
        self._native_tool_choice_resolved: str | None = None
        self._native_probe_ran = False
        self._parallel_tool_calls_supported: bool | None = None

        disallowed_keys = {
            "model",
            "messages",
            "api_key",
            "max_tokens",
            "temperature",
            "timeout",
            "num_retries",
            "tools",
            "tool_choice",
        }
        conflicts = sorted(key for key in self.provider_settings if key in disallowed_keys)
        if conflicts:
            conflict_str = ", ".join(conflicts)
            raise ValueError(
                "provider_settings contains reserved keys that must be configured on LLMClient: "
                f"{conflict_str}"
            )
        if self.structured_output not in {"native", "prompt"}:
            raise ValueError("structured_output must be either 'native' or 'prompt'.")
        if self.native_tool_choice not in {"forced_function", "required", "auto", "none"}:
            raise ValueError(
                "native_tool_choice must be one of: forced_function, required, auto, none."
            )
        if not isinstance(self.native_fallback_to_prompt, bool):
            raise ValueError("native_fallback_to_prompt must be a boolean.")
        if not isinstance(self.native_probe, bool):
            raise ValueError("native_probe must be a boolean.")

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> LLMClient:
        """Construct a client from the `llm` section of config."""
        provider_settings = config.get("provider_settings")
        if provider_settings is None:
            parsed_provider_settings: dict[str, Any] = {}
        elif isinstance(provider_settings, dict):
            parsed_provider_settings = provider_settings
        else:
            raise ValueError("llm.provider_settings must be an object when provided.")

        api_base = config.get("api_base")
        if api_base is not None:
            if not isinstance(api_base, str) or not api_base.strip():
                raise ValueError("llm.api_base must be a non-empty string when provided.")
            parsed_provider_settings = dict(parsed_provider_settings)
            parsed_provider_settings.setdefault("api_base", api_base.strip())

        return cls(
            model=str(config["model"]),
            api_key=str(config.get("api_key", "")),
            max_tokens=int(config.get("max_tokens", 4096)),
            temperature=float(config.get("temperature", 0.2)),
            timeout_seconds=float(config.get("timeout_seconds", 60.0)),
            max_retries=int(config.get("max_retries", 2)),
            provider_settings=parsed_provider_settings,
            structured_output=str(config.get("structured_output", "native")),
            native_tool_choice=str(config.get("native_tool_choice", "auto")),
            native_fallback_to_prompt=bool(config.get("native_fallback_to_prompt", True)),
            native_probe=bool(config.get("native_probe", True)),
        )

    def complete(
        self,
        messages: list[dict[str, Any]],
        action_schema: dict[str, Any] | list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        """Produce one normalized response."""
        response_action_mode = "none"
        completion_kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "api_key": self.api_key,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "timeout": self.timeout_seconds,
            "num_retries": self.max_retries,
            **self.provider_settings,
        }

        if action_schema is not None:
            if self.structured_output == "native":
                native_tool_choice = self._resolve_native_tool_choice_mode()
                if native_tool_choice is None:
                    response_action_mode = "prompt"
                    completion_kwargs["messages"] = _inject_prompt_action_schema(
                        messages,
                        action_schema,
                    )
                else:
                    response_action_mode = "native"
                    completion_kwargs.update(
                        self._native_request_kwargs(action_schema, native_tool_choice)
                    )
            else:
                response_action_mode = "prompt"
                completion_kwargs["messages"] = _inject_prompt_action_schema(
                    messages,
                    action_schema,
                )

        try:
            response = litellm.completion(**completion_kwargs)
        except Exception as exc:
            # Every provider failure leaves as one of our own runtime errors, so
            # the agent loop has a single exception vocabulary to dispatch on and
            # a raw provider exception can never escape to the generic
            # internal-error handler.
            raise classify_provider_error(exc)(str(exc)) from exc
        text = _extract_text(response)
        usage = _extract_usage(response)
        action: ToolCall | None = None
        action_error: str | None = None
        if action_schema is not None:
            if response_action_mode == "native":
                action, action_error = _extract_native_tool_call(response)
            else:
                action, action_error = _extract_prompt_tool_call(text)
        return LLMResponse(
            text=text,
            action=action,
            usage=usage,
            action_error=action_error,
        )

    def _resolve_native_tool_choice_mode(self) -> str | None:
        """Return the tool-choice mode to use, or None for schema-in-prompt.

        Choosing prompt mode silently is how a session configured for native
        tool calling ends up parsing prose without anyone noticing, so every
        outcome is logged: the resolved mode at INFO, a fallback at WARNING with
        the reason that caused it.
        """
        configured_mode = _action_tool_choice_mode(self.native_tool_choice)
        if not self.native_probe:
            return configured_mode
        if self._native_probe_ran:
            return self._native_tool_choice_resolved

        modes_to_try = _native_tool_choice_probe_order(configured_mode)
        last_client_error: Exception | None = None
        last_reason = _NO_TOOL_CALL_PROBE_REASON
        previous: tuple[str, bool | Exception] | None = None

        for mode in modes_to_try:
            if previous is not None:
                previous_mode, previous_result = previous
                if mode == "auto" and not isinstance(previous_result, Exception):
                    # The endpoint accepted a forced request and the model still
                    # made no call; asking less firmly will not produce one. Only
                    # a rejection of forcing itself says `auto` may work.
                    break
                PROBE_LOGGER.warning(
                    "native tool-calling probe: mode=%s ruled out, trying mode=%s: %s",
                    previous_mode,
                    mode,
                    last_reason,
                )
            try:
                probe_result = self._probe_native_mode(mode)
            except _ProbeInconclusiveError as inconclusive:
                cause = inconclusive.cause
                # The endpoint never told us whether it supports tool calling,
                # so nothing is cached: the probe runs again on the next
                # request, and this one fails the way any provider failure does.
                PROBE_LOGGER.warning(
                    "native tool-calling probe inconclusive: %s; will retry on the next request",
                    self._probe_failure_reason(cause),
                )
                raise classify_provider_error(cause)(str(cause)) from cause
            if probe_result is True:
                self._native_probe_ran = True
                self._native_tool_choice_resolved = mode
                PROBE_LOGGER.info("native tool-calling probe: mode=%s", mode)
                return mode
            if isinstance(probe_result, Exception):
                last_client_error = probe_result
                last_reason = self._probe_failure_reason(probe_result)
            else:
                last_reason = _NO_TOOL_CALL_PROBE_REASON
            previous = (mode, probe_result)

        self._native_probe_ran = True
        self._native_tool_choice_resolved = None
        if self.native_fallback_to_prompt:
            PROBE_LOGGER.warning(
                "native tool-calling probe: mode=prompt, falling back to schema-in-prompt: %s",
                last_reason,
            )
            return None
        if last_client_error is not None:
            raise last_client_error
        raise RuntimeError("No compatible native tool-choice mode is available.")

    def _probe_native_mode(self, tool_choice_mode: str) -> bool | Exception:
        """Ask the endpoint for one tool call and report what came back.

        True means native tool calling works in this mode, False means the
        endpoint answered without one, and a returned exception is a client
        error that rules the mode out. A failure that says nothing about the
        capability -- a timeout, a 5xx, a connection problem -- is raised as
        ``_ProbeInconclusiveError`` instead, because inferring "no tool calling"
        from a slow or unreachable endpoint is how the whole session ends up in
        the wrong mode.
        """
        probe_messages = [
            {"role": "system", "content": _PROBE_SYSTEM_MESSAGE},
            {"role": "user", "content": _PROBE_USER_MESSAGE},
        ]
        probe_kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": probe_messages,
            "api_key": self.api_key,
            "max_tokens": min(_PROBE_MAX_TOKENS, self.max_tokens),
            "temperature": self.temperature,
            "timeout": self.timeout_seconds,
            "num_retries": 0,
            **self.provider_settings,
            **self._native_request_kwargs(_probe_action_schema(), tool_choice_mode),
        }
        try:
            response = litellm.completion(**probe_kwargs)
            return _extract_native_tool_call(response)[0] is not None
        except Exception as exc:
            if _is_inconclusive_probe_error(exc):
                raise _ProbeInconclusiveError(exc) from exc
            status_code = _exception_status_code(exc)
            if status_code is not None and 400 <= status_code < 500:
                return exc
            raise

    def _native_request_kwargs(
        self,
        action_schema: dict[str, Any] | list[dict[str, Any]],
        tool_choice_mode: str,
    ) -> dict[str, Any]:
        """Return the tool definitions, tool choice and single-call flag for one request.

        Every native request asks for at most one tool call when the provider
        can be told so: the loop accepts exactly one decision per turn, and
        saying that up front beats rejecting a parallel batch after the model
        has spent a turn producing it. Where the flag cannot be sent, the
        "You emitted N tool calls" rejection remains the backstop.
        """
        kwargs = _native_tool_call_kwargs(action_schema, tool_choice_mode=tool_choice_mode)
        if self._supports_parallel_tool_calls():
            kwargs["parallel_tool_calls"] = False
        return kwargs

    def _supports_parallel_tool_calls(self) -> bool:
        """Whether this client's provider accepts ``parallel_tool_calls``; cached, logged once."""
        if self._parallel_tool_calls_supported is None:
            supported = _provider_supports_parallel_tool_calls(self.model, self.provider_settings)
            self._parallel_tool_calls_supported = supported
            if supported:
                LOGGER.info(
                    "native tool calls: sending parallel_tool_calls=false for model=%s",
                    self.model,
                )
            else:
                LOGGER.info(
                    "native tool calls: not sending parallel_tool_calls for model=%s, "
                    "which LiteLLM does not report as supporting it; a reply with "
                    "several tool calls is still rejected",
                    self.model,
                )
        return self._parallel_tool_calls_supported

    def _probe_failure_reason(self, exc: Exception) -> str:
        """Return a short, log-safe description of a failed probe."""
        return f"{type(exc).__name__}: {_reason_preview(self._redact(str(exc)))}"

    def _redact(self, text: str) -> str:
        if not self.api_key:
            return text
        return text.replace(self.api_key, "[REDACTED]")

    def count_tokens(self, messages: list[dict[str, Any]]) -> int:
        """Estimate token usage for a message list."""
        try:
            return int(
                litellm.token_counter(
                    model=self.model,
                    messages=messages,
                    **self.provider_settings,
                )
            )
        except Exception:
            return _heuristic_token_count(messages)


class _ProbeInconclusiveError(Exception):
    """Internal signal: a probe failed for a reason unrelated to tool support."""

    def __init__(self, cause: Exception) -> None:
        super().__init__(str(cause))
        self.cause = cause


def _is_inconclusive_probe_error(exc: Exception) -> bool:
    """Whether a probe failure says nothing about native tool-call support.

    A timeout (LiteLLM reports one as status 408, so a plain status check would
    file it under "client error"), a rate limit (429 says the quota is spent,
    not that the endpoint lacks tool calling), a server-side failure and a
    connection-level failure all mean the question was never answered. Only a
    real 4xx rejection or an intact reply carrying no tool call describes the
    endpoint.
    """
    if isinstance(
        exc,
        litellm.Timeout
        | litellm.RateLimitError
        | litellm.APIConnectionError
        | litellm.ServiceUnavailableError
        | litellm.InternalServerError,
    ):
        return True
    status_code = _exception_status_code(exc)
    if status_code is None:
        return True
    if status_code in (408, 429):
        return True
    return status_code >= 500


def classify_provider_error(exc: BaseException) -> type[LLMRuntimeError]:
    """Return the runtime-error class that describes a provider exception.

    Only a context-window rejection gets its own class, because it is the only
    provider failure the loop can act on: it must compact before retrying. An
    error this function does not recognise is deliberately reported as a plain
    ``LLMRuntimeError`` -- a false "overflow" would throw away run history to fix
    a problem compaction cannot fix, which is worse than retrying once more.

    Pure and provider-object-free apart from the ``isinstance`` checks, so the
    classification is unit-testable without issuing a request.
    """
    if isinstance(exc, litellm.ContextWindowExceededError):
        return LLMContextOverflowError
    if isinstance(exc, litellm.BadRequestError | litellm.APIError):
        message = str(exc).lower()
        if any(pattern in message for pattern in _CONTEXT_OVERFLOW_PATTERNS):
            return LLMContextOverflowError
    return LLMRuntimeError


def _extract_text(response: Any) -> str:
    choices = _get_value(response, "choices")
    if not isinstance(choices, list) or not choices:
        return ""

    first_choice = choices[0]
    message = _get_value(first_choice, "message")
    content = _get_value(message, "content")

    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [item.get("text", "") for item in content if isinstance(item, dict)]
        return "".join(part for part in parts if isinstance(part, str))
    return ""


def _native_tool_call_kwargs(
    action_schema: dict[str, Any] | list[dict[str, Any]],
    *,
    tool_choice_mode: str,
) -> dict[str, Any]:
    kwargs: dict[str, Any]
    if isinstance(action_schema, list):
        tools: list[dict[str, Any]] = []
        for item in action_schema:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            params = item.get("parameters")
            if not isinstance(name, str) or not name.strip() or not isinstance(params, dict):
                continue
            description = item.get("description")
            if not isinstance(description, str):
                description = f"Run tool {name.strip()}."
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": name.strip(),
                        "description": description,
                        "parameters": params,
                    },
                }
            )
        kwargs = {"tools": tools}
        if tool_choice_mode == "forced_function":
            kwargs["tool_choice"] = "required"
        else:
            kwargs["tool_choice"] = tool_choice_mode
    else:
        kwargs = {
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "submit_tool_call",
                        "description": "Emit a structured tool call decision.",
                        "parameters": action_schema,
                    },
                }
            ]
        }
        if tool_choice_mode == "forced_function":
            kwargs["tool_choice"] = {"type": "function", "function": {"name": "submit_tool_call"}}
        else:
            kwargs["tool_choice"] = tool_choice_mode
    return kwargs


def _native_tool_choice_probe_order(configured_mode: str) -> list[str]:
    """Return the tool-choice modes the probe tries, most forceful first.

    The configured mode always comes first. A forced mode steps down through
    the less forceful ones to ``auto``, because some models reject forcing a
    call outright -- Anthropic's Opus 5.5, Sonnet 5.5 and Fable answer a forced
    choice with HTTP 400 -- while calling tools perfectly well when left to
    choose. Below ``auto`` lies only schema-in-prompt.
    """
    if configured_mode == "forced_function":
        return ["forced_function", "required", "auto"]
    if configured_mode == "required":
        return ["required", "auto"]
    return [configured_mode]


def _provider_supports_parallel_tool_calls(
    model: str,
    provider_settings: dict[str, Any],
) -> bool:
    """Whether LiteLLM will pass ``parallel_tool_calls`` through for this model.

    The provider is resolved the way ``litellm.completion`` resolves it -- from
    the model prefix, a ``custom_llm_provider`` and the ``api_base`` -- so the
    answer is about the request that is actually sent. ``allowed_openai_params``
    is LiteLLM's own override for a parameter its table does not list. Anything
    short of a definite yes counts as no: LiteLLM refuses an unsupported
    parameter before sending anything, with a 400 the probe would read as "no
    native tool calling", so guessing wrong costs far more than leaving the
    flag out.
    """
    allowed = provider_settings.get("allowed_openai_params")
    if isinstance(allowed, list) and "parallel_tool_calls" in allowed:
        return True
    custom_llm_provider = provider_settings.get("custom_llm_provider")
    api_base = provider_settings.get("api_base") or provider_settings.get("base_url")
    try:
        resolved_model, provider, _, _ = litellm.get_llm_provider(
            model=model,
            custom_llm_provider=(
                custom_llm_provider if isinstance(custom_llm_provider, str) else None
            ),
            api_base=api_base if isinstance(api_base, str) else None,
        )
        supported = litellm.get_supported_openai_params(
            model=resolved_model,
            custom_llm_provider=provider,
        )
    except Exception:
        return False
    return isinstance(supported, list) and "parallel_tool_calls" in supported


def _probe_action_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "tool": {"type": "string"},
            "args": {"type": "object"},
        },
        "required": ["tool", "args"],
        "additionalProperties": False,
    }


def _exception_status_code(exc: Exception) -> int | None:
    for key in ("status_code", "status", "code"):
        value = getattr(exc, key, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    if response is not None:
        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int):
            return status_code
    return None


def _extract_native_tool_call(response: Any) -> tuple[ToolCall | None, str | None]:
    """Return the single structured decision, or why the response had none.

    The second element is a model-facing reason naming the concrete violation.
    It is never a substitute for the one-decision-per-turn rule: a response
    carrying several tool calls is still rejected, it is now just told why.
    """
    choices = _get_value(response, "choices")
    if not isinstance(choices, list) or not choices:
        return None, "The model response contained no completion choices."

    first_choice = choices[0]
    message = _get_value(first_choice, "message")
    tool_calls = _get_value(message, "tool_calls")
    # Set when a lone tool call was present but unreadable. The content-block
    # branch below still gets its chance (unchanged behaviour); if it also
    # fails, this more specific reason wins over the generic one.
    pending_reason: str | None = None
    if isinstance(tool_calls, list) and tool_calls:
        if len(tool_calls) != 1:
            return None, _tool_call_count_reason(len(tool_calls))
        first_call = tool_calls[0]
        function_block = _get_value(first_call, "function")
        function_name = _get_value(function_block, "name")
        raw_args = _get_value(function_block, "arguments")
        if isinstance(function_name, str) and function_name and function_name != "submit_tool_call":
            parsed_args = _parse_native_function_args(raw_args)
            if parsed_args is not None:
                return ToolCall(tool=function_name, args=parsed_args, reason=None), None
        payload = _parse_action_payload(raw_args)
        if payload is not None:
            return payload, None
        pending_reason = _unparseable_arguments_reason(function_name, raw_args)

    content = _get_value(message, "content")
    if isinstance(content, list):
        tool_use_items = [
            item for item in content if isinstance(item, dict) and item.get("type") == "tool_use"
        ]
        if len(tool_use_items) != 1:
            return None, pending_reason or _tool_call_count_reason(len(tool_use_items))
        item = tool_use_items[0]
        input_payload = _get_value(item, "input")
        payload = _action_from_dict(input_payload)
        if payload is None:
            name = item.get("name")
            if isinstance(name, str) and name and isinstance(input_payload, dict):
                payload = ToolCall(tool=name, args=input_payload, reason=None)
        if payload is not None:
            return payload, None
        return None, pending_reason or _unparseable_arguments_reason(
            item.get("name"),
            input_payload,
        )
    return None, pending_reason or _tool_call_count_reason(0)


def _tool_call_count_reason(count: int) -> str:
    if count == 0:
        return f"You emitted no tool calls. {ONE_DECISION_RULE}"
    return f"You emitted {count} tool calls. {ONE_DECISION_RULE}"


def _unparseable_arguments_reason(function_name: Any, raw_args: Any) -> str:
    if isinstance(function_name, str) and function_name:
        subject = f"Your tool call '{function_name}' had"
    else:
        subject = "Your tool call had"
    return (
        f"{subject} arguments that could not be read as a JSON object with a "
        f"string tool and an object args: {_reason_preview(raw_args)}. "
        f"{ONE_DECISION_RULE}"
    )


def _reason_preview(value: Any) -> str:
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=True, default=str)
        except (TypeError, ValueError):
            text = repr(value)
    text = " ".join(text.split())
    if not text:
        return "(empty)"
    if len(text) > _REASON_PREVIEW_LIMIT:
        return f"{text[:_REASON_PREVIEW_LIMIT]}..."
    return text


def _inject_prompt_action_schema(
    messages: list[dict[str, Any]],
    action_schema: dict[str, Any] | list[dict[str, Any]],
) -> list[dict[str, Any]]:
    schema_text = json.dumps(action_schema, separators=(",", ":"), ensure_ascii=True)
    if isinstance(action_schema, list):
        instruction = (
            "Return exactly one structured action as ONLY a JSON object with keys "
            "tool (string) and args (object) where tool is one of the listed names "
            "and args matches that tool's parameters. Tool definitions: "
            f"{schema_text}. Do not answer in free-form prose."
        )
    else:
        instruction = (
            "Return exactly one structured action as ONLY a JSON object matching this schema: "
            f"{schema_text}. Do not answer in free-form prose."
        )
    return [{"role": "system", "content": instruction}, *messages]


def _extract_prompt_tool_call(text: str) -> tuple[ToolCall | None, str | None]:
    """Return the decision parsed from prose mode, or why there was none."""
    stripped = text.strip()
    if not stripped:
        return None, f"You returned an empty response with no tool call. {ONE_DECISION_RULE}"
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return None, (
            "Your response was not valid JSON: "
            f"{_reason_preview(stripped)}. Return only a JSON object with "
            f"a string tool and an object args. {ONE_DECISION_RULE}"
        )
    if not isinstance(payload, dict):
        return None, (
            "Your response parsed as JSON but was not an object with tool and args: "
            f"{_reason_preview(payload)}. {ONE_DECISION_RULE}"
        )
    action = _action_from_dict(payload)
    if action is None:
        return None, (
            "Your JSON response was missing a string tool or an object args: "
            f"{_reason_preview(payload)}. {ONE_DECISION_RULE}"
        )
    return action, None


def _parse_action_payload(raw_args: Any) -> ToolCall | None:
    if isinstance(raw_args, dict):
        return _action_from_dict(raw_args)
    if not isinstance(raw_args, str):
        return None
    try:
        parsed = json.loads(raw_args)
    except json.JSONDecodeError:
        return None
    return _action_from_dict(parsed)


def _parse_native_function_args(raw_args: Any) -> dict[str, Any] | None:
    if isinstance(raw_args, dict):
        return raw_args
    if not isinstance(raw_args, str):
        return None
    try:
        parsed = json.loads(raw_args)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def _action_from_dict(payload: Any) -> ToolCall | None:
    if not isinstance(payload, dict):
        return None
    tool = payload.get("tool")
    args = payload.get("args")
    reason = payload.get("reason")
    if not isinstance(tool, str) or not isinstance(args, dict):
        return None
    if reason is not None and not isinstance(reason, str):
        reason = None
    return ToolCall(tool=tool, args=args, reason=reason)


def _action_tool_choice_mode(configured_mode: str) -> str:
    """Return the tool-choice mode an action call is sent with.

    The configured mode passes through, except ``none``: it would tell the
    provider not to call a tool on a request whose only valid answer is a tool
    call, so it is sent as ``required`` instead.
    """
    if configured_mode == "none":
        return "required"
    return configured_mode


def _extract_usage(response: Any) -> dict[str, int] | None:
    usage_obj = _get_value(response, "usage")
    if usage_obj is None:
        return None

    prompt_tokens = _get_value(usage_obj, "prompt_tokens")
    completion_tokens = _get_value(usage_obj, "completion_tokens")
    total_tokens = _get_value(usage_obj, "total_tokens")

    usage: dict[str, int] = {}
    if isinstance(prompt_tokens, int):
        usage["prompt_tokens"] = prompt_tokens
    if isinstance(completion_tokens, int):
        usage["completion_tokens"] = completion_tokens
    if isinstance(total_tokens, int):
        usage["total_tokens"] = total_tokens

    return usage or None


def _get_value(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _heuristic_token_count(messages: list[dict[str, Any]]) -> int:
    total_chars = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            total_chars += len(content)
            continue
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict):
                    text = item.get("text")
                    if isinstance(text, str):
                        total_chars += len(text)
    # Rough approximation used only when provider-specific counting isn't available.
    return max(1, total_chars // 4)
