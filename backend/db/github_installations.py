"""Ordered guild grants for GitHub App installations; callers own the transaction."""

from models import GithubAppInstallation, Guild, GuildGithubAppInstallation
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession


async def list_installation_ids(db: AsyncSession, guild_pk: int) -> list[str]:
    return list(
        (
            await db.exec(
                select(GuildGithubAppInstallation.installation_id)
                .where(GuildGithubAppInstallation.guild_id == guild_pk)
                .order_by(GuildGithubAppInstallation.position)
            )
        ).all()
    )


async def replace_installation_bindings(
    db: AsyncSession, guild_pk: int, installation_ids: list[str]
) -> None:
    # Lock the parent: an empty binding set has no rows to serialize replacements on.
    (await db.exec(select(Guild).where(Guild.id == guild_pk).with_for_update())).one()
    installation_ids = list(dict.fromkeys(installation_ids))
    if installation_ids:
        await db.exec(
            pg_insert(GithubAppInstallation)
            .values([{"installation_id": value} for value in sorted(installation_ids)])
            .on_conflict_do_nothing(index_elements=["installation_id"])
        )
    await db.exec(
        delete(GuildGithubAppInstallation).where(GuildGithubAppInstallation.guild_id == guild_pk)
    )
    for position, installation_id in enumerate(installation_ids):
        db.add(
            GuildGithubAppInstallation(
                guild_id=guild_pk, installation_id=installation_id, position=position
            )
        )
    await db.flush()
