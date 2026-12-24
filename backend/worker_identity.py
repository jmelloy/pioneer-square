"""One-time worker profiles; descriptive metadata only, never task instructions."""

from __future__ import annotations

import asyncio
import logging

from database import get_db
from models import Worker
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import update
from sqlmodel import col, select
from utils import worker_display_name

logger = logging.getLogger(__name__)


class WorkerIdentity(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str = Field(min_length=1, max_length=60)
    avatar_description: str = Field(min_length=1, max_length=300)


async def _generate_identity(guild_id: str, worker_id: str) -> WorkerIdentity:
    from foreman.runner import RealLLM, _load_foreman_config, resolve_foreman_client

    config = await _load_foreman_config(guild_id)
    client, provider, model = await resolve_foreman_client(guild_id, config)
    llm = RealLLM(
        guild_id=guild_id,
        task_id=None,
        user_id=None,
        trigger="worker-identity",
        client=client,
        provider=provider,
        model=model,
    )
    result = await llm.call(
        max_tokens=256,
        system_blocks=[],
        messages=[
            {
                "role": "user",
                "content": (
                    f"Choose a friendly worker identity using worker ID {worker_id} as context. "
                    "Return only JSON with name (1-60 characters) and avatar_description "
                    "(1-300 characters), a concise visual description for a pixel-art "
                    "steampunk factory worker. No personality, instructions, or image URLs."
                ),
            }
        ],
        tools=[],
    )
    return WorkerIdentity.model_validate_json(result.content[0].text)


async def initialize_worker_identity(guild_id: str, guild_pk: int, worker_id: str) -> None:
    # Commit the fallback before calling the model: reconnects, concurrent backend
    # processes, and interrupted calls must not generate another identity.
    fallback_avatar = f"A brass factory automaton with a badge marked {worker_id}."
    async with await get_db() as db:
        claimed = await db.exec(
            update(Worker)
            .where(
                col(Worker.id) == worker_id,
                col(Worker.guild_id) == guild_pk,
                col(Worker.avatar_description).is_(None),
            )
            .values(avatar_description=fallback_avatar)
            .returning(col(Worker.id))
        )
        if claimed.one_or_none() is None:
            return
        worker = (await db.exec(select(Worker).where(col(Worker.id) == worker_id))).one()
        original_name = worker.name
        fallback_name = worker_display_name(worker_id, worker.hostname)
        if not original_name:
            worker.name = fallback_name
            db.add(worker)
        await db.commit()

    try:
        async with asyncio.timeout(30):
            identity = await _generate_identity(guild_id, worker_id)
    except Exception:
        logger.warning(
            "Worker %s identity generation failed; keeping fallback", worker_id, exc_info=True
        )
        return

    async with await get_db() as db:
        values = {"avatar_description": identity.avatar_description}
        # Preserve user-supplied names and any edits made during generation.
        if not original_name or original_name in (
            fallback_name,
            worker_display_name(worker_id),
        ):
            values["name"] = identity.name
        await db.exec(
            update(Worker)
            .where(
                col(Worker.id) == worker_id,
                col(Worker.guild_id) == guild_pk,
                col(Worker.avatar_description) == fallback_avatar,
                col(Worker.name) == (original_name or fallback_name),
            )
            .values(**values)
        )
        await db.commit()
