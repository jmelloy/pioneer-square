"""Read-only review of the pull request linked to a task.

Every read uses the requesting member's own GitHub token, so GitHub checks their
repository access each time. Nothing is cached, and no App or other member's
credential is used as a fallback: losing access takes effect on the next request.
"""

from __future__ import annotations

import logging
import re
from typing import Literal

import httpx
from auth_deps import require_member
from database import get_db_dep
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from github_log import EVENT_HOOKS
from github_task_links import task_targets
from models import Guild, Task
from pydantic import BaseModel
from routes.issues import _get_github_token, _gh_headers
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

logger = logging.getLogger(__name__)
router = APIRouter()

GH_API = "https://api.github.com"
# GitHub lists at most 3000 files for a pull request.
MAX_PAGES = 30
# Keeps a single diff readable on a phone. GitHub has the rest.
MAX_PATCH_CHARS = 200_000
_REPO = re.compile(r"[A-Za-z0-9-]+/(?!\.{1,2}$)[A-Za-z0-9._-]+")


class PullRequestFileSummaryOut(BaseModel):
    path: str
    previous_path: str | None
    status: str
    additions: int
    deletions: int


class PullRequestCheckOut(BaseModel):
    name: str
    state: str
    url: str | None


class PullRequestChecksOut(BaseModel):
    items: list[PullRequestCheckOut]
    unavailable: list[str]
    truncated: bool


class PullRequestOut(BaseModel):
    repo: str
    number: int
    title: str
    state: str
    url: str
    base: str
    head: str
    head_sha: str
    files: list[PullRequestFileSummaryOut]
    changed_files: int
    files_truncated: bool
    checks: PullRequestChecksOut


class PullRequestCommentOut(BaseModel):
    id: int
    author: str | None
    body: str
    line: int | None
    original_line: int | None
    side: str | None
    file_level: bool
    in_reply_to_id: int | None
    created_at: str | None


class PullRequestFileOut(PullRequestFileSummaryOut):
    head_sha: str
    diff_state: Literal["text", "truncated", "too_large", "unchanged", "binary"]
    patch: str | None
    comments: list[PullRequestCommentOut]
    comments_truncated: bool


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": message})


def _head_changed() -> HTTPException:
    return _error(409, "pull_head_changed", "The pull request has new commits. Refresh to review.")


def _github_error(response: httpx.Response) -> HTTPException:
    """Translate a GitHub failure without forwarding its body.

    401, 403 and 404 are reserved for the app's own session and guild membership,
    so GitHub access failures use 424.
    """
    headers = response.headers
    status = response.status_code
    if status == 429 or (
        status == 403
        and (
            headers.get("x-ratelimit-remaining") == "0"
            or "retry-after" in headers
            or "rate limit" in response.text.lower()
        )
    ):
        return _error(429, "pull_rate_limited", "GitHub rate limit reached. Try again later.")
    if status == 401:
        return _error(
            424,
            "pull_github_reconnect",
            "GitHub authorization is no longer valid. Sign in to GitHub again.",
        )
    if status == 403 and headers.get("x-github-sso", "").startswith("required"):
        return _error(
            424,
            "pull_sso_required",
            "Your organization requires SSO authorization. Open the pull request in GitHub.",
        )
    if status in (403, 404):
        return _error(
            424,
            "pull_access_lost",
            "This pull request is unavailable. You may no longer have access to the repository.",
        )
    return _error(502, "pull_github_unavailable", "GitHub is unavailable. Try again.")


