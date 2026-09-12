"""A loopback fake of an OpenAI-compatible chat-completions provider.

Tests that need coverage of ``agent/llm.py`` itself -- retry behaviour, native
vs prompt tool-call extraction, tool-choice probing, usage extraction, error
surfacing -- cannot use an in-process ``LLMRuntime`` substitute, because that
replaces the very layer under test. LiteLLM's OpenAI provider talks through the
``openai`` SDK on top of ``httpx``, which request-mocking libraries such as
``responses`` cannot intercept.

So this module runs a real HTTP server on ``127.0.0.1`` and points a real
``LLMClient`` at it. The whole stack then executes for real::

    LLMClient.complete -> litellm.completion -> openai SDK -> httpx -> socket
                                                                        |
                                            FakeProviderServer <--------+

A test scripts the responses the server hands back. A script entry is either a
static :class:`ProviderResponse` or a callable that receives the outgoing
request and may assert on it or branch on how many calls have been made.

Note that ``LLMClient.complete`` wraps every provider exception into one of our
own runtime errors -- ``LLMContextOverflowError`` for a context-window rejection,
``LLMRuntimeError`` for anything else -- with the litellm exception chained as
``__cause__``. Tests assert on those classes, not on the concrete litellm ones.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from agent.llm import LLMClient

# Body of the 400 that OpenAI-compatible providers return when the prompt does
# not fit the model's context window. LiteLLM maps this onto
# ``litellm.ContextWindowExceededError``.
OVERFLOW_MESSAGE = "This model's maximum context length is 8192 tokens"

_JSON_CONTENT_TYPE = "application/json"

# How often serve_forever checks for a shutdown request. Kept small so stopping
# a server costs microseconds rather than the stdlib's default half second.
_POLL_INTERVAL_SECONDS = 0.02


@dataclass(slots=True)
class RecordedRequest:
    """One request the fake provider received."""

    path: str
    headers: dict[str, str]
    body: dict[str, Any]
    call_index: int

    def header(self, name: str) -> str | None:
        """Return a header value, matched case-insensitively."""
        lowered = name.lower()
        for key, value in self.headers.items():
            if key.lower() == lowered:
                return value
        return None

    @property
    def messages(self) -> list[dict[str, Any]]:
        """Return the request's chat messages, or an empty list."""
        messages = self.body.get("messages")
        if isinstance(messages, list):
            return [item for item in messages if isinstance(item, dict)]
        return []

    def last_message_content(self, role: str | None = None) -> str:
        """Return the content of the last message, optionally filtered by role."""
        for message in reversed(self.messages):
            if role is not None and message.get("role") != role:
                continue
            content = message.get("content")
            if isinstance(content, str):
                return content
            return ""
        return ""


@dataclass(slots=True)
class ProviderState:
    """Mutable state a callable script step can read and write.

    ``call_count`` is the 1-based ordinal of the request currently being served,
    so it equals ``request.call_index + 1``. ``scratch`` is a free-form slot for
    a step to carry information between calls.
    """

    call_count: int = 0
    scratch: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ProviderResponse:
    """One scripted HTTP response."""

    status: int
    body: dict[str, Any]
    headers: dict[str, str] | None = None


Step = ProviderResponse | Callable[[RecordedRequest, ProviderState], ProviderResponse]


def _usage_block(usage: Mapping[str, int] | None) -> dict[str, int]:
    if usage is not None:
        return dict(usage)
    return {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}


def _completion_envelope(
    message: dict[str, Any],
    *,
    finish_reason: str,
    usage: Mapping[str, int] | None,
    model: str,
) -> dict[str, Any]:
    return {
        "id": "chatcmpl-fake",
        "object": "chat.completion",
        "created": 1_700_000_000,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": _usage_block(usage),
    }


def text_response(
    text: str,
    *,
    usage: Mapping[str, int] | None = None,
    model: str = "fake-model",
) -> ProviderResponse:
    """Build a 200 chat completion whose message is plain content."""
    return ProviderResponse(
        status=200,
        body=_completion_envelope(
            {"role": "assistant", "content": text},
            finish_reason="stop",
            usage=usage,
            model=model,
        ),
    )


