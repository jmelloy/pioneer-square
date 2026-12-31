"""Maintain hidden task backlinks without replacing user-authored GitHub text."""

from __future__ import annotations

import asyncio
import logging

from foreman.github_url_parser import parse_github_urls
from models import Task

logger = logging.getLogger(__name__)


def task_targets(task: Task) -> set[tuple[str, int]]:
    targets = set()
    if task.issue_repo and task.issue_number is not None:
        targets.add((task.issue_repo, task.issue_number))
    if task.pr_repo and task.pr_number is not None:
        targets.add((task.pr_repo, task.pr_number))
    elif task.pr_url:
        for ref in parse_github_urls(task.pr_url):
            if ref.ref_type == "pull":
                targets.add((ref.slug, ref.number))
    return targets


async def sync_task_links(task: Task, guild_id: str, *, remove: bool = False) -> None:
    """Best effort: GitHub outages must not prevent task creation or finalization."""
    # Reuse the same App/owner credential selection as the Foreman tools.
    from foreman.tools import _gh_api, _gh_api_post, _guild_github_token
    from github_credentials import GithubOperation

    targets = task_targets(task)
    if not targets:
        return
    marker = f"<!-- FOREMAN_TASK_ID: {task.id} -->"
    try:
        for repo, number in sorted(targets):
            try:
                credentials = await _guild_github_token(
                    guild_id, repo=repo, operation=GithubOperation.AUTOMATION_WRITE
                )
                if not credentials:
                    logger.warning("No GitHub credentials for task backlinks: %s", task.id)
                    continue
                token, _ = credentials
                # GitHub exposes PR bodies through the issues endpoint too.
                path = f"/repos/{repo}/issues/{number}"
                node = await asyncio.to_thread(_gh_api, path, token)
                body = node.get("body") or ""
                if remove:
                    updated = body.replace(marker, "")
                elif marker not in body:
                    updated = body + ("\n\n" if body else "") + marker
                else:
                    continue
                if updated != body:
                    await asyncio.to_thread(
                        _gh_api_post, path, token, {"body": updated}, method="PATCH"
                    )
            except Exception:
                logger.warning(
                    "Task backlink update failed: %s %s#%s", task.id, repo, number, exc_info=True
                )
    except Exception:
        logger.warning("Task backlink credentials failed: %s", task.id, exc_info=True)
