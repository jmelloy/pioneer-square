"""Typed Discord subject bindings and conservative, inactivity-based archival."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import database
import httpx
from models import ConversationBinding, Task
from sqlalchemy import or_, update
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, select
from task_lifecycle import TERMINAL_STATES

logger = logging.getLogger(__name__)


def subject_values(subject_type: str, subject_key: str) -> dict:
    if subject_type == "task_stream":
        return {"task_id": subject_key}
    repo, _, number = subject_key.rpartition("#")
    if not repo or not number.isdigit():
        raise ValueError(f"Invalid GitHub thread subject: {subject_key}")
    return {"repo": repo, "pr_number" if subject_type == "pr" else "issue_number": int(number)}


def subject_filter(subject_type: str, subject_key: str):
    values = subject_values(subject_type, subject_key)
    if subject_type == "task_stream":
        return ConversationBinding.task_id == values["task_id"]
    # GitHub issues and PRs share a number namespace. Legacy 'issue' keys can
    # therefore still look up a PR without knowing its type first.
    number = values.get("pr_number", values.get("issue_number"))
    return (ConversationBinding.repo == values["repo"]) & or_(
        ConversationBinding.pr_number == number, ConversationBinding.issue_number == number
    )


async def lookup_thread(subject_type: str, subject_key: str) -> str | None:
    async with database.AsyncSessionLocal() as db:
        row = (
            await db.exec(
                select(ConversationBinding).where(subject_filter(subject_type, subject_key))
            )
        ).one_or_none()
        return row.discord_thread_id if row else None


async def save_thread(subject_type: str, subject_key: str, thread_id: str) -> None:
    now = datetime.now(UTC)
    async with database.AsyncSessionLocal() as db:
        await db.execute(
            insert(ConversationBinding)
            .values(
                id=uuid4(),
                **subject_values(subject_type, subject_key),
                discord_thread_id=thread_id,
                created_at=now,
                last_message_at=now,
            )
            .on_conflict_do_nothing()
        )
        await db.commit()


async def touch_thread(thread_id: str) -> None:
    """Record successful outbound posts and inbound messages, including reactivation."""
    try:
        async with database.AsyncSessionLocal() as db:
            await db.execute(
                update(ConversationBinding)
                .where(col(ConversationBinding.discord_thread_id) == thread_id)
                .values(last_message_at=datetime.now(UTC), archived_at=None)
            )
            await db.commit()
    except Exception:
        logger.warning("discord: activity update failed thread=%s", thread_id, exc_info=True)


async def lookup_subject(thread_id: str) -> tuple[str, str] | None:
    async with database.AsyncSessionLocal() as db:
        row = (
            await db.exec(
                select(ConversationBinding).where(
                    col(ConversationBinding.discord_thread_id) == thread_id
                )
            )
        ).one_or_none()
        if not row:
            return None
        if row.task_id:
            return "task_stream", row.task_id
        # Inbound routing handles PR and issue replies through the same resolver.
        return "issue", f"{row.repo}#{row.pr_number or row.issue_number}"


async def github_closed(binding: ConversationBinding) -> bool:
    from github_app_auth import get_github_token  # noqa: PLC0415

    token = await asyncio.to_thread(get_github_token)
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resource = "pulls" if binding.pr_number else "issues"
    number = binding.pr_number or binding.issue_number
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(
            f"https://api.github.com/repos/{binding.repo}/{resource}/{number}", headers=headers
        )
        response.raise_for_status()
        data = response.json()
    return data.get("state") == "closed" or bool(data.get("merged"))


async def archive_inactive_bindings() -> int:
    """Archive terminal subjects only after 30 days without messages; failures retry later."""
    from discord_notifier import _bot_request, bot_token  # noqa: PLC0415

    if not bot_token():
        return 0
    cutoff = datetime.now(UTC) - timedelta(days=30)
    count = 0
    async with database.AsyncSessionLocal() as db:
        binding_ids = (
            await db.exec(
                select(ConversationBinding.id).where(
                    col(ConversationBinding.archived_at).is_(None),
                    col(ConversationBinding.last_message_at) < cutoff,
                )
            )
        ).all()
        for binding_id in binding_ids:
            try:
                binding = await db.get(ConversationBinding, binding_id)
                if binding is None:
                    continue
                # Gateway delivery can be disabled or interrupted. Confirm actual
                # Discord inactivity before archiving, not just observed activity.
                messages = await _bot_request(
                    "get", f"/channels/{binding.discord_thread_id}/messages?limit=1"
                )
                if not isinstance(messages, list):
                    continue
                if messages:
                    message_at = datetime.fromisoformat(messages[0]["timestamp"])
                    await db.execute(
                        update(ConversationBinding)
                        .where(
                            ConversationBinding.id == binding_id,
                            col(ConversationBinding.last_message_at) < message_at,
                        )
                        .values(last_message_at=message_at)
                    )
                    await db.commit()
                    if message_at >= cutoff:
                        continue
                if binding.task_id:
                    task = await db.get(Task, binding.task_id)
                    closed = task is not None and task.state in TERMINAL_STATES
                else:
                    closed = await github_closed(binding)
                if not closed:
                    continue
                # Lock and re-check after network I/O so a concurrent message
                # cannot be overwritten by a stale archival decision.
                current = (
                    await db.exec(
                        select(ConversationBinding)
                        .where(
                            ConversationBinding.id == binding_id,
                            col(ConversationBinding.archived_at).is_(None),
                            col(ConversationBinding.last_message_at) < cutoff,
                        )
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).one_or_none()
                if current is not None:
                    result = await _bot_request(
                        "patch", f"/channels/{current.discord_thread_id}", {"archived": True}
                    )
                    if result is not None:
                        current.archived_at = datetime.now(UTC)
                        db.add(current)
                        count += 1
                await db.commit()
            except Exception:
                await db.rollback()
                logger.warning("discord: archive failed", exc_info=True)
    return count


async def binding_archiver() -> None:
    while True:
        try:
            await archive_inactive_bindings()
        except Exception:
            logger.exception("discord: binding archival sweep failed")
        await asyncio.sleep(3600)
