"""Push a branch and open a GitHub pull request."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable

from . import git_ops, publish

# emit(line, detail=None, level=...) — the worker's task/worker emit closures
# accept an optional ``level`` kwarg that types the line for the frontend.
EmitFn = Callable[..., Awaitable[None]]

logger = logging.getLogger(__name__)

# Lines emitted here are worker-owned status, not Claude output.
_LEVEL = "worker"


def _read_json(resp):  # noqa: ANN001
    try:
        return json.loads(resp.read())
    except ValueError as exc:
        raise ValueError("invalid JSON response") from exc


# GitHub webhook events the foreman cares about — kept narrow so a single
# repo's hook doesn't fan out the firehose. ``status`` is the legacy
# pre-checks API; we subscribe so older repos still surface CI signals.
_WEBHOOK_EVENTS = [
    "pull_request",
    "pull_request_review",
    "pull_request_review_comment",
    "issue_comment",
    "check_run",
    "check_suite",
    "issues",
    "status",
]


async def fetch_accessible_repos(token: str) -> list[str]:
    """Return repos accessible to the GitHub token via the API.

    Queries /user/repos with pagination (up to 200 repos). Returns
    ``["owner/repo", ...]``. Network errors are logged; an empty list is
    returned so callers can treat a failed fetch as a no-op.
    """

    def _fetch_page(page: int) -> list:
        req = urllib.request.Request(
            f"https://api.github.com/user/repos?per_page=100&page={page}&sort=pushed",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github.v3+json",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return _read_json(resp)

    all_repos: list[str] = []
    for page in range(1, 3):  # cap at 200 repos (2 pages × 100)
        try:
            repos = await asyncio.to_thread(_fetch_page, page)
        except Exception as exc:
            logger.warning("GitHub repo list fetch failed (page %d): %s", page, exc)
            break
        if not repos:
            break
        all_repos.extend(r["full_name"] for r in repos if r.get("full_name"))
        if len(repos) < 100:
            break
    return all_repos


async def push_branch(
    *,
    worktree_path: str,
    context: publish.PublishContext,
    emit: EmitFn,
    token: str | None = None,
) -> str:
    """Share the agent publisher, including its logged unsigned availability fallback."""
    await emit(f"Publishing checkpoint on {context.branch}...", level=_LEVEL)
    try:
        result = await publish.publish_checkpoint(
            worktree_path,
            context,
            "chore: save task progress [auto-checkpoint]",
            fallback_token=token,
        )
    except (publish.PublishError, OSError) as exc:
        await emit(f"✗ App publication failed: {exc}", level=_LEVEL)
        return "failed"
    await emit(
        "✓ Checkpoint published" if result == "pushed" else "No changes to publish",
        level=_LEVEL,
    )
    return result


async def find_existing_pr(
    *,
    branch: str,
    worktree_path: str,
    token: str | None,
) -> str | None:
    """Return the HTML URL of an open PR for *branch*, or None."""
    if not token:
        return None

    repo_full = None
    rc, url, _ = await git_ops.run_git(["remote", "get-url", "origin"], cwd=worktree_path)
    if rc == 0:
        m = re.search(r"github\.com[:/](.+?/[^/\s]+?)(?:\.git)?$", url.strip())
        if m:
            repo_full = m.group(1)
    if not repo_full:
        return None

    owner = repo_full.split("/")[0]

    def _list_prs() -> list:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo_full}/pulls?head={owner}:{branch}&state=open",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github.v3+json",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return _read_json(resp)

    try:
        pulls = await asyncio.to_thread(_list_prs)
        if pulls:
            return pulls[0].get("html_url")
    except Exception:
        pass
    return None


async def open_pr(
    *,
    task: dict,
    branch: str,
    worktree_path: str,
    token: str | None,
    emit: EmitFn,
) -> str | None:
    """Create a GitHub PR for *branch*. Returns PR URL or None on failure."""
    if not token:
        await emit("No GitHub token — skipping PR", level=_LEVEL)
        return None

    repo_full = task.get("issue_repo")
    if not repo_full:
        rc2, url, _ = await git_ops.run_git(["remote", "get-url", "origin"], cwd=worktree_path)
        if rc2 == 0:
            m = re.search(r"github\.com[:/](.+?/[^/\s]+?)(?:\.git)?$", url.strip())
            if m:
                repo_full = m.group(1)
    if not repo_full:
        await emit("Could not determine repo — skipping PR", level=_LEVEL)
        return None

    task_name = task.get("name") or task.get("description") or ""
    task_id = task.get("id") or ""
    closes_line = f"\n\nCloses #{task['issue_number']}" if task.get("issue_number") else ""
    body = (
        f"**Task:** {task_name}\n"
        f"**Task ID:** `{task_id}`\n\n"
        f"Automated by Pioneer Square worker agent.{closes_line}"
    )
    payload = json.dumps(
        {
            "title": task_name[:72] or (task.get("description") or "")[:72],
            "body": body,
            "head": branch,
            "base": "main",
        }
    ).encode()

    def _create_pr() -> dict:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo_full}/pulls",
            data=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github.v3+json",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return _read_json(resp)

    try:
        result = await asyncio.to_thread(_create_pr)
        pr_url = result.get("html_url", "")
        await emit(f"✓ PR: {pr_url}", level=_LEVEL)
        return pr_url
    except urllib.error.HTTPError as exc:
        if exc.fp is not None:
            exc.fp.close()
        if exc.code == 422:
            await emit(
                f"PR creation returned 422 — checking for existing PR on {branch}", level=_LEVEL
            )
            existing = await find_existing_pr(
                branch=branch, worktree_path=worktree_path, token=token
            )
            if existing:
                await emit(f"✓ Found existing PR: {existing}", level=_LEVEL)
                return existing
            await emit(f"PR failed: {exc}", level=_LEVEL)
            return None
        logger.error("PR creation failed: %s", exc)
        raise
    except (urllib.error.URLError, OSError) as exc:
        await emit(f"PR failed: {exc}", level=_LEVEL)
        return None


async def _fetch_webhook_secret(*, http_url: str, guild_id: str, auth_token: str) -> str | None:
    """GET the guild's webhook secret from the backend, returning None on failure.

    The backend lazily generates the secret on first read (see
    ``backend/routes/guilds.py``), so the first PR ever opened against a guild
    transparently provisions one.
    """

    def _get() -> dict:
        req = urllib.request.Request(
            f"{http_url.rstrip('/')}/guilds/{guild_id}/webhook-secret",
            headers={"Authorization": f"Bearer {auth_token}"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return _read_json(resp)

    try:
        data = await asyncio.to_thread(_get)
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError) as exc:
        logger.warning("webhook secret fetch failed: %s", exc)
        return None
    secret = data.get("webhook_secret") if isinstance(data, dict) else None
    return secret if isinstance(secret, str) and secret else None


def _repo_from_pr_url(pr_url: str) -> str | None:
    """Extract ``owner/repo`` from a PR HTML URL like
    ``https://github.com/owner/repo/pull/42``."""
    if not pr_url:
        return None
    m = re.search(r"github\.com/([^/]+/[^/]+)/pull/\d+", pr_url)
    return m.group(1) if m else None


