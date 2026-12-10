"""Backend credentials remain separate from provider credentials."""

from unittest.mock import Mock, patch

import pytest
from pioneer_foreman.config import Config, load
from pioneer_foreman.foreman import Foreman


async def test_missing_backend_credential_never_connects():
    cfg = Config(backend_url="ws://backend", guild_id="guild", api_key="provider-secret")
    with patch("pioneer_foreman.foreman.websockets.connect", new=Mock()) as connect:
        with pytest.raises(ValueError, match="PIONEER_BACKEND_AUTH_TOKEN"):
            await Foreman(cfg)._run_connection()
        connect.assert_not_called()


def test_proxy_backend_token_from_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("PIONEER_BACKEND_AUTH_TOKEN", "backend-token")
    cfg = load(
        str(tmp_path / "missing.toml"),
        overrides={"backend_url": "ws://backend", "guild_id": "guild"},
    )
    assert cfg.backend_auth_token == "backend-token"