class _GitHub:
    def __init__(self, client: httpx.AsyncClient, repo: str, number: int):
        self.client = client
        self.repo = repo
        self.number = number

    async def get(self, path: str, **params) -> httpx.Response:
        try:
            response = await self.client.get(f"{GH_API}/repos/{self.repo}{path}", params=params)
        except httpx.HTTPError as exc:
            raise _error(502, "pull_github_unavailable", "Could not reach GitHub.") from exc
        if not response.is_success:
            raise _github_error(response)
        return response

    async def pages(self, path: str, key: str | None = None):
        """Yield ``(rows, has_more)`` for each page, up to ``MAX_PAGES``."""
        for page in range(1, MAX_PAGES + 1):
            response = await self.get(path, per_page=100, page=page)
            data = response.json()
            # Only the presence of a next page is trusted, never its URL.
            more = 'rel="next"' in response.headers.get("link", "")
            yield (data[key] if key else data), more
            if not more:
                return

    async def all(self, path: str, key: str | None = None) -> tuple[list[dict], bool]:
        rows: list[dict] = []
        truncated = False
        async for batch, more in self.pages(path, key):
            rows.extend(batch)
            truncated = more
        return rows, truncated

    async def pull(self) -> dict:
        return (await self.get(f"/pulls/{self.number}")).json()


async def _linked_pull(db: AsyncSession, guild_id: str, task_id: str) -> tuple[str, int]:
    task = (
        await db.exec(
            select(Task)
            .join(Guild, col(Guild.id) == col(Task.guild_id))
            .where(
                col(Task.id) == task_id,
                col(Guild.slug) == guild_id,
                col(Guild.deleted_at).is_(None),
            )
        )
    ).one_or_none()
    if task is None:
        raise HTTPException(404, "Task not found")
    # task_targets also includes the issue; only PR coordinates belong here.
    targets = task_targets(Task(pr_repo=task.pr_repo, pr_number=task.pr_number, pr_url=task.pr_url))
    for repo, number in sorted(targets):
        if _REPO.fullmatch(repo) and number > 0:
            return repo, number
    raise _error(404, "pull_not_linked", "This task has no linked pull request.")


async def _client_for(db: AsyncSession, user_id: str) -> httpx.AsyncClient:
    try:
        token = await _get_github_token(user_id, db)
    except HTTPException as exc:
        # A 401 here would make the app discard its own, still valid, session.
        raise _error(
            424, "pull_github_reconnect", "No GitHub authorization. Sign in to GitHub again."
        ) from exc
    # Task, membership and token reads must not hold a connection during GitHub pagination.
    await db.commit()
    return httpx.AsyncClient(timeout=20, headers=_gh_headers(token), event_hooks=EVENT_HOOKS)


def _file(row: dict) -> dict:
    return {
        "path": row["filename"],
        "previous_path": row.get("previous_filename"),
        "status": row["status"],
        "additions": row["additions"],
        "deletions": row["deletions"],
    }


def _diff(row: dict) -> tuple[str, str | None]:
    """Return ``(state, patch)`` so a missing or partial patch is never shown as empty."""
    patch = row.get("patch")
    additions, deletions = row["additions"], row["deletions"]
    if not patch:
        if additions or deletions:
            return "too_large", None
        if row["status"] in ("renamed", "copied"):
            return "unchanged", None
        # GitHub reports no lines for binary files, and for empty files and mode changes.
        return "binary", None
    lines = patch.split("\n")
    partial = (
        sum(line.startswith("+") for line in lines) < additions
        or sum(line.startswith("-") for line in lines) < deletions
    )
    if len(patch) > MAX_PATCH_CHARS:
        patch = patch[:MAX_PATCH_CHARS].rsplit("\n", 1)[0]
        partial = True
    return ("truncated" if partial else "text"), patch


def _comment(row: dict) -> dict:
    return {
        "id": row["id"],
        "author": (row.get("user") or {}).get("login"),
        "body": row.get("body") or "",
        "line": row.get("line"),
        "original_line": row.get("original_line"),
        "side": row.get("side"),
        "file_level": row.get("subject_type") == "file",
        "in_reply_to_id": row.get("in_reply_to_id"),
        "created_at": row.get("created_at"),
    }


