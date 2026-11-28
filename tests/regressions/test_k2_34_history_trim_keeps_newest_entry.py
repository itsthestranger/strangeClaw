"""Regression tests for keeping the newest history entry under the token budget (K2.34).

``build_execution_prompt`` shrank an over-budget prompt by dropping
``recent_history[0]`` until the history was empty, then dropping the summary,
then sending whatever was left. In a real Fire run the default
``context.token_budget`` of 4000 was nearly filled by the fixed part of the
prompt alone (16 tool definitions), so once a summary existed the fixed part
plus the summary was already over budget and every history entry was dropped,
the newest observation included. The model never saw its own
``agent_decision_error`` observations and repeated the same broken call; a
replay of that session kept 1 of 18 history entries. Nothing was logged, and
nothing in the prompt told the model that anything was missing.

The rules pinned here: the newest history entry, the observation the next
decision depends on, is never dropped. The oldest raw entries go first until
one remains, then the summary, and if the prompt is still over budget it is
sent anyway (the provider's own overflow handling takes it from there). Any
trimming logs a WARNING naming how many entries were dropped and whether the
summary went, and adds ``elided_history_entries`` to the payload: how many of
the task's history entries the model sees neither raw nor through the summary.
When everything fits, the payload carries no such key and nothing is logged.
The default budget is 16000.
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any

import pytest

import agent.agent as agent_module
from agent.agent import SUMMARY_SYSTEM_PROMPT, SUMMARY_UPDATE_SYSTEM_PROMPT, Agent
from agent.llm_types import LLMResponse, ToolCall
from agent.transport import InProcessTransport
from sandbox.fire import _coerce_agent_config_template, _sanitize_agent_config_for_mmds
from tests.conftest import REPO_ROOT, AgentFactory
from tests.fakes import ScriptedLLM

# The token model these tests count with: a fixed part, a flat cost per raw
# history entry, and a flat cost for a non-empty summary. The real run's shape
# is a summary that costs more than the room the fixed part leaves.
FIXED_TOKENS = 1000
ENTRY_TOKENS = 100
SUMMARY_TOKENS = 500

# Room for the fixed part and exactly one entry, and not for the summary.
TIGHT_BUDGET = FIXED_TOKENS + ENTRY_TOKENS + 50
# Room for the fixed part, the summary and exactly one entry.
SUMMARY_AND_ONE_ENTRY_BUDGET = FIXED_TOKENS + SUMMARY_TOKENS + ENTRY_TOKENS + 50
# Below the fixed part: nothing that can be dropped makes the prompt fit.
IMPOSSIBLE_BUDGET = FIXED_TOKENS // 2
GENEROUS_BUDGET = 1_000_000

SUMMARY_TEXT = "## Goal\n- the earlier turns, folded"
TRIM_WARNING = "execution prompt over token_budget"


def count_tokens(messages: list[dict[str, Any]]) -> int:
    """Count an execution prompt with the flat token model above."""
    payload = json.loads(messages[1]["content"])
    summary_cost = SUMMARY_TOKENS if payload["history_summary"] else 0
    return FIXED_TOKENS + ENTRY_TOKENS * len(payload["recent_history"]) + summary_cost


def _entry(idx: int) -> dict[str, Any]:
    return {"type": "action", "tool": "shell", "args": {"command": f"printf {idx}"}, "idx": idx}


def _prompt_agent(
    *,
    token_budget: int,
    summary_threshold: int = 50,
    responses: list[LLMResponse] | None = None,
) -> tuple[Agent, ScriptedLLM]:
    scripted = ScriptedLLM(responses or [], count_tokens_func=count_tokens)
    _host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(REPO_ROOT / "skills"),
        token_budget=token_budget,
        summary_threshold=summary_threshold,
        llm_runtime=scripted,
    )
    return agent, scripted


def _build(agent: Agent, history: list[dict[str, Any]]) -> dict[str, Any]:
    messages = agent.build_execution_prompt(
        goal="g", plan={"steps": []}, history=history, activated_skills={}
    )
    payload = json.loads(messages[1]["content"])
    assert isinstance(payload, dict)
    return payload


def _trim_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "agent.agent"
        and record.levelno == logging.WARNING
        and TRIM_WARNING in record.getMessage()
    ]


def test_newest_entry_survives_when_the_summary_is_dropped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The real run's shape: fixed part plus summary alone is over budget.

    Eight entries with ``summary_threshold=3`` fold the first five into the
    summary and leave three raw. The old loop dropped all three and then the
    summary, sending no history at all; the newest entry must survive, and the
    count must cover both the dropped raw entries and the ones the dropped
    summary stood for.
    """
    agent, scripted = _prompt_agent(
        token_budget=TIGHT_BUDGET,
        summary_threshold=3,
        responses=[LLMResponse(text=SUMMARY_TEXT, action=None)],
    )
    history = [_entry(idx) for idx in range(1, 9)]

    with caplog.at_level(logging.WARNING, logger="agent.agent"):
        payload = _build(agent, history)

    # The summarizer did run; its output is what had to be dropped.
    assert [call["messages"][0]["content"] for call in scripted.calls] == [SUMMARY_SYSTEM_PROMPT]
    assert payload["recent_history"] == [_entry(8)]
    assert payload["history_summary"] == ""
    assert payload["elided_history_entries"] == 7

    warnings = _trim_warnings(caplog)
    assert len(warnings) == 1
    assert "dropped 2 of 3 history entries and the history summary" in warnings[0]


