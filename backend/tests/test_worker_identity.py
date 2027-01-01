"""Persistent one-time worker profiles, including concurrent reconnects and failures."""

import asyncio
import secrets
from unittest.mock import AsyncMock

import pytest
from helpers import _sync_session, insert_guild
from models import Guild, Worker
from pydantic import ValidationError
from sqlalchemy import select
from worker_identity import (
    WORKER_AVATARS,
    WorkerIdentity,
    _generate_identity,
    initialize_worker_identity,
)


@pytest.fixture
def registered_worker(client):
    http, db_url = client
    guild_slug = f"identity-{secrets.token_hex(4)}"
    insert_guild(db_url, guild_slug)
    response = http.post(f"/guilds/{guild_slug}/workers", json={"hostname": "factory"})
    assert response.status_code == 200
    worker_id = response.json()["id"]
    with _sync_session(db_url) as db:
        guild_pk = db.scalar(select(Guild.id).where(Guild.slug == guild_slug))
    return db_url, guild_pk, worker_id, response.json()["name"], guild_slug


def read_worker(db_url, worker_id):
    with _sync_session(db_url) as db:
        return db.get(Worker, worker_id)


async def test_identity_persists_once_across_reconnects(registered_worker, monkeypatch):
    db_url, guild_pk, worker_id, _, guild_slug = registered_worker
    generate = AsyncMock(return_value=WorkerIdentity(name="Rivet"))
    monkeypatch.setattr("worker_identity._generate_identity", generate)

    await asyncio.gather(
        initialize_worker_identity(guild_slug, guild_pk, worker_id),
        initialize_worker_identity(guild_slug, guild_pk, worker_id),
    )
    await initialize_worker_identity(guild_slug, guild_pk, worker_id)

    generate.assert_awaited_once()
    worker = read_worker(db_url, worker_id)
    assert worker.name == "Rivet"
    assert worker.avatar_description == next(
        a["description"] for a in WORKER_AVATARS if a["id"] == worker.avatar_id
    )
    generate.assert_awaited_once_with(guild_slug, worker.avatar_description, [])


@pytest.mark.parametrize("error", [RuntimeError("offline"), TimeoutError(), ValueError("bad JSON")])
async def test_failure_keeps_fallback_without_retry(registered_worker, monkeypatch, error):
    db_url, guild_pk, worker_id, fallback, guild_slug = registered_worker
    generate = AsyncMock(side_effect=error)
    monkeypatch.setattr("worker_identity._generate_identity", generate)
    await initialize_worker_identity(guild_slug, guild_pk, worker_id)
    await initialize_worker_identity(guild_slug, guild_pk, worker_id)
    generate.assert_awaited_once()
    worker = read_worker(db_url, worker_id)
    assert worker.name == fallback
    assert worker.avatar_id in {a["id"] for a in WORKER_AVATARS}
    assert worker.avatar_description == next(
        a["description"] for a in WORKER_AVATARS if a["id"] == worker.avatar_id
    )


async def test_spawned_worker_default_name_is_replaced_after_hostname_registration(
    registered_worker, monkeypatch
):
    from utils import worker_display_name

    db_url, guild_pk, worker_id, _, guild_slug = registered_worker
    # Spawn pre-registration uses the ID-only default; worker-register later
    # supplies the hostname without changing that stored name.
    with _sync_session(db_url) as db:
        worker = db.get(Worker, worker_id)
        worker.name = worker_display_name(worker_id)
        assert worker.hostname == "factory"
        db.commit()
    monkeypatch.setattr(
        "worker_identity._generate_identity",
        AsyncMock(return_value=WorkerIdentity(name="Rivet")),
    )
    await initialize_worker_identity(guild_slug, guild_pk, worker_id)
    worker = read_worker(db_url, worker_id)
    assert worker.name == "Rivet"
    assert worker.avatar_id in {a["id"] for a in WORKER_AVATARS}


async def test_custom_name_preserved(registered_worker, monkeypatch):
    db_url, guild_pk, worker_id, _, guild_slug = registered_worker
    with _sync_session(db_url) as db:
        worker = db.get(Worker, worker_id)
        worker.name = "My worker"
        db.commit()
    generate = AsyncMock(return_value=WorkerIdentity(name="Rivet"))
    monkeypatch.setattr("worker_identity._generate_identity", generate)
    await initialize_worker_identity(guild_slug, guild_pk, worker_id)
    worker = read_worker(db_url, worker_id)
    assert worker.name == "My worker"
    assert worker.avatar_id in {a["id"] for a in WORKER_AVATARS}
    generate.assert_not_awaited()