async def _checks(github: _GitHub, sha: str) -> dict:
    """Latest check runs and commit statuses. A source we cannot read is named."""
    items: list[dict] = []
    unavailable: list[str] = []
    truncated = False
    for label, path, key in (
        ("check runs", f"/commits/{sha}/check-runs", "check_runs"),
        ("commit statuses", f"/commits/{sha}/status", "statuses"),
    ):
        try:
            rows, more = await github.all(path, key)
        except HTTPException as exc:
            # Rate limits and expired authorization fail the whole request.
            code = exc.detail["code"]  # type: ignore[index]
            if code not in ("pull_access_lost", "pull_github_unavailable"):
                raise
            unavailable.append(label)
            continue
        truncated = truncated or more
        for row in rows:
            if key == "check_runs":
                name = row["name"]
                state = row.get("conclusion") or row["status"]
                url = row.get("html_url") or row.get("details_url")
            else:
                name, state, url = row["context"], row["state"], row.get("target_url")
            items.append({"name": name, "state": state, "url": url})
    return {"items": items, "unavailable": unavailable, "truncated": truncated}


async def _snapshot(github: _GitHub) -> dict:
    pull = await github.pull()
    sha = pull["head"]["sha"]
    files, truncated = await github.all(f"/pulls/{github.number}/files")
    checks = await _checks(github, sha)
    # The file list follows the branch, not a commit. Reading the PR again also
    # confirms that access was not lost while we were collecting the rest.
    latest = await github.pull()
    if latest["head"]["sha"] != sha:
        raise _head_changed()
    if latest.get("merged"):
        state = "merged"
    elif latest["state"] == "open" and latest.get("draft"):
        state = "draft"
    else:
        state = latest["state"]
    changed = latest.get("changed_files", len(files))
    return {
        "repo": github.repo,
        "number": github.number,
        "title": latest["title"],
        "state": state,
        "url": f"https://github.com/{github.repo}/pull/{github.number}",
        "base": latest["base"]["ref"],
        "head": latest["head"]["ref"],
        "head_sha": sha,
        "files": [_file(row) for row in files],
        "changed_files": changed,
        "files_truncated": truncated or changed > len(files),
        "checks": checks,
    }


@router.get("/guilds/{guild_id}/tasks/{task_id}/pull-request", response_model=PullRequestOut)
async def get_pull_request(
    guild_id: str,
    task_id: str,
    response: Response,
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """State, branches, files and checks of the task's PR at its current head."""
    response.headers["Cache-Control"] = "no-store"
    repo, number = await _linked_pull(db, guild_id, task_id)
    async with await _client_for(db, github_user_id) as client:
        github = _GitHub(client, repo, number)
        try:
            return await _snapshot(github)
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
        # A push landed during the read. One retry covers the usual case.
        return await _snapshot(github)


@router.get(
    "/guilds/{guild_id}/tasks/{task_id}/pull-request/file", response_model=PullRequestFileOut
)
async def get_pull_request_file(
    guild_id: str,
    task_id: str,
    response: Response,
    path: str = Query(min_length=1, max_length=4096),
    head_sha: str = Query(min_length=1, max_length=64),
    github_user_id: str = Depends(require_member()),
    db: AsyncSession = Depends(get_db_dep),
):
    """One file's diff and review comments, only while ``head_sha`` is still the head."""
    response.headers["Cache-Control"] = "no-store"
    repo, number = await _linked_pull(db, guild_id, task_id)
    async with await _client_for(db, github_user_id) as client:
        github = _GitHub(client, repo, number)
        if (await github.pull())["head"]["sha"] != head_sha:
            raise _head_changed()
        found = None
        async for rows, _ in github.pages(f"/pulls/{number}/files"):
            found = next((row for row in rows if row["filename"] == path), None)
            if found:
                break
        comments, truncated = await github.all(f"/pulls/{number}/comments")
        if (await github.pull())["head"]["sha"] != head_sha:
            raise _head_changed()
    if found is None:
        raise _error(409, "pull_file_missing", "This file is no longer in the pull request.")
    state, patch = _diff(found)
    return {
        **_file(found),
        "head_sha": head_sha,
        "diff_state": state,
        "patch": patch,
        "comments": [_comment(row) for row in comments if row.get("path") == path],
        "comments_truncated": truncated,
    }
