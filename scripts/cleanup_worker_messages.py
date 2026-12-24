#!/usr/bin/env python3
"""Remove only worker Messages guaranteed to be replaced by conversation TaskLogs.

Requires #1804 deployed and DATABASE_URL. Back up first; see
docs/cleanup_worker_messages.md. Dry-run by default:
    python scripts/cleanup_worker_messages.py [--guild <slug>] [--apply]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from conversation_activity import CONVERSATION_ACTIVITY_LEVELS  # noqa: E402
from database import AsyncSessionLocal  # noqa: E402
from models import (  # noqa: E402
    Conversation,
    ExternalA2ARequest,
    Guild,
    Message,
    Task,
    TaskLog,
    task_conversation_id,
)
from sqlalchemy import delete, func, text  # noqa: E402
from sqlmodel import col, select  # noqa: E402

_BATCH_SIZE = 100


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("ambiguous JSON")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError("non-JSON constant")


def _json(raw):
    return json.loads(raw, object_pairs_hook=_object, parse_constant=_invalid_constant)


def _same_metadata(message: Message, log: TaskLog) -> bool:
    try:
        meta = _json(message.meta) if message.meta is not None else {}
        detail = _json(log.data) if log.data is not None else None
        if not isinstance(meta, dict) or set(meta) - {
            "detail",
            "level",
            "authorName",
            "authorAvatar",
        }:
            return False
        if meta.get("authorName") is not None or meta.get("authorAvatar") is not None:
            return False
        if detail is not None and not isinstance(detail, dict):
            return False
        # Canonical JSON distinguishes true from 1; duplicate keys/NaN are rejected.
        return meta.get("level") == log.level and json.dumps(
            meta.get("detail"), sort_keys=True, allow_nan=False
        ) == json.dumps(detail, sort_keys=True, allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        return False


async def _replacement(db, message: Message) -> TaskLog | None:
    owner = (
        await db.exec(
            select(Task.id)
            .join(Conversation, col(Conversation.id) == message.conversation_id)
            .where(
                col(Task.id) == message.task_id,
                col(Task.guild_id) == message.guild_id,
                col(Conversation.guild_id) == message.guild_id,
                task_conversation_id() == message.conversation_id,
            )
        )
    ).one_or_none()
    if owner is None:
        return None
    sender = func.coalesce(
        func.nullif(col(TaskLog.agent_id), ""), func.nullif(col(TaskLog.worker_id), ""), "worker"
    )
    logs = (
        await db.exec(
            select(TaskLog)
            .where(
                col(TaskLog.task_id) == message.task_id,
                col(TaskLog.timestamp) == message.created_at,
                sender == message.from_agent,
                col(TaskLog.level).is_(None)
                | col(TaskLog.level).in_(CONVERSATION_ACTIVITY_LEVELS - {None}),
                func.btrim(col(TaskLog.line), " \t\n\r\v\f") != "",
            )
            .limit(2)
        )
    ).all()
    # More than one projection could become visible when this Message is removed.
    if len(logs) != 1 or logs[0].line != message.content or not _same_metadata(message, logs[0]):
        return None
    log = logs[0]
    suppressors = (
        await db.exec(
            select(Message.id)
            .where(
                col(Message.guild_id) == message.guild_id,
                col(Message.conversation_id) == message.conversation_id,
                col(Message.task_id) == message.task_id,
                col(Message.created_at) == message.created_at,
                col(Message.message_type) == "activity",
                (
                    (col(Message.source) == "worker")
                    & (col(Message.from_agent) == message.from_agent)
                )
                | (
                    (col(Message.source) == "api")
                    & log.line.startswith("Artifact: ")
                    & (col(Message.content) == log.line)
                ),
            )
            .limit(2)
        )
    ).all()
    if list(suppressors) != [message.id]:
        return None
    referenced = (
        await db.exec(
            select(ExternalA2ARequest.id)
            .where(col(ExternalA2ARequest.message_id) == message.id)
            .limit(1)
        )
    ).first()
    return log if referenced is None else None


async def cleanup_guild(db, guild_pk: int, *, apply: bool, batch_size: int = _BATCH_SIZE):
    """Return scanned/eligible counts; each apply batch verifies under write-excluding locks."""
    upper = (await db.exec(select(func.max(Message.id)))).one() or 0
    await db.rollback()
    after = scanned = eligible = 0
    while after < upper:
        if apply:
            # Row locks cannot exclude new primary bindings or legacy suppressors.
            # Brief table locks keep every verification valid until this batch commits.
            await db.exec(text("SET LOCAL lock_timeout = '5s'"))
            await db.exec(
                text(
                    "LOCK TABLE messages, task_logs, tasks, conversation_tasks, conversations, "
                    "external_a2a_requests IN SHARE ROW EXCLUSIVE MODE"
                )
            )
        messages = (
            await db.exec(
                select(Message)
                .where(
                    col(Message.id) > after,
                    col(Message.id) <= upper,
                    col(Message.guild_id) == guild_pk,
                    col(Message.source) == "worker",
                    col(Message.message_type) == "activity",
                    col(Message.to_agent) == "user",
                    col(Message.from_agent).not_in(("foreman", "user")),
                    col(Message.role).is_(None),
                    col(Message.user_id).is_(None),
                )
                .order_by(Message.id)
                .limit(batch_size)
            )
        ).all()
        if not messages:
            await db.rollback()
            break
        after = messages[-1].id
        scanned += len(messages)
        for message in messages:
            if await _replacement(db, message) is not None:
                eligible += 1
                if apply:
                    await db.exec(delete(Message).where(col(Message.id) == message.id))
        if apply:
            await db.commit()
        else:
            await db.rollback()
    return scanned, eligible


async def main(guild_slug: str | None, apply: bool) -> None:
    async with AsyncSessionLocal() as db:
        stmt = select(col(Guild.id), col(Guild.slug))
        if guild_slug is not None:
            stmt = stmt.where(col(Guild.slug) == guild_slug)
        guilds = (await db.exec(stmt)).all()
        if not guilds:
            print("No guild found.")
            return
        total = 0
        for guild_pk, slug in guilds:
            scanned, eligible = await cleanup_guild(db, guild_pk, apply=apply)
            total += eligible
            print(f"[{slug}] scanned={scanned} eligible={eligible} skipped={scanned - eligible}")
        if apply:
            print(f"Deleted {total} redundant Messages; TaskLogs unchanged.")
        else:
            print(f"Dry run — would delete {total} Messages. Pass --apply to write.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--guild", default=None, help="guild slug (default: all guilds)")
    parser.add_argument("--apply", action="store_true", help="delete duplicates (default: dry run)")
    args = parser.parse_args()
    if args.guild is not None and not args.guild.strip():
        parser.error("--guild must not be blank")
    asyncio.run(main(args.guild, args.apply))
