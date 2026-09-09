"""CLI adapter."""

from __future__ import annotations

import json
import queue
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from adapters.session_persistence import persist_done_event, state_for_follow_up
from coordinator import Coordinator


class CLIExitRequested(RuntimeError):
    """Raised when the user requests application exit."""


# Markers rendered before each step when the plan carries `step_status`
# (added by `agent_update_plan`); a plan without it renders exactly as today.
_STEP_STATUS_MARKERS = {
    "pending": "[ ]",
    "in_progress": "[>]",
    "completed": "[x]",
}


class CLIAdapter:
    """CLI interaction contract."""

    def __init__(
        self,
        *,
        sandbox: Any | None = None,
        coordinator: Coordinator | None = None,
        approval_mode: str = "review",
        llm_config: dict[str, Any] | None = None,
        resume_session_id: str | None = None,
        resume_state: dict[str, Any] | None = None,
        input_func: Callable[[str], str] = input,
    ) -> None:
        self._sandbox = sandbox
        self._approval_mode = approval_mode
        self._llm_config = llm_config
        self._input = input_func
        self._session_id = resume_session_id or str(uuid4())
        self._latest_state = resume_state
        self._coordinator = coordinator
        self._events: queue.Queue[dict[str, Any]] = queue.Queue()
        self._pending_clarify_options: list[dict[str, str]] | None = None
        self._pending_clarify_allow_free_text: bool = True
        if self._coordinator is not None and self._latest_state is not None:
            self._coordinator.seed_state(session_id=self._session_id, state=self._latest_state)

    def get_task(self) -> dict[str, Any]:
        """Get next task from the user."""
        text = self._read_input("Task: ").strip()
        if self._is_exit_command(text):
            raise CLIExitRequested()
        if not text:
            raise ValueError("Task cannot be empty.")

        task: dict[str, Any] = {
            "type": "task",
            "text": text,
            "session_id": self._session_id,
            "approval_mode": self._approval_mode,
        }
        if self._latest_state is not None:
            task["state"] = self._state_for_follow_up(self._latest_state)
        return task

    def show(self, event: dict[str, Any]) -> None:
        """Display an agent event."""
        event_type = event.get("type")
        if event_type == "message":
            role = event.get("role")
            raw_content = event.get("content")
            content = self._format_content(raw_content)
            if role == "plan":
                print("\nPlan:")
                print(self._format_plan(raw_content))
                return
            if role == "clarification":
                raw_content = event.get("content")
                if isinstance(raw_content, dict):
                    self._show_structured_clarification(raw_content)
                else:
                    self._pending_clarify_options = None
                    print(f"\nClarification: {content}")
                return
            if role == "status":
                print(f"\nStatus: {content}")
                return
            print(f"\nMessage: {content}")
            return

        if event_type == "action":
            tool = event.get("tool", "unknown")
            result = event.get("result", {})
            exit_code = result.get("exit_code")
            print(f"\nAction: {tool} (exit={exit_code})")
            return

        if event_type == "done":
            success = event.get("success")
            reply = self._format_content(event.get("reply"))
            status = "Success" if success else "Failed"
            print(f"\n{status}: {reply}")
            return

        print(f"\nEvent: {self._format_content(event)}")

    def get_reply(self, role: str) -> dict[str, Any]:
        """Get user feedback for plan review or clarification."""
        if role == "plan":
            answer = self._read_input("Approve plan? [y/n]: ").strip().lower()
            if self._is_exit_command(answer):
                raise CLIExitRequested()
            approved = answer in {"y", "yes"}
            if approved:
                return {"approved": True, "text": ""}
            feedback = self._read_input("Plan feedback: ").strip()
            if self._is_exit_command(feedback):
                raise CLIExitRequested()
            return {"approved": False, "text": feedback}

        if role == "clarification":
            options = self._pending_clarify_options
            if options is not None:
                return self._get_clarification_reply_with_options(options)
            text = self._read_input("Reply: ").strip()
            if self._is_exit_command(text):
                raise CLIExitRequested()
            return {"approved": True, "text": text}

        raise ValueError(f"Unsupported reply role: {role}")

    def run(self) -> None:
        """Drive the adapter event loop."""
        if self._coordinator is not None:
            self._run_with_coordinator()
            return
        if self._sandbox is None:
            raise RuntimeError("CLIAdapter requires either sandbox or coordinator.")

        try:
            while True:
                try:
                    task = self.get_task()
                except CLIExitRequested:
                    break
                except ValueError as exc:
                    print(f"\nError: {exc}")
                    continue

                self._sandbox.run(task)
                exit_requested = False

                while True:
                    event = self._sandbox.receive(timeout_seconds=0.1)
                    if event is None:
                        continue
                    self.show(event)

                    if event.get("type") == "message":
                        role = event.get("role")
                        try:
                            if (
                                role == "plan"
                                and task["approval_mode"] == "review"
                                and not self._is_plan_update(event)
                            ):
                                reply = self.get_reply("plan")
                                self._sandbox.send({"type": "user_reply", **reply})
                            elif role == "clarification":
                                reply = self.get_reply("clarification")
                                self._sandbox.send({"type": "user_reply", **reply})
                        except CLIExitRequested:
                            exit_requested = True
                            break

                    if event.get("type") == "done":
                        self._latest_state = persist_done_event(
                            session_id=str(task["session_id"]),
                            done_event=event,
                        )
                        break

                if exit_requested:
                    break
        finally:
            self._sandbox.stop()

    def stop(self) -> None:
        """Stop adapter-owned runtime resources."""
        if self._coordinator is not None:
            self._coordinator.stop_session(session_id=self._session_id)
            return
        if self._sandbox is not None:
            self._sandbox.stop()

    def _run_with_coordinator(self) -> None:
        if self._coordinator is None:
            raise RuntimeError("coordinator is required for coordinator mode.")

        while True:
            try:
                task = self.get_task()
            except CLIExitRequested:
                return
            except ValueError as exc:
                print(f"\nError: {exc}")
                continue

            status = self._coordinator.start_task(
                session_id=self._session_id,
                text=str(task["text"]),
                sink=self._events.put,
            )
            if status == "busy":
                print("\nA task is already running for this session.")
                continue
            if status == "capacity":
                print("\nThe coordinator is at capacity. Please retry shortly.")
                continue

            exit_requested = False
            while True:
                try:
                    event = self._events.get(timeout=0.1)
                except queue.Empty:
                    continue
                self.show(event)

                if event.get("type") == "message":
                    role = event.get("role")
                    try:
                        if (
                            role == "plan"
                            and task["approval_mode"] == "review"
                            and not self._is_plan_update(event)
                        ):
                            reply = self.get_reply("plan")
                            self._coordinator.submit_reply(
                                session_id=self._session_id,
                                approved=bool(reply["approved"]),
                                text=str(reply["text"]),
                            )
                        elif role == "clarification":
                            reply = self.get_reply("clarification")
                            self._coordinator.submit_reply(
                                session_id=self._session_id,
                                approved=bool(reply["approved"]),
                                text=str(reply["text"]),
                            )
                    except CLIExitRequested:
                        exit_requested = True
                        break

                if event.get("type") == "done":
                    break

            if exit_requested:
                self._coordinator.stop_session(session_id=self._session_id)
                return

    def _show_structured_clarification(self, content: dict[str, Any]) -> None:
        question = content.get("question", "")
        options_raw = content.get("options") or []
        allow_free_text = bool(content.get("allow_free_text", True))
        options: list[dict[str, str]] = list(options_raw)

        print(f"\nClarification: {question}")
        for index, option in enumerate(options, start=1):
            label = option.get("label", "")
            description = option.get("description")
            if description:
                print(f"{index}. {label} — {description}")
            else:
                print(f"{index}. {label}")
        if allow_free_text:
            print("(Enter a number, or type your own answer.)")

        self._pending_clarify_options = options
        self._pending_clarify_allow_free_text = allow_free_text

    def _get_clarification_reply_with_options(
        self, options: list[dict[str, str]]
    ) -> dict[str, Any]:
        allow_free_text = self._pending_clarify_allow_free_text
        while True:
            text = self._read_input("Reply: ").strip()
            if self._is_exit_command(text):
                raise CLIExitRequested()

            if not text:
                print("\nError: reply cannot be empty.")
                continue

            if text.isdigit():
                index = int(text)
                if 1 <= index <= len(options):
                    self._pending_clarify_options = None
                    return {"approved": True, "text": options[index - 1]["label"]}
                print(f"\nError: choose a number between 1 and {len(options)}.")
                continue

            if allow_free_text:
                self._pending_clarify_options = None
                return {"approved": True, "text": text}

            print(f"\nError: enter a number between 1 and {len(options)}.")

    @staticmethod
    def _format_content(content: Any) -> str:
        if isinstance(content, str):
            return content
        return json.dumps(content, ensure_ascii=True, indent=2)

    @staticmethod
    def _format_plan(content: Any) -> str:
        """Render a plan message, adding `[x]/[>]/[ ]` markers when available.

        A plan with no `step_status` (or a malformed one) renders exactly as
        before this method existed: the raw content, JSON-dumped if not a bare
        string.
        """
        if isinstance(content, dict):
            steps = content.get("steps")
            statuses = content.get("step_status")
            if (
                isinstance(steps, list)
                and isinstance(statuses, list)
                and len(statuses) == len(steps)
                and all(status in _STEP_STATUS_MARKERS for status in statuses)
            ):
                goal = content.get("goal")
                lines: list[str] = []
                if isinstance(goal, str) and goal.strip():
                    lines.append(f"Goal: {goal.strip()}")
                lines.extend(
                    f"{_STEP_STATUS_MARKERS[status]} {step}"
                    for step, status in zip(steps, statuses, strict=True)
                    if isinstance(step, str)
                )
                return "\n".join(lines)
        return CLIAdapter._format_content(content)

    @staticmethod
    def _is_plan_update(event: dict[str, Any]) -> bool:
        """Whether a `role="plan"` message is an `agent_update_plan` progress update.

        An update must not re-trigger the one-time `review`-mode plan approval
        that a fresh plan does.
        """
        content = event.get("content")
        return isinstance(content, dict) and content.get("update") is True

    @staticmethod
    def _is_exit_command(text: str) -> bool:
        return text.strip().lower() in {"/quit", "/exit"}

    @staticmethod
    def _state_for_follow_up(state: dict[str, Any]) -> dict[str, Any]:
        return state_for_follow_up(state)

    def _read_input(self, prompt: str) -> str:
        try:
            return self._input(prompt)
        except EOFError as exc:
            raise CLIExitRequested() from exc
