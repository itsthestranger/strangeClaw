"""Core inspect-choose-act-observe loop."""

from __future__ import annotations

import argparse
import base64
import faulthandler
import json
import logging
import re
import sys
import time
import traceback
import zoneinfo
from dataclasses import asdict
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any, Protocol

from agent.broker_client import BrokerClient, HostServiceError
from agent.llm_proxy import LLMProxyRuntime
from agent.llm_types import (
    LLMContextOverflowError,
    LLMResponse,
    LLMRuntime,
    LLMRuntimeError,
    ToolCall,
)
from agent.skills import Skills, SkillsError
from agent.tools import SPILL_DIR_NAME, ToolResult, Tools, wrap_external_data
from agent.transport import DEFAULT_MAX_FRAME_BYTES, VsockTransport

# Quiet by default: emits nothing unless a handler is configured. The Fire guest
# entrypoint (`main`) configures it to stream INFO to stderr -> serial console,
# so the host can see how far the loop got before a silent guest death. Yolo
# constructs `Agent` directly and never configures this, so it stays silent.
LOGGER = logging.getLogger(__name__)

# The guest falls back to UTC rather than failing when the host sent no zone
# name, or one this rootfs's tz database cannot load.
DEFAULT_TIMEZONE = "UTC"
# Used when no `context.token_budget` is configured. The budget bounds the
# execution prompt's messages, so it has to leave room for history on top of
# the fixed part (system prompt, goal, plan, activated skills). The tool
# definitions travel with each provider call outside these messages and are not
# counted against it.
DEFAULT_TOKEN_BUDGET = 16000
# Locale-independent: `%A` would follow LC_TIME, and the prompt must read the
# same on every host.
_WEEKDAY_NAMES = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)

PLANNING_SYSTEM_PROMPT = (
    "You are strangeclaw, a self-hosted autonomous agent. "
    "Create a concise, executable plan for the user goal using available tools and skills."
)

EXECUTION_SYSTEM_PROMPT = (
    "You are in an agentic loop: Inspect -> Choose -> Act -> Observe -> Repeat. "
    "On each turn, inspect goal/plan/history and choose exactly one structured decision. "
    "goal is the only task to work on now: recent_history holds this task's steps only, "
    "and history_summary covers earlier tasks in this session and older steps of this one. "
    "Use a normal tool/args tool call to execute tools. "
    "Use activated_skills in the user payload for workflow guidance and references. "
    "For control decisions, use tool='agent_done', 'agent_clarify', or 'agent_replan'. "
    "For stage-3 skill references, use tool='agent_read_skill_file' "
    "with args.skill and args.path. "
    "If you discover mid-task that another skill would help, use "
    "tool='agent_list_skills' to see every installed skill and "
    "tool='agent_activate_skill' with args.skill to load one for the rest of the task. "
    "For done use args.reply. For clarify use args.question. "
    "For replan you may set args.feedback. "
    "Clarify may also offer args.options (2-6 short tappable choices) and "
    "set args.allow_free_text to say whether an open-ended reply is still accepted. "
    "Keep the plan current as steps complete or change by calling "
    "tool='agent_update_plan' with the full replacement args.steps (each a step and its "
    "status: pending, in_progress, or completed, with at most one in_progress at a time)."
)

# Execution-loop invariants:
# 1. The model issues exactly one structured decision per turn.
# 2. The runtime never chooses decisions for the model.
# 3. The runtime only validates, executes, and feeds observations back.
# 4. Control decisions are model-issued tools: agent_done, agent_clarify,
#    agent_replan, and agent_read_skill_file.
# 5. Free-form prose is not a valid execution-loop decision.
# Hard safety exits (iteration limits, stop events, sandbox/transport failures)
# remain runtime-owned and are not model decisions.

# The resume contract: a summary is a sectioned checkpoint document, not prose.
# ``_build_done_event`` persists it as ``state.summary``; ``_resume_context``
# restores it into ``self._history_summary`` on the next task. These headings,
# in this order, are what ``summary_has_schema`` checks for and what both
# summarization prompts below instruct the model to produce.
_SUMMARY_SCHEMA_HEADINGS: tuple[str, ...] = (
    "## Goal",
    "## Constraints & Preferences",
    "## Progress",
    "### Done",
    "### In Progress",
    "### Blocked",
    "## Key Decisions",
    "## Next Steps",
    "## Critical Context",
)

_SUMMARY_SCHEMA_BLOCK = "\n".join(_SUMMARY_SCHEMA_HEADINGS)

# One session runs many tasks, and the summary carries the earlier ones into the
# next. Without this rule the Goal section kept every earlier task's goal as if
# it were still the goal. `earlier_goal` is present only when a follow-up task
# folds the history it carried in (see `Agent._fold_carried_history`).
_SUMMARY_GOAL_RULE = (
    "The input's current_goal is the task being worked on now, and Goal states "
    "it alone. A different goal in previous_summary belongs to an earlier task "
    "in this session: record it and its outcome under Progress instead. When the "
    "input has earlier_goal, new_events are steps of earlier tasks, the last of "
    "which was earlier_goal, not progress on current_goal. "
)

SUMMARY_SYSTEM_PROMPT = (
    "Summarize agent execution history into a structured Markdown checkpoint "
    "document. Produce exactly these sections, in this order, using these "
    "headings verbatim:\n\n"
    f"{_SUMMARY_SCHEMA_BLOCK}\n\n"
    f"{_SUMMARY_GOAL_RULE}"
    "Use bullet lists under each section. Preserve exact file paths, "
    "identifiers, commands, URLs, and error messages verbatim -- do not "
    "paraphrase them. Record tool outcomes (exit codes, denials, failures) "
    "under Progress. Put unresolved questions under Blocked. Never invent "
    "progress that did not happen. If a section has nothing to report, keep "
    'its heading and give it a single "- (none)" bullet. Output only the '
    "document itself, with no preamble or commentary."
)

SUMMARY_UPDATE_SYSTEM_PROMPT = (
    "Update a structured Markdown checkpoint document of agent execution "
    "history given a previous summary and new events. Produce exactly these "
    "sections, in this order, using these headings verbatim:\n\n"
    f"{_SUMMARY_SCHEMA_BLOCK}\n\n"
    f"{_SUMMARY_GOAL_RULE}"
    "Use bullet lists under each section. PRESERVE every fact from the "
    "previous summary unless the new events contradict it. ADD what the new "
    "events introduce. UPDATE by moving items from In Progress to Done or "
    "Blocked as the new events show. Keep file paths, identifiers, commands, "
    "URLs, and error messages verbatim. Never drop a Next Step unless it was "
    "completed, in which case move it to Done. Record tool outcomes (exit "
    "codes, denials, failures) under Progress. Put unresolved questions under "
    "Blocked. Never invent progress that did not happen. If a section has "
    'nothing to report, keep its heading and give it a single "- (none)" '
    "bullet. Output the full updated document, not a diff, with no preamble "
    "or commentary."
)


def summary_has_schema(text: str) -> bool:
    """Return whether ``text`` contains all checkpoint headings, in order.

    A resumed summary that fails this check is still accepted (it may predate
    this schema, or be a legacy free-text summary) -- see ``_resume_context``,
    which logs that case at INFO rather than rejecting it.
    """
    search_from = 0
    for heading in _SUMMARY_SCHEMA_HEADINGS:
        found_at = text.find(heading, search_from)
        if found_at == -1:
            return False
        search_from = found_at + len(heading)
    return True


EXECUTION_ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tool": {"type": "string"},
        "args": {"type": "object"},
        "reason": {"type": "string"},
    },
    "required": ["tool", "args"],
    "additionalProperties": False,
}

_CONTROL_TOOL_DONE = "agent_done"
_CONTROL_TOOL_CLARIFY = "agent_clarify"
_CONTROL_TOOL_REPLAN = "agent_replan"
_CONTROL_TOOL_READ_SKILL_FILE = "agent_read_skill_file"
_CONTROL_TOOL_LIST_SKILLS = "agent_list_skills"
_CONTROL_TOOL_ACTIVATE_SKILL = "agent_activate_skill"
_CONTROL_TOOL_UPDATE_PLAN = "agent_update_plan"
_CONTROL_TOOL_DECISION_ERROR = "agent_decision_error"

# Ordered so an error message naming the allowed statuses reads naturally.
_PLAN_STEP_STATUSES: tuple[str, ...] = ("pending", "in_progress", "completed")
_PLAN_MAX_STEPS = 30

# Default ceiling on how many skills may be activated for one task, counting
# both the plan's referenced_skills and mid-task activations. Overridable via
# `skills.max_activated`.
DEFAULT_MAX_ACTIVATED_SKILLS = 6
_PROVIDER_SAFE_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_CONTROL_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": _CONTROL_TOOL_DONE,
        "description": "Finish execution and return the final user-facing reply.",
        "parameters": {
            "type": "object",
            "properties": {"reply": {"type": "string"}},
            "required": ["reply"],
            "additionalProperties": False,
        },
    },
    {
        "name": _CONTROL_TOOL_CLARIFY,
        "description": (
            "Ask the user a clarification question before continuing. Optionally offer "
            "2-6 short tappable options (each a label up to 60 chars, with an optional "
            "description up to 200 chars); set allow_free_text (default true) to say "
            "whether an open-ended reply is also accepted."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "options": {
                    "type": "array",
                    "minItems": 2,
                    "maxItems": 6,
                    "items": {
                        "type": "object",
                        "properties": {
                            "label": {"type": "string", "maxLength": 60},
                            "description": {"type": "string", "maxLength": 200},
                        },
                        "required": ["label"],
                        "additionalProperties": False,
                    },
                },
                "allow_free_text": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": _CONTROL_TOOL_REPLAN,
        "description": "Request a fresh plan before continuing execution.",
        "parameters": {
            "type": "object",
            "properties": {"feedback": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": _CONTROL_TOOL_READ_SKILL_FILE,
        "description": (
            "Read a bundled file from an activated skill by relative path. "
            "Supports paging via optional args.offset (character offset, "
            "default 0) and args.max_chars (default the configured "
            "max_file_chars); the observation reports offset, chars_returned, "
            "total_chars, and has_more."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "skill": {"type": "string"},
                "path": {"type": "string"},
                "offset": {"type": "integer"},
                "max_chars": {"type": "integer"},
            },
            "required": ["skill", "path"],
            "additionalProperties": False,
        },
    },
    {
        "name": _CONTROL_TOOL_LIST_SKILLS,
        "description": (
            "List every installed skill, including ones the plan did not reference. "
            "Takes no arguments. The observation carries the skill index "
            "(name and description per skill), the names currently activated for "
            "this task, and a one-line status summary naming any skill directory "
            "that failed to load and why."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": _CONTROL_TOOL_ACTIVATE_SKILL,
        "description": (
            "Activate one installed skill for the rest of this task when you discover "
            "mid-task that you need it, instead of replanning. Its SKILL.md then "
            "appears in activated_skills on every following turn and its bundled "
            "files become readable with agent_read_skill_file. The observation "
            "carries the skill's file manifest and the full activated set; "
            "activating an already-active skill is a harmless no-op."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "skill": {
                    "type": "string",
                    "description": (
                        "Skill name exactly as listed by agent_list_skills (the "
                        "SKILL.md frontmatter name, which may differ from its "
                        "directory name)."
                    ),
                },
            },
            "required": ["skill"],
            "additionalProperties": False,
        },
    },
    {
        "name": _CONTROL_TOOL_UPDATE_PLAN,
        "description": (
            "Replace the plan's step list and mark each step's progress, so adapters can "
            "show live progress instead of a static plan. Call this as steps complete or "
            "as the plan's shape changes; goal and referenced_skills are untouched."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "maxItems": _PLAN_MAX_STEPS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "step": {
                                "type": "string",
                                "description": "Short description of this step.",
                            },
                            "status": {
                                "type": "string",
                                "enum": list(_PLAN_STEP_STATUSES),
                                "description": (
                                    "One of pending, in_progress, completed. At most one "
                                    "step across the whole list may be in_progress."
                                ),
                            },
                        },
                        "required": ["step", "status"],
                        "additionalProperties": False,
                    },
                    "description": (
                        f"The full replacement step list, up to {_PLAN_MAX_STEPS} items. "
                        "The model may add, remove, or reword steps here."
                    ),
                },
                "explanation": {
                    "type": "string",
                    "description": "Optional one-line note on what changed and why.",
                },
            },
            "required": ["steps"],
            "additionalProperties": False,
        },
    },
]
_CONTROL_TOOL_NAMES = {schema["name"] for schema in _CONTROL_TOOL_SCHEMAS}

_CLARIFY_OPTIONS_MIN = 2
_CLARIFY_OPTIONS_MAX = 6
_CLARIFY_OPTION_LABEL_MAX_LEN = 60
_CLARIFY_OPTION_DESCRIPTION_MAX_LEN = 200


