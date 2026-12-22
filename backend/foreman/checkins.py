"""One-shot Foreman check-ins, shared by the tool and the poll dispatcher."""

from datetime import UTC, datetime

from database import get_db
from models import Conversation, Guild
from sqlmodel import col, select

CHECK_IN_TRIGGER = "conversation-check-in"
NO_CHANGE = "NO_CHANGE"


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
        return target
    finally:
        await db.close()
