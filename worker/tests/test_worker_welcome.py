"""The welcome stays concise and leaves model discovery to tool detection."""

from unittest.mock import AsyncMock, patch

import pytest
from pioneer_worker.config import Config
from pioneer_worker.worker import Worker


@pytest.mark.parametrize("tools", [None, ["pi"], ["claude"]])
@pytest.mark.parametrize("models", [{}, {"pi": [{"provider": "openai", "id": "gpt-5.5"}]}])
async def test_welcome_preserves_internal_models_without_listing_them(tools, models):
    worker = Worker(Config(backend_url="ws://localhost:8000", guild_id="test", tools=tools))
    worker._tool_models = models.copy()
    worker._emit = AsyncMock()
    worker._send = AsyncMock()

    with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn:
        await worker._emit_welcome()
    await worker._send_worker_register()

    spawn.assert_not_awaited()
    worker._emit.assert_awaited_once_with("Online. Watching for tasks.")
    assert worker._send.await_args.args[0]["models"] == models
