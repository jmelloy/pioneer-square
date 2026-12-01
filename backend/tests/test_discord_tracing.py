"""Inbound diagnostics identify the last completed stage without logging message text."""

import asyncio
import logging
from unittest.mock import AsyncMock, patch

import pytest
from discord import gateway, router


@pytest.mark.asyncio
async def test_message_trace_reaches_foreman_without_logging_content(caplog, monkeypatch):
    monkeypatch.delenv("DISCORD_ALLOWED_ROLE_IDS", raising=False)
    caplog.set_level(logging.INFO)
    queue = asyncio.Queue()
    dispatched = asyncio.Event()
    client = gateway.GatewayClient("secret-token", queue=queue)
    message = {
        "id": "discord-message-123",
        "channel_id": "thread-456",
        "guild_id": "discord-guild",
        "author": {"id": "author-789", "username": "private-name"},
        "content": "private message text",
    }
    with (
        patch.object(gateway, "_is_channel_wired", AsyncMock(return_value=True)),
        patch.object(router, "resolve_session", AsyncMock(return_value=("guild", None))),
        patch.object(router, "_guild_pk_for_slug", AsyncMock(return_value=2)),
        patch.object(router, "_resolve_identity", AsyncMock(return_value=("user", "label"))),
        patch.object(router, "_persist_inbound_message", AsyncMock(return_value=1391)),
        patch.object(
            router.triggers,
            "trigger_foreman",
            AsyncMock(side_effect=lambda *args, **kwargs: dispatched.set()),
        ) as trigger,
        patch("foreman.runner.reset_foreman_poll"),
    ):
        await client._handle_message_create(message)
        consumer = asyncio.create_task(router._consume_forever(queue))
        try:
            await asyncio.wait_for(dispatched.wait(), timeout=1)
        finally:
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await consumer

    assert "stage=consumer_started queue_size=1" in caplog.text
    for stage in (
        "received",
        "queued",
        "dequeued",
        "routing",
        "resolved",
        "persisting",
        "persistence_complete",
        "foreman_triggered",
    ):
        assert f"stage={stage} message=discord-message-123 channel=thread-456" in caplog.text
    assert "conversation=1391" in caplog.text
    assert "private message text" not in caplog.text
    assert "private-name" not in caplog.text
    assert "secret-token" not in caplog.text
    trigger.assert_awaited_once()
    assert trigger.call_args.kwargs["conversation_id"] == 1391


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "guild_id,wired,reason", [(None, False, "non_mention_dm"), ("guild", False, "unwired")]
)
async def test_gateway_trace_explains_drops(caplog, guild_id, wired, reason):
    caplog.set_level(logging.INFO)
    client = gateway.GatewayClient("token", queue=asyncio.Queue())
    with patch.object(gateway, "_is_channel_wired", AsyncMock(return_value=wired)):
        await client._handle_message_create(
            {
                "id": "dropped-message",
                "channel_id": "channel",
                "guild_id": guild_id,
                "author": {"id": "human"},
                "content": "private text",
            }
        )
    assert f"stage=dropped message=dropped-message channel=channel reason={reason}" in caplog.text
    assert client._queue.empty()
    assert "private text" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content,authorized,session,reason",
    [
        ("", True, None, "empty_content"),
        ("hello", False, None, "unauthorized"),
        ("hello", True, None, "unresolved_channel"),
    ],
)
async def test_router_trace_explains_ignored_messages(caplog, content, authorized, session, reason):
    caplog.set_level(logging.INFO)
    with (
        patch.object(router, "_is_authorized", return_value=authorized),
        patch.object(router, "resolve_session", AsyncMock(return_value=session)),
    ):
        assert await router.route_inbound_message(
            {
                "id": "ignored-message",
                "channel_id": "channel",
                "content": content,
            }
        )
    assert f"stage=ignored message=ignored-message channel=channel reason={reason}" in caplog.text


@pytest.mark.asyncio
async def test_router_failure_identifies_message(caplog):
    with patch.object(
        router, "_route_inbound_message", AsyncMock(side_effect=RuntimeError("boom"))
    ):
        assert not await router.route_inbound_message(
            {"id": "failed-message", "channel_id": "channel"}
        )
    assert "stage=failed message=failed-message channel=channel" in caplog.text


@pytest.mark.asyncio
async def test_own_bot_echo_does_not_generate_info_logs(caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "our-bot")
    client = gateway.GatewayClient("token", queue=asyncio.Queue())
    await client._handle_message_create({"author": {"id": "our-bot", "bot": True}})
    assert not caplog.records
    assert client._queue.empty()
