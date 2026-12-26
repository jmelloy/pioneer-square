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
    ConversationTask,
    ExternalA2ARequest,
    Guild,
    Message,
    Task,
    TaskLog,
    task_conversation_id,
)
from sqlalchemy import delete, func, text  # noqa: E402
from sqlalchemy.orm import aliased  # noqa: E402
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


def _owner(message: Message):
    return (
        select(Task.id)
        .join(ConversationTask, col(ConversationTask.task_id) == col(Task.id))
        .join(Conversation, col(Conversation.id) == col(ConversationTask.conversation_id))
        .where(
            col(Task.id) == message.task_id,
            col(Conversation.id) == message.conversation_id,
            col(Task.guild_id) == message.guild_id,
            col(Conversation.guild_id) == message.guild_id,
            task_conversation_id() == col(Conversation.id),
        )
    )


def _logs(message: Message):
    sender = func.coalesce(
        func.nullif(col(TaskLog.agent_id), ""), func.nullif(col(TaskLog.worker_id), ""), "worker"
    )
    return select(TaskLog).where(
        col(TaskLog.task_id) == message.task_id,
        col(TaskLog.timestamp) == message.created_at,
        sender == message.from_agent,
        col(TaskLog.level).is_(None)
        | col(TaskLog.level).in_(CONVERSATION_ACTIVITY_LEVELS - {None}),
        func.btrim(col(TaskLog.line), " \t\n\r\v\f") != "",
    )


def _other_suppressors(message: Message, log: TaskLog):
    other = aliased(Message)
    return select(other.id).where(
        other.id != message.id,
        other.guild_id == message.guild_id,
        other.conversation_id == message.conversation_id,
        other.task_id == message.task_id,
        other.created_at == message.created_at,
        other.message_type == "activity",
        ((other.source == "worker") & (other.from_agent == message.from_agent))
        | (
            (other.source == "api")
            & log.line.startswith("Artifact: ")
            & (other.content == log.line)
        ),
    )


def _references(message: Message):
    return select(ExternalA2ARequest.id).where(col(ExternalA2ARequest.message_id) == message.id)


async def _replacement(db, message: Message) -> TaskLog | None:
    if (await db.exec(_owner(message))).one_or_none() is None:
        return None
    logs = (await db.exec(_logs(message).limit(2))).all()
    # More than one projection could become visible when this Message is removed.
    if len(logs) != 1 or logs[0].line != message.content or not _same_metadata(message, logs[0]):
        return None
    log = logs[0]
    if (await db.exec(_other_suppressors(message, log).limit(1))).first() is not None:
        return None
    referenced = (await db.exec(_references(message).limit(1))).first()
    return log if referenced is None else None


async def _delete_replacement(db, message: Message, log: TaskLog) -> bool:
    # Keep Python's strict JSON validation valid at this DELETE's statement snapshot.
    result = await db.exec(
        delete(Message)
        .where(
            # Null-safe equality alone prevents PostgreSQL's primary-key lookup.
            col(Message.id) == message.id,
            *(
                column.is_not_distinct_from(getattr(message, column.key))
                for column in Message.__table__.columns
            ),
            _owner(message).exists(),
            _logs(message).with_only_columns(func.count()).scalar_subquery() == 1,
            _logs(message)
            .where(
                *(
                    column.is_not_distinct_from(getattr(log, column.key))
                    for column in TaskLog.__table__.columns
                )
            )
            .exists(),
            ~_other_suppressors(message, log).exists(),
            ~_references(message).exists(),
        )
        .returning(Message.id)
        .execution_options(synchronize_session=False)
    )
    return result.scalar_one_or_none() is not None


async def cleanup_guild(db, guild_pk: int, *, apply: bool, batch_size: int = _BATCH_SIZE):
    """Return visited/eligible (dry-run) or visited/deleted (apply) counts."""
    upper = (await db.exec(select(func.max(Message.id)))).one()
    await db.rollback()
    after = None
    scanned = eligible = 0
    while upper is not None and (after is None or after < upper):
        try:
            stmt = (
                select(Message)
                .where(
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
                .limit(min(batch_size, _BATCH_SIZE))
            )
            if after is not None:
                stmt = stmt.where(col(Message.id) > after)
            if apply:
                await db.exec(text("SET LOCAL lock_timeout = '5s'"))
                stmt = stmt.with_for_update(of=Message, skip_locked=True)
            messages = (await db.exec(stmt)).all()
            if not messages:
                await db.rollback()
                break
            after = messages[-1].id
            batch_eligible = 0
            for message in messages:
                log = await _replacement(db, message)
                if log is not None:
                    if not apply or await _delete_replacement(db, message, log):
                        batch_eligible += 1
            if apply:
                await db.commit()
            else:
                await db.rollback()
        except BaseException:
            await db.rollback()
            raise
        scanned += len(messages)
        eligible += batch_eligible
        if apply:
            print(
                f"[guild_id={guild_pk}] batch scanned={len(messages)} deleted={batch_eligible} "
                f"skipped={len(messages) - batch_eligible} "
                f"total_scanned={scanned} total_deleted={eligible}",
                flush=True,
            )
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
            count_label = "deleted" if apply else "eligible"
            print(
                f"[{slug}] scanned={scanned} {count_label}={eligible} skipped={scanned - eligible}"
            )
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
