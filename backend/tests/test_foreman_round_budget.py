"""Full-request bounds apply to every round, including the tool-free cap round."""

import copy
import json

import pytest
from foreman.checkpoints import CheckpointError, ContextBudgetError
from foreman.message_utils import estimate_tokens
from foreman.run import ForemanRun, RunConfig
from test_foreman_run import (
    FakeHistory,
    FakeLLM,
    RecordingJournal,
    ScriptedToolExecutor,
    _text_block,
    _tool_use_block,
)


class ReloadingHistory(FakeHistory):
    def __init__(self, messages, journal, *, fail=False):
        super().__init__(messages)
        self.journal = journal
        self.fail = fail
        self.loads = []

    async def load_for_llm(self, *args, token_budget=None):
        self.loads.append(token_budget)
        if len(self.loads) == 1:
            return copy.deepcopy(self._messages)
        if self.fail:
            raise ContextBudgetError("Oversized intact exchange")
        # Model a published checkpoint plus the just-persisted, intact batch.
        assistant = next(c[1] for c in self.journal.calls if c[0] == "assistant_turn")
        results = next(c[1] for c in self.journal.calls if c[0] == "tool_response_turn")
        return [
            {"role": "user", "content": "Derived conversation memory: keep access private"},
            copy.deepcopy(self._messages[-1]),
            {"role": "assistant", "content": [b.model_dump() for b in assistant]},
            {"role": "user", "content": copy.deepcopy(results)},
        ]


def make_run(history, llm, journal, tools=None, **kwargs):
    return ForemanRun(
        RunConfig(
            guild_id="g1",
            user_id="u-1",
            task_id=None,
            trigger=None,
            max_rounds=kwargs.pop("max_rounds", 3),
            conversation_id=42,
            **kwargs,
        ),
        llm=llm,
        tools=tools,
        journal=journal,
        history=history,
    )


@pytest.mark.parametrize("max_rounds", [1, 3])
async def test_later_growth_reloads_memory_before_normal_and_forced_round(monkeypatch, max_rounds):
    monkeypatch.setattr("foreman.run.FOREMAN_CONTEXT_TOKEN_BUDGET", 14000)
    monkeypatch.setattr("foreman.run.FOREMAN_TOOLS", [])
    journal = RecordingJournal()
    history = ReloadingHistory(
        [
            {"role": "user", "content": "older decision " * 1000},
            {"role": "user", "content": "latest state: worker offline; inspect only"},
        ],
        journal,
    )
    llm = FakeLLM(
        [
            [_tool_use_block("get_task_status", "tu-1", {})],
            [_text_block("done")],
        ]
    )
    tools = ScriptedToolExecutor(
        {"tu-1": {"type": "tool_result", "tool_use_id": "tu-1", "content": "r" * 32000}}
    )
    run = make_run(history, llm, journal, tools, max_rounds=max_rounds)
    await run.execute(
        "continue", system_blocks=[], state_preamble="latest state", audit_system="sys"
    )
    assert len(history.loads) == 2
    assert len(llm.calls) == 2
    sent = llm.calls[-1]
    assert "keep access private" in json.dumps(sent["messages"][0])
    assert sent["messages"][1]["content"] == "latest state: worker offline; inspect only"
    assert sent["messages"][-2]["content"][0]["id"] == "tu-1"
    assert sent["messages"][-1]["content"][0]["tool_use_id"] == "tu-1"
    assert estimate_tokens(sent["messages"]) <= history.loads[-1]
    if max_rounds == 1:
        assert sent["tool_choice"] == {"type": "none"}


@pytest.mark.parametrize("max_rounds", [1, 3])
async def test_oversized_single_result_stops_without_second_model_call(monkeypatch, max_rounds):
    monkeypatch.setattr("foreman.run.FOREMAN_CONTEXT_TOKEN_BUDGET", 6000)
    monkeypatch.setattr("foreman.run.FOREMAN_TOOLS", [])
    journal = RecordingJournal()
    history = ReloadingHistory([{"role": "user", "content": "keep private"}], journal, fail=True)
    llm = FakeLLM([[_tool_use_block("get_task_status", "tu-1", {})]])
    tools = ScriptedToolExecutor(
        {"tu-1": {"type": "tool_result", "tool_use_id": "tu-1", "content": "r" * 100000}}
    )
    await make_run(history, llm, journal, tools, max_rounds=max_rounds).execute(
        "continue", system_blocks=[], state_preamble="", audit_system="sys"
    )
    assert len(llm.calls) == 1
    assert len(history.loads) == 2
    assert any(c[0] == "text" and "configured context limit" in c[1] for c in journal.calls)
    result = next(c[1][0] for c in journal.calls if c[0] == "tool_response_turn")
    assert "TRUNCATED" in result["content"]