def _validate_clarify_options(options_raw: Any) -> list[dict[str, str]] | str:
    """Validate ``agent_clarify`` ``args.options``.

    Returns the parsed option list on success, or an error message string on
    failure -- callers route the error through the same
    ``_emit_control_action_error`` path used for every other malformed
    control-tool argument.
    """
    if not isinstance(options_raw, list):
        return "agent_clarify args.options must be an array when provided."
    if not (_CLARIFY_OPTIONS_MIN <= len(options_raw) <= _CLARIFY_OPTIONS_MAX):
        return (
            f"agent_clarify args.options must have between {_CLARIFY_OPTIONS_MIN} "
            f"and {_CLARIFY_OPTIONS_MAX} items."
        )
    parsed: list[dict[str, str]] = []
    seen_labels: set[str] = set()
    for index, item in enumerate(options_raw):
        if not isinstance(item, dict):
            return f"agent_clarify args.options[{index}] must be an object."
        label = item.get("label")
        if not isinstance(label, str) or not label.strip():
            return f"agent_clarify args.options[{index}].label must be a non-empty string."
        if len(label) > _CLARIFY_OPTION_LABEL_MAX_LEN:
            return (
                f"agent_clarify args.options[{index}].label must be at most "
                f"{_CLARIFY_OPTION_LABEL_MAX_LEN} characters."
            )
        if label in seen_labels:
            return f"agent_clarify args.options labels must be unique: {label!r} is repeated."
        seen_labels.add(label)
        entry: dict[str, str] = {"label": label}
        description = item.get("description")
        if description is not None:
            if not isinstance(description, str):
                return (
                    f"agent_clarify args.options[{index}].description must be a string "
                    "when provided."
                )
            if len(description) > _CLARIFY_OPTION_DESCRIPTION_MAX_LEN:
                return (
                    f"agent_clarify args.options[{index}].description must be at most "
                    f"{_CLARIFY_OPTION_DESCRIPTION_MAX_LEN} characters."
                )
            entry["description"] = description
        parsed.append(entry)
    return parsed


def _validate_update_plan_steps(steps_raw: Any) -> tuple[list[str], list[str]] | str:
    """Validate ``agent_update_plan`` ``args.steps``.

    Returns ``(steps, step_status)`` -- two parallel lists -- on success, or an
    error message string on failure, routed through the same
    ``_emit_control_action_error`` path used for every other malformed
    control-tool argument. Nothing is mutated on failure.
    """
    if not isinstance(steps_raw, list) or not steps_raw:
        return "agent_update_plan args.steps must be a non-empty array."
    if len(steps_raw) > _PLAN_MAX_STEPS:
        return f"agent_update_plan args.steps must have at most {_PLAN_MAX_STEPS} items."

    steps: list[str] = []
    step_status: list[str] = []
    in_progress_count = 0
    for index, item in enumerate(steps_raw):
        if not isinstance(item, dict):
            return f"agent_update_plan args.steps[{index}] must be an object."
        step_text = item.get("step")
        if not isinstance(step_text, str) or not step_text.strip():
            return f"agent_update_plan args.steps[{index}].step must be a non-empty string."
        status = item.get("status")
        if status not in _PLAN_STEP_STATUSES:
            return (
                f"agent_update_plan args.steps[{index}].status must be one of "
                f"{', '.join(_PLAN_STEP_STATUSES)}."
            )
        if status == "in_progress":
            in_progress_count += 1
            if in_progress_count > 1:
                return "agent_update_plan args.steps may have at most one status=in_progress."
        steps.append(step_text.strip())
        step_status.append(status)
    return steps, step_status


_SPAWN_SUBAGENT_TOOL_NAME = "spawn_subagent"
_SUBAGENT_EVENTS_SUMMARY_MAX = 50
# A child needs at least one turn to act and one to report via agent_done; a
# decision error can also cost a turn. Per-call overrides below this floor are
# raised so a delegated child always has room to finish. Applied to both
# max_iterations and timeout_seconds (seconds), bounded by the configured caps.
_SUBAGENT_MIN_OVERRIDE = 3

# Opening of the final reply emitted when the execution loop exhausts its
# iteration budget. A diagnosed cause is appended to it, so the subagent runner
# matches this as a prefix rather than as the whole reply.
MAX_ITERATIONS_REPLY = "Stopped after reaching iteration limit."

# Opening of the clarification shown to a user who can answer. It carries the
# same appended cause as the reply above.
MAX_ITERATIONS_CLARIFICATION = (
    "I reached the maximum iteration limit before finishing. "
    "Please clarify the goal or constraints."
)
_SPAWN_SUBAGENT_SCHEMA: dict[str, Any] = {
    "name": _SPAWN_SUBAGENT_TOOL_NAME,
    "description": (
        "Delegate a separable subtask to a child agent that runs to completion in "
        "the same sandbox/session and returns a single structured result. Sequential "
        "and blocking: one child at a time. The child uses a subset of your tools, "
        "cannot ask the user anything, and reports gaps in its reply."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "task": {"type": "string"},
            "context": {"type": "string"},
            "expected_output": {"type": "string"},
            "allowed_tools": {"type": "array", "items": {"type": "string"}},
            "referenced_skills": {"type": "array", "items": {"type": "string"}},
            "max_iterations": {
                "type": "integer",
                "description": (
                    "Maximum decision turns the child may take, including the final "
                    "agent_done turn that reports its result. Budget at least one turn "
                    "per planned tool call plus one to report (so a search-and-report "
                    "task needs 2+). Omit to use the configured default; very small "
                    "values are raised to a safe floor."
                ),
            },
            "timeout_seconds": {
                "type": "integer",
                "description": (
                    "Wall-clock budget in seconds for the whole child run. Omit to use "
                    "the configured default."
                ),
            },
        },
        "required": ["task"],
        "additionalProperties": False,
    },
}


DECISION_REJECTION_FALLBACK = (
    "LLM response did not contain exactly one structured execution decision."
)


def _decision_rejection_message(response: LLMResponse) -> str:
    """Name the concrete reason a response carried no usable decision.

    Every ``LLMRuntime`` carries it on ``LLMResponse.action_error``: ``LLMClient``
    sets it when extraction fails, and the Fire-mode proxy relays the host's copy.
    A runtime that leaves it unset falls back to the generic message.
    """
    reason = response.action_error
    if isinstance(reason, str) and reason.strip():
        return reason.strip()
    return DECISION_REJECTION_FALLBACK


# Trailing actions inspected when the loop hits its iteration cap. Three in a
# row is the shortest run that reads as a stuck loop rather than a coincidence.
_ITERATION_CAP_TAIL_ACTIONS = 3
# Bound on the error text quoted in the cap message, so it stays one sentence
# and cannot carry a whole failed command's output into the user's reply.
_ITERATION_CAP_ERROR_CHARS = 200


def _action_signature(event: dict[str, Any]) -> str:
    """Return a comparable identity for one action event: its tool plus args."""
    return json.dumps(
        [event.get("tool"), event.get("args")],
        sort_keys=True,
        default=str,
        ensure_ascii=True,
    )


def _iteration_cap_error_excerpt(event: dict[str, Any]) -> str:
    """Return the bounded, single-line ``stderr`` of one failed action event."""
    text = ""
    result = event.get("result")
    if isinstance(result, dict) and isinstance(result.get("stderr"), str):
        text = " ".join(str(result["stderr"]).split())
    if not text:
        return "(no error text)"
    if len(text) > _ITERATION_CAP_ERROR_CHARS:
        return text[:_ITERATION_CAP_ERROR_CHARS].rstrip() + "..."
    return text


def _iteration_cap_reason(history: list[dict[str, Any]]) -> str | None:
    """Name why a run hit its iteration cap, read off the tail of its history.

    A run that exhausts its budget is almost never a run that needed one more
    turn: it is usually stuck repeating one call, or unable to get a usable
    decision out of the model at all. Both are visible in the last few action
    events, and saying which one happened turns "I ran out of turns" into
    something an operator can act on.

    Returns ``None`` when the tail shows neither pattern -- a run that was doing
    different things and simply ran long needs no diagnosis beyond the cap. Only
    ``action`` events are considered; messages and other entries are ignored.
    """
    actions = [
        event for event in history if isinstance(event, dict) and event.get("type") == "action"
    ]
    if len(actions) < _ITERATION_CAP_TAIL_ACTIONS:
        return None
    tail = actions[-_ITERATION_CAP_TAIL_ACTIONS:]

    # Checked before the repeat test, which these events would also satisfy:
    # "no valid decision came back" is the more specific and more useful cause.
    if all(event.get("tool") == _CONTROL_TOOL_DECISION_ERROR for event in tail):
        return (
            f"The last {_ITERATION_CAP_TAIL_ACTIONS} turns produced no valid decision. "
            f"Last error: {_iteration_cap_error_excerpt(tail[-1])}"
        )

    tool = tail[0].get("tool")
    if not isinstance(tool, str) or not tool:
        return None
    signature = _action_signature(tail[0])
    if any(_action_signature(event) != signature for event in tail[1:]):
        return None
    return (
        f"The last {_ITERATION_CAP_TAIL_ACTIONS} actions were identical calls to "
        f"`{tool}`; the loop was not making progress."
    )


class AgentError(RuntimeError):
    """Raised for invalid runtime events/configuration."""


class ContextOverflowError(AgentError):
    """Raised when the context still overflows after one forced compaction.

    Terminal by construction. Compacting again would only shed more of the run
    for a prompt that is too large for reasons compaction cannot reach, and
    retrying without compacting is the livelock this recovery exists to remove.
    """


class LLMRuntimeExhaustedError(AgentError):
    """Raised when the provider failed on every one of several consecutive turns.

    Observing one provider failure and trying again is right for a transient
    fault. Doing it without a limit is not: an outage or an exhausted quota
    outlives the run, so every remaining iteration buys another failed request
    and the task is finally reported as having hit its iteration limit rather
    than as the provider failure it actually was.
    """


# Final reply for a task stopped by an unrecoverable overflow. Deliberately
# distinct from every other failure reply so an operator can tell "the context
# would not fit" apart from a model or tool failure at a glance.
CONTEXT_OVERFLOW_REPLY = (
    "Context overflow persisted after compaction; the task was stopped rather "
    "than retried indefinitely."
)

# Status shown to the user between the overflow and the retry, so a run that
# suddenly loses detail from its history has a visible reason.
OVERFLOW_COMPACTION_STATUS = (
    "The model context overflowed. Compacting the run history and retrying this turn once."
)

# Events kept raw by a forced compaction. The immediately preceding turns are
# what the next decision reasons from; everything older folds into the summary.
_OVERFLOW_RAW_TAIL_EVENTS = 2

# Consecutive provider failures the planning phase and the execution loop absorb
# as observations before they stop the task. Two retries are enough to ride out
# a blip; past that the failure is a standing one (an outage, a daily quota), and
# further attempts only spend the iteration budget on requests that cannot
# succeed. Deliberately a constant and not a config key: it is a loop-safety
# floor, not a tuning knob.
_MAX_CONSECUTIVE_LLM_RUNTIME_ERRORS = 3


def _llm_runtime_exhausted_reply(error: LLMRuntimeError) -> str:
    """Build the final reply for a task stopped by repeated provider failures.

    Names the provider's own message, so the operator reads the cause ("daily
    quota exceeded") rather than a loop statistic.
    """
    return (
        f"The model provider failed {_MAX_CONSECUTIVE_LLM_RUNTIME_ERRORS} times in a row; "
        "the task was stopped rather than retried until the iteration limit. "
        f"Last provider error: {error.message}"
    )


class AgentTransport(Protocol):
    """Transport contract required by Agent."""

    def send(self, event: dict[str, Any]) -> None: ...

    def receive(self, timeout_seconds: float | None = None) -> dict[str, Any] | None: ...


class SubagentRunnerProtocol(Protocol):
    """Runner contract used by Agent to execute one child agent synchronously.

    ``request`` is built entirely by :meth:`Agent._build_subagent_request` from
    validated fields. Alongside the model-authored fields (``task``, ``context``,
    ``expected_output``, ``allowed_tools``, ``referenced_skills``,
    ``max_iterations``, ``timeout_seconds``) it carries ``approval_mode``, which
    the parent takes from its own task event and the model cannot influence.
    """

    def run(self, request: dict[str, Any]) -> dict[str, Any]: ...