def test_oldest_raw_entries_go_first_while_the_summary_still_fits(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Raw entries are dropped oldest first; the summary is kept if it fits."""
    agent, _scripted = _prompt_agent(token_budget=SUMMARY_AND_ONE_ENTRY_BUDGET)
    agent._history_summary = SUMMARY_TEXT
    history = [_entry(idx) for idx in range(1, 5)]

    with caplog.at_level(logging.WARNING, logger="agent.agent"):
        payload = _build(agent, history)

    assert payload["recent_history"] == [_entry(4)]
    assert payload["history_summary"] == SUMMARY_TEXT
    # The kept summary still stands for what it covered, so only the dropped
    # raw entries are missing from the model's view.
    assert payload["elided_history_entries"] == 3

    warnings = _trim_warnings(caplog)
    assert len(warnings) == 1
    assert "dropped 3 of 4 history entries" in warnings[0]
    assert "history summary" not in warnings[0]


def test_newest_entry_is_sent_even_when_nothing_makes_the_prompt_fit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Over budget with only the newest entry left: send it, and say so."""
    agent, _scripted = _prompt_agent(token_budget=IMPOSSIBLE_BUDGET)
    agent._history_summary = SUMMARY_TEXT
    history = [_entry(idx) for idx in range(1, 4)]

    with caplog.at_level(logging.WARNING, logger="agent.agent"):
        payload = _build(agent, history)

    assert payload["recent_history"] == [_entry(3)]
    assert payload["history_summary"] == ""
    assert payload["elided_history_entries"] == 2

    warnings = _trim_warnings(caplog)
    assert len(warnings) == 1
    assert "dropped 2 of 3 history entries and the history summary" in warnings[0]
    assert "still over budget" in warnings[0]


def test_nothing_is_elided_or_logged_when_everything_fits(
    caplog: pytest.LogCaptureFixture,
) -> None:
    agent, _scripted = _prompt_agent(token_budget=GENEROUS_BUDGET)
    agent._history_summary = SUMMARY_TEXT
    history = [_entry(idx) for idx in range(1, 4)]

    with caplog.at_level(logging.WARNING, logger="agent.agent"):
        caplog.clear()
        payload = _build(agent, history)

    assert payload["recent_history"] == history
    assert payload["history_summary"] == SUMMARY_TEXT
    assert "elided_history_entries" not in payload
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def _shell(word: str) -> LLMResponse:
    return LLMResponse(text="", action=ToolCall(tool="shell", args={"command": f"printf {word}"}))


def _summary(text: str) -> LLMResponse:
    return LLMResponse(text=text, action=None)


def _execution_payloads(scripted: ScriptedLLM) -> list[dict[str, Any]]:
    summary_prompts = (SUMMARY_SYSTEM_PROMPT, SUMMARY_UPDATE_SYSTEM_PROMPT)
    payloads: list[dict[str, Any]] = []
    for call in scripted.calls:
        if call["action_schema"] is None:
            continue
        if call["messages"][0]["content"] in summary_prompts:
            continue
        payloads.append(json.loads(call["messages"][1]["content"]))
    return payloads


def test_decision_error_reaches_the_next_prompt_under_a_tight_budget(
    make_agent: AgentFactory,
) -> None:
    """The model sees its own rejected decision on the very next turn.

    Three shell turns, then a reply with no tool call, under a budget that the
    fixed part plus the summary alone exceeds. The ``agent_decision_error``
    observation is the newest entry when the next prompt is built, so it must
    be in that prompt, as the only raw entry, with everything older elided.
    """
    scripted = ScriptedLLM(
        [
            LLMResponse(text=json.dumps({"steps": ["act"]}), action=None),
            _shell("one"),
            _shell("two"),
            _shell("three"),
            _summary("## Goal\n- first fold"),
            LLMResponse(text="I will now run the command.", action=None),
            _summary("## Goal\n- second fold"),
            LLMResponse(text="", action=ToolCall(tool="agent_done", args={"reply": "finished"})),
        ],
        count_tokens_func=count_tokens,
    )
    agent, host_transport = make_agent(
        llm=scripted, token_budget=TIGHT_BUDGET, summary_threshold=2, max_iterations=10
    )

    worker = threading.Thread(target=agent.run)
    worker.start()
    host_transport.send(
        {
            "type": "task",
            "text": "run three commands",
            "session_id": "sess-k2-34",
            "approval_mode": "auto",
        }
    )
    events: list[dict[str, Any]] = []
    try:
        while True:
            event = host_transport.receive(timeout_seconds=5.0)
            assert event is not None, "Timed out waiting for an agent event."
            events.append(event)
            if event["type"] == "done":
                break
    finally:
        worker.join(timeout=5.0)
        assert not worker.is_alive()

    assert events[-1]["reply"] == "finished"
    final_payload = _execution_payloads(scripted)[-1]
    newest = final_payload["recent_history"]
    assert len(newest) == 1
    assert newest[0]["tool"] == "agent_decision_error"
    assert "Decision parse error" in newest[0]["result"]["stderr"]
    # Two entries folded into the dropped summary, one raw entry dropped.
    assert final_payload["elided_history_entries"] == 3


def test_default_token_budget_is_16000() -> None:
    """Every place that fills in a missing budget uses 16000, not 4000.

    The execution prompt's fixed part was already ~3,500 tokens with no
    history, so 4000 left no room for any. ``context.token_budget`` is a
    required config key; these defaults apply where code builds a config or an
    ``Agent`` itself: the constructor, the guest CLI, and the two Fire config
    builders that cross into the guest.
    """
    _host_transport, agent_transport = InProcessTransport.pair()
    agent = Agent(
        transport=agent_transport,
        skills_dir=str(REPO_ROOT / "skills"),
        llm_runtime=ScriptedLLM([]),
    )
    assert agent._token_budget == 16000
    assert agent_module._parse_args(["--vsock-port", "5000"]).token_budget == 16000

    template = _coerce_agent_config_template(
        llm_config={"model": "fake/model", "api_key": "fake-key"}, agent_config=None
    )
    assert template["context"]["token_budget"] == 16000
    assert _sanitize_agent_config_for_mmds({})["context"]["token_budget"] == 16000
