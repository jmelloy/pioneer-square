"""A restart reuses worker credentials; configuration never changes identity silently."""

import json
import os
from unittest.mock import AsyncMock

import httpx
import pytest
from pioneer_worker.config import Config, load
from pioneer_worker.worker import Worker


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.delenv("DNSID_API_KEY", raising=False)
    return Config(
        backend_url="https://backend.example",
        guild_id="guild",
        config_path=tmp_path / "pioneer-worker.toml",
        work_dir=str(tmp_path / "worktrees"),
    )


def registration_client(worker, monkeypatch, response):
    def respond(request):
        assert request.url.path == "/guilds/guild/workers"
        assert request.headers["Authorization"] == "Bearer member-login"
        return httpx.Response(200, json=response)

    monkeypatch.setattr(
        worker,
        "_http",
        AsyncMock(
            side_effect=lambda **kw: httpx.AsyncClient(
                base_url=worker.cfg.http_url,
                headers={"Authorization": f"Bearer {worker.cfg.auth_token}"},
                transport=httpx.MockTransport(respond),
            )
        ),
    )


@pytest.mark.parametrize("configured_id", [None, "w-persistent"])
async def test_registration_is_private_and_reused_after_restart(
    config, monkeypatch, caplog, configured_id
):
    worker = Worker(config)
    config.auth_token = "member-login"
    monkeypatch.setenv("PIONEER_AUTH_TOKEN", "member-login")
    registration_client(
        worker,
        monkeypatch,
        {"id": "w-persistent", "auth_token": "worker-secret", "name": "Builder"},
    )
    await worker._register()
    path = config.config_path.with_name("pioneer-worker.state.json")
    assert path.stat().st_mode & 0o777 == 0o600
    saved = json.loads(path.read_text())
    assert saved["worker_id"] == "w-persistent"
    assert saved["auth_token"] == "worker-secret"
    assert "member-login" not in path.read_text()
    assert "worker-secret" not in caplog.text
    assert os.environ.get("PIONEER_AUTH_TOKEN") is None
    assert worker._env_for_tool("codex")["PIONEER_AUTH_TOKEN"] == "worker-secret"

    config.worker_id = configured_id
    config.auth_token = None
    restarted = Worker(config)
    no_http = AsyncMock(side_effect=AssertionError("Restart must not register again"))
    monkeypatch.setattr(restarted, "_http", no_http)
    monkeypatch.setenv("DNSID_API_KEY", "not-needed-on-restart")
    await restarted._register()
    no_http.assert_not_called()
    assert config.worker_id == "w-persistent"
    assert config.auth_token == "worker-secret"
    assert restarted._worker_name == "Builder"
    assert os.environ.get("DNSID_API_KEY") is None


async def test_bootstrap_token_does_not_overwrite_existing_registration(config, monkeypatch):
    config.auth_token = "member-login"
    worker = Worker(config)
    registration_client(worker, monkeypatch, {"id": "w-original", "auth_token": "worker-secret"})
    await worker._register()
    path = config.config_path.with_name("pioneer-worker.state.json")
    original = path.read_text()
    config.worker_id = None
    config.auth_token = "member-login"
    restarted = Worker(config)
    no_http = AsyncMock(
        side_effect=AssertionError("Explicit bootstrap token must not replace saved identity")
    )
    monkeypatch.setattr(restarted, "_http", no_http)
    with pytest.raises(ValueError, match="unset the bootstrap"):
        await restarted._register()
    assert path.read_text() == original
    no_http.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [("backend_url", "https://other.example"), ("guild_id", "other"), ("worker_id", "w-other")],
)
async def test_saved_credentials_cannot_cross_backend_guild_or_worker(
    config, monkeypatch, field, value
):
    worker = Worker(config)
    config.auth_token = "member-login"
    registration_client(worker, monkeypatch, {"id": "w-original", "auth_token": "worker-secret"})
    await worker._register()
    path = config.config_path.with_name("pioneer-worker.state.json")
    original = path.read_text()
    config.auth_token = None
    setattr(config, field, value)
    restarted = Worker(config)
    no_http = AsyncMock(side_effect=AssertionError("Mismatched state must fail before HTTP"))
    monkeypatch.setattr(restarted, "_http", no_http)
    with pytest.raises(ValueError, match="state"):
        await restarted._register()
    assert path.read_text() == original
    no_http.assert_not_called()