def _tool_call_entry(index: int, name: str, arguments: dict[str, Any] | str) -> dict[str, Any]:
    if isinstance(arguments, str):
        encoded = arguments
    else:
        encoded = json.dumps(arguments)
    return {
        "id": f"call_{index}",
        "type": "function",
        "function": {"name": name, "arguments": encoded},
    }


def tool_call_response(
    name: str,
    arguments: dict[str, Any] | str,
    *,
    usage: Mapping[str, int] | None = None,
    model: str = "fake-model",
) -> ProviderResponse:
    """Build a 200 chat completion carrying exactly one native tool call.

    ``arguments`` is JSON-encoded when a dict is given, and sent verbatim when a
    string is given, which is how malformed-arguments cases are scripted.
    """
    return multi_tool_call_response([(name, arguments)], usage=usage, model=model)


def multi_tool_call_response(
    calls: list[tuple[str, dict[str, Any] | str]],
    *,
    usage: Mapping[str, int] | None = None,
    model: str = "fake-model",
) -> ProviderResponse:
    """Build a 200 chat completion carrying several native tool calls."""
    entries = [
        _tool_call_entry(index, name, arguments) for index, (name, arguments) in enumerate(calls)
    ]
    return ProviderResponse(
        status=200,
        body=_completion_envelope(
            {"role": "assistant", "content": None, "tool_calls": entries},
            finish_reason="tool_calls",
            usage=usage,
            model=model,
        ),
    )


def error_response(
    status: int,
    message: str,
    *,
    code: str | None = None,
    error_type: str = "invalid_request_error",
) -> ProviderResponse:
    """Build an OpenAI-shaped error response."""
    error: dict[str, Any] = {"message": message, "type": error_type, "code": code}
    return ProviderResponse(status=status, body={"error": error})


def overflow_error() -> ProviderResponse:
    """Build the 400 a provider returns when the prompt exceeds the context window."""
    return error_response(
        400,
        OVERFLOW_MESSAGE,
        code="context_length_exceeded",
        error_type="invalid_request_error",
    )


def server_error() -> ProviderResponse:
    """Build a 500 suitable for exercising retry behaviour."""
    return error_response(500, "fake upstream failure", error_type="server_error")