async def test_system_tools_and_output_reserve_reduce_initial_message_budget(monkeypatch):
    monkeypatch.setattr("foreman.run.FOREMAN_CONTEXT_TOKEN_BUDGET", 10000)
    monkeypatch.setattr("foreman.run.FOREMAN_TOOLS", [{"name": "test", "description": "x" * 4000}])
    journal = RecordingJournal()
    history = ReloadingHistory([{"role": "user", "content": "x" * 16000}], journal)
    llm = FakeLLM([[_text_block("done")]])
    system = [{"type": "text", "text": "s" * 12000}]
    await make_run(history, llm, journal).execute(
        "continue", system_blocks=system, state_preamble="", audit_system="sys"
    )
    assert 0 < history.loads[0] < 3000
    assert llm.calls == []
    assert journal.calls[-1][0] == "text"
    assert "context limit" in journal.calls[-1][1]
    assert "failed validation" not in journal.calls[-1][1]


@pytest.mark.parametrize(
    "reason",
    ["Incomplete or split tool batch", "Checkpoint source changed or renderer is unsupported"],
)
async def test_invalid_history_is_not_reported_as_context_exhaustion(reason, caplog, monkeypatch):
    # Alembic's logging setup can disable this logger earlier in the full suite.
    monkeypatch.setattr("foreman.run.logger.disabled", False)

    class InvalidHistory:
        async def load_for_llm(self, *args, **kwargs):
            raise CheckpointError(reason)

    journal = RecordingJournal()
    llm = FakeLLM([])
    await make_run(InvalidHistory(), llm, journal).execute(
        "continue", system_blocks=[], state_preamble="", audit_system="sys"
    )
    assert llm.calls == []
    message = journal.calls[-1][1]
    assert "saved conversation history failed validation" in message
    assert reason in message
    assert "not a context-size limit" in message
    assert "Start a new conversation" in message
    assert "clear context" not in message
    assert "conversation=42" in caplog.text


@pytest.mark.parametrize("config", [{"guild_scope": True}, {"trigger": "periodic-check"}])
async def test_fresh_paths_do_not_load_or_compact_history(config):
    class NoHistory:
        async def load_for_llm(self, *args, **kwargs):
            raise AssertionError("Fresh runs must not replay conversation history")

    journal = RecordingJournal()
    llm = FakeLLM([[_text_block("done")]])
    cfg = RunConfig(
        guild_id="g1",
        user_id="u-1",
        task_id=None,
        trigger=config.get("trigger"),
        max_rounds=1,
        conversation_id=42,
        guild_scope=config.get("guild_scope", False),
    )
    run = ForemanRun(cfg, llm=llm, tools=None, journal=journal, history=NoHistory())
    await run.execute("current only", system_blocks=[], state_preamble="live", audit_system="sys")
    assert len(llm.calls[0]["messages"]) == 1
    assert "current only" in json.dumps(llm.calls[0]["messages"])


async def test_later_tool_growth_within_budget_does_not_reload_each_exchange(monkeypatch):
    monkeypatch.setattr("foreman.run.FOREMAN_CONTEXT_TOKEN_BUDGET", 14000)
    monkeypatch.setattr("foreman.run.FOREMAN_TOOLS", [])
    journal = RecordingJournal()
    history = ReloadingHistory(
        [
            {"role": "user", "content": "older decision " * 1000},
            {"role": "user", "content": "latest state: worker offline; inspect only"},
        ],
        journal,
    )
    llm = FakeLLM([[_tool_use_block("get_task_status", "tu-1", {})], [_text_block("done")]])
    tools = ScriptedToolExecutor(
        {"tu-1": {"type": "tool_result", "tool_use_id": "tu-1", "content": "r" * 24000}}
    )
    await make_run(history, llm, journal, tools).execute(
        "continue", system_blocks=[], state_preamble="latest state", audit_system="sys"
    )
    assert len(history.loads) == 1
    sent_tokens = estimate_tokens(llm.calls[-1]["messages"])
    assert history.loads[0] * 0.65 < sent_tokens <= history.loads[0]
    assert "older decision" in llm.calls[-1]["messages"][0]["content"]
