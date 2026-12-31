"""Transaction-scoped GitHub installation repository cache and grant resolution."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta

import httpx
from github_app_auth import GithubAppNotConfigured, get_app_installation_token
from github_log import EVENT_HOOKS
from models import GithubAppInstallation, GithubInstallationRepository
from sqlalchemy import delete, func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

_REPOSITORY_CACHE_TTL = timedelta(minutes=5)


async def list_installation_repositories(
    db: AsyncSession, installation_id: str, *, force: bool = False
) -> list[dict]:
    """Read or fully refresh a cache; the caller must commit to persist the refresh."""
    await db.exec(
        select(
            func.pg_advisory_xact_lock(
                func.hashtextextended(f"app-installation:{installation_id}", 0)
            )
        )
    )
    installation = (
        await db.exec(
            select(GithubAppInstallation)
            .where(GithubAppInstallation.installation_id == installation_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if installation is None:
        raise ValueError("Unknown GitHub App installation")
    if not installation.active:
        raise ValueError("GitHub App installation is suspended or deleted")
    if (
        not force
        and installation.repositories_synced_at is not None
        and datetime.now(UTC) - installation.repositories_synced_at < _REPOSITORY_CACHE_TTL
    ):
        return list(
            (
                await db.exec(
                    select(GithubInstallationRepository.payload)
                    .where(GithubInstallationRepository.installation_id == installation_id)
                    .order_by(GithubInstallationRepository.full_name)
                )
            ).all()
        )

    token = await asyncio.to_thread(get_app_installation_token, installation_id)
    if not token:
        raise GithubAppNotConfigured("GitHub App is not configured")
    repositories: dict[str, dict] = {}
    page = 1
    async with httpx.AsyncClient(
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        timeout=30,
        event_hooks=EVENT_HOOKS,
    ) as client:
        while True:
            response = await client.get(
                "https://api.github.com/installation/repositories",
                params={"per_page": 100, "page": page},
            )
            response.raise_for_status()
            data = response.json()
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("repositories"), list)
                or type(data.get("total_count")) is not int
                or data["total_count"] < 0
            ):
                raise ValueError("Invalid GitHub installation repository response")
            previous_count = len(repositories)
            for repository in data["repositories"]:
                if (
                    not isinstance(repository, dict)
                    or not isinstance(repository.get("full_name"), str)
                    or len(repository["full_name"].split("/")) != 2
                    or not all(repository["full_name"].split("/"))
                ):
                    raise ValueError("Invalid GitHub installation repository response")
                repositories[repository["full_name"].casefold()] = repository
            if len(repositories) >= data["total_count"] and "next" not in response.links:
                break
            if len(repositories) == previous_count:
                raise ValueError("Incomplete GitHub installation repository response")
            page += 1

    await db.exec(
        delete(GithubInstallationRepository).where(
            GithubInstallationRepository.installation_id == installation_id
        )
    )
    for full_name, payload in repositories.items():
        db.add(
            GithubInstallationRepository(
                installation_id=installation_id, full_name=full_name, payload=payload
            )
        )
    installation.repositories_synced_at = datetime.now(UTC)
    db.add(installation)
    await db.flush()
    return [repositories[name] for name in sorted(repositories)]


def validate_repository(repo: str) -> None:
    if (
        not isinstance(repo, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+", repo) is None
        or repo.split("/")[1] in (".", "..")
    ):
        raise ValueError("Repository must be owner/repo")


async def resolve_repo_installation(
    db: AsyncSession, repo: str, installation_ids: list[str]
) -> str:
    """Require a repository grant even when the guild has only one binding."""
    if not installation_ids:
        raise ValueError("No GitHub App installation is bound to this guild")
    validate_repository(repo)
    permitted = set(
        (
            await db.exec(
                select(GithubAppInstallation.installation_id).where(
                    GithubAppInstallation.installation_id.in_(installation_ids),
                    GithubAppInstallation.active.is_(True),
                )
            )
        ).all()
    )
    for installation_id in sorted(set(installation_ids)):
        if installation_id not in permitted:
            continue
        repositories = await list_installation_repositories(db, installation_id)
        if any(
            repository["full_name"].casefold() == repo.casefold() for repository in repositories
        ):
            return installation_id
    raise ValueError("Repository installation is not bound to this guild")