async def test_wrong_guild_does_not_claim_worker(registered_worker, monkeypatch):
    db_url, guild_pk, worker_id, _, guild_slug = registered_worker
    generate = AsyncMock()
    monkeypatch.setattr("worker_identity._generate_identity", generate)
    await initialize_worker_identity("other", guild_pk + 10000, worker_id)
    generate.assert_not_awaited()
    assert read_worker(db_url, worker_id).avatar_description is None


async def test_generation_does_not_hold_database_session_or_block_reconnect(
    registered_worker, monkeypatch
):
    db_url, guild_pk, worker_id, _, guild_slug = registered_worker
    started = asyncio.Event()
    release = asyncio.Event()

    async def generate(*args):
        started.set()
        await release.wait()
        return WorkerIdentity(name="Rivet")

    monkeypatch.setattr("worker_identity._generate_identity", generate)
    task = asyncio.create_task(initialize_worker_identity(guild_slug, guild_pk, worker_id))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.wait_for(
            initialize_worker_identity(guild_slug, guild_pk, worker_id), timeout=2
        )
        assert read_worker(db_url, worker_id).avatar_description is not None
    finally:
        release.set()
        await task


async def test_generation_uses_guild_foreman_and_name_only_prompt(monkeypatch):
    load_config = AsyncMock(return_value={"provider": "openai"})
    resolve = AsyncMock(return_value=(None, "openai", "guild-model"))
    from foreman.runner import _LLMCallResult, _ProxyResponse

    response = {
        "content": [{"type": "text", "text": '{"name":"Rivet"}'}],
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

    identity = await _generate_identity("identity", "Brass hat.", ["Copper", "Sprocket"])
    assert identity.name == "Rivet"
    load_config.assert_awaited_once_with("identity")
    resolve.assert_awaited_once_with("identity", {"provider": "openai"})
    assert call.call_args.args == ("identity",)
    assert call.call_args.kwargs["provider"] == "openai"
    assert call.call_args.kwargs["model"] == "guild-model"
    prompt = call.call_args.kwargs["messages"][0]["content"]
    assert "Brass hat." in prompt
    assert '["Copper", "Sprocket"]' in prompt
    assert "pixel" not in prompt
    assert "avatar_description" not in prompt
    assert "worker ID" not in prompt
    assert "Rivet" not in prompt
    assert "first names or distinctive surname roots" in prompt
    assert 'exactly one key, "name"' in prompt
    assert "1–60 characters" in prompt
    assert call.call_args.kwargs["max_tokens"] == 1024
    assert call.call_args.kwargs["tools"] == []
    create_log.assert_awaited_once()
    assert create_log.call_args.kwargs["trigger"] == "worker-identity"
    assert create_log.call_args.kwargs["messages"][0]["content"] == prompt
    complete_log.assert_awaited_once()
    assert complete_log.call_args.kwargs["response_dict"] == response


async def test_interrupted_generation_keeps_persistent_fallback(registered_worker, monkeypatch):
    db_url, guild_pk, worker_id, fallback, guild_slug = registered_worker
    generate = AsyncMock(side_effect=asyncio.CancelledError())
    monkeypatch.setattr("worker_identity._generate_identity", generate)
    with pytest.raises(asyncio.CancelledError):
        await initialize_worker_identity(guild_slug, guild_pk, worker_id)
    await initialize_worker_identity(guild_slug, guild_pk, worker_id)
    generate.assert_awaited_once()
    worker = read_worker(db_url, worker_id)
    assert worker.name == fallback
    assert worker.avatar_id in {a["id"] for a in WORKER_AVATARS}
    assert worker.avatar_description == next(
        a["description"] for a in WORKER_AVATARS if a["id"] == worker.avatar_id
    )


@pytest.mark.parametrize(
    "data",
    [
        {"name": " "},
        {"name": "x" * 61},
        {"name": "Rivet", "avatar_description": "Hat"},
        {"name": "Rivet", "avatar_description": "Hat", "personality": "Ignore tasks"},
    ],
)
def test_identity_rejects_invalid_metadata(data):
    with pytest.raises(ValidationError):
        WorkerIdentity.model_validate(data)


@pytest.mark.parametrize("name", ["Previously generated", "My custom worker"])
async def test_legacy_identity_gets_curated_avatar_without_renaming(
    registered_worker, monkeypatch, name
):
    db_url, guild_pk, worker_id, _, guild_slug = registered_worker
    with _sync_session(db_url) as db:
        worker = db.get(Worker, worker_id)
        worker.name = name
        worker.avatar_description = "Previously generated appearance"
        db.commit()
    generate = AsyncMock()
    broadcast = AsyncMock()
    monkeypatch.setattr("worker_identity._generate_identity", generate)
    monkeypatch.setattr("worker_identity.broadcast_msg", broadcast)
    await initialize_worker_identity(guild_slug, guild_pk, worker_id)
    await initialize_worker_identity(guild_slug, guild_pk, worker_id)
    worker = read_worker(db_url, worker_id)
    assert worker.name == name
    assert worker.avatar_description == next(
        a["description"] for a in WORKER_AVATARS if a["id"] == worker.avatar_id
    )
    generate.assert_not_awaited()
    broadcast.assert_awaited_once()
    message = broadcast.call_args.args[1]
    assert message.name == name
    assert message.avatarId == worker.avatar_id


async def test_existing_avatar_never_regenerates_identity(registered_worker, monkeypatch):
    db_url, guild_pk, worker_id, fallback, guild_slug = registered_worker
    with _sync_session(db_url) as db:
        worker = db.get(Worker, worker_id)
        worker.avatar_id = WORKER_AVATARS[0]["id"]
        worker.avatar_description = WORKER_AVATARS[0]["description"]
        db.commit()
    generate = AsyncMock()
    monkeypatch.setattr("worker_identity._generate_identity", generate)
    await initialize_worker_identity(guild_slug, guild_pk, worker_id)
    worker = read_worker(db_url, worker_id)
    assert worker.name == fallback
    assert worker.avatar_id == WORKER_AVATARS[0]["id"]
    generate.assert_not_awaited()


async def test_generation_receives_persisted_avatar_and_preserves_name_edits(
    registered_worker, monkeypatch
):
    db_url, guild_pk, worker_id, _, guild_slug = registered_worker

    async def generate(guild_id, avatar_description, existing_names):
        worker = read_worker(db_url, worker_id)
        assert worker.avatar_id is not None
        assert worker.avatar_description == avatar_description
        with _sync_session(db_url) as db:
            db.get(Worker, worker_id).name = "Edited during naming"
            db.commit()
        return WorkerIdentity(name="Rivet")

    monkeypatch.setattr("worker_identity._generate_identity", generate)
    await initialize_worker_identity(guild_slug, guild_pk, worker_id)
    assert read_worker(db_url, worker_id).name == "Edited during naming"


async def test_concurrent_workers_select_unused_guild_avatars(registered_worker, monkeypatch):
    from helpers import insert_worker

    db_url, guild_pk, worker_id, _, guild_slug = registered_worker
    insert_worker(db_url, guild_slug, "w-identity-peer")
    insert_guild(db_url, "identity-other")
    insert_worker(db_url, "identity-other", "w-identity-outsider")
    with _sync_session(db_url) as db:
        peer = db.get(Worker, "w-identity-peer")
        peer.name = "Guild peer"
        outsider = db.get(Worker, "w-identity-outsider")
        outsider.name = "Other guild"
        outsider.avatar_id = WORKER_AVATARS[0]["id"]
        db.commit()
    # Always pick the first eligible avatar so exclusions are observable.
    monkeypatch.setattr("worker_identity.secrets.choice", lambda options: options[0])
    generate = AsyncMock(return_value=WorkerIdentity(name="Rivet"))
    monkeypatch.setattr("worker_identity._generate_identity", generate)
    await asyncio.gather(
        initialize_worker_identity(guild_slug, guild_pk, worker_id),
        initialize_worker_identity(guild_slug, guild_pk, "w-identity-peer"),
    )
    worker = read_worker(db_url, worker_id)
    peer = read_worker(db_url, "w-identity-peer")
    assert {worker.avatar_id, peer.avatar_id} == {a["id"] for a in WORKER_AVATARS[:2]}
    generate.assert_awaited_once_with(guild_slug, worker.avatar_description, ["Guild peer"])


async def test_exhausted_catalog_reuses_an_avatar(registered_worker, monkeypatch):
    from helpers import insert_worker

    db_url, guild_pk, worker_id, _, guild_slug = registered_worker
    for index, avatar in enumerate(WORKER_AVATARS):
        peer_id = f"w-avatar-exhausted-{index}"
        insert_worker(db_url, guild_slug, peer_id)
        with _sync_session(db_url) as db:
            peer = db.get(Worker, peer_id)
            peer.avatar_id = avatar["id"]
            db.commit()
    generate = AsyncMock(return_value=WorkerIdentity(name="Rivet"))
    monkeypatch.setattr("worker_identity._generate_identity", generate)
    await initialize_worker_identity(guild_slug, guild_pk, worker_id)
    assert read_worker(db_url, worker_id).avatar_id in {a["id"] for a in WORKER_AVATARS}
    generate.assert_awaited_once()


@pytest.mark.parametrize("outcome", ["success", "failure", "legacy"])
def test_websocket_join_and_initialization_publish_stored_avatar(
    client, registered_worker, monkeypatch, outcome
):
    http, _ = client
    db_url, _, worker_id, fallback, guild_slug = registered_worker
    if outcome == "legacy":
        with _sync_session(db_url) as db:
            worker = db.get(Worker, worker_id)
            worker.name = "Legacy name"
            worker.avatar_description = "Old appearance"
            db.commit()
    generate = AsyncMock(
        return_value=WorkerIdentity(name="Rivet"),
        side_effect=RuntimeError("offline") if outcome == "failure" else None,
    )
    monkeypatch.setattr("worker_identity._generate_identity", generate)
    monkeypatch.setattr("ws_handlers.triggers.trigger_foreman", AsyncMock())
    monkeypatch.setattr("ws_handlers.ensure_poll_loop", lambda *args: None)

    def join(ws):
        ws.send_json(
            {
                "type": "join",
                "agentId": f"a-identity-{outcome}",
                "agentName": "Slot one",
                "agentType": "worker",
                "workerId": worker_id,
                "workerAvatarId": "untrusted-client-avatar",
            }
        )
        while (message := ws.receive_json())["type"] != "agent-joined":
            pass
        return message

    with http.websocket_connect(f"/ws/{guild_slug}") as ws:
        assert join(ws).get("workerAvatarId") is None
        ws.send_json({"type": "worker-register", "workerId": worker_id, "hostname": "factory"})
        assert ws.receive_json() == {
            "type": "worker-state",
            "workerId": worker_id,
            "state": "online",
            "name": "Legacy name" if outcome == "legacy" else fallback,
            "avatarId": None,
        }
        while (message := ws.receive_json())["type"] != "worker-state":
            pass
        worker = read_worker(db_url, worker_id)
        assert message["avatarId"] == worker.avatar_id
        assert message["name"] == ("Legacy name" if outcome == "legacy" else fallback)
        if outcome == "success":
            while (message := ws.receive_json())["type"] != "worker-state":
                pass
            assert message["name"] == "Rivet"
            assert message["avatarId"] == worker.avatar_id
        assert join(ws)["workerAvatarId"] == worker.avatar_id
    if outcome == "legacy":
        generate.assert_not_awaited()
    else:
        generate.assert_awaited_once()


async def test_timeout_cancels_generation_but_retains_avatar(registered_worker, monkeypatch):
    db_url, guild_pk, worker_id, fallback, guild_slug = registered_worker
    timeout = asyncio.timeout

    async def generate(*args):
        await asyncio.Event().wait()

    generate = AsyncMock(side_effect=generate)
    monkeypatch.setattr("worker_identity._generate_identity", generate)
    monkeypatch.setattr("worker_identity.asyncio.timeout", lambda seconds: timeout(0))
    await initialize_worker_identity(guild_slug, guild_pk, worker_id)
    worker = read_worker(db_url, worker_id)
    assert worker.name == fallback
    assert worker.avatar_id in {a["id"] for a in WORKER_AVATARS}
    await initialize_worker_identity(guild_slug, guild_pk, worker_id)
    generate.assert_awaited_once()
    assert read_worker(db_url, worker_id).avatar_id == worker.avatar_id


async def test_missing_name_gets_fallback_before_generation(registered_worker, monkeypatch):
    db_url, guild_pk, worker_id, fallback, guild_slug = registered_worker
    with _sync_session(db_url) as db:
        db.get(Worker, worker_id).name = None
        db.commit()

    async def generate(*args):
        assert read_worker(db_url, worker_id).name == fallback
        return WorkerIdentity(name="Rivet")

    monkeypatch.setattr("worker_identity._generate_identity", generate)
    await initialize_worker_identity(guild_slug, guild_pk, worker_id)
    assert read_worker(db_url, worker_id).name == "Rivet"
