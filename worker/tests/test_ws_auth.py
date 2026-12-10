"""Worker sockets send the registered credential on initial and repeat connections."""

from unittest.mock import AsyncMock

import pytest
from pioneer_worker.config import load
from pioneer_worker.ws_client import WSClient
from websockets.protocol import State


async def test_connect_requires_worker_token(monkeypatch):
    connect = AsyncMock()
    monkeypatch.setattr("pioneer_worker.ws_client.websockets.connect", connect)
    with pytest.raises(ValueError, match="auth token"):
        await WSClient("ws://backend/ws/guild").connect()
    connect.assert_not_called()


async def test_worker_header_is_sent_on_every_reconnect(monkeypatch):
    ws = AsyncMock()
    ws.state = State.OPEN
    connect = AsyncMock(return_value=ws)
    monkeypatch.setattr("pioneer_worker.ws_client.websockets.connect", connect)
    client = WSClient("ws://backend/ws/guild", auth_token="first-token")
    await client.connect()
    client._ws = None
    client.auth_token = "rotated-token"
    await client.connect()
    assert [call.kwargs["additional_headers"] for call in connect.call_args_list] == [
        {"Authorization": "Bearer first-token"},
        {"Authorization": "Bearer rotated-token"},
    ]


def test_bootstrap_config_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("PIONEER_BOOTSTRAP_TOKEN", "member-token")
    monkeypatch.delenv("PIONEER_AUTH_TOKEN", raising=False)
    cfg = load(
        str(tmp_path / "missing.toml"),
        overrides={"backend_url": "ws://backend", "guild_id": "guild"},
    )
    assert cfg.bootstrap_token == "member-token"
    assert cfg.auth_token is None
