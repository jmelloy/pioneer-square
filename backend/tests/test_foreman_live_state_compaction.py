"""A later tool round must not summarize away the current instruction/live state."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from foreman.checkpoints import CheckpointError, prepare_checkpoint, read_checkpoint
from foreman.history import ConversationHistory
from helpers import _sync_session
from models import ForemanTurn
from test_foreman_checkpoints import publish, seed


@pytest.mark.parametrize("result_chars", [600, 2000], ids=["fits-above-target", "cannot-fit"])
async def test_active_instruction_and_state_are_pinned_across_many_tool_batches(
    client, monkeypatch, result_chars
):
    _, db_url = client
    guild = f"auto-live-state-{result_chars}"
    conversation, old = seed(db_url, guild, count=24)
    with _sync_session(db_url) as db:
        for row in old:
            row.created_at = datetime.now(UTC) - timedelta(hours=2)
            db.merge(row)
        db.commit()
    live = [
        {"type": "text", "text": "<state>latest authoritative state: worker offline</state>"},
        {"type": "text", "text": "Keep the deployment paused; only inspect."},
    ]
    with _sync_session(db_url) as db:

        def turn(role, content, **kwargs):
            row = ForemanTurn(
                guild_id=old[0].guild_id,
                conversation_id=conversation,
                user_id="owner",
                role=role,
                content_json=json.dumps(content),
                created_at=datetime.now(UTC) - timedelta(hours=1),
                **kwargs,
            )
            db.add(row)
            db.flush()
            return row

        initiating = turn("user", live)
        active = [initiating]
        for index in range(4):
            tool_id = f"tool-{index}"
            use = turn(
                "assistant", [{"type": "tool_use", "id": tool_id, "name": "read", "input": {}}]
            )
            result = turn(
                "user",
                [{"type": "tool_result", "tool_use_id": tool_id, "content": "r" * result_chars}],
                is_tool_response=1,
                parent_id=use.id,
            )
            active.extend([use, result])
        db.commit()

    async def generate(guild_id, conversation_id, *, cutoff_id):
        assert cutoff_id < initiating.id
        source = await prepare_checkpoint(guild_id, conversation_id, cutoff_id=cutoff_id)
        return await publish(guild_id, source)

    builder = AsyncMock(side_effect=generate)
    monkeypatch.setattr("foreman.history.generate_checkpoint", builder)
    if result_chars == 2000:
        with pytest.raises(CheckpointError, match="exceeds"):
            await ConversationHistory().load_for_llm(
                guild, "owner", conversation, token_budget=1500
            )
        builder.assert_awaited_once()
    else:
        loaded = await ConversationHistory().load_for_llm(
            guild, "owner", conversation, token_budget=1500
        )
        builder.assert_awaited_once()
        context = await read_checkpoint(guild, conversation)
        assert context.checkpoint.source_end_id < initiating.id
        assert [row.id for row in context.suffix] == [row.id for row in active]
        assert loaded[1]["content"] == live
        assert loaded[1:] == [
            {"role": row.role, "content": json.loads(row.content_json)} for row in active
        ]
