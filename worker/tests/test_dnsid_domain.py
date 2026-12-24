"""TOML DNSid pins identify a verified worker mapping, not just a label."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pioneer_worker import dnsid_enrollment
from pioneer_worker.config import Config
from pioneer_worker.worker import Worker


@pytest.fixture
def pinned_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("DNSID_API_KEY", "must-not-create-another-identity")
    monkeypatch.delenv("DNSID_SERVER", raising=False)
    directory = tmp_path / ".dnsid"
    directory.mkdir()
    (directory / "identity.json").write_text(
        json.dumps(
            {
                "server": "https://app.dnsid.ai",
                "phase": "issued",
                "domain": "provisioning-record.example",
            }
        )
    )
    (directory / "keys.json").write_text("{}")
    config = Config(
        backend_url="https://backend.example",
        guild_id="guild",
        work_dir=str(tmp_path),
        config_path=tmp_path / "pioneer-worker.toml",
        worker_id="w-approved",
        dnsid_domain="agent.example",
    )
    provision = Mock(
        side_effect=AssertionError("A configured DNSid must not create another identity")
    )
    mint = Mock(return_value=SimpleNamespace(access_token="oauth-proof", expires_in=300))
    monkeypatch.setattr(dnsid_enrollment, "provision_identity", provision)
    monkeypatch.setattr(dnsid_enrollment, "mint_enrollment_token", mint)
    worker = Worker(config)

    def respond(request):
        if request.method == "GET":
            return httpx.Response(
                200, json={"issuer": "https://issuer.example", "audience": "guild-enrollment"}
            )
        assert request.url.path == "/guilds/guild/worker-enrollments"
        assert request.headers["Authorization"] == "Bearer oauth-proof"
        if config.worker_id:
            assert json.loads(request.content)["worker_id"] == "w-approved"
        else:
            assert "worker_id" not in json.loads(request.content)
        assert json.loads(request.content)["dnsid_domain"] == "agent.example"
        return httpx.Response(
            200, json={"status": "approved", "id": "w-approved", "auth_token": "worker-secret"}
        )

    monkeypatch.setattr(
        worker,
        "_http",
        AsyncMock(
            side_effect=lambda **kw: httpx.AsyncClient(
                base_url=config.http_url, transport=httpx.MockTransport(respond)
            )
        ),
    )
    return config, worker, mint, provision


@pytest.mark.parametrize("legacy_state", [False, True])
@pytest.mark.parametrize("explicit_token", [False, True])
async def test_dnsid_mapping_is_verified_then_reused(
    pinned_worker, monkeypatch, legacy_state, explicit_token
):
    config, worker, mint, provision = pinned_worker
    state_path = config.config_path.with_name("pioneer-worker.state.json")
    if legacy_state:
        state_path.write_text(
            json.dumps(
                {
                    "backend_url": config.http_url,
                    "guild_id": config.guild_id,
                    "worker_id": config.worker_id,
                    "auth_token": "worker-secret",
                }
            )
        )
    if explicit_token:
        config.auth_token = "worker-secret"
    await worker._register()
    mint.assert_called_once_with(
        config.config_path.parent / ".dnsid",
        "agent.example",
        {"issuer": "https://issuer.example", "audience": "guild-enrollment"},
    )
    provision.assert_not_called()
    assert config.worker_id == "w-approved"
    assert config.auth_token == "worker-secret"
    assert json.loads(state_path.read_text())["dnsid_domain"] == "agent.example"

    config.auth_token = "worker-secret" if explicit_token else None
    restarted = Worker(config)
    no_http = AsyncMock(side_effect=AssertionError("Verified cached mapping needs no reenrollment"))
    monkeypatch.setattr(restarted, "_http", no_http)
    await restarted._register()
    no_http.assert_not_called()
    assert config.worker_id == "w-approved"
    assert config.dnsid_domain == "agent.example"
    assert config.auth_token == "worker-secret"


@pytest.mark.parametrize("explicit_token", [False, True])
async def test_configured_domain_cannot_label_unrelated_cached_credentials(
    pinned_worker, monkeypatch, explicit_token
):
    config, worker, mint, provision = pinned_worker
    path = config.config_path.with_name("pioneer-worker.state.json")
    original = json.dumps(
        {
            "backend_url": config.http_url,
            "guild_id": config.guild_id,
            "worker_id": config.worker_id,
            "auth_token": "worker-secret",
            "dnsid_domain": "different.example",
        }
    )
    path.write_text(original)
    if explicit_token:
        config.auth_token = "worker-secret"
    no_http = AsyncMock(side_effect=AssertionError("Mismatched DNSid must fail before HTTP"))
    monkeypatch.setattr(worker, "_http", no_http)
    with pytest.raises(ValueError, match="dnsid_domain"):
        await worker._register()
    assert path.read_text() == original
    no_http.assert_not_called()
    mint.assert_not_called()
    provision.assert_not_called()


async def test_domain_only_config_recovers_the_worker_id(pinned_worker, monkeypatch):
    config, worker, mint, provision = pinned_worker
    config.worker_id = None
    await worker._register()
    assert config.worker_id == "w-approved"
    assert config.dnsid_domain == "agent.example"
    mint.assert_called_once()
    provision.assert_not_called()

    config.worker_id = None
    config.auth_token = None
    restarted = Worker(config)
    no_http = AsyncMock(
        side_effect=AssertionError("Domain-only restart must reuse its verified mapping")
    )
    monkeypatch.setattr(restarted, "_http", no_http)
    await restarted._register()
    assert config.worker_id == "w-approved"
    assert config.auth_token == "worker-secret"
    no_http.assert_not_called()


async def test_changed_explicit_token_requires_fresh_domain_proof(pinned_worker):
    config, worker, mint, provision = pinned_worker
    await worker._register()
    mint.reset_mock()
    config.auth_token = "different-worker-token"
    await worker._register()
    mint.assert_called_once()
    assert config.auth_token == "worker-secret"
    provision.assert_not_called()


async def test_configured_domain_does_not_need_provisioning_state(pinned_worker):
    config, worker, mint, provision = pinned_worker
    (config.config_path.parent / ".dnsid" / "identity.json").unlink()
    await worker._register()
    assert config.worker_id == "w-approved"
    mint.assert_called_once()
    provision.assert_not_called()


async def test_failed_domain_proof_cannot_establish_a_mapping(pinned_worker):
    config, worker, mint, provision = pinned_worker
    mint.side_effect = ValueError("domain proof rejected")
    with pytest.raises(ValueError, match="domain proof rejected"):
        await worker._register()
    assert config.worker_id == "w-approved"
    assert config.auth_token is None
    assert not config.config_path.with_name("pioneer-worker.state.json").exists()
    provision.assert_not_called()


async def test_configured_domain_without_keys_cannot_provision_a_replacement(
    pinned_worker, monkeypatch
):
    config, worker, mint, provision = pinned_worker
    (config.config_path.parent / ".dnsid" / "keys.json").unlink()
    no_http = AsyncMock(side_effect=AssertionError("A configured domain is not proof of identity"))
    monkeypatch.setattr(worker, "_http", no_http)
    with pytest.raises(ValueError, match="dnsid_domain"):
        await worker._register()
    no_http.assert_not_called()
    mint.assert_not_called()
    provision.assert_not_called()