async def ensure_webhook(
    *,
    repo: str,
    target_url: str,
    http_url: str,
    guild_id: str,
    auth_token: str | None,
    github_token: str | None,
    emit: EmitFn,
) -> bool:
    """Idempotently configure a Pioneer Square webhook on *repo*.

    Best-effort: returns True when the hook is in place after this call,
    False on any failure. Failures emit a single warning and are otherwise
    swallowed — the PR has already been opened, so missing webhook coverage
    shouldn't block the task.

    Idempotency: looks up existing hooks first. If one already targets
    *target_url* it's reused (and updated only when the active flag, secret,
    or events list drift). Otherwise a new hook is created.
    """
    if not auth_token:
        await emit("webhook setup skipped — no worker auth_token", level=_LEVEL)
        return False
    if not github_token:
        await emit("webhook setup skipped — no GitHub token", level=_LEVEL)
        return False

    secret = await _fetch_webhook_secret(
        http_url=http_url, guild_id=guild_id, auth_token=auth_token
    )
    if not secret:
        await emit("webhook setup skipped — backend did not return a secret", level=_LEVEL)
        return False

    def _list_hooks() -> list:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/hooks?per_page=100",
            headers={
                "Authorization": f"Bearer {github_token}",
                "Accept": "application/vnd.github.v3+json",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return _read_json(resp)

    def _create_hook() -> dict:
        body = json.dumps(
            {
                "name": "web",
                "active": True,
                "events": _WEBHOOK_EVENTS,
                "config": {
                    "url": target_url,
                    "secret": secret,
                    "content_type": "json",
                    "insecure_ssl": "0",
                },
            }
        ).encode()
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/hooks",
            data=body,
            headers={
                "Authorization": f"Bearer {github_token}",
                "Accept": "application/vnd.github.v3+json",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return _read_json(resp)

    def _patch_hook(hook_id: int) -> dict:
        body = json.dumps(
            {
                "active": True,
                "events": _WEBHOOK_EVENTS,
                "config": {
                    "url": target_url,
                    "secret": secret,
                    "content_type": "json",
                    "insecure_ssl": "0",
                },
            }
        ).encode()
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/hooks/{hook_id}",
            data=body,
            headers={
                "Authorization": f"Bearer {github_token}",
                "Accept": "application/vnd.github.v3+json",
                "Content-Type": "application/json",
            },
            method="PATCH",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return _read_json(resp)

    try:
        hooks = await asyncio.to_thread(_list_hooks)
    except urllib.error.HTTPError as exc:
        # 403 => token lacks admin:repo_hook (or admin access on the repo).
        # Treat as a non-fatal warning; the operator can configure manually.
        await emit(f"webhook list failed ({exc.code}): {exc.reason}", level=_LEVEL)
        return False
    except (urllib.error.URLError, OSError) as exc:
        await emit(f"webhook list failed: {exc}", level=_LEVEL)
        return False

    existing = next(
        (
            h
            for h in hooks
            if isinstance(h, dict) and (h.get("config") or {}).get("url") == target_url
        ),
        None,
    )

    try:
        if existing:
            # Always re-PATCH: the secret may have been rotated, the events
            # list may have grown, or the hook may have been deactivated.
            await asyncio.to_thread(_patch_hook, int(existing["id"]))
            await emit(f"✓ Webhook refreshed on {repo}", level=_LEVEL)
        else:
            await asyncio.to_thread(_create_hook)
            await emit(f"✓ Webhook installed on {repo} → {target_url}", level=_LEVEL)
        return True
    except urllib.error.HTTPError as exc:
        await emit(f"webhook setup failed ({exc.code}): {exc.reason}", level=_LEVEL)
        return False
    except (urllib.error.URLError, OSError) as exc:
        await emit(f"webhook setup failed: {exc}", level=_LEVEL)
        return False
