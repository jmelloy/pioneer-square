"""Publish worker and GitHub activity into the owning conversation, without waking the Foreman."""

import json
from datetime import UTC, datetime

import discord_notifier
from events import broadcast_msg
from models import Message
from sqlmodel.ext.asyncio.session import AsyncSession
from util.tasks import spawn
from ws_types import ChatMsg

# Auth diagnostics remain in task logs, not conversation chat or Discord.
CONVERSATION_ACTIVITY_LEVELS = frozenset(
    {None, "info", "thinking", "worker", "claude", "error", "warning"}
)


def github_activity_author(event_type: str, payload: dict) -> tuple[str | None, str | None]:
    """Choose the content producer, keeping its name and avatar from the same identity."""
    node_key = {
        "issue_comment": "comment",
        "pull_request_review_comment": "comment",
        "pull_request_review": "review",
    }.get(event_type, event_type)
    node = payload.get(node_key)
    if isinstance(node, dict):
        if event_type in {"check_run", "check_suite"}:
            app = node.get("app")
            if isinstance(app, dict) and (app.get("name") or app.get("slug")):
                avatar = app.get("avatar_url")
                app_id = app.get("id")
                # The owner's avatar is not the app's avatar; GitHub serves apps under /in/.
                if not avatar and isinstance(app_id, int) and app_id > 0:
                    avatar = f"https://avatars.githubusercontent.com/in/{app_id}?v=4"
                return app.get("name") or app.get("slug"), avatar
        elif event_type in {"issue_comment", "pull_request_review_comment", "pull_request_review"}:
            user = node.get("user")
            if isinstance(user, dict) and user.get("login"):
                return user["login"], user.get("avatar_url")
    sender = payload.get("sender")
    if isinstance(sender, dict):
        return sender.get("login"), sender.get("avatar_url")
    return None, None


def github_activity(event_type: str, action: str | None, payload: dict) -> str | None:
    """Format PR activity text; publish_activity carries the author's avatar separately."""
    node = payload.get(event_type) or {}
    if event_type in {"check_run", "check_suite"}:
        if node.get("status") != "completed":
            return None
        name = node.get("name") or (node.get("app") or {}).get("slug") or "CI"
        output = node.get("output") or {}
        text = f"**{name}: {node.get('conclusion') or 'completed'}**"
        for key in ("title", "summary", "text"):
            if output.get(key):
                text += f"\n\n{output[key]}"
        url = node.get("html_url") or node.get("details_url")
    elif event_type == "status":
        text = f"**{payload.get('context') or 'CI'}: {payload.get('state')}**"
        if payload.get("description"):
            text += f"\n{payload['description']}"
        url = payload.get("target_url")
    elif event_type in {"pull_request", "pull_request_review", "pull_request_review_comment"}:
        if event_type == "pull_request_review_comment":
            node = payload.get("comment") or {}
        if event_type == "pull_request":
            verb = "merged" if action == "closed" and node.get("merged") else action or "updated"
            text = f"**PR {verb}**"
        else:
            label = event_type.replace("_", " ")
            text = f"**{label}: {node.get('state') or action or 'updated'}**"
        if node.get("title"):
            text += f"\n{node['title']}"
        if node.get("body") and event_type != "pull_request":
            text += f"\n\n{node['body']}"
        url = node.get("html_url")
    elif event_type == "issue_comment" and action == "created":
        node = payload.get("comment") or {}
        text = f"**GitHub comment**\n{node.get('body') or ''}"
        url = node.get("html_url")
    else:
        return None
    # Keep check reports bounded; the source link retains the full output.
    if len(text) > 8000:
        text = text[:8000] + "\n…[truncated]"
    author_name, _ = github_activity_author(event_type, payload)
    sender = payload.get("sender")
    actor = sender.get("login") if isinstance(sender, dict) else None
    if actor and author_name and actor != author_name:
        text += f"\n\nEvent actor: `{actor}`"
    if url and str(url).startswith("https://"):
        text += f"\n\n[View on GitHub](<{url}>)"
    return text


async def publish_activity(
    db: AsyncSession,
    *,
    guild_id: str,
    guild_pk: int,
    conversation_id: int | None,
    task_id: str | None,
    sender: str,
    content: str,
    source: str,
    created_at: datetime | None = None,
    mirror: bool = True,
    persist: bool = True,
    detail: dict | None = None,
    level: str | None = None,
    sender_name: str | None = None,
    sender_avatar_url: str | None = None,
) -> None:
    """Publish activity; task-log-backed callers skip the redundant Message write."""
    if conversation_id is None or not content.strip():
        return
    created_at = created_at or datetime.now(UTC)
    if persist:
        db.add(
            Message(
                guild_id=guild_pk,
                conversation_id=conversation_id,
                task_id=task_id,
                from_agent=sender,
                to_agent="user",
                content=content,
                message_type="activity",
                source=source,
                created_at=created_at,
                meta=json.dumps(
                    {
                        "detail": detail,
                        "level": level,
                        "authorName": sender_name,
                        "authorAvatar": sender_avatar_url,
                    }
                ),
            )
        )
        await db.commit()
    await broadcast_msg(
        guild_id,
        ChatMsg(
            from_=sender,
            to="user",
            content=content,
            taskId=task_id,
            conversationId=conversation_id,
            source=source,
            createdAt=created_at.isoformat(),
            detail=detail,
            level=level,
            authorName=sender_name,
            authorAvatar=sender_avatar_url,
        ),
    )
    if mirror:
        spawn(
            discord_notifier.notify_conversation_activity(
                guild_id,
                conversation_id,
                f"**{sender}**" + (f" · `{task_id}`" if task_id else "") + f"\n{content}",
                sender_name=sender_name,
                sender_avatar_url=sender_avatar_url,
            ),
            name=f"discord.conversation-activity:{conversation_id}",
        )
