"""Foreman tool definitions (embedded), GitHub API helpers, and tool-call executor.

FOREMAN_TOOLS is imported from foreman.tools_schema — the single source of truth
for the schema sent to the LLM or API proxy. This module owns backend-side tool
execution and all GitHub/DB helpers.
"""

import asyncio
import contextvars
import json
import logging
import math
import os
import random
import re
import secrets
import string
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from typing import Any

import discord_notifier
import sentry_sdk
import worker_runtime
from database import get_db
from db import github_cache
from db.github_events import link_task_context
from db.github_installations import list_installation_ids
from events import (
    broadcast,  # noqa: F401 — looked up as foreman.tools.broadcast by ports.RealEvents
    broadcast_msg,
    emit_terminal_line,  # noqa: F401 — looked up as foreman.tools.emit_terminal_line by ports.RealEvents
)
from foreman.conversation_service import create_conversation, rename_conversation
from foreman.message_utils import _json_default, truncate_tool_result
from foreman.ports import RealEvents, RealGithub, RealScheduler, SystemClock
from foreman.tool_context import ToolContext
from foreman.tools_schema import (
    FOREMAN_TOOLS,  # noqa: F401 — re-exported for test compatibility
)
from github_app_auth import get_app_installation_token, get_app_slug
from github_labels import PICKUP_TRANSITIONS, PS_WORKING, ensure_ps_labels, finalize_issue_phase
from github_log import register_token, urlopen_logged
from guild_settings import get_guild_pre_agents_prompt
from lock_service import LockService
from models import (
    Agent,
    Conversation,
    ConversationTask,
    GithubToken,
    Guild,
    GuildKey,
    GuildMember,
    Task,
    TaskEvent,
    TaskLog,
    User,
    Worker,
    link_conversation_task,
    task_conversation_id,
)
from push import send_task_alert
from sqlalchemy import update
from sqlmodel import col, select
from task_lifecycle import TERMINAL_STATES, finalize_task
from util.tasks import spawn
from utils import build_spawn_worker_env, worker_display_name
from ws_types import (
    NeedsInputMsg,
    TaskAssignedMsg,
    TaskCancelMsg,
    TaskCreatedMsg,
    TaskFollowupMsg,
    TaskRedirectMsg,
    TaskUpdateMsg,
    WorkerShutdownMsg,
    WorkerStateMsg,
)

logger = logging.getLogger(__name__)

# Hard cap on any single blocking external-service call (GitHub API, Docker, A2A
# agent).  Wrapping asyncio.to_thread with asyncio.wait_for(timeout=...) means a
# hung upstream can stall at most this many seconds instead of freezing the whole
# event loop indefinitely.
EXTERNAL_CALL_TIMEOUT = 30

# Per-tool-call collector for GitHub API response metadata (request IDs, status codes).
# Each _exec_one_tool invocation sets a fresh list via _api_calls_ctx.set([]) using the
# token-reset pattern so concurrent coroutines never share a list.  asyncio.to_thread
# copies the context so thread-pool calls can also append to the same list.
_api_calls_ctx: contextvars.ContextVar[list | None] = contextvars.ContextVar(
    "_api_calls_ctx", default=None
)


def _record_api_call(path: str, status: int, headers: Any) -> None:
    """Append one HTTP-call record to the per-tool-call collector (no-op if unset)."""
    calls = _api_calls_ctx.get(None)
    if calls is None:
        return
    entry: dict = {"path": path, "status": status, "ts": datetime.now(UTC).isoformat()}
    if headers:
        rid = headers.get("x-request-id")
        ghrid = headers.get("x-github-request-id")
        if rid:
            entry["x_request_id"] = rid
        if ghrid:
            entry["x_github_request_id"] = ghrid
    calls.append(entry)


async def _to_thread(fn, /, *args, **kwargs):
    """Run a blocking callable in a thread pool with a global timeout.

    WARNING: asyncio cancellation/timeout does NOT interrupt the underlying thread.
    If fn has side effects (e.g. spawning containers, open sockets), callers must
    handle cleanup in an except block — the thread will continue running to
    completion even after a TimeoutError is raised to the caller.
    """
    return await asyncio.wait_for(
        asyncio.to_thread(fn, *args, **kwargs),
        timeout=EXTERNAL_CALL_TIMEOUT,
    )


async def _apply_spawn_tool_defaults(
    db,
    *,
    guild_pk: int | None,
    user_id: str | None,
    tool: str | None,
    provider: str | None,
    model: str | None,
) -> tuple[str | None, str | None]:
    """Fill worker-tool defaults from spawn_settings — the only store for them.

    Worker-facing defaults belong with spawn_settings because they affect the
    spawned worker/task, not the foreman's own LLM. Pi is provider-agnostic, so
    a blank Pi default deliberately lets the Pi CLI pick from its own config.
    An explicit provider/model from the foreman's tool call always wins.
    """
    if (
        tool not in {"pi", "codex"}
        or guild_pk is None
        or (provider is not None and model is not None)
    ):
        return provider, model
    from spawn_config import resolve_spawn  # noqa: PLC0415

    resolved = await resolve_spawn(db, guild_pk, user_id)
    defaults = resolved.tool_defaults.get(tool, {})
    # resolved.provider/model are the *worker's* generic provider/model; they are
    # a sensible fallback for codex but not for pi, whose defaults are per-tool.
    if provider is None:
        provider = defaults.get("provider") or (resolved.provider if tool != "pi" else None)
    if model is None:
        model = defaults.get("model") or (resolved.model if tool != "pi" else None)
    return provider, model


async def post_issue_close_summary_comment(
    guild_id: str, issue_repo: str, issue_number: int, descendants: list[Task]
) -> None:
    """Post a pre-close verification comment summarising child-PR merge status.

    Fetches merge status for every descendant task with a PR attached, then posts
    one summary comment to the GitHub issue (e.g. "all 3 child PRs merged" or a
    list of the ones that aren't). Best effort: never raises — a GitHub API
    failure here must not block finalizing the root task.
    """
    try:
        creds = await _guild_github_token(guild_id)
        if not creds:
            logger.warning(
                "issue close summary: no GitHub token for guild=%s %s#%s",
                guild_id,
                issue_repo,
                issue_number,
            )
            return
        token, _ = creds

        with_pr = [t for t in descendants if t.pr_url and t.pr_repo and t.pr_number]
        lines: list[str] = []
        unmerged = 0
        for t in with_pr:
            try:
                status = await fetch_pr_status(t.pr_repo, t.pr_number, token)
                merged = bool(status.get("merged"))
            except Exception:
                merged = False
                logger.warning(
                    "issue close summary: failed to fetch PR status for task=%s",
                    t.id,
                    exc_info=True,
                )
            if not merged:
                unmerged += 1
            mark = "✅" if merged else "❌"
            lines.append(
                f"- {mark} task `{t.id}` — {t.pr_url} ({'merged' if merged else 'not merged'})"
            )

        if with_pr:
            header = (
                f"Closing issue — all {len(with_pr)} child PR(s) merged ✅"
                if unmerged == 0
                else f"Closing issue — {unmerged} of {len(with_pr)} child PR(s) not merged ⚠️"
            )
            body = header + "\n\n" + "\n".join(lines)
        else:
            body = "Closing issue — no child PRs to verify."

        await _to_thread(
            _gh_api_post,
            f"/repos/{issue_repo}/issues/{issue_number}/comments",
            token,
            {"body": body},
        )
        logger.info("issue close summary posted to %s#%s", issue_repo, issue_number)
    except Exception:
        logger.warning(
            "issue close summary failed for %s#%s", issue_repo, issue_number, exc_info=True
        )


# ---------------------------------------------------------------------------
# GitHub API helpers
# ---------------------------------------------------------------------------


def _gh_api(path: str, token: str) -> Any:
    """GET a GitHub API path and return parsed JSON."""
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.v3+json",
        },
    )
    try:
        with urlopen_logged(urllib.request.urlopen, req, 15) as resp:
            data = json.loads(resp.read())
            _record_api_call(path, resp.status, resp.headers)
            return data
    except urllib.error.HTTPError as exc:
        _record_api_call(path, exc.code, exc.headers)
        raise


def _gh_api_post(path: str, token: str, payload: dict, method: str = "POST") -> Any:
    """POST/PATCH a GitHub API path with a JSON body and return parsed JSON."""
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.v3+json",
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with urlopen_logged(urllib.request.urlopen, req, 15) as resp:
            data = json.loads(resp.read())
            _record_api_call(path, resp.status, resp.headers)
            return data
    except urllib.error.HTTPError as exc:
        _record_api_call(path, exc.code, exc.headers)
        raise


def _create_pr_api(repo: str, token: str, payload: dict) -> dict:
    """POST /repos/{repo}/pulls and return the created PR's JSON.

    On failure, raises RuntimeError with a message tailored to the common
    create_pr failure modes (missing branch, no diff between base/head, PR
    already open, repo not found) instead of surfacing GitHub's generic
    "Validation Failed" 422 body.
    """
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/pulls",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.v3+json",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen_logged(urllib.request.urlopen, req, 15) as resp:
            data = json.loads(resp.read())
            _record_api_call(f"/repos/{repo}/pulls", resp.status, resp.headers)
            return data
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        _record_api_call(f"/repos/{repo}/pulls", exc.code, exc.headers)
        try:
            body = json.loads(raw) if raw else {}
        except (ValueError, TypeError):
            body = {}
        top_message = body.get("message", "") if isinstance(body, dict) else ""
        errors = body.get("errors") if isinstance(body, dict) else None
        errors = errors if isinstance(errors, list) else []
        error_detail = " ".join(
            e.get("message", "") for e in errors if isinstance(e, dict) and e.get("message")
        )
        combined = f"{top_message} {error_detail}".lower()

        if exc.code == 404:
            raise RuntimeError(f"Repo {repo!r} not found, or token lacks access to it.") from exc
        if exc.code == 422 and "already exists" in combined:
            raise RuntimeError(
                f"{top_message or error_detail} — a PR for {payload['head']!r} may already be "
                "open; use list_github_prs or get_pr_status to find it."
            ) from exc
        if exc.code == 422 and "no commits" in combined:
            raise RuntimeError(
                f"No changes between {payload['base']!r} and {payload['head']!r} "
                "— nothing to open a PR for."
            ) from exc
        if exc.code == 422 and any(e.get("field") == "head" for e in errors):
            raise RuntimeError(
                f"Branch {payload['head']!r} not found in {repo} "
                "— push the branch before calling create_pr."
            ) from exc
        if exc.code == 422 and any(e.get("field") == "base" for e in errors):
            raise RuntimeError(f"Base branch {payload['base']!r} not found in {repo}.") from exc
        raise RuntimeError(
            f"GitHub rejected PR creation ({exc.code}): {top_message or error_detail or exc.reason}"
        ) from exc


def _gh_api_diff(path: str, token: str) -> str:
    """GET a GitHub API path and return the raw unified diff text."""
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.v3.diff",
        },
    )
    try:
        with urlopen_logged(urllib.request.urlopen, req, 30) as resp:
            text = resp.read().decode("utf-8", errors="replace")
            _record_api_call(path, resp.status, resp.headers)
            return text
    except urllib.error.HTTPError as exc:
        _record_api_call(path, exc.code, exc.headers)
        raise


def _gh_graphql(token: str, query: str, variables: dict) -> dict:
    """Execute a GitHub GraphQL query/mutation and return the parsed response."""
    payload = json.dumps({"query": query, "variables": variables}).encode()
    req = urllib.request.Request(
        "https://api.github.com/graphql",
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/vnd.github.v3+json",
        },
        method="POST",
    )
    try:
        with urlopen_logged(urllib.request.urlopen, req, 15) as resp:
            data = json.loads(resp.read())
            _record_api_call("/graphql", resp.status, resp.headers)
            return data
    except urllib.error.HTTPError as exc:
        _record_api_call("/graphql", exc.code, exc.headers)
        raise


def _parse_review_from_claude(text: str) -> dict:
    """Extract a review JSON object from Claude's response.

    Claude may wrap JSON in markdown code fences; this function strips them.
    Falls back to a minimal object if parsing fails entirely.
    """
    # Strip markdown fences if present
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence_match:
        try:
            return json.loads(fence_match.group(1))
        except json.JSONDecodeError:
            pass
    # Try the whole string
    stripped = text.strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    # Last resort: return a plain summary with no inline comments
    return {"summary": stripped[:2000], "comments": []}


async def _guild_github_token(
    guild_id: str,
    user_id: str | None = None,
    *,
    prefer_app: bool = False,
    guild_pk: int | None = None,
) -> tuple[str, str] | None:
    """Return (access_token, github_username) to act as for this guild, or None.

    When *user_id* is given, prefer that member's own GitHub token so actions
    (issue claims, PR reviews, etc.) attribute to the acting human rather than
    the guild owner. For background/automated operations (*user_id* is None),
    prefer the GitHub App installation token when configured — so automated
    comments/reviews are attributed to the App identity — and fall back to
    the guild owner's token when the App isn't configured or has no token on
    file. Issue reads and automated reviews set *prefer_app* to try the App
    first even when triggered by a human, falling back to that human on
    missing/failed App auth.
    """
    from auth_deps import get_guild_pk

    db = await get_db()
    try:
        if guild_pk is None:
            guild_pk = await get_guild_pk(db, guild_id)
        if guild_pk is None:
            return None

        if prefer_app or user_id is None:
            installation_ids = await list_installation_ids(db, guild_pk)
            installation_id = next(iter(installation_ids), None)
            await db.commit()
            try:
                app_token = await _to_thread(get_app_installation_token, installation_id)
            except Exception as exc:
                if not prefer_app:
                    raise
                logger.warning(
                    "guild=%s App token lookup failed (%s)",
                    guild_id,
                    type(exc).__name__,
                )
                app_token = None
            if app_token:
                return (app_token, get_app_slug())
            if prefer_app:
                logger.warning(
                    "guild=%s has no App token; falling back to human credentials", guild_id
                )

        if user_id is not None:
            result = await db.exec(
                select(col(GithubToken.access_token), col(GithubToken.github_username))
                .join(GuildMember, col(GuildMember.user_id) == col(GithubToken.github_user_id))
                .where(
                    col(GuildMember.guild_id) == guild_pk,
                    col(GithubToken.github_user_id) == user_id,
                )
                .limit(1)
            )
            row = result.first()
            if row:
                register_token(row.access_token, f"oauth-user:{row.github_username}")
                return (row.access_token, row.github_username)

        result = await db.exec(
            select(col(GithubToken.access_token), col(GithubToken.github_username))
            .join(GuildMember, col(GuildMember.user_id) == col(GithubToken.github_user_id))
            .where(col(GuildMember.guild_id) == guild_pk, col(GuildMember.role) == "owner")
            .limit(1)
        )
        row = result.first()
        if not row:
            return None
        register_token(row.access_token, f"oauth-guild-owner:{row.github_username}")
        return (row.access_token, row.github_username)
    finally:
        await db.close()


