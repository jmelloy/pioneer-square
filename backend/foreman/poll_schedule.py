"""Durable guild-wide poll timers and fenced, expiring dispatcher claims."""

from datetime import UTC, datetime, timedelta

from database import get_db
from models import ForemanPollSchedule, Guild
from sqlalchemy import case, or_, update
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, select

CLAIM_SECONDS = 300


async def ensure_schedule(guild_slug: str | None, minimum: float, *, reset: bool = False) -> None:
    """Create missing schedules; a reset preserves any running claim."""
    now = datetime.now(UTC)
    db = await get_db()
    try:
        guilds = select(Guild.id).where(col(Guild.deleted_at).is_(None))
        if guild_slug is not None:
            guilds = guilds.where(Guild.slug == guild_slug)
        for guild_id in (await db.exec(guilds)).all():
            stmt = insert(ForemanPollSchedule).values(
                guild_id=guild_id,
                next_run_time=now + timedelta(seconds=minimum),
                backoff_seconds=minimum,
                revision=0,
            )
            if reset:
                stmt = stmt.on_conflict_do_update(
                    index_elements=["guild_id"],
                    set_={
                        "next_run_time": now + timedelta(seconds=minimum),
                        "backoff_seconds": minimum,
                        "revision": ForemanPollSchedule.revision + 1,
                    },
                )
            else:
                stmt = stmt.on_conflict_do_nothing(index_elements=["guild_id"])
            await db.execute(stmt)
        await db.commit()
    finally:
        await db.close()


async def claim_due(instance_id: str) -> tuple[ForemanPollSchedule, str] | None:
    """Claim one due row. The conditional UPDATE also arbitrates competing readers."""
    now = datetime.now(UTC)
    due = (
        col(ForemanPollSchedule.next_run_time) <= now,
        or_(
            col(ForemanPollSchedule.claimed_at).is_(None),
            col(ForemanPollSchedule.claimed_at) < now - timedelta(seconds=CLAIM_SECONDS),
        ),
    )
    db = await get_db()
    try:
        candidate = (
            await db.exec(
                select(ForemanPollSchedule.guild_id, Guild.slug)
                .join(Guild, Guild.id == ForemanPollSchedule.guild_id)
                .where(*due, col(Guild.deleted_at).is_(None))
                .order_by(ForemanPollSchedule.next_run_time)
                .limit(1)
            )
        ).first()
        if candidate is None:
            return None
        row = (
            await db.execute(
                update(ForemanPollSchedule)
                .where(ForemanPollSchedule.guild_id == candidate[0], *due)
                .values(claimed_by=instance_id, claimed_at=now)
                .returning(ForemanPollSchedule)
            )
        ).scalar_one_or_none()
        await db.commit()
        return (row, candidate[1]) if row is not None else None
    finally:
        await db.close()


async def finish_poll(schedule: ForemanPollSchedule, interval: float) -> datetime | None:
    """Release our claim, but never overwrite an event reset or a newer claimant."""
    now = datetime.now(UTC)
    unchanged = ForemanPollSchedule.revision == schedule.revision
    db = await get_db()
    try:
        result = await db.execute(
            update(ForemanPollSchedule)
            .where(
                ForemanPollSchedule.guild_id == schedule.guild_id,
                ForemanPollSchedule.claimed_by == schedule.claimed_by,
                ForemanPollSchedule.claimed_at == schedule.claimed_at,
            )
            .values(
                next_run_time=case(
                    (unchanged, now + timedelta(seconds=interval)),
                    else_=ForemanPollSchedule.next_run_time,
                ),
                backoff_seconds=case(
                    (unchanged, interval), else_=ForemanPollSchedule.backoff_seconds
                ),
                claimed_at=None,
                claimed_by=None,
            )
            .returning(ForemanPollSchedule.next_run_time)
        )
        next_run = result.scalar_one_or_none()
        await db.commit()
        return next_run
    finally:
        await db.close()
