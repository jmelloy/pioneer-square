"""Regression coverage for inline images bloating conversation history."""

import base64
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import artifact_service
import pytest
from message_artifacts import externalize_images, message_payloads
from models import Message, TaskLog

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 1000000
DATA = base64.b64encode(PNG).decode()
IMAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": DATA}}


@pytest.fixture
def storage(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://pioneer.example/")
    store = AsyncMock(
        return_value=artifact_service.StoredObject(
            "image-id",
            "artifacts/image.png",
            "https://example.com/image.png",
            "image/png",
            len(PNG),
        )
    )
    monkeypatch.setattr(artifact_service, "store", store)
    return store


async def test_claude_image_summary_and_detail_become_links(storage):
    db = MagicMock()
    output = json.dumps([{"type": "text", "text": "Screenshot"}, IMAGE])
    payload, complete = await externalize_images(
        {"line": f"  → {output}", "detail": {"toolType": "tool_result", "output": output}},
        db,
        "guild",
        1,
        "t-1",
    )
    assert complete
    assert DATA not in json.dumps(payload)
    assert len(json.dumps(payload)) < 2000
    assert "https://pioneer.example/api/artifacts/image-id/public" in payload["line"]
    assert "Screenshot" in payload["detail"]["output"]
    storage.assert_awaited_once_with(PNG, "image/png", "guild", "t-1")
    artifact = db.add.call_args.args[0]
    assert artifact.guild_id == 1
    assert artifact.created_at is not None


async def test_pi_structured_images_and_data_urls_become_links(storage):
    payload, complete = await externalize_images(
        {
            "event": {"content": [{"type": "image", "data": DATA, "mimeType": "image/png"}]},
            "text": f"![shot](data:image/png;base64,{DATA})",
        },
        MagicMock(),
        "guild",
        1,
        None,
    )
    assert complete
    assert DATA not in json.dumps(payload)
    assert payload["text"] == "[image](https://pioneer.example/api/artifacts/image-id/public)"
    storage.assert_awaited_once()


async def test_history_migrates_once_and_keeps_image_out_of_raw_meta(storage):
    db = MagicMock()
    db.commit = AsyncMock()
    message = Message(
        id="00000000000000000000000001",
        guild_id=1,
        content="Screenshot",
        from_agent="worker",
        to_agent="user",
        meta=json.dumps({"detail": {"output": json.dumps([IMAGE])}}),
    )
    result = await message_payloads([message], db, "guild", 1)
    assert DATA not in json.dumps(result)
    assert "https://pioneer.example/api/artifacts/image-id/public" in message.meta
    await message_payloads([message], db, "guild", 1)
    storage.assert_awaited_once()


async def test_storage_failure_preserves_historical_bytes(storage):
    storage.side_effect = artifact_service.ArtifactError("Storage unavailable", 503)
    db = MagicMock()
    db.commit = AsyncMock()
    original = json.dumps([IMAGE])
    message = Message(
        id="00000000000000000000000001",
        guild_id=1,
        content=original,
        from_agent="worker",
        to_agent="user",
    )
    result = await message_payloads([message], db, "guild", 1)
    assert DATA not in json.dumps(result)
    assert "image unavailable" in result[0]["content"]
    assert message.content == original


@pytest.mark.parametrize("data", ["not valid base64!", "A" * (14 * 1024 * 1024)])
async def test_invalid_and_oversized_images_do_not_reach_storage(storage, data):
    payload, complete = await externalize_images(
        {"image": {"type": "image", "data": data, "mimeType": "image/png"}},
        MagicMock(),
        "guild",
        1,
        None,
    )
    assert not complete
    assert payload["image"]["text"] == "[image unavailable]"
    storage.assert_not_awaited()


async def test_terminal_handler_persists_and_broadcasts_links(storage, monkeypatch):
    import ws_handlers
    from ws_types import TerminalOutputMsg

    broadcast = AsyncMock()
    monkeypatch.setattr(ws_handlers, "broadcast_msg", broadcast)
    db = MagicMock()
    db.commit = AsyncMock()
    ctx = SimpleNamespace(db=db, guild_id="guild", guild_pk=1)
    await ws_handlers.handle_terminal_output(
        ctx,
        TerminalOutputMsg(
            workerId="w-1",
            line=json.dumps([IMAGE]),
            detail={"output": json.dumps([IMAGE])},
            level="debug",
        ),
    )
    log = db.add.call_args.args[0]
    assert DATA not in log.line
    assert DATA not in log.data
    sent = broadcast.call_args.args[1]
    assert "https://pioneer.example/api/artifacts/image-id/public" in sent.line
    assert DATA not in sent.model_dump_json()
    db.commit.assert_awaited_once()


async def test_conversation_route_returns_links_for_legacy_images(storage, monkeypatch):
    from routes import conversations

    monkeypatch.setattr(
        conversations,
        "_get_conversation_in_guild",
        AsyncMock(return_value=SimpleNamespace(id=1, guild_id=1)),
    )
    db = MagicMock()
    db.commit = AsyncMock()
    message = Message(
        id="00000000000000000000000001",
        guild_id=1,
        content=json.dumps([IMAGE]),
        created_at=datetime.now(UTC),
    )
    result = MagicMock()
    result.all.return_value = [message]
    logs = MagicMock()
    logs.all.return_value = []
    db.exec = AsyncMock(side_effect=[result, logs])
    payload = await conversations.list_conversation_messages("guild", 1, "user", db)
    assert DATA not in json.dumps(payload, default=str)
    assert (
        "https://pioneer.example/api/artifacts/image-id/public" in payload["messages"][0]["content"]
    )
    assert "https://pioneer.example/api/artifacts/image-id/public" in message.content


async def test_plain_text_is_unchanged(storage):
    original = {"line": "Hello", "detail": {"output": "normal text"}}
    payload, complete = await externalize_images(original, MagicMock(), "guild", 1, None)
    assert complete
    assert payload == original
    storage.assert_not_awaited()


@pytest.mark.parametrize("failed", [False, True])
async def test_task_log_history_externalizes_images_without_losing_recoverable_bytes(
    storage, failed
):
    if failed:
        storage.side_effect = artifact_service.ArtifactError("Storage unavailable", 503)
    db = MagicMock()
    db.commit = AsyncMock()
    original = json.dumps([IMAGE])
    log = TaskLog(
        id="00000000000000000000000007",
        task_id="t-image",
        timestamp=datetime.now(UTC),
        line=original,
        data=json.dumps({"output": original}),
        agent_id="a-image",
        level="claude",
    )
    payload = (await message_payloads([log], db, "guild", 1, conversation_id=42))[0]
    assert payload["id"] == "log:00000000000000000000000007"
    assert payload["conversationId"] == 42
    assert payload["taskId"] == "t-image"
    assert payload["from_agent"] == "a-image"
    assert DATA not in json.dumps(payload, default=str)
    if failed:
        assert log.line == original
        assert DATA in log.data
    else:
        assert DATA not in log.line
        assert DATA not in log.data
        await message_payloads([log], db, "guild", 1, conversation_id=42)
        storage.assert_awaited_once()


async def test_task_log_history_tolerates_malformed_detail(storage):
    db = MagicMock()
    db.commit = AsyncMock()
    log = TaskLog(
        id="00000000000000000000000008", timestamp=datetime.now(UTC), line="Output", data="{broken"
    )
    payload = (await message_payloads([log], db, "guild", 1, conversation_id=42))[0]
    assert payload["detail"] is None
    assert payload["from_agent"] == "worker"
    assert log.data == "{broken"
