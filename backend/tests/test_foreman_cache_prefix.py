"""Replay state snapshots through real persistence so later wake-ups keep the cached prefix."""

import json

from foreman.history import ConversationHistory
from foreman.journal import ForemanReply, TurnJournal
from foreman.ports import SystemClock
from foreman.providers.bedrock import anthropic_messages_to_converse
from foreman.run import ForemanRun, RunConfig
from helpers import _sync_session, insert_conversation, insert_guild
from models import ForemanTurn, Guild, Message
from sqlmodel import select
from test_foreman_run import FakeLLM, ScriptedToolExecutor, _text_block, _tool_use_block
from test_turn_journal import _InlineScheduler, _RecordingEvents


class UnloggedLLM(FakeLLM):
    async def call(self, **kwargs):
        result = await super().call(**kwargs)
        result.api_log_id = None
        return result


async def test_state_snapshots_keep_the_wire_prefix_and_stop_without_discarding_memory(
    client, monkeypatch
):
    _, db_url = client
    guild = "cache-prefix"
    insert_guild(db_url, guild)
    conversation = insert_conversation(db_url, guild, "owner")
    with _sync_session(db_url) as db:
        guild_pk = db.scalar(select(Guild.id).where(Guild.slug == guild))
    journal = TurnJournal(
        guild_id=guild,
        guild_pk=guild_pk,
        user_id="owner",
        reply=ForemanReply(
            guild_id=guild,
            user_id="owner",
            conversation_id=conversation,
            task_id=None,
            discord_task_id=None,
            discord_channel_id=None,
        ),
        events=_RecordingEvents(),
        scheduler=_InlineScheduler(),
        clock=SystemClock(),
    )
    cfg = RunConfig(guild, "owner", None, "chat", 5, conversation_id=conversation)
    tools = ScriptedToolExecutor(
        {"tool-1": {"type": "tool_result", "tool_use_id": "tool-1", "content": "Task is working"}}
    )
    llm = UnloggedLLM(
        [
            [_tool_use_block("get_task_status", "tool-1", {})],
            [_text_block("First reply")],
            [_text_block("Second reply")],
            [_text_block("Third reply")],
        ]
    )
    first_state = "<state>Current UTC time: 12:00. Worker w-1 is idle.</state>"
    second_state = "<state>Current UTC time: 12:01. Worker w-1 is working.</state>"
    third_state = "<state>Current UTC time: 12:02. Worker w-1 is offline.</state>"

    def new_run():
        return ForemanRun(cfg, llm=llm, tools=tools, journal=journal, history=ConversationHistory())

    await new_run().execute(
        "First question", system_blocks=[], state_preamble=first_state, audit_system="sys"
    )
    assert len(llm.calls) == 2
    _, previous_wire = anthropic_messages_to_converse([], llm.calls[-1]["messages"])
    await new_run().execute(
        "Second question", system_blocks=[], state_preamble=second_state, audit_system="sys"
    )
    _, next_wire = anthropic_messages_to_converse([], llm.calls[-1]["messages"])
    assert next_wire[: len(previous_wire)] == previous_wire
    assert next_wire[-1]["content"][0]["text"] == second_state
    assert next_wire[0]["content"][0]["text"] == first_state

    with _sync_session(db_url) as db:
        human_turns = db.scalars(
            select(ForemanTurn)
            .where(
                ForemanTurn.conversation_id == conversation,
                ForemanTurn.role == "user",
                ForemanTurn.is_tool_response == 0,
            )
            .order_by(ForemanTurn.id)
        ).all()
        assert json.loads(human_turns[0].content_json) == [
            {"type": "text", "text": first_state},
            {"type": "text", "text": "First question"},
        ]
        assert json.loads(human_turns[1].content_json)[0]["text"] == second_state
        messages = db.scalars(select(Message).where(Message.conversation_id == conversation)).all()
        assert all("<state>" not in message.content for message in messages)

    monkeypatch.setattr("foreman.run.FOREMAN_CONTEXT_TOKEN_BUDGET", 1)
    previous_call_count = len(llm.calls)
    await new_run().execute(
        "Third question", system_blocks=[], state_preamble=third_state, audit_system="sys"
    )
    assert len(llm.calls) == previous_call_count
    with _sync_session(db_url) as db:
        messages = db.scalars(select(Message).where(Message.conversation_id == conversation)).all()
        assert any("Foreman stopped" in message.content for message in messages)
