"""Synchronous normalized installation binding setup for route tests."""

from datetime import UTC, datetime

from models import (
    GithubAppInstallation,
    GithubInstallationRepository,
    Guild,
    GuildGithubAppInstallation,
)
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


def set_repository_grants(db: Session, installation_id: str, repos: list[str]) -> None:
    installation = db.get(GithubAppInstallation, installation_id)
    installation.active = True
    installation.repositories_synced_at = datetime.now(UTC)
    db.execute(
        delete(GithubInstallationRepository).where(
            GithubInstallationRepository.installation_id == installation_id
        )
    )
    db.add_all(
        GithubInstallationRepository(
            installation_id=installation_id,
            full_name=repo.casefold(),
            payload={"full_name": repo},
        )
        for repo in repos
    )
    db.flush()
