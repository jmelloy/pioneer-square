"""Review agents must not fall back to a worker's personal GitHub token."""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from pioneer_worker.config import Config
from pioneer_worker.worker import Worker


@pytest.mark.parametrize("failure", ["unavailable", "missing-token", "network"])
async def test_review_token_failure_never_uses_personal_token(failure, caplog):
    worker = Worker(
        Config(backend_url="ws://localhost:8000", guild_id="guild", github_token="personal-token")
    )
    client = AsyncMock()
    response = MagicMock(status_code=503 if failure == "unavailable" else 200)
    response.json.return_value = {}
    client.get.return_value = response
    if failure == "network":
        client.get.side_effect = OSError("offline")
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=False)
    worker._http = AsyncMock(return_value=context)

    with pytest.raises(RuntimeError, match="GitHub App token"):
        await worker._task_github_token("t-review", review=True)
    assert "personal fallback refused" in caplog.text
    assert "personal-token" not in caplog.text
    expected = None if failure == "missing-token" else "personal-token"
    assert await worker._task_github_token("t-build") == expected


async def test_review_token_is_fetched_per_task(caplog):
    caplog.set_level(logging.INFO, logger="pioneer_worker.worker")
    worker = Worker(
        Config(backend_url="ws://localhost:8000", guild_id="guild", github_token="personal-token")
    )
    client = AsyncMock()
    response = MagicMock(status_code=200)
    response.json.return_value = {"access_token": "app-token", "username": "pioneer-square[bot]"}
    client.get.return_value = response
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=False)
    worker._http = AsyncMock(return_value=context)

    assert await worker._task_github_token("t-review", review=True) == "app-token"
    assert "review=True username=pioneer-square[bot] token_present=True" in caplog.text
    assert "app-token" not in caplog.text
    assert "personal-token" not in caplog.text
    client.get.assert_awaited_once_with(
        "/auth/github/token", params={"guild_id": "guild", "task_id": "t-review"}
    )
