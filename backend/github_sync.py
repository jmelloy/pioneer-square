"""Reconcile repository caches independently of Foreman/task activity."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import database
import httpx
from db import github_cache
from db.github_installations import list_installation_ids
from foreman.tools import _PR_URL_RE, _guild_github_token
from github_app_auth import get_app_installation_token
from github_installations import resolve_repo_installation
from github_log import EVENT_HOOKS
from models import GithubIssue, GithubRepositorySync, Guild, Task
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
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
    started_at = datetime.now(UTC)
    seen_issues: set[int] = set()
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
                if resource == "issues":
                    seen_issues.add(item["number"])
                if (
                    cutoff
                    and datetime.fromisoformat(item["updated_at"].replace("Z", "+00:00")) < cutoff
                ):
                    if resource == "issues":
                        continue  # Scan all issue pages to detect deletions, even on incremental sync.
                    break
                if resource == "issues" and "pull_request" in item:
                    continue
                await upsert(db, repo, item)
            else:
                if items and "next" in response.links:
                    page += 1
                    continue
            break
        if resource == "issues":
            candidates = (
                await db.exec(
                    select(col(GithubIssue.number)).where(
                        col(GithubIssue.repo) == repo,
                        col(GithubIssue.last_refreshed_at) < started_at,
                    )
                )
            ).all()
            await db.commit()
            for number in candidates:
                if number in seen_issues:
                    continue
                # Mutable pagination can skip live issues; absence alone is not deletion.
                response = await client.get(f"{GH_API}/repos/{repo}/issues/{number}", params={})
                # A transfer removes the source entry; never import its redirect destination.
                if response.status_code in {301, 404, 410}:
                    await db.exec(
                        delete(GithubIssue).where(
                            col(GithubIssue.repo) == repo,
                            col(GithubIssue.number) == number,
                            col(GithubIssue.last_refreshed_at) < started_at,
                        )
                    )
                    await db.commit()
                else:
                    response.raise_for_status()
                    await github_cache.upsert_issue(db, repo, response.json())


async def sync_all_repos_once() -> None:
    """Reconcile due repositories using durable, per-repository success checkpoints."""
    async with database.AsyncSessionLocal() as db:
        checkpoints = dict(
            (
                await db.exec(
                    select(GithubRepositorySync.repo, GithubRepositorySync.last_synced_at)
                )
            ).all()
        )
        due_before = datetime.now(UTC) - timedelta(seconds=SYNC_INTERVAL_SECONDS)
        guilds = (
            await db.exec(
                select(
                    col(Guild.id),
                    col(Guild.slug),
                    col(Guild.primary_repo),
                    col(Guild.browse_repos),
                ).where(col(Guild.deleted_at).is_(None))
            )
        ).all()
        synced = set()
        for guild in guilds:
            installation_ids = await list_installation_ids(db, guild.id)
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
            repos = {
                repo
                for repo in repos - synced
                if checkpoints.get(repo) is None or checkpoints[repo] <= due_before
            }
            if not repos:
                continue
            await db.commit()
            try:
                creds = None if installation_ids else await _guild_github_token(guild.slug)
                async with httpx.AsyncClient(timeout=30, event_hooks=EVENT_HOOKS) as client:
                    for repo in sorted(repos):
                        started_at = datetime.now(UTC)
                        try:
                            if installation_ids:
                                installation_id = await resolve_repo_installation(
                                    db, repo, installation_ids
                                )
                                # Release the installation lock before token and repository I/O.
                                await db.commit()
                                token = await asyncio.to_thread(
                                    get_app_installation_token, installation_id
                                )
                            else:
                                token = creds[0] if creds else None
                            if not token:
                                continue
                            client.headers.update(
                                {
                                    "Authorization": f"Bearer {token}",
                                    "Accept": "application/vnd.github+json",
                                    "X-GitHub-Api-Version": "2022-11-28",
                                }
                            )
                            await sync_repo(db, client, repo, since=checkpoints.get(repo))
                            stmt = pg_insert(GithubRepositorySync).values(
                                repo=repo, last_synced_at=started_at
                            )
                            await db.exec(
                                stmt.on_conflict_do_update(
                                    index_elements=["repo"],
                                    set_={"last_synced_at": stmt.excluded.last_synced_at},
                                )
                            )
                            await db.commit()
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
    while True:
        try:
            await sync_all_repos_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Repository sync sweeper iteration failed")
        await asyncio.sleep(60)
