"""Telegram adapter implementation."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any

from coordinator import Coordinator

TELEGRAM_IMPORT_ERROR: Exception | None = None
TelegramApplication: Any = None
TelegramMessageHandler: Any = None
TelegramCallbackQueryHandler: Any = None
TelegramChatAction: Any = None
TelegramInlineKeyboardButton: Any = None
TelegramInlineKeyboardMarkup: Any = None
telegram_filters: Any = None

try:
    from telegram import InlineKeyboardButton as TelegramInlineKeyboardButton
    from telegram import InlineKeyboardMarkup as TelegramInlineKeyboardMarkup
    from telegram.constants import ChatAction as TelegramChatAction
    from telegram.ext import Application as TelegramApplication
    from telegram.ext import CallbackQueryHandler as TelegramCallbackQueryHandler
    from telegram.ext import MessageHandler as TelegramMessageHandler
    from telegram.ext import filters as telegram_filters
except ImportError as exc:  # pragma: no cover - exercised in environments without telegram deps
    TELEGRAM_IMPORT_ERROR = exc


MAX_TELEGRAM_MESSAGE_CHARS = 4096
MAX_TELEGRAM_UPLOAD_BYTES = 50 * 1024 * 1024
MARKDOWN_V2_PARSE_MODE = "MarkdownV2"
TYPING_INTERVAL_SECONDS = 3.0
RECONNECT_BACKOFF_MIN_SECONDS = 1.0
RECONNECT_BACKOFF_MAX_SECONDS = 30.0
MARKDOWN_V2_SPECIAL_CHARS = "_*[]()~`>#+-=|{}.!"
CHOICE_CALLBACK_PREFIX = "sc"
CHOICE_CALLBACK_MAX_BYTES = 64
CHOICE_SESSION_KEY_CHARS = 16
CHOICE_TOKEN_BYTES = 4
CHOICE_EXPIRED_ANSWER = "This choice has expired."
CHOICE_REQUIRED_MESSAGE = "Please choose one of the options above."
# Markers rendered before each step when the plan carries `step_status`
# (added by `agent_update_plan`); escaped like any other MarkdownV2 text.
_STEP_STATUS_MARKERS = {
    "pending": "[ ]",
    "in_progress": "[>]",
    "completed": "[x]",
}
UNAUTHORIZED_MESSAGE = "You are not authorized to use this bot."
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class TelegramLimits:
    """Operational safety limits for Telegram adapter runtime behavior."""

    max_output_total_bytes: int = MAX_TELEGRAM_UPLOAD_BYTES
    max_output_file_bytes: int = 10 * 1024 * 1024


@dataclass(frozen=True)
class ChoiceOption:
    """One tappable choice offered to the user.

    ``approved`` is the ``approved`` flag submitted with the reply, so the same
    keyboard machinery serves clarification options (always approved) and
    approve/deny prompts (deny submits ``approved=False``).
    """

    label: str
    description: str | None = None
    approved: bool = True


@dataclass
class PendingChoices:
    """Per-chat record of the choices whose keyboard is currently live."""

    session_id: str
    session_key: str
    token: str
    options: tuple[ChoiceOption, ...]
    allow_free_text: bool
    body_text: str = ""
    message_id: int | None = None
    parse_mode: str | None = field(default=None)


class TelegramAdapter:
    """Telegram interaction contract."""

    def __init__(
        self,
        *,
        sandbox_factory: Callable[[], Any],
        coordinator: Coordinator | None = None,
        approval_mode: str = "review",
        llm_config: dict[str, Any] | None = None,
        token: str,
        allowed_chat_ids: list[int] | None = None,
        limits: TelegramLimits | None = None,
        session_id_prefix: str = "",
    ) -> None:
        self._sandbox_factory = sandbox_factory
        self._approval_mode = approval_mode
        self._llm_config = llm_config
        self._token = token
        self._allowed_chat_ids = set(allowed_chat_ids or [])
        self._limits = limits or TelegramLimits()
        self._session_id_prefix = session_id_prefix
        self._coordinator = coordinator or Coordinator(
            sandbox_factory=self._sandbox_factory,
            approval_mode=self._approval_mode,
            llm_config=self._llm_config,
        )

        self._application: Any | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._typing_tasks: dict[int, asyncio.Task[None]] = {}
        self._pending_choices: dict[int, PendingChoices] = {}

    def get_task(self, update: Any | None = None) -> dict[str, Any]:
        """Build a task payload from an incoming Telegram update."""
        if update is None:
            raise ValueError("update is required.")

        message = getattr(update, "effective_message", None)
        text = getattr(message, "text", None)
        chat = getattr(update, "effective_chat", None)
        chat_id = getattr(chat, "id", None)
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Task text cannot be empty.")
        if not isinstance(chat_id, int):
            raise ValueError("Missing chat id on Telegram update.")

        task: dict[str, Any] = {
            "type": "task",
            "text": text.strip(),
            "session_id": self._session_id(chat_id),
            "approval_mode": self._approval_mode,
        }
        return task

    async def show(self, event: dict[str, Any], *, chat_id: int) -> None:
        """Display an agent event in the Telegram chat."""
        event_type = event.get("type")
        if event_type == "message":
            role = event.get("role")
            content = event.get("content")
            if role == "plan":
                text = self._format_plan(content)
                is_update = isinstance(content, dict) and content.get("update") is True
                if self._approval_mode == "review" and not is_update:
                    prompt = self._escape_markdown_v2(
                        "Reply with 'approve' to continue, or send feedback to revise the plan."
                    )
                    await self._send_text(
                        chat_id,
                        f"{text}\n\n{prompt}",
                        parse_mode=MARKDOWN_V2_PARSE_MODE,
                    )
                else:
                    await self._send_text(chat_id, text, parse_mode=MARKDOWN_V2_PARSE_MODE)
                return
            if role == "clarification":
                if isinstance(content, dict) and self._parse_choice_options(content.get("options")):
                    await self._show_choice_clarification(chat_id=chat_id, content=content)
                    return
                self._discard_pending_choices(chat_id)
                text = f"*Clarification Needed*\n{self._escape_markdown_v2(self._to_text(content))}"
                await self._send_text(chat_id, text, parse_mode=MARKDOWN_V2_PARSE_MODE)
                return
            if role == "status":
                text = f"*Status:* {self._escape_markdown_v2(self._to_text(content))}"
                await self._send_text(chat_id, text, parse_mode=MARKDOWN_V2_PARSE_MODE)
                return
            await self._send_text(
                chat_id,
                self._escape_markdown_v2(self._to_text(content)),
                parse_mode=MARKDOWN_V2_PARSE_MODE,
            )
            return

        if event_type == "action":
            await self._send_text(
                chat_id,
                self._format_action(event),
                parse_mode=MARKDOWN_V2_PARSE_MODE,
            )
            return

        if event_type == "done":
            success = bool(event.get("success"))
            label = "Success" if success else "Failed"
            reply = self._escape_markdown_v2(self._to_text(event.get("reply")))
            await self._send_text(
                chat_id,
                f"*{label}:* {reply}",
                parse_mode=MARKDOWN_V2_PARSE_MODE,
            )
            await self._send_done_files(chat_id, event.get("files"))
            return

        await self._send_text(
            chat_id,
            self._escape_markdown_v2(self._to_text(event)),
            parse_mode=MARKDOWN_V2_PARSE_MODE,
        )

    def run(self) -> None:
        """Drive the Telegram adapter loop."""
        if TELEGRAM_IMPORT_ERROR is not None:
            raise RuntimeError(
                "python-telegram-bot is not installed. Install runtime dependencies first."
            ) from TELEGRAM_IMPORT_ERROR
        if not self._token.strip():
            raise ValueError("telegram.token must be set when adapter=telegram.")
        if (
            TelegramApplication is None
            or TelegramMessageHandler is None
            or telegram_filters is None
        ):
            raise RuntimeError("Telegram runtime components are unavailable.")

        backoff_seconds = RECONNECT_BACKOFF_MIN_SECONDS
        while True:
            application = TelegramApplication.builder().token(self._token).build()
            self._application = application

            text_filter = telegram_filters.TEXT & ~telegram_filters.COMMAND
            application.add_handler(TelegramMessageHandler(text_filter, self._on_text_message))
            if TelegramCallbackQueryHandler is not None:
                application.add_handler(
                    TelegramCallbackQueryHandler(
                        self._on_choice_callback,
                        pattern=rf"^{CHOICE_CALLBACK_PREFIX}:",
                    )
                )

            try:
                # In multi-adapter mode Telegram may run on a non-main thread.
                # Disable signal registration there (set_wakeup_fd requires main thread).
                application.run_polling(
                    drop_pending_updates=True,
                    stop_signals=None,
                )
                return
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                LOGGER.warning(
                    "Telegram polling failed (%s). Retrying in %.1f seconds.",
                    exc,
                    backoff_seconds,
                )
                time.sleep(backoff_seconds)
                backoff_seconds = min(
                    backoff_seconds * 2.0,
                    RECONNECT_BACKOFF_MAX_SECONDS,
                )
            finally:
                self._cancel_all_typing_tasks()
                self._pending_choices.clear()
                self._application = None

    def stop(self) -> None:
        """Best-effort stop for run_polling loop."""
        self._cancel_all_typing_tasks()
        application = self._application
        if application is None:
            return
        stop_running = getattr(application, "stop_running", None)
        if callable(stop_running):
            try:
                stop_running()
            except Exception:
                return

    async def _on_text_message(self, update: Any, context: Any) -> None:
        del context
        chat = getattr(update, "effective_chat", None)
        message = getattr(update, "effective_message", None)
        chat_id = getattr(chat, "id", None)
        text = getattr(message, "text", None)
        if not isinstance(chat_id, int) or not isinstance(text, str):
            return

        text = text.strip()
        if not text:
            return

        if not await self._ensure_authorized(chat_id):
            return

        if self._loop is None:
            self._loop = asyncio.get_running_loop()

        chat_id_int = chat_id
        session_id = self._session_id(chat_id_int)
        pending = self._coordinator.pending_role(session_id=session_id)
        if pending is None:
            self._discard_pending_choices(chat_id_int)
        if pending is not None:
            pending_choices = self._pending_choices.get(chat_id_int)
            if pending_choices is not None and not pending_choices.allow_free_text:
                await self._send_text(chat_id_int, CHOICE_REQUIRED_MESSAGE)
                return
            approved = True
            reply_text = text
            if pending == "plan":
                parsed = self._parse_plan_reply(text)
                approved = bool(parsed["approved"])
                reply_text = str(parsed["text"])
            submitted = self._coordinator.submit_reply(
                session_id=session_id,
                approved=approved,
                text=reply_text,
            )
            if submitted and pending_choices is not None:
                self._pending_choices.pop(chat_id_int, None)
                await self._clear_choice_keyboard(
                    chat_id=chat_id_int,
                    pending=pending_choices,
                    chosen_label=None,
                )
            if not submitted:
                await self._send_text(
                    chat_id,
                    "No prompt is waiting for a reply right now.",
                )
            return

        def sink(event: dict[str, Any], *, cid: int = chat_id_int) -> None:
            self._emit_from_coordinator(chat_id=cid, event=event)

        status = self._coordinator.start_task(
            session_id=session_id,
            text=text,
            sink=sink,
        )
        if status == "busy":
            await self._send_text(
                chat_id,
                "A task is already running. Wait for completion or answer the active prompt.",
            )
            return
        if status == "capacity":
            await self._send_text(
                chat_id_int,
                (
                    "The bot is at capacity right now. "
                    "Please retry after one of the active tasks finishes."
                ),
            )
            return
        self._ensure_typing_task(chat_id_int)

    async def send_choices(
        self,
        *,
        chat_id: int,
        session_id: str,
        options: tuple[ChoiceOption, ...],
        header: str,
        question: str,
        allow_free_text: bool,
    ) -> PendingChoices | None:
        """Send a prompt with one inline-keyboard button per choice.

        Generic on purpose: clarification options and approve/deny prompts both
        register a per-chat pending record whose index resolves back to the
        option label (and its ``approved`` flag) when a callback arrives.
        """
        if not options:
            return None

        pending = PendingChoices(
            session_id=session_id,
            session_key=self._session_key(session_id),
            token=secrets.token_hex(CHOICE_TOKEN_BYTES),
            options=options,
            allow_free_text=allow_free_text,
        )
        body = self._build_choice_body(
            header=header,
            question=question,
            options=options,
            allow_free_text=allow_free_text,
        )
        pending.body_text = body
        pending.parse_mode = MARKDOWN_V2_PARSE_MODE
        self._pending_choices[chat_id] = pending

        message = await self._send_text(
            chat_id,
            body,
            reply_markup=self._build_choice_keyboard(pending),
            parse_mode=MARKDOWN_V2_PARSE_MODE,
        )
        message_id = getattr(message, "message_id", None)
        if isinstance(message_id, int):
            pending.message_id = message_id
        return pending

    async def resolve_choice_callback(self, update: Any) -> str | None:
        """Resolve an inline-keyboard callback into a submitted reply.

        Returns the chosen label when a reply was submitted, otherwise ``None``.
        """
        query = getattr(update, "callback_query", None)
        if query is None:
            return None

        chat_id = self._callback_chat_id(update)
        if chat_id is None:
            await self._answer_callback(query, CHOICE_EXPIRED_ANSWER)
            return None
        if not self._is_allowed_chat(chat_id):
            await self._answer_callback(query, UNAUTHORIZED_MESSAGE)
            return None

        parsed = self._parse_choice_callback(getattr(query, "data", None))
        pending = self._pending_choices.get(chat_id)
        if parsed is None or pending is None:
            await self._answer_callback(query, CHOICE_EXPIRED_ANSWER)
            return None

        session_key, token, index = parsed
        if session_key != pending.session_key or token != pending.token:
            await self._answer_callback(query, CHOICE_EXPIRED_ANSWER)
            return None
        if not 0 <= index < len(pending.options):
            await self._answer_callback(query, CHOICE_EXPIRED_ANSWER)
            return None

        option = pending.options[index]
        submitted = self._coordinator.submit_reply(
            session_id=pending.session_id,
            approved=option.approved,
            text=option.label,
        )
        if not submitted:
            self._pending_choices.pop(chat_id, None)
            await self._answer_callback(query, CHOICE_EXPIRED_ANSWER)
            return None

        self._pending_choices.pop(chat_id, None)
        await self._answer_callback(query, option.label)
        await self._clear_choice_keyboard(
            chat_id=chat_id,
            pending=pending,
            chosen_label=option.label,
        )
        return option.label

    async def _on_choice_callback(self, update: Any, context: Any) -> None:
        del context
        await self.resolve_choice_callback(update)

    async def _show_choice_clarification(self, *, chat_id: int, content: dict[str, Any]) -> None:
        options = self._parse_choice_options(content.get("options"))
        question_raw = content.get("question")
        question = question_raw if isinstance(question_raw, str) else self._to_text(content)
        allow_free_text_raw = content.get("allow_free_text")
        allow_free_text = True if allow_free_text_raw is None else bool(allow_free_text_raw)
        await self.send_choices(
            chat_id=chat_id,
            session_id=self._session_id(chat_id),
            options=options,
            header="Clarification Needed",
            question=question,
            allow_free_text=allow_free_text,
        )

    @staticmethod
    def _parse_choice_options(raw: Any) -> tuple[ChoiceOption, ...]:
        if not isinstance(raw, list):
            return ()
        options: list[ChoiceOption] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            label = item.get("label")
            if not isinstance(label, str) or not label.strip():
                continue
            description = item.get("description")
            approved = item.get("approved")
            options.append(
                ChoiceOption(
                    label=label.strip(),
                    description=description.strip()
                    if isinstance(description, str) and description.strip()
                    else None,
                    approved=True if approved is None else bool(approved),
                )
            )
        return tuple(options)

    @classmethod
    def _build_choice_body(
        cls,
        *,
        header: str,
        question: str,
        options: tuple[ChoiceOption, ...],
        allow_free_text: bool,
    ) -> str:
        lines = [f"*{cls._escape_markdown_v2(header)}*", cls._escape_markdown_v2(question), ""]
        for index, option in enumerate(options, start=1):
            label = cls._escape_markdown_v2(option.label)
            if option.description:
                lines.append(
                    f"{index}\\. *{label}* — {cls._escape_markdown_v2(option.description)}"
                )
            else:
                lines.append(f"{index}\\. *{label}*")
        lines.append("")
        if allow_free_text:
            lines.append(cls._escape_markdown_v2("Tap an option, or reply with your own answer."))
        else:
            lines.append(cls._escape_markdown_v2("Tap one of the options above."))
        return "\n".join(lines)

    @staticmethod
    def _build_choice_keyboard(pending: PendingChoices) -> Any:
        if TelegramInlineKeyboardMarkup is None or TelegramInlineKeyboardButton is None:
            return None
        rows = [
            [
                TelegramInlineKeyboardButton(
                    option.label,
                    callback_data=TelegramAdapter._choice_callback_data(pending, index),
                )
            ]
            for index, option in enumerate(pending.options)
        ]
        return TelegramInlineKeyboardMarkup(rows)

    @staticmethod
    def _choice_callback_data(pending: PendingChoices, index: int) -> str:
        data = f"{CHOICE_CALLBACK_PREFIX}:{pending.session_key}:{pending.token}:{index}"
        if len(data.encode("utf-8")) > CHOICE_CALLBACK_MAX_BYTES:  # pragma: no cover - defensive
            raise ValueError("Telegram callback data exceeds 64 bytes.")
        return data

    @staticmethod
    def _parse_choice_callback(data: Any) -> tuple[str, str, int] | None:
        if not isinstance(data, str):
            return None
        parts = data.split(":")
        if len(parts) != 4 or parts[0] != CHOICE_CALLBACK_PREFIX:
            return None
        session_key, token, index_raw = parts[1], parts[2], parts[3]
        if not session_key or not token or not index_raw.isdigit():
            return None
        return session_key, token, int(index_raw)

    @staticmethod
    def _session_key(session_id: str) -> str:
        if session_id and ":" not in session_id and len(session_id) <= CHOICE_SESSION_KEY_CHARS:
            return session_id
        digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
        return digest[:CHOICE_SESSION_KEY_CHARS]

    @staticmethod
    def _callback_chat_id(update: Any) -> int | None:
        chat = getattr(update, "effective_chat", None)
        chat_id = getattr(chat, "id", None)
        if isinstance(chat_id, int):
            return chat_id
        query = getattr(update, "callback_query", None)
        message = getattr(query, "message", None)
        message_chat = getattr(message, "chat", None)
        message_chat_id = getattr(message_chat, "id", None)
        if isinstance(message_chat_id, int):
            return message_chat_id
        return None

    @staticmethod
    async def _answer_callback(query: Any, text: str | None = None) -> None:
        answer = getattr(query, "answer", None)
        if not callable(answer):
            return
        try:
            if text is None:
                await answer()
            else:
                await answer(text=text)
        except Exception:
            # Answering is best effort; a failed answer must not drop the reply.
            return

    async def _clear_choice_keyboard(
        self,
        *,
        chat_id: int,
        pending: PendingChoices,
        chosen_label: str | None,
    ) -> None:
        if pending.message_id is None or self._application is None:
            return
        bot = self._require_bot()
        if chosen_label is not None:
            edit_text = getattr(bot, "edit_message_text", None)
            if callable(edit_text):
                suffix = self._escape_markdown_v2(f"Chosen: {chosen_label}")
                try:
                    await edit_text(
                        chat_id=chat_id,
                        message_id=pending.message_id,
                        text=f"{pending.body_text}\n\n_{suffix}_",
                        reply_markup=None,
                        parse_mode=pending.parse_mode,
                    )
                    return
                except Exception:
                    LOGGER.debug("Editing the choice message failed; dropping keyboard instead.")
        edit_markup = getattr(bot, "edit_message_reply_markup", None)
        if not callable(edit_markup):
            return
        try:
            await edit_markup(chat_id=chat_id, message_id=pending.message_id, reply_markup=None)
        except Exception:
            # Keyboard removal is cosmetic; the pending record is already gone.
            return

    def _discard_pending_choices(self, chat_id: int) -> None:
        self._pending_choices.pop(chat_id, None)

    async def _send_done_files(self, chat_id: int, files: Any) -> None:
        if not isinstance(files, list):
            return

        total_bytes = 0
        skipped_for_size = False
        bot = self._require_bot()
        for item in files:
            if not isinstance(item, dict):
                continue
            rel_path = item.get("path")
            content_b64 = item.get("content_b64")
            if not isinstance(rel_path, str) or not isinstance(content_b64, str):
                continue

            size_bytes = self._declared_or_estimated_size(item=item, content_b64=content_b64)
            if size_bytes > self._limits.max_output_file_bytes:
                skipped_for_size = True
                continue
            if total_bytes + size_bytes > self._limits.max_output_total_bytes:
                skipped_for_size = True
                break

            try:
                decoded = base64.b64decode(content_b64, validate=True)
            except binascii.Error:
                continue
            if len(decoded) > self._limits.max_output_file_bytes:
                skipped_for_size = True
                continue
            if total_bytes + len(decoded) > self._limits.max_output_total_bytes:
                skipped_for_size = True
                break

            total_bytes += len(decoded)
            file_name = Path(rel_path).name or "output.bin"
            stream = BytesIO(decoded)
            stream.name = file_name
            await bot.send_document(chat_id=chat_id, document=stream, caption=f"Output: {rel_path}")

        if skipped_for_size:
            limit_mb = self._limits.max_output_total_bytes // (1024 * 1024)
            file_mb = self._limits.max_output_file_bytes // (1024 * 1024)
            await self._send_text(
                chat_id,
                (
                    "Some output files were not sent because Telegram safety limits were exceeded "
                    f"\\(max {file_mb} MB per file, {limit_mb} MB total\\)\\."
                ),
                parse_mode=MARKDOWN_V2_PARSE_MODE,
            )

    async def _send_text(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: Any | None = None,
        parse_mode: str | None = None,
    ) -> Any:
        bot = self._require_bot()
        if parse_mode == MARKDOWN_V2_PARSE_MODE:
            chunks = self._chunk_markdown_text(text, MAX_TELEGRAM_MESSAGE_CHARS)
        else:
            chunks = self._chunk_text(text, MAX_TELEGRAM_MESSAGE_CHARS)
        first_message: Any = None
        for index, chunk in enumerate(chunks):
            markup = reply_markup if index == 0 else None
            try:
                sent = await bot.send_message(
                    chat_id=chat_id,
                    text=chunk,
                    reply_markup=markup,
                    parse_mode=parse_mode,
                )
            except Exception:
                if parse_mode is None:
                    raise
                sent = await bot.send_message(chat_id=chat_id, text=chunk, reply_markup=markup)
            if index == 0:
                first_message = sent
        return first_message

    async def _send_typing(self, chat_id: int) -> None:
        bot = self._require_bot()
        action = "typing"
        if TelegramChatAction is not None:
            action = TelegramChatAction.TYPING
        try:
            await bot.send_chat_action(chat_id=chat_id, action=action)
        except Exception:
            # Best effort; if chat action fails we continue normal event handling.
            return

    def _require_bot(self) -> Any:
        if self._application is None:
            raise RuntimeError("Telegram application is not initialized.")
        return self._application.bot

    @staticmethod
    def _chunk_text(text: str, limit: int) -> list[str]:
        if limit <= 0:
            raise ValueError("Message chunk size limit must be positive.")
        if not text:
            return [""]
        if len(text) <= limit:
            return [text]

        chunks: list[str] = []
        remaining = text
        while len(remaining) > limit:
            split_at = remaining.rfind("\n", 0, limit)
            if split_at <= 0:
                split_at = limit
            chunk = remaining[:split_at]
            chunks.append(chunk)
            remaining = remaining[split_at:]
            if remaining.startswith("\n"):
                remaining = remaining[1:]
        if remaining:
            chunks.append(remaining)
        return chunks

    @classmethod
    def _chunk_markdown_text(cls, text: str, limit: int) -> list[str]:
        if limit <= 0:
            raise ValueError("Message chunk size limit must be positive.")
        if not text:
            return [""]
        if len(text) <= limit:
            return [text]

        chunks: list[str] = []
        remaining = text
        while len(remaining) > limit:
            split_at = cls._find_markdown_split(remaining, limit)
            chunk = remaining[:split_at]
            if not chunk:
                chunk = remaining[:limit]
                split_at = len(chunk)
            chunks.append(chunk)
            remaining = remaining[split_at:]
            if remaining.startswith("\n"):
                remaining = remaining[1:]
        if remaining:
            chunks.append(remaining)
        return chunks

    @staticmethod
    def _find_markdown_split(text: str, limit: int) -> int:
        pos = text.rfind("\n", 0, limit)
        while pos > 0:
            candidate = text[:pos]
            if candidate.count("```") % 2 == 0:
                return pos
            pos = text.rfind("\n", 0, pos)
        fallback = text.rfind("\n", 0, limit)
        if fallback > 0:
            return fallback
        return limit

    @staticmethod
    def _format_plan(content: Any) -> str:
        """Render a plan message, adding `[x]/[>]/[ ]` markers when available.

        A plan with no `step_status` (or a malformed one) renders exactly as
        before those markers existed: numbered steps, no marker prefix.
        """
        if isinstance(content, dict):
            goal = content.get("goal")
            steps = content.get("steps")
            statuses = content.get("step_status")
            markers: list[str] | None = None
            if (
                isinstance(steps, list)
                and isinstance(statuses, list)
                and len(statuses) == len(steps)
                and all(status in _STEP_STATUS_MARKERS for status in statuses)
            ):
                markers = [_STEP_STATUS_MARKERS[status] for status in statuses]
            lines: list[str] = ["*Plan*"]
            if isinstance(goal, str) and goal.strip():
                lines.append(f"*Goal:* {TelegramAdapter._escape_markdown_v2(goal.strip())}")
            if isinstance(steps, list):
                for index, step in enumerate(steps, start=1):
                    if not isinstance(step, str):
                        continue
                    prefix = ""
                    if markers is not None:
                        prefix = f"{TelegramAdapter._escape_markdown_v2(markers[index - 1])} "
                    lines.append(f"{prefix}{index}\\. {TelegramAdapter._escape_markdown_v2(step)}")
            return "\n".join(lines)
        return f"*Plan*\n{TelegramAdapter._escape_markdown_v2(TelegramAdapter._to_text(content))}"

    @staticmethod
    def _format_action(event: dict[str, Any]) -> str:
        tool = event.get("tool", "unknown")
        result = event.get("result")

        status = ""
        preview = ""
        if isinstance(result, dict):
            exit_code = result.get("exit_code")
            if isinstance(exit_code, int):
                status = f" (exit={exit_code})"
            stdout = result.get("stdout")
            stderr = result.get("stderr")
            if isinstance(stdout, str) and stdout.strip():
                preview = stdout.strip()
            elif isinstance(stderr, str) and stderr.strip():
                preview = stderr.strip()

        header = f"*Action:* {TelegramAdapter._escape_markdown_v2(f'{tool}{status}')}"
        if preview:
            preview = preview[:3000]
            escaped_preview = TelegramAdapter._escape_markdown_v2_code(preview)
            return f"{header}\n```text\n{escaped_preview}\n```"
        return header

    def _is_allowed_chat(self, chat_id: int) -> bool:
        return not self._allowed_chat_ids or chat_id in self._allowed_chat_ids

    async def _ensure_authorized(self, chat_id: int) -> bool:
        if self._is_allowed_chat(chat_id):
            return True
        await self._send_text(chat_id, UNAUTHORIZED_MESSAGE)
        return False

    @staticmethod
    def _to_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        return json.dumps(content, ensure_ascii=True, indent=2)

    @staticmethod
    def _declared_or_estimated_size(*, item: dict[str, Any], content_b64: str) -> int:
        declared = item.get("size_bytes")
        if isinstance(declared, int) and declared >= 0:
            return declared
        # Approximate decoded size from base64 length and trailing '=' padding.
        padding = 0
        if content_b64.endswith("=="):
            padding = 2
        elif content_b64.endswith("="):
            padding = 1
        return max(0, (len(content_b64) * 3) // 4 - padding)

    @staticmethod
    def _parse_plan_reply(text: str) -> dict[str, Any]:
        normalized = text.strip().lower()
        if normalized in {"y", "yes", "approve", "approved", "ok", "go", "continue"}:
            return {"approved": True, "text": ""}
        if normalized in {"n", "no", "reject", "rejected"}:
            return {"approved": False, "text": ""}
        return {"approved": False, "text": text}

    def _session_id(self, chat_id: int) -> str:
        return f"{self._session_id_prefix}{chat_id}"

    def _emit_from_coordinator(self, *, chat_id: int, event: dict[str, Any]) -> None:
        loop = self._loop
        if loop is None:
            return
        future = asyncio.run_coroutine_threadsafe(
            self._show_and_track_event(chat_id=chat_id, event=event),
            loop,
        )
        future.add_done_callback(_consume_future_exception)

    async def _show_and_track_event(self, *, chat_id: int, event: dict[str, Any]) -> None:
        await self.show(event, chat_id=chat_id)
        if event.get("type") == "done":
            self._cancel_typing_task(chat_id)
            self._discard_pending_choices(chat_id)

    def _ensure_typing_task(self, chat_id: int) -> None:
        loop = self._loop
        if loop is None:
            return
        existing = self._typing_tasks.get(chat_id)
        if existing is not None and not existing.done():
            return
        self._typing_tasks[chat_id] = loop.create_task(self._typing_pulse(chat_id))

    async def _typing_pulse(self, chat_id: int) -> None:
        session_id = self._session_id(chat_id)
        try:
            while True:
                pending = self._coordinator.pending_role(session_id=session_id)
                if pending is None:
                    try:
                        await self._send_typing(chat_id)
                    except RuntimeError:
                        return
                await asyncio.sleep(TYPING_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            return

    def _cancel_typing_task(self, chat_id: int) -> None:
        task = self._typing_tasks.pop(chat_id, None)
        if task is None:
            return
        task.cancel()

    def _cancel_all_typing_tasks(self) -> None:
        for chat_id in list(self._typing_tasks):
            self._cancel_typing_task(chat_id)

    @staticmethod
    def _escape_markdown_v2(text: str) -> str:
        escaped: list[str] = []
        for char in text:
            if char in MARKDOWN_V2_SPECIAL_CHARS:
                escaped.append(f"\\{char}")
            else:
                escaped.append(char)
        return "".join(escaped)

    @staticmethod
    def _escape_markdown_v2_code(text: str) -> str:
        return text.replace("\\", "\\\\").replace("`", "\\`")


def _consume_future_exception(future: Any) -> None:
    try:
        future.result()
    except Exception:
        return
