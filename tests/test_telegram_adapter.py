"""Tests for TelegramAdapter core behavior."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from adapters.telegram import (
    CHOICE_CALLBACK_MAX_BYTES,
    MARKDOWN_V2_PARSE_MODE,
    TelegramAdapter,
    TelegramLimits,
)
from agent.llm_types import LLMResponse, ToolCall
from coordinator import Coordinator
from sandbox.yolo import YoloSandbox


class FakeBot:
    """Async bot stub for adapter tests."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.documents: list[dict[str, Any]] = []
        self.chat_actions: list[dict[str, Any]] = []
        self.edited_texts: list[dict[str, Any]] = []
        self.edited_markups: list[dict[str, Any]] = []
        self._next_message_id = 100

    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        reply_markup: Any = None,
        parse_mode: str | None = None,
    ) -> Any:
        self.messages.append(
            {
                "chat_id": chat_id,
                "text": text,
                "reply_markup": reply_markup,
                "parse_mode": parse_mode,
            }
        )
        self._next_message_id += 1
        return SimpleNamespace(message_id=self._next_message_id)

    async def edit_message_text(
        self,
        *,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: Any = None,
        parse_mode: str | None = None,
    ) -> None:
        self.edited_texts.append(
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "reply_markup": reply_markup,
                "parse_mode": parse_mode,
            }
        )

    async def edit_message_reply_markup(
        self,
        *,
        chat_id: int,
        message_id: int,
        reply_markup: Any = None,
    ) -> None:
        self.edited_markups.append(
            {"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup}
        )

    async def send_document(self, *, chat_id: int, document: Any, caption: str = "") -> None:
        self.documents.append(
            {
                "chat_id": chat_id,
                "caption": caption,
                "name": getattr(document, "name", ""),
            }
        )

    async def send_chat_action(self, *, chat_id: int, action: str) -> None:
        self.chat_actions.append({"chat_id": chat_id, "action": action})


class FakeApplication:
    """Application wrapper exposing bot attribute."""

    def __init__(self, bot: FakeBot) -> None:
        self.bot = bot


class FakeCoordinator:
    """Coordinator stub for adapter tests."""

    def __init__(self, *, start_status: str = "started") -> None:
        self.start_status = start_status
        self.pending: dict[str, str] = {}
        self.started_tasks: list[dict[str, Any]] = []
        self.submitted_replies: list[dict[str, Any]] = []

    def pending_role(self, *, session_id: str) -> str | None:
        return self.pending.get(session_id)

    def submit_reply(self, *, session_id: str, approved: bool, text: str) -> bool:
        role = self.pending.get(session_id)
        if role is None:
            return False
        self.pending.pop(session_id, None)
        self.submitted_replies.append(
            {"session_id": session_id, "approved": approved, "text": text}
        )
        return True

    def start_task(self, *, session_id: str, text: str, sink: Any) -> str:
        self.started_tasks.append({"session_id": session_id, "text": text, "sink": sink})
        return self.start_status


class ScriptedLLM:
    """Deterministic LLM fixture for Telegram integration tests."""

    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = responses

    def complete(
        self,
        messages: list[dict[str, Any]],
        action_schema: dict[str, Any] | list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        del messages
        del action_schema
        if not self._responses:
            raise AssertionError("ScriptedLLM exhausted responses.")
        return self._responses.pop(0)

    def count_tokens(self, messages: list[dict[str, Any]]) -> int:
        del messages
        return 1


def _update(chat_id: int, text: str) -> Any:
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_message=SimpleNamespace(text=text),
    )


class FakeCallbackQuery:
    """Inline-keyboard callback query stub."""

    def __init__(self, data: Any) -> None:
        self.data = data
        self.answers: list[str | None] = []

    async def answer(self, text: str | None = None) -> None:
        self.answers.append(text)


def _callback_update(chat_id: int, data: Any) -> Any:
    return SimpleNamespace(
        callback_query=FakeCallbackQuery(data),
        effective_chat=SimpleNamespace(id=chat_id),
        effective_message=None,
    )


def _clarification_with_options(*, allow_free_text: bool = True) -> dict[str, Any]:
    return {
        "type": "message",
        "role": "clarification",
        "content": {
            "question": "Which approach?",
            "options": [
                {"label": "Fast path", "description": "Ship quickly"},
                {"label": "Safe path", "description": "Take more time"},
            ],
            "allow_free_text": allow_free_text,
        },
    }


def _adapter_with_options_prompt(
    *,
    chat_id: int = 42,
    allow_free_text: bool = True,
    allowed_chat_ids: list[int] | None = None,
    session_id_prefix: str = "",
) -> tuple[TelegramAdapter, FakeBot, FakeCoordinator]:
    coordinator = FakeCoordinator(start_status="started")
    adapter = TelegramAdapter(
        sandbox_factory=lambda: object(),
        coordinator=coordinator,  # type: ignore[arg-type]
        token="token",
        allowed_chat_ids=allowed_chat_ids,
        session_id_prefix=session_id_prefix,
    )
    bot = FakeBot()
    adapter._application = FakeApplication(bot)  # noqa: SLF001
    asyncio.run(
        adapter.show(
            _clarification_with_options(allow_free_text=allow_free_text),
            chat_id=chat_id,
        )
    )
    coordinator.pending[f"{session_id_prefix}{chat_id}"] = "clarification"
    return adapter, bot, coordinator


def _skills_root() -> Path:
    return Path(__file__).resolve().parents[1] / "skills"


def test_get_task_uses_chat_id_session_and_llm() -> None:
    adapter = TelegramAdapter(
        sandbox_factory=lambda: object(),
        approval_mode="review",
        llm_config={"model": "x", "api_key": "k"},
        token="token",
    )
    task = adapter.get_task(_update(42, "  build a tool  "))

    assert task == {
        "type": "task",
        "text": "build a tool",
        "session_id": "42",
        "approval_mode": "review",
    }


def test_get_task_applies_session_id_prefix_when_configured() -> None:
    adapter = TelegramAdapter(
        sandbox_factory=lambda: object(),
        approval_mode="review",
        llm_config={"model": "x", "api_key": "k"},
        token="token",
        session_id_prefix="telegram-",
    )
    task = adapter.get_task(_update(42, "task"))
    assert task["session_id"] == "telegram-42"


def test_chunk_text_respects_limit() -> None:
    text = "line1\nline2\nline3"
    chunks = TelegramAdapter._chunk_text(text, limit=6)

    assert chunks == ["line1", "line2", "line3"]


def test_chunk_markdown_text_prefers_code_fence_boundaries() -> None:
    text = "*Action:* shell\n```text\nline1\nline2\n```\nend"
    chunks = TelegramAdapter._chunk_markdown_text(text, limit=24)
    assert len(chunks) >= 2
    assert all(chunk.count("```") % 2 == 0 for chunk in chunks[:-1])


def test_show_done_sends_text_and_document() -> None:
    adapter = TelegramAdapter(sandbox_factory=lambda: object(), token="token")
    bot = FakeBot()
    adapter._application = FakeApplication(bot)  # noqa: SLF001

    payload = {
        "type": "done",
        "success": True,
        "reply": "finished",
        "files": [
            {
                "path": "nested/out.txt",
                "content_b64": base64.b64encode(b"artifact").decode("ascii"),
            }
        ],
    }

    asyncio.run(adapter.show(payload, chat_id=7))

    assert bot.messages == [
        {
            "chat_id": 7,
            "text": "*Success:* finished",
            "reply_markup": None,
            "parse_mode": MARKDOWN_V2_PARSE_MODE,
        }
    ]
    assert bot.documents == [{"chat_id": 7, "caption": "Output: nested/out.txt", "name": "out.txt"}]


def test_show_plan_review_uses_text_approval_prompt_without_buttons() -> None:
    adapter = TelegramAdapter(
        sandbox_factory=lambda: object(),
        token="token",
        approval_mode="review",
    )
    bot = FakeBot()
    adapter._application = FakeApplication(bot)  # noqa: SLF001

    asyncio.run(
        adapter.show(
            {"type": "message", "role": "plan", "content": {"steps": ["one"]}},
            chat_id=7,
        )
    )

    assert len(bot.messages) == 1
    assert bot.messages[0]["reply_markup"] is None
    assert "Reply with" in bot.messages[0]["text"]


def test_show_plan_without_step_status_renders_exactly_as_before() -> None:
    adapter = TelegramAdapter(sandbox_factory=lambda: object(), token="token", approval_mode="auto")
    bot = FakeBot()
    adapter._application = FakeApplication(bot)  # noqa: SLF001

    asyncio.run(
        adapter.show(
            {
                "type": "message",
                "role": "plan",
                "content": {"goal": "Ship it", "steps": ["one", "two"]},
            },
            chat_id=7,
        )
    )

    assert bot.messages[0]["text"] == ("*Plan*\n*Goal:* Ship it\n1\\. one\n2\\. two")


def test_show_plan_renders_step_status_markers_when_present() -> None:
    adapter = TelegramAdapter(sandbox_factory=lambda: object(), token="token", approval_mode="auto")
    bot = FakeBot()
    adapter._application = FakeApplication(bot)  # noqa: SLF001

    asyncio.run(
        adapter.show(
            {
                "type": "message",
                "role": "plan",
                "content": {
                    "goal": "Ship it",
                    "steps": ["first", "second", "third"],
                    "step_status": ["completed", "in_progress", "pending"],
                },
            },
            chat_id=7,
        )
    )

    assert bot.messages[0]["text"] == (
        "*Plan*\n*Goal:* Ship it\n\\[x\\] 1\\. first\n\\[\\>\\] 2\\. second\n\\[ \\] 3\\. third"
    )


def test_show_plan_update_does_not_show_the_approval_prompt() -> None:
    adapter = TelegramAdapter(
        sandbox_factory=lambda: object(),
        token="token",
        approval_mode="review",
    )
    bot = FakeBot()
    adapter._application = FakeApplication(bot)  # noqa: SLF001

    asyncio.run(
        adapter.show(
            {
                "type": "message",
                "role": "plan",
                "content": {
                    "goal": "g",
                    "steps": ["one"],
                    "step_status": ["completed"],
                    "referenced_skills": [],
                    "update": True,
                },
            },
            chat_id=7,
        )
    )

    assert len(bot.messages) == 1
    assert "Reply with" not in bot.messages[0]["text"]
    assert "\\[x\\] 1\\. one" in bot.messages[0]["text"]


def test_send_done_files_reports_upload_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    del monkeypatch
    adapter = TelegramAdapter(
        sandbox_factory=lambda: object(),
        token="token",
        limits=TelegramLimits(
            max_output_total_bytes=5,
            max_output_file_bytes=5,
        ),
    )
    bot = FakeBot()
    adapter._application = FakeApplication(bot)  # noqa: SLF001

    files = [
        {
            "path": "out.bin",
            "size_bytes": 10,
            "content_b64": base64.b64encode(b"0123456789").decode("ascii"),
        }
    ]
    asyncio.run(adapter._send_done_files(3, files))  # noqa: SLF001

    assert bot.documents == []
    assert len(bot.messages) == 1
    assert "not sent" in bot.messages[0]["text"]
    assert bot.messages[0]["parse_mode"] == MARKDOWN_V2_PARSE_MODE


def test_on_text_message_starts_task_via_coordinator() -> None:
    coordinator = FakeCoordinator(start_status="started")
    adapter = TelegramAdapter(
        sandbox_factory=lambda: object(),
        coordinator=coordinator,  # type: ignore[arg-type]
        token="token",
    )

    async def scenario() -> None:
        await adapter._on_text_message(_update(42, "run task"), None)  # noqa: SLF001

    asyncio.run(scenario())

    assert len(coordinator.started_tasks) == 1
    assert coordinator.started_tasks[0]["session_id"] == "42"
    assert coordinator.started_tasks[0]["text"] == "run task"


def test_on_text_message_submits_pending_plan_feedback() -> None:
    coordinator = FakeCoordinator(start_status="started")
    coordinator.pending["42"] = "plan"
    adapter = TelegramAdapter(
        sandbox_factory=lambda: object(),
        coordinator=coordinator,  # type: ignore[arg-type]
        token="token",
    )

    async def scenario() -> None:
        await adapter._on_text_message(_update(42, "needs changes"), None)  # noqa: SLF001

    asyncio.run(scenario())

    assert coordinator.submitted_replies == [
        {"session_id": "42", "approved": False, "text": "needs changes"}
    ]
    assert coordinator.started_tasks == []


def test_on_text_message_reports_capacity() -> None:
    coordinator = FakeCoordinator(start_status="capacity")
    adapter = TelegramAdapter(
        sandbox_factory=lambda: object(),
        coordinator=coordinator,  # type: ignore[arg-type]
        token="token",
    )
    bot = FakeBot()
    adapter._application = FakeApplication(bot)  # noqa: SLF001

    async def scenario() -> None:
        await adapter._on_text_message(_update(2, "new task"), None)  # noqa: SLF001

    asyncio.run(scenario())

    assert len(bot.messages) == 1
    assert "at capacity" in bot.messages[0]["text"]


def test_on_text_message_submits_pending_plan_approval() -> None:
    coordinator = FakeCoordinator(start_status="started")
    coordinator.pending["11"] = "plan"
    adapter = TelegramAdapter(
        sandbox_factory=lambda: object(),
        coordinator=coordinator,  # type: ignore[arg-type]
        token="token",
    )

    async def scenario() -> None:
        await adapter._on_text_message(_update(11, "approve"), None)  # noqa: SLF001

    asyncio.run(scenario())
    assert coordinator.submitted_replies == [{"session_id": "11", "approved": True, "text": ""}]


def test_show_status_long_output_is_chunked_for_telegram_limit() -> None:
    adapter = TelegramAdapter(sandbox_factory=lambda: object(), token="token")
    bot = FakeBot()
    adapter._application = FakeApplication(bot)  # noqa: SLF001

    long_status = "x" * 9000
    asyncio.run(
        adapter.show(
            {"type": "message", "role": "status", "content": long_status},
            chat_id=5,
        )
    )

    assert len(bot.messages) >= 3
    assert all(len(message["text"]) <= 4096 for message in bot.messages)
    assert all(message["parse_mode"] == MARKDOWN_V2_PARSE_MODE for message in bot.messages)


def test_telegram_integration_task_plan_approve_execute_done(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    llm = ScriptedLLM(
        responses=[
            LLMResponse(text='{"steps":["check shell"]}', action=None, usage=None),
            LLMResponse(
                text="",
                action=ToolCall(tool="shell", args={"command": "printf hi"}),
                usage=None,
            ),
            LLMResponse(
                text="",
                action=ToolCall(tool="agent_done", args={"reply": "complete"}),
                usage=None,
            ),
        ]
    )
    adapter = TelegramAdapter(
        sandbox_factory=lambda: YoloSandbox(
            skills_dir=str(_skills_root()),
            llm_runtime=llm,
            agent_config={"llm": {"model": "fake/model", "api_key": "fake-key"}},
        ),
        coordinator=Coordinator(
            sandbox_factory=lambda: YoloSandbox(
                skills_dir=str(_skills_root()),
                llm_runtime=llm,
                agent_config={"llm": {"model": "fake/model", "api_key": "fake-key"}},
            ),
            approval_mode="review",
            llm_config={"model": "fake/model", "api_key": "fake-key"},
            max_active_sessions=8,
        ),
        token="token",
        approval_mode="review",
        llm_config={"model": "fake/model", "api_key": "fake-key"},
    )
    bot = FakeBot()
    adapter._application = FakeApplication(bot)  # noqa: SLF001

    async def scenario() -> None:
        await adapter._on_text_message(_update(77, "run task"), None)  # noqa: SLF001
        for _ in range(400):
            if any(message["text"].startswith("*Plan*") for message in bot.messages):
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("Timed out waiting for plan approval prompt.")

        await adapter._on_text_message(_update(77, "approve"), None)  # noqa: SLF001

        for _ in range(400):
            if any(message["text"].startswith("*Success:* complete") for message in bot.messages):
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("Timed out waiting for Telegram session completion.")

    asyncio.run(scenario())

    text_payloads = [message["text"] for message in bot.messages]
    assert any(payload.startswith("*Plan*") for payload in text_payloads)
    assert any(payload.startswith("*Action:*") for payload in text_payloads)
    assert any(payload.startswith("*Success:* complete") for payload in text_payloads)


def test_clarification_with_options_sends_inline_keyboard() -> None:
    adapter, bot, _ = _adapter_with_options_prompt()

    assert len(bot.messages) == 1
    message = bot.messages[0]
    assert message["parse_mode"] == MARKDOWN_V2_PARSE_MODE
    assert "Which approach?" in message["text"]
    assert "Ship quickly" in message["text"]

    markup = message["reply_markup"]
    assert markup is not None
    rows = list(markup.inline_keyboard)
    assert [button.text for row in rows for button in row] == ["Fast path", "Safe path"]
    for index, row in enumerate(rows):
        data = row[0].callback_data
        assert data.startswith("sc:")
        assert data.endswith(f":{index}")
        assert len(data.encode("utf-8")) <= CHOICE_CALLBACK_MAX_BYTES

    pending = adapter._pending_choices[42]  # noqa: SLF001
    assert pending.session_id == "42"
    assert [option.label for option in pending.options] == ["Fast path", "Safe path"]
    assert pending.allow_free_text is True


def test_choice_callback_submits_option_label_verbatim() -> None:
    adapter, bot, coordinator = _adapter_with_options_prompt()
    pending = adapter._pending_choices[42]  # noqa: SLF001
    data = TelegramAdapter._choice_callback_data(pending, 1)  # noqa: SLF001
    update = _callback_update(42, data)

    asyncio.run(adapter._on_choice_callback(update, None))  # noqa: SLF001

    assert coordinator.submitted_replies == [
        {"session_id": "42", "approved": True, "text": "Safe path"}
    ]
    assert update.callback_query.answers == ["Safe path"]
    assert 42 not in adapter._pending_choices  # noqa: SLF001
    assert len(bot.edited_texts) == 1
    assert bot.edited_texts[0]["reply_markup"] is None
    assert "Chosen: Safe path" in bot.edited_texts[0]["text"]


def test_stale_choice_callback_is_expired_and_submits_nothing() -> None:
    adapter, _, coordinator = _adapter_with_options_prompt()
    pending = adapter._pending_choices[42]  # noqa: SLF001

    unknown_chat = _callback_update(7, f"sc:{pending.session_key}:{pending.token}:0")
    wrong_token = _callback_update(42, f"sc:{pending.session_key}:00000000:0")
    out_of_range = _callback_update(42, TelegramAdapter._choice_callback_data(pending, 9))  # noqa: SLF001
    garbage = _callback_update(42, "sc:not-a-callback")

    for update in (unknown_chat, wrong_token, out_of_range, garbage):
        asyncio.run(adapter._on_choice_callback(update, None))  # noqa: SLF001
        assert update.callback_query.answers == ["This choice has expired."]

    assert coordinator.submitted_replies == []
    assert adapter._pending_choices[42] is pending  # noqa: SLF001


def test_choice_callback_from_unauthorized_chat_is_ignored() -> None:
    adapter, _, coordinator = _adapter_with_options_prompt(allowed_chat_ids=[42])
    pending = adapter._pending_choices[42]  # noqa: SLF001
    update = _callback_update(99, TelegramAdapter._choice_callback_data(pending, 0))  # noqa: SLF001

    asyncio.run(adapter._on_choice_callback(update, None))  # noqa: SLF001

    assert coordinator.submitted_replies == []
    assert update.callback_query.answers == ["You are not authorized to use this bot."]
    assert adapter._pending_choices[42] is pending  # noqa: SLF001


def test_free_text_is_accepted_while_options_are_pending() -> None:
    adapter, bot, coordinator = _adapter_with_options_prompt(allow_free_text=True)

    asyncio.run(adapter._on_text_message(_update(42, "neither, do X"), None))  # noqa: SLF001

    assert coordinator.submitted_replies == [
        {"session_id": "42", "approved": True, "text": "neither, do X"}
    ]
    assert 42 not in adapter._pending_choices  # noqa: SLF001
    assert len(bot.edited_markups) == 1
    assert bot.edited_markups[0]["reply_markup"] is None


def test_free_text_is_refused_when_options_disallow_it() -> None:
    adapter, bot, coordinator = _adapter_with_options_prompt(allow_free_text=False)

    asyncio.run(adapter._on_text_message(_update(42, "neither, do X"), None))  # noqa: SLF001

    assert coordinator.submitted_replies == []
    assert bot.messages[-1]["text"] == "Please choose one of the options above."
    assert 42 in adapter._pending_choices  # noqa: SLF001


def test_clarification_without_options_keeps_plain_text_path() -> None:
    coordinator = FakeCoordinator(start_status="started")
    adapter = TelegramAdapter(
        sandbox_factory=lambda: object(),
        coordinator=coordinator,  # type: ignore[arg-type]
        token="token",
    )
    bot = FakeBot()
    adapter._application = FakeApplication(bot)  # noqa: SLF001

    asyncio.run(
        adapter.show(
            {"type": "message", "role": "clarification", "content": "Which color?"},
            chat_id=42,
        )
    )

    assert bot.messages == [
        {
            "chat_id": 42,
            "text": "*Clarification Needed*\nWhich color?",
            "reply_markup": None,
            "parse_mode": MARKDOWN_V2_PARSE_MODE,
        }
    ]
    assert adapter._pending_choices == {}  # noqa: SLF001

    coordinator.pending["42"] = "clarification"
    asyncio.run(adapter._on_text_message(_update(42, "blue"), None))  # noqa: SLF001
    assert coordinator.submitted_replies == [{"session_id": "42", "approved": True, "text": "blue"}]


def test_choice_callback_data_stays_within_telegram_limit_for_long_sessions() -> None:
    adapter, bot, _ = _adapter_with_options_prompt(
        session_id_prefix="telegram-very-long-session-prefix-",
    )
    pending = adapter._pending_choices[42]  # noqa: SLF001

    assert pending.session_id == "telegram-very-long-session-prefix-42"
    assert len(pending.session_key) == 16
    assert pending.session_key not in pending.session_id
    markup = bot.messages[0]["reply_markup"]
    for row in markup.inline_keyboard:
        assert len(row[0].callback_data.encode("utf-8")) <= CHOICE_CALLBACK_MAX_BYTES
