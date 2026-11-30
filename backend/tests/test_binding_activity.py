"""Activity is recorded at transport boundaries, not only in notification helpers."""

import asyncio
from unittest.mock import AsyncMock

import discord_notifier
import httpx
import pytest
from discord import bindings, gateway


@pytest.mark.parametrize("status", [200, 403])
async def test_only_successful_discord_posts_record_activity(monkeypatch, status):
    touch = AsyncMock()
    monkeypatch.setattr(bindings, "touch_thread", touch)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    response = httpx.Response(
        status, json={}, request=httpx.Request("POST", "https://discord.test")
    )
    client = AsyncMock()
    client.post.return_value = response
    monkeypatch.setattr(discord_notifier, "_get_client", lambda: client)
    await discord_notifier._bot_request(
        "post", "/channels/thread-activity/messages", {"content": "hi"}
    )
    if status == 200:
        touch.assert_awaited_once_with("thread-activity")
    else:
        touch.assert_not_awaited()


@pytest.mark.parametrize("mention, bot", [(False, False), (True, False), (False, True)])
async def test_inbound_activity_including_mentions_and_own_posts(monkeypatch, mention, bot):
    touch = AsyncMock()
    monkeypatch.setattr(bindings, "touch_thread", touch)
    monkeypatch.setattr(gateway, "_is_own_bot_or_unconfigured", lambda _: True)
    monkeypatch.setattr(gateway, "mentions_foreman_role", lambda _: mention)
    monkeypatch.setattr(gateway, "mentions_bot_user", lambda _: False)
    monkeypatch.setattr(gateway, "_is_channel_wired", AsyncMock(return_value=True))
    client = gateway.GatewayClient("test-token", asyncio.Queue())
    await client._handle_message_create(
        {
            "channel_id": "thread-inbound",
            "guild_id": "discord-guild",
            "author": {"id": "author", "bot": bot},
        }
    )
    touch.assert_awaited_once_with("thread-inbound")