async def fetch_issue_state(repo: str, issue_number: int, token: str, db: Any | None = None) -> str:
    """Return the current lifecycle state (``"open"`` or ``"closed"``) of a GitHub issue.

    Used by the periodic closed-issue sweep (foreman.runner._sweep_closed_issues)
    to detect issues closed outside the webhook path (e.g. a missed delivery).
    When *db* is given, also upserts the fetched payload into the ``github_issues``
    cache so the tasks/tree UI stays in sync even when the webhook delivery
    that would normally do this was missed.
    """
    issue = await _to_thread(_gh_api, f"/repos/{repo}/issues/{issue_number}", token)
    if db is not None:
        await github_cache.upsert_issue(db, repo, issue)
    return issue.get("state", "open")


async def fetch_pr_status(repo: str, pr_number: int, token: str, db: Any | None = None) -> dict:
    """Fetch merge state, reviews, and check-runs for one PR.

    Shared by the ``get_pr_status`` tool and the periodic-check poll loop
    (foreman.runner._poll_loop), which proactively refreshes PR status for
    every non-terminal task with an open PR on each poll cycle. When *db* is
    given, also upserts the fetched payload into the ``github_pull_requests``
    cache so the tasks/tree UI stays in sync even when the webhook delivery
    that would normally do this was missed.
    """
    pr = await _to_thread(_gh_api, f"/repos/{repo}/pulls/{pr_number}", token)
    if db is not None:
        await github_cache.upsert_pr(db, repo, pr)
    reviews_raw = await _to_thread(
        _gh_api,
        f"/repos/{repo}/pulls/{pr_number}/reviews?per_page=20",
        token,
    )
    head_sha = (pr.get("head") or {}).get("sha")
    check_runs: list = []
    if head_sha:
        crs = await _to_thread(
            _gh_api,
            f"/repos/{repo}/commits/{head_sha}/check-runs?per_page=30",
            token,
        )
        if isinstance(crs, dict):
            check_runs = crs.get("check_runs", []) or []
    return {
        "number": pr["number"],
        "state": pr["state"],
        "merged": pr.get("merged", False),
        "mergeable": pr.get("mergeable"),
        "draft": pr.get("draft", False),
        "head_sha": head_sha,
        "reviews": [
            {
                "user": (r.get("user") or {}).get("login"),
                "state": r.get("state"),
                "body": (r.get("body") or "")[:300],
                "submitted_at": r.get("submitted_at"),
            }
            for r in reviews_raw
        ],
        "checks": [
            {
                "name": cr.get("name"),
                "status": cr.get("status"),
                "conclusion": cr.get("conclusion"),
                "summary": ((cr.get("output") or {}).get("summary") or "")[:300],
            }
            for cr in check_runs
        ],
    }


async def _guild_private_key_pem(guild_id: str) -> str | None:
    """Return the Ed25519 private key PEM for the guild, or None if not found."""
    from auth_deps import get_guild_pk

    db = await get_db()
    try:
        guild_pk = await get_guild_pk(db, guild_id)
        if guild_pk is None:
            return None
        result = await db.exec(
            select(col(GuildKey.private_key_pem)).where(col(GuildKey.guild_id) == guild_pk)
        )
        return result.one_or_none()
    finally:
        await db.close()


async def _worker_can_accept_task(
    db,
    *,
    guild_pk: int | None,
    worker_id: str,
    exclude_task_id: str | None = None,
) -> tuple[bool, str]:
    """Return whether a worker has immediate capacity for one more task.

    Workers do not own a backlog.  Capacity is the number of live, non-offline
    agents minus tasks already assigned and not yet picked up/finished
    (``pending``/``working``).  If the worker has no Agent rows (legacy tests or
    a worker that has registered in the DB but has not joined a socket yet), keep
    the historical behavior and let the caller's online/offline check decide.
    """
    agent_result = await db.exec(
        select(col(Agent.id), col(Agent.state), col(Agent.current_task_id)).where(
            col(Agent.worker_id) == worker_id,
            col(Agent.guild_id) == guild_pk,
            col(Agent.state) != "offline",
        )
    )
    agents = list(agent_result.all())
    if not agents:
        return True, "legacy worker has no live agent rows"

    task_filters = [
        col(Task.worker_id) == worker_id,
        col(Task.guild_id) == guild_pk,
        col(Task.state).in_(["pending", "working"]),
    ]
    if exclude_task_id:
        task_filters.append(col(Task.id) != exclude_task_id)
    task_result = await db.exec(select(col(Task.id)).where(*task_filters))
    reserved_or_running = len(list(task_result.all()))
    capacity = len(agents)
    idle_agents = [a for a in agents if a[1] == "idle" and a[2] is None]
    if reserved_or_running >= capacity:
        return (
            False,
            f"all {capacity} agent slot(s) are already reserved or working "
            f"({reserved_or_running} pending/working task(s))",
        )
    if not idle_agents:
        return False, "no idle agent slot is available"
    return True, f"{capacity - reserved_or_running} slot(s) available"


async def _select_followup_worker(
    db,
    *,
    guild_id: str,
    guild_pk: int | None = None,
    original_worker_id: str | None,
    preferred_worker_id: str | None = None,
) -> str | None:
    """Pick a worker to continue a task's branch.

    Order of preference:
      1. ``preferred_worker_id`` if it has at least one idle agent in the guild
      2. ``original_worker_id`` if it has at least one idle agent (worktree
         likely still on disk for free reuse)
      3. Any other worker in the guild with an idle agent

    Returns the chosen worker_id, or None if no idle worker is available.
    """

    async def _idle(worker_id: str) -> bool:
        if not worker_id:
            return False
        result = await db.exec(
            select(col(Agent.id))
            .join(Worker, col(Worker.id) == col(Agent.worker_id))
            .where(
                col(Agent.worker_id) == worker_id,
                col(Agent.state) == "idle",
                col(Worker.disabled).is_(False),
                col(Worker.drain_requested_at).is_(None),
            )
            .limit(1)
        )
        return result.one_or_none() is not None

    if preferred_worker_id and await _idle(preferred_worker_id):
        return preferred_worker_id
    if original_worker_id and await _idle(original_worker_id):
        return original_worker_id
    # Fallback: any other idle agent in the guild. Pick the worker_id of the
    # first idle agent we find — repos are configured per-worker, but for now
    # the foreman trusts that a guild's workers cover the same repo set.
    if guild_pk is None:
        from auth_deps import get_guild_pk

        guild_pk = await get_guild_pk(db, guild_id)
    result = await db.exec(
        select(col(Agent.worker_id))
        .join(Worker, col(Worker.id) == col(Agent.worker_id))
        .where(
            col(Agent.guild_id) == guild_pk,
            col(Agent.state) == "idle",
            col(Agent.worker_id).is_not(None),
            col(Worker.disabled).is_(False),
            col(Worker.drain_requested_at).is_(None),
        )
        .limit(1)
    )
    return result.one_or_none()


async def maybe_post_plan_comment(guild_id: str, task_id: str, last_text: str) -> None:
    """Post plan output as a GitHub issue comment when a plan-phase task completes."""
    logger = logging.getLogger(__name__)
    try:
        db = await get_db()
        try:
            result = await db.exec(
                select(col(Task.phase), col(Task.issue_number), col(Task.issue_repo)).where(
                    col(Task.id) == task_id
                )
            )
            row = result.first()
        finally:
            await db.close()

        if not row or row.phase != "plan":
            return
        issue_number = row.issue_number
        issue_repo = row.issue_repo
        if not issue_number or not issue_repo:
            return
        if not last_text:
            logger.warning("plan comment: task %s has no output to post", task_id)
            return

        creds = await _guild_github_token(guild_id)
        if not creds:
            logger.warning("plan comment: no GitHub token for guild %s", guild_id)
            return
        token, _ = creds

        body = f"## \U0001f4cb Plan from task `{task_id}`\n\n{last_text}"
        await _to_thread(
            _gh_api_post,
            f"/repos/{issue_repo}/issues/{issue_number}/comments",
            token,
            {"body": body},
        )
        logger.info("plan comment posted to %s#%s for task %s", issue_repo, issue_number, task_id)
    except Exception as exc:
        logger.warning("plan comment failed for task %s: %s", task_id, exc)


async def _resolve_issue_title(
    guild_id: str, issue_repo: str, issue_number: int, fallback: str
) -> str:
    """Best-effort live GitHub title lookup for Discord thread naming.

    Falls back to *fallback* (the task's own name/description) on a missing
    token or any API failure, so a slow or failing GitHub call never blocks
    thread creation.
    """
    try:
        creds = await _guild_github_token(guild_id)
        if not creds:
            return fallback
        token, _ = creds
        issue = await _to_thread(_gh_api, f"/repos/{issue_repo}/issues/{issue_number}", token)
        return issue.get("title") or fallback
    except Exception:
        logger.warning(
            "issue title lookup failed repo=%s number=%s",
            issue_repo,
            issue_number,
            exc_info=True,
        )
        return fallback


async def notify_discord_task_assigned(
    guild_id: str,
    task_id: str,
    fallback_title: str,
    issue_repo: str | None = None,
    issue_number: int | None = None,
) -> None:
    """Notify Discord that a task was assigned, routing to the right thread.

    When *issue_repo*/*issue_number* are given, resolves (or creates) the
    issue's Discord thread as soon as a task is assigned — this is what moves
    thread creation earlier in the lifecycle; previously the first per-issue
    Discord thread only appeared when a PR was opened. This whole coroutine
    (including the GitHub title lookup) only ever runs via ``spawn``, which
    schedules it with ``asyncio.create_task`` and never awaits it in the
    caller's context — so a slow GitHub API call delays this background task,
    not the tool call that triggered it.

    When they're omitted, the GitHub title lookup is skipped and this falls
    back to the task's own ``"task_stream"`` thread (see
    ``discord_notifier.notify_task_stream_event``) — every task gets a
    Discord thread of some kind, whether or not it has a linked GitHub issue.

    Skips entirely when Discord notifications aren't configured.
    """
    if not discord_notifier.is_configured():
        return
    description = f"Foreman assigned task `{task_id}`."
    if issue_repo and issue_number is not None:
        title = await _resolve_issue_title(guild_id, issue_repo, issue_number, fallback_title)
        prefix = f"#{issue_number}: "
        thread_name = prefix + title[: 100 - len(prefix)]
        description = f"Foreman assigned task `{task_id}` on {issue_repo}#{issue_number}: {title}"
        await discord_notifier.notify_event(
            "task-assigned",
            title=f"Task assigned: #{issue_number}",
            description=description,
            issue_repo=issue_repo,
            issue_number=issue_number,
            thread_name=thread_name,
            ps_guild_slug=guild_id,
            task_id=task_id,
        )
        return

    await discord_notifier.notify_task_stream_event(
        guild_id,
        task_id,
        "task-assigned",
        title=f"Task assigned: {task_id}",
        description=description,
    )


def _spawn_discord_task_assigned(
    guild_id: str,
    inp: dict,
    task_id: str,
    fallback_title: str,
) -> None:
    """Fire off ``notify_discord_task_assigned`` for a just-assigned task.

    Shared by both branches of ``assign_task`` (re-assign vs. newly created
    task). Always spawns: every assigned task gets a Discord notification,
    routed to its linked issue's thread when the tool call carries
    ``issue_repo``/``issue_number``, or to its own task-stream thread
    otherwise (standalone tasks created without a GitHub issue, e.g. from
    Discord chat — see ``notify_discord_task_assigned``).
    """
    spawn(
        notify_discord_task_assigned(
            guild_id,
            task_id,
            fallback_title,
            issue_repo=inp.get("issue_repo"),
            issue_number=int(inp["issue_number"]) if inp.get("issue_number") is not None else None,
        ),
        name=f"discord.task-assigned:{task_id}",
    )


async def notify_discord_followup(
    issue_repo: str | None,
    issue_number: int | None,
    task_id: str,
    instructions: str,
) -> None:
    """Post a follow-up notification into the task's existing Discord thread.

    Uses ``notify_existing_thread`` rather than ``notify_event``: the thread
    should already exist from ``assign_task``, so a missing thread here
    falls back to the flat channel instead of spawning a new one. *task_id*
    lets the notifier resolve the canonical thread even when the task has no
    issue linkage (PR-only work).
    """
    if not discord_notifier.is_configured():
        return
    await discord_notifier.notify_existing_thread(
        "task-followup",
        title=f"Follow-up sent: {task_id}",
        description=f"Follow-up dispatched for task `{task_id}`: {instructions[:500]}",
        issue_repo=issue_repo,
        issue_number=issue_number,
        task_id=task_id,
    )


async def notify_discord_redirect(
    issue_repo: str | None,
    issue_number: int | None,
    task_id: str,
    instructions: str,
) -> None:
    """Post a redirect notification into the task's existing Discord thread.

    See ``notify_discord_followup`` — same existing-thread-only routing.
    """
    if not discord_notifier.is_configured():
        return
    await discord_notifier.notify_existing_thread(
        "task-redirect",
        title=f"Task redirected: {task_id}",
        description=f"Redirect sent for task `{task_id}`: {instructions[:500]}",
        issue_repo=issue_repo,
        issue_number=issue_number,
        task_id=task_id,
    )


async def notify_discord_task_finalized(
    issue_repo: str | None,
    issue_number: int | None,
    task_id: str,
    state: str,
    reason: str | None = None,
) -> None:
    """Post a task-closed notification into the task's existing Discord thread.

    Covers the outcomes that never trigger a notification anywhere else:
    ``finalize_task(outcome="failed")`` and ``cancel_task`` both closed a task
    out silently before this — unlike a successful finish, which is already
    covered by ``handle_task_complete``'s ``task-complete`` notification (#920).
    See ``notify_discord_followup`` — same existing-thread-only routing.
    """
    if not discord_notifier.is_configured():
        return
    verb = "cancelled" if state == "cancelled" else "failed"
    description = f"Task `{task_id}` was {verb}."
    if reason:
        description += f" Reason: {reason[:400]}"
    await discord_notifier.notify_existing_thread(
        f"task-{verb}",
        title=f"Task {verb}: {task_id}",
        description=description,
        issue_repo=issue_repo,
        issue_number=issue_number,
        task_id=task_id,
    )


# ---------------------------------------------------------------------------
# review_pr_internal helpers
# ---------------------------------------------------------------------------

_PR_URL_RE = re.compile(r"https://github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)/?$")

_GQL_PR_THREADS = """
query GetPRThreads($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviewThreads(first: 100) {
        nodes {
          id
          isResolved
          comments(first: 10) {
            nodes {
              databaseId
              pullRequestReview { databaseId }
            }
          }
        }
      }
    }
  }
}
"""

_GQL_RESOLVE_THREAD = """
mutation ResolveThread($threadId: ID!) {
  resolveReviewThread(input: {threadId: $threadId}) {
    thread { id isResolved }
  }
}
"""


