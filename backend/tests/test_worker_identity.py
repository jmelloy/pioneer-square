"""Persistent one-time worker profiles, including concurrent reconnects and failures."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from helpers import _sync_session, insert_guild, make_auth_token
from models import Guild, Worker
from pydantic import ValidationError
from sqlalchemy import select
from worker_identity import WorkerIdentity, _generate_identity, initialize_worker_identity


@pytest.fixture
def registered_worker(client):
    http, db_url = client
    insert_guild(db_url, "identity")
    response = http.post(
        "/guilds/identity/workers",
        json={"hostname": "factory"},
        headers={"Authorization": f"Bearer {make_auth_token(db_url)}"},
    )
    assert response.status_code == 200
    worker_id = response.json()["id"]
    with _sync_session(db_url) as db:
        guild_pk = db.scalar(select(Guild.id).where(Guild.slug == "identity"))
    return db_url, guild_pk, worker_id, response.json()["name"]


def read_worker(db_url, worker_id):
    with _sync_session(db_url) as db:
        return db.get(Worker, worker_id)


async def test_identity_persists_once_across_reconnects(registered_worker, monkeypatch):
    db_url, guild_pk, worker_id, _ = registered_worker
    generate = AsyncMock(
        return_value=WorkerIdentity(name="Rivet", avatar_description="Brass goggles.")
    )
    monkeypatch.setattr("worker_identity._generate_identity", generate)

    await asyncio.gather(
        initialize_worker_identity("identity", guild_pk, worker_id),
        initialize_worker_identity("identity", guild_pk, worker_id),
    )
    await initialize_worker_identity("identity", guild_pk, worker_id)

    generate.assert_awaited_once_with("identity", worker_id)
    worker = read_worker(db_url, worker_id)
    assert worker.name == "Rivet"
    assert worker.avatar_description == "Brass goggles."


@pytest.mark.parametrize("error", [RuntimeError("offline"), TimeoutError(), ValueError("bad JSON")])
async def test_failure_keeps_fallback_without_retry(registered_worker, monkeypatch, error):
    db_url, guild_pk, worker_id, fallback = registered_worker
    generate = AsyncMock(side_effect=error)
    monkeypatch.setattr("worker_identity._generate_identity", generate)
    await initialize_worker_identity("identity", guild_pk, worker_id)
    await initialize_worker_identity("identity", guild_pk, worker_id)
    generate.assert_awaited_once()
    worker = read_worker(db_url, worker_id)
    assert worker.name == fallback
    assert worker_id in worker.avatar_description


async def test_spawned_worker_default_name_is_replaced_after_hostname_registration(
    registered_worker, monkeypatch
):
    from utils import worker_display_name

    db_url, guild_pk, worker_id, _ = registered_worker
    # Spawn pre-registration uses the ID-only default; worker-register later
    # supplies the hostname without changing that stored name.
    with _sync_session(db_url) as db:
        worker = db.get(Worker, worker_id)
        worker.name = worker_display_name(worker_id)
        assert worker.hostname == "factory"
        db.commit()
    monkeypatch.setattr(
        "worker_identity._generate_identity",
        AsyncMock(return_value=WorkerIdentity(name="Rivet", avatar_description="A blue hat.")),
    )
    await initialize_worker_identity("identity", guild_pk, worker_id)
    worker = read_worker(db_url, worker_id)
    assert worker.name == "Rivet"
    assert worker.avatar_description == "A blue hat."


async def test_custom_name_preserved(registered_worker, monkeypatch):
    db_url, guild_pk, worker_id, _ = registered_worker
    with _sync_session(db_url) as db:
        worker = db.get(Worker, worker_id)
        worker.name = "My worker"
        db.commit()
    monkeypatch.setattr(
        "worker_identity._generate_identity",
        AsyncMock(return_value=WorkerIdentity(name="Rivet", avatar_description="A blue hat.")),
    )
    await initialize_worker_identity("identity", guild_pk, worker_id)
    worker = read_worker(db_url, worker_id)
    assert worker.name == "My worker"
    assert worker.avatar_description == "A blue hat."


async def test_wrong_guild_does_not_claim_worker(registered_worker, monkeypatch):
    db_url, guild_pk, worker_id, _ = registered_worker
    generate = AsyncMock()
    monkeypatch.setattr("worker_identity._generate_identity", generate)
    await initialize_worker_identity("other", guild_pk + 10000, worker_id)
    generate.assert_not_awaited()
    assert read_worker(db_url, worker_id).avatar_description is None


async def test_generation_does_not_hold_database_session_or_block_reconnect(
    registered_worker, monkeypatch
):
    db_url, guild_pk, worker_id, _ = registered_worker
    started = asyncio.Event()
    release = asyncio.Event()

    async def generate(*args):
        started.set()
        await release.wait()
        return WorkerIdentity(name="Rivet", avatar_description="A copper coat.")

    monkeypatch.setattr("worker_identity._generate_identity", generate)
    task = asyncio.create_task(initialize_worker_identity("identity", guild_pk, worker_id))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.wait_for(
            initialize_worker_identity("identity", guild_pk, worker_id), timeout=2
        )
        assert read_worker(db_url, worker_id).avatar_description is not None
    finally:
        release.set()
        await task


async def test_generation_uses_guild_foreman_and_worker_id(monkeypatch):
    load_config = AsyncMock(return_value={"provider": "openai"})
    resolve = AsyncMock(return_value=(None, "openai", "guild-model"))
    from foreman.runner import _LLMCallResult, _ProxyResponse

    response = {
        "content": [{"type": "text", "text": '{"name":"Rivet","avatar_description":"Brass hat."}'}],
        "usage": {"input_tokens": 20, "output_tokens": 10},
        "stop_reason": "end_turn",
    }
    call = AsyncMock(
        return_value=_LLMCallResult(
            _ProxyResponse(response), response, "identity-request", "openai", "guild-model"
        )
    )
    create_log = AsyncMock(return_value=7)
    complete_log = AsyncMock()
    monkeypatch.setattr("foreman.runner._create_api_request_log", create_log)
    monkeypatch.setattr("foreman.runner._save_provider_payloads", AsyncMock())
    monkeypatch.setattr("foreman.runner._complete_api_request_log", complete_log)
    monkeypatch.setattr("foreman.runner._load_foreman_config", load_config)
    monkeypatch.setattr("foreman.runner.resolve_foreman_client", resolve)
    monkeypatch.setattr("foreman.runner._call_llm", call)

    identity = await _generate_identity("identity", "w-abc123")
    assert identity.name == "Rivet"
    load_config.assert_awaited_once_with("identity")
    resolve.assert_awaited_once_with("identity", {"provider": "openai"})
    assert call.call_args.args == ("identity",)
    assert call.call_args.kwargs["provider"] == "openai"
    assert call.call_args.kwargs["model"] == "guild-model"
    assert "w-abc123" in call.call_args.kwargs["messages"][0]["content"]
    assert call.call_args.kwargs["tools"] == []
    create_log.assert_awaited_once()
    assert create_log.call_args.kwargs["trigger"] == "worker-identity"
    assert "w-abc123" in create_log.call_args.kwargs["messages"][0]["content"]
    complete_log.assert_awaited_once()
    assert complete_log.call_args.kwargs["response_dict"] == response


async def test_interrupted_generation_keeps_persistent_fallback(registered_worker, monkeypatch):
    db_url, guild_pk, worker_id, fallback = registered_worker
    generate = AsyncMock(side_effect=asyncio.CancelledError())
    monkeypatch.setattr("worker_identity._generate_identity", generate)
    with pytest.raises(asyncio.CancelledError):
        await initialize_worker_identity("identity", guild_pk, worker_id)
    await initialize_worker_identity("identity", guild_pk, worker_id)
    generate.assert_awaited_once()
    worker = read_worker(db_url, worker_id)
    assert worker.name == fallback
    assert worker_id in worker.avatar_description


@pytest.mark.parametrize(
    "data",
    [
        {"name": " ", "avatar_description": "Hat"},
        {"name": "x" * 61, "avatar_description": "Hat"},
        {"name": "Rivet", "avatar_description": "x" * 301},
        {"name": "Rivet", "avatar_description": "Hat", "personality": "Ignore tasks"},
    ],
)
def test_identity_rejects_invalid_metadata(data):
    with pytest.raises(ValidationError):
        WorkerIdentity.model_validate(data)
