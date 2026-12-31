"""Credential policy for repository operations, not catalogs or owner/project access."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum

from db.github_installations import list_installation_ids
from github_app_auth import GithubAppNotConfigured, get_app_installation_token, get_app_slug
from github_installations import resolve_repo_installation, validate_repository
from github_log import register_token
from models import GithubToken, GuildMember
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession


class GithubOperation(StrEnum):
    READ = "read"
    WRITE = "write"
    CLAIM = "claim"
    REVIEW = "review"
    AUTOMATION_WRITE = "automation_write"
    DISMISS_REVIEW = "dismiss_review"


class GithubCredentialError(RuntimeError):
    def __init__(self, reason: str, message: str, status_code: int = 403):
        super().__init__(message)
        self.reason = reason
        self.status_code = status_code


# Only absent App configuration permits these legacy human identities. Lookup
# failures (including expired/revoked tokens, missing grants and outages) do not.
_APP_TO_HUMAN_WHEN_UNCONFIGURED = frozenset(
    (GithubOperation.READ, GithubOperation.REVIEW, GithubOperation.AUTOMATION_WRITE)
)
_APP_OPERATIONS = _APP_TO_HUMAN_WHEN_UNCONFIGURED | {GithubOperation.DISMISS_REVIEW}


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
    """Select an identity before the operation; never recover a denial as another user.

    Callers authorize the guild and acting user (membership or a guild-scoped task).
    A background operation without an acting user retains the legacy owner identity.
    """
    operation = GithubOperation(operation)
    if repo is not None:
        validate_repository(repo)
    if repo is not None and operation in _APP_OPERATIONS:
        try:
            installation_ids = await list_installation_ids(db, guild_pk)
            if installation_ids:
                try:
                    installation_id = await resolve_repo_installation(db, repo, installation_ids)
                except GithubAppNotConfigured:
                    raise
                except ValueError as exc:
                    raise GithubCredentialError("repository_grant_denied", str(exc)) from exc
                # Release reads before a blocking token refresh.
                await db.commit()
                token = await asyncio.to_thread(get_app_installation_token, installation_id)
                if token:
                    return GithubCredential(token, get_app_slug(), is_app=True)
        except GithubAppNotConfigured:
            await db.rollback()
        except Exception:
            await db.rollback()
            raise

    if operation in _APP_OPERATIONS and operation not in _APP_TO_HUMAN_WHEN_UNCONFIGURED:
        return None

    if user_id is not None:
        row = (
            await db.exec(
                select(GithubToken.access_token, GithubToken.github_username).where(
                    GithubToken.github_user_id == user_id
                )
            )
        ).first()
        if not row or not row.access_token:
            raise GithubCredentialError(
                "acting_user_token_missing",
                "The acting user has no GitHub token. Reconnect GitHub.",
                401,
            )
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