class _Handler(BaseHTTPRequestHandler):
    """Request handler bound to one :class:`FakeProviderServer`."""

    protocol_version = "HTTP/1.1"
    server: FakeProviderHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        """Silence the stdlib access log."""
        del format, args

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        """Serve one scripted chat-completion response."""
        fake = self.server.fake
        if not self.path.rstrip("/").endswith("/chat/completions"):
            fake.record_error(f"unexpected POST path: {self.path}")
            self._respond(404, {"error": {"message": f"unknown path {self.path}"}})
            return

        raw = self._read_body()
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = {}
            fake.record_error(f"request body was not JSON: {raw!r}")
        body = parsed if isinstance(parsed, dict) else {}

        response = fake.handle(self.path, dict(self.headers.items()), body)
        self._respond(response.status, response.body, response.headers)

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        """Reject every GET; the fake only serves chat completions."""
        self.server.fake.record_error(f"unexpected GET path: {self.path}")
        self._respond(404, {"error": {"message": f"unknown path {self.path}"}})

    def _read_body(self) -> bytes:
        length_header = self.headers.get("Content-Length")
        try:
            length = int(length_header) if length_header is not None else 0
        except ValueError:
            length = 0
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def _respond(
        self,
        status: int,
        body: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> None:
        payload = json.dumps(body).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("content-type", _JSON_CONTENT_TYPE)
            self.send_header("content-length", str(len(payload)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            # The client hung up before the reply landed, which is exactly what
            # a step that deliberately answers past the client's deadline looks
            # like. That is the behaviour under test, not a server fault, so it
            # is dropped rather than printed as a handler traceback.
            return


class FakeProviderHTTPServer(ThreadingHTTPServer):
    """Threading HTTP server that carries a back-reference to its fake."""

    daemon_threads = True
    # Keep a failed test from leaving the port unusable for the next run.
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], fake: FakeProviderServer) -> None:
        self.fake = fake
        super().__init__(address, _Handler)


class FakeProviderServer:
    """An OpenAI-compatible chat-completions endpoint on loopback.

    Use as a context manager, or call :meth:`start` / :meth:`stop` directly::

        with FakeProviderServer([text_response("hi")]) as server:
            client = server.client()
            assert client.complete([{"role": "user", "content": "yo"}]).text == "hi"
    """

    def __init__(self, steps: list[Step] | None = None) -> None:
        self._steps: list[Step] = list(steps or [])
        self._lock = threading.Lock()
        self._state = ProviderState()
        self.requests: list[RecordedRequest] = []
        self.errors: list[str] = []
        self._httpd: FakeProviderHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> FakeProviderServer:
        """Bind an ephemeral loopback port and serve in a daemon thread."""
        if self._httpd is not None:
            return self
        httpd = FakeProviderHTTPServer(("127.0.0.1", 0), self)
        self._httpd = httpd
        self._thread = threading.Thread(
            # The default half-second poll interval would dominate teardown:
            # shutdown() cannot return until serve_forever notices the flag.
            target=lambda: httpd.serve_forever(poll_interval=_POLL_INTERVAL_SECONDS),
            name="fake-provider",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        """Shut the server down and release its port and thread."""
        httpd = self._httpd
        thread = self._thread
        self._httpd = None
        self._thread = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None:
            thread.join(timeout=5.0)

    def __enter__(self) -> FakeProviderServer:
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    # -- scripting ---------------------------------------------------------

    def script(self, steps: list[Step]) -> FakeProviderServer:
        """Replace the script with ``steps``."""
        with self._lock:
            self._steps = list(steps)
        return self

    def push(self, step: Step) -> FakeProviderServer:
        """Append one step to the script."""
        with self._lock:
            self._steps.append(step)
        return self

    def record_error(self, message: str) -> None:
        """Record a server-side problem for the fixture to surface at teardown."""
        with self._lock:
            self.errors.append(message)

    # -- request handling (runs on the server thread) -----------------------

    def handle(
        self,
        path: str,
        headers: dict[str, str],
        body: dict[str, Any],
    ) -> ProviderResponse:
        """Serve one request from the script, recording it first."""
        with self._lock:
            request = RecordedRequest(
                path=path,
                headers=headers,
                body=body,
                call_index=len(self.requests),
            )
            self.requests.append(request)
            self._state.call_count = len(self.requests)
            step = self._steps.pop(0) if self._steps else None
            state = self._state

        if step is None:
            self.record_error(
                f"script exhausted: no step for request {request.call_index} to {path}"
            )
            return error_response(
                500,
                "fake provider script exhausted",
                error_type="server_error",
            )

        if isinstance(step, ProviderResponse):
            return step
        try:
            return step(request, state)
        except Exception as exc:
            # A step that raises (usually a failed assertion about the outgoing
            # request) is reported, never swallowed: the client still gets a
            # response so it cannot hang, and the fixture fails the test at
            # teardown on the recorded error.
            self.record_error(f"script step {request.call_index} raised: {exc!r}")
            return error_response(
                500,
                f"fake provider step raised: {exc!r}",
                error_type="server_error",
            )

    # -- client wiring -----------------------------------------------------

    @property
    def port(self) -> int:
        """Return the bound loopback port."""
        if self._httpd is None:
            raise RuntimeError("FakeProviderServer is not started.")
        return int(self._httpd.server_address[1])

    @property
    def api_base(self) -> str:
        """Return the OpenAI-compatible base URL for this server."""
        return f"http://127.0.0.1:{self.port}/v1"

    def llm_config(self, **overrides: Any) -> dict[str, Any]:
        """Return an ``llm`` config section pointing at this server."""
        config: dict[str, Any] = {
            "model": "openai/fake-model",
            "api_key": "fake-key",
            "api_base": self.api_base,
            "max_retries": 0,
            "timeout_seconds": 5.0,
            "native_probe": False,
            "structured_output": "native",
        }
        config.update(overrides)
        return config

    def client(self, **overrides: Any) -> LLMClient:
        """Return a real ``LLMClient`` wired to this server."""
        return LLMClient.from_config(self.llm_config(**overrides))