class Agent:
    """Main agent runtime."""

    def __init__(
        self,
        *,
        transport: AgentTransport,
        skills_dir: str,
        agent_config: dict[str, Any] | None = None,
        max_iterations: int = 50,
        output_dir: str = "/output",
        agent_config_path: str = "/run/strangeclaw/config.json",
        token_budget: int = DEFAULT_TOKEN_BUDGET,
        summary_threshold: int = 10,
        max_output_total_bytes: int = 10 * 1024 * 1024,
        llm_runtime: LLMRuntime | None = None,
        broker: BrokerClient | None = None,
        subagent_runner: SubagentRunnerProtocol | None = None,
        clarify_enabled: bool = True,
        task_timeout_seconds: float | None = None,
    ) -> None:
        if max_iterations <= 0:
            raise AgentError("max_iterations must be greater than zero.")
        if token_budget <= 0:
            raise AgentError("token_budget must be greater than zero.")
        if summary_threshold <= 0:
            raise AgentError("summary_threshold must be greater than zero.")
        if max_output_total_bytes <= 0:
            raise AgentError("max_output_total_bytes must be greater than zero.")

        self._transport = transport
        self._agent_config_path = Path(agent_config_path)
        self._agent_config = dict(agent_config) if isinstance(agent_config, dict) else None
        if self._agent_config is None:
            if self._agent_config_path.is_file():
                self._agent_config = _load_agent_config_file(self._agent_config_path)
            elif llm_runtime is None:
                self._agent_config = _load_agent_config_file(self._agent_config_path)

        if isinstance(self._agent_config, dict):
            configured_skills_dir = _read_skills_directory(self._agent_config)
            if configured_skills_dir is not None:
                skills_dir = configured_skills_dir
            max_iterations = _read_loop_max_iterations(self._agent_config, fallback=max_iterations)
            token_budget = _read_context_int(
                self._agent_config,
                "token_budget",
                fallback=token_budget,
            )
            summary_threshold = _read_context_int(
                self._agent_config,
                "summary_threshold",
                fallback=summary_threshold,
            )

        skills_max_file_chars = _read_skills_max_file_chars(self._agent_config)
        self._skills_dir = skills_dir
        self._skills = Skills(skills_dir, max_file_chars=skills_max_file_chars)
        self._skills_max_activated = _read_skills_max_activated(self._agent_config)
        # Names activated mid-task through `agent_activate_skill`. Reset per task
        # and re-applied after a replan, so a skill the model asked for is not
        # lost when the plan is regenerated.
        self._mid_task_activated: list[str] = []
        skills_summary = self._skills.summary_line()
        if self._skills.diagnostics():
            # The only channel an operator has for a broken SKILL.md today; the
            # same line is surfaced to the model by `agent_list_skills`.
            LOGGER.warning("skills: %s", skills_summary)
        else:
            LOGGER.info("skills: %s", skills_summary)
        self._broker = broker
        self._tools = Tools(self._agent_config or {}, broker=broker, output_dir=output_dir)
        self._subagent_runner = subagent_runner
        self._subagents_settings = _read_subagents_settings(self._agent_config)
        self._subagents_enabled = _read_subagents_enabled(self._agent_config)
        self._timezone = _read_runtime_timezone(self._agent_config)
        self._clarify_enabled = clarify_enabled
        self._task_timeout_seconds = task_timeout_seconds
        self._deadline: float | None = None
        self._subagent_children_spawned = 0
        self._active_session_id = ""
        self._integrations: list[str] = []
        control_schemas = (
            _CONTROL_TOOL_SCHEMAS
            if clarify_enabled
            else [s for s in _CONTROL_TOOL_SCHEMAS if s["name"] != _CONTROL_TOOL_CLARIFY]
        )
        extra_action_schemas = [_SPAWN_SUBAGENT_SCHEMA] if self._subagents_enabled else []
        self._execution_action_surface = _build_execution_action_surface(
            self._tools.schema(),
            control_schemas=control_schemas,
            extra_schemas=extra_action_schemas,
        )
        self._max_iterations = max_iterations
        self._output_dir = Path(output_dir)
        self._token_budget = token_budget
        self._summary_threshold = summary_threshold
        self._max_output_total_bytes = max_output_total_bytes
        self._llm = llm_runtime or _build_default_llm_runtime(self._require_llm_config())
        self._history_summary: str | None = None
        self._history_summarized_count = 0
        # Where this task's own entries start in its history list. Non-zero only
        # after a follow-up folded the history it carried in; the done state then
        # hands on this task's entries only, as a single task's state always did.
        self._task_history_start = 0
        # One forced compaction per task. A subagent is a separate Agent instance,
        # so a child gets its own budget rather than inheriting a spent one.
        self._overflow_recovery_attempted = False
        # Provider failures since the last plan or decision the provider returned.
        # Reset per task, so the persistent loop starts each task with a clean count.
        self._consecutive_llm_runtime_errors = 0
        # Important: do not call broker-backed _load_integrations() here.
        # In Fire mode, BrokerClient._call_fire() reads from the same transport
        # used for host task delivery; doing this before run_forever() can race
        # and consume/discard the first task event.
        self._integrations = []

    def _load_integrations(self) -> list[str]:
        if self._broker is None:
            return []
        try:
            response = self._broker.call("broker", {"action": "list_integrations"})
        except HostServiceError:
            return []
        names = response.get("integrations")
        if not isinstance(names, list):
            return []
        return sorted(name for name in names if isinstance(name, str) and name.strip())

    def run(self) -> None:
        """Run one task from transport input."""
        task_event = self._wait_for_task_event()
        if task_event is None:
            self._tools.reset_task_state()
            return
        try:
            self._run_task_guarded(task_event)
        finally:
            # A single-task run has no later task-start reset and never reads a
            # `stop`, so this is the only place its background sessions and
            # spilled output can be cleaned up. Yolo builds one Agent per task,
            # which is exactly this path.
            self._tools.reset_task_state()

    def run_forever(self) -> None:
        """Run tasks from transport input until a stop event arrives while idle."""
        while True:
            task_event = self._wait_for_task_event()
            if task_event is None:
                # Stop while idle: clear the spilled shell output before the
                # process (or, in Fire, the session) goes away.
                self._tools.reset_task_state()
                return
            self._run_task_guarded(task_event)

    def _run_task_guarded(self, task_event: dict[str, Any]) -> None:
        """Run one task, converting any unexpected error into a clean failed done.

        Expected, recoverable conditions (broker denials, child failures, LLM
        runtime errors) are already handled inside the loop as observations. This
        is a last-resort safety net for genuinely unexpected errors: it keeps the
        agent process (and, in Fire mode, the session VM) alive and gives the host
        a terminal `done` event instead of an opaque transport disconnect. The
        full traceback is still logged for diagnosis.
        """
        try:
            self._run_task(task_event)
        except Exception as exc:
            LOGGER.exception("Unhandled error during task execution")
            goal = str(task_event.get("text", "")) if isinstance(task_event, dict) else ""
            self._send(
                self._build_done_event(
                    goal=goal,
                    plan=None,
                    history=[],
                    success=False,
                    reply=f"Internal error: {exc}",
                )
            )

    def _run_task(self, task_event: dict[str, Any]) -> None:
        """Run one task event using this agent instance."""
        goal = task_event["text"]
        approval_mode = task_event["approval_mode"]
        self._active_session_id = str(task_event.get("session_id") or "")
        # Drops the previous task's spilled shell output and restarts the spill
        # numbering, so one task never reads or exports another task's logs.
        self._tools.reset_task_state(self._active_session_id or None)
        self._subagent_children_spawned = 0
        self._mid_task_activated = []
        self._deadline = (
            time.monotonic() + self._task_timeout_seconds
            if self._task_timeout_seconds is not None
            else None
        )
        self._integrations = self._load_integrations()
        self._history_summary = None
        self._history_summarized_count = 0
        self._task_history_start = 0
        self._overflow_recovery_attempted = False
        self._consecutive_llm_runtime_errors = 0
        if self._skills.diagnostics():
            # Surfaces the same load summary `agent_list_skills` and the planning
            # prompt already carry, once per task, so a broken SKILL.md is visible
            # to the operator without reading logs.
            self._send(
                {"type": "message", "role": "status", "content": self._skills.summary_line()}
            )

        history, plan, earlier_goal = self._resume_context(task_event)
        try:
            if plan is None:
                # A carried state without its plan is a follow-up: a new task
                # (`state_for_follow_up` drops the plan to force re-planning), so
                # the history it carries belongs to earlier tasks.
                self._fold_carried_history(goal=goal, earlier_goal=earlier_goal, history=history)
                plan = self._planning_phase(
                    goal=goal,
                    approval_mode=approval_mode,
                    history=history,
                )
            plan = self._normalize_plan(plan, goal=goal)
            plan, activated_skills = self._activate_referenced_skills(
                goal=goal,
                approval_mode=approval_mode,
                plan=plan,
                history=history,
            )
        except ContextOverflowError as exc:
            # Caught ahead of the AgentError clause below: an overflow is not a
            # malformed decision, so it must not be reported as one.
            self._emit_context_overflow_done(
                goal=goal,
                plan=plan,
                history=history,
                error=exc,
            )
            return
        except LLMRuntimeExhaustedError as exc:
            # Also ahead of the AgentError clause: planning stopped on the same
            # consecutive-failure rule as an execution turn, so it ends the task
            # the same way rather than as a malformed decision.
            self._emit_llm_runtime_exhausted_done(
                goal=goal,
                plan=plan,
                history=history,
                error=exc,
            )
            return
        except AgentError as exc:
            error_event = self._emit_decision_parse_error(exc)
            history.append(error_event)
            self._send(
                self._build_done_event(
                    goal=goal,
                    plan=plan,
                    history=history,
                    success=False,
                    reply=f"Unable to continue: {exc}",
                )
            )
            return

        # Strict Inspect -> Choose -> Act -> Observe -> Repeat loop.
        # Exactly one model-issued structured decision is required per turn.
        try:
            for iteration in range(self._max_iterations):
                LOGGER.info(
                    "execution iteration %d/%d rss=%s",
                    iteration + 1,
                    self._max_iterations,
                    _format_self_rss(),
                )
                if self._deadline is not None and time.monotonic() >= self._deadline:
                    # Time budget reached at an iteration boundary (a subagent
                    # timeout). Return without a done event; the caller
                    # (SubagentRunner) maps a missing done to a timeout. No effect
                    # for parent agents, which run with no task_timeout_seconds.
                    return
                decision = self._choose_next_decision(
                    goal=goal,
                    plan=plan,
                    history=history,
                    activated_skills=activated_skills,
                )
                if decision is None:
                    continue

                LOGGER.info("decision tool=%s", decision.tool)
                outcome = self._act_on_decision(
                    decision=decision,
                    goal=goal,
                    approval_mode=approval_mode,
                    current_plan=plan,
                    activated_skills=activated_skills,
                    history=history,
                )
                plan = outcome["plan"]
                # Observed ahead of a replan's activation, so the refusal of a skill
                # the new plan has no slot for follows the replan request in history.
                self._observe(history=history, observation=outcome["observation"])
                if outcome.get("replanned"):
                    plan = self._normalize_plan(plan, goal=goal)
                    # Same dict object, refilled in place: mid-task activations
                    # are merged back in rather than dropped by the new plan.
                    plan, activated_skills = self._activate_referenced_skills(
                        goal=goal,
                        approval_mode=approval_mode,
                        plan=plan,
                        history=history,
                        activated=activated_skills,
                    )
                if outcome["done"]:
                    return
        except ContextOverflowError as exc:
            # An overflow compaction could not fix ends the task here with its own
            # reply, rather than falling through to _run_task_guarded's opaque
            # "Internal error" net.
            self._emit_context_overflow_done(
                goal=goal,
                plan=plan,
                history=history,
                error=exc,
            )
            return
        except LLMRuntimeExhaustedError as exc:
            # Same shape as the overflow exit: the provider is not answering, so
            # the task ends here naming that cause instead of burning the rest of
            # the iteration budget on requests that cannot succeed.
            self._emit_llm_runtime_exhausted_done(
                goal=goal,
                plan=plan,
                history=history,
                error=exc,
            )
            return

        # Appended, never substituted: both messages keep their opening text, so
        # the reply still reads as the iteration cap to whoever matches on it.
        cause = _iteration_cap_reason(history)
        suffix = f" {cause}" if cause else ""
        if cause:
            LOGGER.info("iteration cap reached: %s", cause)
        self._send(
            {
                "type": "message",
                "role": "clarification",
                "content": f"{MAX_ITERATIONS_CLARIFICATION}{suffix}",
            }
        )
        self._send(
            self._build_done_event(
                goal=goal,
                plan=plan,
                history=history,
                success=False,
                reply=f"{MAX_ITERATIONS_REPLY}{suffix}",
            )
        )

    def _resume_context(
        self,
        task_event: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], Any | None, str]:
        """Restore carried history, summary and plan, and the carried state's goal.

        The summary is taken to cover all but the last ``summary_threshold``
        entries, which is where the task that produced the state left its raw
        tail. The goal is returned so a follow-up can name it as earlier work.
        """
        state = task_event.get("state")
        if not isinstance(state, dict):
            return [], None, ""

        history: list[dict[str, Any]] = []
        raw_history = state.get("history")
        if isinstance(raw_history, list):
            history = [item for item in raw_history if isinstance(item, dict)]

        summary = state.get("summary")
        if isinstance(summary, str) and summary.strip():
            self._history_summary = summary
            if not summary_has_schema(summary):
                LOGGER.info(
                    "Resumed summary lacks the checkpoint schema; treating it as a "
                    "legacy free-text summary."
                )
        if len(history) > self._summary_threshold:
            self._history_summarized_count = len(history) - self._summary_threshold

        raw_goal = state.get("goal")
        earlier_goal = raw_goal.strip() if isinstance(raw_goal, str) else ""
        return history, state.get("plan"), earlier_goal

    def _fold_carried_history(
        self,
        *,
        goal: str,
        earlier_goal: str,
        history: list[dict[str, Any]],
    ) -> None:
        """Fold a follow-up's carried raw history into the summary before it starts.

        Without this, earlier tasks' entries reach ``recent_history`` as if they
        were this task's own. Only what the carried summary does not already cover
        is folded; afterwards every carried entry counts as summarized, so the
        task's prompts show its own entries only.

        A provider failure follows the rule the planning phase and the execution
        loop use: each one is journalled and the third in a row ends the task. An
        overflow ends it at once, since retrying cannot make the chunk smaller.
        Failures are not added to ``history`` and the summary is only replaced on
        success, so a failed task's done state hands the carried history and
        summary back as they came, and the next task retries the fold instead of
        losing those entries or sending them raw.
        """
        carried = len(history)
        chunk = history[self._history_summarized_count :]
        while chunk:
            try:
                self._summarize_history(
                    chunk,
                    goal=goal,
                    earlier_goal=earlier_goal or "(not recorded)",
                )
            except LLMContextOverflowError as exc:
                raise ContextOverflowError(CONTEXT_OVERFLOW_REPLY) from exc
            except LLMRuntimeError as exc:
                self._emit_llm_runtime_error(exc)
                self._consecutive_llm_runtime_errors += 1
                if self._consecutive_llm_runtime_errors >= _MAX_CONSECUTIVE_LLM_RUNTIME_ERRORS:
                    raise LLMRuntimeExhaustedError(_llm_runtime_exhausted_reply(exc)) from exc
                continue
            self._consecutive_llm_runtime_errors = 0
            LOGGER.info(
                "follow-up task: folded %d carried history entries into the summary", len(chunk)
            )
            break
        self._history_summarized_count = carried
        self._task_history_start = carried

    def _wait_for_task_event(self) -> dict[str, Any] | None:
        while True:
            try:
                event = self._transport.receive()
            except RuntimeError as exc:
                # The host closed the transport while no task was running. There
                # is nothing to finish and nobody left to report to, so this is a
                # clean exit, not a crash: letting it propagate would print the
                # guest FATAL marker on every host-initiated shutdown. A transport
                # failure during a task still propagates.
                LOGGER.info("Transport closed while idle (%s); exiting.", exc)
                return None
            if event is None:
                continue
            event_type = event.get("type")
            if event_type == "stop":
                return None
            if event_type == "task":
                return event

    def _planning_phase(
        self,
        *,
        goal: str,
        approval_mode: str,
        history: list[dict[str, Any]] | None = None,
    ) -> Any:
        feedback: str | None = None
        while True:
            try:
                plan = self._generate_plan(goal=goal, feedback=feedback)
                self._consecutive_llm_runtime_errors = 0
            except LLMContextOverflowError as exc:
                # Ordered before the LLMRuntimeError clause it subclasses. Planning
                # has no failed turn to discard, but the history it replans over is
                # what overflowed, so the same compact-once rule applies; a second
                # overflow (or nothing left to compact) raises ContextOverflowError,
                # which is not an LLMRuntimeError and so leaves this loop.
                self._begin_overflow_recovery(exc, history=history or [], goal=goal)
                continue
            except LLMRuntimeError as exc:
                # The execution loop's rule, on the same count: emitted first, so
                # the journal shows every failure including the one that ends the
                # task, and only then the terminal error.
                observation = self._emit_llm_runtime_error(exc)
                if history is not None:
                    history.append(observation)
                self._consecutive_llm_runtime_errors += 1
                if self._consecutive_llm_runtime_errors >= _MAX_CONSECUTIVE_LLM_RUNTIME_ERRORS:
                    raise LLMRuntimeExhaustedError(_llm_runtime_exhausted_reply(exc)) from exc
                continue
            self._send({"type": "message", "role": "plan", "content": plan})

            # `review` pauses once, here, so a human can accept or redirect the
            # plan. It is a UX affordance: it gates no tool call and no external
            # effect. It therefore only applies where a human can answer — a
            # non-interactive agent (a subagent: clarify_enabled=False) has
            # nobody to reply, so it proceeds on the plan it just published
            # rather than blocking forever on a reply that cannot arrive.
            if approval_mode != "review" or not self._clarify_enabled:
                return plan

            reply = self._wait_for_user_reply()
            if reply["approved"]:
                return plan
            feedback = reply.get("text", "")

    def _generate_plan(self, *, goal: str, feedback: str | None) -> Any:
        llm = self._require_llm()
        messages = self.build_planning_prompt(goal=goal, feedback=feedback)
        response = llm.complete(messages)
        return _parse_json_if_possible(response.text)

    def _normalize_plan(self, plan: Any, *, goal: str) -> dict[str, Any]:
        if isinstance(plan, dict):
            normalized_goal = plan.get("goal")
            if not isinstance(normalized_goal, str) or not normalized_goal.strip():
                normalized_goal = goal
            raw_steps = plan.get("steps")
            steps: list[str] = []
            if isinstance(raw_steps, list):
                steps = [str(step).strip() for step in raw_steps if str(step).strip()]
            raw_refs = plan.get("referenced_skills")
            referenced_skills: list[str] = []
            if isinstance(raw_refs, list):
                referenced_skills = [
                    str(name).strip() for name in raw_refs if isinstance(name, str) and name.strip()
                ]
            normalized: dict[str, Any] = {
                "goal": normalized_goal,
                "steps": steps,
                "referenced_skills": referenced_skills,
            }
            raw_status = plan.get("step_status")
            if (
                isinstance(raw_status, list)
                and len(raw_status) == len(steps)
                and all(status in _PLAN_STEP_STATUSES for status in raw_status)
            ):
                normalized["step_status"] = list(raw_status)
            return normalized
        if isinstance(plan, str):
            return {"goal": goal, "steps": [plan], "referenced_skills": []}
        return {"goal": goal, "steps": [], "referenced_skills": []}

    def _activate_referenced_skills(
        self,
        *,
        goal: str,
        approval_mode: str,
        plan: dict[str, Any],
        history: list[dict[str, Any]],
        activated: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        """Activate the plan's skills plus anything activated mid-task, up to the limit.

        ``activated`` lets a caller hand in the dict the execution loop is
        already passing around: it is refilled in place and returned, so the
        object the loop holds stays the same one ``agent_activate_skill``
        mutates. Names activated mid-task are merged back in (and written into
        the plan) so an ``agent_replan`` -- which asks the model for a brand-new
        plan -- cannot silently drop them.

        The activated set never exceeds ``skills.max_activated``. Mid-task
        activations take their slots first, so a replan cannot evict them; the
        plan's own names fill the rest in plan order. As in
        ``agent_activate_skill``, the limit is checked before a name is looked
        up, so an unknown name only triggers the re-plan when it would have
        been given a slot, and never takes one. Each name left out is refused
        with the ``agent_activate_skill`` limit text, as a refused
        ``agent_activate_skill`` action appended to ``history``, and dropped
        from ``plan["referenced_skills"]``.
        """
        target: dict[str, dict[str, Any]] = {} if activated is None else activated
        current_plan = plan
        attempts = 0
        while True:
            attempts += 1
            if attempts > 3:
                raise AgentError(
                    "Failed to produce a valid plan after 3 replan attempts "
                    "due to unknown referenced_skills."
                )
            refs = self._merge_mid_task_refs(current_plan)
            by_priority = [name for name in refs if name in self._mid_task_activated] + [
                name for name in refs if name not in self._mid_task_activated
            ]
            resolved: dict[str, dict[str, Any]] = {}
            refused: list[str] = []
            activation_error: str | None = None
            for name in by_priority:
                skill_name = name.strip()
                if len(resolved) >= self._skills_max_activated:
                    refused.append(skill_name)
                    continue
                try:
                    resolved[skill_name] = self._skills.get_doc(skill_name)
                except SkillsError as exc:
                    activation_error = (
                        f"Unknown referenced skill '{skill_name}' in plan: {exc}. "
                        "Re-planning with available skills only."
                    )
                    break
            if activation_error is None:
                # Kept in the merged order (plan first, then mid-task), so a plan
                # within the limit reads exactly as it did before the cap.
                kept = [name for name in refs if name in resolved]
                current_plan["referenced_skills"] = kept
                target.clear()
                target.update((name, resolved[name]) for name in kept)
                for skill_name in refused:
                    refusal = self._emit_control_action_error(
                        tool=_CONTROL_TOOL_ACTIVATE_SKILL,
                        args={"skill": skill_name},
                        message=self._activation_limit_message(len(target)),
                    )
                    self._observe(history=history, observation=refusal)
                return current_plan, target

            self._send({"type": "message", "role": "status", "content": activation_error})
            current_plan = self._normalize_plan(
                self._planning_phase(
                    goal=goal,
                    approval_mode=approval_mode,
                    history=history,
                ),
                goal=goal,
            )

    def _merge_mid_task_refs(self, plan: dict[str, Any]) -> list[str]:
        """Return the plan's skill names with mid-task activations folded in.

        The merged list is written back to ``plan["referenced_skills"]`` so the
        plan the model sees, and the plan persisted in ``done.state``, name every
        skill that is actually active. Mid-task names are filtered against the
        index first: an unknown name here would otherwise trigger the
        unknown-skill replan loop forever.
        """
        raw_refs = plan.get("referenced_skills")
        refs: list[str] = []
        if isinstance(raw_refs, list):
            for name in raw_refs:
                if not isinstance(name, str) or not name.strip():
                    continue
                cleaned = name.strip()
                if cleaned not in refs:
                    refs.append(cleaned)
        for name in self._mid_task_activated:
            if name not in refs and self._skills.has(name):
                refs.append(name)
        plan["referenced_skills"] = refs
        return refs

    def _execution_decision(
        self,
        *,
        goal: str,
        plan: Any,
        history: list[dict[str, Any]],
        activated_skills: dict[str, dict[str, Any]],
    ) -> ToolCall:
        llm = self._require_llm()
        messages = self.build_execution_prompt(
            goal=goal,
            plan=plan,
            history=history,
            activated_skills=activated_skills,
        )
        response: LLMResponse = llm.complete(
            messages,
            action_schema=self._execution_action_surface,
        )
        if response.action is not None:
            return response.action
        raise AgentError(_decision_rejection_message(response))

    def _choose_next_decision(
        self,
        *,
        goal: str,
        plan: Any,
        history: list[dict[str, Any]],
        activated_skills: dict[str, dict[str, Any]],
    ) -> ToolCall | None:
        """Ask the model for one decision, recovering once from a context overflow.

        The overflow retry happens here, inside a single turn, rather than by
        returning ``None`` and letting the caller loop again. That keeps the
        recovery off the ``max_iterations`` budget -- an overflow must not cost
        the run a turn it never got a decision from -- and keeps the cause logged
        immediately before the retry it explains.
        """
        retried = False
        while True:
            try:
                decision = self._execution_decision(
                    goal=goal,
                    plan=plan,
                    history=history,
                    activated_skills=activated_skills,
                )
            except LLMContextOverflowError as exc:
                # Ordered before the LLMRuntimeError clause it subclasses. Nothing
                # from the failed attempt reaches `history`: it produced no
                # observation, and recording it would grow the very context that
                # just overflowed -- the livelock this recovery removes.
                if retried:
                    raise ContextOverflowError(CONTEXT_OVERFLOW_REPLY) from exc
                self._begin_overflow_recovery(exc, history=history, goal=goal)
                retried = True
            except LLMRuntimeError as exc:
                # Emitted first, so the journal shows every failure including the
                # one that ends the task, and only then the terminal error.
                history.append(self._emit_llm_runtime_error(exc))
                self._consecutive_llm_runtime_errors += 1
                if self._consecutive_llm_runtime_errors >= _MAX_CONSECUTIVE_LLM_RUNTIME_ERRORS:
                    raise LLMRuntimeExhaustedError(_llm_runtime_exhausted_reply(exc)) from exc
                return None
            except AgentError as exc:
                # A malformed decision still means the provider answered, so the
                # consecutive-failure count starts again from here.
                history.append(self._emit_decision_parse_error(exc))
                self._consecutive_llm_runtime_errors = 0
                return None
            else:
                self._consecutive_llm_runtime_errors = 0
                return decision

    def _begin_overflow_recovery(
        self,
        error: LLMContextOverflowError,
        *,
        history: list[dict[str, Any]],
        goal: str,
    ) -> None:
        """Force one compaction so the overflowing call can be retried once.

        Raises :class:`ContextOverflowError` -- the terminal case -- when this task
        has already spent its one recovery, when there is nothing left to fold
        into the summary, or when the summarization call itself fails. Each of
        those means the next attempt would send a context no smaller than the one
        that was just rejected.
        """
        if self._overflow_recovery_attempted:
            raise ContextOverflowError(CONTEXT_OVERFLOW_REPLY) from error
        self._overflow_recovery_attempted = True
        LOGGER.warning("context overflow; compacting history to retry once: %s", error)
        try:
            compacted = self._compact_history_for_overflow(history, goal=goal)
        except LLMRuntimeError as exc:
            # Includes an overflow on the summarization call itself: the chunk to
            # fold is already too large, so there is no smaller prompt to try.
            raise ContextOverflowError(CONTEXT_OVERFLOW_REPLY) from exc
        if not compacted:
            raise ContextOverflowError(CONTEXT_OVERFLOW_REPLY) from error
        self._send({"type": "message", "role": "status", "content": OVERFLOW_COMPACTION_STATUS})

    def _compact_history_for_overflow(self, history: list[dict[str, Any]], *, goal: str) -> bool:
        """Fold all but a short raw tail of ``history`` into the summary.

        Returns whether anything was folded. ``False`` means the history is empty
        or already summarized down to its tail, so compaction has nothing left to
        give and the caller must treat the overflow as terminal.
        """
        cutoff = len(history) - min(_OVERFLOW_RAW_TAIL_EVENTS, len(history))
        if cutoff <= self._history_summarized_count:
            return False
        self._summarize_history(history[self._history_summarized_count : cutoff], goal=goal)
        self._history_summarized_count = cutoff
        return True

    def _emit_context_overflow_done(
        self,
        *,
        goal: str,
        plan: Any,
        history: list[dict[str, Any]],
        error: ContextOverflowError,
    ) -> None:
        """End the task on an overflow that compaction could not fix."""
        LOGGER.warning("context overflow was not recoverable: %s", error)
        self._send(
            self._build_done_event(
                goal=goal,
                plan=plan,
                history=history,
                success=False,
                reply=str(error),
            )
        )

    def _emit_llm_runtime_exhausted_done(
        self,
        *,
        goal: str,
        plan: Any,
        history: list[dict[str, Any]],
        error: LLMRuntimeExhaustedError,
    ) -> None:
        """End the task after the provider failed on consecutive turns."""
        LOGGER.warning("provider failed on consecutive turns; stopping the task: %s", error)
        self._send(
            self._build_done_event(
                goal=goal,
                plan=plan,
                history=history,
                success=False,
                reply=str(error),
            )
        )

    def _emit_llm_runtime_error(self, error: LLMRuntimeError) -> dict[str, Any]:
        error_result = ToolResult(exit_code=1, stdout="", stderr=error.message)
        action_event = {
            "type": "action",
            "tool": _CONTROL_TOOL_DECISION_ERROR,
            "args": {"category": "llm_runtime_error"},
            "result": asdict(error_result),
        }
        self._send(action_event)
        return action_event

    def _emit_decision_parse_error(self, error: AgentError) -> dict[str, Any]:
        error_result = ToolResult(
            exit_code=1,
            stdout="",
            stderr=(
                "Decision parse error: "
                f"{error} "
                "Return a valid JSON tool call with tool/args and re-check "
                "the skill contracts."
            ),
        )
        action_event = {
            "type": "action",
            "tool": _CONTROL_TOOL_DECISION_ERROR,
            "args": {},
            "result": asdict(error_result),
        }
        self._send(action_event)
        return action_event

    def _act_on_decision(
        self,
        *,
        decision: ToolCall,
        goal: str,
        approval_mode: str,
        current_plan: Any,
        activated_skills: dict[str, dict[str, Any]],
        history: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if decision.tool == _SPAWN_SUBAGENT_TOOL_NAME:
            return self._handle_spawn_subagent(
                decision=decision,
                approval_mode=approval_mode,
                current_plan=current_plan,
            )

        if decision.tool in _CONTROL_TOOL_NAMES:
            return self._handle_control_decision(
                decision=decision,
                control_tool=decision.tool,
                goal=goal,
                approval_mode=approval_mode,
                current_plan=current_plan,
                activated_skills=activated_skills,
                history=history,
            )

        result = self._execute_tool(decision)
        action_event = {
            "type": "action",
            "tool": decision.tool,
            "args": decision.args,
            "result": asdict(result),
        }
        self._send(action_event)
        return {"done": False, "plan": current_plan, "observation": action_event}

    @staticmethod
    def _observe(*, history: list[dict[str, Any]], observation: dict[str, Any] | None) -> None:
        if observation is None:
            return
        history.append(observation)

    def _handle_control_decision(
        self,
        *,
        decision: ToolCall,
        control_tool: str,
        goal: str,
        approval_mode: str,
        current_plan: Any,
        activated_skills: dict[str, dict[str, Any]],
        history: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if control_tool == _CONTROL_TOOL_DONE:
            reply_raw = decision.args.get("reply")
            if not isinstance(reply_raw, str) or not reply_raw.strip():
                error_event = self._emit_control_action_error(
                    tool=control_tool,
                    args=decision.args,
                    message="agent_done requires args.reply as a non-empty string.",
                )
                return {"done": False, "plan": current_plan, "observation": error_event}
            reply = reply_raw
            self._send(
                self._build_done_event(
                    goal=goal,
                    plan=current_plan,
                    history=history,
                    success=True,
                    reply=reply,
                )
            )
            return {"done": True, "plan": current_plan, "observation": None}

        if control_tool == _CONTROL_TOOL_CLARIFY:
            if not self._clarify_enabled:
                error_event = self._emit_control_action_error(
                    tool=control_tool,
                    args=decision.args,
                    message=(
                        "clarification is unavailable in this context; proceed on stated "
                        "assumptions or finish via agent_done and report what you need."
                    ),
                )
                return {"done": False, "plan": current_plan, "observation": error_event}
            question_raw = decision.args.get("question")
            if question_raw is None:
                question = "Please clarify what you want next."
            elif isinstance(question_raw, str):
                question = question_raw or "Please clarify what you want next."
            else:
                error_event = self._emit_control_action_error(
                    tool=control_tool,
                    args=decision.args,
                    message="agent_clarify args.question must be a string when provided.",
                )
                return {"done": False, "plan": current_plan, "observation": error_event}

            options: list[dict[str, str]] | None = None
            options_raw = decision.args.get("options")
            if options_raw is not None:
                parsed_options = _validate_clarify_options(options_raw)
                if isinstance(parsed_options, str):
                    error_event = self._emit_control_action_error(
                        tool=control_tool,
                        args=decision.args,
                        message=parsed_options,
                    )
                    return {"done": False, "plan": current_plan, "observation": error_event}
                options = parsed_options

            allow_free_text_raw = decision.args.get("allow_free_text")
            if allow_free_text_raw is None:
                allow_free_text = True
            elif isinstance(allow_free_text_raw, bool):
                allow_free_text = allow_free_text_raw
            else:
                error_event = self._emit_control_action_error(
                    tool=control_tool,
                    args=decision.args,
                    message="agent_clarify args.allow_free_text must be a boolean when provided.",
                )
                return {"done": False, "plan": current_plan, "observation": error_event}

            content: str | dict[str, Any]
            if options is not None:
                content = {
                    "question": question,
                    "options": options,
                    "allow_free_text": allow_free_text,
                }
            else:
                content = question
            self._send({"type": "message", "role": "clarification", "content": content})
            user_reply = self._wait_for_user_reply()
            clarify_observation: dict[str, Any] = {
                "type": "clarification",
                "question": question,
                "user_reply": user_reply.get("text", ""),
            }
            if options is not None:
                clarify_observation["options"] = options
                clarify_observation["allow_free_text"] = allow_free_text
            return {
                "done": False,
                "plan": current_plan,
                "observation": clarify_observation,
            }

        if control_tool == _CONTROL_TOOL_REPLAN:
            feedback_raw = decision.args.get("feedback")
            if feedback_raw is None:
                feedback = ""
            elif isinstance(feedback_raw, str):
                feedback = feedback_raw
            else:
                error_event = self._emit_control_action_error(
                    tool=control_tool,
                    args=decision.args,
                    message="agent_replan args.feedback must be a string when provided.",
                )
                return {"done": False, "plan": current_plan, "observation": error_event}
            new_plan = self._planning_phase(
                goal=goal,
                approval_mode=approval_mode,
                history=history,
            )
            observation: dict[str, Any] | None = None
            if feedback:
                observation = {"type": "replan", "feedback": feedback}
            return {
                "done": False,
                "plan": new_plan,
                "observation": observation,
                "replanned": True,
            }

        if control_tool == _CONTROL_TOOL_UPDATE_PLAN:
            return self._handle_update_plan(
                decision=decision,
                current_plan=current_plan,
            )

        if control_tool == _CONTROL_TOOL_LIST_SKILLS:
            return self._handle_list_skills(
                current_plan=current_plan,
                activated_skills=activated_skills,
            )

        if control_tool == _CONTROL_TOOL_ACTIVATE_SKILL:
            return self._handle_activate_skill(
                decision=decision,
                current_plan=current_plan,
                activated_skills=activated_skills,
            )

        if control_tool == _CONTROL_TOOL_READ_SKILL_FILE:
            skill_raw = decision.args.get("skill")
            path_raw = decision.args.get("path")
            offset_raw = decision.args.get("offset", 0)
            max_chars_raw = decision.args.get("max_chars")
            offset_valid = not isinstance(offset_raw, bool) and isinstance(offset_raw, int)
            max_chars_valid = max_chars_raw is None or (
                not isinstance(max_chars_raw, bool) and isinstance(max_chars_raw, int)
            )
            if (
                not isinstance(skill_raw, str)
                or not skill_raw
                or not isinstance(path_raw, str)
                or not path_raw
                or not offset_valid
                or not max_chars_valid
            ):
                error_event = self._emit_control_action_error(
                    tool=control_tool,
                    args=decision.args,
                    message=(
                        "agent_read_skill_file requires args.skill and args.path "
                        "as non-empty strings, and optional args.offset/args.max_chars "
                        "as integers."
                    ),
                )
                return {"done": False, "plan": current_plan, "observation": error_event}
            skill_name = skill_raw
            relative_path = path_raw
            offset = offset_raw
            max_chars = max_chars_raw
            if skill_name not in activated_skills:
                denied_event = self._emit_control_action_error(
                    tool=control_tool,
                    args={"skill": skill_name, "path": relative_path},
                    message=(
                        f"Skill file read denied: skill '{skill_name}' is not activated "
                        "for this plan."
                    ),
                )
                return {"done": False, "plan": current_plan, "observation": denied_event}
            read_result: ToolResult
            chunk = ""
            total_chars = 0
            has_more = False
            try:
                chunk, total_chars, has_more = self._skills.read_file(
                    skill_name, relative_path, offset=offset, max_chars=max_chars
                )
                read_result = ToolResult(exit_code=0, stdout=chunk, stderr="")
            except SkillsError as exc:
                read_result = ToolResult(
                    exit_code=1,
                    stdout="",
                    stderr=f"Skill file read error: {exc}",
                )
            result_payload: dict[str, Any] = {
                **asdict(read_result),
                "offset": offset,
                "chars_returned": len(chunk),
                "total_chars": total_chars,
                "has_more": has_more,
            }
            action_event = {
                "type": "action",
                "tool": _CONTROL_TOOL_READ_SKILL_FILE,
                "args": {
                    "skill": skill_name,
                    "path": relative_path,
                    "offset": offset,
                    "max_chars": max_chars,
                },
                "result": result_payload,
            }
            self._send(action_event)
            return {"done": False, "plan": current_plan, "observation": action_event}

        error_event = self._emit_control_action_error(
            tool=control_tool,
            args=decision.args,
            message="Unsupported control tool.",
        )
        return {"done": False, "plan": current_plan, "observation": error_event}

    def _handle_list_skills(
        self,
        *,
        current_plan: Any,
        activated_skills: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        """Stage-1 discovery on demand: the whole skill index, mid-task.

        The status summary rides along so a skill that is missing from the index
        because its SKILL.md is broken is distinguishable from one that was never
        installed -- by the model, and through it by the user.
        """
        payload = {
            "skills": self._skills.index(),
            "activated": sorted(activated_skills),
            "max_activated": self._skills_max_activated,
            "summary": self._skills.summary_line(),
            "diagnostics": self._skills.diagnostics_payload(),
        }
        action_event = {
            "type": "action",
            "tool": _CONTROL_TOOL_LIST_SKILLS,
            "args": {},
            "result": asdict(
                ToolResult(
                    exit_code=0,
                    stdout=json.dumps(payload, ensure_ascii=True, indent=2),
                    stderr="",
                )
            ),
        }
        self._send(action_event)
        return {"done": False, "plan": current_plan, "observation": action_event}

    def _handle_activate_skill(
        self,
        *,
        decision: ToolCall,
        current_plan: Any,
        activated_skills: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        """Stage-2 activation on demand, without regenerating the plan.

        ``activated_skills`` is the very dict the execution loop passes to
        ``build_execution_prompt``, so writing into it here is what puts the
        SKILL.md in front of the model from the next turn on. The name is also
        recorded on the agent so a later ``agent_replan`` keeps it (see
        ``_merge_mid_task_refs``).
        """
        skill_raw = decision.args.get("skill")
        if not isinstance(skill_raw, str) or not skill_raw.strip():
            error_event = self._emit_control_action_error(
                tool=_CONTROL_TOOL_ACTIVATE_SKILL,
                args=decision.args,
                message="agent_activate_skill requires args.skill as a non-empty string.",
            )
            return {"done": False, "plan": current_plan, "observation": error_event}
        skill_name = skill_raw.strip()

        if skill_name in activated_skills:
            return self._emit_activate_skill_action(
                skill_name=skill_name,
                files=list(activated_skills[skill_name].get("files", [])),
                activated_skills=activated_skills,
                current_plan=current_plan,
                message=f"Skill '{skill_name}' is already activated; nothing changed.",
            )

        if len(activated_skills) >= self._skills_max_activated:
            error_event = self._emit_control_action_error(
                tool=_CONTROL_TOOL_ACTIVATE_SKILL,
                args={"skill": skill_name},
                message=self._activation_limit_message(len(activated_skills)),
            )
            return {"done": False, "plan": current_plan, "observation": error_event}

        try:
            document = self._skills.get_doc(skill_name)
        except SkillsError as exc:
            error_event = self._emit_control_action_error(
                tool=_CONTROL_TOOL_ACTIVATE_SKILL,
                args={"skill": skill_name},
                message=f"Skill activation failed: {exc}",
            )
            return {"done": False, "plan": current_plan, "observation": error_event}

        activated_skills[skill_name] = document
        if skill_name not in self._mid_task_activated:
            self._mid_task_activated.append(skill_name)
        if isinstance(current_plan, dict):
            self._merge_mid_task_refs(current_plan)
        files = list(document.get("files", []))
        manifest = ", ".join(files) if files else "(none)"
        return self._emit_activate_skill_action(
            skill_name=skill_name,
            files=files,
            activated_skills=activated_skills,
            current_plan=current_plan,
            message=(
                f"Activated skill '{skill_name}'. Its SKILL.md is in activated_skills "
                f"from the next turn on. Bundled files readable with "
                f"agent_read_skill_file: {manifest}"
            ),
        )

    def _activation_limit_message(self, active_count: int) -> str:
        """Return the refusal for an activation past ``skills.max_activated``.

        One wording for both routes that can reach the limit: an
        ``agent_activate_skill`` call and the plan's ``referenced_skills``.
        """
        return (
            f"Skill activation denied: {active_count} skills are already "
            f"activated and the limit is {self._skills_max_activated} "
            "(skills.max_activated). Work with the activated skills, or replan "
            "with a smaller set."
        )

    def _emit_activate_skill_action(
        self,
        *,
        skill_name: str,
        files: list[str],
        activated_skills: dict[str, dict[str, Any]],
        current_plan: Any,
        message: str,
    ) -> dict[str, Any]:
        action_event = {
            "type": "action",
            "tool": _CONTROL_TOOL_ACTIVATE_SKILL,
            "args": {"skill": skill_name},
            "result": {
                **asdict(ToolResult(exit_code=0, stdout=message, stderr="")),
                "skill": skill_name,
                "files": files,
                "activated_skills": sorted(activated_skills),
            },
        }
        self._send(action_event)
        return {"done": False, "plan": current_plan, "observation": action_event}

    def _handle_update_plan(
        self,
        *,
        decision: ToolCall,
        current_plan: Any,
    ) -> dict[str, Any]:
        """Handle ``agent_update_plan``: replace the step list and its statuses.

        ``current_plan`` is mutated in place rather than replaced, so ``goal``
        and ``referenced_skills`` -- including any mid-task activations
        ``_merge_mid_task_refs`` folded in -- survive untouched. On success this
        emits a ``message role="plan"`` carrying the structured plan (marked
        ``update: True`` so adapters/coordinator can tell it apart from the
        initial plan and not re-trigger review approval) plus an ``action``
        observation for the model.
        """
        parsed = _validate_update_plan_steps(decision.args.get("steps"))
        if isinstance(parsed, str):
            error_event = self._emit_control_action_error(
                tool=_CONTROL_TOOL_UPDATE_PLAN,
                args=decision.args,
                message=parsed,
            )
            return {"done": False, "plan": current_plan, "observation": error_event}
        steps, step_status = parsed

        explanation_raw = decision.args.get("explanation")
        if explanation_raw is not None and not isinstance(explanation_raw, str):
            error_event = self._emit_control_action_error(
                tool=_CONTROL_TOOL_UPDATE_PLAN,
                args=decision.args,
                message="agent_update_plan args.explanation must be a string when provided.",
            )
            return {"done": False, "plan": current_plan, "observation": error_event}

        current_plan["steps"] = steps
        current_plan["step_status"] = step_status

        completed = sum(1 for status in step_status if status == "completed")
        in_progress_step = next(
            (index for index, status in enumerate(step_status, start=1) if status == "in_progress"),
            None,
        )
        summary = f"Plan updated: {completed}/{len(steps)} completed"
        summary += (
            f", step {in_progress_step} in progress." if in_progress_step is not None else "."
        )

        plan_message: dict[str, Any] = {
            "goal": current_plan.get("goal"),
            "steps": steps,
            "step_status": step_status,
            "referenced_skills": current_plan.get("referenced_skills", []),
            # Distinguishes a mid-task progress update from the initial plan so
            # adapters/coordinator don't treat it as a fresh approval request --
            # see the `review`-mode note on the `agent_update_plan` backlog task.
            "update": True,
        }
        self._send({"type": "message", "role": "plan", "content": plan_message})

        action_event = {
            "type": "action",
            "tool": _CONTROL_TOOL_UPDATE_PLAN,
            "args": decision.args,
            "result": asdict(ToolResult(exit_code=0, stdout=summary, stderr="")),
        }
        self._send(action_event)
        return {"done": False, "plan": current_plan, "observation": action_event}

    def _execute_tool(self, decision: ToolCall) -> ToolResult:
        return self._tools.execute(decision)

    def _handle_spawn_subagent(
        self,
        *,
        decision: ToolCall,
        approval_mode: str,
        current_plan: Any,
    ) -> dict[str, Any]:
        args = decision.args if isinstance(decision.args, dict) else {}
        if not self._subagents_enabled:
            return self._emit_subagent_observation(
                args=args,
                envelope={
                    "success": False,
                    "status": "disabled",
                    "reason": (
                        "subagents are disabled; both tools.spawn_subagent and "
                        "subagents.enabled must be true."
                    ),
                },
                plan=current_plan,
            )

        request, error = self._build_subagent_request(args, approval_mode=approval_mode)
        if request is None:
            return self._emit_subagent_observation(
                args=args,
                envelope={
                    "success": False,
                    "status": "invalid_request",
                    "reason": error or "invalid spawn_subagent request.",
                },
                plan=current_plan,
            )

        max_children = _read_pos_int_field(self._subagents_settings, "max_children_per_task", 3)
        if self._subagent_children_spawned >= max_children:
            return self._emit_subagent_observation(
                args=args,
                envelope={
                    "success": False,
                    "status": "invalid_request",
                    "reason": (f"max_children_per_task ({max_children}) reached for this task."),
                },
                plan=current_plan,
            )

        runner = self._resolve_subagent_runner()
        if runner is None:
            return self._emit_subagent_observation(
                args=args,
                envelope={
                    "success": False,
                    "status": "child_failed",
                    "reason": "subagent runtime is not available in this sandbox.",
                },
                plan=current_plan,
            )

        self._subagent_children_spawned += 1
        LOGGER.info(
            "spawn_subagent: starting child %d/%d rss=%s",
            self._subagent_children_spawned,
            max_children,
            _format_self_rss(),
        )
        try:
            envelope = runner.run(request)
        except Exception as exc:  # child failures are observations, never parent crashes
            LOGGER.warning("spawn_subagent: child raised: %s", exc)
            envelope = {"success": False, "status": "child_failed", "reason": str(exc)}
        LOGGER.info(
            "spawn_subagent: child returned status=%s rss=%s",
            envelope.get("status") if isinstance(envelope, dict) else "?",
            _format_self_rss(),
        )
        return self._emit_subagent_observation(args=args, envelope=envelope, plan=current_plan)

    def _resolve_subagent_runner(self) -> SubagentRunnerProtocol | None:
        if self._subagent_runner is not None:
            return self._subagent_runner
        if self._llm is None:
            return None
        from agent.subagents import SubagentRunner

        return SubagentRunner(
            llm_runtime=self._llm,
            broker=self._broker,
            skills_dir=self._skills_dir,
            base_config=self._agent_config or {},
            parent_enabled_tools=self._tools.list_enabled(),
            parent_session_id=self._active_session_id,
            output_root=str(self._output_dir / "subagents"),
            limits=self._subagents_settings,
        )

    def _build_subagent_request(
        self,
        args: dict[str, Any],
        *,
        approval_mode: str,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Build the runner request from validated args plus inherited settings.

        ``approval_mode`` is the parent's own mode, taken from the task event and
        threaded down by the caller. It is deliberately not read out of ``args``:
        `spawn_subagent`'s model-facing schema has no such field, so the model
        cannot choose a child's mode.
        """
        task = args.get("task")
        if not isinstance(task, str) or not task.strip():
            return None, "spawn_subagent requires args.task as a non-empty string."

        context = args.get("context", "")
        if context is None:
            context = ""
        if not isinstance(context, str):
            return None, "spawn_subagent args.context must be a string when provided."

        expected_output = args.get("expected_output", "")
        if expected_output is None:
            expected_output = ""
        if not isinstance(expected_output, str):
            return None, "spawn_subagent args.expected_output must be a string when provided."

        allowed_tools, allowed_error = self._validate_subagent_allowed_tools(
            args.get("allowed_tools")
        )
        if allowed_error is not None:
            return None, allowed_error

        referenced_skills, skills_error = self._validate_subagent_referenced_skills(
            args.get("referenced_skills")
        )
        if skills_error is not None:
            return None, skills_error

        max_iterations, iter_error = self._clamp_subagent_int(
            args.get("max_iterations"),
            cap=_read_pos_int_field(self._subagents_settings, "max_iterations", 20),
            field="max_iterations",
            floor=_SUBAGENT_MIN_OVERRIDE,
        )
        if iter_error is not None:
            return None, iter_error

        timeout_seconds, timeout_error = self._clamp_subagent_int(
            args.get("timeout_seconds"),
            cap=_read_pos_int_field(self._subagents_settings, "timeout_seconds", 600),
            field="timeout_seconds",
            floor=_SUBAGENT_MIN_OVERRIDE,
        )
        if timeout_error is not None:
            return None, timeout_error

        max_context_chars = _read_pos_int_field(
            self._subagents_settings, "max_context_chars", 20000
        )
        return {
            "task": task.strip(),
            "context": _truncate_to(context, max_context_chars),
            "expected_output": expected_output,
            "allowed_tools": allowed_tools,
            "referenced_skills": referenced_skills,
            "max_iterations": max_iterations,
            "timeout_seconds": timeout_seconds,
            "approval_mode": approval_mode,
        }, None

    def _validate_subagent_allowed_tools(
        self,
        raw: Any,
    ) -> tuple[list[str] | None, str | None]:
        parent_tools = set(self._tools.list_enabled())
        if raw is None:
            return sorted(parent_tools), None
        if not isinstance(raw, list):
            return None, "spawn_subagent args.allowed_tools must be an array of tool names."
        result: list[str] = []
        for entry in raw:
            if not isinstance(entry, str) or not entry.strip():
                return None, "spawn_subagent args.allowed_tools must contain only tool names."
            name = entry.strip()
            if name == _SPAWN_SUBAGENT_TOOL_NAME:
                return None, "spawn_subagent cannot be delegated to a child (no recursion)."
            if name not in parent_tools:
                return None, (
                    "spawn_subagent args.allowed_tools includes a tool not enabled for "
                    f"the parent: {name}."
                )
            if name not in result:
                result.append(name)
        return sorted(result), None

    def _validate_subagent_referenced_skills(
        self,
        raw: Any,
    ) -> tuple[list[str] | None, str | None]:
        if raw is None:
            return [], None
        if not isinstance(raw, list):
            return None, "spawn_subagent args.referenced_skills must be an array of skill names."
        result: list[str] = []
        for entry in raw:
            if not isinstance(entry, str) or not entry.strip():
                return None, (
                    "spawn_subagent args.referenced_skills must contain only skill names."
                )
            name = entry.strip()
            if name not in result:
                result.append(name)
        return result, None

    def _clamp_subagent_int(
        self,
        raw: Any,
        *,
        cap: int,
        field: str,
        floor: int = 1,
    ) -> tuple[int | None, str | None]:
        if raw is None:
            return cap, None
        if isinstance(raw, bool) or not isinstance(raw, int):
            return None, f"spawn_subagent args.{field} must be a positive integer when provided."
        if raw <= 0:
            return None, f"spawn_subagent args.{field} must be a positive integer when provided."
        # Raise tiny overrides to the floor so a child can act and report, but
        # never above the configured cap.
        effective_floor = min(floor, cap)
        return max(min(raw, cap), effective_floor), None

    def _emit_subagent_observation(
        self,
        *,
        args: dict[str, Any],
        envelope: dict[str, Any],
        plan: Any,
    ) -> dict[str, Any]:
        shaped = self._shape_subagent_envelope(envelope)
        wrapped = wrap_external_data(shaped)
        result = ToolResult(
            exit_code=0 if bool(envelope.get("success")) else 1,
            stdout=wrapped,
            stderr="",
        )
        action_event = {
            "type": "action",
            "tool": _SPAWN_SUBAGENT_TOOL_NAME,
            "args": dict(args),
            "result": asdict(result),
        }
        self._send(action_event)
        return {"done": False, "plan": plan, "observation": action_event}

    def _shape_subagent_envelope(self, envelope: Any) -> dict[str, Any]:
        """Reduce a child result envelope to the bounded view the parent observes."""
        if not isinstance(envelope, dict):
            return {
                "success": False,
                "status": "child_failed",
                "reason": "subagent returned an invalid result.",
            }
        limit = _read_pos_int_field(self._subagents_settings, "max_result_chars", 20000)
        shaped: dict[str, Any] = {
            "success": bool(envelope.get("success")),
            "status": str(envelope.get("status", "child_failed")),
        }
        if envelope.get("child_id"):
            shaped["child_id"] = str(envelope.get("child_id"))
        if envelope.get("duration_seconds") is not None:
            shaped["duration_seconds"] = envelope.get("duration_seconds")
        for key in ("reason", "reply", "state_summary"):
            if key in envelope and envelope.get(key) is not None:
                shaped[key] = _truncate_to(str(envelope.get(key)), limit)
        files = envelope.get("files")
        if isinstance(files, list):
            shaped["files"] = [
                {
                    "path": str(item.get("path", "")),
                    "size_bytes": int(item.get("size_bytes", 0) or 0),
                }
                for item in files
                if isinstance(item, dict)
            ]
        events = envelope.get("events_summary")
        if isinstance(events, list):
            shaped["events_summary"] = events[:_SUBAGENT_EVENTS_SUMMARY_MAX]
        return shaped

    def _emit_control_action_error(
        self,
        *,
        tool: str,
        args: dict[str, Any],
        message: str,
    ) -> dict[str, Any]:
        action_event = {
            "type": "action",
            "tool": tool,
            "args": dict(args),
            "result": asdict(ToolResult(exit_code=1, stdout="", stderr=message)),
        }
        self._send(action_event)
        return action_event

    def _wait_for_user_reply(self) -> dict[str, Any]:
        while True:
            event = self._transport.receive()
            if event is None:
                continue
            event_type = event.get("type")
            if event_type == "stop":
                raise AgentError("Received stop while waiting for user reply.")
            if event_type == "user_reply":
                return event

    def _send(self, event: dict[str, Any]) -> None:
        self._transport.send(event)

    def _build_done_event(
        self,
        *,
        goal: str,
        plan: Any,
        history: list[dict[str, Any]],
        success: bool,
        reply: str,
    ) -> dict[str, Any]:
        files, output_error = self._collect_output_files()
        final_success = success
        final_reply = reply
        if output_error is not None:
            final_success = False
            final_reply = f"{reply}\n\nOutput export error: {output_error}"
        return {
            "type": "done",
            "success": final_success,
            "reply": final_reply,
            "state": {
                "goal": goal,
                "plan": plan,
                # This task's own entries: a follow-up's carried ones are already
                # in the summary (see `_fold_carried_history`), and handing them
                # on again would have the next task fold them a second time.
                "history": history[self._task_history_start :],
                "summary": self._history_summary or "",
            },
            "files": files,
        }

    def _collect_output_files(self) -> tuple[list[dict[str, Any]], str | None]:
        if not self._output_dir.exists():
            return [], None

        files: list[dict[str, Any]] = []
        root = self._output_dir.resolve()
        limit_bytes = self._max_output_total_bytes
        total_bytes = 0
        for file_path in sorted(self._output_dir.rglob("*")):
            if not file_path.is_file() or file_path.is_symlink():
                continue
            resolved_path = file_path.resolve()
            if root not in resolved_path.parents:
                return [], f"Invalid output file path: {file_path}"
            rel_path = resolved_path.relative_to(root).as_posix()
            if rel_path == SPILL_DIR_NAME or rel_path.startswith(f"{SPILL_DIR_NAME}/"):
                # Spilled tool output is scratch for the model inside the sandbox,
                # not a deliverable: a multi-megabyte log must never ride out on
                # `done.files` (and would blow the export budget if it did).
                continue
            size_bytes = resolved_path.stat().st_size
            if size_bytes > limit_bytes:
                return (
                    [],
                    f"Output file '{rel_path}' exceeds output limit of {limit_bytes} bytes.",
                )
            if total_bytes + size_bytes > limit_bytes:
                return [], f"Total output size exceeds output limit of {limit_bytes} bytes."
            content = resolved_path.read_bytes()
            total_bytes += len(content)
            files.append(
                {
                    "path": rel_path,
                    "content_b64": base64.b64encode(content).decode("ascii"),
                    "size_bytes": len(content),
                }
            )
        return files, None

    def _require_llm(self) -> LLMRuntime:
        if self._llm is None:
            raise AgentError("LLM client is not configured.")
        return self._llm

    def _require_llm_config(self) -> dict[str, Any]:
        llm_config = self._agent_config.get("llm") if isinstance(self._agent_config, dict) else None
        if not isinstance(llm_config, dict):
            raise AgentError("Agent config is missing required llm mapping.")
        return dict(llm_config)

    def now_block(self) -> dict[str, str]:
        """Current date/time for the prompts, in the configured zone."""
        return build_now_block(self._timezone)

    def build_planning_prompt(
        self,
        *,
        goal: str,
        feedback: str | None = None,
    ) -> list[dict[str, str]]:
        """Build planning-phase messages."""
        prompt_lines = [
            f"Goal:\n{goal}",
            "",
            f"Now: {json.dumps(self.now_block(), ensure_ascii=True)}",
            "",
            "Available tools:",
            json.dumps(self._tools.list_enabled(), ensure_ascii=True, indent=2),
            "",
            "Available skills:",
            json.dumps(self._skills.index(), ensure_ascii=True, indent=2),
            # Coded discovery result, so a skill that is absent from the index
            # because its SKILL.md is broken can be told apart from one that was
            # never installed -- and reported to the user.
            f"Skills status: {self._skills.summary_line()}",
            "",
            "Return JSON with keys: goal (string), steps (array of strings), "
            "referenced_skills (array of skill names, may be empty).",
            f"List at most {self._skills_max_activated} skills in referenced_skills "
            "(skills.max_activated).",
        ]
        if feedback:
            prompt_lines.extend(["", f"User feedback for re-plan:\n{feedback}"])
        return [
            {"role": "system", "content": PLANNING_SYSTEM_PROMPT},
            {"role": "user", "content": "\n".join(prompt_lines)},
        ]

    def build_execution_prompt(
        self,
        *,
        goal: str,
        plan: Any,
        history: list[dict[str, Any]],
        activated_skills: dict[str, dict[str, Any]],
    ) -> list[dict[str, str]]:
        """Build execution-phase messages, trimming history to the token budget.

        Over budget, the oldest raw entries are dropped first, then the summary.
        The newest entry, the observation the next decision depends on, is never
        dropped: if the prompt is still over budget with only that entry left,
        it is sent anyway, and a provider that rejects it raises
        ``LLMContextOverflowError``, which the overflow recovery handles.
        """
        recent_history = self._recent_history(history, goal=goal)
        summary = self._history_summary or ""
        # Entries the summary stands for: everything before the raw tail.
        summarized_entries = len(history) - len(recent_history)
        available_entries = len(recent_history)
        summary_dropped = False
        # One reading per turn: the budget-trimming loop below rebuilds the
        # payload, and `now` must not drift between those attempts.
        now = self.now_block()
        first_token_count: int | None = None

        while True:
            dropped_entries = available_entries - len(recent_history)
            elided_entries = dropped_entries + (summarized_entries if summary_dropped else 0)
            user_payload = {
                "goal": goal,
                "now": now,
                "plan": plan,
                # Names only. The full definitions go with every provider call,
                # as native `tools` or as the prompt-mode system message (see
                # `_execution_decision`); a copy here was billed twice and spent
                # token_budget that history needs.
                "enabled_tools": self._tools.list_enabled(),
                "activated_skills": activated_skills,
                "history_summary": summary,
                # Present only after trimming: how many earlier history entries
                # the model sees neither raw nor through history_summary, so a
                # gap reads as a gap and not as the start of the task.
                **({"elided_history_entries": elided_entries} if elided_entries else {}),
                "recent_history": recent_history,
                "output_instruction": f"Place any files for the user in {self._output_dir}/.",
            }
            messages = [
                {
                    "role": "system",
                    "content": (
                        f"{EXECUTION_SYSTEM_PROMPT}\nConfigured integrations: "
                        f"{', '.join(self._integrations) if self._integrations else 'none'}"
                    ),
                },
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=True)},
            ]
            try:
                token_count = self._require_llm().count_tokens(messages)
            except LLMRuntimeError:
                token_count = _estimate_message_tokens(messages)
            if first_token_count is None:
                first_token_count = token_count
            if token_count <= self._token_budget:
                break
            if len(recent_history) > 1:
                recent_history = recent_history[1:]
                continue
            if summary:
                summary = ""
                summary_dropped = True
                continue
            break

        if dropped_entries or summary_dropped or token_count > self._token_budget:
            LOGGER.warning(
                "execution prompt over token_budget %d (%d tokens): dropped %d of %d "
                "history entries%s; sending %d tokens%s",
                self._token_budget,
                first_token_count,
                dropped_entries,
                available_entries,
                " and the history summary" if summary_dropped else "",
                token_count,
                ", still over budget" if token_count > self._token_budget else "",
            )
        return messages

    def _recent_history(self, history: list[dict[str, Any]], *, goal: str) -> list[dict[str, Any]]:
        """Return the raw tail of history, folding anything older into the summary.

        Two cutoffs compete for where the tail starts: the rolling
        ``summary_threshold`` cutoff, and ``_history_summarized_count``, which a
        forced compaction (overflow recovery) can push further forward. The later
        of the two wins, so an event already represented in the summary is never
        also handed back raw -- including when the history is shorter than
        ``summary_threshold``, which is exactly the state a forced compaction
        leaves behind. Only the events between the two cutoffs are ever sent to be
        summarized, so a forced compaction is not repeated by the retry that
        follows it.
        """
        threshold_cutoff = max(0, len(history) - self._summary_threshold)
        if threshold_cutoff > self._history_summarized_count:
            self._summarize_history(
                history[self._history_summarized_count : threshold_cutoff], goal=goal
            )
            self._history_summarized_count = threshold_cutoff
        return history[max(threshold_cutoff, self._history_summarized_count) :]

    def _summarize_history(
        self,
        chunk: list[dict[str, Any]],
        *,
        goal: str,
        earlier_goal: str | None = None,
    ) -> None:
        """Fold ``chunk`` into the summary.

        ``goal`` is the current task's, so the summary's Goal section names it
        and not an earlier task's. ``earlier_goal`` marks ``chunk`` as earlier
        tasks' steps; only a follow-up's fold of its carried history sets it.
        """
        llm = self._require_llm()
        system_prompt = SUMMARY_SYSTEM_PROMPT
        summary_input: dict[str, Any] = {}
        if self._history_summary:
            system_prompt = SUMMARY_UPDATE_SYSTEM_PROMPT
            summary_input["previous_summary"] = self._history_summary
        summary_input["current_goal"] = goal
        if earlier_goal is not None:
            summary_input["earlier_goal"] = earlier_goal
        summary_input["new_events"] = chunk
        response = llm.complete(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(summary_input, ensure_ascii=True)},
            ]
        )
        text = response.text.strip()
        if text:
            self._history_summary = text


def _parse_json_if_possible(text: str) -> Any:
    value = _first_json_object_or_array(text)
    return value if value is not None else text


def _first_json_object_or_array(text: str) -> dict[str, Any] | list[Any] | None:
    decoder = json.JSONDecoder()
    for idx, char in enumerate(text):
        if char not in "{[":
            continue
        try:
            parsed, _ = decoder.raw_decode(text[idx:])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict | list):
            return parsed
    return None


def _build_execution_action_surface(
    capability_tool_schemas: list[dict[str, Any]],
    *,
    control_schemas: list[dict[str, Any]] | None = None,
    extra_schemas: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    controls = _CONTROL_TOOL_SCHEMAS if control_schemas is None else control_schemas
    surface: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for schema in [*capability_tool_schemas, *controls, *(extra_schemas or [])]:
        name_raw = schema.get("name")
        params = schema.get("parameters")
        if not isinstance(name_raw, str) or not name_raw.strip():
            raise AgentError("Execution action schema entry is missing a non-empty name.")
        name = name_raw.strip()
        if not _PROVIDER_SAFE_TOOL_NAME_RE.fullmatch(name):
            raise AgentError(f"Execution action schema name '{name}' is not provider-safe.")
        if name in seen_names:
            raise AgentError(f"Duplicate execution action schema name: {name}")
        if not isinstance(params, dict):
            raise AgentError(f"Execution action schema '{name}' is missing object parameters.")
        description = schema.get("description")
        if not isinstance(description, str) or not description.strip():
            description = f"Run {name}."
        surface.append(
            {
                "name": name,
                "description": description,
                "parameters": params,
            }
        )
        seen_names.add(name)
    return surface


def _read_skills_max_file_chars(agent_config: dict[str, Any] | None) -> int:
    if not isinstance(agent_config, dict):
        return 20000
    skills_cfg = agent_config.get("skills")
    if not isinstance(skills_cfg, dict):
        return 20000
    raw = skills_cfg.get("max_file_chars", 20000)
    if isinstance(raw, bool):
        return 20000
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 20000
    if value <= 0:
        return 20000
    return value


def _read_skills_max_activated(agent_config: dict[str, Any] | None) -> int:
    """Read ``skills.max_activated``, falling back to the default.

    Fails soft like every other guest-side config read: a missing, non-numeric,
    or non-positive value keeps the default rather than refusing to start.
    """
    if not isinstance(agent_config, dict):
        return DEFAULT_MAX_ACTIVATED_SKILLS
    skills_cfg = agent_config.get("skills")
    if not isinstance(skills_cfg, dict):
        return DEFAULT_MAX_ACTIVATED_SKILLS
    raw = skills_cfg.get("max_activated", DEFAULT_MAX_ACTIVATED_SKILLS)
    if isinstance(raw, bool):
        return DEFAULT_MAX_ACTIVATED_SKILLS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_ACTIVATED_SKILLS
    if value <= 0:
        return DEFAULT_MAX_ACTIVATED_SKILLS
    return value


def _read_skills_directory(agent_config: dict[str, Any]) -> str | None:
    skills_cfg = agent_config.get("skills")
    if not isinstance(skills_cfg, dict):
        return None
    raw = skills_cfg.get("directory")
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value:
        return None
    return value


def _read_loop_max_iterations(agent_config: dict[str, Any], *, fallback: int) -> int:
    loop_cfg = agent_config.get("loop")
    if isinstance(loop_cfg, dict):
        raw = loop_cfg.get("max_iterations")
    else:
        raw = agent_config.get("max_iterations")
    if isinstance(raw, bool):
        return fallback
    if raw is None:
        return fallback
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return fallback
    if value <= 0:
        return fallback
    return value


def _read_context_int(agent_config: dict[str, Any], key: str, *, fallback: int) -> int:
    context_cfg = agent_config.get("context")
    if not isinstance(context_cfg, dict):
        return fallback
    raw = context_cfg.get(key)
    if isinstance(raw, bool):
        return fallback
    if raw is None:
        return fallback
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return fallback
    if value <= 0:
        return fallback
    return value


def _read_runtime_timezone(agent_config: dict[str, Any] | None) -> str:
    """Read the zone name the host published, defaulting to ``UTC``.

    Everything here fails soft. The host validates the name before it crosses,
    but a guest that crashed on a missing or unloadable ``runtime`` key would
    turn a cosmetic prompt field into a boot failure, and version skew (a host
    predating the key) would break every guest.
    """
    if not isinstance(agent_config, dict):
        return DEFAULT_TIMEZONE
    runtime_cfg = agent_config.get("runtime")
    if not isinstance(runtime_cfg, dict):
        return DEFAULT_TIMEZONE
    raw = runtime_cfg.get("timezone")
    if not isinstance(raw, str) or not raw.strip():
        return DEFAULT_TIMEZONE
    return raw.strip()


def _resolve_timezone(name: str) -> tuple[str, tzinfo]:
    """Resolve a zone name to a tzinfo, falling back to UTC on any failure."""
    try:
        return name, zoneinfo.ZoneInfo(name)
    except (ValueError, KeyError, OSError):
        # ZoneInfoNotFoundError subclasses KeyError; a malformed key raises
        # ValueError; a rootfs with no tz database raises OSError.
        return DEFAULT_TIMEZONE, UTC


def _now_in_zone(zone: tzinfo) -> datetime:
    """Current wall-clock time in ``zone``.

    Module-level and trivial on purpose: it is the single time source behind the
    prompt `now` block, so tests monkeypatch this one name to freeze the clock.
    """
    return datetime.now(zone)


def build_now_block(timezone_name: str) -> dict[str, str]:
    """Build the `now` block embedded in planning and execution prompts."""
    resolved_name, zone = _resolve_timezone(timezone_name)
    moment = _now_in_zone(zone)
    return {
        "iso": moment.isoformat(timespec="seconds"),
        "timezone": resolved_name,
        "weekday": _WEEKDAY_NAMES[moment.weekday()],
    }


def _read_subagents_settings(agent_config: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(agent_config, dict):
        return {}
    settings = agent_config.get("subagents")
    return dict(settings) if isinstance(settings, dict) else {}


def _read_subagents_enabled(agent_config: dict[str, Any] | None) -> bool:
    if not isinstance(agent_config, dict):
        return False
    tools_cfg = agent_config.get("tools")
    spawn_toggle = (
        bool(tools_cfg.get("spawn_subagent", False)) if isinstance(tools_cfg, dict) else False
    )
    subagents_cfg = agent_config.get("subagents")
    if isinstance(subagents_cfg, dict):
        enabled = bool(subagents_cfg.get("enabled", False))
    else:
        enabled = False
    return spawn_toggle and enabled


def _read_pos_int_field(mapping: dict[str, Any], key: str, fallback: int) -> int:
    if not isinstance(mapping, dict):
        return fallback
    raw = mapping.get(key, fallback)
    if isinstance(raw, bool):
        return fallback
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return fallback
    return value if value > 0 else fallback


def _truncate_to(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    return f"{text[:limit]}\n...[truncated {len(text) - limit} chars]..."


def _read_host_service_llm_timeout(agent_config: dict[str, Any]) -> float:
    host_services = agent_config.get("host_services")
    if not isinstance(host_services, dict):
        return 120.0
    raw_timeout = host_services.get("llm_timeout_seconds", 120)
    if isinstance(raw_timeout, bool):
        return 120.0
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError):
        return 120.0
    if timeout <= 0:
        return 120.0
    return timeout


def _read_host_service_max_frame_bytes(agent_config: dict[str, Any]) -> int:
    """Read the transport frame cap the host published for this guest.

    Mirrors ``sandbox.fire._max_frame_bytes`` so both readers bound their
    buffers identically. A host that predates the key simply omits it, so the
    module default keeps version skew working.
    """
    host_services = agent_config.get("host_services")
    if not isinstance(host_services, dict):
        return DEFAULT_MAX_FRAME_BYTES
    raw_value = host_services.get("max_frame_bytes", DEFAULT_MAX_FRAME_BYTES)
    if isinstance(raw_value, bool) or not isinstance(raw_value, int) or raw_value <= 0:
        return DEFAULT_MAX_FRAME_BYTES
    return raw_value


def _format_self_rss() -> str:
    """Best-effort resident-set size of this process, for OOM diagnostics."""
    try:
        with open("/proc/self/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        return "n/a"
    return "n/a"


def _estimate_message_tokens(messages: list[dict[str, Any]]) -> int:
    serialized = json.dumps(messages, ensure_ascii=True, default=str)
    return max(1, len(serialized) // 4)


def _load_agent_config_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise AgentError(f"Agent config file was not found: {path}")
    raw = path.read_text(encoding="utf-8")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise AgentError(f"Agent config in {path} must be a JSON object.")
    if "llm" in parsed:
        llm = parsed.get("llm")
        if not isinstance(llm, dict):
            raise AgentError(f"Agent config in {path} must contain llm as an object.")
        return parsed
    if _looks_like_llm_config(parsed):
        return {"llm": parsed}
    if "host_services" in parsed:
        host_services = parsed.get("host_services")
        if not isinstance(host_services, dict):
            raise AgentError(f"Agent config in {path} must contain host_services as an object.")
        return parsed
    raise AgentError(f"Agent config in {path} must contain an llm object or host_services object.")


def _looks_like_llm_config(payload: dict[str, Any]) -> bool:
    required = {"model", "api_key"}
    return required.issubset(payload.keys())


def _build_default_llm_runtime(llm_config: dict[str, Any]) -> LLMRuntime:
    from agent.llm import LLMClient

    return LLMClient.from_config(llm_config)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m agent.agent")
    parser.add_argument("--vsock-port", type=int, default=None, help="Guest vsock listen port.")
    parser.add_argument("--skills-dir", type=str, default="/opt/strangeclaw/skills")
    parser.add_argument("--max-iterations", type=int, default=50)
    parser.add_argument("--token-budget", type=int, default=DEFAULT_TOKEN_BUDGET)
    parser.add_argument("--summary-threshold", type=int, default=10)
    parser.add_argument("--output-dir", type=str, default="/output")
    parser.add_argument("--agent-config-path", type=str, default="/run/strangeclaw/config.json")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for guest execution."""
    # Guest-only observability: stream INFO logs to stderr (-> serial console,
    # captured host-side) and dump a native traceback on fatal C-level signals
    # (segfault, SIGABRT). This is the host's only window into a guest that dies
    # without a Python-level exception.
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="[agent] %(levelname)s %(name)s: %(message)s",
    )
    faulthandler.enable()

    args = _parse_args(argv)
    if args.vsock_port is None:
        raise ValueError("Missing required --vsock-port for guest execution.")
    config_path = args.agent_config_path

    agent_config = _load_agent_config_file(Path(config_path))
    _validate_guest_proxy_config(agent_config, Path(config_path))
    transport = VsockTransport(
        guest_port=int(args.vsock_port),
        max_frame_bytes=_read_host_service_max_frame_bytes(agent_config),
    )
    try:
        broker = BrokerClient(
            mode="fire",
            send_fn=transport.send,
            receive_fn=transport.receive,
            service_timeouts={
                "_default": 60.0,
                "broker": 60.0,
                "llm": _read_host_service_llm_timeout(agent_config),
            },
        )
        llm_runtime = LLMProxyRuntime(broker)
        agent = Agent(
            transport=transport,
            skills_dir=str(args.skills_dir),
            max_iterations=int(args.max_iterations),
            output_dir=str(args.output_dir),
            agent_config=agent_config,
            agent_config_path=str(config_path),
            token_budget=int(args.token_budget),
            summary_threshold=int(args.summary_threshold),
            llm_runtime=llm_runtime,
            broker=broker,
        )
        try:
            agent.run_forever()
        except BaseException:
            # The guest serial console is the host's only window into a guest
            # crash. Emit a clearly-marked, flushed traceback before the process
            # dies and the vsock closes, so the host surfaces where it failed
            # instead of an opaque "connection closed unexpectedly".
            sys.stderr.write("=== STRANGECLAW GUEST FATAL ===\n")
            traceback.print_exc()
            sys.stderr.flush()
            raise
    finally:
        transport.close()


def _validate_guest_proxy_config(agent_config: dict[str, Any], path: Path) -> None:
    """Reject legacy direct-LLM guest configs for the Fire proxy entrypoint."""
    if "llm" in agent_config:
        raise AgentError(
            f"Guest proxy config in {path} must not contain an llm block. "
            "LLM provider configuration is host-only and served through the llm host service."
        )
    host_services = agent_config.get("host_services")
    if not isinstance(host_services, dict):
        raise AgentError(f"Guest proxy config in {path} must contain host_services.")


if __name__ == "__main__":
    main()
