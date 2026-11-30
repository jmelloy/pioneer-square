"""Reconcile repository caches independently of Foreman/task activity."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import database
import httpx
from db import github_cache
from foreman.tools import _PR_URL_RE, _guild_github_token
from models import Guild, Task
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

logger = logging.getLogger(__name__)
SYNC_INTERVAL_SECONDS = 6 * 60 * 60
GH_API = "https://api.github.com"


async def sync_repo(
    db: AsyncSession,
    client: httpx.AsyncClient,
    repo: str,
    *,
    since: datetime | None = None,
) -> None:
    """Backfill all states, then reconcile changes (including closes, merges and reopens)."""
    # Overlap GitHub's second-resolution timestamps and updates concurrent with the last pass.
    cutoff = since - timedelta(minutes=1) if since else None
    for resource, upsert in (
        ("issues", github_cache.upsert_issue),
        ("pulls", github_cache.upsert_pr),
    ):
        page = 1
        while True:
            response = await client.get(
                f"{GH_API}/repos/{repo}/{resource}",
                params={
                    "state": "all",
                    "sort": "updated",
                    "direction": "desc",
                    "per_page": 100,
                    "page": page,
                },
            )
            response.raise_for_status()
            items = response.json()
            for item in items:
                if (
                    cutoff
                    and datetime.fromisoformat(item["updated_at"].replace("Z", "+00:00")) < cutoff
                ):
                    break
                if resource == "issues" and "pull_request" in item:
                    continue
                await upsert(db, repo, item)
            else:
                if items and "next" in response.links:
                    page += 1
                    continue
            break


async def sync_all_repos_once(checkpoints: dict[str, datetime]) -> None:
    """Sync every primary, browse and task-linked repository, deduplicated across guilds."""
    async with database.AsyncSessionLocal() as db:
        guilds = (
            await db.exec(
                select(
                    col(Guild.id), col(Guild.slug), col(Guild.primary_repo), col(Guild.browse_repos)
                ).where(col(Guild.deleted_at).is_(None))
            )
        ).all()
        synced = set()
        for guild in guilds:
            repos = set(guild.browse_repos or [])
            if guild.primary_repo:
                repos.add(guild.primary_repo)
            links = (
                await db.exec(
                    select(col(Task.issue_repo), col(Task.pr_repo), col(Task.pr_url))
                    .where(col(Task.guild_id) == guild.id)
                    .distinct()
                )
            ).all()
            for issue_repo, pr_repo, pr_url in links:
                repos.update(repo for repo in (issue_repo, pr_repo) if repo)
                if pr_url and (match := _PR_URL_RE.match(pr_url.rstrip("/"))):
                    repos.add(match.group(1))
            repos -= synced
            if not repos:
                continue
            try:
                creds = await _guild_github_token(guild.slug)
                if not creds:
                    continue
                async with httpx.AsyncClient(
                    headers={
                        "Authorization": f"Bearer {creds[0]}",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                    timeout=30,
                ) as client:
                    for repo in sorted(repos):
                        started_at = datetime.now(UTC)
                        try:
                            await sync_repo(db, client, repo, since=checkpoints.get(repo))
                        except Exception:
                            await db.rollback()
                            logger.warning(
                                "guild=%s failed to reconcile %s", guild.slug, repo, exc_info=True
                            )
                            continue
                        checkpoints[repo] = started_at
                        synced.add(repo)
                        logger.info("Reconciled GitHub cache for %s", repo)
            except Exception:
                await db.rollback()
                logger.warning("guild=%s repository sync failed", guild.slug, exc_info=True)


async def repository_sync_sweeper() -> None:
    # shortcut: checkpoints are process-local; persist them if restart backfills become costly.
    checkpoints: dict[str, datetime] = {}
    while True:
        try:
            await asyncio.sleep(SYNC_INTERVAL_SECONDS)
            await sync_all_repos_once(checkpoints)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Repository sync sweeper iteration failed")