async def _supersede_prior_bot_reviews(
    pr_repo: str, pr_number: int, bot_username: str, token: str
) -> int:
    """Resolve prior inline threads from previous bot reviews.

    Before a new review is posted this function:
    1. Fetches all existing reviews and filters to those authored by ``bot_username``.
    2. Resolves any unresolved inline threads that belong to those reviews via
       the GitHub GraphQL ``resolveReviewThread`` mutation.

    Returns the count of threads resolved. Errors in individual steps are
    logged as warnings rather than raised so that the main review post is never
    blocked by a cleanup failure.
    """
    reviews = await _to_thread(_gh_api, f"/repos/{pr_repo}/pulls/{pr_number}/reviews", token)
    if not isinstance(reviews, list):
        return 0

    bot_reviews = [r for r in reviews if (r.get("user") or {}).get("login") == bot_username]
    if not bot_reviews:
        return 0

    bot_review_ids = {r["id"] for r in bot_reviews}

    # Resolve unresolved inline threads that belong to our prior reviews.
    threads_resolved = 0
    owner, repo_name = pr_repo.split("/", 1)
    try:
        gql_result = await _to_thread(
            _gh_graphql,
            token,
            _GQL_PR_THREADS,
            {"owner": owner, "repo": repo_name, "number": pr_number},
        )
        threads = (
            gql_result.get("data", {})
            .get("repository", {})
            .get("pullRequest", {})
            .get("reviewThreads", {})
            .get("nodes", [])
        )
        for thread in threads:
            if thread.get("isResolved"):
                continue
            comments = thread.get("comments", {}).get("nodes", [])
            if any(
                (c.get("pullRequestReview") or {}).get("databaseId") in bot_review_ids
                for c in comments
            ):
                try:
                    await _to_thread(
                        _gh_graphql,
                        token,
                        _GQL_RESOLVE_THREAD,
                        {"threadId": thread["id"]},
                    )
                    threads_resolved += 1
                    logger.info(
                        "review_pr: resolved thread %s on %s#%d",
                        thread["id"],
                        pr_repo,
                        pr_number,
                    )
                except Exception as exc:
                    logger.warning("review_pr: failed to resolve thread %s: %s", thread["id"], exc)
    except Exception as exc:
        logger.warning(
            "review_pr: GraphQL thread resolution failed for %s#%d: %s",
            pr_repo,
            pr_number,
            exc,
        )

    return threads_resolved


# ---------------------------------------------------------------------------
# Auto-dismissal of stale changes_requested reviews on push
# ---------------------------------------------------------------------------

# Gates dismissing a bot's changes_requested review when the PR branch receives
# a new push (webhooks.py's pull_request/synchronize handler). Off by default —
# operators opt in once they trust the heuristic.
_AUTO_DISMISS_ENV = "AUTO_DISMISS_CHANGES_REQUESTED"
# When set, an extra commit fetch gates dismissal on the head commit message
# mentioning one of _FIX_KEYWORDS, rather than dismissing on any push.
_AUTO_DISMISS_REQUIRE_FIX_KEYWORD_ENV = "AUTO_DISMISS_REQUIRE_FIX_KEYWORD"
_FIX_KEYWORDS = ("fix", "address", "resolve", "correct")


def _auto_dismiss_enabled() -> bool:
    flag = os.environ.get(_AUTO_DISMISS_ENV, "").strip().lower()
    return flag in ("1", "true", "yes", "on")


def _auto_dismiss_requires_fix_keyword() -> bool:
    flag = os.environ.get(_AUTO_DISMISS_REQUIRE_FIX_KEYWORD_ENV, "").strip().lower()
    return flag in ("1", "true", "yes", "on")


def _commit_message_mentions_fix(message: str) -> bool:
    lowered = message.lower()
    return any(keyword in lowered for keyword in _FIX_KEYWORDS)


