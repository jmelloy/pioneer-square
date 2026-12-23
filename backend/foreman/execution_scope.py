"""Opt-in execution boundaries; an actor is never an execution key."""

from __future__ import annotations

import os
from dataclasses import dataclass

from auth_deps import ensure_membership_by_pk, get_guild_pk
from database import get_db
from models import Conversation, ConversationTask, Task, task_conversation_id
from sqlmodel import col, select


def scope_routing_enabled() -> bool:
    return os.getenv("FOREMAN_SCOPE_ROUTING_ENABLED", "").lower() == "true"


@dataclass(frozen=True)
class ExecutionScope:
    guild_id: str
    conversation_id: int | None

    @property
    def lock_key(self) -> tuple[str, tuple[str, int | None]]:
        kind = "conversation" if self.conversation_id is not None else "guild"
        return self.guild_id, (kind, self.conversation_id)


async def resolve_execution_scope(
    guild_id: str,
    *,
    conversation_id: int | None,
    task_id: str | None,
    user_id: str | None,
    is_human: bool,
    trigger: str | None,
) -> ExecutionScope:
    """Validate a pinned scope before enqueueing, without latest-user fallback.

    Automated callers retain their existing delegated actor; resolving memory
    does not grant that actor permissions or replace it with a conversation owner.
    """
    db = await get_db()
    try:
        guild_pk = await get_guild_pk(db, guild_id)
        if guild_pk is None:
            raise ValueError("Unknown Foreman guild")
        if task_id is not None:
            task = await db.get(Task, task_id)
            if task is None or task.guild_id != guild_pk:
                raise ValueError("Foreman task does not belong to guild")
            if conversation_id is None:
                conversation_id = (
                    await db.exec(select(task_conversation_id()).where(col(Task.id) == task_id))
                ).first()
            else:
                attachment = await db.exec(
                    select(ConversationTask).where(
                        ConversationTask.task_id == task_id,
                        ConversationTask.conversation_id == conversation_id,
                    )
                )
                if attachment.first() is None:
                    raise ValueError("Foreman task is not attached to conversation")
            if conversation_id is None:
                raise ValueError("Foreman task needs conversation binding repair")

        if conversation_id is None:
            if trigger not in {"periodic-check", "worker-online", "worker-offline"}:
                raise ValueError("Foreman work requires an explicit conversation")
            if is_human:
                raise ValueError("Human maintenance routing needs an explicit policy")
        else:
            conversation = await db.get(Conversation, conversation_id)
            if conversation is None or conversation.guild_id != guild_pk:
                raise ValueError("Foreman conversation does not belong to guild")
            if is_human:
                if not user_id:
                    raise ValueError("Foreman human request needs an authenticated actor")
                await ensure_membership_by_pk(db, guild_pk, user_id)
                # Task follow-ups already authorize guild members, not only conversation owners.
                member_followup = trigger == "user-followup" and task_id is not None
                if (
                    not member_followup
                    and conversation.user_id is not None
                    and conversation.user_id != user_id
                ):
                    raise ValueError("Foreman conversation is owned by another actor")
        return ExecutionScope(guild_id, conversation_id)
    finally:
        await db.close()
