"""Event hooks preserve idle backoff and debounce in-flight runs."""

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from foreman import runner


@pytest.mark.parametrize("active", [True, False])
async def test_reset_persists_only_recent_activity(active):
    guild = "poll-reset-test"
    runner._guild_last_action_at.pop(guild, None)
    if active:
        runner._record_guild_action(guild)
    with (
        patch.object(runner, "_guild_locks", {}),
        patch.object(runner, "_persist_poll_schedule", new_callable=AsyncMock) as persist,
        patch.object(runner, "spawn", side_effect=lambda coro, **kw: coro) as spawn,
    ):
        runner.reset_foreman_poll(guild)
        await spawn.call_args.args[0]
        persist.assert_awaited_once_with(guild, reset=active)


async def test_reset_skips_inflight():
    with (
        patch.object(runner, "_guild_locks", {("g", None): runner._GuildRunLock(busy=True)}),
        patch.object(runner, "spawn") as spawn,
    ):
        runner.reset_foreman_poll("g")
        spawn.assert_not_called()


async def test_ensure_never_resets_backoff():
    runner._record_guild_action("g")
    with (
        patch.object(runner, "_persist_poll_schedule", new_callable=AsyncMock) as persist,
        patch.object(runner, "spawn", side_effect=lambda coro, **kw: coro) as spawn,
    ):
        runner.ensure_poll_loop("g")
        await spawn.call_args.args[0]
        persist.assert_awaited_once_with("g")


async def test_run_foreman_ai_records_action_on_tool_calls():
    from foreman.ports import LLMResult
    from foreman.run import ForemanRun, RunConfig

    guild = "g-action-record"
    tool = MagicMock()
    tool.type = "tool_use"
    tool.name = "get_task_status"
    tool.id = "tu-1"
    tool.input = {}
    tool.model_dump.return_value = {
        "type": "tool_use",
        "name": "get_task_status",
        "id": "tu-1",
        "input": {},
    }

    class FakeLLM:
        calls = 0

        async def call(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return LLMResult(content=[tool], stop_reason="tool_use", api_log_id=1)
            return LLMResult(content=[], stop_reason="end_turn", api_log_id=2)

    journal = MagicMock()
    for method in (
        "system",
        "human",
        "assistant_turn",
        "tool_response_turn",
        "text",
        "tool_use",
        "tool_result",
    ):
        setattr(journal, method, AsyncMock(return_value=1))
    tools = MagicMock()
    tools.exec = AsyncMock(
        return_value=[{"type": "tool_result", "tool_use_id": "tu-1", "content": "ok"}]
    )
    history = MagicMock()
    history.load_for_llm = AsyncMock(return_value=[])
    run = ForemanRun(
        RunConfig(guild_id=guild, user_id="u-1", task_id=None, trigger=None, max_rounds=10),
        llm=FakeLLM(),
        tools=tools,
        journal=journal,
        history=history,
    )
    with patch.object(runner, "_guild_last_action_at", {}):
        await run.execute("check tasks", system_blocks=[], state_preamble="", audit_system="sys")
        assert runner._guild_active_recently(guild)


def test_recent_activity_window():
    with patch.object(runner, "_guild_last_action_at", {}):
        assert not runner._guild_active_recently("g")
        runner._record_guild_action("g")
        assert runner._guild_active_recently("g")
        runner._guild_last_action_at["g"] = time.monotonic() - runner.POLL_MIN_SECS - 1
        assert not runner._guild_active_recently("g")
