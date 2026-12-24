"""One-time worker profiles; descriptive metadata only, never task instructions."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from pathlib import Path

from database import get_db
from events import broadcast_msg
from models import Guild, Worker
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import update
from sqlmodel import col, select
from utils import worker_display_name
from ws_types import WorkerStateMsg

logger = logging.getLogger(__name__)

WORKER_AVATARS = json.loads(Path(__file__).with_name("worker_avatars.json").read_text())


class WorkerIdentity(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str = Field(min_length=1, max_length=60)


async def _generate_identity(
    guild_id: str, avatar_description: str, existing_names: list[str]
) -> WorkerIdentity:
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
        max_tokens=1024,
        system_blocks=[],
        messages=[
            {
                "role": "user",
                "content": (
                    "Choose a friendly name for a worker with this appearance: "
                    f"{avatar_description}\n"
                    "Avoid reusing first names or distinctive surname roots from existing "
                    f"worker names in this guild: {json.dumps(existing_names)}.\n"
                    'Return only a JSON object with exactly one key, "name", a string of '
                    "1–60 characters. No Markdown or other fields."
                ),
            }
        ],
        tools=[],
    )
    return WorkerIdentity.model_validate_json(result.content[0].text)


async def initialize_worker_identity(guild_id: str, guild_pk: int, worker_id: str) -> None:
    async with await get_db() as db:
        # Serialize guild selections so concurrent workers use unused avatars first.
        await db.exec(select(Guild.id).where(col(Guild.id) == guild_pk).with_for_update())
        worker = (
            await db.exec(
                select(Worker)
                .where(col(Worker.id) == worker_id, col(Worker.guild_id) == guild_pk)
                .with_for_update()
            )
        ).one_or_none()
        if worker is None or worker.avatar_id is not None:
            return
        legacy_identity = worker.avatar_description is not None
        original_name = worker.name
        fallback_name = worker_display_name(worker_id, worker.hostname)
        roster = (
            await db.exec(
                select(Worker.avatar_id, Worker.name).where(
                    col(Worker.guild_id) == guild_pk, col(Worker.id) != worker_id
                )
            )
        ).all()
        used_ids = {row.avatar_id for row in roster}
        existing_names = [row.name for row in roster if row.name]
        avatar = secrets.choice(
            [avatar for avatar in WORKER_AVATARS if avatar["id"] not in used_ids] or WORKER_AVATARS
        )
        claimed = await db.exec(
            update(Worker)
            .where(
                col(Worker.id) == worker_id,
                col(Worker.guild_id) == guild_pk,
                col(Worker.avatar_id).is_(None),
            )
            .values(
                avatar_id=avatar["id"],
                avatar_description=avatar["description"],
                name=original_name or fallback_name,
            )
            .returning(col(Worker.id))
        )
        if claimed.one_or_none() is None:
            return
        # Persist the selection before the model call, including failed/cancelled attempts.
        await db.commit()
        state = worker.state

    await broadcast_msg(
        guild_id,
        WorkerStateMsg(
            workerId=worker_id,
            state=state,
            name=original_name or fallback_name,
            avatarId=avatar["id"],
        ),
    )
    if legacy_identity or original_name not in (
        None,
        "",
        fallback_name,
        worker_display_name(worker_id),
    ):
        return

    try:
        async with asyncio.timeout(30):
            identity = await _generate_identity(guild_id, avatar["description"], existing_names)
    except Exception:
        logger.warning(
            "Worker %s identity generation failed; keeping fallback", worker_id, exc_info=True
        )
        return

    async with await get_db() as db:
        # Preserve user edits made during generation.
        await db.exec(
            update(Worker)
            .where(
                col(Worker.id) == worker_id,
                col(Worker.guild_id) == guild_pk,
                col(Worker.avatar_id) == avatar["id"],
                col(Worker.name) == (original_name or fallback_name),
            )
            .values(name=identity.name)
        )
        await db.commit()
        worker = (
            await db.exec(
                select(Worker).where(col(Worker.id) == worker_id, col(Worker.guild_id) == guild_pk)
            )
        ).one_or_none()
        if worker is not None:
            message = WorkerStateMsg(
                workerId=worker_id, state=worker.state, name=worker.name, avatarId=worker.avatar_id
            )
        else:
            return
    await broadcast_msg(guild_id, message)
