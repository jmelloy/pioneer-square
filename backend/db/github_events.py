"""Queries over the ``github_events`` webhook-delivery log.

Companion to ``db/github_cache.py`` (which caches issue/PR *state*): this
module reads the append-only per-delivery ``GithubEvent`` rows written by
``routes/webhooks.py``.
"""

from __future__ import annotations

from foreman.github_url_parser import parse_github_urls
from github_task_links import sync_task_links
from models import (
    Conversation,
    GithubEvent,
    GithubIssue,
    GithubPullRequest,
    Guild,
    Task,
    link_conversation_entity,
    link_conversation_task,
    task_conversation_id,
    task_in_conversation,
)
from sqlalchemy import and_, update
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession


def conversation_event_filter(conversation_id: int):
    """Shared PR activity is visible to every task-linked conversation, within its guild."""
    stamped = select(GithubEvent.id).where(col(GithubEvent.conversation_id) == conversation_id)
    linked = (
        select(GithubEvent.id)
        .join(
            Task,
            and_(
                col(Task.guild_id) == col(GithubEvent.guild_id),
                col(Task.pr_repo) == col(GithubEvent.repo),
                col(Task.pr_number) == col(GithubEvent.pr_number),
            ),
        )
        .where(task_in_conversation(conversation_id))
    )
    # Separate indexed branches avoid a correlated scan of the entire delivery log.
    return col(GithubEvent.id).in_(stamped.correlate(None).union(linked.correlate(None)))


async def link_task_context(db: AsyncSession, task_id: str) -> None:
    """Attach previously unlinked PR deliveries/caches when a task gains coordinates.

    Never overwrites an existing owner or replays historical automated actions.
    The caller commits this with its task update.
    """
    row = (
        await db.exec(
            select(Task, task_conversation_id()).where(
                col(Task.id) == task_id, col(Task.finished_at).is_(None)
            )
        )
    ).first()
    if row is None:
        return
    task, conversation_id = row
    if task.pr_url and (task.pr_number is None or not task.pr_repo):
        refs = [ref for ref in parse_github_urls(task.pr_url) if ref.ref_type == "pull"]
        if refs:
            task.pr_repo, task.pr_number = refs[0].slug, refs[0].number
            db.add(task)
            await db.flush()
    from task_lifecycle import TERMINAL_STATES

    if task.state not in TERMINAL_STATES:
        guild_id = (await db.exec(select(Guild.slug).where(Guild.id == task.guild_id))).first()
        if guild_id:
            await sync_task_links(task, guild_id)
    if conversation_id is None:
        return
    for model, repo, number in (
        (GithubIssue, task.issue_repo, task.issue_number),
        (GithubPullRequest, task.pr_repo, task.pr_number),
    ):
        if repo and number is not None:
            await db.exec(
                link_conversation_entity(
                    conversation_id,
                    repo=repo,
                    issue_number=number if model is GithubIssue else None,
                    pr_number=number if model is GithubPullRequest else None,
                )
            )
            await db.exec(
                update(model)
                .where(
                    col(model.repo) == repo,
                    col(model.number) == number,
                    col(model.conversation_id).is_(None),
                )
                .values(conversation_id=conversation_id)
            )
            # #1455: a follow-up task requested from a new conversation also
            # belongs under the conversation that already owns this issue/PR.
            owner_id = (
                await db.exec(
                    select(col(Conversation.id)).where(
                        col(Conversation.guild_id) == task.guild_id,
                        col(Conversation.id).in_(
                            select(col(model.conversation_id)).where(
                                col(model.repo) == repo, col(model.number) == number
                            )
                        ),
                    )
                )
            ).first()
            if owner_id is not None and owner_id != conversation_id:
                await db.exec(link_conversation_task(owner_id, task.id))
    if task.pr_repo and task.pr_number is not None:
        await db.exec(
            update(GithubEvent)
            .where(
                col(GithubEvent.guild_id) == task.guild_id,
                col(GithubEvent.repo) == task.pr_repo,
                col(GithubEvent.pr_number) == task.pr_number,
                col(GithubEvent.task_id).is_(None),
                col(GithubEvent.conversation_id).is_(None),
            )
            .values(task_id=task.id, conversation_id=conversation_id)
        )


async def list_events_by_conversation(
    db: AsyncSession, conversation_id: int, *, limit: int = 100
) -> list[GithubEvent]:
    """Return stamped activity plus shared PR activity for this conversation's tasks."""
    result = await db.exec(
        select(GithubEvent)
        .where(conversation_event_filter(conversation_id))
        .order_by(col(GithubEvent.id).desc())
        .limit(limit)
    )
    return list(result.all())