@pytest.mark.parametrize("contents", ["not json", "[]", "{}", '{"auth_token": 3}'])
async def test_invalid_state_fails_without_registering(config, monkeypatch, contents):
    path = config.config_path.with_name("pioneer-worker.state.json")
    path.write_text(contents)
    worker = Worker(config)
    no_http = AsyncMock(side_effect=AssertionError("Invalid state must not trigger registration"))
    monkeypatch.setattr(worker, "_http", no_http)
    with pytest.raises(ValueError, match="state"):
        await worker._register()
    assert path.read_text() == contents
    no_http.assert_not_called()


async def test_explicit_credentials_win_without_loading_state(config, monkeypatch):
    config.worker_id = "w-explicit"
    config.auth_token = "explicit-token"
    config.config_path.with_name("pioneer-worker.state.json").write_text("invalid state")
    worker = Worker(config)
    monkeypatch.setenv("DNSID_API_KEY", "not-for-task-subprocesses")
    await worker._register()
    assert config.worker_id == "w-explicit"
    assert config.auth_token == "explicit-token"
    assert os.environ.get("DNSID_API_KEY") is None


@pytest.mark.parametrize("tool", ["claude", "pi", "codex"])
def test_environment_overlays_cannot_forward_enrollment_credentials(config, monkeypatch, tool):
    monkeypatch.setenv("PIONEER_AUTH_TOKEN", "ambient-member-login")
    monkeypatch.setenv("DNSID_API_KEY", "ambient-registry-key")
    config.worker_id = "w-approved"
    config.auth_token = "worker-secret"
    config.env = {
        "PIONEER_AUTH_TOKEN": "shared-member-login",
        "DNSID_API_KEY": "shared-registry-key",
    }
    worker = Worker(config)
    worker._tool_env = {
        tool: {"PIONEER_AUTH_TOKEN": "scoped-member-login", "DNSID_API_KEY": "scoped-registry-key"}
    }
    env = worker._env_for_tool(tool)
    assert "DNSID_API_KEY" not in env
    assert env["PIONEER_AUTH_TOKEN"] == "worker-secret"


def test_environment_without_registered_worker_never_forwards_member_token(config, monkeypatch):
    monkeypatch.setenv("PIONEER_AUTH_TOKEN", "member-login")
    config.auth_token = "member-login"
    env = Worker(config)._env_for_tool("codex")
    assert "PIONEER_AUTH_TOKEN" not in env


async def test_guild_environment_cannot_reintroduce_bootstrap_credentials(config, monkeypatch):
    monkeypatch.delenv("PIONEER_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DNSID_API_KEY", raising=False)
    config.worker_id = "w-approved"
    config.auth_token = "worker-secret"
    worker = Worker(config)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={
                "env_vars": [
                    {"key": "PIONEER_AUTH_TOKEN", "value": "member-login"},
                    {"key": "DNSID_API_KEY", "value": "registry-key"},
                ]
            },
        )
    )
    monkeypatch.setattr(
        worker,
        "_http",
        AsyncMock(
            side_effect=lambda **kw: httpx.AsyncClient(
                base_url=config.http_url, transport=transport
            )
        ),
    )
    await worker._fetch_guild_env_vars()
    assert os.environ.get("PIONEER_AUTH_TOKEN") is None
    assert os.environ.get("DNSID_API_KEY") is None
    assert worker._env_for_tool("codex")["PIONEER_AUTH_TOKEN"] == "worker-secret"


async def test_configured_registry_key_and_env_reference_alias_are_consumed(config, monkeypatch):
    config.worker_id = "w-approved"
    config.auth_token = "worker-secret"
    config.dnsid_api_key = "configured-registry-secret"
    monkeypatch.setenv("ORG_DNSID_KEY", "configured-registry-secret")
    monkeypatch.setenv("DNSID_API_KEY", "unused-ambient-key")
    worker = Worker(config)
    await worker._register()
    assert config.dnsid_api_key is None
    alias = os.environ.get("ORG_DNSID_KEY")
    ambient = os.environ.get("DNSID_API_KEY")
    assert alias is None
    assert ambient is None
    env = worker._env_for_tool("codex")
    assert "ORG_DNSID_KEY" not in env
    assert "DNSID_API_KEY" not in env


