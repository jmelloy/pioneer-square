"""Credential policy for repository operations, not catalogs or owner/project access."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from enum import StrEnum

from db.github_installations import list_installation_ids
from github_app_auth import get_app_installation_token, get_app_slug
from github_installations import resolve_repo_installation, validate_repository
from github_log import register_token
from models import GithubToken, GuildMember
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

logger = logging.getLogger(__name__)


class GithubOperation(StrEnum):
    READ = "read"
    WRITE = "write"
    CLAIM = "claim"
    REVIEW = "review"
    AUTOMATION_WRITE = "automation_write"
    DISMISS_REVIEW = "dismiss_review"


@dataclass(frozen=True)
class GithubCredential:
    access_token: str
    username: str
    is_app: bool = False


async def resolve_github_credential(
    db: AsyncSession,
    guild_pk: int,
    repo: str | None,
    operation: GithubOperation,
    user_id: str | None = None,
) -> GithubCredential | None:
    """Resolve a granted automation identity or an authorized acting human, then owner.

    Callers authorize the guild and acting user (membership or a guild-scoped task).
    Missing grants never select an unrelated installation or the process-wide default.
    """
    operation = GithubOperation(operation)
    if repo is not None:
        validate_repository(repo)
    if repo is not None and operation in (
        GithubOperation.READ,
        GithubOperation.REVIEW,
        GithubOperation.AUTOMATION_WRITE,
        GithubOperation.DISMISS_REVIEW,
    ):
        try:
            installation_ids = await list_installation_ids(db, guild_pk)
            installation_id = await resolve_repo_installation(db, repo, installation_ids)
            # Persist refreshed grants and release reads before a blocking token refresh.
            await db.commit()
            token = await asyncio.to_thread(get_app_installation_token, installation_id)
            if token:
                return GithubCredential(token, get_app_slug(), is_app=True)
        except Exception as exc:
            await db.rollback()
            logger.warning(
                "App credential lookup failed (%s)",
                type(exc).__name__,
            )

    # A human fallback would let automated dismissal remove the owner's review.
    if operation == GithubOperation.DISMISS_REVIEW:
        return None

    if user_id is not None:
        row = (
            await db.exec(
                select(GithubToken.access_token, GithubToken.github_username).where(
                    GithubToken.github_user_id == user_id
                )
            )
        ).first()
        if row:
            register_token(row.access_token, f"oauth-user:{row.github_username}")
            return GithubCredential(row.access_token, row.github_username)

    row = (
        await db.exec(
            select(GithubToken.access_token, GithubToken.github_username)
            .join(GuildMember, GuildMember.user_id == GithubToken.github_user_id)
            .where(GuildMember.guild_id == guild_pk, col(GuildMember.role) == "owner")
            .limit(1)
        )
    ).first()
    if row:
        register_token(row.access_token, f"oauth-guild-owner:{row.github_username}")
        return GithubCredential(row.access_token, row.github_username)
    return None
