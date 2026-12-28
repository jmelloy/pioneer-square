"""One-shot Foreman check-ins, shared by the tool and the poll dispatcher."""

from datetime import UTC, datetime

from database import get_db
from events import broadcast
from models import Conversation, Guild
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from ws_types import ConversationUpdatedMsg

CHECK_IN_TRIGGER = "conversation-check-in"
NO_CHANGE = "NO_CHANGE"


async def schedule_check_in(
    db: AsyncSession, guild_pk: int, conversation_id: int, next_check_at: datetime | None
) -> Conversation | None:
    """Replace/cancel one timer, serialized with claims and conversation lifecycle edits."""
    row = (
        await db.exec(
            select(Conversation, col(Guild.slug))
            .join(Guild, col(Conversation.guild_id) == col(Guild.id))
            .where(
                col(Conversation.id) == conversation_id,
                col(Conversation.guild_id) == guild_pk,
                col(Conversation.status) == "active",
                col(Guild.deleted_at).is_(None),
            )
            .with_for_update(of=Conversation)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        return None
    conversation, guild_slug = row
    # Validate after waiting for the row lock: the requested time may now be past.
    if next_check_at is not None:
        if next_check_at.utcoffset() is None or next_check_at <= datetime.now(UTC):
            raise ValueError("Check-in time must include a timezone and be in the future.")
        next_check_at = next_check_at.astimezone(UTC)
    conversation.next_check_at = next_check_at
    await db.commit()
    await broadcast(
        guild_slug,
        ConversationUpdatedMsg(conversationId=conversation_id).model_dump(
            by_alias=True, exclude_none=True
        ),
    )
    return conversation


async def claim_due_check_in() -> tuple[str, str | None, int] | None:
    """Consume one due timer atomically across backend replicas."""
    db = await get_db()
    try:
        result = await db.exec(
            select(Conversation, col(Guild.slug))
            .join(Guild, col(Conversation.guild_id) == col(Guild.id))
            .where(
                col(Guild.deleted_at).is_(None),
                col(Conversation.status) == "active",
                col(Conversation.next_check_at) <= datetime.now(UTC),
            )
            .order_by(col(Conversation.next_check_at), col(Conversation.id))
            .limit(1)
            .with_for_update(of=Conversation, skip_locked=True)
        )
        row = result.one_or_none()
        if row is None:
            return None
        conversation, guild_slug = row
        target = (guild_slug, conversation.user_id, conversation.id)
        # shortcut: a crash after claiming can lose this advisory check-in; add a lease if retries become necessary.
        conversation.next_check_at = None
        await db.commit()
        await broadcast(
            guild_slug,
            ConversationUpdatedMsg(conversationId=conversation.id).model_dump(
                by_alias=True, exclude_none=True
            ),
        )
        return target
    finally:
        await db.close()