@pytest.mark.parametrize("tool", ["claude", "pi", "codex"])
async def test_referenced_registry_key_aliases_cannot_be_restored_by_overlays(
    config, monkeypatch, tool
):
    monkeypatch.setenv("ORG_DNSID_KEY", "bootstrap-registry-secret")
    config.config_path.write_text(
        'backend_url = "https://backend.example"\nguild_id = "guild"\nworker_id = "w-approved"\nauth_token = "worker-secret"\ndnsid_api_key = "env:ORG_DNSID_KEY"\n[env]\nORG_DNSID_KEY = "env:ORG_DNSID_KEY"\n[pi.env]\nSCOPED_REGISTRY_KEY = "env:ORG_DNSID_KEY"\n'
    )
    cfg = load(str(config.config_path))
    worker = Worker(cfg)
    await worker._register()
    assert "bootstrap-registry-secret" not in repr(cfg)
    assert "ORG_DNSID_KEY" not in cfg.env
    assert "SCOPED_REGISTRY_KEY" not in cfg.tool_env["pi"]
    worker.cfg.env["ORG_DNSID_KEY"] = "reintroduced-secret"
    worker._tool_env[tool] = {"SCOPED_REGISTRY_KEY": "reintroduced-secret"}
    env = worker._env_for_tool(tool)
    assert "ORG_DNSID_KEY" not in env
    assert "SCOPED_REGISTRY_KEY" not in env
    assert env["PIONEER_AUTH_TOKEN"] == "worker-secret"


async def test_explicit_empty_registry_key_never_uses_ambient_account(config, monkeypatch):
    config.dnsid_api_key = ""
    monkeypatch.setenv("DNSID_API_KEY", "different-account-key")
    worker = Worker(config)
    enroll = AsyncMock(
        side_effect=AssertionError("An explicit empty reference must not use another account")
    )
    monkeypatch.setattr(worker, "_enroll_dnsid", enroll)
    monkeypatch.setattr(
        worker, "_http", AsyncMock(side_effect=ValueError("no enrollment credentials"))
    )
    with pytest.raises(ValueError, match="no enrollment credentials"):
        await worker._register()
    enroll.assert_not_called()


async def test_worker_id_alone_never_creates_a_new_worker(config, monkeypatch):
    config.worker_id = "w-existing"
    worker = Worker(config)
    no_http = AsyncMock(side_effect=AssertionError("Bare ID is not enrollment authorization"))
    monkeypatch.setattr(worker, "_http", no_http)
    with pytest.raises(ValueError, match="worker.*token|DNSid"):
        await worker._register()
    assert config.worker_id == "w-existing"
    assert config.auth_token is None
    no_http.assert_not_called()


async def test_incomplete_registration_is_not_persisted(config, monkeypatch):
    config.auth_token = "member-login"
    worker = Worker(config)
    registration_client(worker, monkeypatch, {"id": "w-incomplete"})
    with pytest.raises(ValueError, match="auth_token"):
        await worker._register()
    assert not config.config_path.with_name("pioneer-worker.state.json").exists()
    assert config.worker_id is None
    assert config.auth_token == "member-login"


async def test_dnsid_cannot_replace_a_configured_worker_id(config, monkeypatch):
    config.worker_id = "w-requested"
    worker = Worker(config)
    monkeypatch.setenv("DNSID_API_KEY", "bootstrap-key")
    enroll = AsyncMock(return_value={"id": "w-different", "auth_token": "other-secret"})
    monkeypatch.setattr(worker, "_enroll_dnsid", enroll)
    with pytest.raises(ValueError, match="worker.*ID|worker_id"):
        await worker._register()
    assert enroll.call_args.args[0]["worker_id"] == "w-requested"
    assert config.worker_id == "w-requested"
    assert config.auth_token is None
    assert not config.config_path.with_name("pioneer-worker.state.json").exists()
