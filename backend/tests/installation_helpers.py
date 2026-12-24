"""Synchronous normalized installation binding setup for route tests."""

from models import GithubAppInstallation, Guild, GuildGithubAppInstallation
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session


def set_bindings(db: Session, guild: Guild, ids: list[str]) -> None:
    """Replace ordered bindings on a persisted guild; flush without committing."""
    ids = list(dict.fromkeys(ids))
    for installation_id in ids:
        db.execute(
            pg_insert(GithubAppInstallation)
            .values(installation_id=installation_id)
            .on_conflict_do_nothing(index_elements=["installation_id"])
        )
    db.execute(
        delete(GuildGithubAppInstallation).where(GuildGithubAppInstallation.guild_id == guild.id)
    )
    db.add_all(
        GuildGithubAppInstallation(
            guild_id=guild.id, installation_id=installation_id, position=position
        )
        for position, installation_id in enumerate(ids)
    )
    db.flush()
