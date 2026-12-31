"""Periodic conversation health sweep (#1160/#1163, Conversation-first since #1299).

``conversation_maintenance_sweeper`` runs every five minutes for all non-deleted
guilds, independently of Foreman LLM polling:

1. Archive bindings after ``THREAD_AUTO_ARCHIVE_AFTER_SECONDS`` without plain
   user/Foreman chat and a terminal task, closed/merged PR, or closed issue. GitHub failures leave
   bindings active.
2. Auto-archive idle ``active`` conversations when all bindings are archived.
   Unbound conversations retain ``THREAD_AUTO_ARCHIVE_AFTER_SECONDS``.
3. Auto-close ``archived`` conversations after ``THREAD_AUTO_CLOSE_AFTER_SECONDS``,
   provided no live bindings remain.

A summary is logged to Discord via ``discord_notifier.notify`` only when the
sweep actually changed something — a quiet guild produces no chatter.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta

from database import get_db
from db import github_cache
from foreman.conversation_service import set_conversation_status
from models import Conversation, ConversationTask, Guild, Task
from sqlmodel import col, select, update
from task_lifecycle import TERMINAL_STATES

logger = logging.getLogger(__name__)

# How long an "active" conversation can go without activity before it's
# auto-archived when no live bindings remain; defaults to 1 hour.
CONVERSATION_AUTO_ARCHIVE_AFTER_SECONDS = float(
    os.environ.get("THREAD_AUTO_ARCHIVE_AFTER_SECONDS", "3600")
)
# How long an "archived" conversation stays archived before it's auto-closed.
# Defaults to 14 days.
CONVERSATION_AUTO_CLOSE_AFTER_SECONDS = float(
    os.environ.get("THREAD_AUTO_CLOSE_AFTER_SECONDS", str(14 * 24 * 3600))
)


async def conversation_maintenance_sweeper() -> None:
    """Run lifecycle maintenance on a fixed timer without invoking the Foreman AI."""
    while True:
        await asyncio.sleep(300)
        try:
            db = await get_db()
            try:
                guild_ids = (
                    await db.exec(select(Guild.slug).where(col(Guild.deleted_at).is_(None)))
                ).all()
            finally:
                await db.close()
            for guild_id in guild_ids:
                await sweep_conversations(guild_id)
        except Exception:
            logger.exception("Conversation maintenance iteration failed")


async def sweep_conversations(guild_id: str) -> dict[str, int]:
    """Run the conversation-health sweep for one guild. Returns a counts summary.

    Best effort: never raises. A DB error is logged and the sweep returns a
    zeroed summary rather than aborting the caller's periodic-check cycle.
    """
    summary = {"archived": 0, "closed": 0}
    try:
        summary = await _sweep_conversations_once(guild_id)
    except Exception:
        logger.exception("conversation_maintenance: sweep failed for guild=%s", guild_id)
        return summary

    if any(summary.values()):
        await _notify_summary(guild_id, summary)
    return summary


async def _archive_stale_bindings(db, guild_id: str, guild_pk: int, now: datetime) -> None:
    """Only archive settled entities after the configured chat-free archive timeout.

    Trust cached closed/merged states; refresh open states only after five minutes.
    Missing credentials, deleted resources, and GitHub failures leave unresolved bindings active.
    """
    from foreman.tools import _gh_api, _guild_github_token  # noqa: PLC0415
    from github_credentials import GithubOperation

    cutoff = now - timedelta(seconds=CONVERSATION_AUTO_ARCHIVE_AFTER_SECONDS)
    bindings = (
        await db.exec(
            select(ConversationTask)
            .join(Conversation, Conversation.id == ConversationTask.conversation_id)
            .where(
                col(Conversation.guild_id) == guild_pk,
                col(ConversationTask.archived_at).is_(None),
                col(ConversationTask.last_message_at) < cutoff,
            )
        )
    ).all()
    # A failed binding's rollback must not expire the remaining candidate snapshots.
    for binding in bindings:
        db.expunge(binding)
    await db.commit()
    credentials_by_repo = {}
    for binding in bindings:
        try:
            if binding.task_id is not None:
                task = await db.get(Task, binding.task_id)
                settled = task is not None and task.state in TERMINAL_STATES
            else:
                is_pr = binding.pr_number is not None
                number = binding.pr_number if is_pr else binding.issue_number
                cached = await (
                    github_cache.get_pr(db, binding.repo, number)
                    if is_pr
                    else github_cache.get_issue(db, binding.repo, number)
                )
                fresh = cached is not None and cached.last_refreshed_at > now - timedelta(minutes=5)
                settled = cached is not None and (
                    cached.state == "closed" or (is_pr and cached.merged)
                )
                await db.commit()
                if not settled and not fresh:
                    if binding.repo not in credentials_by_repo:
                        credentials_by_repo[binding.repo] = await _guild_github_token(
                            guild_id, repo=binding.repo, operation=GithubOperation.READ
                        )
                    token_info = credentials_by_repo[binding.repo]
                    if not token_info:
                        continue
                    kind = "pulls" if is_pr else "issues"
                    entity = await asyncio.to_thread(
                        _gh_api, f"/repos/{binding.repo}/{kind}/{number}", token_info[0]
                    )
                    settled = entity.get("state") == "closed" or (
                        is_pr and entity.get("merged") is True
                    )
                    if is_pr:
                        await github_cache.upsert_pr(db, binding.repo, entity)
                    else:
                        await github_cache.upsert_issue(db, binding.repo, entity)
            if settled:
                # Recheck inactivity after the network call: a new message may have arrived.
                await db.execute(
                    update(ConversationTask)
                    .where(
                        col(ConversationTask.id) == binding.id,
                        col(ConversationTask.last_message_at) < cutoff,
                        col(ConversationTask.archived_at).is_(None),
                    )
                    .values(archived_at=now)
                )
            await db.commit()
        except Exception:
            await db.rollback()
            logger.exception("Could not check conversation binding %s", binding.id)


async def _sweep_conversations_once(guild_id: str) -> dict[str, int]:
    from auth_deps import get_guild_pk  # noqa: PLC0415 — avoid import cycle at module load

    now = datetime.now(UTC)
    archive_cutoff = now - timedelta(seconds=CONVERSATION_AUTO_ARCHIVE_AFTER_SECONDS)
    close_cutoff = now - timedelta(seconds=CONVERSATION_AUTO_CLOSE_AFTER_SECONDS)

    db = await get_db()
    try:
        guild_pk = await get_guild_pk(db, guild_id)
        if guild_pk is None:
            return {"archived": 0, "closed": 0}

        await _archive_stale_bindings(db, guild_id, guild_pk, now)
        no_live_bindings = (
            ~select(ConversationTask.id)
            .where(
                col(ConversationTask.conversation_id) == col(Conversation.id),
                col(ConversationTask.archived_at).is_(None),
            )
            .exists()
        )

        stale_active_query = select(Conversation).where(
            col(Conversation.guild_id) == guild_pk,
            col(Conversation.status) == "active",
            col(Conversation.updated_at) < archive_cutoff,
            col(Conversation.next_check_at).is_(None),
            # The shared Guild conversation stays open for good.
            col(Conversation.kind) != "guild",
            no_live_bindings,
        )
        stale_active = (await db.exec(stale_active_query)).all()
        stale_archived = (
            await db.exec(
                select(Conversation).where(
                    col(Conversation.guild_id) == guild_pk,
                    col(Conversation.status) == "archived",
                    col(Conversation.updated_at) < close_cutoff,
                    no_live_bindings,
                )
            )
        ).all()

        await db.commit()

        # Each transition commits, broadcasts ``conversation-updated`` and
        # mirrors to Discord (archive) — see set_conversation_status.
        archived = 0
        for candidate in stale_active:
            # Scheduling may have won since the scan; hold its row lock through archival.
            conversation = (
                await db.exec(
                    stale_active_query.where(col(Conversation.id) == candidate.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).one_or_none()
            if conversation is not None:
                await set_conversation_status(db, conversation, "archived")
                archived += 1
            else:
                await db.commit()
        for conversation in stale_archived:
            await set_conversation_status(db, conversation, "closed")
    finally:
        await db.close()

    return {"archived": archived, "closed": len(stale_archived)}


async def _notify_summary(guild_id: str, summary: dict[str, int]) -> None:
    """Log a significant-changes summary to Discord. Never raises."""
    import discord_notifier  # noqa: PLC0415 — avoid import cycle at module load

    if not discord_notifier.is_configured():
        return
    lines = []
    if summary["archived"]:
        lines.append(f"{summary['archived']} conversation(s) auto-archived (idle)")
    if summary["closed"]:
        lines.append(f"{summary['closed']} conversation(s) auto-closed (idle while archived)")
    await discord_notifier.notify(
        "thread-maintenance",
        title="Conversation maintenance sweep",
        description="\n".join(lines),
        ps_guild_slug=guild_id,
    )
