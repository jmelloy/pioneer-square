"""Five-minute App-token reconciliation of watched tasks, independent of Foreman backoff.

Observations are state, not replayed events: hydrate comments/reviews/CI without
sending historical notifications or creating work for every historical comment.
The existing REST discovery/Foreman maintenance loops remain enabled.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

import database
import httpx
from db import github_cache
from db.github_installations import list_installation_ids
from foreman.tools import _PR_URL_RE
from github_app_auth import (
    get_app_installation_token,
    invalidate_installation_tokens,
)
from github_graphql import GraphQLRateLimited, cache_payload, fetch_observation
from github_installations import resolve_repo_installation
from github_log import EVENT_HOOKS
from lock_service import LockService
from models import GithubAppInstallation, GithubAppPollState, GithubReconciliation, Guild, Task
from sqlalchemy import func, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import col, select
from task_lifecycle import finalize_closed_issue, finalize_task

logger = logging.getLogger(__name__)
INTERVAL_SECONDS = 300


def retry_time(response: httpx.Response) -> datetime:
    now = datetime.now(UTC)
    candidates = [now + timedelta(seconds=INTERVAL_SECONDS)]
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            candidates.append(now + timedelta(seconds=float(retry_after)))
        except ValueError:
            try:
                candidates.append(parsedate_to_datetime(retry_after).astimezone(UTC))
            except (ValueError, TypeError):
                pass
    reset = response.headers.get("x-ratelimit-reset")
    if reset:
        try:
            candidates.append(datetime.fromtimestamp(float(reset), UTC))
        except (ValueError, OverflowError):
            pass
    return max(candidates) + timedelta(seconds=30)


async def defer_installation(db, installation_id: str, retry_at: datetime) -> None:
    stmt = pg_insert(GithubAppPollState).values(installation_id=installation_id, retry_at=retry_at)
    await db.exec(
        stmt.on_conflict_do_update(
            index_elements=["installation_id"],
            set_={"retry_at": func.greatest(GithubAppPollState.retry_at, stmt.excluded.retry_at)},
        )
    )
    await db.commit()


async def apply_observation(db, repo: str, kind: str, node: dict, targets: list[tuple]) -> None:
    """Repair deterministic state using the same guarded lifecycle as webhook ingestion."""
    payload = cache_payload(node)
    upsert = github_cache.upsert_issue if kind == "issue" else github_cache.upsert_pr
    await upsert(db, repo, payload)
    for guild_pk, slug in targets:
        if kind == "issue":
            await db.exec(
                update(Task)
                .where(
                    Task.guild_id == guild_pk,
                    Task.issue_repo == repo,
                    Task.issue_number == node["number"],
                )
                .values(issue_state=payload["state"], issue_title=payload["title"])
            )
            await db.commit()
            if payload["state"] == "closed":
                await finalize_closed_issue(db, guild_pk, slug, repo, node["number"])
        elif payload["state"] == "closed":
            task_ids = (
                await db.exec(
                    select(Task.id).where(
                        Task.guild_id == guild_pk,
                        ((Task.pr_repo == repo) & (Task.pr_number == node["number"]))
                        | col(Task.pr_url).in_(
                            [
                                f"https://github.com/{repo}/pull/{node['number']}",
                                f"https://github.com/{repo}/pull/{node['number']}/",
                            ]
                        ),
                    )
                )
            ).all()
            for task_id in task_ids:
                await finalize_task(
                    db,
                    guild_pk=guild_pk,
                    guild_id=slug,
                    task_id=task_id,
                    completion_reason=("pr_merged" if payload["merged"] else "pr_closed_unmerged"),
                )


async def reconcile_watched_once() -> None:
    if os.environ.get("GITHUB_APP_GRAPHQL_RECONCILIATION", "true").lower() != "true":
        return
    async with database.AsyncSessionLocal() as db:
        rows = (
            await db.exec(
                select(Task, Guild)
                .join(Guild, Guild.id == Task.guild_id)
                .where(
                    col(Task.finished_at).is_(None),
                    col(Guild.deleted_at).is_(None),
                )
            )
        ).all()
        watched: dict[tuple, set] = {}
        resolved: dict[tuple, str | None] = {}
        for task, guild in rows:
            installation_ids = await list_installation_ids(db, guild.id)
            if not installation_ids:
                continue
            pr_repo, pr_number = task.pr_repo, task.pr_number
            if (not pr_repo or not pr_number) and task.pr_url:
                match = _PR_URL_RE.match(task.pr_url.rstrip("/"))
                if match:
                    pr_repo, pr_number = match.group(1), int(match.group(2))
            for repo, number, kind in (
                (task.issue_repo, task.issue_number, "issue"),
                (pr_repo, pr_number, "pullRequest"),
            ):
                if repo and number:
                    resolution_key = (tuple(installation_ids), repo)
                    if resolution_key not in resolved:
                        try:
                            resolved[resolution_key] = await resolve_repo_installation(
                                db, repo, installation_ids
                            )
                        except (ValueError, httpx.HTTPError):
                            logger.warning("Cannot resolve bound installation for %s", repo)
                            resolved[resolution_key] = None
                        # Release installation locks before resolving another guild's grants.
                        await db.commit()
                    installation_id = resolved[resolution_key]
                    if installation_id:
                        key = (installation_id, repo, kind, number)
                        watched.setdefault(key, set()).add((guild.id, guild.slug))
        await db.commit()
        # Sequential calls bound concurrency; one installation credential per pass.
        blocked = set()
        tokens = {}
        due_before = datetime.now(UTC) - timedelta(seconds=INTERVAL_SECONDS)
        for key, targets in watched.items():
            installation_id, repo, kind, number = key
            if installation_id in blocked:
                continue
            poll_state = await db.get(GithubAppPollState, installation_id)
            if poll_state and poll_state.retry_at > datetime.now(UTC):
                blocked.add(installation_id)
                continue
            inventory = await db.get(GithubAppInstallation, installation_id)
            if inventory and not inventory.active:
                continue
            previous = await db.get(GithubReconciliation, key)
            if previous and previous.last_synced_at > due_before:
                continue
            lock_key = f"github-reconcile:{installation_id}:{repo}:{kind}:{number}"
            owner = os.urandom(8).hex()
            if not await LockService(db).acquire(lock_key, owner, ttl_seconds=15 * 60):
                continue
            await db.commit()
            started_at = datetime.now(UTC)
            try:
                if installation_id not in tokens:
                    tokens[installation_id] = await asyncio.to_thread(
                        get_app_installation_token, installation_id
                    )
                token = tokens[installation_id]
                if not token:
                    blocked.add(installation_id)
                    continue
                async with httpx.AsyncClient(
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                    },
                    timeout=30,
                    event_hooks=EVENT_HOOKS,
                ) as client:
                    async with asyncio.timeout(10 * 60):
                        node = await fetch_observation(client, repo, number, kind)
                # A full observation must succeed before any effects/checkpoint. Reapplying
                # after a crash is safe: cache upserts and terminal transitions are guarded.
                await apply_observation(db, repo, kind, node, sorted(targets))
                stmt = pg_insert(GithubReconciliation).values(
                    installation_id=installation_id,
                    repo=repo,
                    kind=kind,
                    number=number,
                    snapshot=node,
                    last_synced_at=started_at,
                )
                await db.exec(
                    stmt.on_conflict_do_update(
                        index_elements=["installation_id", "repo", "kind", "number"],
                        set_={
                            "snapshot": stmt.excluded.snapshot,
                            "last_synced_at": stmt.excluded.last_synced_at,
                        },
                    )
                )
                await db.commit()
                logger.info(
                    "GraphQL reconciliation complete installation=%s repo=%s kind=%s number=%s",
                    installation_id,
                    repo,
                    kind,
                    number,
                )
            except GraphQLRateLimited as exc:
                await db.rollback()
                await defer_installation(db, installation_id, exc.retry_at + timedelta(seconds=30))
                blocked.add(installation_id)
                logger.warning(
                    "GraphQL budget exhausted installation=%s retry_at=%s",
                    installation_id,
                    exc.retry_at,
                )
            except httpx.HTTPStatusError as exc:
                await db.rollback()
                if exc.response.status_code in {401, 403, 429}:
                    invalidate_installation_tokens(installation_id)
                    blocked.add(installation_id)
                    await defer_installation(db, installation_id, retry_time(exc.response))
                logger.warning(
                    "GraphQL reconciliation HTTP %s installation=%s repo=%s",
                    exc.response.status_code,
                    installation_id,
                    repo,
                )
            except Exception:
                await db.rollback()
                logger.warning(
                    "GraphQL reconciliation incomplete installation=%s repo=%s number=%s",
                    installation_id,
                    repo,
                    number,
                    exc_info=True,
                )
                # Partial GraphQL errors may be rate/permission failures; don't hammer
                # the rest of the installation with the same query on this pass.
                blocked.add(installation_id)
            finally:
                await LockService(db).release(lock_key, owner)
                await db.commit()


async def graphql_reconciliation_sweeper() -> None:
    while True:
        try:
            await reconcile_watched_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("GraphQL reconciliation pass failed")
        await asyncio.sleep(INTERVAL_SECONDS + random.uniform(0, 30))
