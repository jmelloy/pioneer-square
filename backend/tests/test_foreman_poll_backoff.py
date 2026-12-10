"""Event hooks preserve idle backoff and debounce in-flight runs."""

import time
from unittest.mock import AsyncMock, patch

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


def test_recent_activity_window():
    with patch.object(runner, "_guild_last_action_at", {}):
        assert not runner._guild_active_recently("g")
        runner._record_guild_action("g")
        assert runner._guild_active_recently("g")
        runner._guild_last_action_at["g"] = time.monotonic() - runner.POLL_MIN_SECS - 1
        assert not runner._guild_active_recently("g")