async def maybe_dismiss_stale_changes_requested_review(
    guild_id: str,
    pr_repo: str,
    pr_number: int,
    push_updated_at: str | None,
    head_sha: str | None,
) -> str | None:
    """Dismiss this guild's bot's stale ``CHANGES_REQUESTED`` review on *pr_number*.

    Called from the webhook receiver on ``pull_request``/``synchronize`` — the
    friction this addresses is that a changes_requested review stays blocking
    even after the author pushes a fix. Gated by ``AUTO_DISMISS_CHANGES_REQUESTED``
    (default off, see :func:`_auto_dismiss_enabled`). Only ever targets the review
    belonging to this guild's own bot identity (the GitHub App installation, or
    the guild owner's token when no App is configured — see
    :func:`_guild_github_token`) — never a human reviewer's, and only when the
    review predates *push_updated_at* so an in-flight review can't be raced.

    Returns the bot's login on success, ``None`` when disabled, no eligible
    review was found, or the GitHub API call failed (logged, never raised —
    dismissal is best-effort and must not block the rest of the webhook flow).
    """
    if not _auto_dismiss_enabled():
        return None
    if not push_updated_at:
        return None
    try:
        push_ts = datetime.fromisoformat(push_updated_at.replace("Z", "+00:00"))
    except ValueError:
        return None

    creds = await _guild_github_token(guild_id)
    if creds is None:
        return None
    token, bot_login = creds

    try:
        reviews = await _to_thread(
            _gh_api, f"/repos/{pr_repo}/pulls/{pr_number}/reviews?per_page=50", token
        )
    except urllib.error.HTTPError:
        logger.warning(
            "auto-dismiss: failed to fetch reviews for %s#%d", pr_repo, pr_number, exc_info=True
        )
        return None
    if not isinstance(reviews, list):
        return None

    # Only the bot's *latest* review reflects its current (possibly superseded)
    # state — an older changes_requested review the bot itself later approved
    # must not be treated as still-blocking.
    bot_reviews = sorted(
        (
            r
            for r in reviews
            if isinstance(r, dict)
            and ((r.get("user") or {}).get("login") or "").lower() == bot_login.lower()
        ),
        key=lambda r: r.get("submitted_at") or "",
    )
    if not bot_reviews:
        return None
    latest = bot_reviews[-1]
    if (latest.get("state") or "").upper() != "CHANGES_REQUESTED":
        return None

    submitted_at = latest.get("submitted_at")
    if not submitted_at:
        return None
    try:
        submitted_ts = datetime.fromisoformat(submitted_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if submitted_ts >= push_ts:
        return None

    if _auto_dismiss_requires_fix_keyword():
        if not head_sha:
            return None
        try:
            commit = await _to_thread(_gh_api, f"/repos/{pr_repo}/commits/{head_sha}", token)
        except urllib.error.HTTPError:
            return None
        message = (commit.get("commit") or {}).get("message") or ""
        if not _commit_message_mentions_fix(message):
            return None

    review_id = latest.get("id")
    logger.info(
        "Dismissing stale changes_requested review for PR #%s (review=%s repo=%s bot=%s)",
        pr_number,
        review_id,
        pr_repo,
        bot_login,
    )
    try:
        await _to_thread(
            _gh_api_post,
            f"/repos/{pr_repo}/pulls/{pr_number}/reviews/{review_id}/dismissals",
            token,
            {
                "message": "Automatically dismissed: new commits were pushed to address this review.",
                "event": "DISMISS",
            },
            "PUT",
        )
    except urllib.error.HTTPError:
        logger.warning(
            "auto-dismiss: failed to dismiss review %s on %s#%d",
            review_id,
            pr_repo,
            pr_number,
            exc_info=True,
        )
        return None
    return bot_login


# ---------------------------------------------------------------------------
# A2A agent call helpers
# ---------------------------------------------------------------------------


async def _message_discord_bot(inp: dict, db) -> tuple[str, bool]:
    """Send a message to a Discord bot user (see ``message_discord_bot`` in
    ``foreman/tools_schema.py``). Returns ``(result_text, is_error)``."""
    bot_user_id = inp.get("bot_user_id") or ""
    message = inp.get("message") or ""
    delivery_method = inp.get("delivery_method") or "channel"

    if not bot_user_id:
        return "message_discord_bot requires bot_user_id", True
    if not message:
        return "message_discord_bot requires message", True

    result = await db.exec(select(User).where(col(User.id) == bot_user_id))
    user = result.one_or_none()
    if user is None:
        return f"No user found with id {bot_user_id!r}.", True
    if not user.is_bot or user.bot_provider != "discord":
        return (
            f"User {bot_user_id!r} is not a Discord bot "
            f"(is_bot={user.is_bot}, bot_provider={user.bot_provider!r})."
        ), True
    if not user.discord_channel_id:
        return f"Bot {bot_user_id!r} has no discord_channel_id configured.", True

    content = message
    if delivery_method == "mention":
        discord_user_id = (user.bot_metadata or {}).get("discord_user_id")
        if not discord_user_id:
            return (
                f"Bot {bot_user_id!r} has no discord_user_id in bot_metadata for mention delivery."
            ), True
        content = f"<@{discord_user_id}> {message}"

    response = await discord_notifier.post(
        f"/channels/{user.discord_channel_id}/messages", {"content": content}
    )
    if response is None:
        return f"Failed to send Discord message to bot {bot_user_id!r}.", True

    return (
        json.dumps(
            {
                "bot_user_id": bot_user_id,
                "channel_id": user.discord_channel_id,
                "delivery_method": delivery_method,
                "message_id": response.get("id") if isinstance(response, dict) else None,
            }
        ),
        False,
    )


def _fetch_agent_card(card_url: str) -> dict:
    """Fetch and parse an A2A agent card from a well-known URL."""
    req = urllib.request.Request(
        card_url,
        headers={"Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read())


def _post_agent_task(task_url: str, body: bytes) -> dict:
    """POST a JSON-RPC tasks/send payload to an A2A agent and return the result dict."""
    req = urllib.request.Request(
        task_url,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read())
    if "error" in data:
        err = data["error"]
        raise RuntimeError(f"Agent error {err.get('code')}: {err.get('message', 'unknown')}")
    return data.get("result", data)


# ---------------------------------------------------------------------------
# spawn_worker implementation — exposed to the parent foreman via FOREMAN_TOOLS
# and invoked by the Discord /worker-spawn command. Spawned workers are
# auto-reaped by worker_lifecycle.idle_worker_reaper() after a period of
# inactivity; parameters omitted from the call fall back through resolve_spawn
# to the guild baseline, or to *user_id*'s settings layered over it when the
# spawn is a named human's own request (see the user_id docstring below).
# ---------------------------------------------------------------------------


async def spawn_worker(
    inp: dict,
    guild_id: str,
    guild_pk: int | None,
    db,
    user_id: str | None = None,
) -> tuple[str, bool]:
    """Spawn a new worker container.

    Asynchronous: this coroutine returns as soon as the container/ECS task has
    been started, not once the worker is online. The worker process itself
    takes about 2 minutes to come up and register before it can pick up
    assigned tasks.

    *user_id* identifies the human who directly asked for this worker — a
    Discord ``/worker-spawn`` caller, say. It both stamps the new ``Worker``
    row for ownership and selects that user's ``spawn_settings`` layer, so
    their own launch reproduces the setup they configured for themselves.

    Pass ``None`` — as the foreman's own ``spawn_worker`` tool does — when the
    spawn is not a specific person's request. An autonomous spawn ("no worker
    covers these repos, stand one up") is guild work: it takes the guild
    baseline, not the personal repo/tool/env choices of whoever happened to be
    in the conversation. The tool's explicit ``repos``/``tools``/
    ``agent_count`` arguments remain the way to deviate from that baseline.

    Returns (result_text, is_error).
    """
    from spawn_config import SpawnLayer, merge_layers, resolve_spawn  # noqa: PLC0415

    custom_name: str | None = inp.get("name")

    # One resolution path: call args over *user_id*'s spawn_settings (when a
    # user is named) over the guild baseline (see spawn_config). Anything the
    # call omits falls back down
    # the layers, so "spawn a worker" works without restating config.
    call = SpawnLayer(
        repos=inp.get("repos") or None,
        tools=inp.get("tools") or None,
        agent_count=inp.get("agent_count"),
    )
    resolved = (
        await resolve_spawn(db, guild_pk, user_id, call)
        if guild_pk is not None
        else merge_layers([call])
    )
    repos = resolved.repos
    tools_list = resolved.tools
    # "Spawn a worker" means one agent unless asked for more; without this the
    # worker falls through to config's max_agents default (4). ponytail: 1 slot.
    agent_count = resolved.agent_count if resolved.agent_count is not None else 1
    if not repos:
        return (
            "spawn_worker requires at least one repo in the 'repos' list — this guild has "
            "no recorded spawn defaults to fall back on."
        ), True

    if guild_pk is not None:
        from worker_lifecycle import check_worker_spawn_cooldown  # noqa: PLC0415

        remaining = await check_worker_spawn_cooldown(db, guild_pk)
        if remaining is not None:
            minutes = max(1, math.ceil(remaining.total_seconds() / 60))
            return (
                "Worker spawn cooldown active. Try again in "
                f"{minutes} minute{'s' if minutes != 1 else ''}."
            ), True

    worker_id = "w-" + secrets.token_hex(3)
    auth_token = secrets.token_urlsafe(32)
    worker_name = custom_name or worker_display_name(worker_id, None)
    created_at = datetime.now(UTC)
    db.add(
        Worker(
            id=worker_id,
            guild_id=guild_pk or 0,
            repos=json.dumps(repos),
            state="launching",
            created_at=created_at,
            auth_token=auth_token,
            name=worker_name,
            user_id=user_id,
        )
    )
    await db.commit()
    await broadcast_msg(
        guild_id, WorkerStateMsg(workerId=worker_id, state="launching", name=worker_name)
    )

    # Worker-facing env vars come from the resolved spawn_settings (guild
    # baseline + user override), already merged in spawn_config. tool_env_vars
    # still reach the worker via /guilds/{id}/foreman/env-vars at startup.
    env = build_spawn_worker_env(
        guild_id=guild_id,
        repos=repos,
        worker_name=worker_name,
        source_env=dict(os.environ),
        worker_id=worker_id,
        auth_token=auth_token,
        agent_count=agent_count,
        tools=tools_list or None,
        extra_env=resolved.env_vars or None,
    )

    try:
        spawned = await worker_runtime.start_worker_container(env=env, guild_id=guild_id)
        # Persist the spawn handle and version so the lifecycle module can
        # force-kill this container/task if the backend is redeployed with a
        # different version (or the worker idles past the reap timeout).
        from worker_lifecycle import record_worker_spawn as _record_worker_spawn  # noqa: PLC0415

        await _record_worker_spawn(
            db,
            worker_id,
            spawned.handle,
        )
        result_text = json.dumps(
            {
                "worker_id": worker_id,
                "container_id": spawned.short_id,
                "runtime": spawned.runtime,
                "repos": repos,
                "name": worker_name,
            }
        )
        logger.info(
            "spawn_worker: guild=%s worker_id=%s runtime=%s container=%s repos=%s",
            guild_id,
            worker_id,
            spawned.runtime,
            spawned.short_id,
            repos,
        )
        return result_text, False
    except ImportError:
        await db.exec(
            update(Worker).where(col(Worker.id) == worker_id).values(state="spawn_failed")
        )
        await db.commit()
        await broadcast_msg(
            guild_id, WorkerStateMsg(workerId=worker_id, state="spawn_failed", name=worker_name)
        )
        sdk = "boto3" if worker_runtime.ecs_enabled() else "Docker SDK"
        return (
            f"Worker pre-registered as {worker_id} but the {sdk} is not "
            "installed on the backend — container was NOT started. "
            f"To start manually: PIONEER_WORKER_ID={worker_id} "
            f"PIONEER_AUTH_TOKEN={auth_token} "
            "<worker-start-command>"
        ), True
    except Exception as exc:
        await db.exec(
            update(Worker).where(col(Worker.id) == worker_id).values(state="spawn_failed")
        )
        await db.commit()
        await broadcast_msg(
            guild_id, WorkerStateMsg(workerId=worker_id, state="spawn_failed", name=worker_name)
        )
        return (f"Worker pre-registered as {worker_id} but failed to start container: {exc}"), True


# ---------------------------------------------------------------------------
# Tool executor
# ---------------------------------------------------------------------------


async def exec_tools(
    guild_id: str,
    tool_uses: list,
    user_id: str | None = None,
    *,
    conversation_id: int | None = None,
) -> list:
    """Execute tool calls from the foreman AI and return tool-result blocks.

    Independent tool calls in the same batch run concurrently — each opens its
    own DB session and the GitHub helpers already hop to a thread pool, so
    parallelism is safe and reduces user-visible latency when Claude emits
    several tools in one turn (a common case for read-only lookups).
    Results are returned in the same order as *tool_uses* to match the
    Anthropic API's tool_result contract.

    *user_id* identifies the human whose foreman session is running. It's
    stamped onto any tasks created by ``create_task`` / ``assign_task`` so
    worker-driven events later route back to the same user thread.
    """

    async def resolve_guild_pk() -> int | None:
        from auth_deps import get_guild_pk

        db = await get_db()
        try:
            return await get_guild_pk(db, guild_id)
        finally:
            await db.close()

    # Share only identity resolution; each tool keeps its own session and error handling.
    guild_pk_lookup = (
        asyncio.create_task(resolve_guild_pk(), name=f"foreman.tool-guild:{guild_id}")
        if sum(tu.name in _TOOL_REGISTRY for tu in tool_uses) > 1
        else None
    )
    coros = [
        _exec_one_tool(
            guild_id,
            tu,
            user_id,
            conversation_id=conversation_id,
            guild_pk_lookup=guild_pk_lookup,
        )
        for tu in tool_uses
    ]
    try:
        return list(await asyncio.gather(*coros))
    finally:
        if guild_pk_lookup is not None:
            guild_pk_lookup.cancel()
            await asyncio.gather(guild_pk_lookup, return_exceptions=True)


def _full_log_content(data_json: str | None) -> str | None:
    """Extract the full, untruncated content from a TaskLog.data JSON blob.

    Runners store the complete tool input/output in ``data`` while ``line``
    holds a short display summary; this recovers the full text so it can be
    surfaced to the Foreman via get_task_status.
    """
    if not data_json:
        return None
    try:
        detail = json.loads(data_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(detail, dict):
        return None
    for key in ("output", "fullText", "input"):
        val = detail.get(key)
        if isinstance(val, str) and val:
            return val
        if val is not None:
            return json.dumps(val, default=_json_default)
    return None


async def _resolve_bedrock_model_id(db, provider: str | None, model: str | None) -> str | None:
    """For Bedrock workers, swap a short models.dev model ID for the canonical
    inference-profile ARN stored in the catalog.

    The Claude CLI on Bedrock requires the full ARN; short IDs are rejected by
    the InvokeModel API. No-op for non-Bedrock providers or when *model* is
    unset. Falls back to the short ID (with a warning) when no ARN is on file.
    """
    if provider != "bedrock" or not model:
        return model
    from models import ModelCatalog  # noqa: PLC0415

    bedrock_id_result = await db.exec(
        select(col(ModelCatalog.bedrock_model_id)).where(
            col(ModelCatalog.provider) == "bedrock",
            col(ModelCatalog.model_id) == model,
        )
    )
    resolved = bedrock_id_result.one_or_none()
    if resolved:
        return resolved
    logger.warning(
        "no Bedrock ARN for model %r "
        "(catalog may need a refresh with AWS credentials configured) "
        "— using short ID as fallback; worker may fail at inference time",
        model,
    )
    return model


# ---------------------------------------------------------------------------
# ForemanTool registry
# ---------------------------------------------------------------------------


class ForemanTool:
    """Binding of a tool name, its required execution context, and its handler.

    Every handler has the uniform signature ``(inp, ctx: ToolContext) ->
    (result_text, is_error)`` (issue #1241). ``context`` still records which
    of the three legacy context *kinds* the tool needs — ``_CTX_DB``,
    ``_CTX_GITHUB``, ``_CTX_NONE`` — since ``_exec_one_tool`` uses it to
    decide whether to resolve GitHub credentials before dispatch; it no
    longer changes the handler's call signature.
    """

    __slots__ = ("name", "context", "handler")

    def __init__(self, name: str, context: str, handler) -> None:
        self.name = name
        self.context = context
        self.handler = handler


_CTX_DB = "db"
_CTX_GITHUB = "github"
_CTX_NONE = "none"


# ---------------------------------------------------------------------------
# DB tool handlers
# ---------------------------------------------------------------------------


async def _handle_create_task(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    guild_id, guild_pk, db, user_id = ctx.guild_id, ctx.guild_pk, ctx.db, ctx.user_id
    # No lock needed: creates an unassigned task (worker_id=None) so
    # there is no worker state to race on. Task ID collisions are
    # statistically negligible and caught by the DB unique constraint.
    name = (inp.get("name") or "")[:80]
    desc = inp.get("description", name)
    phase = inp.get("phase", "execute")
    task_id = "t-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    created_at = datetime.now(UTC)
    # A run's pinned conversation wins over the user's unrelated latest one.
    conversation_id = ctx.conversation_id
    if conversation_id is None and guild_pk is not None and user_id:
        conversation = await create_conversation(db, guild_pk, user_id, name=name)
        conversation_id = conversation.id
    db.add(
        Task(
            id=task_id,
            worker_id=None,
            guild_id=guild_pk or 0,
            name=name,
            description=desc,
            tool="claude",
            state="pending",
            phase=phase,
            issue_number=inp.get("issue_number"),
            issue_repo=inp.get("issue_repo"),
            pr_number=inp.get("pr_number"),
            pr_repo=inp.get("pr_repo"),
            pr_url=inp.get("pr_url"),
            created_at=created_at,
            user_id=user_id,
        )
    )
    await db.flush()  # task row must exist before its link (FK)
    if conversation_id is not None:
        db.add(ConversationTask(conversation_id=conversation_id, task_id=task_id))
    await db.flush()
    await link_task_context(db, task_id)
    await db.commit()
    await ctx.events.broadcast(
        guild_id,
        TaskCreatedMsg(
            taskId=task_id,
            name=name,
            description=desc,
            phase=phase,
            state="pending",
            createdAt=created_at.isoformat(),
            conversationId=conversation_id,
        ).model_dump(by_alias=True, exclude_none=True),
    )
    return (
        f"Task {task_id} created: '{name}'. Reference this task_id in assign_task.",
        False,
    )


async def _handle_assign_task(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    guild_id, guild_pk, db, user_id = ctx.guild_id, ctx.guild_pk, ctx.db, ctx.user_id
    wid = inp["worker_id"]
    desc = inp.get("description", "")
    phase = inp.get("phase", "execute")
    requested_tool: str | None = inp.get("tool")
    # model is resolved from tier, never read from inp (not in schema).
    model: str | None = None
    requested_tier: str | None = inp.get("tier") or None
    provider = inp.get("provider") or None
    existing_task_id = inp.get("task_id")
    result_text = ""
    is_error = False
    existing_linkage: (
        tuple[int | None, str | None, int | None, str | None, str | None, str | None, str] | None
    ) = None
    if existing_task_id:
        existing_linkage_result = await db.exec(
            select(
                col(Task.issue_number),
                col(Task.issue_repo),
                col(Task.pr_number),
                col(Task.pr_repo),
                col(Task.branch),
                col(Task.pr_url),
                col(Task.phase),
            ).where(col(Task.id) == existing_task_id, col(Task.guild_id) == guild_pk)
        )
        existing_linkage = existing_linkage_result.one_or_none()

    effective_issue_number = inp.get("issue_number")
    effective_issue_repo = inp.get("issue_repo")
    effective_pr_number = inp.get("pr_number")
    effective_pr_repo = inp.get("pr_repo")
    effective_branch = inp.get("branch")
    effective_pr_url = inp.get("pr_url")
    effective_head_sha = inp.get("head_sha")
    if existing_linkage:
        (
            existing_issue_number,
            existing_issue_repo,
            existing_pr_number,
            existing_pr_repo,
            existing_branch,
            existing_pr_url,
            existing_phase,
        ) = existing_linkage
        if "phase" not in inp:
            phase = existing_phase
        if effective_issue_number is None:
            effective_issue_number = existing_issue_number
        if not effective_issue_repo:
            effective_issue_repo = existing_issue_repo
        if effective_pr_number is None:
            effective_pr_number = existing_pr_number
        if not effective_pr_repo:
            effective_pr_repo = existing_pr_repo
        if not effective_branch:
            effective_branch = existing_branch
        if not effective_pr_url:
            effective_pr_url = existing_pr_url

    guild_result = await db.exec(select(col(Guild.primary_repo)).where(col(Guild.id) == guild_pk))
    primary_repo: str | None = guild_result.one_or_none()
    target_repo = effective_pr_repo or effective_issue_repo
    repos: list[str] = inp.get("repos") or ([target_repo] if target_repo else [])
    if not repos and primary_repo:
        repos = [primary_repo]
    worker_result = await db.exec(
        select(
            col(Worker.id),
            col(Worker.repos),
            col(Worker.org),
            col(Worker.tools),
            col(Worker.provider),
            col(Worker.user_id),
        ).where(col(Worker.id) == wid, col(Worker.guild_id) == guild_pk)
    )
    worker_row = worker_result.one_or_none()
    if not worker_row:
        return f"Worker {wid} not found — task NOT queued.", True

    worker_tools: list[str] = json.loads(worker_row.tools or "[]")
    worker_provider: str | None = worker_row.provider
    worker_user_id: str | None = worker_row.user_id

    # Resolve the tool FIRST — before computing the model tier or
    # auto-selecting a model — so both are derived from the tool the
    # worker actually has, never from a "claude" placeholder. A worker
    # with tools=["pi"] must never end up with a claude model_tier.
    if requested_tool is None:
        tool = worker_tools[0] if worker_tools else "claude"
    elif worker_tools and requested_tool not in worker_tools:
        available = ", ".join(worker_tools)
        result_text = (
            f"Worker {wid} does not support tool {requested_tool!r}. Available tools: {available}"
        )
        is_error = True
        tool = requested_tool
    else:
        # requested_tool is set and either matches worker_tools or the
        # worker is legacy (no tools registered) — accept it as-is.
        tool = requested_tool

    # Worker-tool defaults live in spawn_settings, not foreman_config.
    if tool in {"pi", "codex"} and (provider is None or model is None):
        provider, model = await _apply_spawn_tool_defaults(
            db,
            guild_pk=guild_pk,
            user_id=worker_user_id,
            tool=tool,
            provider=provider,
            model=model,
        )

    from util.model_tiers import select_model_tier as _select_tier  # noqa: PLC0415

    model_tier = _select_tier(phase, complexity_hint=requested_tier)

    # Filter model selection to only provider-compatible models.
    # Pi already has its own default model/provider selection; don't second-guess it.
    if worker_provider and tool != "pi" and not is_error:
        from models import ModelCatalog  # noqa: PLC0415

        if model:
            catalog_check = await db.exec(
                select(col(ModelCatalog.model_id)).where(
                    col(ModelCatalog.provider) == worker_provider,
                    col(ModelCatalog.model_id) == model,
                )
            )
            if catalog_check.one_or_none() is None:
                result_text = (
                    f"Model {model!r} is not available for provider "
                    f"{worker_provider!r}. Use GET /api/models to see "
                    "available models for each provider."
                )
                is_error = True
        else:
            # Auto-select: use pre-computed model_tier → best model from catalog.
            from util.model_tiers import get_model_for_tier  # noqa: PLC0415
            from util.models_dev import get_providers_from_db  # noqa: PLC0415

            catalog = await get_providers_from_db(db)
            model = get_model_for_tier(model_tier, worker_provider, catalog)
    # For Bedrock workers, resolve the short model ID to the
    # canonical inference-profile ARN the Claude CLI requires.
    if not is_error and tool != "pi":
        model = await _resolve_bedrock_model_id(db, worker_provider, model)
    if not is_error and repos:
        worker_repos: list[str] = json.loads(worker_row.repos or "[]")
        worker_org: str | None = worker_row.org
        worker_org_prefixes = tuple(
            f"{org.strip()}/" for org in (worker_org or "").split(",") if org.strip()
        )
        unreachable = [
            r
            for r in repos
            if r not in worker_repos
            and not (worker_org_prefixes and r.startswith(worker_org_prefixes))
        ]
        if unreachable:
            result_text = (
                f"Worker {wid} cannot access repo(s) {unreachable} — "
                f"task NOT queued. Worker has {len(worker_repos)} registered "
                f"repo(s) and org={worker_org!r}. Choose a worker that has "
                f"access to these repos, or omit repos to use the worker's "
                f"full configured list."
            )
            is_error = True
    if not is_error:
        # Prevent two concurrent foreman runs from double-assigning
        # the same idle worker.  Lock covers the window from worker
        # selection through task row written + worker notified.
        assign_lock_key = f"assign_task:{wid}"
        assign_lock_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
        lock_acquired = await LockService(db).acquire(
            assign_lock_key, owner=assign_lock_id, ttl_seconds=60
        )
        await db.commit()
        if not lock_acquired:
            return (
                f"Worker {wid} is already being assigned a task by a concurrent "
                "foreman run. Retry after the current assignment completes.",
                True,
            )
        try:
            # Re-check worker availability inside the lock to close the
            # TOCTOU window: two concurrent foremen may have both seen the
            # worker as available before either acquired the lock.
            worker_recheck = await db.exec(
                select(col(Worker.id))
                .where(
                    col(Worker.id) == wid,
                    col(Worker.state) != "offline",
                    col(Worker.disabled).is_(False),
                    col(Worker.drain_requested_at).is_(None),
                )
                .limit(1)
            )
            parent_task_id = inp.get("parent_task_id")
            if not worker_recheck.one_or_none():
                result_text = (
                    f"Worker {wid} went offline — task NOT assigned. "
                    "Pick a different worker and retry."
                )
                is_error = True
            else:
                can_accept, capacity_reason = await _worker_can_accept_task(
                    db,
                    guild_pk=guild_pk,
                    worker_id=wid,
                    exclude_task_id=existing_task_id,
                )
                if not can_accept:
                    result_text = (
                        f"Worker {wid} cannot accept work right now: "
                        f"{capacity_reason}. Task NOT assigned; pick an idle "
                        "worker or retry after this worker reports idle."
                    )
                    is_error = True
            if is_error:
                pass
            elif existing_task_id:
                name_override = inp.get("name")
                update_values: dict = {
                    "worker_id": wid,
                    "description": desc,
                    "tool": tool,
                    "model": model,
                    "model_tier": model_tier,
                    "provider": provider,
                    "state": "pending",
                    # A retry before the first branch push must reappear in active work.
                    "finished_at": None,
                    "completion_reason": None,
                }
                if "phase" in inp:
                    update_values["phase"] = phase
                if name_override:
                    update_values["name"] = name_override
                if effective_issue_number is not None:
                    update_values["issue_number"] = effective_issue_number
                if effective_issue_repo:
                    update_values["issue_repo"] = effective_issue_repo
                if effective_pr_number is not None:
                    update_values["pr_number"] = effective_pr_number
                if effective_pr_repo:
                    update_values["pr_repo"] = effective_pr_repo
                if effective_branch:
                    update_values["branch"] = effective_branch
                if effective_pr_url:
                    update_values["pr_url"] = effective_pr_url
                if parent_task_id is not None:
                    update_values["parent_task_id"] = parent_task_id
                await db.exec(
                    update(Task)
                    .where(
                        col(Task.id) == existing_task_id,
                        col(Task.guild_id) == guild_pk,
                    )
                    .values(**update_values)
                )
                # N:N (#1431): reusing a task from another conversation links it here too.
                if ctx.conversation_id is not None and existing_linkage is not None:
                    await db.exec(link_conversation_task(ctx.conversation_id, existing_task_id))
                await db.commit()
                name_result = await db.exec(
                    select(col(Task.name), task_conversation_id()).where(
                        col(Task.id) == existing_task_id
                    )
                )
                name_row = name_result.first()
                task_name = (name_row[0] if name_row else None) or desc[:60]
                existing_conversation_id = name_row[1] if name_row else None
                task_id = existing_task_id
                logger.info(
                    "assign_task enqueue guild=%s task=%s worker=%s phase=%s "
                    "issue_repo=%s pr_number=%s pr_repo=%s branch=%s pr_url=%s "
                    "head_sha=%s",
                    guild_id,
                    task_id,
                    wid,
                    phase,
                    effective_issue_repo,
                    effective_pr_number,
                    effective_pr_repo,
                    effective_branch,
                    effective_pr_url,
                    effective_head_sha,
                )
                await ctx.events.broadcast(
                    guild_id,
                    TaskAssignedMsg(
                        workerId=wid,
                        taskId=task_id,
                        name=task_name,
                        description=desc,
                        tool=tool,
                        model=model,
                        modelTier=model_tier,
                        provider=provider,
                        phase=phase,
                        conversationId=existing_conversation_id,
                        parentTaskId=parent_task_id,
                        issueNumber=effective_issue_number,
                        issueRepo=effective_issue_repo,
                        prNumber=effective_pr_number,
                        prRepo=effective_pr_repo,
                        branch=effective_branch,
                        prUrl=effective_pr_url,
                        headSha=effective_head_sha,
                        repos=repos,
                        guildPreAgentsPrompt=await get_guild_pre_agents_prompt(guild_id),
                    ).model_dump(by_alias=True, exclude_none=True),
                )
                _spawn_discord_task_assigned(
                    guild_id,
                    {
                        **inp,
                        "issue_number": effective_issue_number,
                        "issue_repo": effective_issue_repo,
                        "pr_number": effective_pr_number,
                        "pr_repo": effective_pr_repo,
                    },
                    task_id,
                    task_name,
                )
                await link_task_context(db, task_id)
                result_text = f"Task {task_id} assigned to {wid}."
            else:
                name = inp.get("name") or desc[:60]
                task_id = "t-" + "".join(
                    random.choices(string.ascii_lowercase + string.digits, k=6)
                )
                created_at = datetime.now(UTC)
                # Route this task back to the conversation it was created
                # from (#1167).
                conversation_id = ctx.conversation_id
                if conversation_id is None and guild_pk is not None and user_id:
                    assign_conversation = await create_conversation(
                        db, guild_pk, user_id, name=name
                    )
                    conversation_id = assign_conversation.id
                db.add(
                    Task(
                        id=task_id,
                        worker_id=wid,
                        guild_id=guild_pk or 0,
                        name=name,
                        description=desc,
                        tool=tool,
                        model=model,
                        model_tier=model_tier,
                        provider=provider,
                        issue_number=effective_issue_number,
                        issue_repo=effective_issue_repo,
                        pr_number=effective_pr_number,
                        pr_repo=effective_pr_repo,
                        branch=effective_branch,
                        pr_url=effective_pr_url,
                        state="pending",
                        phase=phase,
                        parent_task_id=parent_task_id,
                        created_at=created_at,
                        user_id=user_id,
                    )
                )
                await db.flush()  # task row must exist before its link (FK)
                if conversation_id is not None:
                    db.add(ConversationTask(conversation_id=conversation_id, task_id=task_id))
                await db.commit()
                logger.info(
                    "assign_task enqueue guild=%s task=%s worker=%s phase=%s "
                    "issue_repo=%s pr_number=%s pr_repo=%s branch=%s pr_url=%s "
                    "head_sha=%s",
                    guild_id,
                    task_id,
                    wid,
                    phase,
                    effective_issue_repo,
                    effective_pr_number,
                    effective_pr_repo,
                    effective_branch,
                    effective_pr_url,
                    effective_head_sha,
                )
                await ctx.events.broadcast(
                    guild_id,
                    TaskAssignedMsg(
                        workerId=wid,
                        taskId=task_id,
                        name=name,
                        description=desc,
                        tool=tool,
                        model=model,
                        modelTier=model_tier,
                        provider=provider,
                        phase=phase,
                        conversationId=conversation_id,
                        parentTaskId=parent_task_id,
                        issueNumber=effective_issue_number,
                        issueRepo=effective_issue_repo,
                        prNumber=effective_pr_number,
                        prRepo=effective_pr_repo,
                        branch=effective_branch,
                        prUrl=effective_pr_url,
                        headSha=effective_head_sha,
                        repos=repos,
                        guildPreAgentsPrompt=await get_guild_pre_agents_prompt(guild_id),
                    ).model_dump(by_alias=True, exclude_none=True),
                )
                _spawn_discord_task_assigned(
                    guild_id,
                    {
                        **inp,
                        "issue_number": effective_issue_number,
                        "issue_repo": effective_issue_repo,
                        "pr_number": effective_pr_number,
                        "pr_repo": effective_pr_repo,
                    },
                    task_id,
                    name,
                )
                await link_task_context(db, task_id)
                result_text = f"Task {task_id} queued for {wid}."
        finally:
            await LockService(db).release(assign_lock_key, owner=assign_lock_id)
            await db.commit()

    return result_text, is_error


async def _handle_send_followup(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    guild_id, guild_pk, db, _ = ctx.guild_id, ctx.guild_pk, ctx.db, ctx.user_id
    task_id = inp["task_id"]
    instructions = inp["instructions"]
    preferred_worker_id = inp.get("preferred_worker_id")
    requested_tool: str | None = inp.get("tool")
    # model is resolved from tier, never read from inp (not in schema).
    requested_tier: str | None = inp.get("tier") or None
    requested_provider: str | None = inp.get("provider") or None
    requested_create_pr = bool(inp.get("create_pr", False))
    result_text = ""
    is_error = False
    result = await db.exec(
        select(
            col(Task.worker_id),
            col(Task.state),
            col(Task.branch),
            col(Task.description),
            col(Task.name),
            col(Task.tool),
            col(Task.model),
            col(Task.model_tier),
            col(Task.provider),
            col(Task.issue_number),
            col(Task.issue_repo),
            col(Task.session_id),
            col(Task.phase),
            col(Task.pr_repo),
            col(Task.pr_number),
        ).where(col(Task.id) == task_id, col(Task.guild_id) == guild_pk)
    )
    row = result.one_or_none()
    if not row:
        return f"Task {task_id} not found.", False
    (
        original_worker_id,
        prior_state,
        branch,
        task_desc,
        task_name,
        task_tool,
        task_model,
        task_model_tier,
        task_provider,
        task_issue_number,
        task_issue_repo,
        task_session_id,
        task_phase,
        task_pr_repo,
        task_pr_number,
    ) = row
    followup_phase = "review" if task_phase == "review" else "followup"
    target_worker_id = await _select_followup_worker(
        db,
        guild_id=guild_id,
        original_worker_id=original_worker_id,
        preferred_worker_id=preferred_worker_id,
    )
    if not target_worker_id:
        return (
            f"No idle worker available to continue task {task_id} on branch "
            f"{branch or '<unknown>'}. Wait for one to come online or shut "
            "down a busy worker before retrying.",
            True,
        )
    if not branch:
        return (
            f"Task {task_id} has no branch recorded — can't dispatch a "
            "follow-up. The task may have failed before its first push.",
            True,
        )
    followup_worker_result = await db.exec(
        select(col(Worker.tools), col(Worker.provider), col(Worker.user_id)).where(
            col(Worker.id) == target_worker_id
        )
    )
    followup_worker_row = followup_worker_result.one_or_none()
    followup_worker_tools_json = followup_worker_row[0] if followup_worker_row else None
    followup_worker_provider = followup_worker_row[1] if followup_worker_row else None
    followup_worker_user_id = followup_worker_row[2] if followup_worker_row else None
    if isinstance(followup_worker_tools_json, str):
        followup_worker_tools: list[str] = json.loads(followup_worker_tools_json or "[]")
    else:
        followup_worker_tools = followup_worker_tools_json or []

    if requested_tool and followup_worker_tools and requested_tool not in followup_worker_tools:
        available = ", ".join(followup_worker_tools)
        return (
            f"Worker {target_worker_id} does not support tool "
            f"{requested_tool!r}. Available tools: {available}",
            True,
        )

    effective_tool = (
        requested_tool
        or task_tool
        or (followup_worker_tools[0] if followup_worker_tools else "claude")
    )
    if requested_tier:
        # Explicit tier bump/de-escalation — drop the pinned
        # model so it's re-resolved from the new tier below.
        effective_model = None
    elif requested_tool and requested_tool != task_tool:
        # Switching tools invalidates the previous model choice
        # (e.g. a claude model id is meaningless to codex/pi) —
        # drop it and let the worker pick its own default.
        effective_model = None
    else:
        effective_model = task_model
    if requested_provider is not None:
        effective_provider = requested_provider
    elif requested_tool and requested_tool != task_tool:
        # Switching tools invalidates a stale provider too; Pi/Codex should
        # get their own defaults unless the caller explicitly pins one.
        effective_provider = None
    else:
        effective_provider = task_provider or followup_worker_provider
    # Worker-tool defaults live in spawn_settings.
    if effective_tool in {"pi", "codex"} and (
        effective_provider is None or effective_model is None
    ):
        (
            effective_provider,
            effective_model,
        ) = await _apply_spawn_tool_defaults(
            db,
            guild_pk=guild_pk,
            user_id=followup_worker_user_id,
            tool=effective_tool,
            provider=effective_provider,
            model=effective_model,
        )

    from util.model_tiers import (  # noqa: PLC0415
        select_model_tier as _select_tier,
    )

    if requested_tier:
        effective_tier = _select_tier("followup", complexity_hint=requested_tier)
    elif requested_tool and requested_tool != task_tool:
        effective_tier = _select_tier("followup")
    else:
        effective_tier = task_model_tier or _select_tier("followup")

    if requested_tier and effective_tool != "pi" and effective_provider and not is_error:
        from util.model_tiers import (  # noqa: PLC0415
            get_model_for_tier as _get_model_for_tier,
        )
        from util.models_dev import (  # noqa: PLC0415
            get_providers_from_db as _get_providers_from_db,
        )

        _catalog = await _get_providers_from_db(db)
        effective_model = _get_model_for_tier(effective_tier, effective_provider, _catalog)
    if effective_tool != "pi" and effective_model and effective_provider:
        from models import ModelCatalog  # noqa: PLC0415

        catalog_check = await db.exec(
            select(col(ModelCatalog.model_id)).where(
                col(ModelCatalog.provider) == effective_provider,
                col(ModelCatalog.model_id) == effective_model,
            )
        )
        if catalog_check.one_or_none() is None:
            result_text = (
                f"Model {effective_model!r} is not available for "
                f"provider {effective_provider!r}. Use GET "
                "/api/models to see available models for each provider."
            )
            is_error = True
    # Validation matches on the short models.dev ID, so
    # swap to the Bedrock inference-profile ARN only after
    # it passes (no-op for non-Bedrock providers).
    if not is_error and effective_tool != "pi":
        effective_model = await _resolve_bedrock_model_id(db, effective_provider, effective_model)

    if not is_error:
        # Atomically acquire the follow-up lock to prevent two
        # concurrent foreman runs from both dispatching a worker.
        lock_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
        lock_acquired = await LockService(db).acquire(f"task:{task_id}", owner=lock_id)
        await db.commit()
        if not lock_acquired:
            # Task already locked by a concurrent follow-up —
            # queue this request for replay when the lock releases.
            db.add(
                TaskEvent(
                    task_id=task_id,
                    event_type="pending-followup",
                    payload_json=json.dumps(
                        {
                            "instructions": instructions,
                            "preferred_worker_id": preferred_worker_id,
                            "tool": requested_tool,
                            "tier": requested_tier,
                            "provider": requested_provider,
                            "create_pr": requested_create_pr,
                        }
                    ),
                    created_at=datetime.now(UTC),
                )
            )
            await db.commit()
            result_text = (
                f"Task {task_id} is locked by an in-progress follow-up. "
                "Instructions have been queued and will be passed to the "
                "foreman when the current follow-up completes."
            )
        else:
            update_vals: dict = {
                "state": "working",
                "phase": followup_phase,
                "worker_id": target_worker_id,
                "tool": effective_tool,
                "model": effective_model,
                "model_tier": effective_tier,
                "provider": effective_provider,
            }
            if prior_state in TERMINAL_STATES:
                # Re-opening a terminal task: clear finished_at so it
                # reappears in the active task list.
                update_vals["finished_at"] = None
                update_vals["completion_reason"] = None
            await db.exec(update(Task).where(col(Task.id) == task_id).values(**update_vals))
            # #1455: a follow-up sent from another conversation shows there too.
            if ctx.conversation_id is not None:
                await db.exec(link_conversation_task(ctx.conversation_id, task_id))
            await db.commit()
            await ctx.events.broadcast(
                guild_id,
                TaskUpdateMsg(
                    taskId=task_id,
                    state="working",
                    workerId=target_worker_id,
                    finishedAt=None,
                ).model_dump(by_alias=True, exclude_none=True),
            )
            # Only resume the prior agent session when the follow-up
            # stays on the same worker — a different machine won't
            # have the session data on disk (see _select_followup_worker).
            followup_session_id = (
                task_session_id if target_worker_id == original_worker_id else None
            )
            await ctx.events.broadcast(
                guild_id,
                TaskFollowupMsg(
                    workerId=target_worker_id,
                    taskId=task_id,
                    name=task_name or "",
                    description=task_desc or "",
                    tool=effective_tool,
                    model=effective_model,
                    modelTier=effective_tier,
                    provider=effective_provider,
                    branch=branch,
                    instructions=instructions,
                    issueNumber=task_issue_number,
                    issueRepo=task_issue_repo,
                    sessionId=followup_session_id,
                    phase=followup_phase,
                    prRepo=task_pr_repo,
                    prNumber=task_pr_number,
                ).model_dump(by_alias=True, exclude_none=True),
            )
            ctx.scheduler.spawn(
                notify_discord_followup(
                    task_issue_repo,
                    task_issue_number,
                    task_id,
                    instructions,
                ),
                name=f"discord.followup:{task_id}",
            )
            if target_worker_id != original_worker_id and original_worker_id:
                result_text = (
                    f"Follow-up reassigned from {original_worker_id} "
                    f"to {target_worker_id} (task {task_id} on branch {branch})."
                )
            else:
                result_text = (
                    f"Follow-up sent to {target_worker_id} for task {task_id} on branch {branch}."
                )

    return result_text, is_error


async def _handle_request_input(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    task_id, question = inp.get("task_id"), inp.get("question")
    if not isinstance(task_id, str) or not task_id.strip():
        return "A task_id is required.", True
    if not isinstance(question, str) or not question.strip():
        return "A non-empty question is required.", True
    if not ctx.user_id or ctx.conversation_id is None:
        return "An initiating user and conversation are required.", True

    # Lock before checking events so concurrent calls, workers and finalization serialize.
    task = await ctx.db.exec(
        select(Task.id)
        # Inbox replies go to the primary conversation, not an arbitrary linked thread.
        .join(Conversation, col(Conversation.id) == task_conversation_id())
        .join(Guild, col(Guild.id) == col(Task.guild_id))
        .join(GuildMember, col(GuildMember.guild_id) == col(Guild.id))
        .where(
            col(Task.id) == task_id,
            col(Task.guild_id) == ctx.guild_pk,
            col(Guild.deleted_at).is_(None),
            col(GuildMember.user_id) == ctx.user_id,
            col(GuildMember.deleted_at).is_(None),
            col(Task.user_id) == ctx.user_id,
            col(Task.finished_at).is_(None),
            col(Task.state).not_in(TERMINAL_STATES),
            col(Conversation.id) == ctx.conversation_id,
            col(Conversation.guild_id) == ctx.guild_pk,
            col(Conversation.user_id).is_(None) | (col(Conversation.user_id) == ctx.user_id),
        )
        .with_for_update(of=Task)
    )
    if task.first() is None:
        return "No active task for this user and conversation.", True
    pending = await ctx.db.exec(
        select(TaskEvent.id).where(
            col(TaskEvent.task_id) == task_id, col(TaskEvent.event_type) == "needs-input"
        )
    )
    if pending.first() is not None:
        return "A question is already pending. Wait for the owner's reply.", False

    ctx.db.add(
        TaskEvent(
            task_id=task_id,
            event_type="needs-input",
            payload_json=json.dumps({"question": question.strip()}),
            created_at=ctx.clock.now(),
        )
    )
    await ctx.db.commit()
    ctx.scheduler.spawn(
        send_task_alert(ctx.guild_id, task_id, ctx.user_id, "needs-input"),
        name=f"push.needs-input:{task_id}",
    )
    await ctx.events.broadcast_msg(ctx.guild_id, NeedsInputMsg(taskId=task_id))
    return "Input requested in the task owner's Inbox.", False


async def _handle_finalize_task(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    guild_id, guild_pk, db, _ = ctx.guild_id, ctx.guild_pk, ctx.db, ctx.user_id
    task_id = inp["task_id"]
    raw_outcome = inp.get("outcome", "done")
    outcome = raw_outcome if raw_outcome in ("done", "failed") else "done"
    if outcome != raw_outcome:
        logger.warning("finalize_task: unknown outcome %r, defaulting to 'done'", raw_outcome)
    res = await finalize_task(
        db,
        guild_pk=guild_pk,
        guild_id=guild_id,
        task_id=task_id,
        outcome=outcome,
    )
    if res.status == "not_found":
        return f"Task {task_id} not found.", False
    if res.status == "already_terminal":
        return f"Task {task_id} is already {res.task.state}.", False
    task = res.task
    if task.phase == "issue" and task.issue_repo and task.issue_number is not None:
        await post_issue_close_summary_comment(
            guild_id, task.issue_repo, task.issue_number, res.descendants
        )
    if outcome == "failed":
        ctx.scheduler.spawn(
            notify_discord_task_finalized(task.issue_repo, task.issue_number, task_id, "failed"),
            name=f"discord.finalize:{task_id}",
        )
    result_text = f"Task {task_id} finalized as {outcome}; " + (
        f"finished at {res.finished_at.isoformat()}."
        if res.finished_at is not None
        else "kept active until its issue closes."
    )
    return result_text, False


async def _handle_redirect_task(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    guild_id, guild_pk, db, _ = ctx.guild_id, ctx.guild_pk, ctx.db, ctx.user_id
    task_id = inp["task_id"]
    instructions = inp["instructions"]
    result = await db.exec(
        select(Task).where(col(Task.id) == task_id, col(Task.guild_id) == guild_pk)
    )
    task = result.one_or_none()
    if not task:
        return f"Task {task_id} not found.", False
    if task.state in TERMINAL_STATES:
        return f"Task {task_id} is {task.state} — cannot redirect.", False
    await db.exec(update(Task).where(col(Task.id) == task_id).values(state="working"))
    await db.commit()
    await ctx.events.broadcast_msg(guild_id, TaskRedirectMsg.from_task(task, instructions))
    await ctx.events.broadcast_msg(guild_id, TaskUpdateMsg(taskId=task_id, state="working"))
    if task.issue_number is not None and task.issue_repo:
        ctx.scheduler.spawn(
            notify_discord_redirect(
                task.issue_repo,
                task.issue_number,
                task_id,
                instructions,
            ),
            name=f"discord.redirect:{task_id}",
        )
    return f"Redirect sent to {task.worker_id} for task {task_id}.", False


async def _handle_cancel_task(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    guild_id, guild_pk, db, _ = ctx.guild_id, ctx.guild_pk, ctx.db, ctx.user_id
    task_id = inp["task_id"]
    reason = inp.get("reason", "")
    result = await db.exec(
        select(
            col(Task.worker_id),
            col(Task.state),
            col(Task.issue_repo),
            col(Task.issue_number),
            col(Task.phase),
        ).where(col(Task.id) == task_id, col(Task.guild_id) == guild_pk)
    )
    row = result.one_or_none()
    if not row:
        return f"Task {task_id} not found.", False
    worker_id_val, state, cancel_issue_repo, cancel_issue_number, cancel_phase = row
    if state in TERMINAL_STATES:
        return f"Task {task_id} is already {state}.", False
    finished_at = datetime.now(UTC)
    await db.exec(
        update(Task)
        .where(col(Task.id) == task_id)
        .values(
            state="cancelled",
            finished_at=finished_at,
        )
    )
    await LockService(db).release(f"task:{task_id}")
    await db.commit()
    await finalize_issue_phase(
        guild_id, cancel_issue_repo, cancel_issue_number, cancel_phase, "cancelled"
    )
    await ctx.events.broadcast_msg(
        guild_id,
        TaskCancelMsg(workerId=worker_id_val, taskId=task_id),
    )
    await ctx.events.broadcast_msg(
        guild_id,
        TaskUpdateMsg(
            taskId=task_id,
            state="cancelled",
            finishedAt=finished_at.isoformat(),
        ),
    )
    ctx.scheduler.spawn(
        notify_discord_task_finalized(
            cancel_issue_repo,
            cancel_issue_number,
            task_id,
            "cancelled",
            reason=reason or None,
        ),
        name=f"discord.cancel:{task_id}",
    )
    result_text = f"Task {task_id} cancelled." + (f" Reason: {reason}" if reason else "")
    return result_text, False


async def _handle_shutdown_worker(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    guild_id, guild_pk, db, _ = ctx.guild_id, ctx.guild_pk, ctx.db, ctx.user_id
    wid = inp["worker_id"]
    reason = inp.get("reason", "")
    worker_result = await db.exec(
        select(col(Worker.id)).where(col(Worker.id) == wid, col(Worker.guild_id) == guild_pk)
    )
    if worker_result.one_or_none() is None:
        return f"Worker {wid} not found.", False
    await ctx.events.broadcast_msg(guild_id, WorkerShutdownMsg(workerId=wid, reason=reason or None))
    await db.exec(update(Worker).where(col(Worker.id) == wid).values(disabled=True))
    await db.commit()
    # Graceful signal only: give the worker a chance to finish any
    # in-progress task and exit on its own. Force-kill its container
    # only if it's still not offline after the timeout — see
    # worker_lifecycle.force_kill_worker_if_unresponsive.
    from worker_lifecycle import (  # noqa: PLC0415
        force_kill_worker_if_unresponsive as _force_kill_if_unresponsive,
    )

    ctx.scheduler.spawn(
        _force_kill_if_unresponsive(wid),
        name=f"shutdown-escalate:{wid}",
    )
    result_text = f"Shutdown signal sent to {wid}." + (f" Reason: {reason}" if reason else "")
    return result_text, False


async def _handle_spawn_worker(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    guild_id, guild_pk, db, _ = ctx.guild_id, ctx.guild_pk, ctx.db, ctx.user_id
    # Deliberately NOT this turn's user_id. A worker the foreman
    # stands up serves the guild's queue, not the member who
    # happened to be talking to it, so it takes the guild baseline
    # rather than that member's personal spawn settings — which are
    # their own launch form's state and can differ wildly (their
    # repo subset, their tools, their env overrides). The tool's
    # explicit repos/tools/agent_count args are how a spawn departs
    # from the baseline. Human-initiated spawns (Discord
    # /worker-spawn, the REST endpoint) do pass a user and get that
    # user's layer.
    result_text, is_error = await spawn_worker(inp, guild_id, guild_pk, db, user_id=None)
    return result_text, is_error


async def _handle_get_task_status(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    _, guild_pk, db, _ = ctx.guild_id, ctx.guild_pk, ctx.db, ctx.user_id
    task_id = inp["task_id"]
    limit = min(int(inp.get("log_lines", 10)), 50)
    task_result = await db.exec(
        select(Task).where(col(Task.id) == task_id, col(Task.guild_id) == guild_pk)
    )
    task = task_result.one_or_none()
    if not task:
        return f"Task {task_id} not found.", False
    agent_info = None
    if task.worker_id:
        agent_result = await db.exec(
            select(col(Agent.id), col(Agent.state))
            .where(
                col(Agent.worker_id) == task.worker_id,
                col(Agent.state) != "offline",
            )
            .limit(1)
        )
        agent_row = agent_result.one_or_none()
        if agent_row:
            agent_info = {"agent_id": agent_row[0], "agent_state": agent_row[1]}
    logs_result = await db.exec(
        select(col(TaskLog.timestamp), col(TaskLog.line), col(TaskLog.data))
        .where(col(TaskLog.task_id) == task_id)
        .order_by(col(TaskLog.id).desc())
        .limit(limit)
    )
    log_rows = list(reversed(logs_result.all()))
    recent_logs = []
    for time_, line, data_json in log_rows:
        entry: dict = {"time": time_, "line": line}
        full = _full_log_content(data_json)
        if full and full != line:
            entry["data"] = truncate_tool_result(full)
        recent_logs.append(entry)
    result_text = json.dumps(
        {
            "id": task.id,
            "name": task.name,
            "state": task.state,
            "completion_reason": task.completion_reason,
            "phase": task.phase,
            "worker_id": task.worker_id,
            "agent": agent_info,
            "branch": task.branch,
            "pr_url": task.pr_url,
            "pr_repo": task.pr_repo,
            "pr_number": task.pr_number,
            "effective_pr_url": task.pr_url
            or (
                f"https://github.com/{task.pr_repo}/pull/{task.pr_number}"
                if task.pr_repo and task.pr_number
                else None
            ),
            "created_at": task.created_at,
            "finished_at": task.finished_at,
            "recent_logs": recent_logs,
        },
        default=_json_default,
    )
    return result_text, False


async def _handle_message_discord_bot(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    _, _, db, _ = ctx.guild_id, ctx.guild_pk, ctx.db, ctx.user_id
    result_text, is_error = await _message_discord_bot(inp, db)
    return result_text, is_error


# ---------------------------------------------------------------------------
# GitHub tool handlers
# ---------------------------------------------------------------------------


async def _handle_list_github_issues(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    _, token, _ = ctx.guild_id, ctx.github_token, ctx.github_username
    repo = inp["repo"]
    state = inp.get("state", "open")
    limit = min(int(inp.get("limit", 20)), 50)
    issues = await ctx.github.get(
        f"/repos/{repo}/issues?state={state}&per_page={limit}",
        token=token,
    )
    trimmed = [
        {
            "number": i["number"],
            "title": i["title"],
            "state": i["state"],
            "labels": [l["name"] for l in i.get("labels", [])],
            "assignees": [a["login"] for a in i.get("assignees", [])],
            "created_at": i["created_at"],
        }
        for i in issues
        if "pull_request" not in i
    ]
    return json.dumps(trimmed), False


async def _handle_get_github_issue(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    _, token, _ = ctx.guild_id, ctx.github_token, ctx.github_username
    repo = inp["repo"]
    num = int(inp["issue_number"])
    issue = await ctx.github.get(f"/repos/{repo}/issues/{num}", token=token)
    comments_raw = await ctx.github.get(
        f"/repos/{repo}/issues/{num}/comments?per_page=20", token=token
    )
    # Native GitHub sub-issues (parenting), not the body checklist.
    # 404/empty for issues without children — treat any failure as none.
    try:
        sub_raw = await ctx.github.get(
            f"/repos/{repo}/issues/{num}/sub_issues?per_page=100",
            token=token,
        )
    except urllib.error.HTTPError:
        sub_raw = []
    result_text = json.dumps(
        {
            "number": issue["number"],
            "title": issue["title"],
            "state": issue["state"],
            "body": (issue.get("body") or "")[:2000],
            "labels": [l["name"] for l in issue.get("labels", [])],
            "comments": [
                {
                    "author": c["user"]["login"],
                    "body": (c.get("body") or "")[:500],
                }
                for c in comments_raw
            ],
            "sub_issues": [
                {
                    "number": s["number"],
                    "title": s["title"],
                    "state": s["state"],
                    "assignees": [a["login"] for a in s.get("assignees", [])],
                }
                for s in sub_raw
            ],
        }
    )
    return result_text, False


async def _handle_list_github_prs(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    _, token, _ = ctx.guild_id, ctx.github_token, ctx.github_username
    repo = inp["repo"]
    state = inp.get("state", "open")
    prs = await ctx.github.get(f"/repos/{repo}/pulls?state={state}&per_page=20", token=token)
    result_text = json.dumps(
        [
            {
                "number": p["number"],
                "title": p["title"],
                "state": p["state"],
                "head": p["head"]["ref"],
                "draft": p.get("draft", False),
            }
            for p in prs
        ]
    )
    return result_text, False


async def _handle_claim_github_issue(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    _, token, username = ctx.guild_id, ctx.github_token, ctx.github_username
    repo = inp["repo"]
    num = int(inp["issue_number"])
    await _to_thread(
        _gh_api_post,
        f"/repos/{repo}/issues/{num}/assignees",
        token,
        {"assignees": [username]},
    )
    try:
        await _to_thread(_transition_to_working, repo, num, token)
    except Exception:
        # Assignment is the claim; the label swap is cosmetic and must not fail it.
        logger.warning("Issue pickup label swap failed for %s#%s", repo, num, exc_info=True)
    return f"Issue #{num} in {repo} assigned to {username}.", False


def _transition_to_working(repo: str, num: int, token: str) -> None:
    """Move the claimed issue into its phase's in-progress state."""
    ensure_ps_labels(repo, token, _gh_api_post)
    issue = _gh_api(f"/repos/{repo}/issues/{num}", token)
    labels = issue.get("labels", [])
    target = next(
        (
            PICKUP_TRANSITIONS[l["name"].lower()]
            for l in labels
            if l["name"].lower() in PICKUP_TRANSITIONS
        ),
        PS_WORKING,
    )
    for label in labels:
        if PICKUP_TRANSITIONS.get(label["name"].lower()) == target:
            path = f"/repos/{repo}/issues/{num}/labels/{urllib.parse.quote(label['name'])}"
            _gh_api_post(path, token, {}, method="DELETE")  # 200 + remaining labels
    _gh_api_post(f"/repos/{repo}/issues/{num}/labels", token, {"labels": [target]})


async def _handle_create_github_issue(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    _, token, _ = ctx.guild_id, ctx.github_token, ctx.github_username
    repo = inp["repo"]
    payload: dict = {"title": inp["title"], "body": inp.get("body", "")}
    if inp.get("labels"):
        payload["labels"] = inp["labels"]
    issue = await _to_thread(_gh_api_post, f"/repos/{repo}/issues", token, payload)
    try:
        await github_cache.upsert_issue(ctx.db, repo, issue, conversation_id=ctx.conversation_id)
    except Exception:
        # Remote creation succeeded; reporting failure here invites duplicate issues.
        await ctx.db.rollback()
        logger.warning("Failed to cache created issue %s#%s", repo, issue["number"], exc_info=True)
    result_text = json.dumps(
        {
            "number": issue["number"],
            "url": issue["html_url"],
            "title": issue["title"],
        }
    )
    return result_text, False


async def _handle_edit_github_issue(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    repo = inp["repo"]
    num = int(inp["issue_number"])
    payload = {
        key: inp[key] for key in ("title", "body", "labels", "state", "state_reason") if key in inp
    }
    issue = await _to_thread(
        _gh_api_post, f"/repos/{repo}/issues/{num}", ctx.github_token, payload, method="PATCH"
    )
    try:
        await github_cache.upsert_issue(ctx.db, repo, issue, conversation_id=ctx.conversation_id)
    except Exception:
        # The remote edit succeeded; a cache failure must not encourage retrying it.
        await ctx.db.rollback()
        logger.warning("Failed to cache edited issue %s#%s", repo, num, exc_info=True)
    return json.dumps(
        {"number": issue["number"], "url": issue["html_url"], "title": issue["title"]}
    ), False


async def _handle_get_pr_status(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    _, token, _ = ctx.guild_id, ctx.github_token, ctx.github_username
    repo = inp["repo"]
    num = int(inp["pr_number"])
    return json.dumps(await fetch_pr_status(repo, num, token)), False


async def _handle_create_pr(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    guild_id, token, _ = ctx.guild_id, ctx.github_token, ctx.github_username
    repo = inp["repo"]
    branch = inp["branch"]
    base = inp.get("base") or "main"
    pr = await _to_thread(
        _create_pr_api,
        repo,
        token,
        {
            "title": inp["title"],
            "body": inp.get("body", ""),
            "head": branch,
            "base": base,
        },
    )
    try:
        await github_cache.upsert_pr(ctx.db, repo, pr, conversation_id=ctx.conversation_id)
    except Exception:
        # Remote creation succeeded; do not encourage retrying the GitHub write.
        await ctx.db.rollback()
        logger.warning("Failed to cache created PR %s#%s", repo, pr["number"], exc_info=True)
    logger.info(
        "guild=%s create_pr: repo=%s %s -> %s pr=#%s",
        guild_id,
        repo,
        branch,
        base,
        pr.get("number"),
    )
    result_text = json.dumps(
        {
            "number": pr["number"],
            "url": pr["html_url"],
            "repo": repo,
            "head": branch,
            "base": base,
        }
    )
    return result_text, False


async def _handle_search_github_issues(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    _, token, _ = ctx.guild_id, ctx.github_token, ctx.github_username
    repo = inp["repo"]
    query = inp["query"]
    state = inp.get("state", "open")
    state_q = "" if state == "all" else f"+state:{state}"
    search_url = (
        f"/search/issues?q={urllib.parse.quote(query)}"
        f"+repo:{repo}{state_q}&per_page=10&sort=created&order=desc"
    )
    data = await ctx.github.get(search_url, token=token)
    items = data.get("items", []) if isinstance(data, dict) else data
    result_text = json.dumps(
        [
            {
                "number": i["number"],
                "title": i["title"],
                "state": i["state"],
                "url": i["html_url"],
                "labels": [l["name"] for l in i.get("labels", [])],
                "assignees": [a["login"] for a in i.get("assignees", [])],
            }
            for i in items
        ]
    )
    return result_text, False


async def _handle_review_pr_internal(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    guild_id, token, username = ctx.guild_id, ctx.github_token, ctx.github_username
    # Review action policy (mirrors the worker-driven `gh pr review` path):
    #   APPROVE           - necessary, issue/epic-aligned, fits existing
    #                       architecture, no avoidable duplication/complexity.
    #   COMMENT           - likely fits, with non-blocking scope or design
    #                       concerns.
    #   REQUEST_CHANGES   - unnecessary, over-engineered, duplicate, conflicting
    #                       with existing patterns, or solving the wrong problem.
    # This is an architecture/product-fit review, not a compile/test pass.
    #
    # An explicit `action` input overrides the tool's own judgement; when
    # omitted, the verdict comes from the diff analysis below and is biased
    # toward APPROVE per the policy above.
    pr_url = inp["pr_url"]
    explicit_action = inp.get("action")
    if explicit_action:
        explicit_action = explicit_action.upper()
        if explicit_action not in ("APPROVE", "REQUEST_CHANGES", "COMMENT"):
            explicit_action = None
    pr_match = _PR_URL_RE.match(pr_url.rstrip("/"))
    if not pr_match:
        return (
            f"Invalid GitHub PR URL: {pr_url!r}. Expected https://github.com/owner/repo/pull/N",
            True,
        )
    pr_repo = pr_match.group(1)
    pr_number = int(pr_match.group(2))
    pr_data, diff_text = await asyncio.gather(
        ctx.github.get(
            f"/repos/{pr_repo}/pulls/{pr_number}",
            token=token,
        ),
        _to_thread(
            _gh_api_diff,
            f"/repos/{pr_repo}/pulls/{pr_number}",
            token,
        ),
    )
    pr_title = pr_data.get("title", "")
    pr_body_text = pr_data.get("body") or "(no description)"
    base_ref = (pr_data.get("base") or {}).get("ref", "")
    head_ref = (pr_data.get("head") or {}).get("ref", "")

    try:
        # Use the guild's configured provider/model (Bedrock,
        # env-var overrides, ...) instead of always defaulting
        # to the direct Anthropic API — same resolution the main
        # foreman loop uses for every other inference call.
        from foreman.runner import (  # noqa: PLC0415
            RealLLM,
            _load_foreman_config,
            resolve_foreman_client,
        )

        guild_cfg = await _load_foreman_config(guild_id)
        (
            client,
            effective_provider,
            review_model,
        ) = await resolve_foreman_client(guild_id, guild_cfg)
        review_prompt = (
            "You are an architecture reviewer, not a build verifier. Review whether "
            "this pull request should exist at all: does it fit the issue/epic, "
            "reuse existing system patterns, and avoid duplicate or unnecessary code? "
            "Do not focus on whether it compiles; CI owns that. Provide structured "
            "feedback.\n\n"
            f"PR: {pr_title}\n"
            f"Base: {base_ref} ← Head: {head_ref}\n"
            f"Description: {pr_body_text[:1000]}\n\n"
            f"Diff (up to 40 000 chars):\n{diff_text[:40000]}\n\n"
            "Respond with a JSON object only (no markdown fences) "
            "with exactly these fields:\n"
            '{"verdict": "APPROVE|REQUEST_CHANGES|COMMENT", '
            '"summary": "3-5 markdown bullet points (use - prefix)", '
            '"comments": [{"path": "file.py", "line": 42, '
            '"side": "RIGHT", "body": "concise comment"}]}\n\n'
            "Verdict policy — bias toward APPROVE when the design fits:\n"
            "- APPROVE: the PR is necessary, fits the linked issue/epic, follows "
            "existing architecture, and does not duplicate an existing implementation.\n"
            "- COMMENT: the PR likely fits, but has non-blocking scope, naming, "
            "maintainability, or simplification concerns.\n"
            "- REQUEST_CHANGES: the PR is unnecessary for the issue/epic, materially "
            "over-engineered, duplicates code already in the system, introduces a "
            "conflicting pattern, or solves the wrong problem.\n\n"
            "Rules:\n"
            "- summary: 3-5 bullet points covering architecture/product-fit findings.\n"
            "- comments: 0-5 objects for the most important issues\n"
            "- line: line number in the NEW file version (RIGHT side)\n"
            "- Only comment on lines present in the diff\n"
            "- Prefer findings about necessity, issue/epic fit, duplication, reuse, "
            "and unnecessary complexity. Ignore style-only complaints and routine "
            "compile/test failures unless they expose a design problem.\n"
            "- Keep each comment concise (1-3 sentences)"
        )
        llm = RealLLM(
            guild_id=guild_id,
            task_id=None,
            user_id=ctx.user_id,
            trigger="review-pr-internal",
            client=client,
            provider=effective_provider,
            model=review_model,
            conversation_id=ctx.conversation_id,
            guild_pk=ctx.guild_pk,
        )
        llm_result = await llm.call(
            max_tokens=2048,
            system_blocks=[],
            messages=[{"role": "user", "content": review_prompt}],
            tools=[],
        )
        review_json = _parse_review_from_claude(llm_result.content[0].text)
    except Exception as exc:
        logger.error(
            "guild=%s review_pr_internal: ai generation failed: %s",
            guild_id,
            exc,
            exc_info=True,
        )
        review_json = {
            "verdict": "COMMENT",
            "summary": (
                f"Review could not be generated by the AI agent ({type(exc).__name__}: {exc})."
            ),
            "comments": [],
        }

    summary_text = review_json.get("summary", "(no summary)")
    raw_comments = review_json.get("comments") or []
    gh_comments = [
        {
            "path": c["path"],
            "line": int(c["line"]),
            "side": c.get("side", "RIGHT"),
            "body": c["body"],
        }
        for c in raw_comments
        if c.get("path") and c.get("line") and c.get("body")
    ]

    recommended_verdict = str(review_json.get("verdict") or "COMMENT").upper()
    if recommended_verdict not in (
        "APPROVE",
        "REQUEST_CHANGES",
        "COMMENT",
    ):
        recommended_verdict = "COMMENT"
    action = explicit_action or recommended_verdict
    logger.info(
        "guild=%s review_pr_internal: pr_url=%s action=%s (explicit=%s recommended=%s)",
        guild_id,
        pr_url,
        action,
        bool(explicit_action),
        recommended_verdict,
    )

    try:
        threads_resolved = await _supersede_prior_bot_reviews(pr_repo, pr_number, username, token)
        if threads_resolved:
            logger.info(
                "guild=%s review_pr_internal: resolved %d thread(s) from prior review(s) on %s#%d",
                guild_id,
                threads_resolved,
                pr_repo,
                pr_number,
            )
    except Exception as _sup_exc:
        logger.warning(
            "guild=%s review_pr_internal: thread resolution step failed (non-fatal): %s",
            guild_id,
            _sup_exc,
        )
    try:
        review_data = await _to_thread(
            _gh_api_post,
            f"/repos/{pr_repo}/pulls/{pr_number}/reviews",
            token,
            {
                "body": summary_text,
                "event": action,
                "comments": gh_comments,
            },
        )
    except urllib.error.HTTPError:
        logger.warning(
            "guild=%s review_pr_internal: inline comments rejected, retrying without them",
            guild_id,
        )
        review_data = await _to_thread(
            _gh_api_post,
            f"/repos/{pr_repo}/pulls/{pr_number}/reviews",
            token,
            {"body": summary_text, "event": action, "comments": []},
        )
        gh_comments = []

    logger.info(
        "guild=%s review_pr_internal: review=%s verdict=%s comments=%d",
        guild_id,
        review_data.get("id"),
        action,
        len(gh_comments),
    )
    result_text = json.dumps(
        {
            "pr_url": pr_url,
            "verdict": action,
            "review_id": review_data.get("id"),
            "review_posted": True,
            "inline_comments_posted": len(gh_comments),
            "summary": summary_text[:400],
        }
    )
    return result_text, False


async def _handle_analyze_epic(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    _, token, _ = ctx.guild_id, ctx.github_token, ctx.github_username
    repo = inp["repo"]
    num = int(inp["issue_number"])
    force = inp.get("force", False)
    trigger_deep = inp.get("trigger_deep_analysis", False)

    # Fetch the epic issue
    epic = await ctx.github.get(f"/repos/{repo}/issues/{num}", token=token)
    epic_labels = [l["name"] for l in epic.get("labels", [])]

    # Safeguard: skip if already reported (unless forced)
    if "pm-reported" in epic_labels and not force:
        # Check if report was recent (within 7 days)
        comments_raw = await ctx.github.get(
            f"/repos/{repo}/issues/{num}/comments?per_page=50",
            token=token,
        )
        recent_report = False
        for c in reversed(comments_raw):
            if c.get("body", "").startswith("## 📋 Epic Status Summary"):
                created = c.get("created_at", "")
                if created:
                    from datetime import datetime as dt  # noqa: PLC0415

                    report_time = dt.fromisoformat(created.replace("Z", "+00:00"))
                    if (datetime.now(UTC) - report_time) < timedelta(days=7):
                        recent_report = True
                break
        if recent_report:
            return json.dumps(
                {
                    "skipped": True,
                    "reason": "Report already posted within the last 7 days. Use force=true to override.",
                    "epic": num,
                }
            ), False
        # Label exists but report is stale — proceed
        force = True

    # --- Level 1: Lightweight status fetch ---
    # Fetch sub-issues
    try:
        sub_raw = await ctx.github.get(
            f"/repos/{repo}/issues/{num}/sub_issues?per_page=100",
            token=token,
        )
    except urllib.error.HTTPError:
        sub_raw = []

    # Fetch linked PRs (single search, no per-sub-issue queries)
    mention_q = urllib.parse.quote(f"repo:{repo} is:pr #{num}")
    try:
        mention_prs_data = await ctx.github.get(
            f"/search/issues?q={mention_q}&per_page=30",
            token=token,
        )
        all_prs = mention_prs_data.get("items", [])
    except urllib.error.HTTPError:
        all_prs = []

    # Build lightweight sub-issue summary (no per-issue API calls)
    sub_issue_details = []
    for sub in sub_raw:
        sub_detail = {
            "number": sub["number"],
            "title": sub.get("title", ""),
            "state": sub.get("state", "unknown"),
            "labels": [l["name"] for l in sub.get("labels", [])],
        }
        sub_issue_details.append(sub_detail)

    # Analyze completeness
    total_subs = len(sub_issue_details)
    closed_subs = sum(1 for s in sub_issue_details if s["state"] == "closed")
    open_subs = total_subs - closed_subs

    # Identify basic inconsistencies (no API calls needed)
    gaps: list = []
    for s in sub_issue_details:
        # Closed issue — note it for potential verification
        if s["state"] == "closed" and not any(
            f"#{s['number']}" in (p.get("title", "") + p.get("body", "")) for p in all_prs
        ):
            gaps.append(
                f"Sub-issue #{s['number']} ({s['title']}) is closed but no PR references it"
            )

    # Determine if deep analysis is recommended
    recommend_deep = len(gaps) >= 2 or (total_subs > 0 and open_subs == 0 and len(all_prs) > 0)

    # Build concise status summary
    pct = int((closed_subs / total_subs) * 100) if total_subs > 0 else 0
    report_lines = [
        "## 📋 Epic Status Summary",
        "",
        f"**Epic:** #{num} — {epic.get('title', '')}",
        f"**Checked:** {datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')}",
        "",
        f"### Progress: {pct}%",
        f"- **Sub-issues:** {total_subs} total — {closed_subs} closed, {open_subs} open",
        f"- **Related PRs:** {len(all_prs)} found",
    ]

    if gaps:
        report_lines.append(f"- **Potential gaps:** {len(gaps)}")
        report_lines.append("")
        report_lines.append("### ⚠️ Gaps")
        for g in gaps[:10]:
            report_lines.append(f"- {g}")
    else:
        report_lines.append("- **Gaps:** None detected")

    report_lines.append("")
    if total_subs > 0 and open_subs == 0:
        report_lines.append("✅ All sub-issues closed. Epic may be ready to finalize.")
    report_lines.append("")
    report_lines.append(
        "*Level 1 status check. Use `trigger_deep_analysis` for code-level review.*"
    )

    report_body = "\n".join(report_lines)

    # Post the status summary as a comment
    await _to_thread(
        _gh_api_post,
        f"/repos/{repo}/issues/{num}/comments",
        token,
        {"body": report_body},
    )

    # Add pm-reported label (create if needed)
    try:
        await _to_thread(
            _gh_api_post,
            f"/repos/{repo}/issues/{num}/labels",
            token,
            {"labels": ["pm-reported"]},
        )
    except urllib.error.HTTPError:
        pass  # label may already exist or lack permission

    # Gap issue auto-filing is intentionally disabled: the gap
    # detection above uses naive substring matching against PR
    # titles/bodies, which is prone to false positives and isn't
    # reliable enough to drive automatic issue creation. The
    # `file_gap_issues` parameter is kept for backward
    # compatibility but no longer files anything.
    filed_issues: list = []

    # Build deep analysis task description if triggered
    deep_analysis_task_id = None
    deep_desc = None
    if trigger_deep and recommend_deep:
        # Level 2: Create a worker task for deep code analysis
        deep_desc = (
            f"Deep code analysis for epic #{num} in {repo}.\n\n"
            f"## Context\n"
            f"Epic: {epic.get('title', '')}\n"
            f"Sub-issues: {total_subs} ({closed_subs} closed, {open_subs} open)\n"
            f"Related PRs: {', '.join('#' + str(p['number']) for p in all_prs[:15])}\n\n"
            f"## Instructions\n"
            f"1. Check out each related PR branch and review the code changes\n"
            f"2. Compare implementations against the requirements in each sub-issue\n"
            f"3. Identify: bugs, missing functionality, architectural issues, "
            f"test gaps\n"
            f"4. Post detailed findings as a comment on epic #{num}\n"
            f"5. If bugs are found, file individual issues with 'bug' label\n\n"
            f"## Gaps already identified (Level 1)\n"
        )
        for g in gaps:
            deep_desc += f"- {g}\n"

        # Store the description for the foreman to use with assign_task
        # We return it in the result so the foreman can create+assign
        deep_analysis_task_id = "pending_assignment"

    result_text = json.dumps(
        {
            "epic": num,
            "repo": repo,
            "level": 1,
            "report_posted": True,
            "sub_issues_total": total_subs,
            "sub_issues_closed": closed_subs,
            "sub_issues_open": open_subs,
            "related_prs": len(all_prs),
            "gaps_found": len(gaps),
            "gaps": gaps[:10],
            "issues_filed": filed_issues,
            "all_complete": total_subs > 0 and open_subs == 0,
            "recommend_deep_analysis": recommend_deep,
            "deep_analysis_triggered": deep_analysis_task_id is not None,
            "deep_analysis_description": deep_desc,
        }
    )
    return result_text, False


# ---------------------------------------------------------------------------
# Misc tool handlers (no external context required)
# ---------------------------------------------------------------------------


async def _handle_call_agent(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    logger.info("call_agent: input=%s", inp)
    agent_url = (inp.get("agent_url") or "").rstrip("/")
    skill_id = inp.get("skill") or ""
    params = inp.get("params") or {}
    if not agent_url:
        return "call_agent requires agent_url", True
    if not skill_id:
        return "call_agent requires skill", True
    try:
        card_url = f"{agent_url}/.well-known/agent.json"
        card = await _to_thread(_fetch_agent_card, card_url)
        logger.debug("call_agent: fetched agent card from %s: %s", card_url, card)
        skills = card.get("skills", [])
        skill_ids = [s.get("id", "") for s in skills]
        if skills and skill_id not in skill_ids:
            return (
                f"Skill {skill_id!r} not found on agent at {agent_url}. "
                f"Available skills: {', '.join(skill_ids)}",
                True,
            )
        task_body = json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "tasks/send",
                "params": {
                    "skill_id": skill_id,
                    "message": {"parts": [{"type": "text", "text": json.dumps(params)}]},
                },
                "id": 1,
            }
        ).encode()
        response = await _to_thread(
            _post_agent_task,
            f"{agent_url}/jsonrpc",
            task_body,
        )
        result_text = json.dumps(
            {
                "agent_url": agent_url,
                "skill": skill_id,
                "agent_name": card.get("name", ""),
                "response": response,
            }
        )
        return result_text, False
    except urllib.error.HTTPError as exc:
        return f"Agent HTTP error {exc.code}: {exc.reason}", True
    except Exception as exc:
        return f"Agent call failed: {exc}", True


# ---------------------------------------------------------------------------
# Registry — maps every tool name to its ForemanTool binding
# ---------------------------------------------------------------------------


async def _handle_rename_conversation(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    conversation_id = inp.get("conversation_id", ctx.conversation_id)
    if not isinstance(conversation_id, int) or isinstance(conversation_id, bool):
        return "A conversation_id is required.", True
    name = inp.get("name")
    if not isinstance(name, str):
        return "A conversation name is required.", True
    name = " ".join(name.split())
    if not name or len(name) > 48:
        return "Conversation names must contain 1–48 characters.", True
    conversation = await ctx.db.get(Conversation, conversation_id)
    if conversation is None or conversation.guild_id != ctx.guild_pk:
        return "Conversation does not belong to this guild.", True
    if ctx.conversation_id is not None and conversation_id != ctx.conversation_id:
        return "Only the current conversation can be renamed in a conversation-scoped run.", True
    if conversation.name != name:
        await rename_conversation(ctx.db, conversation, name)
    return f"Conversation {conversation_id} named {name!r}.", False


async def _handle_schedule_check_in(inp: dict, ctx: ToolContext) -> tuple[str, bool]:
    minutes = inp.get("minutes")
    if type(minutes) is not int or minutes not in (0, 5, 15, 60):
        return "Choose 5, 15, or 60 minutes, or 0 to cancel.", True
    if ctx.conversation_id is None:
        return "A check-in requires an active conversation.", True
    result = await ctx.db.exec(
        update(Conversation)
        .where(
            col(Conversation.id) == ctx.conversation_id,
            col(Conversation.guild_id) == ctx.guild_pk,
            col(Conversation.status) == "active",
        )
        .values(next_check_at=datetime.now(UTC) + timedelta(minutes=minutes) if minutes else None)
    )
    if result.rowcount == 0:
        return "A check-in requires an active conversation.", True
    await ctx.db.commit()
    return (f"Checking back in {minutes} minutes." if minutes else "No check-in scheduled."), False


_TOOL_REGISTRY: dict[str, ForemanTool] = {
    t.name: t
    for t in [
        ForemanTool("rename_conversation", _CTX_DB, _handle_rename_conversation),
        ForemanTool("schedule_check_in", _CTX_DB, _handle_schedule_check_in),
        ForemanTool("create_task", _CTX_DB, _handle_create_task),
        ForemanTool("assign_task", _CTX_DB, _handle_assign_task),
        ForemanTool("send_followup", _CTX_DB, _handle_send_followup),
        ForemanTool("request_input", _CTX_DB, _handle_request_input),
        ForemanTool("finalize_task", _CTX_DB, _handle_finalize_task),
        ForemanTool("redirect_task", _CTX_DB, _handle_redirect_task),
        ForemanTool("cancel_task", _CTX_DB, _handle_cancel_task),
        ForemanTool("shutdown_worker", _CTX_DB, _handle_shutdown_worker),
        ForemanTool("spawn_worker", _CTX_DB, _handle_spawn_worker),
        ForemanTool("get_task_status", _CTX_DB, _handle_get_task_status),
        ForemanTool("message_discord_bot", _CTX_DB, _handle_message_discord_bot),
        ForemanTool("list_github_issues", _CTX_GITHUB, _handle_list_github_issues),
        ForemanTool("get_github_issue", _CTX_GITHUB, _handle_get_github_issue),
        ForemanTool("list_github_prs", _CTX_GITHUB, _handle_list_github_prs),
        ForemanTool("claim_github_issue", _CTX_GITHUB, _handle_claim_github_issue),
        ForemanTool("create_github_issue", _CTX_GITHUB, _handle_create_github_issue),
        ForemanTool("edit_github_issue", _CTX_GITHUB, _handle_edit_github_issue),
        ForemanTool("get_pr_status", _CTX_GITHUB, _handle_get_pr_status),
        ForemanTool("create_pr", _CTX_GITHUB, _handle_create_pr),
        ForemanTool("search_github_issues", _CTX_GITHUB, _handle_search_github_issues),
        ForemanTool("review_pr_internal", _CTX_GITHUB, _handle_review_pr_internal),
        ForemanTool("analyze_epic", _CTX_GITHUB, _handle_analyze_epic),
        ForemanTool("call_agent", _CTX_NONE, _handle_call_agent),
    ]
}


async def _exec_one_tool(
    guild_id: str,
    tu,
    user_id: str | None = None,
    *,
    conversation_id: int | None = None,
    guild_pk_lookup: asyncio.Task[int | None] | None = None,
) -> dict:
    # Model-generated unknown names can contain private content.
    tool_name = tu.name if tu.name in _TOOL_REGISTRY else "unknown"
    attributes: dict[str, Any] = {
        "sentry.op": "gen_ai.execute_tool",
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": tool_name,
        "pioneer.guild_id": guild_id,
    }
    if conversation_id is not None:
        attributes["pioneer.conversation_id"] = str(conversation_id)
    # Fork the mutable scope so concurrent tool spans remain siblings.
    with (
        sentry_sdk.new_scope(),
        sentry_sdk.start_span(name=f"execute_tool {tool_name}", attributes=attributes) as span,
    ):
        result = await _dispatch_tool(
            guild_id, tu, user_id, conversation_id=conversation_id, guild_pk_lookup=guild_pk_lookup
        )
        span.status = "error" if result.get("is_error") else "ok"
        return result


async def _dispatch_tool(
    guild_id: str,
    tu,
    user_id: str | None = None,
    *,
    conversation_id: int | None = None,
    guild_pk_lookup: asyncio.Task[int | None] | None = None,
) -> dict:
    """Dispatch a single tool call via the registry and return a tool_result block."""
    _ctx_token = _api_calls_ctx.set([])
    result_text = ""
    is_error = False

    tool = _TOOL_REGISTRY.get(tu.name)
    if tool is None:
        _api_calls_ctx.reset(_ctx_token)
        return {
            "type": "tool_result",
            "tool_use_id": tu.id,
            "content": (
                f"Unknown tool: {tu.name!r}. Available: {', '.join(sorted(_TOOL_REGISTRY))}"
            ),
            "is_error": True,
        }

    inp = tu.input

    db = None
    try:
        try:
            from auth_deps import get_guild_pk  # noqa: PLC0415

            db = await get_db()
            ctx = ToolContext(
                guild_id=guild_id,
                user_id=user_id,
                db=db,
                guild_pk=(
                    await guild_pk_lookup
                    if guild_pk_lookup is not None
                    else await get_guild_pk(db, guild_id)
                ),
                conversation_id=conversation_id,
                events=RealEvents(),
                github=RealGithub(),
                clock=SystemClock(),
                scheduler=RealScheduler(),
            )

            if conversation_id is not None:
                conversation = await db.get(Conversation, conversation_id)
                if conversation is None or conversation.guild_id != ctx.guild_pk:
                    raise ValueError("Conversation does not belong to this guild")

            # Release setup reads before nested sessions/I/O; commit preserves loaded ORM state.
            await db.commit()

            if tool.context == _CTX_DB:
                result_text, is_error = await tool.handler(inp, ctx)

            elif tool.context == _CTX_GITHUB:
                logger.info("Executing GitHub tool %s with input %s", tu.name, inp)
                creds = None
                if ctx.guild_pk is not None:
                    creds = (
                        await _guild_github_token(
                            guild_id, user_id, prefer_app=True, guild_pk=ctx.guild_pk
                        )
                        if tu.name
                        in {
                            "review_pr_internal",
                            "list_github_issues",
                            "get_github_issue",
                            "search_github_issues",
                        }
                        else await _guild_github_token(guild_id, user_id, guild_pk=ctx.guild_pk)
                    )
                if not creds:
                    result_text = (
                        "No GitHub token found for this guild — user must connect GitHub first."
                    )
                    is_error = True
                else:
                    ctx.github_token, ctx.github_username = creds
                    try:
                        result_text, is_error = await tool.handler(inp, ctx)
                    except urllib.error.HTTPError as exc:
                        result_text = f"GitHub API error: {exc.code} {exc.reason}"
                        is_error = True
                    except Exception as exc:
                        result_text = f"GitHub error: {exc}"
                        is_error = True

            else:  # _CTX_NONE
                result_text, is_error = await tool.handler(inp, ctx)

        except Exception as exc:
            # Database errors can include bound parameters in the guild-visible result.
            result_text = (
                "Input request failed."
                if tu.name == "request_input"
                else f"Tool {tu.name} failed: {exc}"
            )
            is_error = True

    finally:
        if db is not None:
            await db.close()
        _api_call_log = _api_calls_ctx.get([])
        _api_calls_ctx.reset(_ctx_token)

    # Surface GitHub request IDs in error responses so failures can be correlated
    # with provider-side logs without digging through the database.
    if is_error and _api_call_log:
        req_ids = [c["x_github_request_id"] for c in _api_call_log if c.get("x_github_request_id")]
        if req_ids:
            result_text = f"{result_text}\n[x-github-request-id: {', '.join(req_ids)}]"

    block: dict = {"type": "tool_result", "tool_use_id": tu.id, "content": result_text}
    if is_error:
        block["is_error"] = True
    if _api_call_log:
        block["api_calls"] = _api_call_log
    return block


# ---------------------------------------------------------------------------
# Dead code removed: the old elif dispatch chain that used to live here has been
# replaced by the ForemanTool registry above. If you are looking for the old
# _exec_one_tool body, use `git log -p` to find it.
# ---------------------------------------------------------------------------
