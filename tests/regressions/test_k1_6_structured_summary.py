"""Regression tests for the structured summary schema and resume contract (K1.6).

Before this change ``SUMMARY_SYSTEM_PROMPT`` was a single sentence ("Summarize
agent execution history into concise bullet-style text ...") applied
unconditionally, whether or not a previous summary already existed. Every
summarization call re-read the whole history through that one lossy lens, and
the result -- the same string that persists as ``done.state.summary`` and is
what a resumed task, or a human, reads to learn what happened -- carried no
guarantee that anything specific (a file path, a blocked question, a next
step) would survive from one summarization to the next.

This change turns the summary into a sectioned Markdown checkpoint document
with a fixed schema, and gives the runtime two prompts instead of one: an
initial prompt that produces the document from scratch, and an update prompt
that is used once a previous summary exists and is instructed to preserve,
add, and update against it rather than re-derive it. The schema is also the
resume contract: it round-trips through ``done.state.summary`` into a
follow-up task's ``state.summary`` and back into ``self._history_summary``.

The rules pinned here: the first summarization request in a task uses
``SUMMARY_SYSTEM_PROMPT`` with no ``previous_summary`` key; a second
summarization request in the same task uses ``SUMMARY_UPDATE_SYSTEM_PROMPT``
and carries the prior summary text verbatim; a structured summary emitted by
one run is restored verbatim by a resumed run and reaches the next execution
prompt under ``history_summary``; and ``summary_has_schema`` accepts a full
document, rejects one missing a heading or with headings out of order, and a
legacy (pre-schema) one-line summary still resumes without error.
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any

import pytest

from agent.agent import (
    SUMMARY_SYSTEM_PROMPT,
    SUMMARY_UPDATE_SYSTEM_PROMPT,
    Agent,
    summary_has_schema,
)
from agent.llm_types import LLMResponse, ToolCall
from agent.transport import InProcessTransport
from tests.conftest import AgentFactory
from tests.fakes import ScriptedLLM

# A full checkpoint document, used both to exercise the round trip and as the
# positive case for `summary_has_schema`. No trailing newline, since
# `_summarize_history` strips the model's response text before storing it.
STRUCTURED_SUMMARY = (
    "## Goal\n"
    "- Ship backlog task K1.6.\n"
    "## Constraints & Preferences\n"
    "- (none)\n"
    "## Progress\n"
    "### Done\n"
    "- Wrote SUMMARY_SYSTEM_PROMPT and SUMMARY_UPDATE_SYSTEM_PROMPT.\n"
    "### In Progress\n"
    "- (none)\n"
    "### Blocked\n"
    "- (none)\n"
    "## Key Decisions\n"
    "- (none)\n"
    "## Next Steps\n"
    "- Run the test suite.\n"
    "## Critical Context\n"
    "- (none)"
)


def _plan() -> dict[str, Any]:
    return {"goal": "exercise the summary schema", "steps": ["act"], "referenced_skills": []}


def _plan_response() -> LLMResponse:
    return LLMResponse(text=json.dumps(_plan()), action=None)


def _shell(word: str) -> LLMResponse:
    return LLMResponse(text="", action=ToolCall(tool="shell", args={"command": f"printf {word}"}))


def _summary_response(text: str) -> LLMResponse:
    return LLMResponse(text=text, action=None)


def _done(reply: str) -> LLMResponse:
    return LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": reply}))


def _task_event(state: dict[str, Any] | None = None) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "task",
        "text": "exercise the summary schema",
        "session_id": "sess-k1-6",
        "approval_mode": "auto",
    }
    if state is not None:
        event["state"] = state
    return event


def _run_to_done(
    agent: Agent,
    host_transport: InProcessTransport,
    task_event: dict[str, Any],
) -> list[dict[str, Any]]:
    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(task_event)

    events: list[dict[str, Any]] = []
    try:
        while True:
            event = host_transport.receive(timeout_seconds=5.0)
            assert event is not None, "Timed out waiting for an agent event."
            events.append(event)
            if event["type"] == "done":
                return events
    finally:
        worker.join(timeout=5.0)
        assert not worker.is_alive()


def _summarization_call_indices(calls: list[dict[str, Any]]) -> list[int]:
    prompts = (SUMMARY_SYSTEM_PROMPT, SUMMARY_UPDATE_SYSTEM_PROMPT)
    return [
        index
        for index, call in enumerate(calls)
        if call["messages"] and call["messages"][0].get("content") in prompts
    ]


def test_first_summarization_is_initial_second_is_update_with_prior_summary(
    make_agent: AgentFactory,
) -> None:
    """With ``summary_threshold=2``, four raw turns force two summarizations.

    The first has no prior summary to build on and must use the initial
    prompt with no ``previous_summary`` key. The second has the first
    summarization's own output to build on and must use the update prompt,
    carrying that exact text.
    """
    summary_one = "## Goal\n- first pass summary"
    summary_two = "## Goal\n- second pass summary"
    scripted = ScriptedLLM(
        [
            _plan_response(),
            _shell("one"),
            _shell("two"),
            _shell("three"),
            _summary_response(summary_one),
            _shell("four"),
            _summary_response(summary_two),
            _done("finished"),
        ]
    )

    agent, host_transport = make_agent(llm=scripted, summary_threshold=2, max_iterations=10)
    events = _run_to_done(agent, host_transport, _task_event())

    assert events[-1]["reply"] == "finished"

    summary_indices = _summarization_call_indices(scripted.calls)
    assert len(summary_indices) == 2
    first_index, second_index = summary_indices

    first_call = scripted.calls[first_index]
    assert first_call["messages"][0]["content"] == SUMMARY_SYSTEM_PROMPT
    first_payload = json.loads(first_call["messages"][1]["content"])
    assert "previous_summary" not in first_payload
    assert "new_events" in first_payload

    second_call = scripted.calls[second_index]
    assert second_call["messages"][0]["content"] == SUMMARY_UPDATE_SYSTEM_PROMPT
    second_payload = json.loads(second_call["messages"][1]["content"])
    assert second_payload["previous_summary"] == summary_one

    # The final summary (the update's output) is what the task persists.
    assert events[-1]["state"]["summary"] == summary_two


def test_structured_summary_round_trips_through_resume_to_next_execution_prompt(
    make_agent: AgentFactory,
) -> None:
    """A schema-shaped summary survives ``done`` -> resumed ``task`` -> prompt.

    The first run's ``done.state.summary`` must equal the scripted checkpoint
    document verbatim. Feeding that state back as a new task's ``state``
    restores it into ``self._history_summary``, and the very next execution
    prompt built for the resumed task must carry it, verbatim, under
    ``history_summary``.
    """
    assert summary_has_schema(STRUCTURED_SUMMARY)

    first_run_llm = ScriptedLLM(
        [
            _plan_response(),
            _shell("one"),
            _shell("two"),
            _summary_response(STRUCTURED_SUMMARY),
            _done("first run done"),
        ]
    )
    agent, host_transport = make_agent(llm=first_run_llm, summary_threshold=1, max_iterations=10)
    first_events = _run_to_done(agent, host_transport, _task_event())

    done_event = first_events[-1]
    assert done_event["state"]["summary"] == STRUCTURED_SUMMARY

    resumed_llm = ScriptedLLM([_done("resumed done")])
    resumed_agent, resumed_transport = make_agent(
        llm=resumed_llm, summary_threshold=10, max_iterations=5
    )
    resumed_state = dict(done_event["state"])
    resumed_state["history"] = []
    resumed_events = _run_to_done(resumed_agent, resumed_transport, _task_event(resumed_state))

    assert resumed_events[-1]["reply"] == "resumed done"
    assert not _summarization_call_indices(resumed_llm.calls)

    first_execution_payload = json.loads(resumed_llm.calls[0]["messages"][1]["content"])
    assert first_execution_payload["history_summary"] == STRUCTURED_SUMMARY


def test_legacy_one_line_summary_resumes_without_error(
    make_agent: AgentFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A pre-schema, one-line summary is accepted, not rejected.

    It is logged at INFO as legacy (older sessions predate the schema) and
    still reaches the next execution prompt under ``history_summary``.
    """
    legacy_summary = "Ran two shell commands and made progress on the task."
    assert not summary_has_schema(legacy_summary)

    llm = ScriptedLLM([_done("legacy resume done")])
    agent, host_transport = make_agent(llm=llm, summary_threshold=10, max_iterations=5)
    state = {"goal": "g", "plan": _plan(), "history": [], "summary": legacy_summary}

    with caplog.at_level(logging.INFO, logger="agent.agent"):
        events = _run_to_done(agent, host_transport, _task_event(state))

    assert events[-1]["reply"] == "legacy resume done"
    assert any("legacy" in record.message.lower() for record in caplog.records)

    payload = json.loads(llm.calls[0]["messages"][1]["content"])
    assert payload["history_summary"] == legacy_summary


def test_summary_has_schema_true_for_a_full_document() -> None:
    assert summary_has_schema(STRUCTURED_SUMMARY)


def test_summary_has_schema_false_when_a_heading_is_missing() -> None:
    missing_heading = STRUCTURED_SUMMARY.replace("## Key Decisions\n- (none)\n", "")
    assert not summary_has_schema(missing_heading)


def test_summary_has_schema_false_when_headings_are_out_of_order() -> None:
    out_of_order = (
        STRUCTURED_SUMMARY.replace("## Next Steps", "## __SWAP__")
        .replace("## Goal", "## Next Steps")
        .replace("## __SWAP__", "## Goal")
    )
    assert not summary_has_schema(out_of_order)
