"""DNSid identities survive restarts; tasks wait for owner-approved enrollment."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pioneer_worker import dnsid_enrollment
from pioneer_worker.config import Config
from pioneer_worker.worker import Worker


@pytest.fixture
def registry(tmp_path, monkeypatch):
    dnsid = pytest.importorskip("dnsid")
    from dnsid.c2sp_tlog import C2spSignerRole, prepare_event, sign_prepared_event
    from dnsid.c2sp_tlog.canonical import canonical_bytes
    from dnsid.models import IssuanceEvent

    entity = dnsid.LocalKeyProvider.generate()
    reference = "c2sp-tlog:testnet:https://log.example#instance_AAAAAAAAAAAAAAAAAAAAAA"
    agent = SimpleNamespace(
        domain="agent.example.com",
        id="instance_AAAAAAAAAAAAAAAAAAAAAA",
        publication_authority="registry",
        publication_config=SimpleNamespace(
            governance_id="example.com",
            log_ref=reference,
            ek_url="https://example.com/ek",
        ),
    )
    client = Mock()
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)
    client.register_agent.return_value = agent
    client.get_registration.return_value = agent
    client.wait_for_status.return_value = SimpleNamespace(published=True, registry_status="READY")
    client.submit_prepared_event.return_value = SimpleNamespace(accepted=True)
    monkeypatch.setattr(dnsid, "RegistryClient", Mock(return_value=client))

    def prepare(domain, **kwargs):
        provider = dnsid.LocalKeyProvider.load(tmp_path / "identity" / "keys.json")
        event = IssuanceEvent(
            domain=domain,
            governance_id="example.com",
            entity_key=entity.signing_key(),
            operational_key=provider.signing_key(),
            timestamp=datetime.now(UTC).replace(microsecond=0),
        )
        prepared = prepare_event(event, reference)
        prepared = sign_prepared_event(prepared, C2spSignerRole.ENTITY, entity)
        return SimpleNamespace(entry_bytes=canonical_bytes(prepared.envelope))

    client.prepare_issuance.side_effect = prepare
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={"keys": [entity.signing_key().to_dict()]},
        )
    )
    from dnsid.safe_transport import make_ssrf_safe_transport

    client.original_transport = make_ssrf_safe_transport
    monkeypatch.setattr(
        "dnsid.safe_transport.make_ssrf_safe_transport", lambda *args, **kwargs: transport
    )
    return client, tmp_path / "identity"


def test_provisions_and_reuses_identity_with_real_sdk_countersigning(registry):
    client, directory = registry
    assert (
        dnsid_enrollment.provision_identity(directory, "https://registry.example", "key")
        == "agent.example.com"
    )
    state = json.loads((directory / "identity.json").read_text())
    assert state["phase"] == "issued"
    assert state["issuance"]
    assert (
        dnsid_enrollment.provision_identity(directory, "https://registry.example", "key")
        == "agent.example.com"
    )
    client.register_agent.assert_called_once()
    client.prepare_issuance.assert_called_once()
    client.submit_prepared_event.assert_called_once()
    assert (directory / "keys.json").stat().st_mode & 0o777 == 0o600
    calls = list(client.mock_calls)
    assert (
        dnsid_enrollment.load_issued_identity(directory, "https://registry.example")
        == "agent.example.com"
    )
    assert client.mock_calls == calls


def test_mints_oauth_token_with_identity_assertion_not_registry_key(
    registry, respx_mock, monkeypatch
):
    import base64
    from urllib.parse import parse_qs

    client, directory = registry
    domain = dnsid_enrollment.provision_identity(
        directory, "https://registry.example", "registry-key"
    )
    monkeypatch.setattr("dnsid.safe_transport.make_ssrf_safe_transport", client.original_transport)
    respx_mock.get("https://oidc.example/.well-known/openid-configuration").mock(
        return_value=httpx.Response(
            200,
            json={
                "issuer": "https://oidc.example",
                "jwks_uri": "https://oidc.example/jwks",
                "token_endpoint": "https://oidc.example/token",
            },
        )
    )
    route = respx_mock.post("https://oidc.example/token").mock(
        return_value=httpx.Response(
            200,
            json={"access_token": "oauth-token", "token_type": "Bearer", "expires_in": 300},
        )
    )
    token = dnsid_enrollment.mint_enrollment_token(
        directory,
        domain,
        {
            "issuer": "https://oidc.example",
            "audience": "guild-enrollment",
        },
    )
    assert token.access_token == "oauth-token"
    request = route.calls.last.request
    form = parse_qs(request.content.decode())
    assert form["audience"] == ["guild-enrollment"]
    assertion = form["assertion"][0].split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(assertion + "=" * (-len(assertion) % 4)))
    assert claims["iss"] == domain
    assert claims["aud"] == ["https://oidc.example"]
    assert "registry-key" not in request.content.decode()
    assert "Authorization" not in request.headers


def test_uncertain_registration_does_not_create_another_identity(registry):
    client, directory = registry
    client.register_agent.side_effect = TimeoutError("unknown creation outcome")
    with pytest.raises(TimeoutError):
        dnsid_enrollment.provision_identity(directory, "https://registry.example", "key")
    with pytest.raises(RuntimeError, match="Uncertain DNSid registering"):
        dnsid_enrollment.provision_identity(directory, "https://registry.example", "key")
    client.register_agent.assert_called_once()


def test_uncertain_submission_retains_exact_bytes_without_resubmitting(registry):
    client, directory = registry
    client.submit_prepared_event.side_effect = TimeoutError("unknown submission outcome")
    with pytest.raises(TimeoutError):
        dnsid_enrollment.provision_identity(directory, "https://registry.example", "key")
    assert json.loads((directory / "identity.json").read_text())["issuance"]
    with pytest.raises(RuntimeError, match="Uncertain DNSid submitting"):
        dnsid_enrollment.provision_identity(directory, "https://registry.example", "key")
    client.submit_prepared_event.assert_called_once()


def test_known_queued_issuance_reuses_exact_submission(registry, monkeypatch):
    client, directory = registry
    client.submit_prepared_event.side_effect = [
        SimpleNamespace(accepted=False, state="submitting"),
        SimpleNamespace(accepted=True),
    ]
    monkeypatch.setattr(dnsid_enrollment.time, "sleep", Mock())
    dnsid_enrollment.provision_identity(directory, "https://registry.example", "key")
    first, second = client.submit_prepared_event.call_args_list
    assert first == second
    assert json.loads((directory / "identity.json").read_text())["phase"] == "issued"


def test_publication_stream_must_match_registration(registry):
    client, directory = registry
    client.register_agent.return_value.id = "wrong-stream"
    with pytest.raises(ValueError, match="does not match the registration stream"):
        dnsid_enrollment.provision_identity(directory, "https://registry.example", "key")
    client.submit_prepared_event.assert_not_called()


def test_changed_server_or_replaced_stream_is_rejected(registry):
    client, directory = registry
    dnsid_enrollment.provision_identity(directory, "https://registry.example", "key")
    with pytest.raises(ValueError, match="DNSID_SERVER changed"):
        dnsid_enrollment.provision_identity(directory, "https://other.example", "key")
    client.get_registration.return_value.id = "replacement"
    with pytest.raises(RuntimeError, match="removed or replaced"):
        dnsid_enrollment.provision_identity(directory, "https://registry.example", "key")


@pytest.mark.parametrize("server", [None, "https://registry.example"])
@pytest.mark.parametrize("source", ["environment", "config"])
async def test_worker_waits_for_approval_before_using_worker_token(
    tmp_path, monkeypatch, server, source
):
    monkeypatch.setenv("DNSID_API_KEY", "registry-key")
    monkeypatch.delenv("DNSID_SERVER", raising=False)
    if server:
        monkeypatch.setenv("DNSID_SERVER", server)
    registry_key = "registry-key" if source == "environment" else "configured-registry-key"
    cfg = Config(
        backend_url="https://backend.example",
        guild_id="guild",
        work_dir=str(tmp_path),
        dnsid_server=(server or "https://app.dnsid.ai") if source == "config" else None,
        dnsid_api_key=registry_key if source == "config" else None,
    )
    if source == "config":
        monkeypatch.setenv("DNSID_SERVER", "https://unused-ambient.example")
    worker = Worker(cfg)
    provision = Mock(return_value="agent.example")
    mint = Mock(return_value=SimpleNamespace(access_token="oauth-token", expires_in=300))
    monkeypatch.setattr(dnsid_enrollment, "provision_identity", provision)
    monkeypatch.setattr(dnsid_enrollment, "mint_enrollment_token", mint)
    config = {"issuer": "https://oidc.example", "audience": "guild-enrollment"}
    attempts = []

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json=config)
        assert request.url.path == "/guilds/guild/worker-enrollments"
        assert request.headers["Authorization"] == "Bearer oauth-token"
        assert cfg.auth_token is None
        attempts.append(request)
        if len(attempts) == 1:
            return httpx.Response(200, json={"id": "en-pending", "status": "pending"})
        return httpx.Response(
            200, json={"status": "approved", "id": "w-approved", "auth_token": "worker-secret"}
        )

    monkeypatch.setattr(
        worker,
        "_http",
        AsyncMock(
            side_effect=lambda **kw: httpx.AsyncClient(
                base_url=cfg.http_url,
                transport=httpx.MockTransport(respond),
            )
        ),
    )
    monkeypatch.setattr("pioneer_worker.worker.asyncio.sleep", AsyncMock())
    await worker._register()
    assert cfg.worker_id == "w-approved"
    assert cfg.auth_token == "worker-secret"
    assert "DNSID_API_KEY" not in os.environ
    provision.assert_called_once_with(
        Path(tmp_path) / ".dnsid", server or "https://app.dnsid.ai", registry_key
    )
    assert cfg.dnsid_api_key is None
    assert registry_key not in (tmp_path / "pioneer-worker.state.json").read_text()
    mint.assert_called_once()


async def test_configured_member_token_is_sent_without_dnsid(tmp_path, monkeypatch):
    monkeypatch.setenv("DNSID_API_KEY", "not-used")
    cfg = Config(
        backend_url="https://backend.example",
        guild_id="guild",
        auth_token="member-login",
        work_dir=str(tmp_path),
    )
    worker = Worker(cfg)

    def respond(request):
        assert request.url.path == "/guilds/guild/workers"
        assert request.headers["Authorization"] == "Bearer member-login"
        return httpx.Response(200, json={"id": "w-member", "auth_token": "worker-token"})

    original_http = worker._http

    async def http(**kwargs):
        client = await original_http(**kwargs)
        headers = client.headers
        await client.aclose()
        return httpx.AsyncClient(
            base_url=cfg.http_url, headers=headers, transport=httpx.MockTransport(respond)
        )

    monkeypatch.setattr(worker, "_http", http)
    await worker._register()
    assert cfg.auth_token == "worker-token"


async def test_configured_worker_is_reclaimed_with_saved_dnsid_keys_without_api_key(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("DNSID_API_KEY", raising=False)
    monkeypatch.delenv("DNSID_SERVER", raising=False)
    directory = tmp_path / ".dnsid"
    directory.mkdir()
    (directory / "identity.json").write_text(
        json.dumps({"server": "https://app.dnsid.ai", "phase": "issued", "domain": "agent.example"})
    )
    cfg = Config(
        backend_url="https://backend.example",
        guild_id="guild",
        work_dir=str(tmp_path),
        worker_id="w-approved",
    )
    worker = Worker(cfg)
    provision = Mock(side_effect=AssertionError("Saved identity must not be registered again"))
    mint = Mock(return_value=SimpleNamespace(access_token="oauth-proof", expires_in=300))
    monkeypatch.setattr(dnsid_enrollment, "provision_identity", provision)
    monkeypatch.setattr(dnsid_enrollment, "mint_enrollment_token", mint)

    def respond(request):
        if request.method == "GET":
            return httpx.Response(
                200, json={"issuer": "https://issuer.example", "audience": "guild-enrollment"}
            )
        assert request.url.path == "/guilds/guild/worker-enrollments"
        assert request.headers["Authorization"] == "Bearer oauth-proof"
        assert json.loads(request.content)["worker_id"] == "w-approved"
        return httpx.Response(
            200, json={"status": "approved", "id": "w-approved", "auth_token": "worker-secret"}
        )

    monkeypatch.setattr(
        worker,
        "_http",
        AsyncMock(
            side_effect=lambda **kw: httpx.AsyncClient(
                base_url=cfg.http_url, transport=httpx.MockTransport(respond)
            )
        ),
    )
    await worker._register()
    assert cfg.worker_id == "w-approved"
    assert cfg.auth_token == "worker-secret"
    assert (tmp_path / "pioneer-worker.state.json").exists()
    provision.assert_not_called()
    mint.assert_called_once()


@pytest.mark.parametrize("phase", ["registering", "registered", "submitting"])
def test_saved_identity_recovery_cannot_skip_incomplete_issuance(tmp_path, phase):
    (tmp_path / "identity.json").write_text(
        json.dumps(
            {"server": "https://registry.example", "phase": phase, "domain": "agent.example"}
        )
    )
    with pytest.raises(RuntimeError, match="incomplete"):
        dnsid_enrollment.load_issued_identity(tmp_path, "https://registry.example")


def test_saved_identity_recovery_rejects_changed_registry(tmp_path):
    (tmp_path / "identity.json").write_text(
        json.dumps(
            {"server": "https://registry.example", "phase": "issued", "domain": "agent.example"}
        )
    )
    with pytest.raises(ValueError, match="DNSID_SERVER changed"):
        dnsid_enrollment.load_issued_identity(tmp_path, "https://different.example")
